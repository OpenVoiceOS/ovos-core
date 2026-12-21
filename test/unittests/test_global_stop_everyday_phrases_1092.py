"""ovos-core #1092: ``global_stop.voc`` holds short open phrases that start
an everyday request, and the fuzzy match of ``match_medium`` takes them for a
stop. One case per locale named in the issue; each locale fix needs the
native reviewer of that locale, so each case is its own strict expected
failure: a fix for one locale turns exactly that locale's cases into
XPASS(strict), while the others stay xfailed. Control: a real stop phrase
matches.
"""
import unittest

import pytest
from ovos_utils.fakebus import FakeBus

from ovos_core.intent_services.stop_service import StopService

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

    @pytest.mark.xfail(strict=True, reason="ovos-core #1092: open phrase "
                       "in the en-US global_stop.voc; fix waits for the "
                       "native reviewer of en-US")
    def test_en_us_finish_all_the_tasks_is_not_a_global_stop(self):
        self.assertFalse(self._match("en-US",
                                     "finish all the tasks on my list"))

    @pytest.mark.xfail(strict=True, reason="ovos-core #1092: open phrase "
                       "in the en-US global_stop.voc; fix waits for the "
                       "native reviewer of en-US")
    def test_en_us_cancel_all_my_appointments_is_not_a_global_stop(self):
        self.assertFalse(self._match("en-US",
                                     "cancel all my appointments next week"))

    @pytest.mark.xfail(strict=True, reason="ovos-core #1092: open phrase "
                       "in the nl-NL global_stop.voc; fix waits for the "
                       "native reviewer of nl-NL")
    def test_nl_nl_melk_in_de_koelkast_is_not_a_global_stop(self):
        self.assertFalse(self._match("nl-NL",
                                     "is er genoeg melk in de koelkast"))
