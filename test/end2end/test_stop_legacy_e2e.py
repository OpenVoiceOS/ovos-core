"""End-to-end tests for the pre-OVOS-STOP-1 dispatch surface (``_LegacyStopBridge``).

The stop plugin dispatches on the spec topics ``<skill_id>:stop`` /
``<pipeline_id>:global_stop``. For deployments still observing the pre-spec
``stop:global`` / ``stop:skill`` dispatch — and skills consuming the legacy
``<skill_id>.stop`` / ``mycroft.stop`` topics without the namespace translator
active — the droppable ``_LegacyStopBridge`` re-emits that surface.

These tests assert that legacy surface is still produced. They are filtered to
``skill_id="stop.openvoiceos"`` (the identity the pre-spec dispatch reported),
which isolates the bridge emissions from the concurrent spec dispatch (whose
skill_id is the target skill or the pipeline_id). When the bridge is removed
these tests fail — the legacy topics are gone — which is the intended signal
that the compatibility unit was dropped.
"""
import threading
import time
from unittest import TestCase
from unittest.mock import patch

from ovos_bus_client.message import Message
from ovos_bus_client.session import Session
from ovos_spec_tools import SpecMessage
from ovos_utils import create_daemon
from ovos_utils.log import LOG

from ovoscope import End2EndTest, get_minicroft

# The topic the skill speaks on depends on the bus translator settings.
SPEAK_TOPICS = ("speak", "ovos.utterance.speak")

SPEC_UTTERANCE = SpecMessage.UTTERANCE.value
LEGACY_SKILL_ID = "stop.openvoiceos"

# Spec/framework topics and cross-skill stop responses filtered out; the
# skill_id="stop.openvoiceos" End2EndTest filter already drops everything not
# emitted under the legacy identity, but the shared broadcast responses and the
# §8 trio need explicit ignores where they carry that identity or none.
_IGNORE = [
    SpecMessage.INTENT_MATCHED,
    SpecMessage.INTENT_HANDLER_START,
    SpecMessage.INTENT_HANDLER_COMPLETE,
    SpecMessage.INTENT_HANDLER_ERROR,
    SpecMessage.SPEAK,
    "recognizer_loop:audio_output_start",
    "recognizer_loop:audio_output_end",
    "ovos.common_play.stop.response",
    "common_query.openvoiceos.stop.response",
    "persona.openvoiceos.stop.response",
    "ovos-hivemind-pipeline-plugin.stop.response",
    "mycroft.skills.abort_question",
    "ovos.skills.converse.force_timeout",
    "mycroft.audio.speech.stop",
    "ovos.skills.settings_changed",
]


def _wait_for_active_skill(bus, session_id, skill_id, timeout=10):
    """Observe a named session's activation on the wire, and return the
    activated ``Session`` observed there.

    ``SessionManager.sessions`` (ovos-spec-tools >=1.10.1a1, SESSION-2
    §2.2/§2.3) only ever holds the default session; a named session's state
    lives in the utterance flow that carries it, not in that registry. The
    §8.1 ``ovos.intent.handler.start`` dispatch is forwarded from the
    matched intent's message *after* the orchestrator has stamped the
    activated session onto its context, so it is the earliest point on the
    bus where a named session's activation is observable.
    """
    activated = threading.Event()
    counting = threading.Event()
    observed = {}

    def on_speak(message):
        session = (message.context or {}).get("session") or {}
        if session.get("session_id") == session_id:
            counting.set()

    def on_handler_start(message):
        session = (message.context or {}).get("session") or {}
        if session.get("session_id") != session_id:
            return
        sess = Session.deserialize(session)
        if sess.is_active(skill_id):
            observed["session"] = sess
            activated.set()

    bus.on(SpecMessage.INTENT_HANDLER_START.value, on_handler_start)
    for topic in SPEAK_TOPICS:
        bus.on(topic, on_speak)
    try:
        if not activated.wait(timeout):
            raise TimeoutError(f"Skill {skill_id} did not activate within {timeout}s")
        # The skill can stop only after it speaks its first number. A stop
        # that arrives before that finds nothing to stop.
        if not counting.wait(timeout):
            raise TimeoutError(f"Skill {skill_id} did not start counting within {timeout}s")
    finally:
        bus.remove(SpecMessage.INTENT_HANDLER_START.value, on_handler_start)
        for topic in SPEAK_TOPICS:
            bus.remove(topic, on_speak)
    return observed["session"]


