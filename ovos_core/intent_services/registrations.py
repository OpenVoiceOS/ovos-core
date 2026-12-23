"""What skills told the pipeline plugins, kept to tell it again to a new instance."""
from collections import OrderedDict
from copy import deepcopy
from functools import partial
from threading import Lock
from typing import Callable, Dict, List, Optional, Tuple, Union

from ovos_bus_client.client import MessageBusClient
from ovos_bus_client.message import Message
from ovos_utils.fakebus import FakeBus
from ovos_utils.log import LOG

from ovos_core.intent_services.working_session import raw_session_id

# topic -> (kind of entry, field of ``data`` that names it)
_ADD = {
    "ovos.intent.register.keyword": ("intent", "intent_name"),
    "ovos.intent.register.template": ("intent", "intent_name"),
    "register_intent": ("intent", "name"),
    "padatious:register_intent": ("intent", "name"),
    "ovos.intent.disable": ("disabled", "intent_name"),
    "ovos.entity.register": ("entity", "entity_name"),
    "padatious:register_entity": ("entity", "name"),
    "register_vocab": ("vocab", None),
    "ovos.skills.fallback.register": ("fallback", None),
    "ovos.common_play.announce": ("ocp", None),
    "ovos.common_play.register_keyword": ("ocp_keyword", "label"),
    "ovos.persona.register": ("persona", "persona_id"),
}
# topic -> (kinds of entry it removes, field of ``data`` that names them)
_REMOVE = {
    "ovos.intent.deregister": (("intent", "disabled"), "intent_name"),
    "detach_intent": (("intent", "disabled"), "intent_name"),
    "ovos.intent.enable": (("disabled",), "intent_name"),
    "ovos.entity.deregister": (("entity",), "entity_name"),
    "ovos.skills.fallback.deregister": (("fallback",), None),
    "ovos.common_play.deregister_keyword": (("ocp_keyword",), "label"),
    "ovos.persona.deregister": (("persona",), "persona_id"),
}
_REMOVE_SKILL = ("detach_skill", "ovos.skill.deregister")
_VOCAB_FIELDS = ("entity_type", "entity_value", "alias_of", "regex")

#: No message says that a named session ended, so the session that registered
#: longest ago is dropped once this many hold registrations.
MAX_NAMED_SESSIONS = 32

Listeners = Dict[str, List[Callable]]


def _owner_and_name(message: Message, field: Optional[str]) -> Tuple[Optional[str], Optional[str]]:
    """The skill and the bare name of what ``message`` registers or removes.

    Legacy topics spell an intent ``<skill_id>:<name>.intent``, the OVOS-INTENT-4
    ones carry ``skill_id`` and the bare name.
    """
    name = str(message.data.get(field) or "") if field else ""
    owner, _, bare = name.rpartition(":")
    skill_id = message.data.get("skill_id") or owner or message.context.get("skill_id")
    return skill_id, bare.removesuffix(".intent")


