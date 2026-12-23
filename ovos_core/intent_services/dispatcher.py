# Copyright 2017 Mycroft AI Inc.
#
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#    http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.
#
"""PIPELINE-1 §7 dispatch and §8 handler lifecycle.

Emits ``ovos.intent.handler.start`` before each ``<skill_id>:<intent_name>``
dispatch and exactly one terminal (``complete``/``error``/timeout) after it.
The framework done-signal (``mycroft.skill.handler.complete``/``.error``) is
the completion hint. The §9.5 end-marker belongs to the orchestrator, which
``on_terminal`` calls after each terminal.
"""
import threading
import time
from typing import Callable, Dict, Iterable, List, Optional, Set, Union

from ovos_bus_client.client import MessageBusClient
from ovos_bus_client.message import Message
from ovos_spec_tools import SpecMessage
from ovos_utils.fakebus import FakeBus
from ovos_utils.log import LOG

from ovos_core._metrics import (
    HANDLER_DISPATCH_EMIT,
    HANDLER_START_EMIT,
    HANDLER_TIMEOUT_ARM,
)
from ovos_core.intent_services.working_session import raw_session_id

#: default upper bound on handler execution before §8.3 timeout fires, seconds.
#: handlers are long-running by design (§6.5) so this is generous; set to 0 or a
#: negative value (config ``intents.handler_timeout``) to disable the timer.
DEFAULT_HANDLER_TIMEOUT = 5 * 60


class _InFlightDispatch:
    """A dispatch awaiting its §8 terminal."""

    __slots__ = ("skill_id", "intent_name", "dispatch_msg", "timer", "resolved")

    def __init__(self, skill_id: str, intent_name: str, dispatch_msg: Message):
        self.skill_id = skill_id
        self.intent_name = intent_name
        self.dispatch_msg = dispatch_msg
        self.timer: Optional[threading.Timer] = None
        self.resolved = False


