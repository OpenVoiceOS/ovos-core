"""The working session of each utterance round (OVOS-SESSION-2 §2.2).

A transient cache, never durable state: a session is registered when its
utterance enters the lifecycle (OVOS-PIPELINE-1 §6) and dropped when the
lifecycle ends. The key is the §9.1.1 ``utterance_id``, which every Message
derived from the utterance carries, so a handler frame that arrives mid-round
finds the object the pipeline works on.

Named sessions need this: the orchestrator keeps no state for them between
utterances, so ``SessionManager.sessions`` never holds one. For the default
session the working session is the stored object.

A Message with no ``utterance_id`` belongs to no lifecycle and has no
working session.
"""
from collections import OrderedDict
from copy import deepcopy
from threading import RLock
from typing import Dict, Optional

from ovos_bus_client.message import Message
from ovos_bus_client.session import Session, SessionManager
from ovos_utils.log import LOG

#: An utterance whose dispatch never reaches a terminal is never closed, so the
#: oldest round is evicted once this many are open at once. Reaching the bound
#: means terminals are going missing; the eviction only stops that leaking.
_MAX_OPEN_ROUNDS = 32

_LOCK = RLock()
_OPEN_ROUNDS: "OrderedDict[str, Session]" = OrderedDict()
#: intent-context entries the round's pre-match prune removed, per open
#: round, as key -> the entry the prune dropped.
_PRUNED_ENTRIES: "OrderedDict[str, Dict[str, dict]]" = OrderedDict()


def raw_session_id(message: Message) -> Optional[str]:
    """The ``session_id`` of a Message's raw ``context.session`` carrier.

    A missing carrier is the default session (OVOS-SESSION-1 §2.1/§3.1). A
    carrier that is not a JSON object is malformed (§2.5): this logs it and
    returns ``None``, so a lookup keyed on the id is dropped, not misrouted.
    For correlation only; session content goes through ``SessionManager``.
    """
    session = message.context.get("session")
    if session is None:
        return "default"
    if not isinstance(session, dict):
        LOG.error(f"OVOS-SESSION-1 §2.5: malformed session carrier on "
                  f"{message.msg_type} (got {type(session).__name__}, "
                  f"expected object); dropping")
        return None
    return session.get("session_id", "default")


def _utterance_id(message: Optional[Message]) -> Optional[str]:
    return message.context.get("utterance_id") if message else None


def open_round(message: Message, session: Session) -> None:
    """Register ``session`` as the working session of ``message``'s lifecycle."""
    uid = _utterance_id(message)
    if not uid:
        return
    with _LOCK:
        _OPEN_ROUNDS[uid] = session
        _OPEN_ROUNDS.move_to_end(uid)
        while len(_OPEN_ROUNDS) > _MAX_OPEN_ROUNDS:
            evicted, _ = _OPEN_ROUNDS.popitem(last=False)
            _PRUNED_ENTRIES.pop(evicted, None)


def record_pruned(message: Message, entries: Dict[str, dict]) -> None:
    """Record the intent-context entries this round's pre-match prune removed.

    The round's decay beats what a handler carries back (OVOS-SESSION-2 §2.6).
    The dropped entry is kept, not only its key, so a handler that re-arms the
    key with a fresh entry is told apart from one that echoes the stale entry.
    """
    uid = _utterance_id(message)
    if not uid:
        return
    with _LOCK:
        _PRUNED_ENTRIES[uid] = deepcopy(entries)


def pruned_entries(message: Optional[Message]) -> Dict[str, dict]:
    """The intent-context entries this round's pre-match prune removed."""
    uid = _utterance_id(message)
    if not uid:
        return {}
    with _LOCK:
        return deepcopy(_PRUNED_ENTRIES.get(uid) or {})


def working_session(message: Optional[Message]) -> Optional[Session]:
    """The working session of ``message``'s lifecycle, if one is open."""
    uid = _utterance_id(message)
    if not uid:
        return None
    with _LOCK:
        return _OPEN_ROUNDS.get(uid)


def round_session(message: Message) -> Session:
    """The session the round is running on, or the one the Message names."""
    return working_session(message) or SessionManager.get(message)


def close_round(message: Optional[Message]) -> Optional[Session]:
    """Drop and return the working session of ``message``'s lifecycle."""
    uid = _utterance_id(message)
    if not uid:
        return None
    with _LOCK:
        _PRUNED_ENTRIES.pop(uid, None)
        return _OPEN_ROUNDS.pop(uid, None)
