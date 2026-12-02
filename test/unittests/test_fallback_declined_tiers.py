"""A fallback that answers the ping and then declines must not end the utterance.

Drives the real IntentService and the real FallbackService over a FakeBus with
two fake fallback skills: ``declining`` (medium tier) says yes to the ping and
then reports ``result: False`` from its handler; ``answering`` (low tier)
would handle the utterance.
"""
import unittest
from collections import defaultdict
from unittest.mock import MagicMock

import pytest
from ovos_bus_client.message import Message
from ovos_bus_client.session import SessionManager
from ovos_utils.fakebus import FakeBus

from ovos_core.intent_services.dispatcher import IntentDispatcher
from ovos_core.intent_services.fallback_service import FallbackService
from ovos_core.intent_services.manifest import IntentManifest
from ovos_core.intent_services.service import IntentService

DECLINING = "declining.test"  # medium tier (5, 90]
ANSWERING = "answering.test"  # low tier (90, 101]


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


class DeclinedFallbackTiers(unittest.TestCase):
    def setUp(self):
        SessionManager.sessions.clear()
        SessionManager.reset_default_session()
        SessionManager.bus = None
        self.bus = FakeBus()
        self.fallback = FallbackService(self.bus, config={})
        self.svc = _make_service(self.bus, self.fallback)
        self.requests = []

        for skill_id, prio, accepts in ((DECLINING, 50, False),
                                        (ANSWERING, 95, True)):
            self.bus.emit(Message("ovos.skills.fallback.register",
                                  {"skill_id": skill_id, "priority": prio}))
            self._fake_skill(skill_id, prio, accepts)


    def _fake_skill(self, skill_id, prio, accepts):
        def on_ping(msg):
            start, stop = msg.data["range"]
            if start < prio <= stop:
                self.bus.emit(msg.reply("ovos.skills.fallback.pong",
                                        {"skill_id": skill_id,
                                         "can_handle": True}))

        def on_request(msg):
            self.requests.append((skill_id, accepts))
            self.bus.emit(msg.reply(
                f"ovos.skills.fallback.{skill_id}.start", {}))
            self.bus.emit(msg.reply(
                f"ovos.skills.fallback.{skill_id}.response",
                {"result": accepts, "fallback_handler": skill_id}))

        self.bus.on("ovos.skills.fallback.ping", on_ping)
        self.bus.on(f"ovos.skills.fallback.{skill_id}.request", on_request)

    @pytest.mark.xfail(strict=True,
                       reason="declined fallback ends the utterance; "
                              "later tiers never run")
    def test_later_tier_runs_after_a_decline(self):
        msg = Message("recognizer_loop:utterance",
                      {"utterances": ["hello world"], "lang": "en-US"})
        self.svc.handle_utterance(msg)
        ran = [skill_id for skill_id, _ in self.requests]
        self.assertEqual(ran, [DECLINING, ANSWERING])


if __name__ == "__main__":
    unittest.main()
