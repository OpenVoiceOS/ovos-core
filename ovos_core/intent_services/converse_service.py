import time
from threading import Event, Lock, Timer
from typing import Optional, Dict, List, Union

from ovos_bus_client.client import MessageBusClient
from ovos_bus_client.handler import HandlerLifecycle
from ovos_bus_client.message import Message
from ovos_bus_client.session import SessionManager, Session
from ovos_config.config import Configuration
from ovos_utils import flatten_list
from ovos_utils.fakebus import FakeBus
from ovos_spec_tools import SpecMessage, is_valid_type, standardize_lang
from ovos_utils.log import LOG

from ovos_plugin_manager.templates.pipeline import PipelinePlugin, IntentHandlerMatch
from ovos_workshop.permissions import ConverseMode, ConverseActivationMode

from ovos_core._metrics import (
    CONVERSE_POLICY,
    CONVERSE_POLL,
    CONVERSE_PREPARE,
)
from ovos_core.intent_services.working_session import round_session

#: seconds core waits for a skill's ``skill.converse.response`` before it
#: reports the dispatch as timed out (``mycroft.skill.handler.error``)
CONVERSE_HANDLER_TIMEOUT = 5 * 60


def is_handler_id(skill_id) -> bool:
    """Whether ``skill_id`` can name a handler in a topic: a string that holds no ``:``
    (OVOS-CONVERSE-1 §2.1) and is a valid OVOS-MSG-1 §2.1 ``type``."""
    return isinstance(skill_id, str) and ":" not in skill_id and is_valid_type(skill_id)


def valid_handler_ids(skill_ids: List[str]) -> List[str]:
    """``skill_ids`` without the ids that fail ``is_handler_id``; each dropped id gets one WARNING."""
    valid = [skill_id for skill_id in skill_ids if is_handler_id(skill_id)]
    for skill_id in dict.fromkeys(s for s in skill_ids if not is_handler_id(s)):
        LOG.warning(f"skipping handler id {skill_id!r}: it cannot form a bus topic (OVOS-MSG-1 §2.1)")
    return valid


