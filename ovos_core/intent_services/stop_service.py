from os.path import dirname, join
from threading import Event
from typing import Optional, Dict, List, NamedTuple, Set, Tuple, Union

from ovos_bus_client.client import MessageBusClient
from ovos_bus_client.handler import HandlerLifecycle
from ovos_bus_client.message import Message
from ovos_bus_client.session import Session, SessionManager, UtteranceState

from ovos_config.config import Configuration
from ovos_plugin_manager.templates.pipeline import ConfidenceMatcherPipeline, IntentHandlerMatch
from ovos_spec_tools import LocaleResources, SpecMessage
from ovos_utils import flatten_list
from ovos_utils.fakebus import FakeBus
from ovos_utils.log import LOG
from ovos_utils.parse import match_one

from ovos_core.intent_services.stop_service_legacy import _LegacyStopBridge
from ovos_core.version import VERSION_MAJOR

#: Removal is scheduled for the next major release; derived from version.py so
#: the deprecation notice never goes stale.
_LEGACY_PING_REMOVAL_VERSION = f"{VERSION_MAJOR + 1}.0.0"


class PreDrainSnapshot(NamedTuple):
    """What a targeted stop saw before ``match()`` drained the session copy.

    Recorded in ``match()`` under ``(utterance_id, skill_id)`` and popped in
    ``handle_stop_confirmation``, which cannot read either field from the
    drained session. The key is the round, so a new utterance in the same
    session cannot evict the snapshot of a stop that still runs.
    """
    was_active: bool
    utt_state: UtteranceState


