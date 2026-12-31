"""The fallback and stop plugins read their ``skills`` block when the loader passes an empty config."""
import unittest
from unittest.mock import patch

from ovos_bus_client.message import Message
from ovos_plugin_manager.pipeline import OVOSPipelineFactory
from ovos_utils.fakebus import FakeBus

FALLBACK_ID = "ovos-fallback-pipeline-plugin"
STOP_ID = "ovos-stop-pipeline-plugin"


def _load(pipe_id, conf):
    """Load a plugin through the factory with ``conf`` as the whole configuration."""
    with patch("ovos_plugin_manager.pipeline.Configuration", return_value=conf), \
            patch("ovos_core.intent_services.fallback_service.Configuration", return_value=conf), \
            patch("ovos_core.intent_services.stop_service.Configuration", return_value=conf):
        return OVOSPipelineFactory.load_plugin(pipe_id, bus=FakeBus())


def _priority_of(svc, skill_id, priority=50):
    svc.handle_register_fallback(Message("ovos.skills.fallback.register",
                                         {"skill_id": skill_id, "priority": priority}))
    return svc.registered_fallbacks[skill_id]


class TestFallbackConfigSource(unittest.TestCase):
    def test_skills_block_reaches_the_plugin_loaded_by_the_factory(self):
        svc = _load(FALLBACK_ID, {"skills": {"fallbacks": {"fallback_priorities": {"a.skill": 3}}}})
        self.assertEqual(svc.config["fallback_priorities"], {"a.skill": 3})
        self.assertEqual(_priority_of(svc, "a.skill"), 3)
        self.assertEqual(_priority_of(svc, "b.skill"), 50)

    def test_non_empty_intents_block_replaces_the_skills_block(self):
        svc = _load(FALLBACK_ID, {
            "skills": {"fallbacks": {"fallback_priorities": {"a.skill": 3}}},
            "intents": {FALLBACK_ID: {"fallback_priorities": {"a.skill": 7}}}})
        self.assertEqual(svc.config, {"fallback_priorities": {"a.skill": 7}})
        self.assertEqual(_priority_of(svc, "a.skill"), 7)


class TestStopConfigSource(unittest.TestCase):
    def test_skills_block_reaches_the_plugin_loaded_by_the_factory(self):
        svc = _load(STOP_ID, {"skills": {"stop": {"min_conf": 0.9}}})
        self.assertEqual(svc.config["min_conf"], 0.9)

    def test_non_empty_intents_block_replaces_the_skills_block(self):
        svc = _load(STOP_ID, {"skills": {"stop": {"min_conf": 0.9}},
                              "intents": {STOP_ID: {"min_conf": 0.2}}})
        self.assertEqual(svc.config, {"min_conf": 0.2})


if __name__ == "__main__":
    unittest.main()
