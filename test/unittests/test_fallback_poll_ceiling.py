"""OVOS-FALLBACK-1 6.1: the ceiling of each fallback poll is a setting."""
import threading
import time
import unittest
from unittest.mock import patch

from ovos_bus_client.message import Message
from ovos_utils.fakebus import FakeBus

from ovos_core.intent_services.fallback_service import FallbackService

SKILL = "slow.skill"


def _service(config) -> FallbackService:
    with patch("ovos_core.intent_services.fallback_service.ConfidenceMatcherPipeline.__init__",
               lambda self, *a, **kw: None):
        svc = FallbackService.__new__(FallbackService)
    svc.bus = FakeBus()
    svc.config = config
    svc.registered_fallbacks = {SKILL: 95}
    svc._session_fallbacks = {}
    svc._lifecycle_handlers = {}
    svc._warned = set()
    svc._fallback_response_event = threading.Event()
    return svc


def _answer_after(svc, delay, skill_id=SKILL):
    """A fallback skill that sends its pong ``delay`` seconds after the ping."""
    def on_ping(message):
        pong = message.reply("ovos.skills.fallback.pong",
                             {"skill_id": skill_id, "can_handle": True})
        threading.Timer(delay, svc.bus.emit, args=(pong,)).start()
    svc.bus.on("ovos.skills.fallback.ping", on_ping)


def _poll(svc, stage):
    """Run one stage; returns the skill ids it selected and the seconds it took."""
    message = Message("recognizer_loop:utterance", {"utterances": ["hi"]},
                      {"utterance_id": "u1"})
    start = time.time()
    match = getattr(svc, f"match_{stage}")(["hi"], "en-US", message)
    elapsed = time.time() - start
    return ([match.skill_id] if match else []), elapsed


PRIORITY = {"high": 3, "medium": 50, "low": 95}


class TestPollCeiling(unittest.TestCase):
    def _slow(self, config, priority):
        svc = _service(config)
        svc.registered_fallbacks = {SKILL: priority}
        _answer_after(svc, 0.8)
        return svc

    def test_stage_override_applies_to_that_stage_only(self):
        config = {"stage_poll_timeouts": {"low": 1.5}}
        low = self._slow(config, 95)
        self.assertEqual(_poll(low, "low")[0], [SKILL])
        high = self._slow(config, 3)
        self.assertEqual(_poll(high, "high")[0], [])

    def test_poll_timeout_applies_to_every_stage(self):
        for stage, priority in PRIORITY.items():
            svc = self._slow({"poll_timeout": 1.5}, priority)
            self.assertEqual(_poll(svc, stage)[0], [SKILL], stage)

    def test_stage_override_wins_over_poll_timeout(self):
        svc = self._slow({"poll_timeout": 1.5, "stage_poll_timeouts": {"low": 0.2}}, 95)
        self.assertEqual(_poll(svc, "low")[0], [])

    def test_default_ceiling_is_half_a_second(self):
        svc = self._slow({}, 95)
        found, elapsed = _poll(svc, "low")
        self.assertEqual(found, [])
        self.assertTrue(0.4 < elapsed < 1.0, elapsed)

    def test_poll_returns_when_all_members_answered(self):
        svc = _service({"poll_timeout": 3})
        _answer_after(svc, 0.05)
        found, elapsed = _poll(svc, "low")
        self.assertEqual(found, [SKILL])
        self.assertLess(elapsed, 0.5)

    def _ceiling(self, config, stage="low"):
        """Returns the ceiling and the messages of the warnings that the call logged."""
        svc = _service(config)
        with patch("ovos_core.intent_services.fallback_service.LOG") as log:
            ceiling = svc._poll_timeout(stage)
        return ceiling, [c[0][0] for c in log.warning.call_args_list]

    def test_bad_poll_timeout_gives_the_default_and_a_warning(self):
        for bad in ("fast", -1, 0, True, None, float("inf"), float("-inf"), float("nan")):
            ceiling, warnings = self._ceiling({"poll_timeout": bad})
            self.assertEqual(ceiling, 0.5, bad)
            self.assertEqual(len(warnings), 1, bad)
            self.assertIn("'poll_timeout'", warnings[0])

    def test_bad_stage_value_falls_to_poll_timeout(self):
        for bad in ("fast", -1, 0, True, None, float("inf"), float("-inf"), float("nan")):
            ceiling, warnings = self._ceiling(
                {"poll_timeout": 1.5, "stage_poll_timeouts": {"low": bad}})
            self.assertEqual(ceiling, 1.5, bad)
            self.assertEqual(len(warnings), 1, bad)
            self.assertIn("'stage_poll_timeouts.low'", warnings[0])

    def test_null_stage_value_uses_poll_timeout_of_two(self):
        ceiling, warnings = self._ceiling(
            {"poll_timeout": 2, "stage_poll_timeouts": {"low": None}})
        self.assertEqual(ceiling, 2)
        self.assertEqual(len(warnings), 1)
        self.assertIn("'stage_poll_timeouts.low'", warnings[0])

    def test_stage_table_that_is_not_an_object_is_ignored(self):
        for bad in (5, "slow", ["low"]):
            ceiling, warnings = self._ceiling(
                {"poll_timeout": 1.5, "stage_poll_timeouts": bad})
            self.assertEqual(ceiling, 1.5, bad)
            self.assertEqual(len(warnings), 1, bad)
            self.assertIn("'stage_poll_timeouts'", warnings[0])

    def test_an_int_too_large_for_a_float_is_a_valid_ceiling(self):
        huge = 10 ** 400
        self.assertEqual(_service({"poll_timeout": huge})._poll_timeout("low"), huge)
        self.assertEqual(
            _service({"stage_poll_timeouts": {"low": huge}})._poll_timeout("low"), huge)

    def test_each_warning_is_logged_once_per_key_and_value(self):
        svc = _service({"poll_timeout": "fast"})
        with patch("ovos_core.intent_services.fallback_service.LOG") as log:
            for stage in ("high", "medium", "low"):
                self.assertEqual(svc._poll_timeout(stage), 0.5)
            self.assertEqual(log.warning.call_count, 1)
            svc.config["poll_timeout"] = -1
            svc._poll_timeout("high")
            svc._poll_timeout("low")
            self.assertEqual(log.warning.call_count, 2)


class TestPollCeilingOfTheLoadedPlugin(unittest.TestCase):
    def test_skills_block_sets_the_ceiling_of_a_plugin_loaded_by_the_factory(self):
        from ovos_plugin_manager.pipeline import OVOSPipelineFactory
        conf = {"skills": {"fallbacks": {"poll_timeout": 1.5,
                                         "stage_poll_timeouts": {"low": 5.0}}}}
        with patch("ovos_plugin_manager.pipeline.Configuration", return_value=conf), \
                patch("ovos_core.intent_services.fallback_service.Configuration", return_value=conf):
            svc = OVOSPipelineFactory.load_plugin("ovos-fallback-pipeline-plugin", bus=FakeBus())
        self.assertEqual(svc._poll_timeout("low"), 5.0)
        self.assertEqual(svc._poll_timeout("high"), 1.5)


if __name__ == "__main__":
    unittest.main()