class RegistrationLog:
    """The live registrations of every skill, in the order they arrived.

    The intent manifest indexes intents only. This log also holds vocabulary,
    entities, fallback skills, OCP keywords and lent personas, on the legacy and
    the spec topics, because each engine reads its own subset.

    Limits: one message per registered thing, nothing for a detached skill, and
    ``MAX_NAMED_SESSIONS`` named sessions. The IntentService owns the one log.
    """

    def __init__(self, bus: Union[MessageBusClient, FakeBus]):
        self.bus = bus
        self._lock = Lock()
        # session id -> key -> message
        self._sessions: "OrderedDict[str, Dict[tuple, Message]]" = OrderedDict(default={})
        # registrations and removals that arrive during a replay, None outside of one
        self._arrived: Optional[List[Message]] = None
        # one handler object per topic: the bus delivers a legacy topic and its
        # OVOS-INTENT-4 twin only once to one object
        self._handlers = {t: partial(self._on_message) for t in (*_ADD, *_REMOVE, *_REMOVE_SKILL)}
        for topic, handler in self._handlers.items():
            bus.on(topic, handler)

    def __len__(self) -> int:
        with self._lock:
            return sum(map(len, self._sessions.values()))

    def shutdown(self) -> None:
        for topic, handler in self._handlers.items():
            self.bus.remove(topic, handler)

    def _on_message(self, message: Message) -> None:
        # a plugin can change the message that it gets
        message = message.forward(message.msg_type, deepcopy(message.data))
        with self._lock:
            if self._arrived is not None:
                self._arrived.append(message)
            if message.msg_type in _ADD:
                self._add(message)
            else:
                self._remove(message)

    def _add(self, message: Message) -> None:
        session_id = raw_session_id(message)
        if session_id is None:
            return
        kind, field = _ADD[message.msg_type]
        skill_id, name = _owner_and_name(message, field)
        if kind == "vocab":
            name = tuple(message.data.get(f) for f in _VOCAB_FIELDS)
        if kind == "intent":  # a new registration of an intent enables it
            self._drop(session_id, ("disabled",), skill_id, name, message.data.get("lang"))
        entries = self._sessions.setdefault(session_id, {})
        key = (kind, skill_id, name, message.data.get("lang"), message.msg_type)
        entries.pop(key, None)  # the newest registration is the last one
        entries[key] = message
        if session_id != "default":
            self._sessions.move_to_end(session_id)
            if len(self._sessions) > MAX_NAMED_SESSIONS + 1:
                oldest = next(s for s in self._sessions if s != "default")
                del self._sessions[oldest]
                LOG.warning(f"more than {MAX_NAMED_SESSIONS} sessions hold registrations; a pipeline "
                            f"reload no longer restores those of session '{oldest}'")

    def _remove(self, message: Message) -> None:
        if message.msg_type in _REMOVE_SKILL:
            skill_id = message.data.get("skill_id")
            for entries in self._sessions.values():
                for key in [k for k in entries if k[1] == skill_id]:
                    del entries[key]
        else:
            kinds, field = _REMOVE[message.msg_type]
            skill_id, name = _owner_and_name(message, field)
            self._drop(raw_session_id(message), kinds, skill_id, name, message.data.get("lang"))
        for session_id in [s for s, e in self._sessions.items() if not e and s != "default"]:
            del self._sessions[session_id]

    def _drop(self, session_id: Optional[str], kinds: Tuple[str, ...], skill_id: Optional[str],
              name: Optional[str], lang: Optional[str]) -> None:
        """Remove the entries of one thing, in every language when ``lang`` is None."""
        entries = self._sessions.get(session_id, {})
        for key in [k for k in entries if k[0] in kinds and k[1:3] == (skill_id, name)
                    and lang in (None, k[3])]:
            del entries[key]

    # -- replay ----------------------------------------------------------

    def listeners(self, *topics: str) -> Listeners:
        """What listens on the bus to the topics of this log and to ``topics``."""
        emitter = self.bus.ee if isinstance(self.bus, FakeBus) else self.bus.emitter
        return {t: emitter.listeners(t) for t in (*self._handlers, *topics)}

    def replay(self, deliver: Callable[[Message], None]) -> int:
        """Pass every live registration to ``deliver``, oldest first, and return how many.

        The source is the log, not the bus, so only the new plugin instances get
        them. A new instance is on the bus already and hears a registration that
        arrives during the replay before older ones. All that arrived is
        therefore delivered again at the end, in order: the newest one wins, and
        a removal is not undone.
        """
        with self._lock:
            self._arrived = []
            batch = [m for entries in self._sessions.values() for m in entries.values()]
        count = len(batch)
        while batch:
            for message in batch:
                deliver(message.forward(message.msg_type, deepcopy(message.data)))
            with self._lock:
                batch, self._arrived = self._arrived, []
                if not batch:
                    self._arrived = None
        with self._lock:
            self._arrived = None
        return count
