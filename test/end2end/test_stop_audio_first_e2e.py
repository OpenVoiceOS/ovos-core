"""End-to-end order of the audio stop in a targeted stop.

ovos-audio drops every speech request that arrived before an ``ovos.audio.stop``.
A targeted stop therefore sends exactly one audio stop before ``<skill_id>:stop``
reaches the skill, whether or not speech is playing, and none afterwards: a later
one would drop the spoken confirmation of the skill.
"""
import time
from unittest import TestCase

from ovos_bus_client.message import Message
from ovos_bus_client.session import Session
from ovos_spec_tools import SpecMessage
from ovos_utils import create_daemon
from ovos_utils.log import LOG

from ovoscope import get_minicroft

from .test_stop_spec_e2e import _wait_for_active_skill, PIPELINE_ID

SPEC_UTTERANCE = SpecMessage.UTTERANCE.value
AUDIO_STOP = SpecMessage.AUDIO_STOP.value
LEGACY_AUDIO_STOP = "mycroft.audio.speech.stop"
STOP_CLASS = {AUDIO_STOP, LEGACY_AUDIO_STOP, SpecMessage.STOP.value, "mycroft.stop"}
SPEAK_TOPICS = ("speak", SpecMessage.SPEAK.value)
CONFIRMATION = "stopped, as a skill with a stop dialog would say"


class _Recorder:
    """Records every message that crosses the bus, in order."""

    def __init__(self, bus):
        self.bus = bus
        self.messages = []
        bus.on("message", self._on_message)

    def _on_message(self, raw):
        self.messages.append(Message.deserialize(raw))

    def stop(self):
        self.bus.remove("message", self._on_message)

    def index(self, topics, start=0, utterance=None):
        topics = {topics} if isinstance(topics, str) else set(topics)
        for i in range(start, len(self.messages)):
            m = self.messages[i]
            if m.msg_type in topics and (utterance is None or m.data.get("utterance") == utterance):
                return i
        raise AssertionError(f"none of {sorted(topics)} on the bus")

    def count(self, topics, start=0):
        return sum(1 for m in self.messages[start:] if m.msg_type in topics)


class TestTargetedStopAudioFirst(TestCase):
    skill_id = "ovos-skill-count.openvoiceos"

    def setUp(self):
        LOG.set_level("DEBUG")

    def tearDown(self):
        LOG.set_level("CRITICAL")

    def _stop_round(self, is_speaking):
        minicroft = get_minicroft([self.skill_id], modernize=True, emit_legacy=True)
        try:
            session = Session("123")
            session.lang = "en-US"
            session.pipeline = ["ovos-stop-pipeline-plugin-high",
                                "ovos-padatious-pipeline-plugin-high"]

            def make_it_count():
                minicroft.bus.emit(Message(
                    SPEC_UTTERANCE,
                    {"utterances": ["count to infinity"], "lang": session.lang},
                    {"session": session.serialize(), "source": "A", "destination": "B"}))

            create_daemon(make_it_count)
            live = _wait_for_active_skill(minicroft.bus, session.session_id, self.skill_id)
            live.is_speaking = is_speaking

            # the skill confirms its stop by speaking, as a skill with a stop dialog does
            def confirm(message):
                minicroft.bus.emit(message.forward("speak", {"utterance": CONFIRMATION}))

            minicroft.bus.on(f"{self.skill_id}:stop", confirm)
            recorder = _Recorder(minicroft.bus)
            stop = Message(SPEC_UTTERANCE,
                           {"utterances": ["stop"], "lang": live.lang},
                           {"session": live.serialize(), "source": "A", "destination": "B"})
            minicroft.bus.emit(stop)
            self._wait(lambda: any(m.msg_type == f"{self.skill_id}.stop.response"
                                   for m in recorder.messages))
            recorder.stop()
            return recorder
        finally:
            minicroft.stop()

    @staticmethod
    def _wait(predicate, timeout=20):
        end = time.monotonic() + timeout
        while not predicate():
            if time.monotonic() > end:
                raise TimeoutError("the stop round did not finish")
            time.sleep(0.05)

    def _assert_round(self, is_speaking):
        rec = self._stop_round(is_speaking)
        start = max(i for i, m in enumerate(rec.messages)
                    if m.msg_type == SPEC_UTTERANCE and m.data.get("utterances") == ["stop"])

        audio = rec.index(AUDIO_STOP, start)
        dispatch = rec.index(f"{self.skill_id}:stop", start)
        speak = rec.index(SPEAK_TOPICS, dispatch, utterance=CONFIRMATION)
        response = rec.index(f"{self.skill_id}.stop.response", start)
        self.assertLess(audio, dispatch)
        self.assertLess(dispatch, speak)
        self.assertLess(speak, response)

        # one audio stop for the round, and no stop-class message after the dispatch
        self.assertEqual(rec.count({AUDIO_STOP}, start), 1)
        self.assertLessEqual(rec.count({LEGACY_AUDIO_STOP}, start), 1)
        self.assertEqual(rec.count(STOP_CLASS - {AUDIO_STOP, LEGACY_AUDIO_STOP}, start), 0)
        self.assertEqual(rec.count(STOP_CLASS, dispatch), 0)

        # the audio stop is the forward of the utterance message
        sent = rec.messages[audio]
        self.assertEqual(sent.context["source"], "A")
        self.assertEqual(sent.context["destination"], "B")
        self.assertEqual(sent.context["session"]["session_id"], "123")
        self.assertEqual(sent.context["utterance_id"],
                         rec.messages[dispatch].context["utterance_id"])
        self.assertEqual(sent.data, {"skill_id": self.skill_id})

    def test_audio_stop_precedes_dispatch_while_speaking(self):
        self._assert_round(is_speaking=True)

    def test_audio_stop_precedes_dispatch_while_not_speaking(self):
        self._assert_round(is_speaking=False)


