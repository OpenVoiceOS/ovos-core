"""ovos-core #1092: ``global_stop.voc`` holds short open phrases that start
an everyday request, and the fuzzy match of ``match_medium`` takes them for a
stop. One case per locale named in the issue; each locale fix needs the
native reviewer of that locale, so the cases are strict expected failures
until that locale file is fixed. Control: a real stop phrase matches.
"""
import unittest

import pytest
from ovos_utils.fakebus import FakeBus

from ovos_core.intent_services.stop_service import StopService

EVERYDAY = [
    ("en-US", "finish all the tasks on my list"),
    ("en-US", "cancel all my appointments next week"),
    ("nl-NL", "is er genoeg melk in de koelkast"),
]
STOP = [("en-US", "stop everything"), ("en-US", "stop all"),
        ("nl-NL", "stop alles")]


class TestGlobalStopVocabulary(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.svc = StopService(bus=FakeBus())

    def _match(self, lang, utterance):
        return self.svc._locale.voc_match(utterance, "global_stop", lang,
                                          exact=False)

    def test_a_stop_phrase_matches(self):
        for lang, utterance in STOP:
            with self.subTest(lang=lang, utterance=utterance):
                self.assertTrue(self._match(lang, utterance))

    @pytest.mark.xfail(strict=True, reason="ovos-core #1092: open phrase in "
                       "global_stop.voc; fix waits for the native reviewer")
    def test_an_everyday_request_is_not_a_global_stop(self):
        failures = [(lang, utt) for lang, utt in EVERYDAY
                    if self._match(lang, utt)]
        self.assertEqual(failures, [])
