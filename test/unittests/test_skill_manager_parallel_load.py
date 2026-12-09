# Copyright 2026 OpenVoiceOS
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
"""`skills.parallel_load_workers`: a discovery pass loads skills on a bounded pool."""
import tempfile
import threading
from copy import deepcopy
from typing import Callable, Dict, List, Optional
from unittest import TestCase
from unittest.mock import Mock, patch

from ovos_bus_client.session import SessionManager
from ovos_config import Configuration, DEFAULT_CONFIG, LocalConf
from ovos_workshop.skill_launcher import SkillLoader

from ovos_core.skill_manager import SkillManager


class _Bus:
    """The bus surface SkillManager uses, recording what it emits."""

    def __init__(self) -> None:
        self.message_types: List[str] = []
        self.lock = threading.Lock()

    def emit(self, message) -> None:
        with self.lock:
            self.message_types.append(message.msg_type)

    def on(self, event, handler) -> None:
        pass

    def once(self, event, handler) -> None:
        pass

    def wait_for_response(self, message, *args, **kwargs):
        return None


def _config() -> dict:
    config = deepcopy(LocalConf(DEFAULT_CONFIG))
    config['data_dir'] = tempfile.mkdtemp()
    config['enclosure'] = {}
    return config


@patch.dict(Configuration._Configuration__patch, _config())
class TestParallelSkillLoad(TestCase):
    """The pass loads up to `skills.parallel_load_workers` skills at once."""

    def setUp(self) -> None:
        SessionManager.bus = None
        log = patch('ovos_core.skill_manager.LOG')
        self.log = log.start()
        self.addCleanup(log.stop)
        self.bus = _Bus()
        self.manager = SkillManager(self.bus, enable_file_watcher=False)
        self.addCleanup(self.manager.shutdown)
        self.manager.plugin_skills = {}
        self.bus.message_types = []
        self.load_threads: Dict[str, str] = {}

    def tearDown(self) -> None:
        SessionManager.bus = None

    def _workers(self, value) -> None:
        """What a reloaded ``mycroft.conf`` would now say for the setting.

        ``Configuration()`` is what the manager reads on each pass; it is
        replaced by the real merged configuration with this one key changed.
        """
        self.workers_setting = value
        merged = dict(Configuration())
        merged['skills'] = dict(merged.get('skills', {}), parallel_load_workers=value)
        config = patch('ovos_core.skill_manager.Configuration', return_value=merged)
        config.start()
        self.addCleanup(config.stop)

    def _loaders(self, load: Callable[[str], bool]) -> None:
        """Every loader built runs `load(skill_id)` as its `.load()`."""

        def build(skill_id: str, init_bus: bool = True, skill_class=None) -> Mock:
            loader = Mock(spec=SkillLoader)
            loader.skill_id = skill_id
            loader.instance = Mock()  # what an unload shuts down
            loader.runtime_requirements.network_before_load = False
            loader.runtime_requirements.internet_before_load = False

            def run(_plugin) -> bool:
                self.load_threads[skill_id] = threading.current_thread().name
                return load(skill_id)

            loader.load.side_effect = run
            return loader

        self.manager._get_plugin_skill_loader = Mock(side_effect=build)

    def _scan(self, skill_ids: List[str]) -> List[str]:
        plugins = {skill_id: Mock() for skill_id in skill_ids}
        with patch('ovos_core.skill_manager.find_skill_plugins', return_value=plugins), \
                patch('ovos_core.skill_upgrades.declared_skill_versions', return_value={}):
            return self.manager._load_new_skills(network=True, internet=True)

    def test_default_is_one_worker(self) -> None:
        self.assertEqual(self.manager.skill_load_workers, 1)

    def test_values_that_are_not_a_positive_whole_number_mean_one(self) -> None:
        for value in (0, -3, None, "many", True, [2], 2.5, "2.5", float("inf")):
            self._workers(value)
            self.assertEqual(self.manager.skill_load_workers, 1, value)
        self._workers("4")
        self.assertEqual(self.manager.skill_load_workers, 4)
        self._workers(3.0)
        self.assertEqual(self.manager.skill_load_workers, 3)

    def test_a_reloaded_setting_applies_to_the_next_pass(self) -> None:
        self._loaders(lambda skill_id: True)
        self._scan(['first.skill'])
        self.assertEqual(self.load_threads['first.skill'], threading.current_thread().name)
        self._workers(4)
        self.assertEqual(self.manager.skill_load_workers, 4)
        self._scan(['second.skill', 'third.skill'])
        self.assertTrue(self.load_threads['second.skill'].startswith('skill-load'))

    def test_one_worker_loads_on_the_calling_thread(self) -> None:
        self._loaders(lambda skill_id: True)
        caller = threading.current_thread().name
        self.assertEqual(self._scan(['a.skill', 'b.skill']), ['a.skill', 'b.skill'])
        self.assertEqual(set(self.load_threads.values()), {caller})

    def test_loads_overlap_when_workers_are_configured(self) -> None:
        """Each load waits until the other one started: only a parallel pass finishes."""
        self._workers(2)
        both_started = threading.Barrier(2, timeout=5)

        def load(skill_id: str) -> bool:
            both_started.wait()
            return True

        self._loaders(load)
        self.assertEqual(sorted(self._scan(['a.skill', 'b.skill'])), ['a.skill', 'b.skill'])
        self.assertTrue(all(name.startswith('skill-load') for name in self.load_threads.values()))

    def test_concurrency_is_bounded_by_the_setting(self) -> None:
        self._workers(3)
        lock = threading.Lock()
        running = [0]
        peak = [0]
        release = threading.Event()

        def load(skill_id: str) -> bool:
            with lock:
                running[0] += 1
                peak[0] = max(peak[0], running[0])
            release.wait(0.05)
            with lock:
                running[0] -= 1
            return True

        self._loaders(load)
        loaded = self._scan([f'skill{i}.test' for i in range(10)])
        self.assertEqual(len(loaded), 10)
        self.assertLessEqual(peak[0], 3)
        self.assertGreater(peak[0], 1)

    def test_loaded_ids_keep_discovery_order(self) -> None:
        """The first skill finishes last; the pass still reports discovery order."""
        self._workers(4)
        others_done = threading.Semaphore(0)
        ids = ['first.skill', 'second.skill', 'third.skill']

        def load(skill_id: str) -> bool:
            if skill_id == 'first.skill':
                for _ in ids[1:]:
                    self.assertTrue(others_done.acquire(timeout=5))
            else:
                others_done.release()
            return True

        self._loaders(load)
        self.assertEqual(self._scan(ids), ids)

    def test_failed_loads_are_not_reported_and_do_not_stop_the_others(self) -> None:
        self._workers(4)
        self._loaders(lambda skill_id: skill_id != 'bad.skill')
        self.assertEqual(self._scan(['good.skill', 'bad.skill', 'also.good']),
                         ['good.skill', 'also.good'])
        self.assertIn('good.skill', self.manager.plugin_skills)
        self.assertIn('also.good', self.manager.plugin_skills)

    def test_a_raising_load_is_logged_and_the_pass_goes_on(self) -> None:
        self._workers(2)
        self._loaders(lambda skill_id: True)
        real = self.manager._load_plugin_skill

        def load_plugin_skill(skill_id, *args, **kwargs):
            if skill_id == 'broken.skill':
                raise RuntimeError("tracking failed")
            return real(skill_id, *args, **kwargs)

        self.manager._load_plugin_skill = load_plugin_skill
        self.assertEqual(self._scan(['broken.skill', 'fine.skill']), ['fine.skill'])
        self.log.exception.assert_called()

    def test_a_queued_skill_is_not_reserved_until_a_worker_starts_it(self) -> None:
        """A sweep that refuses a queued skill must not see it as loading."""
        self._workers(2)
        gate = threading.Event()
        started = threading.Barrier(3, timeout=5)
        seen_loading: List[set] = []

        def load(skill_id: str) -> bool:
            if skill_id in ('one.skill', 'two.skill'):
                started.wait()
                gate.wait(5)
            return True

        self._loaders(load)
        result: List[List[str]] = []
        scan = threading.Thread(target=lambda: result.append(
            self._scan(['one.skill', 'two.skill', 'queued.skill'])))
        scan.start()
        started.wait()
        with self.manager._plugin_skills_lock:
            seen_loading.append(set(self.manager._loading_plugin_skills))
        gate.set()
        scan.join(10)
        self.assertEqual(seen_loading[0], {'one.skill', 'two.skill'})
        self.assertEqual(result[0], ['one.skill', 'two.skill', 'queued.skill'])

    def test_stop_skips_skills_that_have_not_started(self) -> None:
        self._workers(1)
        stop = self.manager._stop_event

        def load(skill_id: str) -> bool:
            stop.set()
            return True

        self._loaders(load)
        self.assertEqual(self._scan(['first.skill', 'never.skill']), ['first.skill'])
        self.assertNotIn('never.skill', self.load_threads)

    def test_a_skill_another_scan_is_loading_is_skipped(self) -> None:
        self._workers(2)
        self._loaders(lambda skill_id: True)
        self.assertTrue(self.manager._reserve_plugin_skill_load('busy.skill'))
        self.assertEqual(self._scan(['busy.skill', 'free.skill']), ['free.skill'])
        self.assertNotIn('busy.skill', self.load_threads)

    def test_training_is_requested_once_per_pass(self) -> None:
        self._workers(4)
        self._loaders(lambda skill_id: True)
        self._scan([f'skill{i}.test' for i in range(6)])
        self.assertEqual(self.bus.message_types.count('mycroft.skills.train'), 1)
        self.assertEqual(self.bus.message_types.count('mycroft.skill.loaded'), 6)

    def test_parallel_pass_logs_how_many_workers_it_uses(self) -> None:
        self._workers(8)
        self._loaders(lambda skill_id: True)
        self._scan(['a.skill', 'b.skill', 'c.skill'])
        messages: List[Optional[str]] = [call.args[0] for call in self.log.info.call_args_list]
        self.assertIn("Loading 3 skills with 3 parallel workers", messages)

    def test_a_real_configuration_patch_applies_to_the_next_pass(self) -> None:
        """No stub: the setting arrives the way a running core gets it, a configuration.patch."""
        from ovos_bus_client.message import Message

        skills = dict(Configuration().get('skills', {}))
        default_skills = Configuration.default.get('skills', {})
        had_default = 'parallel_load_workers' in default_skills
        earlier_patch = dict(getattr(Configuration, '_Configuration__patch', None) or {})

        def undo():
            # ovos-config merges the layers into its default layer in place,
            # so the patched key outlives the patch; take it out first, then
            # clear the patch (public API since 2.1.4a5; it also drops the
            # merged-config memo of the versions that keep one)
            if not had_default:
                default_skills.pop('parallel_load_workers', None)
            Configuration.patch_clear(Message('configuration.patch.clear'))
            if earlier_patch:
                Configuration.patch(Message('configuration.patch', {'config': earlier_patch}))

        self.addCleanup(undo)
        self._loaders(lambda skill_id: True)
        self._scan(['first.skill'])
        self.assertEqual(self.load_threads['first.skill'], threading.current_thread().name)
        Configuration.patch(Message('configuration.patch',
                                    {'config': {'skills': dict(skills, parallel_load_workers=4)}}))
        self._scan(['second.skill', 'third.skill'])
        self.assertTrue(self.load_threads['second.skill'].startswith('skill-load'))

    def test_load_threads_are_daemons(self) -> None:
        """The interpreter does not wait for them at exit."""
        self._workers(2)
        daemons = {}

        def load(skill_id: str) -> bool:
            daemons[skill_id] = threading.current_thread().daemon
            return True

        self._loaders(load)
        self._scan(['a.skill', 'b.skill'])
        self.assertEqual(daemons, {'a.skill': True, 'b.skill': True})

    def test_a_skill_uninstalled_while_queued_never_loads(self) -> None:
        """Two workers busy, the third skill waits; the uninstall sweep runs; it must not load."""
        self._workers(2)
        gate = threading.Event()
        started = threading.Barrier(3, timeout=5)

        def load(skill_id: str) -> bool:
            if skill_id in ('one.skill', 'two.skill'):
                started.wait()
                gate.wait(5)
            return True

        self._loaders(load)
        result: List[List[str]] = []
        scan = threading.Thread(target=lambda: result.append(
            self._scan(['one.skill', 'two.skill', 'queued.skill'])))
        scan.start()
        started.wait()
        # the package of queued.skill is gone; the two busy ones stay installed
        with patch('ovos_core.skill_manager.find_skill_plugins',
                   return_value={'one.skill': Mock(), 'two.skill': Mock()}), \
                patch('ovos_core.skill_upgrades.declared_skill_plugins',
                      return_value={'one.skill', 'two.skill'}):
            self.manager._unload_undiscoverable_plugin_skills()
        gate.set()
        scan.join(10)
        self.assertEqual(result[0], ['one.skill', 'two.skill'])
        self.assertNotIn('queued.skill', self.load_threads)
        self.assertNotIn('queued.skill', self.manager.plugin_skills)
        self.assertEqual(self.manager._queued_plugin_skills, {})
        # a reinstall is a fresh candidate and loads on the next pass
        self.assertEqual(self._scan(['one.skill', 'two.skill', 'queued.skill']), ['queued.skill'])

    def _claim_during_sweep(self, finish_before_verdict: bool) -> List[List[str]]:
        """A worker claims the queued skill after the sweep snapshotted the queue.

        Two workers hold `one.skill` and `two.skill`; `queued.skill` waits.
        The sweep's package read (after its snapshot) frees `one.skill`'s
        worker, which claims `queued.skill`; the sweep then decides with
        `queued.skill` uninstalled. Returns what the pass loaded.
        """
        self._workers(2)
        release_one = threading.Event()
        release_rest = threading.Event()
        queued_started = threading.Event()
        queued_done = threading.Event()
        both_busy = threading.Barrier(3, timeout=5)

        def load(skill_id: str) -> bool:
            if skill_id == 'one.skill':
                both_busy.wait()
                release_one.wait(5)
            elif skill_id == 'two.skill':
                both_busy.wait()
                release_rest.wait(5)
            else:
                queued_started.set()
                if not finish_before_verdict:
                    release_rest.wait(5)
            return True

        self._loaders(load)
        original_load = self.manager._load_plugin_skill

        def load_plugin_skill(skill_id, *args, **kwargs):
            try:
                return original_load(skill_id, *args, **kwargs)
            finally:
                if skill_id == 'queued.skill':
                    queued_done.set()

        self.manager._load_plugin_skill = load_plugin_skill
        result: List[List[str]] = []
        scan = threading.Thread(target=lambda: result.append(
            self._scan(['one.skill', 'two.skill', 'queued.skill'])))
        scan.start()
        both_busy.wait()

        def read_packages():
            # the snapshot is taken; now a worker claims the queued candidate
            release_one.set()
            self.assertTrue(queued_started.wait(5))
            if finish_before_verdict:
                self.assertTrue(queued_done.wait(5))
            return {'one.skill': Mock(), 'two.skill': Mock()}

        with patch('ovos_core.skill_manager.find_skill_plugins', side_effect=read_packages), \
                patch('ovos_core.skill_upgrades.declared_skill_plugins',
                      return_value={'one.skill', 'two.skill'}):
            self.manager._unload_undiscoverable_plugin_skills()
        release_rest.set()
        scan.join(10)
        return result

    def test_a_candidate_claimed_during_the_sweep_is_discarded_when_its_load_ends(self) -> None:
        result = self._claim_during_sweep(finish_before_verdict=False)
        self.assertEqual(result[0], ['one.skill', 'two.skill'])
        self.assertNotIn('queued.skill', self.manager.plugin_skills)

    def test_a_candidate_claimed_and_loaded_during_the_sweep_is_unloaded(self) -> None:
        self._claim_during_sweep(finish_before_verdict=True)
        self.assertNotIn('queued.skill', self.manager.plugin_skills)
        self.assertNotIn('queued.skill', self.manager._plugin_skill_attempt_tokens)

    def test_a_sweep_keeps_a_candidate_queued_after_it_looked(self) -> None:
        """A token queued after the sweep's snapshot belongs to a reinstall."""
        token = object()
        real_find = Mock(return_value={})

        def find():
            # the reinstall queues the id while the sweep reads the packages
            with self.manager._plugin_skills_lock:
                self.manager._queued_plugin_skills['again.skill'] = token
            return real_find()

        with patch('ovos_core.skill_manager.find_skill_plugins', side_effect=find), \
                patch('ovos_core.skill_upgrades.declared_skill_plugins', return_value=set()):
            self.manager._unload_undiscoverable_plugin_skills()
        self.assertIs(self.manager._queued_plugin_skills.get('again.skill'), token)



class TestParallelLoadDoesNotHoldExit(TestCase):
    """A skill whose initialize() never returns must not keep the process alive."""

    def test_the_interpreter_exits_while_a_load_hangs(self) -> None:
        import subprocess
        import sys
        import textwrap

        script = textwrap.dedent("""
            import threading, time
            from types import SimpleNamespace
            from ovos_core.skill_manager import SkillManager
            started = threading.Event()
            def hang(skill_id, plug, version, token):
                started.set()
                threading.Event().wait()   # an initialize() that never returns
            fake = SimpleNamespace(_load_candidate_skill=hang)
            queued = [("hung.skill", object, object()), ("other.skill", object, object())]
            threading.Thread(target=SkillManager._load_candidates_in_parallel,
                             args=(fake, queued, {}, 2), daemon=True).start()
            assert started.wait(10), "the hanging load never started"
            print("exiting")
        """)
        result = subprocess.run([sys.executable, "-c", script], capture_output=True, text=True,
                                timeout=60, check=False)
        self.assertEqual(result.returncode, 0, result.stderr[-2000:])
        self.assertIn("exiting", result.stdout)