class IntentDispatcher:
    """Emits each dispatch and tracks it until its one §8 terminal."""

    def __init__(self, bus: Union[MessageBusClient, FakeBus],
                 timeout: Optional[float] = DEFAULT_HANDLER_TIMEOUT,
                 on_terminal: Optional[Callable[[Message], None]] = None,
                 on_done_signal: Optional[Callable[[Message, Message], None]] = None):
        self.bus = bus
        self.timeout = timeout
        # Called with (done-signal, dispatch) before the §8 terminal, so the
        # orchestrator can sync the handler's session writes (SESSION-2 §2.6).
        # Not called on the §8.3 timeout: the handler never reported.
        self.on_done_signal = on_done_signal
        # Called with the dispatch right after each §8 terminal is emitted, so
        # the §9.5 end-marker can never precede the terminal.
        self.on_terminal = on_terminal
        # session_id -> stack of _InFlightDispatch (LIFO for nested lifecycles)
        self._in_flight: Dict[str, List[_InFlightDispatch]] = {}
        self._lock = threading.Lock()
        # framework done-signals (legacy namespace; do NOT bridge to the spec trio)
        self.bus.on("mycroft.skill.handler.complete", self._on_skill_complete)
        self.bus.on("mycroft.skill.handler.error", self._on_skill_error)

    def shutdown(self):
        try:
            self.bus.remove("mycroft.skill.handler.complete", self._on_skill_complete)
            self.bus.remove("mycroft.skill.handler.error", self._on_skill_error)
        except Exception:
            LOG.exception("failed to remove done-signal handlers during shutdown")
        with self._lock:
            for stack in self._in_flight.values():
                for entry in stack:
                    entry.resolved = True
                    if entry.timer is not None:
                        entry.timer.cancel()
            self._in_flight.clear()

    # -- public API ------------------------------------------------------
    def dispatch(self, dispatch_msg: Message,
                 skill_id: Optional[str] = None,
                 intent_name: Optional[str] = None):
        """Emit ``ovos.intent.handler.start`` (§8.1) and the dispatch (§7); does not block.

        ``skill_id``/``intent_name`` default to the two halves of the dispatch
        topic. The orchestrator passes them from its own ``Match``, so they
        never come from the skill.
        """
        topic = dispatch_msg.msg_type
        if skill_id is None:
            skill_id = topic.split(":", 1)[0]
        if intent_name is None:
            intent_name = topic.split(":", 1)[-1]

        sid = raw_session_id(dispatch_msg)
        if sid is None:
            # already logged by raw_session_id; nothing safe to track this under
            return
        entry = _InFlightDispatch(skill_id, intent_name, dispatch_msg)
        with HANDLER_TIMEOUT_ARM.measure():
            with self._lock:
                self._in_flight.setdefault(sid, []).append(entry)
                if self.timeout and self.timeout > 0:
                    entry.timer = threading.Timer(self.timeout, self._on_timeout,
                                                  args=(sid, entry))
                    entry.timer.daemon = True
                    entry.timer.start()

        # §8.1: start immediately before invoking (dispatching) the handler
        with HANDLER_START_EMIT.measure():
            self.bus.emit(dispatch_msg.forward(
                SpecMessage.INTENT_HANDLER_START,
                {"skill_id": skill_id, "intent_name": intent_name}))
        # §7: the dispatch itself
        with HANDLER_DISPATCH_EMIT.measure():
            self.bus.emit(dispatch_msg)

    def wait_for_handlers(self, skill_ids: Iterable[str], deadline: float) -> Set[str]:
        """Wait until no dispatch to ``skill_ids`` is in flight, or until ``deadline``
        (``time.monotonic``). Return the ids that still run."""
        while True:
            with self._lock:
                running = {entry.skill_id for stack in self._in_flight.values() for entry in stack
                           if not entry.resolved and entry.skill_id in skill_ids}
            if not running or time.monotonic() >= deadline:
                return running
            time.sleep(0.05)

    def _sync_handler_session(self, done_msg: Message, dispatch_msg: Message):
        """Run the orchestrator's §2.6 completion sync before the §8 terminal.

        A sync that raises must not lose the terminal.
        """
        if self.on_done_signal is None:
            return
        try:
            self.on_done_signal(done_msg, dispatch_msg)
        except Exception:
            LOG.exception("handler-completion session sync failed; "
                          "emitting the terminal with the dispatch session")

    def _notify_terminal(self, dispatch_msg: Message):
        """Tell the orchestrator that a §8 terminal is on the bus."""
        if self.on_terminal is not None:
            self.on_terminal(dispatch_msg)

    # -- terminal resolution ---------------------------------------------
    def _pop(self, sid: str, skill_id: Optional[str],
             intent_name: Optional[str] = None,
             utterance_id: Optional[str] = None) -> Optional[_InFlightDispatch]:
        """Pop the newest unresolved dispatch of this session that matches.

        LIFO, so nested lifecycles resolve innermost-first (§6.5). ``intent_name``
        and ``utterance_id`` narrow the match when the caller knows them. A
        done-signal carries the ``utterance_id`` of its own dispatch, which
        tells apart two open dispatches of one skill.

        Callers take ``intent_name`` from ``message.data``, never from
        ``message.context``: context is forwarded from the client utterance, so
        a client-supplied ``context["intent_name"]`` would mismatch every
        completion signal.
        """
        with self._lock:
            stack = self._in_flight.get(sid)
            if not stack:
                return None
            for i in range(len(stack) - 1, -1, -1):
                entry = stack[i]
                if entry.resolved:
                    continue
                if skill_id and entry.skill_id != skill_id:
                    continue
                if intent_name and entry.intent_name != intent_name:
                    continue
                if utterance_id and \
                        entry.dispatch_msg.context.get("utterance_id") != utterance_id:
                    continue
                entry.resolved = True
                stack.pop(i)
                if not stack:
                    self._in_flight.pop(sid, None)
                if entry.timer is not None:
                    entry.timer.cancel()
                return entry
            return None

    def _resolve_entry(self, message: Message) -> Optional[_InFlightDispatch]:
        """Find the in-flight entry a framework done-signal concludes.

        A done-signal with a malformed session carrier (SESSION-1 §2.5) is
        dropped: ``skill_id`` alone cannot tell which session's entry it
        closes. That entry resolves on its own done-signal or the §8.3 timeout.
        """
        sid = raw_session_id(message)
        if sid is None:
            LOG.error(
                "malformed session carrier on framework done-signal "
                f"{message.msg_type} (skill_id={message.context.get('skill_id')}, "
                f"intent_name={message.data.get('intent_name')}, "
                f"carrier_type={type(message.context.get('session')).__name__}); "
                "dropping signal, in-flight dispatches left untouched")
            return None
        skill_id = message.context.get("skill_id")
        intent_name = message.data.get("intent_name")
        utterance_id = None
        if not intent_name:
            utterance_id = message.context.get("utterance_id")
            if utterance_id is None:
                LOG.debug(f"done-signal {message.msg_type} of {skill_id} has "
                          "no intent_name and no utterance_id; "
                          "closing the newest dispatch of the skill")
        return self._pop(sid, skill_id, intent_name, utterance_id)

    def _on_skill_complete(self, message: Message):
        """Framework done-signal -> ``complete`` (§8.1)."""
        entry = self._resolve_entry(message)
        if entry is None:
            return
        self._sync_handler_session(message, entry.dispatch_msg)
        try:
            self.bus.emit(entry.dispatch_msg.forward(
                SpecMessage.INTENT_HANDLER_COMPLETE,
                {"skill_id": entry.skill_id, "intent_name": entry.intent_name}))
        finally:
            self._notify_terminal(entry.dispatch_msg)

    def _on_skill_error(self, message: Message):
        """Framework done-signal -> ``error`` with the exception (§8.2)."""
        entry = self._resolve_entry(message)
        if entry is None:
            return
        self._sync_handler_session(message, entry.dispatch_msg)
        exception = (message.data.get("exception")
                     or message.data.get("error")
                     or "handler raised an exception")
        try:
            self.bus.emit(entry.dispatch_msg.forward(
                SpecMessage.INTENT_HANDLER_ERROR,
                {"skill_id": entry.skill_id,
                 "intent_name": entry.intent_name,
                 "exception": str(exception)}))
        finally:
            self._notify_terminal(entry.dispatch_msg)

    def _on_timeout(self, sid: str, entry: _InFlightDispatch):
        """§8.3 — bound handler execution; on timeout emit ``error``."""
        with self._lock:
            if entry.resolved:
                return
            entry.resolved = True
            entry.timer = None
            stack = self._in_flight.get(sid)
            if stack and entry in stack:
                stack.remove(entry)
                if not stack:
                    self._in_flight.pop(sid, None)
        LOG.warning(f"handler timeout for {entry.skill_id}:{entry.intent_name} "
                    f"after {self.timeout}s; emitting ovos.intent.handler.error")
        try:
            self.bus.emit(entry.dispatch_msg.forward(
                SpecMessage.INTENT_HANDLER_ERROR,
                {"skill_id": entry.skill_id,
                 "intent_name": entry.intent_name,
                 "exception": f"handler timed out after {self.timeout} seconds"}))
        finally:
            self._notify_terminal(entry.dispatch_msg)
