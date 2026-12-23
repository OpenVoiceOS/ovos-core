"""A bus topic built from an identifier that breaks OVOS-MSG-1 §2.1 must not
raise inside an utterance round.

``Message.serialize`` rejects such a topic when the bus emits it. The skill
ids come from the session carrier or from ``intent.service.skills.activate``,
and ``match_type`` comes from a pipeline plugin, so none of them is trusted.
"""
import unittest
from collections import defaultdict
from contextlib import contextmanager
from unittest.mock import MagicMock, patch

from ovos_bus_client.message import Message
from ovos_bus_client.session import Session, SessionManager
from ovos_plugin_manager.templates.pipeline import IntentHandlerMatch
from ovos_spec_tools import SpecMessage
from ovos_utils.fakebus import FakeBus
from ovos_utils.log import LOG

from ovos_core.intent_services.converse_service import ConverseService
from ovos_core.intent_services.dispatcher import IntentDispatcher
from ovos_core.intent_services.manifest import IntentManifest
from ovos_core.intent_services.service import IntentService
from ovos_core.intent_services.stop_service import StopService
from ovos_core.intent_services.working_session import open_round

BAD_IDS = ["bad id", "açao.skill", "a:b"]


@contextmanager
def _warnings():
    """The WARNING lines that the code logs inside the block."""
    lines = []
    with patch.object(LOG, "warning", side_effect=lambda msg, *a, **k: lines.append(str(msg))):
        yield lines


def _record_emits(bus: FakeBus) -> list:
    """Types of the Messages that the bus accepted, in order."""
    emitted = []
    emit = bus.emit

    def recording_emit(message):
        emit(message)
        emitted.append(message.msg_type)

    bus.emit = recording_emit
    return emitted


def _converse_service() -> ConverseService:
    svc = ConverseService.__new__(ConverseService)
    svc.bus = FakeBus()
    svc.config = {}
    svc._consecutive_activations = {}
    return svc


def _stop_service() -> StopService:
    svc = StopService.__new__(StopService)
    svc.bus = FakeBus()
    svc.config = {}
    svc._locale = MagicMock()
    svc._legacy = MagicMock()
    svc._pre_drain = {}
    svc._stop_listeners = set()
    return svc


def _intent_service(bus: FakeBus, matchers) -> IntentService:
    """A real IntentService with the plugin machinery stubbed and ``matchers`` as its pipeline."""
    svc = IntentService.__new__(IntentService)
    svc.bus = bus
    svc.config = {}
    svc.pipeline_plugins = {}
    svc._deactivations = defaultdict(list)
    svc.status = MagicMock()
    for attr, transform in (("utterance_plugins", lambda utt, ctx: (utt, ctx)),
                            ("metadata_plugins", lambda ctx: ctx),
                            ("intent_plugins", lambda intent: intent)):
        plugins = MagicMock()
        plugins.transform.side_effect = transform
        setattr(svc, attr, plugins)
    typed_slots = MagicMock()
    typed_slots.transform.return_value = None
    svc.typed_slots_plugins = typed_slots
    svc.disambiguate_lang = lambda m: "en-US"
    svc.intent_manifest = IntentManifest(bus)
    svc.intent_dispatcher = IntentDispatcher(
        bus, timeout=0, on_terminal=svc._emit_utterance_handled)
    svc.get_pipeline = lambda session: matchers
    return svc


class InvalidTopicTestCase(unittest.TestCase):
    def setUp(self):
        SessionManager.sessions.clear()
        SessionManager.reset_default_session()
        SessionManager.bus = None

    tearDown = setUp


class TestActivateRequest(InvalidTopicTestCase):
    def _activate(self, svc, sess, skill_id):
        msg = Message("intent.service.skills.activate", {"skill_id": skill_id},
                      {"session": sess.serialize(), "utterance_id": "uid-1"})
        open_round(msg, sess)
        svc.handle_activate_skill_request(msg)

    def test_invalid_ids_leave_the_session_unchanged(self):
        svc = _converse_service()
        emitted = _record_emits(svc.bus)
        sess = Session("s1")
        for bad in ["", *BAD_IDS, 5]:
            with self.subTest(skill_id=bad), _warnings() as logs:
                self._activate(svc, sess, bad)
                self.assertEqual(sum(repr(bad) in line for line in logs), 1)
            self.assertEqual(sess.converse_handlers, [])
            self.assertEqual(sess.active_handlers, [])
        self.assertEqual(emitted, [])

    def test_valid_id_is_added(self):
        svc = _converse_service()
        sess = Session("s1")
        self._activate(svc, sess, "bad id")
        self._activate(svc, sess, "good.skill")
        self.assertEqual([h["skill_id"] for h in sess.converse_handlers], ["good.skill"])
        self.assertEqual([h["skill_id"] for h in sess.active_handlers], ["good.skill"])


def _carrier(converse=(), active=()) -> Session:
    sess = Session("s1")
    sess.converse_handlers = [{"skill_id": s, "activated_at": 1.0} for s in converse]
    sess.active_handlers = [{"skill_id": s, "activated_at": 1.0} for s in active]
    return sess