class TestLegacyGlobalStop(TestCase):
    """The bridge re-emits ``stop:global`` → ``mycroft.stop``."""

    def setUp(self):
        LOG.set_level("DEBUG")

    def tearDown(self):
        LOG.set_level("CRITICAL")

    def test_global_stop_no_skills(self):
        minicroft = get_minicroft([], modernize=False, emit_legacy=False)
        try:
            session = Session("123")
            session.lang = "en-US"
            session.pipeline = ["ovos-stop-pipeline-plugin-high"]
            message = Message(SPEC_UTTERANCE,
                              {"utterances": ["stop"], "lang": session.lang},
                              {"session": session.serialize()})

            test = End2EndTest(
                minicroft=minicroft,
                skill_ids=[],
                skill_id=LEGACY_SKILL_ID,
                eof_msgs=[SpecMessage.UTTERANCE_HANDLED],
                eof_count=1,
                test_active_skills=False,
                ignore_messages=_IGNORE,
                source_message=message,
                expected_messages=[
                    Message(f"{LEGACY_SKILL_ID}.activate", {},
                            {"skill_id": LEGACY_SKILL_ID}),
                    Message("stop:global", {},
                            {"skill_id": LEGACY_SKILL_ID}),
                    Message("mycroft.skill.handler.start",
                            {"name": "StopService.handle_global_stop"},
                            {"skill_id": LEGACY_SKILL_ID}),
                    Message("mycroft.stop", {},
                            {"skill_id": LEGACY_SKILL_ID}),
                    Message("mycroft.skill.handler.complete",
                            {"name": "StopService.handle_global_stop"},
                            {"skill_id": LEGACY_SKILL_ID}),
                ]
            )
            test.execute()
        finally:
            minicroft.stop()


class TestLegacyTargetedStop(TestCase):
    """The bridge re-emits ``stop:skill`` → ``<skill_id>.stop``."""

    def setUp(self):
        LOG.set_level("DEBUG")
        self.skill_id = "ovos-skill-count.openvoiceos"
        # Slow every number so the stop lands while the count handler runs.
        import ovos_skill_count
        read_number = ovos_skill_count.CountSkill._read_number

        def slow_read_number(*args, **kwargs):
            time.sleep(0.5)
            return read_number(*args, **kwargs)

        patcher = patch.object(ovos_skill_count.CountSkill, "_read_number",
                               staticmethod(slow_read_number))
        patcher.start()
        self.addCleanup(patcher.stop)

    def tearDown(self):
        LOG.set_level("CRITICAL")

    def test_stop_and_count_both_terminate_without_timeout(self):
        """Each utterance gets its own terminal: the stop's legacy done-signal
        must not leave its dispatch in flight to take the count handler's."""
        minicroft = get_minicroft([self.skill_id], modernize=False, emit_legacy=False)
        terminals = []
        handled = threading.Semaphore(0)
        minicroft.bus.on("ovos.intent.handler.complete",
                         lambda m: terminals.append(("complete", m.data["intent_name"])))
        minicroft.bus.on("ovos.intent.handler.error",
                         lambda m: terminals.append(("error", m.data["intent_name"])))
        minicroft.bus.on(SpecMessage.UTTERANCE_HANDLED.value, lambda m: handled.release())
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
            minicroft.bus.emit(Message(
                SPEC_UTTERANCE, {"utterances": ["stop"], "lang": live.lang},
                {"session": live.serialize(), "source": "A", "destination": "B"}))

            # Well under the 10 s handler timeout that would otherwise close the count dispatch.
            for _ in range(2):
                self.assertTrue(handled.acquire(timeout=6),
                                f"missing ovos.utterance.handled, terminals so far: {terminals}")
            self.assertCountEqual(
                [("complete", "stop"), ("complete", "count_to_n")], terminals)
        finally:
            minicroft.stop()

    def test_targeted_stop_running_skill(self):
        minicroft = get_minicroft([self.skill_id], modernize=False, emit_legacy=False)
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

            message = Message(SPEC_UTTERANCE,
                              {"utterances": ["stop"], "lang": live.lang},
                              {"session": live.serialize(), "source": "A", "destination": "B"})

            test = End2EndTest(
                minicroft=minicroft,
                skill_ids=[],
                skill_id=LEGACY_SKILL_ID,
                eof_msgs=[SpecMessage.UTTERANCE_HANDLED],
                eof_count=2,
                test_active_skills=False,
                ignore_messages=_IGNORE,
                source_message=message,
                expected_messages=[
                    Message(f"{LEGACY_SKILL_ID}.activate", {},
                            {"skill_id": LEGACY_SKILL_ID}),
                    Message("stop:skill", {"skill_id": self.skill_id},
                            {"skill_id": LEGACY_SKILL_ID}),
                    Message("mycroft.skill.handler.start",
                            {"name": "StopService.handle_skill_stop"},
                            {"skill_id": LEGACY_SKILL_ID}),
                    Message(f"{self.skill_id}.stop", {},
                            {"skill_id": LEGACY_SKILL_ID}),
                    Message("mycroft.skill.handler.complete",
                            {"name": "StopService.handle_skill_stop"},
                            {"skill_id": LEGACY_SKILL_ID}),
                ]
            )
            test.execute()
        finally:
            minicroft.stop()
