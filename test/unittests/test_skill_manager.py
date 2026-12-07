# Copyright 2019 Mycroft AI Inc.
#
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#    http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.
#
import sys
from types import SimpleNamespace
from contextlib import nullcontext
import tempfile
import time as time_module
from copy import deepcopy
from pathlib import Path
from shutil import rmtree
from threading import Event, Thread
from unittest import TestCase
from unittest.mock import Mock, patch

from ovos_bus_client.message import Message
from ovos_config import Configuration
from ovos_config import LocalConf, DEFAULT_CONFIG
from ovos_bus_client.session import SessionManager
from ovos_core import skill_upgrades
from ovos_core.skill_manager import (SkillManager, PLUGIN_SKILL_RETRY_BASE_SECONDS,
                                                                           PLUGIN_SKILL_RETRY_MAX_SECONDS)
from ovos_workshop.skill_launcher import SkillLoader

# the retired pre-spec push; OVOS-SESSION-2 §2.7 defines no topic on
# which any participant pushes a session at another
LEGACY_SESSION_SYNC = "ovos.session.sync"


class MessageBusMock:
    """Replaces actual message bus calls in unit tests.

    The message bus should not be running during unit tests so mock it
    out in a way that makes it easy to test code that calls it.
    """

    def __init__(self):
        self.message_types = []
        self.message_data = []
        self.event_handlers = []
        self.handlers = []

    def emit(self, message):
        self.message_types.append(message.msg_type)
        self.message_data.append(message.data)

    def on(self, event, handler):
        self.event_handlers.append(event)
        self.handlers.append((event, handler))

    def once(self, event, handler):
        self.event_handlers.append(event)
        self.handlers.append((event, handler))

    def wait_for_response(self, message):
        self.emit(message)


def mock_config():
    """Supply a reliable return value for the Configuration.get() method."""
    config = deepcopy(LocalConf(DEFAULT_CONFIG))
    config['skills']['priority_skills'] = ['foobar']
    config['data_dir'] = str(tempfile.mkdtemp())
    config['enclosure'] = {}
    return config


