# Copyright 2020 Mycroft AI Inc.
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
import math
import operator
import threading
import time
from collections import namedtuple
from typing import Callable, Dict, List, Optional, Tuple, Union

from ovos_bus_client.client import MessageBusClient
from ovos_bus_client.handler import HandlerLifecycle
from ovos_bus_client.message import Message
from ovos_bus_client.session import SessionManager, Session
from ovos_config import Configuration
from ovos_plugin_manager.templates.pipeline import ConfidenceMatcherPipeline, IntentHandlerMatch
from ovos_utils import flatten_list
from ovos_utils.fakebus import FakeBus
from ovos_spec_tools import standardize_lang
from ovos_utils.log import LOG
from ovos_workshop.permissions import FallbackMode

FallbackRange = namedtuple('FallbackRange', ['start', 'stop'])

#: OVOS-FALLBACK-1 6.1 recommended ceiling of one poll, in seconds
DEFAULT_POLL_TIMEOUT = 0.5


class FallbackService(ConfidenceMatcherPipeline):
    """Intent Service handling fallback skills."""

    #: class-level fallback so an instance built without __init__ (tests,
    #: partial constructions) still has something to lock; __init__ replaces
    #: it with a per-instance lock.
    _registry_lock = threading.Lock()

    def __init__(self, bus: Optional[Union[MessageBusClient, FakeBus]] = None,
                 config: Optional[Dict] = None) -> None:
        config = config or Configuration().get("skills", {}).get("fallbacks", {})
        super().__init__(bus, config)
        self.registered_fallbacks: Dict[str, int] = {}  # skill_id: priority
        # FALLBACK-1 3.4: per-session registrations, keyed by session id. A session
        # sees them merged over ``registered_fallbacks`` (the default scope).
        self._session_fallbacks: Dict[str, Dict[str, int]] = {}
        # bus handler threads change the registry while a match reads it, so
        # every read takes a snapshot under this lock
        self._registry_lock = threading.Lock()
        self._warned: set = set()  # (config key, repr(value)) pairs already logged
        # skill_id -> (start_handler, response_handler) wired for the
        # done-signal translation, so they can be removed on deregister
        self._lifecycle_handlers: Dict[str, Tuple[Callable, Callable]] = {}
        self._fallback_response_event = threading.Event()
        self.bus.on("ovos.skills.fallback.register", self.handle_register_fallback)
        self.bus.on("ovos.skills.fallback.deregister", self.handle_deregister_fallback)

    @staticmethod
    def _registration_session(message: Message) -> str:
        """FALLBACK-1 10: key by ``context.session.session_id``, never by a
        ``session_id`` in ``Message.data``."""
        session = message.context.get("session") or {}
        return session.get("session_id") or "default"

    def _fallback_registry_snapshot(self, session_id: str = "default") -> Dict[str, int]:
        """The registry one session sees: the default scope, then its own entries on top."""
        with self._registry_lock:
            pool = dict(self.registered_fallbacks)
            if session_id != "default":
                pool.update(self._session_fallbacks.get(session_id, {}))
            return pool

    def _wire_lifecycle(self, skill_id: str) -> None:
        """Translate lifecycle done-signal for a fallback skill.

        Called with ``_registry_lock`` held, so the membership check below
        and the write are atomic with the registry entry they belong to.
        """
        if skill_id in self._lifecycle_handlers:
            return

        def _on_start(message: Message) -> None:
            HandlerLifecycle(self.bus, message, skill_id=skill_id,
                             handler_name=f"{skill_id}.fallback").start()

        def _on_response(message: Message) -> None:
            # Only a raised handler adds ``error``; ``result: False`` alone
            # means the skill declined or spoke its own reply.
            lifecycle = HandlerLifecycle(self.bus, message, skill_id=skill_id,
                                         handler_name=f"{skill_id}.fallback")
            error = message.data.get("error")
            if not error:
                lifecycle.complete()
                return
            sound = Configuration().get('sounds', {}).get('error', "snd/error.mp3")
            self.bus.emit(message.reply('mycroft.audio.play_sound', {"uri": sound}))
            lifecycle.error(RuntimeError(error))

        self.bus.on(f"ovos.skills.fallback.{skill_id}.start", _on_start)
        self.bus.on(f"ovos.skills.fallback.{skill_id}.response", _on_response)
        self._lifecycle_handlers[skill_id] = (_on_start, _on_response)

    def _unwire_lifecycle(self, skill_id: str) -> None:
        """Remove the wiring. Called with ``_registry_lock`` held."""
        handlers = self._lifecycle_handlers.pop(skill_id, None)
        if not handlers:
            return
        start_handler, response_handler = handlers
        self.bus.remove(f"ovos.skills.fallback.{skill_id}.start", start_handler)
        self.bus.remove(f"ovos.skills.fallback.{skill_id}.response", response_handler)

    def handle_register_fallback(self, message: Message) -> None:
        skill_id = message.data.get("skill_id")
        priority = message.data.get("priority")
        if priority is None:
            priority = 101

        # check if .conf is overriding the priority for this skill
        priority_overrides = self.config.get("fallback_priorities", {})
        if skill_id in priority_overrides:
            new_priority = priority_overrides.get(skill_id)
            LOG.info(f"forcing {skill_id} fallback priority from {priority} to {new_priority}")
            priority = new_priority
        # one critical section for the entry and its lifecycle wiring, or a
        # concurrent (de)registration leaves the wiring out of step with the registry
        session_id = self._registration_session(message)
        with self._registry_lock:
            if session_id == "default":
                self.registered_fallbacks[skill_id] = priority
            else:
                self._session_fallbacks.setdefault(session_id, {})[skill_id] = priority
            # report this skill's fallback dispatch lifecycle as the framework
            # done-signal so an orchestrator can resolve it (no skill_id -> skip)
            if skill_id:
                self._wire_lifecycle(skill_id)

    def handle_deregister_fallback(self, message: Message) -> None:
        skill_id = message.data.get("skill_id")
        session_id = self._registration_session(message)
        with self._registry_lock:
            if session_id == "default":
                self.registered_fallbacks.pop(skill_id, None)
            else:
                scope = self._session_fallbacks.get(session_id)
                if scope is not None:
                    scope.pop(skill_id, None)
                    if not scope:
                        del self._session_fallbacks[session_id]
            # FALLBACK-1 3.4: a skill is selectable while ANY scope (default
            # or any session) still names it, so the lifecycle wiring stays
            # until the last scope holding skill_id is gone.
            still_registered = skill_id in self.registered_fallbacks or any(
                skill_id in scope for scope in self._session_fallbacks.values()
            )
            if not still_registered:
                self._unwire_lifecycle(skill_id)

    def _fallback_allowed(self, skill_id: str) -> bool:
        """Whether the fallback mode (blacklist or whitelist) lets ``skill_id`` handle fallbacks."""
        opmode = self.config.get("fallback_mode", FallbackMode.ACCEPT_ALL)
        if opmode == FallbackMode.BLACKLIST and skill_id in \
                self.config.get("fallback_blacklist", []):
            return False
        elif opmode == FallbackMode.WHITELIST and skill_id not in \
                self.config.get("fallback_whitelist", []):
            return False
        return True

    def _poll_timeout(self, stage: Optional[str]) -> float:
        """Ceiling in seconds of one poll: ``stage_poll_timeouts.<stage>``, else ``poll_timeout``, else the default.

        A value that is not a positive finite number is ignored. Each warning is logged once per key and value.
        """
        def valid(key, value, table=False):
            if table:
                ok = isinstance(value, dict)
            else:
                # a comparison, because math.isfinite raises on an int too large for a float
                ok = isinstance(value, (int, float)) and not isinstance(value, bool) \
                    and 0 < value < math.inf
            if not ok and (key, repr(value)) not in self._warned:
                self._warned.add((key, repr(value)))
                LOG.warning(f"fallback config '{key}' is {value!r}, not "
                            f"{'an object' if table else 'a positive finite number of seconds'}; "
                            f"ignoring it")
            return ok

        stages = self.config.get("stage_poll_timeouts", {})
        if not valid("stage_poll_timeouts", stages, table=True):
            stages = {}
        if stage in stages and valid(f"stage_poll_timeouts.{stage}", stages[stage]):
            return stages[stage]
        value = self.config.get("poll_timeout", DEFAULT_POLL_TIMEOUT)
        return value if valid("poll_timeout", value) else DEFAULT_POLL_TIMEOUT

    def _collect_fallback_skills(self, message: Message,
                                 fb_range: Optional[FallbackRange] = None,
                                 registry: Optional[Dict[str, int]] = None,
                                 stage: Optional[str] = None) -> List[str]:
        """Ping the fallback skills in ``fb_range``; returns the ones that want the utterance.

        ``registry`` is the round's snapshot. The caller scores against the
        same one, so a skill that re-registers mid-round keeps its old priority.
        ``stage`` (``high``, ``medium`` or ``low``) selects the poll ceiling.
        """
        if fb_range is None:
            fb_range = FallbackRange(0, 100)
        skill_ids = []  # skill_ids that already answered to ping
        fallback_skills = []  # skill_ids that want to handle fallback

        sess = SessionManager.get(message)
        # one snapshot for the whole round, even if a skill (de)registers midway
        if registry is None:
            registry = self._fallback_registry_snapshot(sess.session_id)
        # filter skills outside the fallback_range
        in_range = [s for s, p in registry.items()
                    if fb_range.start < p <= fb_range.stop
                    and s not in (sess.blacklisted_skills or [])]
        skill_ids += [s for s in registry if s not in in_range]

        # the round is named by context.utterance_id (OVOS-PIPELINE-1 §9.1.1),
        # which the ping and the pong both carry
        round_uid = message.context.get("utterance_id")
        round_session_id = sess.session_id

        def handle_ack(msg):
            skill_id = msg.data["skill_id"]

            # discard a pong from another lifecycle or session; an unnamed round
            # (a caller that did not enter through the orchestrator) accepts every lifecycle
            if round_uid is not None and \
                    msg.context.get("utterance_id") != round_uid:
                LOG.debug(f"discarding stale fallback pong from '{skill_id}': "
                          f"utterance_id {msg.context.get('utterance_id')!r} "
                          f"does not match round {round_uid!r}")
                return
            ack_sess = Session.from_message(msg) if "session" in msg.context else None
            if ack_sess and ack_sess.session_id != round_session_id:
                LOG.debug(f"discarding cross-session fallback pong from '{skill_id}': "
                          f"session {ack_sess.session_id!r} does not match "
                          f"round session {round_session_id!r}")
                return

            if msg.data.get("can_handle", True):
                if skill_id in in_range:
                    fallback_skills.append(skill_id)
                    LOG.info(f"{skill_id} will try to handle fallback")
                else:
                    LOG.debug(f"{skill_id} is out of range, skipping")
            else:
                LOG.debug(f"{skill_id} does NOT WANT to try to handle fallback")
            skill_ids.append(skill_id)
            self._fallback_response_event.set()

        if in_range:  # no need to search if no skills available
            self.bus.on("ovos.skills.fallback.pong", handle_ack)

            LOG.info("checking for FallbackSkill candidates")
            message.data["range"] = (fb_range.start, fb_range.stop)
            # wait for all skills to acknowledge they want to answer fallback queries
            self.bus.emit(message.forward("ovos.skills.fallback.ping",
                                          message.data))
            start = time.time()
            ceiling = self._poll_timeout(stage)
            while not all(s in skill_ids for s in registry) \
                    and time.time() - start <= ceiling:
                self._fallback_response_event.clear()
                self._fallback_response_event.wait(0.02)

            self.bus.remove("ovos.skills.fallback.pong", handle_ack)
        return fallback_skills

    def _fallback_range(self, utterances: List[str], lang: str,
                        message: Message, fb_range: FallbackRange,
                        stage: Optional[str] = None) -> Optional[IntentHandlerMatch]:
        """Return a Match for the best fallback skill registered in ``fb_range``, or None."""
        lang = standardize_lang(lang)
        # we call flatten in case someone is sending the old style list of tuples
        utterances = flatten_list(utterances)
        message.data["utterances"] = utterances  # all transcripts
        message.data["lang"] = lang

        sess = SessionManager.get(message)
        # taken before the poll, so the ping filter and the scoring read the same registry
        registry = self._fallback_registry_snapshot(sess.session_id)
        available_skills = self._collect_fallback_skills(message, fb_range,
                                                         registry=registry, stage=stage)
        fallbacks = [(k, v) for k, v in registry.items()
                     if k in available_skills]
        sorted_handlers = sorted(fallbacks, key=operator.itemgetter(1))

        for skill_id, prio in sorted_handlers:
            if skill_id in (sess.blacklisted_skills or []):
                LOG.debug(f"ignoring match, skill_id '{skill_id}' blacklisted by Session '{sess.session_id}'")
                continue

            if self._fallback_allowed(skill_id):
                return IntentHandlerMatch(
                    match_type=f"ovos.skills.fallback.{skill_id}.request",
                    match_data={"skill_id": skill_id,
                                "utterances": utterances,
                                "lang": lang},
                    utterance=utterances[0],
                    # OVOS-PIPELINE-1 §7.3: the activation push is keyed on Match.skill_id (§7.1)
                    skill_id=skill_id,
                    updated_session=sess
                )

        return None

    def match_high(self, utterances: List[str], lang: str, message: Message) -> Optional[IntentHandlerMatch]:
        """High confidence/quality matchers."""
        return self._fallback_range(utterances, lang, message,
                                    FallbackRange(0, 5), "high")

    def match_medium(self, utterances: List[str], lang: str, message: Message) -> Optional[IntentHandlerMatch]:
        """General fallbacks."""
        return self._fallback_range(utterances, lang, message,
                                    FallbackRange(5, 90), "medium")

    def match_low(self, utterances: List[str], lang: str, message: Message) -> Optional[IntentHandlerMatch]:
        """Low prio fallbacks with general matching such as chat-bot."""
        return self._fallback_range(utterances, lang, message,
                                    FallbackRange(90, 101), "low")

    def shutdown(self) -> None:
        for skill_id in list(self._lifecycle_handlers):
            self._unwire_lifecycle(skill_id)
        self.bus.remove("ovos.skills.fallback.register", self.handle_register_fallback)
        self.bus.remove("ovos.skills.fallback.deregister", self.handle_deregister_fallback)
