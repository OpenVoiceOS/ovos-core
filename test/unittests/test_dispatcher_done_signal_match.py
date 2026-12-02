"""A done-signal without ``intent_name`` closes the dispatch it belongs to.

One skill can hold two open dispatches (a running intent and a stop). The
workshop done-signal is forwarded from its own dispatch message, so its
``context["utterance_id"]`` names the round it concludes.
"""
import unittest

import pytest
from ovos_bus_client.handler import HandlerLifecycle
from ovos_bus_client.message import Message
from ovos_bus_client.session import Session
from ovos_spec_tools import SpecMessage
from ovos_utils.fakebus import FakeBus

from ovos_core.intent_services.dispatcher import IntentDispatcher

COMPLETE = SpecMessage.INTENT_HANDLER_COMPLETE.value
ERROR = SpecMessage.INTENT_HANDLER_ERROR.value
SKILL = "count.skill"
XFAIL_1054 = pytest.mark.xfail(
    strict=True,
    reason="#1054: a done-signal without intent_name closes the newest "
           "dispatch of the skill")


def _dispatch(intent_name, utterance_id):
    return Message(f"{SKILL}:{intent_name}", {"utterance": "x"},
                   {"skill_id": SKILL, "utterance_id": utterance_id,
                    "session": Session("s1").serialize()})


class TestDoneSignalMatch(unittest.TestCase):

    def setUp(self):
        self.bus = FakeBus()
        self.terminals = []
        self.bus.on(COMPLETE, lambda m: self.terminals.append(m))
        self.bus.on(ERROR, lambda m: self.terminals.append(m))
        self.disp = IntentDispatcher(self.bus, timeout=0)
        self.count = _dispatch("count_to_n", "utt-A")
        self.stop = _dispatch("stop", "utt-B")
        self.disp.dispatch(self.count, SKILL, "count_to_n")
        self.disp.dispatch(self.stop, SKILL, "stop")

    def tearDown(self):
        self.disp.shutdown()

    def _open_intents(self):
        return [e.intent_name for e in self.disp._in_flight["s1"]]

    @XFAIL_1054
    def test_complete_closes_own_dispatch(self):
        HandlerLifecycle(self.bus, self.count, skill_id=SKILL,
                         handler_info="mycroft.skill.handler").complete()
        self.assertEqual([(m.msg_type, m.data["intent_name"])
                          for m in self.terminals],
                         [(COMPLETE, "count_to_n")])
        self.assertEqual(self._open_intents(), ["stop"])

    @XFAIL_1054
    def test_error_closes_own_dispatch(self):
        HandlerLifecycle(self.bus, self.count, skill_id=SKILL,
                         handler_info="mycroft.skill.handler").error("boom")
        self.assertEqual([(m.msg_type, m.data["intent_name"])
                          for m in self.terminals],
                         [(ERROR, "count_to_n")])
        self.assertEqual(self._open_intents(), ["stop"])

    def test_missing_utterance_id_falls_back_to_newest(self):
        signal = Message("mycroft.skill.handler.complete", {},
                         {"skill_id": SKILL,
                          "session": Session("s1").serialize()})
        self.bus.emit(signal)
        self.assertEqual([m.data["intent_name"] for m in self.terminals],
                         ["stop"])