@patch.dict(Configuration._Configuration__patch, mock_config())
class TestSkillManager(TestCase):
    mock_package = 'ovos_core.skill_manager.'

    def setUp(self):
        temp_dir = tempfile.mkdtemp()
        self.temp_dir = Path(temp_dir)
        SessionManager.bus = None
        self.message_bus_mock = MessageBusMock()
        self._mock_log()
        self.skill_manager = SkillManager(self.message_bus_mock)
        self._mock_skill_loader_instance()
        # SkillManager.__init__ now wires SessionManager.connect_to_bus(),
        # which emits an "ovos.session.update_default" broadcast; drop that
        # setup noise so tests only see messages emitted by the code under test
        self.message_bus_mock.message_types = []
        self.message_bus_mock.message_data = []
        self.addCleanup(self.skill_manager.shutdown)

    def _mock_log(self):
        log_patch = patch(self.mock_package + 'LOG')
        self.addCleanup(log_patch.stop)
        self.log_mock = log_patch.start()

    def tearDown(self):
        rmtree(str(self.temp_dir))
        SessionManager.bus = None

    def _mock_skill_loader_instance(self):
        self.skill_dir = self.temp_dir.joinpath('test_skill')
        self.skill_loader_mock = Mock(spec=SkillLoader)
        self.skill_loader_mock.instance = Mock()
        self.skill_loader_mock.instance.default_shutdown = Mock()
        self.skill_loader_mock.instance.converse = Mock()
        self.skill_loader_mock.instance.converse.return_value = True
        self.skill_loader_mock.skill_id = 'test_skill'
        self.skill_manager.plugin_skills = {
            str(self.skill_dir): self.skill_loader_mock
        }

    def _warnings_mentioning(self, text):
        """The warnings logged that say `text`. Counted by content, not in
        total: `SkillManager.__init__` warns when no skill package is
        installed at all, so the total depends on the environment the tests
        run in -- a bare venv logs one more than CI, which installs
        skills-essential."""
        return [call.args[0] for call in self.log_mock.warning.call_args_list
                if text in call.args[0]]

    def test_instantiate(self):
        # With default config (deferred_loading: false), connectivity handlers are NOT registered
        # Ensure deferred_loading is explicitly False to isolate from other tests
        config = mock_config()
        config['skills']['use_deferred_loading'] = False
        SessionManager.bus = None
        with patch.dict(Configuration._Configuration__patch, config):
            Configuration._invalidate_cache()
            bus_mock = MessageBusMock()
            skill_manager = SkillManager(bus_mock)
            try:
                expected_result = [
                    'skillmanager.list',
                    'skillmanager.deactivate',
                    'skillmanager.keep',
                    'skillmanager.activate',
                    'skillmanager.rescan',
                    'ovos.skills.install.complete',
                    'ovos.pip.install.complete',
                    'ovos.skills.uninstall.complete',
                    'ovos.pip.uninstall.complete',
                    #'mycroft.skills.initialized',
                    'mycroft.skills.is_alive',
                    'mycroft.skills.is_ready',
                    'mycroft.skills.all_loaded',
                    # SessionManager.connect_to_bus() handlers - wired
                    # unconditionally so skills-only processes (no intent
                    # service) still get SessionManager.bus set
                    'recognizer_loop:record_begin',
                    'recognizer_loop:record_end',
                    'recognizer_loop:audio_output_start',
                    'recognizer_loop:audio_output_end',
                    LEGACY_SESSION_SYNC,
                ]

                self.assertListEqual(expected_result, bus_mock.event_handlers)
            finally:
                skill_manager.shutdown()
        SessionManager.bus = None


    def test_send_skill_list(self):
        self.skill_loader_mock.active = True
        self.skill_loader_mock.loaded = True
        self.skill_manager.send_skill_list(None)

        self.assertListEqual(
            ['mycroft.skills.list'],
            self.message_bus_mock.message_types
        )
        message_data = self.message_bus_mock.message_data[-1]
        self.assertIn('test_skill', message_data.keys())
        skill_data = message_data['test_skill']
        self.assertDictEqual(dict(active=True, id='test_skill'), skill_data)

    def test_stop(self):
        self.skill_manager.stop()

        self.assertTrue(self.skill_manager._stop_event.is_set())
        instance = self.skill_loader_mock.instance
        instance.default_shutdown.assert_called_once_with()

    def test_deactivate_skill(self):
        message = Message("test.message", {'skill': 'test_skill'})
        message.response = Mock()
        self.skill_manager.deactivate_skill(message)
        self.skill_loader_mock.deactivate.assert_called_once()
        message.response.assert_called_once()

    def test_deactivate_except(self):
        message = Message("test.message", {'skill': 'test_skill'})
        message.response = Mock()
        self.skill_loader_mock.active = True
        foo_skill_loader = Mock(spec=SkillLoader)
        foo_skill_loader.skill_id = 'foo'
        foo2_skill_loader = Mock(spec=SkillLoader)
        foo2_skill_loader.skill_id = 'foo2'
        test_skill_loader = Mock(spec=SkillLoader)
        test_skill_loader.skill_id = 'test_skill'
        self.skill_manager.plugin_skills['foo'] = foo_skill_loader
        self.skill_manager.plugin_skills['foo2'] = foo2_skill_loader
        self.skill_manager.plugin_skills['test_skill'] = test_skill_loader

        self.skill_manager.deactivate_except(message)
        foo_skill_loader.deactivate.assert_called_once()
        foo2_skill_loader.deactivate.assert_called_once()
        self.assertFalse(test_skill_loader.deactivate.called)

    def _loaders(self, *ids):
        loaders = []
        for skill_id in ids:
            loader = Mock(spec=SkillLoader)
            loader.skill_id = skill_id
            self.skill_manager.plugin_skills[skill_id] = loader
            loaders.append(loader)
        return loaders

    @patch('ovos_core.skill_manager.LOG')
    def test_deactivate_except_kept_skill_loaded_logs_no_missing(self, log):
        foo, kept = self._loaders('foo', 'test_skill')

        self.skill_manager.deactivate_except(
            Message("test.message", {'skill': 'test_skill'}))

        foo.deactivate.assert_called_once()
        kept.deactivate.assert_not_called()
        logged = [str(c) for c in log.method_calls]
        self.assertFalse([c for c in logged if "Couldn't find skill" in c], logged)

    @patch('ovos_core.skill_manager.LOG')
    def test_deactivate_except_unknown_skill_warns_once(self, log):
        foo, foo2 = self._loaders('foo', 'foo2')

        self.skill_manager.deactivate_except(
            Message("test.message", {'skill': 'nope'}))

        foo.deactivate.assert_called_once()
        foo2.deactivate.assert_called_once()
        log.warning.assert_called_once_with("Couldn't find skill nope")

    def test_activate_skill(self):
        message = Message("test.message", {'skill': 'test_skill'})
        message.response = Mock()
        test_skill_loader = Mock(spec=SkillLoader)
        test_skill_loader.skill_id = 'test_skill'
        test_skill_loader.active = False

        self.skill_manager.plugin_skills = {}
        self.skill_manager.plugin_skills['test_skill'] = test_skill_loader

        self.skill_manager.activate_skill(message)
        test_skill_loader.activate.assert_called_once()
        message.response.assert_called_once()

    def test_handle_gui_connected_defers_skill_loading_until_startup_complete(self):
        self.skill_manager._load_new_skills = Mock()

        self.skill_manager.handle_gui_connected(
            Message("mycroft.gui.available", {"permanent": False})
        )

        self.assertTrue(self.skill_manager._gui_event.is_set())
        self.assertTrue(self.skill_manager._deferred_skill_load_event.is_set())
        self.skill_manager._load_new_skills.assert_not_called()

        self.assertTrue(
            self.skill_manager._mark_startup_complete_and_consume_deferred()
        )
        self.skill_manager._process_deferred_skill_load()

        self.assertFalse(self.skill_manager._deferred_skill_load_event.is_set())
        self.skill_manager._load_new_skills.assert_called_once_with()

    def test_handle_internet_connected_defers_skill_loading_until_startup_complete(self):
        self.skill_manager._load_on_internet = Mock()

        self.skill_manager.handle_internet_connected(
            Message("mycroft.internet.connected")
        )

        self.assertTrue(self.skill_manager._network_event.is_set())
        self.assertTrue(self.skill_manager._connected_event.is_set())
        self.assertTrue(self.skill_manager._deferred_skill_load_event.is_set())
        self.skill_manager._load_on_internet.assert_not_called()

        self.assertTrue(
            self.skill_manager._mark_startup_complete_and_consume_deferred()
        )
        self.skill_manager._process_deferred_skill_load()

        self.assertFalse(self.skill_manager._deferred_skill_load_event.is_set())
        self.skill_manager._load_on_internet.assert_called_once_with()

    def test_mark_startup_complete_and_consume_deferred_is_atomic(self):
        """Test that startup completion is atomic - only one thread sees True."""
        self.skill_manager._deferred_skill_load_event.set()

        results = []

        def call_mark_complete():
            result = self.skill_manager._mark_startup_complete_and_consume_deferred()
            results.append(result)

        # Start two threads calling concurrently to test atomicity
        thread1 = Thread(target=call_mark_complete)
        thread2 = Thread(target=call_mark_complete)

        thread1.start()
        thread2.start()

        thread1.join()
        thread2.join()

        # Exactly one thread should see True (the winner of the race)
        # The other should see False (already marked complete)
        self.assertEqual(results.count(True), 1)
        self.assertEqual(results.count(False), 1)


    def test_load_plugin_skill_success(self):
        """Test successful plugin skill loading emits the correct message."""
        skill_id = 'test.plugin.skill'
        mock_plugin = Mock()

        # Setup mock loader following existing patterns
        mock_loader = Mock(spec=SkillLoader)
        mock_loader.skill_id = skill_id
        mock_loader.load.return_value = True

        # Mock _get_plugin_skill_loader to return our mock
        self.skill_manager._get_plugin_skill_loader = Mock(return_value=mock_loader)

        # Reset message tracking
        self.message_bus_mock.message_types = []
        self.message_bus_mock.message_data = []
        self.skill_manager.plugin_skills = {}

        # Call the method
        result = self.skill_manager._load_plugin_skill(skill_id, mock_plugin)

        # Verify message was emitted
        self.assertIn('mycroft.skill.loaded', self.message_bus_mock.message_types)
        loaded_msg_idx = self.message_bus_mock.message_types.index('mycroft.skill.loaded')
        self.assertEqual(
            {'skill_id': skill_id},
            self.message_bus_mock.message_data[loaded_msg_idx]
        )

        # Verify loader was called
        mock_loader.load.assert_called_once_with(mock_plugin)

        # Verify skill was added to plugin_skills
        self.assertIn(skill_id, self.skill_manager.plugin_skills)
        self.assertEqual(mock_loader, self.skill_manager.plugin_skills[skill_id])

        # Verify return value
        self.assertEqual(result, mock_loader)

    @patch('ovos_core.skill_manager.find_skill_plugins')
    def test_load_plugin_skills_skips_skill_already_loading(self, mock_find_skill_plugins):
        """Test plugin discovery skips a skill that is already being loaded."""
        skill_id = 'test.loading.skill'
        mock_find_skill_plugins.return_value = {skill_id: Mock()}
        self.skill_manager.plugin_skills = {}
        self.skill_manager._loading_plugin_skills.add(skill_id)
        self.skill_manager._get_plugin_skill_loader = Mock()
        self.skill_manager._load_plugin_skill = Mock()

        loaded_new = self.skill_manager.load_plugin_skills(network=True, internet=True)

        self.assertFalse(loaded_new)
        self.skill_manager._get_plugin_skill_loader.assert_not_called()
        self.skill_manager._load_plugin_skill.assert_not_called()

    def test_load_plugin_skill_tracks_loading_state(self):
        """Test a skill is marked loading before PluginSkillLoader.load runs."""
        skill_id = 'test.tracked.skill'
        mock_plugin = Mock()
        mock_loader = Mock(spec=SkillLoader)
        mock_loader.skill_id = skill_id

        def load_side_effect(plugin):
            self.assertEqual(plugin, mock_plugin)
            self.assertIn(skill_id, self.skill_manager._loading_plugin_skills)
            return True

        mock_loader.load.side_effect = load_side_effect
        self.skill_manager._get_plugin_skill_loader = Mock(return_value=mock_loader)
        self.skill_manager.plugin_skills = {}

        result = self.skill_manager._load_plugin_skill(skill_id, mock_plugin)

        self.assertEqual(result, mock_loader)
        self.assertNotIn(skill_id, self.skill_manager._loading_plugin_skills)
        self.assertEqual(mock_loader, self.skill_manager.plugin_skills[skill_id])

    def test_load_plugin_skill_skips_concurrent_duplicate_attempt(self):
        """Test concurrent loads for the same skill only execute once."""
        skill_id = 'test.concurrent.skill'
        mock_plugin = Mock()
        mock_loader = Mock(spec=SkillLoader)
        mock_loader.skill_id = skill_id
        load_started = Event()
        allow_finish = Event()
        results = {}

        def load_side_effect(plugin):
            self.assertEqual(plugin, mock_plugin)
            load_started.set()
            self.assertTrue(allow_finish.wait(2))
            return True

        mock_loader.load.side_effect = load_side_effect
        self.skill_manager._get_plugin_skill_loader = Mock(return_value=mock_loader)
        self.skill_manager.plugin_skills = {}

        def first_load():
            results['first'] = self.skill_manager._load_plugin_skill(skill_id, mock_plugin)

        thread = Thread(target=first_load)
        thread.start()
        self.assertTrue(load_started.wait(1))

        results['second'] = self.skill_manager._load_plugin_skill(skill_id, mock_plugin)

        allow_finish.set()
        thread.join(timeout=2)

        self.assertFalse(thread.is_alive())
        self.assertEqual(results['first'], mock_loader)
        self.assertIsNone(results['second'])
        self.assertEqual(1, self.skill_manager._get_plugin_skill_loader.call_count)
        mock_loader.load.assert_called_once_with(mock_plugin)
        self.assertNotIn(skill_id, self.skill_manager._loading_plugin_skills)
        self.assertEqual(mock_loader, self.skill_manager.plugin_skills[skill_id])

    def test_load_plugin_skill_failure(self):
        """Test failed plugin skill loading is handled gracefully."""
        skill_id = 'test.failing.skill'
        mock_plugin = Mock()

        # Setup mock loader to raise exception
        mock_loader = Mock(spec=SkillLoader)
        mock_loader.skill_id = skill_id
        mock_loader.load.side_effect = Exception("Skill load failed!")

        # Mock _get_plugin_skill_loader to return our mock
        self.skill_manager._get_plugin_skill_loader = Mock(return_value=mock_loader)

        # Reset message tracking
        self.message_bus_mock.message_types = []
        self.message_bus_mock.message_data = []
        self.skill_manager.plugin_skills = {}

        # Call the method
        result = self.skill_manager._load_plugin_skill(skill_id, mock_plugin)

        # Verify NO success message was emitted
        self.assertNotIn('mycroft.skill.loaded', self.message_bus_mock.message_types)

        # Verify exception was logged
        self.log_mock.exception.assert_called_once()

        # Verify skill was still added to plugin_skills (even on failure)
        self.assertIn(skill_id, self.skill_manager.plugin_skills)
        self.assertEqual(mock_loader, self.skill_manager.plugin_skills[skill_id])
        self.assertNotIn(skill_id, self.skill_manager._loading_plugin_skills)

        # Verify return value is None on failure
        self.assertIsNone(result)

    def test_load_plugin_skill_returns_false(self):
        """Test plugin skill loading that returns False (load failed gracefully)."""
        skill_id = 'test.false.skill'
        mock_plugin = Mock()

        # Setup mock loader to return False (failed but no exception)
        mock_loader = Mock(spec=SkillLoader)
        mock_loader.skill_id = skill_id
        mock_loader.load.return_value = False

        # Mock _get_plugin_skill_loader to return our mock
        self.skill_manager._get_plugin_skill_loader = Mock(return_value=mock_loader)

        # Reset message tracking
        self.message_bus_mock.message_types = []
        self.skill_manager.plugin_skills = {}

        # Call the method
        result = self.skill_manager._load_plugin_skill(skill_id, mock_plugin)

        # Verify NO success message was emitted (load returned False)
        self.assertNotIn('mycroft.skill.loaded', self.message_bus_mock.message_types)

        # Verify skill was added to plugin_skills
        self.assertIn(skill_id, self.skill_manager.plugin_skills)
        self.assertNotIn(skill_id, self.skill_manager._loading_plugin_skills)

        # Verify return value is None when load returns False
        self.assertIsNone(result)


    def _loader_creation_side_effect(self, error):
        """Build a `_get_plugin_skill_loader` side_effect that succeeds for the
        `load_plugin_skills` runtime-requirements probe (init_bus=False) but
        raises `error` for the real load attempt inside `_load_plugin_skill`
        (init_bus defaults to True there)."""
        def side_effect(skill_id, init_bus=True, skill_class=None):
            if not init_bus:
                requirements = Mock()
                requirements.network_before_load = False
                requirements.internet_before_load = False
                loader = Mock()
                loader.runtime_requirements = requirements
                return loader
            raise error
        return side_effect

    @patch('ovos_core.skill_manager.find_skill_plugins')
    def test_loader_creation_exception_backs_off_before_retry(self, mock_find_skill_plugins):
        """A skill whose loader raises before an instance exists must not be
        retried on every 30s scan - only once a backoff window has elapsed."""
        skill_id = 'test.flaky.loader.skill'
        mock_find_skill_plugins.return_value = {skill_id: Mock()}
        self.skill_manager.plugin_skills = {}
        self.skill_manager._plugin_skill_failures = {}
        self.skill_manager._get_plugin_skill_loader = Mock(
            side_effect=self._loader_creation_side_effect(RuntimeError("boom"))
        )

        fake_now = [1000.0]
        with patch('ovos_core.skill_manager.time.time', side_effect=lambda: fake_now[0]):
            loaded_new = self.skill_manager.load_plugin_skills(network=True, internet=True)
            self.assertFalse(loaded_new)
            first_attempt_calls = self.skill_manager._get_plugin_skill_loader.call_count

            # Still inside the backoff window: no retry attempted.
            fake_now[0] += 5
            self.skill_manager.load_plugin_skills(network=True, internet=True)
            self.assertEqual(
                first_attempt_calls, self.skill_manager._get_plugin_skill_loader.call_count,
                "skill was retried before its backoff window elapsed"
            )

            # Past the base backoff window: retry happens again.
            fake_now[0] += PLUGIN_SKILL_RETRY_BASE_SECONDS
            self.skill_manager.load_plugin_skills(network=True, internet=True)
            self.assertGreater(
                self.skill_manager._get_plugin_skill_loader.call_count, first_attempt_calls,
                "skill was not retried after its backoff window elapsed"
            )

    @patch('ovos_core.skill_manager.find_skill_plugins')
    def test_plugin_skill_success_clears_backoff(self, mock_find_skill_plugins):
        """Once a flaky skill finally loads, its failure record must be
        cleared so a later unrelated reload is not throttled by stale state."""
        skill_id = 'test.recovering.skill'
        mock_plugin = Mock()
        mock_find_skill_plugins.return_value = {skill_id: mock_plugin}
        self.skill_manager.plugin_skills = {}
        self.skill_manager._plugin_skill_failures = {}

        # Record a prior failure directly (mirrors what _load_plugin_skill does).
        self.skill_manager._record_plugin_skill_failure(skill_id)
        self.assertIn(skill_id, self.skill_manager._plugin_skill_failures)

        mock_loader = Mock(spec=SkillLoader)
        mock_loader.skill_id = skill_id
        mock_loader.load.return_value = True
        mock_loader.runtime_requirements.network_before_load = False
        mock_loader.runtime_requirements.internet_before_load = False
        self.skill_manager._get_plugin_skill_loader = Mock(return_value=mock_loader)

        # Move well past the backoff window so the load is attempted at all.
        fake_now = [time_module.time() + PLUGIN_SKILL_RETRY_MAX_SECONDS + 1]
        with patch('ovos_core.skill_manager.time.time', side_effect=lambda: fake_now[0]):
            loaded_new = self.skill_manager.load_plugin_skills(network=True, internet=True)

        self.assertTrue(loaded_new)
        self.assertNotIn(skill_id, self.skill_manager._plugin_skill_failures)
        self.assertIn(skill_id, self.skill_manager.plugin_skills)

    def test_loaded_new_reflects_actual_load_status_not_attempt(self):
        """`loaded_new`/the train request must only fire on confirmed success,
        never merely because a load was attempted."""
        skill_id = 'test.attempt.only.skill'
        mock_plugin = Mock()

        with patch(self.mock_package + 'find_skill_plugins',
                    return_value={skill_id: mock_plugin}):
            self.skill_manager.plugin_skills = {}
            self.skill_manager._plugin_skill_failures = {}
            self.skill_manager._get_plugin_skill_loader = Mock(
                side_effect=self._loader_creation_side_effect(RuntimeError("boom"))
            )
            self.message_bus_mock.message_types = []
            self.skill_manager._use_deferred_loading = False

            # A failed attempt must not request retraining.
            self.skill_manager._load_new_skills(network=True, internet=True)
            self.assertNotIn('mycroft.skills.train', self.message_bus_mock.message_types)

            # A successful load must request retraining.
            mock_loader = Mock(spec=SkillLoader)
            mock_loader.skill_id = skill_id
            mock_loader.load.return_value = True
            mock_loader.runtime_requirements.network_before_load = False
            mock_loader.runtime_requirements.internet_before_load = False
            self.skill_manager._get_plugin_skill_loader = Mock(return_value=mock_loader)
            self.skill_manager._plugin_skill_failures = {}
            self.message_bus_mock.message_types = []

            self.skill_manager._load_new_skills(network=True, internet=True)
            self.assertIn('mycroft.skills.train', self.message_bus_mock.message_types)

    @patch('ovos_core.skill_manager.find_skill_plugins')
    def test_always_failing_skill_load_attempts_grow_sub_linearly(self, mock_find_skill_plugins):
        """Field shape of the bug: without backoff a flaky skill is retried
        once per 30s scan forever; with backoff, N scans over the same span
        must yield far fewer than N load attempts."""
        skill_id = 'test.always.failing.skill'
        mock_find_skill_plugins.return_value = {skill_id: Mock()}
        self.skill_manager.plugin_skills = {}
        self.skill_manager._plugin_skill_failures = {}
        self.skill_manager._get_plugin_skill_loader = Mock(
            side_effect=self._loader_creation_side_effect(RuntimeError("boom"))
        )

        cycles = 40
        fake_now = [2000.0]
        with patch('ovos_core.skill_manager.time.time', side_effect=lambda: fake_now[0]):
            for _ in range(cycles):
                self.skill_manager.load_plugin_skills(network=True, internet=True)
                fake_now[0] += PLUGIN_SKILL_RETRY_BASE_SECONDS  # one 30s scan tick

        # Each call to `_get_plugin_skill_loader` inside `_load_plugin_skill`
        # is one real load attempt (the runtime-requirements probe is a
        # separate, non-retrying call gated out by the backoff check).
        load_attempts = sum(
            1 for call in self.skill_manager._get_plugin_skill_loader.call_args_list
            if call.kwargs.get('init_bus', True)
        )
        self.assertLess(load_attempts, cycles,
                         "load attempts grew linearly with scan cycles - backoff is not applied")
        self.assertGreater(load_attempts, 0, "skill should still be retried eventually")

    def _mark_ready(self):
        """Put the manager where ``run()`` leaves it once the startup load is done."""
        self.skill_manager.status.set_ready()
        gui_patch = patch(self.mock_package + 'is_gui_connected', return_value=False)
        self.addCleanup(gui_patch.stop)
        gui_patch.start()
        self.message_bus_mock.message_types = []
        self.message_bus_mock.message_data = []

    def _discoverable_plugin(self, skill_id, network_before_load=False):
        """Register a plugin whose loader reports a clean load."""
        mock_loader = Mock(spec=SkillLoader)
        mock_loader.skill_id = skill_id
        mock_loader.load.return_value = True
        mock_loader.runtime_requirements.network_before_load = network_before_load
        mock_loader.runtime_requirements.internet_before_load = False
        self.skill_manager._get_plugin_skill_loader = Mock(return_value=mock_loader)
        self.skill_manager.plugin_skills = {}
        return Mock()

    def test_install_complete_loads_the_new_skill_without_waiting_for_the_scan(self):
        """A skill the installer just made discoverable is loaded on its
        completion report, not on the next periodic scan."""
        for topic in ('ovos.skills.install.complete', 'ovos.pip.install.complete'):
            with self.subTest(topic=topic):
                skill_id = 'test.installed.skill'
                plugin = self._discoverable_plugin(skill_id)
                self._mark_ready()

                with patch(self.mock_package + 'find_skill_plugins',
                           return_value={skill_id: plugin}):
                    self.skill_manager.handle_install_complete(Message(topic))

                self.assertIn(skill_id, self.skill_manager.plugin_skills)
                self.assertIn('mycroft.skill.loaded', self.message_bus_mock.message_types)
                self.assertIn('mycroft.skills.train', self.message_bus_mock.message_types)

    def test_install_complete_before_ready_leaves_the_load_to_startup(self):
        """Before the startup load ran, an install report must not load
        anything: ``run()`` waits for the intent service first."""
        self.skill_manager._load_new_skills = Mock()

        self.skill_manager.handle_install_complete(Message('ovos.skills.install.complete'))

        self.skill_manager._load_new_skills.assert_not_called()

    def test_install_complete_keeps_the_connectivity_gating(self):
        """An install report goes through the same network gate as the scan."""
        skill_id = 'test.network.skill'
        plugin = self._discoverable_plugin(skill_id, network_before_load=True)
        self.skill_manager._use_deferred_loading = True
        self.skill_manager._network_event.clear()
        self._mark_ready()

        with patch(self.mock_package + 'find_skill_plugins',
                   return_value={skill_id: plugin}):
            self.skill_manager.handle_install_complete(Message('ovos.skills.install.complete'))

        self.assertNotIn(skill_id, self.skill_manager.plugin_skills)
        self.assertNotIn('mycroft.skill.loaded', self.message_bus_mock.message_types)

    def test_rescan_reports_only_the_skills_that_call_loaded(self):
        """The rescan response names what this pass loaded, so a caller can
        tell a fresh load from a scan that found nothing new."""
        skill_id = 'test.rescanned.skill'
        plugin = self._discoverable_plugin(skill_id)
        self._mark_ready()

        with patch(self.mock_package + 'find_skill_plugins',
                   return_value={skill_id: plugin}):
            self.skill_manager.handle_rescan_request(Message('skillmanager.rescan'))
            self.skill_manager.handle_rescan_request(Message('skillmanager.rescan'))

        responses = [data for msg_type, data
                     in zip(self.message_bus_mock.message_types, self.message_bus_mock.message_data)
                     if msg_type == 'skillmanager.rescan.response']
        self.assertListEqual([{'loaded': [skill_id]}, {'loaded': []}], responses)

    def test_rescan_before_ready_reports_nothing_loaded(self):
        self.skill_manager._load_new_skills = Mock()

        self.skill_manager.handle_rescan_request(Message('skillmanager.rescan'))

        self.skill_manager._load_new_skills.assert_not_called()
        self.assertIn('skillmanager.rescan.response', self.message_bus_mock.message_types)
        self.assertDictEqual({'loaded': []}, self.message_bus_mock.message_data[-1])
    def _declared(self, *names):
        """Patch what installed packages declare, separately from what imports.

        `find_skill_plugins()` answers "what imported"; the entry point metadata answers
        "what is installed". Only together do they say whether an empty discovery result
        is a removal or a hiccup, so a test that stubs one states the other too.
        """
        return patch('ovos_core.skill_upgrades.declared_skill_plugins',
                            return_value=set(names))

    def _tracked_loader(self, skill_id):
        """A loaded plugin skill as `_load_plugin_skill` leaves it in `plugin_skills`."""
        loader = Mock(spec=SkillLoader)
        loader.skill_id = skill_id
        loader.instance = Mock()
        self.skill_manager.plugin_skills[skill_id] = loader
        return loader

    def test_uninstall_complete_unloads_the_skill_whose_package_is_gone(self):
        """A loaded skill whose package the installer removed is shut down on
        the completion report; the ones still discoverable are untouched."""
        for topic in ('ovos.skills.uninstall.complete', 'ovos.pip.uninstall.complete'):
            with self.subTest(topic=topic):
                self.skill_manager.plugin_skills = {}
                gone = self._tracked_loader('test.gone.skill')
                kept = self._tracked_loader('test.kept.skill')
                self.skill_manager._plugin_skill_failures = {'test.gone.skill': (2, 0.0)}

                with patch(self.mock_package + 'find_skill_plugins',
                           return_value={'test.kept.skill': Mock()}):
                    self.skill_manager.handle_uninstall_complete(Message(topic))

                self.assertNotIn('test.gone.skill', self.skill_manager.plugin_skills)
                self.assertIn('test.kept.skill', self.skill_manager.plugin_skills)
                gone.instance.shutdown.assert_called_once_with()
                gone.instance.default_shutdown.assert_called_once_with()
                kept.instance.shutdown.assert_not_called()
                kept.instance.default_shutdown.assert_not_called()
                self.assertNotIn('test.gone.skill', self.skill_manager._plugin_skill_failures)

    def test_uninstall_complete_lets_a_reinstall_load_again(self):
        """After the package is removed and reinstalled, the next pass loads it
        again instead of treating it as tracked or waiting out a backoff."""
        skill_id = 'test.reinstalled.skill'
        self.skill_manager.plugin_skills = {}
        self._tracked_loader(skill_id)
        # the shape a load that raised before a loader existed leaves behind:
        # no loader, a backoff record that would hold a fresh attempt for a while
        self.skill_manager._plugin_skill_failures = {skill_id: (6, time_module.time())}

        with patch(self.mock_package + 'find_skill_plugins', return_value={}), self._declared():
            self.skill_manager.handle_uninstall_complete(Message('ovos.skills.uninstall.complete'))

        self.assertDictEqual({}, self.skill_manager.plugin_skills)
        self.assertDictEqual({}, self.skill_manager._plugin_skill_failures)

        mock_loader = Mock(spec=SkillLoader)
        mock_loader.skill_id = skill_id
        mock_loader.load.return_value = True
        mock_loader.runtime_requirements.network_before_load = False
        mock_loader.runtime_requirements.internet_before_load = False
        self.skill_manager._get_plugin_skill_loader = Mock(return_value=mock_loader)
        with patch(self.mock_package + 'find_skill_plugins', return_value={skill_id: Mock()}):
            self.skill_manager._load_new_skills(network=True, internet=True)

        self.assertIn(skill_id, self.skill_manager.plugin_skills)
        mock_loader.load.assert_called_once()

    def test_uninstall_complete_keeps_everything_when_discovery_returns_nothing(self):
        """An empty discovery result is a hiccup when the entry points are still
        declared: warn and keep every loaded skill.

        The backoff record for `test.third.skill` is a separate matter. It is not
        declared, so that package really is gone, and leaving its record behind
        would make a reinstall wait out a backoff it no longer owes."""
        self.skill_manager.plugin_skills = {}
        loaders = [self._tracked_loader('test.first.skill'), self._tracked_loader('test.second.skill')]
        self.skill_manager._plugin_skill_failures = {'test.third.skill': (2, 0.0)}
        self.skill_manager._logged_skill_warnings = {'test.first.skill'}

        with patch(self.mock_package + 'find_skill_plugins', return_value={}), \
                self._declared('test.first.skill', 'test.second.skill'):
            self.skill_manager.handle_uninstall_complete(Message('ovos.skills.uninstall.complete'))

        self.assertCountEqual(['test.first.skill', 'test.second.skill'], self.skill_manager.plugin_skills)
        for loader in loaders:
            loader.instance.shutdown.assert_not_called()
            loader.instance.default_shutdown.assert_not_called()
        self.assertDictEqual({}, self.skill_manager._plugin_skill_failures)
        self.assertSetEqual({'test.first.skill'}, self.skill_manager._logged_skill_warnings)
        self.assertEqual(1, len(self._warnings_mentioning('keeping them')))

    def test_uninstall_complete_unloads_the_last_skill_on_empty_discovery(self):
        """With exactly one skill loaded, an empty discovery is the legitimate
        removal of the last skill and it is unloaded."""
        self.skill_manager.plugin_skills = {}
        loader = self._tracked_loader('test.last.skill')

        with patch(self.mock_package + 'find_skill_plugins', return_value={}), self._declared():
            self.skill_manager.handle_uninstall_complete(Message('ovos.skills.uninstall.complete'))

        self.assertDictEqual({}, self.skill_manager.plugin_skills)
        loader.instance.shutdown.assert_called_once_with()
        loader.instance.default_shutdown.assert_called_once_with()
        self.assertEqual([], self._warnings_mentioning('keeping'))

    def test_uninstall_complete_shuts_down_only_the_loader_it_detached(self):
        """A pass detaches the loader instances it decided to remove, so a
        replacement loaded for one of those ids in the meantime survives.

        Two overlapping completion reports can both see the same untracked-yet
        id in their removal list. The moment the first detaches it, a scan or
        an install report is free to load a replacement under that id; the
        second pass must not shut that replacement down."""
        self.skill_manager.plugin_skills = {}
        first = self._tracked_loader('test.first.skill')
        self._tracked_loader('test.second.skill')
        self._tracked_loader('test.kept.skill')

        replacement = Mock(spec=SkillLoader)
        replacement.skill_id = 'test.second.skill'
        replacement.instance = Mock()

        def reload_second():
            # the interleaved load: legitimate, because the id is untracked
            self.skill_manager.plugin_skills['test.second.skill'] = replacement

        first.instance.shutdown.side_effect = reload_second

        with patch(self.mock_package + 'find_skill_plugins',
                   return_value={'test.kept.skill': Mock()}):
            self.skill_manager._unload_undiscoverable_plugin_skills()

        self.assertIs(replacement, self.skill_manager.plugin_skills.get('test.second.skill'))
        replacement.instance.shutdown.assert_not_called()
        replacement.instance.default_shutdown.assert_not_called()

    def test_uninstall_during_load_discards_the_skill_that_was_loading(self):
        """A load in flight when the uninstall lands must not revive the package.

        The loading skill holds the reservation and is not in `plugin_skills`
        yet, so the completion pass finds nothing to detach for it. Without a
        verdict left behind, the load finishes and tracks a skill whose package
        is gone - and since only an uninstall report unloads, nothing removes
        it again."""
        skill_id = 'test.loading.skill'
        self.skill_manager.plugin_skills = {}
        blocked = Event()
        loading = Event()

        mock_loader = Mock(spec=SkillLoader)
        mock_loader.skill_id = skill_id
        mock_loader.instance = Mock()

        def block_until_released(_):
            loading.set()
            blocked.wait(timeout=10)
            return True

        mock_loader.load.side_effect = block_until_released
        self.skill_manager._get_plugin_skill_loader = Mock(return_value=mock_loader)

        loader_thread = Thread(
            target=self.skill_manager._load_plugin_skill,
            args=(skill_id, Mock()), daemon=True)
        loader_thread.start()
        self.assertTrue(loading.wait(timeout=10), "the load never started")
        self.assertIn(skill_id, self.skill_manager._loading_plugin_skills)

        # the package goes away while the load sits inside loader.load()
        with patch(self.mock_package + 'find_skill_plugins', return_value={}), self._declared():
            self.skill_manager.handle_uninstall_complete(
                Message('ovos.skills.uninstall.complete'))

        blocked.set()
        loader_thread.join(timeout=10)
        self.assertFalse(loader_thread.is_alive(), "the load never finished")

        self.assertNotIn(skill_id, self.skill_manager.plugin_skills)
        self.assertNotIn(skill_id, self.skill_manager._loading_plugin_skills)
        mock_loader.instance.shutdown.assert_called_once_with()
        mock_loader.instance.default_shutdown.assert_called_once_with()
        # the package is gone, not broken: a reinstall must not wait out a backoff
        self.assertNotIn(skill_id, self.skill_manager._plugin_skill_failures)

    def test_uninstall_during_load_lets_a_later_reinstall_load(self):
        """The verdict is spent on the load it was recorded against.

        A reinstall reserves the id afresh, so the discarded attempt must not
        leave anything behind that discards the new one too."""
        skill_id = 'test.reloaded.skill'
        self.skill_manager.plugin_skills = {}
        self.skill_manager._loading_plugin_skills = set()
        self.skill_manager._plugin_skill_unload_pending = {skill_id}

        mock_loader = Mock(spec=SkillLoader)
        mock_loader.skill_id = skill_id
        mock_loader.load.return_value = True
        mock_loader.runtime_requirements.network_before_load = False
        mock_loader.runtime_requirements.internet_before_load = False
        self.skill_manager._get_plugin_skill_loader = Mock(return_value=mock_loader)

        with patch(self.mock_package + 'find_skill_plugins', return_value={skill_id: Mock()}):
            self.skill_manager.load_plugin_skills(network=True, internet=True)

        self.assertIn(skill_id, self.skill_manager.plugin_skills)
        self.assertNotIn(skill_id, self.skill_manager._plugin_skill_unload_pending)

    def test_uninstall_sweep_leaves_a_reinstall_reserved_after_its_reading_alone(self):
        """The verdict speaks only for the attempt the sweep read.

        Between reading the packages and recording its verdicts the sweep
        holds no lock, and a reinstall can reserve the same id in that gap.
        That load started from a package the reading knows nothing about;
        marking it would have `_load_plugin_skill` discard a good loader and
        leave the skill out until the next scan."""
        skill_id = 'test.reinstalled.skill'
        self.skill_manager.plugin_skills = {}
        self.skill_manager._loading_plugin_skills = set()
        self.skill_manager._plugin_skill_unload_pending = set()
        self.assertTrue(self.skill_manager._reserve_plugin_skill_load(skill_id))
        read_serial = self.skill_manager._plugin_skill_serials[skill_id]

        def reinstall_while_the_packages_are_read():
            # the load the sweep read ends without a loader, and the
            # reinstall's load takes the id before the verdicts land
            self.skill_manager._release_plugin_skill_load(skill_id)
            self.assertTrue(self.skill_manager._reserve_plugin_skill_load(skill_id))
            return {}

        with patch(self.mock_package + 'find_skill_plugins',
                   side_effect=reinstall_while_the_packages_are_read), self._declared():
            removed = self.skill_manager._unload_undiscoverable_plugin_skills()

        self.assertEqual([], removed)
        self.assertSetEqual(set(), self.skill_manager._plugin_skill_unload_pending)
        self.assertIn(skill_id, self.skill_manager._loading_plugin_skills)
        self.assertNotEqual(read_serial, self.skill_manager._plugin_skill_serials[skill_id])

    def test_uninstall_sweep_detaches_the_load_it_read_even_when_it_finishes_first(self):
        """The counterpart: the load the sweep read may finish and track its
        loader before the verdicts land. Its package was gone when the packages
        were read, so that loader is the sweep's to detach, reservation or not."""
        skill_id = 'test.finished.skill'
        self.skill_manager.plugin_skills = {}
        self.skill_manager._loading_plugin_skills = set()
        self.assertTrue(self.skill_manager._reserve_plugin_skill_load(skill_id))
        mock_loader = Mock(spec=SkillLoader)
        mock_loader.skill_id = skill_id
        mock_loader.instance = Mock()

        def finish_while_the_packages_are_read():
            # what `_load_plugin_skill` does when its verdict is not in yet
            with self.skill_manager._plugin_skills_lock:
                self.skill_manager.plugin_skills[skill_id] = mock_loader
                self.skill_manager._loading_plugin_skills.discard(skill_id)
            return {}

        with patch(self.mock_package + 'find_skill_plugins',
                   side_effect=finish_while_the_packages_are_read), self._declared():
            removed = self.skill_manager._unload_undiscoverable_plugin_skills()

        self.assertEqual([skill_id], removed)
        self.assertNotIn(skill_id, self.skill_manager.plugin_skills)
        self.assertNotIn(skill_id, self.skill_manager._plugin_skill_serials)
        mock_loader.instance.shutdown.assert_called_once_with()

    def test_uninstall_sweep_keeps_a_loader_that_replaced_the_one_it_read(self):
        """A loader tracked under an id after the reading came from a later
        attempt, whatever the reading said about that id."""
        skill_id = 'test.replaced.skill'
        self.skill_manager.plugin_skills = {}
        self.skill_manager._loading_plugin_skills = set()
        old = self._tracked_loader(skill_id)
        new = Mock(spec=SkillLoader)
        new.skill_id = skill_id
        new.instance = Mock()

        def replace_while_the_packages_are_read():
            self.skill_manager._unload_plugin_skill(skill_id)
            self.assertTrue(self.skill_manager._reserve_plugin_skill_load(skill_id))
            with self.skill_manager._plugin_skills_lock:
                self.skill_manager.plugin_skills[skill_id] = new
                self.skill_manager._loading_plugin_skills.discard(skill_id)
            return {}

        with patch(self.mock_package + 'find_skill_plugins',
                   side_effect=replace_while_the_packages_are_read), self._declared():
            removed = self.skill_manager._unload_undiscoverable_plugin_skills()

        self.assertEqual([], removed)
        self.assertIs(new, self.skill_manager.plugin_skills[skill_id])
        new.instance.shutdown.assert_not_called()
        old.instance.shutdown.assert_called_once_with()

    def test_uninstall_keeps_a_loading_skill_when_the_packages_are_installed(self):
        """A skill still loading is kept by the same reasoning as a loaded one: the
        entry points are still declared, so nothing importing is a hiccup."""
        self.skill_manager.plugin_skills = {}
        self._tracked_loader('test.kept.skill')
        self.skill_manager._loading_plugin_skills = {'test.loading.skill'}

        with patch(self.mock_package + 'find_skill_plugins', return_value={}), \
                self._declared('test.kept.skill', 'test.loading.skill'):
            self.skill_manager.handle_uninstall_complete(
                Message('ovos.skills.uninstall.complete'))

        self.assertSetEqual(set(), self.skill_manager._plugin_skill_unload_pending)
        self.assertIn('test.kept.skill', self.skill_manager.plugin_skills)
        self.assertEqual(1, len(self._warnings_mentioning('keeping them')))

    def test_a_skill_that_would_not_import_is_not_treated_as_removed(self):
        """A partial discovery result must not unload a still-installed skill.

        `find_skill_plugins()` swallows the error when one entry point fails to
        import, so that skill is missing from the result exactly like an uninstalled
        one. Its entry point is still declared, and that is what separates the two:
        it stays tracked, keeps its loader, keeps its retry record, and a load in
        flight for it is not marked for discard.
        """
        self.skill_manager.plugin_skills = {}
        good = self._tracked_loader('test.imports.skill')
        broken = self._tracked_loader('test.broken.skill')
        self.skill_manager._plugin_skill_failures = {'test.broken.skill': (1, 0.0)}
        self.skill_manager._loading_plugin_skills = {'test.inflight.skill'}
        self.skill_manager._plugin_skill_unload_pending = set()

        # Only the healthy one imports; all three are still declared.
        with patch(self.mock_package + 'find_skill_plugins',
                   return_value={'test.imports.skill': object()}), \
                self._declared('test.imports.skill', 'test.broken.skill',
                               'test.inflight.skill'):
            removed = self.skill_manager._unload_undiscoverable_plugin_skills()

        self.assertEqual([], removed)
        self.assertIn('test.broken.skill', self.skill_manager.plugin_skills)
        broken.instance.shutdown.assert_not_called()
        good.instance.shutdown.assert_not_called()
        self.assertIn('test.broken.skill', self.skill_manager._plugin_skill_failures)
        self.assertSetEqual(set(), self.skill_manager._plugin_skill_unload_pending)

    def test_a_skill_that_is_neither_importable_nor_declared_is_removed(self):
        """The counterpart: gone from both is a real uninstall, even alongside a
        healthy skill, so a partial result still removes what actually went away."""
        self.skill_manager.plugin_skills = {}
        self._tracked_loader('test.imports.skill')
        gone = self._tracked_loader('test.gone.skill')
        self.skill_manager._plugin_skill_failures = {'test.gone.skill': (1, 0.0)}
        self.skill_manager._loading_plugin_skills = {'test.gone.inflight'}
        self.skill_manager._plugin_skill_unload_pending = set()

        with patch(self.mock_package + 'find_skill_plugins',
                   return_value={'test.imports.skill': object()}), \
                self._declared('test.imports.skill'):
            removed = self.skill_manager._unload_undiscoverable_plugin_skills()

        self.assertEqual(['test.gone.skill'], removed)
        gone.instance.shutdown.assert_called_once_with()
        self.assertNotIn('test.gone.skill', self.skill_manager._plugin_skill_failures)
        self.assertSetEqual({'test.gone.inflight'},
                            self.skill_manager._plugin_skill_unload_pending)

    def test_one_package_can_own_every_loaded_skill(self):
        """A distribution may expose several skill entry points, so uninstalling one
        package can legitimately empty discovery with several skills loaded.

        Counting loaded skills read that as a hiccup and kept every one of them
        registered; what the installed packages declare says it was a real removal."""
        self.skill_manager.plugin_skills = {}
        loaders = [self._tracked_loader(f'bundle.skill.{n}') for n in ('one', 'two', 'three')]

        with patch(self.mock_package + 'find_skill_plugins', return_value={}), self._declared():
            removed = self.skill_manager._unload_undiscoverable_plugin_skills()

        self.assertCountEqual(['bundle.skill.one', 'bundle.skill.two', 'bundle.skill.three'],
                              removed)
        self.assertDictEqual({}, self.skill_manager.plugin_skills)
        for loader in loaders:
            loader.instance.shutdown.assert_called_once_with()

    def test_unreadable_entry_point_metadata_unloads_nothing(self):
        """`_declared_skill_plugins` returning None is "cannot tell", and that must not
        read as "nothing is installed" and shut every skill down."""
        self.skill_manager.plugin_skills = {}
        loader = self._tracked_loader('test.kept.skill')

        with patch(self.mock_package + 'find_skill_plugins', return_value={}), \
                patch('ovos_core.skill_upgrades.declared_skill_plugins', return_value=None):
            removed = self.skill_manager._unload_undiscoverable_plugin_skills()

        self.assertEqual([], removed)
        self.assertIn('test.kept.skill', self.skill_manager.plugin_skills)
        loader.instance.shutdown.assert_not_called()

    def test_an_abandoned_load_is_never_announced_as_loaded(self):
        """`mycroft.skill.loaded` says a skill is available. A load the uninstall
        abandoned is shut down and never tracked, so it was never available."""
        skill_id = 'test.announced.skill'
        self.skill_manager.plugin_skills = {}
        self.skill_manager._plugin_skill_unload_pending = {skill_id}
        self.skill_manager._loading_plugin_skills = {skill_id}
        self.skill_manager.bus.message_types = []

        mock_loader = Mock(spec=SkillLoader)
        mock_loader.skill_id = skill_id
        mock_loader.instance = Mock()
        mock_loader.load.return_value = True
        self.skill_manager._get_plugin_skill_loader = Mock(return_value=mock_loader)

        self.assertIsNone(self.skill_manager._load_plugin_skill(skill_id, Mock(), reserved=True))

        self.assertNotIn('mycroft.skill.loaded', self.skill_manager.bus.message_types)
        self.assertNotIn(skill_id, self.skill_manager.plugin_skills)
        mock_loader.instance.shutdown.assert_called_once_with()

    def test_a_completed_load_is_announced(self):
        """The counterpart: a load nothing abandoned still announces itself."""
        skill_id = 'test.normal.skill'
        self.skill_manager.plugin_skills = {}
        self.skill_manager._plugin_skill_unload_pending = set()
        self.skill_manager._loading_plugin_skills = {skill_id}
        self.skill_manager.bus.message_types = []

        mock_loader = Mock(spec=SkillLoader)
        mock_loader.skill_id = skill_id
        mock_loader.instance = Mock()
        mock_loader.load.return_value = True
        self.skill_manager._get_plugin_skill_loader = Mock(return_value=mock_loader)

        self.skill_manager._load_plugin_skill(skill_id, Mock(), reserved=True)

        self.assertIn('mycroft.skill.loaded', self.skill_manager.bus.message_types)
        self.assertIn(skill_id, self.skill_manager.plugin_skills)
        mock_loader.instance.shutdown.assert_not_called()

    def test_uninstall_complete_keeps_everything_when_discovery_fails(self):
        """A discovery error must not read as "every package is gone"."""
        self.skill_manager.plugin_skills = {}
        loader = self._tracked_loader('test.kept.skill')

        with patch(self.mock_package + 'find_skill_plugins', side_effect=RuntimeError("boom")):
            self.skill_manager.handle_uninstall_complete(Message('ovos.skills.uninstall.complete'))

        self.assertIn('test.kept.skill', self.skill_manager.plugin_skills)
        loader.instance.shutdown.assert_not_called()
        self.log_mock.exception.assert_called_once()