class TestPingRounds(InvalidTopicTestCase):
    def test_converse_ping_skips_the_invalid_ids(self):
        svc = _converse_service()
        emitted = _record_emits(svc.bus)
        sess = _carrier(converse=["bad id", "good.skill", "", "a:b"])
        msg = Message("converse:ping", {}, {"session": sess.serialize(), "utterance_id": "u"})
        open_round(msg, sess)
        with _warnings() as logs:
            svc._collect_converse_skills(msg, sess)
        self.assertIn("ovos.converse.ping", emitted)
        self.assertEqual(emitted.count("good.skill.converse.ping"), 1)
        self.assertEqual([t for t in emitted if t.endswith(".converse.ping")],
                         ["ovos.converse.ping", "good.skill.converse.ping"])
        for bad in ("bad id", "", "a:b"):
            self.assertEqual(sum(repr(bad) in line for line in logs), 1)

    def test_converse_request_goes_to_a_valid_id(self):
        svc = _converse_service()
        emitted = _record_emits(svc.bus)
        sess = Session("s1")
        msg = Message("converse:skill", {"skill_id": "good.skill", "utterances": ["hi"]},
                      {"session": sess.serialize(), "utterance_id": "u"})
        open_round(msg, sess)
        svc.handle_converse(msg)
        self.assertIn("good.skill.converse.request", emitted)

    def test_converse_request_to_an_invalid_id_is_not_emitted(self):
        svc = _converse_service()
        emitted = _record_emits(svc.bus)
        sess = Session("s1")
        msg = Message("converse:skill", {"skill_id": "bad id", "utterances": ["hi"]},
                      {"session": sess.serialize(), "utterance_id": "u"})
        open_round(msg, sess)
        with _warnings() as logs:
            svc.handle_converse(msg)
        self.assertFalse([t for t in emitted if t.endswith(".converse.request")])
        self.assertTrue(any("'bad id'" in line for line in logs))

    def test_stop_ping_skips_the_invalid_ids(self):
        svc = _stop_service()
        emitted = _record_emits(svc.bus)
        sess = _carrier(active=["bad id", "good.skill", "", "a:b"])
        msg = Message("stop:ping", {}, {"session": sess.serialize(), "utterance_id": "u"})
        open_round(msg, sess)
        StopService._warned_legacy_ping = True
        with _warnings() as logs:
            svc._collect_stop_skills(msg)
        self.assertEqual([t for t in emitted if t.endswith(".stop.ping")],
                         ["ovos.stop.ping", "good.skill.stop.ping"])
        for bad in ("bad id", "a:b"):
            self.assertEqual(sum(repr(bad) in line for line in logs), 1)

    def test_next_utterance_of_the_session_is_served(self):
        bus = FakeBus()
        emitted = _record_emits(bus)
        converse = ConverseService.__new__(ConverseService)
        converse.bus = bus
        converse.config = {}
        converse._consecutive_activations = {}

        def matcher(utterances, lang, message):
            converse._collect_converse_skills(message)
            return None

        svc = _intent_service(bus, [("converse-test", matcher)])
        sess = _carrier(converse=["bad id", "good.skill"])
        for _ in range(2):
            msg = Message("recognizer_loop:utterance", {"utterances": ["hello"]},
                          {"session": sess.serialize()})
            svc.handle_utterance(msg)
        self.assertEqual(emitted.count("good.skill.converse.ping"), 2)
        self.assertEqual(emitted.count(SpecMessage.UTTERANCE_HANDLED), 2)


class TestDispatchTopic(InvalidTopicTestCase):
    def _drive(self, match_type):
        bus = FakeBus()
        emitted = _record_emits(bus)
        fallback = MagicMock(return_value=None)
        match = IntentHandlerMatch(match_type=match_type, match_data={},
                                   skill_id="skill.x", utterance="hello")
        svc = _intent_service(bus, [("fake-high", lambda utt, lang, msg: match),
                                    ("fake-low", fallback)])
        svc.handle_utterance(Message("recognizer_loop:utterance",
                                     {"utterances": ["hello"]}, {}))
        return emitted, fallback

    def test_invalid_match_type_is_discarded_and_the_next_matcher_runs(self):
        for match_type in ("skill.x:my intent", "skill.x:ação"):
            with self.subTest(match_type=match_type), _warnings() as logs:
                emitted, fallback = self._drive(match_type)
            fallback.assert_called_once()
            self.assertNotIn(match_type, emitted)
            self.assertNotIn("skill.x.activate", emitted)
            self.assertIn(SpecMessage.INTENT_UNMATCHED, emitted)
            self.assertEqual(emitted.count(SpecMessage.UTTERANCE_HANDLED), 1)
            self.assertTrue(any("fake-high" in line and repr(match_type) in line
                                for line in logs))

    def test_valid_match_type_is_dispatched(self):
        emitted, fallback = self._drive("skill.x:my_intent")
        fallback.assert_not_called()
        self.assertIn("skill.x:my_intent", emitted)
        self.assertNotIn(SpecMessage.INTENT_UNMATCHED, emitted)


if __name__ == "__main__":
    unittest.main()