class StopService(ConfidenceMatcherPipeline):
    """Stop pipeline plugin (OVOS-STOP-1).

    A stop utterance gives one of two Matches:

    - a targeted stop on ``<skill_id>:stop`` (§2, §3.1), for the most recent
      active handler that the §4 ping-pong finds stoppable, or the most
      recent candidate when none answers (§4.1 step 5);
    - a global stop on ``<pipeline_id>:global_stop`` (§5), for the "stop
      everything" vocabulary (§3.2) or for a stop with no active handler
      (§4.1 step 1). When the blacklist removes every candidate, the plugin
      declines.

    ``Match.updated_session`` carries the session drain (§5.2/§6).
    """

    #: OVOS-STOP-1 §3.1 shared identity. Every confidence tier reports the same
    #: ``pipeline_id`` so the global-stop handler binds a single topic across
    #: tiers and exactly one ``ovos.stop`` broadcast is emitted per event.
    pipeline_id = "ovos-stop-pipeline-plugin"

    #: one-shot guard for the legacy per-skill ping deprecation notice
    _warned_legacy_ping = False

    def __init__(self, bus: Optional[Union[MessageBusClient, FakeBus]] = None,
                 config: Optional[Dict] = None) -> None:
        config = config or Configuration().get("skills", {}).get("stop") or {}
        bus = bus or FakeBus()
        ConfidenceMatcherPipeline.__init__(self, config=config, bus=bus)
        self._locale = LocaleResources(skill_locale=join(dirname(__file__), "locale"))
        # §5 global-stop dispatch target; bound once, shared across tiers (§3.1).
        self.bus.on(f"{self.pipeline_id}:global_stop", self.handle_global_stop)
        # §9.5 end-marker: the only eviction of stale `_pre_drain` entries
        self.bus.on(SpecMessage.UTTERANCE_HANDLED.value, self._on_utterance_handled)
        self._legacy = _LegacyStopBridge(self)
        #: (utterance_id, skill_id) -> PreDrainSnapshot, set by `_targeted_stop`
        #: and consumed once by `handle_stop_confirmation`
        self._pre_drain: Dict[Tuple[str, str], PreDrainSnapshot] = {}
        #: skill_ids with a permanent `<skill_id>.stop.response` listener
        #: already bound (see `_targeted_stop`).
        self._stop_listeners: Set[str] = set()

    def handle_global_stop(self, message: Message) -> None:
        """OVOS-STOP-1 §5.3: emit the one ``ovos.stop`` broadcast.

        HandlerLifecycle gives the orchestrator the §8 terminal of the dispatch.
        """
        with HandlerLifecycle(self.bus, message,
                              skill_id=self.pipeline_id,
                              data={"name": "StopService.handle_global_stop"}):
            self.bus.emit(message.forward(SpecMessage.STOP.value))

    @staticmethod
    def get_active_skills(message: Optional[Message] = None) -> List[str]:
        """Active skill ids in the OVOS-PIPELINE-1 §7.1 recency order: newest
        ``activated_at`` first, ties by position in the list (the sort is stable)."""
        session = SessionManager.get(message)
        handlers = sorted(session.active_handlers,
                          key=lambda h: h.get("activated_at") or 0,
                          reverse=True)
        return [h["skill_id"] for h in handlers]

    @staticmethod
    def get_response_mode_holder(message: Optional[Message] = None) -> Optional[str]:
        """The skill that holds the session's ``response_mode`` (OVOS-CONVERSE-1 §2.2), if any.

        ``get_response`` sets this field with no ``active_handlers`` entry.
        """
        session = SessionManager.get(message)
        rm = session.response_mode
        return rm.get("skill_id") if rm else None

    def _stop_candidates(self, message: Message) -> List[str]:
        """OVOS-STOP-1 §4.1 stop candidates: the ``response_mode`` holder first,
        then ``active_handlers`` by recency.

        Blacklisted skills (§6.3) and this plugin's own ``pipeline_id`` are left out.
        """
        sess = SessionManager.get(message)
        blacklisted = sess.blacklisted_skills or []
        candidates: List[str] = []
        holder = self.get_response_mode_holder(message)
        for skill_id in [holder] + self.get_active_skills(message):
            if skill_id and skill_id not in candidates \
                    and skill_id not in blacklisted \
                    and skill_id != self.pipeline_id:
                candidates.append(skill_id)
        return candidates

    def _has_active_handler(self, message: Message) -> bool:
        """OVOS-STOP-1 §4.1 step 1: whether a skill other than this plugin holds
        the ``response_mode`` or an ``active_handlers`` entry. The §6.3 blacklist is not applied."""
        holder = self.get_response_mode_holder(message)
        return any(skill_id and skill_id != self.pipeline_id
                   for skill_id in [holder] + self.get_active_skills(message))

    def _global_stop_denied(self, sess) -> bool:
        """The session blacklists ``<pipeline_id>:global_stop`` (OVOS-STOP-1 §6.3),
        or this plugin's id (the orchestrator refuses its Match, OVOS-PIPELINE-1 §5.3)."""
        return f"{self.pipeline_id}:global_stop" in (sess.blacklisted_intents or []) or \
            self.pipeline_id in (sess.blacklisted_skills or [])

    def _collect_stop_skills(self, message: Message) -> List[str]:
        """OVOS-STOP-1 §4 ping-pong: ask each active skill whether it can
        stop, wait up to 0.5s (§4.1), and return the stoppable ones in
        recency order. Falls back to all active skills if none confirm."""
        want_stop = []
        skill_ids = []

        active_skills = self._stop_candidates(message)

        if not active_skills:
            return want_stop

        event = Event()

        # the round is named by context.utterance_id (OVOS-PIPELINE-1 §9.1.1),
        # which the ping and the pong both carry
        round_uid = message.context.get("utterance_id")
        round_session_id = SessionManager.get(message).session_id

        def handle_ack(msg: Message) -> None:
            """Record a skill's stop-ping pong, and signal ``event`` once
            every active skill has answered."""
            skill_id = msg.data.get("skill_id")
            if not skill_id:
                return  # guard against malformed pong messages

            # discard a pong from another lifecycle or session; an unnamed round
            # (a caller that did not enter through the orchestrator) accepts every lifecycle
            if round_uid is not None and \
                    msg.context.get("utterance_id") != round_uid:
                LOG.debug(f"discarding stale stop pong from '{skill_id}': "
                          f"utterance_id {msg.context.get('utterance_id')!r} "
                          f"does not match round {round_uid!r}")
                return
            ack_sess = Session.from_message(msg) if "session" in msg.context else None
            if ack_sess and ack_sess.session_id != round_session_id:
                LOG.debug(f"discarding cross-session stop pong from '{skill_id}': "
                          f"session {ack_sess.session_id!r} does not match "
                          f"round session {round_session_id!r}")
                return

            # §4.2: only a boolean true `can_handle` makes the responder stoppable
            if all((skill_id not in want_stop,
                    msg.data.get("can_handle") is True,
                    skill_id in active_skills)):
                want_stop.append(skill_id)

            if skill_id not in skill_ids:  # track which answer we got
                skill_ids.append(skill_id)

            if all(s in skill_ids for s in active_skills):
                # all skills answered the ping!
                event.set()

        # SpecMessage.STOP_PONG.value == "ovos.stop.pong"; the NamespaceTranslator
        # SPEC_TO_LEGACY entry maps it to the literal "skill.stop.pong" every
        # skill (ovos-workshop) actually emits, and mirrors it onto this topic
        # on receipt — so listening on the spec constant still catches the
        # legacy emission (verified against the installed translator).
        self.bus.on(SpecMessage.STOP_PONG.value, handle_ack)
        try:
            # §4.1 step 2 / §4.2: one broadcast, derived with `reply` from the utterance Message
            self.bus.emit(message.reply(SpecMessage.STOP_PING.value))
            # Pre-spec compatibility: skills that predate the broadcast only
            # answer their own `<skill_id>.stop.ping`. Dropped in ovos-core
            # `_LEGACY_PING_REMOVAL_VERSION`.
            if not StopService._warned_legacy_ping:
                StopService._warned_legacy_ping = True
                LOG.warning(
                    "Emitting the pre-STOP-1 per-skill '<skill_id>.stop.ping' "
                    "alongside the 'ovos.stop.ping' broadcast for backward "
                    f"compatibility; removed in ovos-core "
                    f"{_LEGACY_PING_REMOVAL_VERSION}. Migrate skills to "
                    "subscribe to 'ovos.stop.ping'.")
            for skill_id in active_skills:
                self.bus.emit(message.forward(f"{skill_id}.stop.ping",
                                              {"skill_id": skill_id}))

            # wait for all skills to acknowledge they can stop
            event.wait(timeout=0.5)
        finally:
            self.bus.remove(SpecMessage.STOP_PONG.value, handle_ack)

        if not want_stop:
            return active_skills
        # §4.1: pongs arrive in any order, so select by the recency order of `active_skills`
        return sorted(want_stop, key=active_skills.index)

    def handle_stop_confirmation(self, message: Message) -> None:
        """Emit the kill signals that a confirmed targeted stop owes.

        The audio stop is not among them: ``_targeted_stop`` sends it before
        the dispatch, so that the skill's spoken confirmation is not dropped.

        The §8 terminal is the orchestrator's (STOP-1 §4.3). The listener is
        bound once per skill_id, so a response with no ``(utterance_id,
        skill_id)`` snapshot is ignored.
        """
        skill_id = (message.data.get("skill_id") or
                    message.context.get("skill_id") or
                    message.msg_type.split(".stop.response")[0])
        utt_id = message.context.get("utterance_id")
        if not utt_id:
            # no round to correlate with; `_targeted_stop` recorded no snapshot
            return
        snapshot = self._pre_drain.pop((utt_id, skill_id), None)
        if snapshot is None:
            return  # no pending targeted stop for this (round, skill) pair
        if 'error' in message.data:
            LOG.error(f"{skill_id}: {message.data['error']}")
        elif message.data.get('result', False):
            if snapshot.utt_state == UtteranceState.RESPONSE:
                LOG.debug("Forcing get_response timeout")
                # force-kill any ongoing get_response - see @killable_event decorator (ovos-workshop)
                self.bus.emit(message.reply("mycroft.skills.abort_question", {"skill_id": skill_id}))
            if snapshot.was_active:
                LOG.debug("Forcing converse timeout")
                # force-kill any ongoing converse - see @killable_event decorator (ovos-workshop)
                self.bus.emit(message.reply("ovos.skills.converse.force_timeout", {"skill_id": skill_id}))

    def _on_utterance_handled(self, message: Message) -> None:
        """Drop the snapshots of a finished round (§9.5 end-marker).

        An answered stop is popped by ``handle_stop_confirmation`` before
        this. What remains belongs to a Match that was never dispatched or
        never answered.
        """
        utt_id = message.context.get("utterance_id")
        if not utt_id:
            return
        for key in [k for k in self._pre_drain if k[0] == utt_id]:
            self._pre_drain.pop(key, None)

    def _targeted_unless_blacklisted(self, stoppable: List[str], utterance: str,
                                     sess: Session, message: Message) -> Optional[IntentHandlerMatch]:
        """Targeted stop for the first ``stoppable`` skill (recency order) whose
        ``<skill_id>:stop`` is not in ``blacklisted_intents`` (§6.3); ``None``
        when none survives (§4.1)."""
        blacklisted = sess.blacklisted_intents or []
        for skill_id in stoppable:
            if f"{skill_id}:stop" not in blacklisted:
                return self._targeted_stop(skill_id, utterance, sess, message)
        return None

    def _targeted_stop(self, skill_id: str, utterance: str,
                       sess: Session, message: Message) -> IntentHandlerMatch:
        """Build the OVOS-STOP-1 §2 targeted ``<skill_id>:stop`` Match.

        ``Match.updated_session`` is a copy of the session without the target
        in ``active_handlers`` and ``response_mode`` (§6.1/§6.2). The live
        ``sess`` is not changed: the orchestrator may still discard the Match.
        The snapshot and the ``.stop.response`` listener set here are plugin
        bookkeeping, which OVOS-PIPELINE-1 §4.2 permits in ``match()``.
        """
        LOG.debug(f"Telling skill to stop: {skill_id}")
        utt_id = message.context.get("utterance_id")
        if not utt_id:
            # a caller that did not enter through the orchestrator: the stop
            # still dispatches, without the get_response/converse kill signals
            LOG.debug(f"no utterance_id on the stop Match for '{skill_id}'; "
                      f"skipping the pre-drain snapshot")
        else:
            # read before the drain
            self._pre_drain[(utt_id, skill_id)] = PreDrainSnapshot(
                was_active=sess.is_active(skill_id),
                utt_state=(UtteranceState.RESPONSE
                           if sess.response_mode and sess.response_mode.get("skill_id") == skill_id
                           else UtteranceState.INTENT),
            )
            # Only a round the orchestrator dispatches carries an utterance_id: a
            # read-only probe (`intent.service.intent.get`) must not stop speech.
            # Before the dispatch, never after: the audio service drops the
            # speech it holds when the stop arrives, the spoken confirmation of
            # the skill included. Sent whether or not speech is playing.
            # SpecMessage.AUDIO_STOP.value == "ovos.audio.stop"; the translator
            # mirrors it onto the legacy "mycroft.audio.speech.stop".
            self.bus.emit(message.forward(SpecMessage.AUDIO_STOP.value, {"skill_id": skill_id}))
        if skill_id not in self._stop_listeners:
            self._stop_listeners.add(skill_id)
            self.bus.on(f"{skill_id}.stop.response", self.handle_stop_confirmation)
        drained = Session.deserialize(sess.serialize())
        drained.disable_response_mode(skill_id)
        drained.deactivate_skill(skill_id)
        return IntentHandlerMatch(
            match_type=f"{skill_id}:stop",
            match_data={"skill_id": skill_id},
            updated_session=drained,
            utterance=utterance,
            skill_id=skill_id,
        )

    def _global_stop(self, utterance: str, sess: Session) -> IntentHandlerMatch:
        """Build the OVOS-STOP-1 §5 global ``<pipeline_id>:global_stop`` Match.

        ``Match.updated_session`` is a copy of the session with ``active_handlers``,
        ``converse_handlers`` and ``response_mode`` cleared (§5.2).
        """
        LOG.info(f"Emitting global stop, {len(sess.active_handlers)} active skills")
        drained = Session.deserialize(sess.serialize())
        drained.active_handlers = []
        drained.converse_handlers = []
        drained.clear_response_mode()
        return IntentHandlerMatch(
            match_type=f"{self.pipeline_id}:global_stop",
            match_data={},
            updated_session=drained,
            utterance=utterance,
            skill_id=self.pipeline_id,
        )

    def match_high(self, utterances: List[str], lang: str, message: Message) -> Optional[IntentHandlerMatch]:
        """High-confidence stop match: exact stop vocabulary only (§4/§5).

        Explicit ``global_stop`` vocabulary (or bare ``stop`` with no active
        skills) yields a §5 global stop; a bare ``stop`` with active skills
        runs the §4 cascade and yields a targeted ``<skill_id>:stop`` for the
        recency-selected stoppable skill.
        """
        sess = SessionManager.get(message)

        # we call flatten in case someone is sending the old style list of tuples
        utterance = flatten_list(utterances)[0]

        # ``stop_exact.voc`` holds the stop words that are also a common word, such
        # as "para" in Portuguese: in ``stop.voc`` they would match in a sentence
        is_stop = self._locale.voc_match(utterance, 'stop', lang, exact=True) or \
                  self._locale.voc_match(utterance, 'stop_exact', lang, exact=True)
        is_global_stop = self._locale.voc_match(utterance, 'global_stop', lang, exact=True) or \
                         (is_stop and not self._has_active_handler(message))

        if is_global_stop:
            if self._global_stop_denied(sess):
                return None
            return self._global_stop(utterance, sess)

        if is_stop:
            # check if any skill can stop (§4 cascade)
            return self._targeted_unless_blacklisted(
                self._collect_stop_skills(message), utterance, sess, message)

        return None

    def match_medium(self, utterances: List[str], lang: str, message: Message) -> Optional[IntentHandlerMatch]:
        """Medium-confidence stop match: fuzzy ``stop``/``global_stop``
        vocabulary, delegated to ``match_low`` for the actual dispatch."""
        # we call flatten in case someone is sending the old style list of tuples
        utterance = flatten_list(utterances)[0]

        # ``stop_medium.voc`` holds stop phrases that begin with a word of
        # ``stop_exact.voc``: like that word, they are the whole utterance
        if not (self._locale.voc_match(utterance, 'stop', lang, exact=False) or
                self._locale.voc_match(utterance, 'stop_medium', lang, exact=True) or
                self._locale.voc_match(utterance, 'global_stop', lang, exact=False)):
            return None
        return self.match_low(utterances, lang, message)

    def match_low(self, utterances: List[str], lang: str, message: Message) -> Optional[IntentHandlerMatch]:
        """Fuzzy stop match above ``min_conf`` (default 0.5), with the
        §4 cascade for the targeted stop.

        Global-stop vocabulary gives the §5 global stop before the cascade,
        unless the session blacklists the global stop. No active handler
        also gives the global stop (§4.1 step 1).
        """
        sess = SessionManager.get(message)
        # we call flatten in case someone is sending the old style list of tuples
        utterance = flatten_list(utterances)[0]

        stop_vocs = self._locale.voc_list('stop', lang)
        if not stop_vocs:
            return None

        if self._locale.voc_match(utterance, 'stop_exact', lang, exact=True) or \
                self._locale.voc_match(utterance, 'stop_medium', lang, exact=True):
            conf = 1.0
        else:
            conf = match_one(utterance, stop_vocs)[1]
        if len(self.get_active_skills(message)) > 0:
            conf += 0.1
        conf = round(min(conf, 1.0), 3)

        if conf < self.config.get("min_conf", 0.5):
            return None

        if not self._global_stop_denied(sess) and \
                self._locale.voc_match(utterance, 'global_stop', lang, exact=False):
            return self._global_stop(utterance, sess)

        # check if any skill can stop (§4 cascade)
        stoppable = self._collect_stop_skills(message)
        if stoppable:
            return self._targeted_unless_blacklisted(stoppable, utterance, sess, message)

        # every candidate was filtered out, and the utterance is not global-stop vocabulary (§4.1)
        if self._has_active_handler(message) and \
                not self._locale.voc_match(utterance, 'global_stop', lang, exact=False):
            return None
        # no candidates at all (§4.1 step 1) -> §5 global stop
        if self._global_stop_denied(sess):
            return None
        return self._global_stop(utterance, sess)

    def shutdown(self) -> None:
        """Remove bus listeners registered by this service."""
        self.bus.remove(f"{self.pipeline_id}:global_stop", self.handle_global_stop)
        self.bus.remove(SpecMessage.UTTERANCE_HANDLED.value, self._on_utterance_handled)
        for skill_id in self._stop_listeners:
            self.bus.remove(f"{skill_id}.stop.response", self.handle_stop_confirmation)
        self._stop_listeners.clear()
        self._legacy.shutdown()