class TestDeferredLoadingConfigFlag(TestCase):
    """Test suite for the optional deferred loading config flag."""

    mock_package = 'ovos_core.skill_manager.'

    def setUp(self):
        SessionManager.bus = None
        self.message_bus_mock = MessageBusMock()
        self._mock_log()

    def tearDown(self):
        SessionManager.bus = None

    def _mock_log(self):
        log_patch = patch(self.mock_package + 'LOG')
        self.addCleanup(log_patch.stop)
        self.log_mock = log_patch.start()

    def test_deferred_loading_disabled_by_default(self):
        """Test that deferred loading is disabled by default (use_deferred_loading: false)."""
        config = mock_config()
        config['skills']['use_deferred_loading'] = False  # Explicitly set to False
        with patch.dict(Configuration._Configuration__patch, config):
            Configuration._invalidate_cache()
            skill_manager = SkillManager(self.message_bus_mock)
            self.addCleanup(skill_manager.shutdown)
            self.assertFalse(skill_manager._use_deferred_loading)

    def test_deferred_loading_enabled_via_config(self):
        """Test that deferred loading can be enabled via config."""
        config = mock_config()
        config['skills']['use_deferred_loading'] = True
        with patch.dict(Configuration._Configuration__patch, config):
            Configuration._invalidate_cache()
            skill_manager = SkillManager(self.message_bus_mock)
            self.addCleanup(skill_manager.shutdown)
            self.assertTrue(skill_manager._use_deferred_loading)

    def test_connectivity_handlers_not_registered_when_deferred_loading_disabled(self):
        """Test that connectivity event handlers are NOT registered when deferred loading is disabled."""
        config = mock_config()
        config['skills']['use_deferred_loading'] = False  # Explicitly set to False
        with patch.dict(Configuration._Configuration__patch, config):
            Configuration._invalidate_cache()
            skill_manager = SkillManager(self.message_bus_mock)
            self.addCleanup(skill_manager.shutdown)

            # When deferred loading is disabled, connectivity handlers should not be registered
            expected_handlers = [
                'skillmanager.list',
                'skillmanager.deactivate',
                'skillmanager.keep',
                'skillmanager.activate',
                'skillmanager.rescan',
                'ovos.skills.install.complete',
                'ovos.pip.install.complete',
                'ovos.skills.uninstall.complete',
                'ovos.pip.uninstall.complete',
                'mycroft.skills.is_alive',
                'mycroft.skills.is_ready',
                'mycroft.skills.all_loaded',
                'recognizer_loop:record_begin',
                'recognizer_loop:record_end',
                'recognizer_loop:audio_output_start',
                'recognizer_loop:audio_output_end',
                LEGACY_SESSION_SYNC,
            ]

            self.assertListEqual(expected_handlers, self.message_bus_mock.event_handlers)
            # Connectivity handlers should NOT be in the list
            self.assertNotIn('mycroft.network.connected', self.message_bus_mock.event_handlers)
            self.assertNotIn('mycroft.internet.connected', self.message_bus_mock.event_handlers)
            self.assertNotIn('mycroft.gui.available', self.message_bus_mock.event_handlers)

    def test_connectivity_handlers_registered_when_deferred_loading_enabled(self):
        """Test that connectivity event handlers ARE registered when deferred loading is enabled."""
        config = mock_config()
        config['skills']['use_deferred_loading'] = True
        with patch.dict(Configuration._Configuration__patch, config):
            Configuration._invalidate_cache()
            skill_manager = SkillManager(self.message_bus_mock)
            self.addCleanup(skill_manager.shutdown)

        # When deferred loading is enabled, connectivity handlers should be registered
        expected_handlers = [
            'skillmanager.list',
            'skillmanager.deactivate',
            'skillmanager.keep',
            'skillmanager.activate',
            'skillmanager.rescan',
            'ovos.skills.install.complete',
            'ovos.pip.install.complete',
            'ovos.skills.uninstall.complete',
            'ovos.pip.uninstall.complete',
            'mycroft.network.connected',
            'mycroft.internet.connected',
            'mycroft.gui.available',
            'mycroft.network.disconnected',
            'mycroft.internet.disconnected',
            'mycroft.gui.unavailable',
            'mycroft.skills.is_alive',
            'mycroft.skills.is_ready',
            'mycroft.skills.all_loaded',
            'recognizer_loop:record_begin',
            'recognizer_loop:record_end',
            'recognizer_loop:audio_output_start',
            'recognizer_loop:audio_output_end',
            LEGACY_SESSION_SYNC,
        ]

        self.assertListEqual(expected_handlers, self.message_bus_mock.event_handlers)

    @patch('ovos_core.skill_manager.find_skill_plugins')
    def test_load_plugin_skills_no_gating_when_deferred_loading_disabled(self, mock_find):
        """Test that load_plugin_skills does not gate when deferred loading is disabled."""
        config = mock_config()
        config['skills']['use_deferred_loading'] = False  # Explicitly set to False
        with patch.dict(Configuration._Configuration__patch, config):
            Configuration._invalidate_cache()
            skill_manager = SkillManager(self.message_bus_mock)
            self.addCleanup(skill_manager.shutdown)

            # Mock a skill plugin
            mock_plugin = Mock()
            mock_find.return_value = {'test.skill': mock_plugin}

            # Mock skill loader with network/internet requirements
            mock_loader = Mock(spec=SkillLoader)
            mock_loader.runtime_requirements = Mock()
            mock_loader.runtime_requirements.network_before_load = True
            mock_loader.runtime_requirements.internet_before_load = True
            mock_loader.load.return_value = True

            skill_manager._get_plugin_skill_loader = Mock(return_value=mock_loader)
            skill_manager._load_plugin_skill = Mock(return_value=mock_loader)

            # Call load_plugin_skills with network and internet requirements met
            # When deferred loading is disabled, skills should load unconditionally
            result = skill_manager.load_plugin_skills(network=True, internet=True)

            # Skill should be loaded despite having network/internet requirements
            skill_manager._load_plugin_skill.assert_called_once_with('test.skill', mock_plugin, reserved=True, version=None, version_read=True)
            self.assertTrue(result)

    @patch('ovos_core.skill_manager.find_skill_plugins')
    def test_load_plugin_skills_gating_when_deferred_loading_enabled(self, mock_find):
        """Test that load_plugin_skills DOES gate on network/internet when enabled."""
        config = mock_config()
        config['skills']['use_deferred_loading'] = True
        with patch.dict(Configuration._Configuration__patch, config):
            Configuration._invalidate_cache()
            skill_manager = SkillManager(self.message_bus_mock)
            self.addCleanup(skill_manager.shutdown)

            # Mock a skill plugin with network requirement
            mock_plugin = Mock()
            mock_find.return_value = {'test.skill': mock_plugin}

            # Mock skill loader with network requirement
            mock_loader = Mock(spec=SkillLoader)
            mock_loader.runtime_requirements = Mock()
            mock_loader.runtime_requirements.network_before_load = True
            mock_loader.runtime_requirements.internet_before_load = False
            mock_loader.load.return_value = True

            skill_manager._get_plugin_skill_loader = Mock(return_value=mock_loader)
            skill_manager._load_plugin_skill = Mock(return_value=mock_loader)

            # Call load_plugin_skills without network (not connected)
            result = skill_manager.load_plugin_skills(network=False, internet=False)

            # Skill should NOT be loaded due to network requirement not being met
            skill_manager._load_plugin_skill.assert_not_called()
            self.assertFalse(result)

    def test_run_calls_load_new_skills_when_deferred_loading_disabled(self):
        """Test that run() calls _load_new_skills directly when deferred loading is disabled."""
        config = mock_config()
        config['skills']['use_deferred_loading'] = False  # Explicitly set to False
        with patch.dict(Configuration._Configuration__patch, config):
            Configuration._invalidate_cache()
            skill_manager = SkillManager(self.message_bus_mock)
            self.addCleanup(skill_manager.shutdown)

            # Mock dependencies
            skill_manager.wait_for_intent_service = Mock()
            skill_manager._load_new_skills = Mock()
            skill_manager._load_on_startup = Mock()
            skill_manager._sync_skill_loading_state = Mock()
            skill_manager._mark_startup_complete_and_consume_deferred = Mock()
            skill_manager._stop_event.set()  # Stop immediately to avoid infinite loop

            # Run should call _load_new_skills directly
            skill_manager.run()

            # Verify _load_new_skills was called (unconditional path)
            skill_manager._load_new_skills.assert_called()
            # Verify deferred loading methods were NOT called (they're only for enabled flag)
            skill_manager._load_on_startup.assert_not_called()
            skill_manager._sync_skill_loading_state.assert_not_called()
            skill_manager._mark_startup_complete_and_consume_deferred.assert_not_called()

    def test_run_uses_deferred_loading_when_enabled(self):
        """Test that run() uses deferred loading flow when flag is enabled."""
        config = mock_config()
        config['skills']['use_deferred_loading'] = True
        with patch.dict(Configuration._Configuration__patch, config):
            Configuration._invalidate_cache()
            skill_manager = SkillManager(self.message_bus_mock)
            self.addCleanup(skill_manager.shutdown)

            # Mock dependencies
            skill_manager.wait_for_intent_service = Mock()
            skill_manager._load_on_startup = Mock()
            skill_manager._sync_skill_loading_state = Mock()
            skill_manager._mark_startup_complete_and_consume_deferred = Mock(return_value=False)
            skill_manager._load_new_skills = Mock()
            skill_manager._stop_event.set()  # Stop immediately to avoid infinite loop

            # Run should use the deferred loading path
            skill_manager.run()

            # Verify deferred loading methods were called (deferred path)
            skill_manager._load_on_startup.assert_called()
            skill_manager._sync_skill_loading_state.assert_called()
            skill_manager._mark_startup_complete_and_consume_deferred.assert_called()
            # Verify _load_new_skills is NOT called in deferred startup path (only in loop)
            skill_manager._load_new_skills.assert_not_called()