class TestGlobalStopAudio(TestCase):
    def test_global_stop_has_one_broadcast_and_no_audio_stop(self):
        minicroft = get_minicroft([], modernize=False, emit_legacy=False)
        try:
            session = Session("123")
            session.lang = "en-US"
            session.pipeline = ["ovos-stop-pipeline-plugin-high"]
            recorder = _Recorder(minicroft.bus)
            minicroft.bus.emit(Message(SPEC_UTTERANCE,
                                       {"utterances": ["stop"], "lang": session.lang},
                                       {"session": session.serialize()}))
            TestTargetedStopAudioFirst._wait(
                lambda: recorder.count({SpecMessage.UTTERANCE_HANDLED.value}) >= 1)
            recorder.stop()
            self.assertEqual(recorder.count({SpecMessage.STOP.value}), 1)
            self.assertEqual(recorder.count({AUDIO_STOP, LEGACY_AUDIO_STOP}), 0)
            self.assertLess(recorder.index(f"{PIPELINE_ID}:global_stop"),
                            recorder.index(SpecMessage.STOP.value))
        finally:
            minicroft.stop()


HIGH = "ovos-stop-pipeline-plugin-high"
MEDIUM = "ovos-stop-pipeline-plugin-medium"
LOW = "ovos-stop-pipeline-plugin-low"
PROBE_EXCLUDED = ["converse"]


class TestProbeAndBlacklist(TestCase):
    """A probe never stops speech; a blacklisted stop intent is no candidate."""
    skill_id = "ovos-skill-count.openvoiceos"

    def setUp(self):
        LOG.set_level("DEBUG")
        self.minicroft = get_minicroft([self.skill_id], modernize=True, emit_legacy=True)
        self.addCleanup(self.minicroft.stop)
        self.addCleanup(LOG.set_level, "CRITICAL")
        self.session = Session("123")
        self.session.lang = "en-US"
        self.session.pipeline = [HIGH, "ovos-padatious-pipeline-plugin-high"]

    def _activate(self):
        bus = self.minicroft.bus
        create_daemon(lambda: bus.emit(Message(
            SPEC_UTTERANCE, {"utterances": ["count to infinity"], "lang": "en-US"},
            {"session": self.session.serialize(), "source": "A", "destination": "B"})))
        live = _wait_for_active_skill(bus, "123", self.skill_id)
        live.pipeline = [HIGH, MEDIUM, LOW]
        live.is_speaking = True
        return live

    def _probe_replies(self, live, utterance):
        bus = self.minicroft.bus
        recorder = _Recorder(bus)
        bus.emit(Message("intent.service.intent.get",
                         {"utterance": utterance, "lang": "en-US",
                          "exclude_pipeline": PROBE_EXCLUDED},
                         {"session": live.serialize(), "lang": "en-US"}))
        TestTargetedStopAudioFirst._wait(
            lambda: recorder.count({"intent.service.intent.reply"}) >= 1)
        recorder.stop()
        return recorder

    def test_probe_sends_no_audio_stop_at_any_tier(self):
        live = self._activate()
        for utterance, matched_skill_id in [("stop", self.skill_id),
                                          ("please stop the music now", self.skill_id),
                                          ("go north", self.skill_id)]:
            with self.subTest(utterance=utterance):
                rec = self._probe_replies(live, utterance)
                reply = rec.messages[rec.index("intent.service.intent.reply")]
                intent = reply.data["intent"]
                self.assertEqual(intent["skill_id"], matched_skill_id)
                self.assertEqual(rec.count(STOP_CLASS), 0)

    def test_skill_will_match_sends_no_audio_stop(self):
        live = self._activate()
        skill = self.minicroft.plugin_skills[self.skill_id].instance
        recorder = _Recorder(self.minicroft.bus)
        self.assertTrue(skill.skill_will_match("stop", "en-US", exclude_pipeline=PROBE_EXCLUDED,
                                               session=live))
        recorder.stop()
        self.assertEqual(recorder.count({"intent.service.intent.reply"}), 1)
        self.assertEqual(recorder.count(STOP_CLASS), 0)

    def test_blacklisted_stop_intent_is_unmatched_and_stops_nothing(self):
        """STOP-1 4.1: "If no candidate survives the filter at step 4 or step 5, `match` MUST return `None`"."""
        live = self._activate()
        live.blacklisted_intents = [f"{self.skill_id}:stop"]
        bus = self.minicroft.bus
        recorder = _Recorder(bus)
        bus.emit(Message(SPEC_UTTERANCE, {"utterances": ["stop"], "lang": "en-US"},
                         {"session": live.serialize(), "source": "A", "destination": "B"}))
        TestTargetedStopAudioFirst._wait(
            lambda: recorder.count({SpecMessage.INTENT_UNMATCHED.value}) >= 1)
        recorder.stop()
        self.assertEqual(recorder.count({f"{self.skill_id}:stop", f"{self.skill_id}.stop",
                                         f"{self.skill_id}.stop.response",
                                         f"{PIPELINE_ID}:global_stop"}), 0)
        self.assertEqual(recorder.count(STOP_CLASS), 0)