class ConverseService(PipelinePlugin):
    """Intent Service handling conversational skills."""

    def __init__(self, bus: Optional[Union[MessageBusClient, FakeBus]] = None,
                 config: Optional[Dict] = None) -> None:
        config = config or Configuration().get("skills", {}).get("converse", {})
        super().__init__(bus, config)
        self._consecutive_activations = {}
        self.bus.on('intent.service.skills.deactivate', self.handle_deactivate_skill_request)
        self.bus.on('intent.service.skills.activate', self.handle_activate_skill_request)
        self.bus.on('intent.service.active_skills.get', self.handle_get_active_skills)
        self.bus.on("skill.converse.get_response.enable", self.handle_get_response_enable)
        self.bus.on("skill.converse.get_response.disable", self.handle_get_response_disable)
        self.bus.on("converse:skill", self.handle_converse)
        self.bus.on(SpecMessage.CONVERSE_ACTIVE_LIST, self.handle_converse_active_list)

    def handle_converse(self, message: Message):
        """Send the utterance to ``skill_id``'s converse handler and report its lifecycle."""
        skill_id = message.data["skill_id"]
        # the dispatch belongs to this session; only an ack carrying the same
        # session may resolve it (a concurrent converse dispatch to the same
        # skill in another session must not cross-resolve).
        session_id = SessionManager.get(message).session_id

        lifecycle = HandlerLifecycle(self.bus, message, skill_id=skill_id,
                                     handler_name=f"{skill_id}.converse")
        if not is_handler_id(skill_id):
            LOG.warning(f"not dispatching converse to handler id {skill_id!r}: "
                        f"it cannot form a bus topic (OVOS-MSG-1 §2.1)")
            lifecycle.start()
            lifecycle.error(ValueError(f"invalid handler id {skill_id!r}"))
            return

        resolved = Event()
        resolve_lock = Lock()

        def _claim() -> bool:
            with resolve_lock:
                if resolved.is_set():
                    return False
                resolved.set()
                return True

        def _resolve_complete(msg: Message) -> None:
            if msg.data.get("skill_id") and msg.data.get("skill_id") != skill_id:
                return  # ack from a different skill, ignore
            # only peek at the ack's session id; an incidental Message does
            # not revise the working session (SESSION-2 §2.6).
            ack_sess = Session.from_message(msg) if "session" in msg.context else None
            if ack_sess and ack_sess.session_id != session_id:
                return  # ack from a different session, ignore
            if not _claim():
                return
            timer.cancel()
            self.bus.remove("skill.converse.response", _resolve_complete)
            lifecycle.complete()

        def _resolve_timeout() -> None:
            if not _claim():
                return
            self.bus.remove("skill.converse.response", _resolve_complete)
            LOG.warning(f"converse dispatch to {skill_id} timed out after "
                        f"{CONVERSE_HANDLER_TIMEOUT}s; emitting handler error")
            lifecycle.error(TimeoutError(
                f"converse handler timed out after {CONVERSE_HANDLER_TIMEOUT} seconds"))

        timer = Timer(CONVERSE_HANDLER_TIMEOUT, _resolve_timeout)
        timer.daemon = True

        self.bus.on("skill.converse.response", _resolve_complete)
        timer.start()
        # mycroft.skill.handler.start, then the dispatch itself
        lifecycle.start()
        self.bus.emit(message.reply(f"{skill_id}.converse.request", message.data))

    @property
    def active_skills(self):
        session = SessionManager.get()
        return session.active_skills

    @active_skills.setter
    def active_skills(self, val):
        session = SessionManager.get()
        session.active_skills = []
        for skill_id, ts in val:
            session.activate_skill(skill_id)

    @staticmethod
    def get_active_skills(message: Optional[Message] = None,
                          session: Optional[Session] = None) -> List[str]:
        """Converse-eligible skill ids (``session.converse_handlers``), newest first.

        OVOS-CONVERSE-1 §2.1: this list is distinct from
        ``session.active_handlers``, which the stop cascade reads. Pass
        ``session`` when the round's session is already resolved.
        """
        session = session or SessionManager.get(message)
        return [h["skill_id"] for h in session.converse_handlers]

    def deactivate_skill(self, skill_id: str, source_skill: Optional[str] = None,
                         message: Optional[Message] = None) -> Optional[Session]:
        """Remove a skill from the converse candidates.

        Returns the session when a deactivation happened, else None.
        """
        source_skill = source_skill or skill_id
        if self._deactivate_allowed(skill_id, source_skill):
            message = message or Message("")
            session = round_session(message)
            was_converse_candidate = skill_id in [h["skill_id"] for h in session.converse_handlers]
            if session.is_active(skill_id) or was_converse_candidate:
                # update converse session
                if session.is_active(skill_id):
                    session.deactivate_skill(skill_id)
                # a skill that deactivates itself in converse() must also
                # leave converse_handlers (OVOS-CONVERSE-1 §2.1)
                if was_converse_candidate:
                    session.remove_converse_handler(skill_id)

                # keep message.context
                message.context["session"] = session.serialize()  # update session active skills
                # send bus event
                self.bus.emit(
                    message.forward("intent.service.skills.deactivated",
                                    data={"skill_id": skill_id}))
                if skill_id in self._consecutive_activations:
                    self._consecutive_activations[skill_id] = 0
                return session
        return None

    def activate_skill(self, skill_id: str, source_skill: Optional[str] = None,
                       message: Optional[Message] = None) -> Optional[Session]:
        """Move a skill to the front of the active skills and the converse candidates.

        Returns the session when the activation was allowed, else None.
        """
        source_skill = source_skill or skill_id
        if self._activate_allowed(skill_id, source_skill):
            message = message or Message("")
            session = round_session(message)
            session.activate_skill(skill_id)
            session.add_converse_handler(skill_id)

            # keep message.context
            message.context["session"] = session.serialize()  # update session active skills
            message = message.forward("intent.service.skills.activated",
                                      {"skill_id": skill_id})
            # send bus event
            self.bus.emit(message)
            # update activation counter
            self._consecutive_activations[skill_id] += 1
            return session

    def _activate_allowed(self, skill_id: str, source_skill: Optional[str] = None) -> bool:
        """Whether ``source_skill`` may activate ``skill_id``, per the cross-activation,
        activation-mode and consecutive-activation settings."""

        # cross activation control if skills can activate each other
        if not self.config.get("cross_activation"):
            source_skill = source_skill or skill_id
            if skill_id != source_skill:
                # different skill is trying to activate this skill
                return False

        # mode of activation dictates under what conditions a skill is
        # allowed to activate itself
        acmode = self.config.get("converse_activation") or \
                 ConverseActivationMode.ACCEPT_ALL
        if acmode == ConverseActivationMode.PRIORITY:
            prio = self.config.get("converse_priorities") or {}
            # only allowed to activate if no skill with higher priority is
            # active, currently there is no api for skills to
            # define their default priority, this is a user/developer setting
            priority = prio.get(skill_id, 50)
            if any(p > priority for p in
                   [prio.get(s, 50) for s in self.get_active_skills()]):
                return False
        elif acmode == ConverseActivationMode.BLACKLIST:
            if skill_id in self.config.get("converse_blacklist", []):
                return False
        elif acmode == ConverseActivationMode.WHITELIST:
            if skill_id not in self.config.get("converse_whitelist", []):
                return False

        # limit of consecutive activations
        default_max = self.config.get("max_activations", -1)
        # per skill override limit of consecutive activations
        skill_max = self.config.get("skill_activations", {}).get(skill_id)
        max_activations = skill_max if skill_max is not None else default_max
        count = self._consecutive_activations.setdefault(skill_id, 0)
        # a negative limit means no limit; 0 disables activation
        return max_activations < 0 or (max_activations > 0 and count <= max_activations)

    def _deactivate_allowed(self, skill_id: str, source_skill: Optional[str] = None) -> bool:
        """Whether ``source_skill`` may deactivate ``skill_id`` (cross-activation setting)."""
        # cross activation control if skills can deactivate each other
        if not self.config.get("cross_activation"):
            source_skill = source_skill or skill_id
            if skill_id != source_skill:
                # different skill is trying to deactivate this skill
                return False
        return True

    def _converse_allowed(self, skill_id: str) -> bool:
        """Whether the converse mode (blacklist or whitelist) lets ``skill_id`` converse."""
        opmode = self.config.get("converse_mode",
                                 ConverseMode.ACCEPT_ALL)
        if opmode == ConverseMode.BLACKLIST and skill_id in \
                self.config.get("converse_blacklist", []):
            return False
        elif opmode == ConverseMode.WHITELIST and skill_id not in \
                self.config.get("converse_whitelist", []):
            return False
        return True

    def _collect_converse_skills(self, message: Message,
                                 session: Optional[Session] = None) -> List[str]:
        """Poll the converse candidates on the bus; returns the ones that claim the utterance.

        Skills answer through their ``can_converse`` method. Pass ``session``
        when the round's session is already resolved.
        """
        answered = []  # candidates whose first valid pong already landed
        claimed = set()  # candidates whose first valid pong was a claim
        session = session or round_session(message)

        # note: this is sorted by priority already
        holder = session.response_holder()
        active_skills = valid_handler_ids(
            [skill_id for skill_id in self.get_active_skills(message, session=session)
             if skill_id != holder])
        if not active_skills:
            return []

        event = Event()

        # the round is named by context.utterance_id (OVOS-PIPELINE-1 §9.1.1),
        # which the ping and the pong both carry
        round_uid = message.context.get("utterance_id")

        def handle_ack(msg: Message) -> None:
            skill_id = msg.data.get("skill_id")
            if not skill_id:
                return  # guard against malformed pong messages

            # discard a pong from another lifecycle; an unnamed round (a caller
            # that did not enter through the orchestrator) accepts every pong
            if round_uid is not None and \
                    msg.context.get("utterance_id") != round_uid:
                LOG.debug(f"discarding stale converse pong from '{skill_id}': "
                          f"utterance_id {msg.context.get('utterance_id')!r} "
                          f"does not match round {round_uid!r}")
                return

            # OVOS-CONVERSE-1 §4.2: the first valid pong per candidate wins; a
            # skill bound to both legs answers twice
            if skill_id in answered:
                return
            answered.append(skill_id)

            # the claim is `result` (§4.2) or `can_handle` (legacy leg); a
            # missing or non-boolean value is a decline
            claim = msg.data.get("result", msg.data.get("can_handle"))
            if claim is True:
                claimed.add(skill_id)

            if all(s in answered for s in active_skills):
                event.set()

        self.bus.on("skill.converse.pong", handle_ack)  # legacy leg
        self.bus.on("ovos.converse.pong", handle_ack)  # OVOS-CONVERSE-1 §6.2
        try:
            # OVOS-CONVERSE-1 §4.2: one broadcast ping. A skill finds itself in
            # context.session.converse_handlers. The payload omits skill_id, so
            # both legs give a skill the same input.
            broadcast_data = {k: v for k, v in message.data.items()
                              if k != "skill_id"}
            self.bus.emit(message.reply("ovos.converse.ping", broadcast_data))

            # V0 compat: skills older than the broadcast binding only listen on
            # the per-skill legacy ping. Dual-emit keeps them in the contest;
            # the collector above counts each skill once whichever leg answers.
            for skill_id in active_skills:
                self.bus.emit(message.forward(f"{skill_id}.converse.ping",
                                              {**message.data, "skill_id": skill_id}))

            # one bounded collection window for the whole round, not n x a
            # per-owner wait (OVOS-CONVERSE-1 §4.2 stage collection ceiling)
            event.wait(timeout=0.5)
        finally:
            self.bus.remove("skill.converse.pong", handle_ack)
            self.bus.remove("ovos.converse.pong", handle_ack)

        # OVOS-CONVERSE-1 §4.1 step 3: select by the recency order of
        # session.converse_handlers, never by pong arrival. This also keeps a
        # skill outside the candidate set out of the result.
        return [skill_id for skill_id in active_skills if skill_id in claimed]

    def _prune_converse_handlers(self, message: Message):
        """OVOS-CONVERSE-1 §3.2 TTL prune of ``converse_handlers``.

        The TTL is ``converse.timeout`` (default 300 s), with per-skill
        ``converse.skill_timeouts``. The holder of a non-expired
        ``response_mode`` is exempt (§2.1).
        """
        timeouts = self.config.get("skill_timeouts") or {}
        def_timeout = self.config.get("timeout", 300)
        session = round_session(message)
        now = time.time()
        holder = session.response_holder(now)
        session.converse_handlers = [
            h for h in session.converse_handlers
            if h["skill_id"] == holder
            or now - h["activated_at"] <= timeouts.get(h["skill_id"], def_timeout)]

    def match(self, utterances: List[str], lang: str, message: Message) -> Optional[IntentHandlerMatch]:
        """Return a Match for the skill that takes the utterance: the ``response_mode``
        holder first, then the first converse candidate that claims it."""
        with CONVERSE_PREPARE.measure():
            lang = standardize_lang(lang)
            # the round's session; this pipeline does not fold again (SESSION-2 §2.6)
            session = round_session(message)

            # we call flatten in case someone is sending the old style list of tuples
            utterances = flatten_list(utterances)

            # OVOS-CONVERSE-1 §4.1 step 1: prune before the §2.2 identity check below
            self._prune_converse_handlers(message)

            # note: this is sorted by priority already
            holder = session.response_holder()
            gr_skills = [skill_id for skill_id in self.get_active_skills(message, session=session)
                         if skill_id == holder]

        # check if any skill wants to capture utterance for self.get_response method
        for skill_id in gr_skills:
            if skill_id in (session.blacklisted_skills or []):
                LOG.debug(f"ignoring match, skill_id '{skill_id}' blacklisted by Session '{session.session_id}'")
                continue
            LOG.debug(f"utterance captured by skill.get_response method: {skill_id}")
            return IntentHandlerMatch(
                match_type=f"{skill_id}.converse.get_response",
                match_data={"utterances": utterances, "lang": lang},
                skill_id=skill_id,
                utterance=utterances[0],
                updated_session=session
            )

        # check if any skill wants to converse
        with CONVERSE_POLL.measure():
            candidates = self._collect_converse_skills(message, session=session)
        for skill_id in candidates:
            if skill_id in (session.blacklisted_skills or []):
                LOG.debug(f"ignoring match, skill_id '{skill_id}' blacklisted by Session '{session.session_id}'")
                continue
            LOG.debug(f"Attempting to converse with skill: {skill_id}")
            with CONVERSE_POLICY.measure():
                allowed = self._converse_allowed(skill_id)
            if allowed:
                return IntentHandlerMatch(
                    match_type="converse:skill",
                    match_data={"utterances": utterances, "lang": lang, "skill_id": skill_id},
                    skill_id=skill_id,
                    utterance=utterances[0],
                    updated_session=session
                )

        return None

    @staticmethod
    def handle_get_response_enable(message: Message):
        skill_id = message.data["skill_id"]
        session = round_session(message)
        session.enable_response_mode(skill_id)
        if session.session_id == "default":
            SessionManager.sync(message)

    @staticmethod
    def handle_get_response_disable(message: Message):
        skill_id = message.data["skill_id"]
        session = round_session(message)
        session.disable_response_mode(skill_id)
        if session.session_id == "default":
            SessionManager.sync(message)

    def handle_activate_skill_request(self, message: Message):
        # TODO imperfect solution - only a skill can activate itself
        # someone can forge this message and emit it raw, but in OpenVoiceOS all
        # skill messages should have skill_id in context, so let's make sure
        # this doesnt happen accidentally at very least
        skill_id = message.data['skill_id']
        if not is_handler_id(skill_id):
            LOG.warning(f"refusing to activate handler id {skill_id!r}: "
                        f"it cannot form a bus topic (OVOS-MSG-1 §2.1)")
            return
        source_skill = message.context.get("skill_id")
        # sync only when the request changed the session
        sess = self.activate_skill(skill_id, source_skill, message)
        if sess is not None and sess.session_id == "default":
            SessionManager.sync(message)

    def handle_deactivate_skill_request(self, message: Message):
        # TODO imperfect solution - only a skill can deactivate itself
        # someone can forge this message and emit it raw, but in ovos-core all
        # skill message should have skill_id in context, so let's make sure
        # this doesnt happen accidentally
        skill_id = message.data['skill_id']
        source_skill = message.context.get("skill_id") or skill_id
        # sync only when the request changed the session
        sess = self.deactivate_skill(skill_id, source_skill, message)
        if sess is not None and sess.session_id == "default":
            SessionManager.sync(message)

    def handle_get_active_skills(self, message: Message):
        """Reply with the converse-eligible skills."""
        # OVOS-CONVERSE-1 §3.2 pre-list-emission TTL prune (§9.1's second
        # boundary), so the reported list matches what a fresh poll would see.
        self._prune_converse_handlers(message)
        self.bus.emit(message.reply("intent.service.active_skills.reply",
                                    {"skills": self.get_active_skills(message)}))

    def handle_converse_active_list(self, message: Message):
        """Reply with the pruned ``converse_handlers`` of the request's session (OVOS-CONVERSE-1 §6.1)."""
        self._prune_converse_handlers(message)
        handlers = [{"skill_id": h["skill_id"], "activated_at": h["activated_at"]}
                    for h in round_session(message).converse_handlers]
        self.bus.emit(message.reply(SpecMessage.CONVERSE_ACTIVE_LIST_RESPONSE,
                                    {"converse_handlers": handlers}))

    def shutdown(self) -> None:
        self.bus.remove("converse:skill", self.handle_converse)
        self.bus.remove('intent.service.skills.deactivate', self.handle_deactivate_skill_request)
        self.bus.remove('intent.service.skills.activate', self.handle_activate_skill_request)
        self.bus.remove('intent.service.active_skills.get', self.handle_get_active_skills)
        self.bus.remove("skill.converse.get_response.enable", self.handle_get_response_enable)
        self.bus.remove("skill.converse.get_response.disable", self.handle_get_response_disable)
        self.bus.remove(SpecMessage.CONVERSE_ACTIVE_LIST, self.handle_converse_active_list)