@patch.dict(Configuration._Configuration__patch, mock_config())
class TestSkillManagerSessionManagerBus(TestCase):
    """
    Regression test: SkillManager must wire SessionManager.connect_to_bus()
    even when the intent service is disabled in this process (the default,
    and the documented --disable-intent-service CLI path). Without this,
    SessionManager.bus stays None in skills-only processes and
    speak(wait=True)/SessionManager.wait_while_speaking silently no-op.
    Mirrors the sibling fix/test in ovos-workshop#526 (SkillContainer).
    """

    def setUp(self):
        SessionManager.bus = None

    def tearDown(self):
        SessionManager.bus = None

    def test_connect_to_bus_with_intent_service_disabled(self):
        bus = MessageBusMock()
        SkillManager(bus, enable_intent_service=False, enable_file_watcher=False)
        self.assertIsNotNone(SessionManager.bus)
        self.assertIs(SessionManager.bus, bus)

    def test_connect_to_bus_exactly_once_with_intent_service_enabled(self):
        """
        Regression test: in the monolith (enable_intent_service=True),
        SkillManager.__init__ connects SessionManager to the bus before
        constructing IntentService, and IntentService.__init__ used to call
        SessionManager.connect_to_bus() unconditionally. Same bus object on
        both call sites means every standard monolith boot registered all
        five SessionManager bus handlers twice. Assert exactly one
        SessionManager-owned handler per topic is registered, regardless of
        which subsystem connects first.

        Counted by handler owner, not by topic: OVOS-SESSION-2 §2.7 defines
        no topic on which any participant pushes a session at another, so
        IntentService itself owns no ``ovos.session.sync`` subscriber -- the
        only listener on that topic is ovos-bus-client's own retired
        pre-spec shim.
        """
        bus = MessageBusMock()
        SkillManager(bus, enable_intent_service=True, enable_file_watcher=False)
        self.assertIsNotNone(SessionManager.bus)
        self.assertIs(SessionManager.bus, bus)
        for topic in (
            "recognizer_loop:record_begin",
            "recognizer_loop:record_end",
            "recognizer_loop:audio_output_start",
            "recognizer_loop:audio_output_end",
            LEGACY_SESSION_SYNC,
        ):
            owned = [h for t, h in bus.handlers
                     if t == topic
                     and getattr(h, "__self__", None) is SessionManager]
            self.assertEqual(
                len(owned), 1,
                f"expected exactly one SessionManager handler for {topic}, "
                f"got {len(owned)}"
            )



