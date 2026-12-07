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

    def test_bad_values_give_the_default_and_a_warning(self):
        for bad in ("fast", -1, 0, True, None):
            svc = _service({"poll_timeout": bad})
            with patch("ovos_core.intent_services.fallback_service.LOG") as log:
                self.assertEqual(svc._poll_timeout("low"), 0.5, bad)
            log.warning.assert_called_once()
            self.assertIn("'poll_timeout'", log.warning.call_args[0][0])
            svc = _service({"stage_poll_timeouts": {"low": bad}})
            with patch("ovos_core.intent_services.fallback_service.LOG") as log:
                self.assertEqual(svc._poll_timeout("low"), 0.5, bad)
            log.warning.assert_called_once()
            self.assertIn("'stage_poll_timeouts.low'", log.warning.call_args[0][0])


if __name__ == "__main__":
    unittest.main()
