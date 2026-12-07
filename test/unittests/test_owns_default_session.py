"""OVOS-SESSION-2 §2.3, §3.2: the intent service marks its process as the owner
of the default-session store, so a bus client of the process puts the stored
default session on a Message that has none."""
import unittest

from ovos_bus_client.session import SessionManager
from ovos_utils.fakebus import FakeBus

from ovos_core.intent_services.service import IntentService


class TestOwnsDefaultSession(unittest.TestCase):
    def setUp(self):
        SessionManager.owns_default_session = False
        self.addCleanup(setattr, SessionManager, "owns_default_session", False)

    def test_flag_follows_the_life_of_the_service(self):
        svc = IntentService(FakeBus(), preload_pipelines=False)
        self.assertIs(SessionManager.owns_default_session, True)
        svc.shutdown()
        self.assertIs(SessionManager.owns_default_session, False)


if __name__ == "__main__":
    unittest.main()