class TestUpgradedPluginSkillReload(TestCase):
    """An installer that upgrades a running skill must land the new code.

    Discovery only ever loads what is *new*, so upgrading a skill already
    loaded made nothing newly discoverable and the scan returned empty. The
    files on disk were the new version and the process kept answering from
    the old one, which is invisible: the skill reports the version it was
    upgraded to while running the one before it, until something restarts
    the process.
    """

    def setUp(self):
        self.bus = Mock()
        self.manager = SkillManager(self.bus)

    def _track(self, skill_id, version, module="fake_skill_pkg.core"):
        loader = Mock()
        loader.skill_class = Mock(__module__=module)
        loader.instance = None
        self.manager.plugin_skills[skill_id] = loader
        self.manager._plugin_skill_versions[skill_id] = version

    def test_an_unchanged_version_is_left_alone(self):
        self._track("demo.skill", "1.0.0")
        with patch("ovos_core.skill_upgrades.declared_skill_versions", lambda: {"demo.skill": "1.0.0"}):
            self.assertEqual(self.manager._reload_upgraded_plugin_skills(), [])

    def test_an_upgraded_skill_is_unloaded_and_loaded_again(self):
        self._track("demo.skill", "1.0.0")
        plug = Mock()
        with patch("ovos_core.skill_upgrades.declared_skill_versions", lambda: {"demo.skill": "2.0.0"}), \
             patch("ovos_core.skill_manager.find_skill_plugins",
                   return_value={"demo.skill": plug}), \
             patch.object(self.manager, "_unload_plugin_skill",
                          side_effect=lambda sid: self.manager.plugin_skills.pop(sid, None)) as unload, \
             patch.object(self.manager, "_load_plugin_skill", return_value=Mock()) as load:
            reloaded = self.manager._reload_upgraded_plugin_skills()
        self.assertEqual(reloaded, ["demo.skill"])
        unload.assert_called_once_with("demo.skill")
        load.assert_called_once_with("demo.skill", plug, reserved=True, version="2.0.0")

    def test_the_import_cache_is_cleared_or_the_reload_reads_the_old_code(self):
        """The crux: pip replaced the files, sys.modules still holds the old
        module, and an entry point loaded again hands back that same object."""
        self._track("demo.skill", "1.0.0", module="fake_skill_pkg.core")
        sentinel = Mock()
        sys.modules["fake_skill_pkg"] = sentinel
        sys.modules["fake_skill_pkg.core"] = sentinel
        try:
            self.manager._forget_skill_modules("demo.skill")
            self.assertNotIn("fake_skill_pkg", sys.modules)
            self.assertNotIn("fake_skill_pkg.core", sys.modules)
        finally:
            sys.modules.pop("fake_skill_pkg", None)
            sys.modules.pop("fake_skill_pkg.core", None)

    def test_a_skill_that_stopped_being_discoverable_is_left_unloaded(self):
        self._track("demo.skill", "1.0.0")
        with patch("ovos_core.skill_upgrades.declared_skill_versions", lambda: {"demo.skill": "2.0.0"}), \
             patch("ovos_core.skill_manager.find_skill_plugins", return_value={}), \
             patch.object(self.manager, "_unload_plugin_skill",
                          side_effect=lambda sid: self.manager.plugin_skills.pop(sid, None)), \
             patch.object(self.manager, "_load_plugin_skill") as load:
            reloaded = self.manager._reload_upgraded_plugin_skills()
        self.assertEqual(reloaded, [])
        load.assert_not_called()
        self.assertNotIn("demo.skill", self.manager._plugin_skill_versions)

    def test_unreadable_metadata_reloads_nothing(self):
        self._track("demo.skill", "1.0.0")
        with patch("ovos_core.skill_upgrades.declared_skill_versions", dict), \
             patch.object(self.manager, "_load_plugin_skill") as load:
            self.assertEqual(self.manager._reload_upgraded_plugin_skills(), [])
        load.assert_not_called()

    def test_install_complete_reloads_an_upgrade(self):
        with patch.object(self.manager, "_rescan_plugin_skills", return_value=[]), \
             patch.object(self.manager, "_reload_upgraded_plugin_skills",
                          return_value=["demo.skill"]) as reload_upgraded:
            self.manager.handle_install_complete(Message("ovos.pip.install.complete"))
        reload_upgraded.assert_called_once()

    def test_upgrades_are_reloaded_before_new_entry_points_are_scanned(self):
        """Discovery imports what it finds. A rescan run first would build a
        newly declared skill from the old modules still in sys.modules and
        record it against the new version, leaving nothing to tell apart."""
        order = []
        with patch.object(self.manager, "_reload_upgraded_plugin_skills",
                          side_effect=lambda: order.append("reload") or []), \
             patch.object(self.manager, "_rescan_plugin_skills",
                          side_effect=lambda: order.append("rescan") or []):
            self.manager.handle_install_complete(Message("ovos.pip.install.complete"))
        self.assertEqual(order, ["reload", "rescan"])

    def test_a_reload_trains_the_deferred_engines(self):
        """_load_new_skills() trains after a load; a reload registers intents
        just the same, and an upgrade that changed them would otherwise leave
        padatious on the previous set."""
        with patch.object(self.manager, "_reload_upgraded_plugin_skills",
                          return_value=["demo.skill"]), \
             patch.object(self.manager, "_rescan_plugin_skills", return_value=[]):
            self.manager.handle_install_complete(Message("ovos.pip.install.complete"))
        trained = [c for c in self.bus.emit.call_args_list
                   if c.args and getattr(c.args[0], "msg_type", None) == "mycroft.skills.train"]
        self.assertEqual(len(trained), 1)

    def test_a_reload_that_loads_nothing_does_not_train(self):
        with patch.object(self.manager, "_reload_upgraded_plugin_skills", return_value=[]), \
             patch.object(self.manager, "_rescan_plugin_skills", return_value=[]):
            self.manager.handle_install_complete(Message("ovos.pip.install.complete"))
        trained = [c for c in self.bus.emit.call_args_list
                   if c.args and getattr(c.args[0], "msg_type", None) == "mycroft.skills.train"]
        self.assertEqual(trained, [])

    def test_a_failed_reload_is_detached_so_a_later_scan_retries_it(self):
        """_load_plugin_skill() tracks the loader it built even when the load
        failed. Left alone the skill is tracked - so every scan skips it -
        with no version for the upgrade check to match on either."""
        self._track("demo.skill", "1.0.0")
        with patch("ovos_core.skill_upgrades.declared_skill_versions", lambda: {"demo.skill": "2.0.0"}), \
             patch("ovos_core.skill_manager.find_skill_plugins",
                   return_value={"demo.skill": Mock()}), \
             patch.object(self.manager, "_unload_plugin_skill",
                          side_effect=lambda sid: self.manager.plugin_skills.pop(sid, None)) as unload, \
             patch.object(self.manager, "_load_plugin_skill", return_value=None), \
             patch.object(self.manager, "_record_plugin_skill_failure") as failed:
            reloaded = self.manager._reload_upgraded_plugin_skills()
        self.assertEqual(reloaded, [])
        # once to swap it out, once to detach the loader the failed load left
        self.assertEqual(unload.call_count, 2)
        failed.assert_called_once_with("demo.skill")

    def test_the_version_is_read_before_the_load_not_after(self):
        """An upgrade that lands during a load must not be recorded against
        the code that was loaded, or the check compares it with itself."""
        recorded = {}
        with patch("ovos_core.skill_upgrades.declared_skill_versions", lambda: {"demo.skill": "1.0.0"}), \
             patch.object(self.manager, "_get_plugin_skill_loader") as get_loader, \
             patch.object(self.manager, "_record_plugin_skill_version",
                          side_effect=lambda sid, ver=None: recorded.update({sid: ver})):
            loader = Mock()
            loader.load.return_value = True
            get_loader.return_value = loader
            self.manager._load_plugin_skill("demo.skill", Mock())
        self.assertEqual(recorded, {"demo.skill": "1.0.0"})

    def test_a_load_another_attempt_owns_is_left_alone(self):
        """`_load_plugin_skill()` answers None both when a reservation failed
        and when this attempt's load failed. Detaching on the first would
        throw away a loader a concurrent scan owns and had already loaded."""
        self._track("demo.skill", "1.0.0")
        with patch("ovos_core.skill_upgrades.declared_skill_versions", lambda: {"demo.skill": "2.0.0"}), \
             patch.object(self.manager, "_reserve_plugin_skill_load", return_value=False) as reserve, \
             patch("ovos_core.skill_manager.find_skill_plugins") as discover, \
             patch.object(self.manager, "_load_plugin_skill") as load, \
             patch.object(self.manager, "_record_plugin_skill_failure") as failed:
            reloaded = self.manager._reload_upgraded_plugin_skills()
        self.assertEqual(reloaded, [])
        reserve.assert_called_once_with("demo.skill")
        # nothing is loaded, nothing is detached, and no backoff is recorded
        # against a skill this pass never owned
        discover.assert_not_called()
        load.assert_not_called()
        failed.assert_not_called()

    def test_the_reservation_is_released_when_the_package_vanished(self):
        self._track("demo.skill", "1.0.0")
        with patch("ovos_core.skill_upgrades.declared_skill_versions", lambda: {"demo.skill": "2.0.0"}), \
             patch("ovos_core.skill_manager.find_skill_plugins", return_value={}), \
             patch.object(self.manager, "_unload_plugin_skill",
                          side_effect=lambda sid: self.manager.plugin_skills.pop(sid, None)), \
             patch.object(self.manager, "_release_plugin_skill_load") as release:
            self.manager._reload_upgraded_plugin_skills()
        release.assert_called_once_with("demo.skill")

    def test_one_training_event_when_the_scan_also_loaded(self):
        """`_load_new_skills()` trains only when it loaded something, so the
        guard here yields exactly one event however the work splits -- never
        two, and never none."""
        for reloaded, loaded in ((["a"], []), ([], ["b"]), (["a"], ["b"])):
            with self.subTest(reloaded=reloaded, loaded=loaded):
                bus = Mock()
                manager = SkillManager(bus)
                with patch.object(manager, "_reload_upgraded_plugin_skills", return_value=reloaded), \
                     patch.object(manager, "_rescan_plugin_skills", return_value=loaded):
                    manager.handle_install_complete(Message("ovos.pip.install.complete"))
                trained = [c for c in bus.emit.call_args_list
                           if c.args and getattr(c.args[0], "msg_type", None) == "mycroft.skills.train"]
                # the scan emits its own when it loaded; this only covers the
                # case where a reload was the only work done
                expected = 1 if (reloaded and not loaded) else 0
                self.assertEqual(len(trained), expected)


