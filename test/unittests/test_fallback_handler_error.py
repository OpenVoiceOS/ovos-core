"""A fallback handler that raises ends the dispatch with the error sound.

Drives the real IntentService and the real FallbackService over a FakeBus with
two fake fallback skills: ``claiming`` (medium tier) says yes to the ping and
then reports its ``.response`` payload; ``lower`` (low tier) must never be
asked. Only an ``error`` field makes the response a handler error;
``result: False`` alone completes the dispatch silently.
"""
import unittest
from collections import defaultdict
from unittest.mock import MagicMock, patch

from ovos_bus_client.message import Message
from ovos_bus_client.session import SessionManager
from ovos_utils.fakebus import FakeBus

from ovos_core.intent_services.dispatcher import IntentDispatcher
from ovos_core.intent_services.fallback_service import FallbackService
from ovos_core.intent_services.manifest import IntentManifest
from ovos_core.intent_services.service import IntentService

CLAIMING = "claiming.test"  # medium tier (5, 90]
LOWER = "lower.test"  # low tier (90, 101]


def _make_service(bus, fallback) -> IntentService:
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
    svc.get_pipeline = lambda session: [
        ("fallback-medium", fallback.match_medium),
        ("fallback-low", fallback.match_low)]
    return svc


class ClaimedFallback(unittest.TestCase):
    def setUp(self):
        SessionManager.sessions.clear()
        SessionManager.reset_default_session()
        SessionManager.bus = None
        self.bus = FakeBus()
        self.fallback = FallbackService(self.bus, config={})
        self.svc = _make_service(self.bus, self.fallback)
        self.requests = []
        self.emitted = []
        self.bus.on("message", lambda raw: self.emitted.append(Message.deserialize(raw)))

    def _register(self, response):
        for skill_id, prio, resp in ((CLAIMING, 50, response), (LOWER, 95, {"result": True})):
            self.bus.emit(Message("ovos.skills.fallback.register",
                                  {"skill_id": skill_id, "priority": prio}))
            self._fake_skill(skill_id, prio, resp)

    def _fake_skill(self, skill_id, prio, response):
        def on_ping(msg):
            start, stop = msg.data["range"]
            if start < prio <= stop:
                self.bus.emit(msg.reply("ovos.skills.fallback.pong",
                                        {"skill_id": skill_id,
                                         "can_handle": True}))

        def on_request(msg):
            self.requests.append(skill_id)
            self.bus.emit(msg.reply(
                f"ovos.skills.fallback.{skill_id}.start", {}))
            self.bus.emit(msg.reply(
                f"ovos.skills.fallback.{skill_id}.response",
                {**response, "fallback_handler": skill_id}))

        self.bus.on("ovos.skills.fallback.ping", on_ping)
        self.bus.on(f"ovos.skills.fallback.{skill_id}.request", on_request)

    def _utter(self):
        config = {"sounds": {"error": "snd/configured-error.wav"}}
        with patch("ovos_core.intent_services.fallback_service.Configuration",
                   return_value=config):
            self.svc.handle_utterance(Message(
                "recognizer_loop:utterance",
                {"utterances": ["hello world"], "lang": "en-US"}))

    def _topics(self, topic):
        return [m for m in self.emitted if m.msg_type == topic]

    def test_error_field_is_a_handler_error(self):
        self._register({"result": False, "error": "ValueError('boom')"})
        self._utter()
        self.assertEqual(self.requests, [CLAIMING])
        sounds = self._topics("mycroft.audio.play_sound")
        self.assertEqual([m.data for m in sounds],
                         [{"uri": "snd/configured-error.wav"}])
        errors = self._topics("mycroft.skill.handler.error")
        self.assertEqual([m.data for m in errors], [{
            "handler": f"{CLAIMING}.fallback",
            "exception": repr(RuntimeError("ValueError('boom')"))}])
        self.assertIn("ValueError('boom')", errors[0].data["exception"])
        self.assertEqual(self._topics("mycroft.skill.handler.complete"), [])
        self.assertEqual(len(self._topics("ovos.utterance.handled")), 1)

    def test_false_result_without_error_completes_silently(self):
        self._register({"result": False})
        self._utter()
        self.assertEqual(self.requests, [CLAIMING])
        self.assertEqual(self._topics("mycroft.audio.play_sound"), [])
        completes = self._topics("mycroft.skill.handler.complete")
        self.assertEqual([m.data for m in completes],
                         [{"handler": f"{CLAIMING}.fallback"}])
        self.assertEqual(self._topics("mycroft.skill.handler.error"), [])
        self.assertEqual(len(self._topics("ovos.utterance.handled")), 1)

    def test_true_result_completes_without_sound(self):
        self._register({"result": True})
        self._utter()
        self.assertEqual(self.requests, [CLAIMING])
        self.assertEqual(self._topics("mycroft.audio.play_sound"), [])
        completes = self._topics("mycroft.skill.handler.complete")
        self.assertEqual([m.data for m in completes],
                         [{"handler": f"{CLAIMING}.fallback"}])
        self.assertEqual(self._topics("mycroft.skill.handler.error"), [])
        self.assertEqual(len(self._topics("ovos.utterance.handled")), 1)


if __name__ == "__main__":
    unittest.main()
