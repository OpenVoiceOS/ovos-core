"""ovos-core #1027: right after a boot the process is under GIL contention
and one converse ``match`` call can run past ``DEFAULT_MATCH_TIMEOUT``. The
bound declines the match (PIPELINE-1 §4.4), the loop falls through, and a
later pipeline matches an entity for the reply of a game in progress.

Two designs wait for a decision: a longer bound for the converse pipeline,
and no utterance in the pipeline loop before the pipelines are warm
(OVOS-READY-1, OpenVoiceOS/architecture#285, an architecture change). Until
then the case is a strict expected failure.
"""
import unittest

import pytest

from ovos_core.intent_services.service import DEFAULT_MATCH_TIMEOUT, IntentService

CONVERSE = "ovos-converse-pipeline-plugin"


class TestConverseMatchTimeout(unittest.TestCase):
    def _service(self, config):
        svc = IntentService.__new__(IntentService)
        svc.config = config
        return svc

    def test_an_unrelated_pipeline_keeps_the_default_bound(self):
        """Positive control: the bound of an unrelated pipeline stays the
        default, so a converse-only fix changes nothing else."""
        svc = self._service({})
        self.assertEqual(svc._match_timeout("other-plugin"), DEFAULT_MATCH_TIMEOUT)

    @pytest.mark.xfail(strict=True, reason="ovos-core #1027: converse has the "
                       "uniform bound; decision waits (longer converse bound "
                       "or OVOS-READY-1)")
    def test_converse_bound_outlasts_a_boot_time_stall(self):
        svc = self._service({})
        self.assertGreater(svc._match_timeout(CONVERSE), DEFAULT_MATCH_TIMEOUT)