class TestMediumGlobalStopWithActiveSkill(TestCase):
    """OVOS-STOP-1 §5.1: global-stop vocabulary gives the global stop on the medium tier, with a skill active."""
    skill_id = "ovos-skill-count.openvoiceos"

    def test_global_vocabulary_gives_global_stop_not_targeted_stop(self):
        minicroft = get_minicroft([self.skill_id], modernize=True, emit_legacy=True)
        try:
            session = Session("123")
            session.lang = "en-US"
            session.pipeline = ["ovos-padatious-pipeline-plugin-high",
                                "ovos-stop-pipeline-plugin-medium"]

            def make_it_count():
                minicroft.bus.emit(Message(
                    SPEC_UTTERANCE,
                    {"utterances": ["count to infinity"], "lang": session.lang},
                    {"session": session.serialize(), "source": "A", "destination": "B"}))

            create_daemon(make_it_count)
            live = _wait_for_active_skill(minicroft.bus, session.session_id, self.skill_id)
            recorder = _Recorder(minicroft.bus)
            minicroft.bus.emit(Message(
                SPEC_UTTERANCE,
                {"utterances": ["please stop everything"], "lang": live.lang},
                {"session": live.serialize(), "source": "A", "destination": "B"}))
            TestTargetedStopAudioFirst._wait(lambda: recorder.count({SpecMessage.STOP.value}) >= 1)
            recorder.stop()
            self.assertEqual(recorder.count({f"{PIPELINE_ID}:global_stop"}), 1)
            self.assertEqual(recorder.count({f"{self.skill_id}:stop"}), 0)
        finally:
            minicroft.stop()

    def test_blacklisted_global_stop_intent_gives_targeted_stop(self):
        """OVOS-STOP-1 6.3: a session that blacklists the global stop intent gets no global stop; the skill is stopped."""
        minicroft = get_minicroft([self.skill_id], modernize=True, emit_legacy=True)
        try:
            session = Session("123")
            session.lang = "en-US"
            session.pipeline = ["ovos-padatious-pipeline-plugin-high",
                                "ovos-stop-pipeline-plugin-medium"]

            def make_it_count():
                minicroft.bus.emit(Message(
                    SPEC_UTTERANCE,
                    {"utterances": ["count to infinity"], "lang": session.lang},
                    {"session": session.serialize(), "source": "A", "destination": "B"}))

            create_daemon(make_it_count)
            live = _wait_for_active_skill(minicroft.bus, session.session_id, self.skill_id)
            live.blacklisted_intents = [f"{PIPELINE_ID}:global_stop"]
            recorder = _Recorder(minicroft.bus)
            minicroft.bus.emit(Message(
                SPEC_UTTERANCE,
                {"utterances": ["please stop everything"], "lang": live.lang},
                {"session": live.serialize(), "source": "A", "destination": "B"}))
            TestTargetedStopAudioFirst._wait(lambda: recorder.count({f"{self.skill_id}:stop"}) >= 1)
            recorder.stop()
            self.assertEqual(recorder.count({f"{PIPELINE_ID}:global_stop"}), 0)
            self.assertEqual(recorder.count({f"{self.skill_id}:stop"}), 1)
        finally:
            minicroft.stop()