class TestUpgradedDependencyForget(TestCase):
    """An upgraded DEPENDENCY must leave the import cache too.

    Production, 2026-09-22: `thalovant-skillkit` went 0.16.0 -> 0.18.0 as a
    dependency of a skill upgrade. The process kept the old library in
    `sys.modules`, and the next three skills to reload each died on a name the
    running copy did not have -- `ShuffleBagPool`, `combined_lines`,
    `ThalovantConversationalCommonPlaySkill`. Every one of them was on disk.
    The manager logged "not discoverable after its upgrade, leaving it
    unloaded" and gave up, and only restarting the process brought them back.
    """

    def setUp(self):
        """A manager with no baseline yet, as a freshly started process has."""
        self.manager = SkillManager(Mock())

    def _manager_seeing(self, before, after, modules):
        """A manager that read `before` last time and reads `after` now.

        Args:
            before: Distribution name to version, the recorded baseline.
            after: What the scan returns on this install.
            modules: Distribution name to the modules it installs.

        Returns:
            The two patches to enter, in that order.
        """
        manager = self.manager
        manager._upgrades._distribution_versions = dict(before)
        return patch("ovos_core.skill_upgrades.installed_distributions", return_value=dict(after)), \
            patch.object(manager._upgrades, "modules_of",
                         side_effect=lambda names: {n: set(modules.get(n, ())) for n in names})

    def test_the_baseline_is_taken_on_the_path_startup_really_uses(self):
        """Normal startup loads through `_load_untracked_plugin_skills`.

        `_load_new_skills` calls it directly and never goes through
        `load_plugin_skills`, so seeding the baseline there left it empty on
        every real boot. The first install then recorded the post-upgrade
        state as the baseline and forgot nothing, for the life of the process.
        """
        manager = self.manager
        self.assertIsNone(manager._upgrades._distribution_versions)
        with patch("ovos_core.skill_upgrades.installed_distributions",
                          return_value={"thalovant-skillkit": "0.16.0"}) as scan, \
                patch("ovos_core.skill_manager.find_skill_plugins", return_value={}):
            manager._load_untracked_plugin_skills(network=True, internet=True)
        scan.assert_called_once()
        self.assertEqual({"thalovant-skillkit": "0.16.0"}, manager._upgrades._distribution_versions)

    def test_a_name_is_keyed_the_way_the_installer_keys_it(self):
        """PEP 503, the same canonical form `skill_installer` already uses.

        A bare `_ -> -` swap leaves dots and repeated separators alone, so
        `zope.interface` and `zope_interface` key differently and the same
        distribution can be recorded twice, or read back under a spelling the
        next scan does not produce.
        """
        manager = self.manager
        spellings = [
            SimpleNamespace(metadata={"Name": "Zope.Interface"}, version="5.0"),
            SimpleNamespace(metadata={"Name": "ovos__utils"}, version="0.1"),
        ]
        with patch("ovos_core.skill_upgrades.distributions", return_value=spellings):
            self.assertEqual({"zope-interface": "5.0", "ovos-utils": "0.1"},
                             skill_upgrades.installed_distributions())

    def test_a_shadowed_second_copy_never_becomes_the_version(self):
        """One name, installed twice, on the layout a hosted runtime uses.

        Skills are installed into a writable venv layered over the image's, so
        a shared library exists in both and `distributions()` returns both.
        It walks sys.path in order, so the FIRST is the one an import gets.
        Recording the later one pins the version to a copy nothing imports,
        and an upgrade of the live copy then reads as no change: nothing is
        forgotten and the stale modules stay, which is the whole defect.

        Taken from a live hub: thalovant-skillkit 0.18.0 in /persist/venv
        shadowing 0.2.0 baked into the image.
        """
        manager = self.manager
        copies = [
            SimpleNamespace(metadata={"Name": "thalovant-skillkit"}, version="0.18.0"),
            SimpleNamespace(metadata={"Name": "thalovant-skillkit"}, version="0.2.0"),
        ]
        with patch("ovos_core.skill_upgrades.distributions", return_value=copies):
            self.assertEqual({"thalovant-skillkit": "0.18.0"},
                             skill_upgrades.installed_distributions())

    def test_a_scan_that_raises_reports_no_answer_at_all(self):
        """The scan says None when it failed, and {} when nothing is there.

        Collapsing the two is what makes a failed first scan permanent: the
        next install reads the empty baseline as "first time", writes down
        the post-upgrade versions and drops nothing.
        """
        manager = self.manager
        with patch("ovos_core.skill_upgrades.distributions", return_value=[]):
            self.assertEqual({}, skill_upgrades.installed_distributions())
        with patch("ovos_core.skill_upgrades.distributions",
                   side_effect=OSError("metadata unreadable")):
            self.assertIsNone(skill_upgrades.installed_distributions())

    def test_a_failed_scan_does_not_become_the_baseline(self):
        """A scan that raised must not be read as "nothing is installed".

        Recording an empty baseline would make the next install look like the
        first one, and an upgrade seen then would be written down as done
        without a single module being dropped.
        """
        manager = self.manager
        manager._upgrades._distribution_versions = {"thalovant-skillkit": "0.16.0"}
        with patch("ovos_core.skill_upgrades.installed_distributions", return_value=None):
            self.assertEqual([], manager._upgrades.forget_upgraded_dependencies())
        self.assertEqual({"thalovant-skillkit": "0.16.0"}, manager._upgrades._distribution_versions)

    def test_an_unreadable_upgrade_is_retried_at_the_next_install(self):
        """A version is only written down once its modules have been dropped.

        `_modules_of` leaves out what it could not read. Advancing the version
        anyway would make the upgrade invisible to every later install, and
        the stale modules would sit in `sys.modules` until a restart.
        """
        installed, module_map = self._manager_seeing(
            {"thalovant-skillkit": "0.16.0"}, {"thalovant-skillkit": "0.18.0"}, {},
        )
        manager = self.manager
        with installed, patch.object(manager._upgrades, "modules_of", return_value={}):
            self.assertEqual([], manager._upgrades.forget_upgraded_dependencies())
        self.assertEqual({"thalovant-skillkit": "0.16.0"}, manager._upgrades._distribution_versions)

    def test_an_upgraded_dependency_is_forgotten(self):
        """The library a skill upgrade pulled in leaves `sys.modules` with it."""
        installed, module_map = self._manager_seeing(
            {"thalovant-skillkit": "0.16.0"},
            {"thalovant-skillkit": "0.18.0"},
            {"thalovant-skillkit": {"thalovant_skillkit"}},
        )
        stale = Mock()
        with installed, module_map, patch.dict(
            sys.modules,
            {"thalovant_skillkit": stale, "thalovant_skillkit.skill": stale},
            clear=False,
        ):
            forgotten = self.manager._upgrades.forget_upgraded_dependencies()
            self.assertEqual(forgotten, ["thalovant-skillkit"])
            self.assertNotIn("thalovant_skillkit", sys.modules)
            self.assertNotIn("thalovant_skillkit.skill", sys.modules)

    def test_an_unchanged_dependency_is_left_alone(self):
        """Forgetting on every install would rebuild the world each time."""
        installed, module_map = self._manager_seeing(
            {"thalovant-skillkit": "0.18.0"},
            {"thalovant-skillkit": "0.18.0"},
            {"thalovant-skillkit": {"thalovant_skillkit"}},
        )
        sentinel = Mock()
        with installed, module_map, patch.dict(
            sys.modules, {"thalovant_skillkit": sentinel}, clear=False
        ):
            self.assertEqual(self.manager._upgrades.forget_upgraded_dependencies(), [])
            self.assertIs(sys.modules["thalovant_skillkit"], sentinel)

    def test_the_runtimes_own_machinery_is_never_forgotten(self):
        """Re-importing these under a live process leaves running skills as
        instances of classes their own module no longer defines -- a dead
        skill traded for a corrupt one."""
        installed, module_map = self._manager_seeing(
            {"ovos-workshop": "9.8.0"},
            {"ovos-workshop": "9.9.0"},
            {"ovos-workshop": {"ovos_workshop"}},
        )
        sentinel = Mock()
        with installed, module_map, patch.dict(
            sys.modules, {"ovos_workshop": sentinel}, clear=False
        ):
            self.assertEqual(self.manager._upgrades.forget_upgraded_dependencies(), [])
            self.assertIs(sys.modules["ovos_workshop"], sentinel)

    def test_a_shared_namespace_sibling_is_not_forgotten(self):
        """Two distributions under one namespace: upgrading one must not evict
        the other's code.

        The child rule was ``n.startswith(f"{top_level}.")``, and both
        distributions report the same top level, so upgrading dist-a forgot
        ``shared.plugin_b`` -- code from a distribution that did not change.
        The next skill to import it rebuilt it against nothing that moved.
        """
        installed, module_map = self._manager_seeing(
            {"dist-a": "1.0"},
            {"dist-a": "2.0"},
            {"dist-a": {"shared"}},
        )
        # dist-a ships shared/ and shared/plugin_a; dist-b ships shared/plugin_b.
        self.manager._upgrades._distribution_owned = {
            "dist-a": {"shared", "shared.plugin_a"},
        }
        self.manager._upgrades._distribution_files = {
            "dist-a": {"/site/shared/__init__.py", "/site/shared/plugin_a.py"},
        }
        parent = Mock(__file__="/site/shared/__init__.py")
        mine = Mock(__file__="/site/shared/plugin_a.py")
        theirs = Mock(__file__="/site/shared/plugin_b.py")
        with installed, module_map, patch.dict(
            sys.modules,
            {"shared": parent, "shared.plugin_a": mine, "shared.plugin_b": theirs},
            clear=False,
        ):
            self.assertEqual(
                self.manager._upgrades.forget_upgraded_dependencies(), ["dist-a"])
            self.assertNotIn("shared.plugin_a", sys.modules)
            self.assertIs(sys.modules.get("shared.plugin_b"), theirs,
                          "another distribution's module was forgotten")
            # Re-importing `shared` would drop its binding to the plugin_b
            # that stayed cached, so the parent stays too.
            self.assertIs(sys.modules.get("shared"), parent,
                          "a parent with a retained child was forgotten")

    def test_a_sibling_under_a_shared_subpackage_is_not_forgotten(self):
        """Both distributions under `shared.plugins`, which dist-a ships.

        Matching by prefix under an owned SUBpackage is still a guess: dist-a
        owns `shared.plugins`, so `shared.plugins.b` from dist-b matched
        `shared.plugins.` and went with it. Ownership is by file.
        """
        installed, module_map = self._manager_seeing(
            {"dist-a": "1.0"}, {"dist-a": "2.0"}, {"dist-a": {"shared"}},
        )
        self.manager._upgrades._distribution_owned = {
            "dist-a": {"shared.plugins", "shared.plugins.a"},
        }
        self.manager._upgrades._distribution_files = {
            "dist-a": {"/site/shared/plugins/__init__.py",
                       "/site/shared/plugins/a.py"},
        }
        plugins = Mock(__file__="/site/shared/plugins/__init__.py")
        mine = Mock(__file__="/site/shared/plugins/a.py")
        theirs = Mock(__file__="/site/shared/plugins/b.py")
        with installed, module_map, patch.dict(
            sys.modules,
            {"shared.plugins": plugins, "shared.plugins.a": mine,
             "shared.plugins.b": theirs},
            clear=False,
        ):
            self.assertEqual(
                self.manager._upgrades.forget_upgraded_dependencies(), ["dist-a"])
            self.assertNotIn("shared.plugins.a", sys.modules)
            self.assertIs(sys.modules.get("shared.plugins.b"), theirs,
                          "another distribution's module was forgotten")
            self.assertIs(sys.modules.get("shared.plugins"), plugins)

    def test_an_owned_package_goes_whole_when_nothing_else_lives_in_it(self):
        """The file rule must not turn into forgetting too little: an owned
        package, its files and a runtime-made child with no file all go."""
        installed, module_map = self._manager_seeing(
            {"dist-a": "1.0"}, {"dist-a": "2.0"}, {"dist-a": {"pkg"}},
        )
        self.manager._upgrades._distribution_owned = {"dist-a": {"pkg", "pkg.core"}}
        self.manager._upgrades._distribution_files = {
            "dist-a": {"/site/pkg/__init__.py", "/site/pkg/core.py"},
        }
        with installed, module_map, patch.dict(
            sys.modules,
            {"pkg": Mock(__file__="/site/pkg/__init__.py"),
             "pkg.core": Mock(__file__="/site/pkg/core.py"),
             "pkg.generated": Mock(__file__=None)},
            clear=False,
        ):
            self.assertEqual(
                self.manager._upgrades.forget_upgraded_dependencies(), ["dist-a"])
            for name in ("pkg", "pkg.core", "pkg.generated"):
                self.assertNotIn(name, sys.modules)

    def test_what_skill_discovery_imports_is_not_protected(self):
        """The snapshot is taken before `find_skill_plugins()`.

        Discovery loads every skill entry point, which imports the skills and
        the libraries they use. Snapshotting after it protected exactly the
        dependency this feature exists to refresh -- `thalovant_skillkit`
        among them -- so its upgrade was never forgotten.
        """
        def discover():
            sys.modules["imported_by_a_skill"] = Mock()
            return {}

        with patch("ovos_core.skill_manager.find_skill_plugins",
                   side_effect=discover), \
                patch.dict(sys.modules, {}, clear=False):
            manager = SkillManager(Mock())
            self.assertNotIn("imported_by_a_skill", manager._upgrades._protected_modules)

    def test_a_live_runtime_package_beyond_the_named_six_is_protected(self):
        """The floor is not the whole runtime.

        Importing ``ovos_core.skill_manager`` alone pulls in nine more
        top-level packages -- ``padacioso``, ``quebra_frases`` and
        ``ovos_spec_tools`` among them -- and a live manager holds live objects
        from them. Forgetting one and re-importing it leaves
        ``isinstance(running_thing, new_module.Thing)`` False.
        """
        self.assertNotIn("padacioso", skill_upgrades.PROTECTED_RUNTIME_MODULES,
                         "the floor was widened; this test is about the rest")
        installed, module_map = self._manager_seeing(
            {"padacioso": "1.0"},
            {"padacioso": "2.0"},
            {"padacioso": {"padacioso"}},
        )
        sentinel = Mock()
        with installed, module_map, patch.dict(
            sys.modules, {"padacioso": sentinel}, clear=False
        ):
            self.assertEqual(self.manager._upgrades.forget_upgraded_dependencies(), [])
            self.assertIs(sys.modules["padacioso"], sentinel)

    def test_a_package_imported_only_by_a_skill_is_still_forgettable(self):
        """The snapshot is taken when the manager starts, so a module a SKILL
        imports afterwards is not runtime and must stay evictable -- otherwise
        the feature protects everything and forgets nothing."""
        installed, module_map = self._manager_seeing(
            {"late-skill-lib": "1.0"},
            {"late-skill-lib": "2.0"},
            {"late-skill-lib": {"late_skill_lib"}},
        )
        stale = Mock()
        with installed, module_map, patch.dict(
            sys.modules, {"late_skill_lib": stale}, clear=False
        ):
            self.assertEqual(
                self.manager._upgrades.forget_upgraded_dependencies(), ["late-skill-lib"])
            self.assertNotIn("late_skill_lib", sys.modules)

    def test_a_newly_installed_distribution_is_not_an_upgrade(self):
        """Nothing was cached under it, so there is nothing to forget."""
        installed, module_map = self._manager_seeing(
            {"thalovant-skillkit": "0.18.0"},
            {"thalovant-skillkit": "0.18.0", "thalovant-skill-news": "0.2.5"},
            {"thalovant-skill-news": {"thalovant_skill_news"}},
        )
        with installed, module_map:
            self.assertEqual(self.manager._upgrades.forget_upgraded_dependencies(), [])

    def test_dependencies_are_forgotten_before_any_skill_reloads(self):
        """Order is the whole fix. A skill rebuilt while an upgraded library
        is still cached is built against the old one."""
        order = []
        manager = SkillManager(Mock())
        with patch.object(manager._upgrades, "forget_upgraded_dependencies",
                          side_effect=lambda: order.append("forget") or []), \
             patch.object(manager, "_reload_upgraded_plugin_skills",
                          side_effect=lambda: order.append("reload") or []), \
             patch.object(manager, "_rescan_plugin_skills",
                          side_effect=lambda: order.append("rescan") or []):
            manager.handle_install_complete(Message("ovos.pip.install.complete"))
        self.assertEqual(order, ["forget", "reload", "rescan"])
