# Copyright 2017 Mycroft AI Inc.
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
"""Load, update and manage skills on this device."""
import importlib
import os
import sys
import threading
import time
from threading import Thread, Event
from typing import Callable, Dict, List, Optional, Tuple

from ovos_bus_client.client import MessageBusClient
from ovos_bus_client.message import Message
from ovos_bus_client.session import SessionManager
from ovos_bus_client.util.scheduler import EventScheduler
from ovos_config.config import Configuration
from ovos_config.locations import get_xdg_config_save_path
from ovos_utils.file_utils import FileWatcher
from ovos_utils.gui import is_gui_connected
from ovos_utils.log import LOG
from ovos_utils.network_utils import is_connected_http
from ovos_utils.process_utils import ProcessStatus, StatusCallbackMap, ProcessState
from ovos_workshop.skill_launcher import PluginSkillLoader
from ovos_core import skill_upgrades
from ovos_core.skill_installer import SkillsStore
from ovos_core.intent_services import IntentService
from ovos_workshop.skills.api import SkillApi

from ovos_plugin_manager.skills import find_skill_plugins

# Retry backoff for a plugin skill whose load raised before a
# `PluginSkillLoader` existed; such a skill looks "never attempted" to a scan.
PLUGIN_SKILL_RETRY_BASE_SECONDS = 30
PLUGIN_SKILL_RETRY_MAX_SECONDS = 15 * 60


def on_started() -> None:
    LOG.info('Skills Manager is starting up.')


def on_alive() -> None:
    LOG.info('Skills Manager is alive.')


def on_ready() -> None:
    LOG.info('Skills Manager is ready.')


def on_error(e: str = 'Unknown') -> None:
    LOG.info(f'Skills Manager failed to launch ({e})')


def on_stopping() -> None:
    LOG.info('Skills Manager is shutting down...')


class SkillManager(Thread):
    """Manages the loading, activation, and deactivation of Mycroft skills."""

    def __init__(self, bus: MessageBusClient,
                 watchdog: Optional[Callable[[], None]] = None,
                 alive_hook: Callable[[], None] = on_alive,
                 started_hook: Callable[[], None] = on_started,
                 ready_hook: Callable[[], None] = on_ready,
                 error_hook: Callable[..., None] = on_error,
                 stopping_hook: Callable[[], None] = on_stopping,
                 enable_installer: bool = False,
                 enable_intent_service: bool = False,
                 enable_event_scheduler: bool = False,
                 enable_file_watcher: bool = True,
                 enable_skill_api: bool = False) -> None:
        """The hooks are status callbacks; `watchdog` runs after each periodic scan."""
        super().__init__()
        self.bus = bus
        self._settings_watchdog = None
        self._watchdog = watchdog or (lambda: None)
        callbacks = StatusCallbackMap(on_started=started_hook,
                                      on_alive=alive_hook,
                                      on_ready=ready_hook,
                                      on_error=error_hook,
                                      on_stopping=stopping_hook)
        self.status = ProcessStatus('skills', callback_map=callbacks)
        self.status.set_started()

        self._setup_event = Event()
        self._stop_event = Event()
        self._startup_complete_event = Event()
        self._deferred_skill_load_event = Event()
        self._startup_lock = threading.Lock()
        self._connected_event = Event()
        self._network_event = Event()
        self._gui_event = Event()
        self._network_loaded = Event()
        self._internet_loaded = Event()
        self._network_skill_timeout = 300
        self._allow_state_reloads = True
        self._logged_skill_warnings = set()
        # Built BEFORE discovery: it snapshots the live modules, and
        # find_skill_plugins() imports skills that must stay refreshable.
        self._upgrades = skill_upgrades.UpgradeTracker()
        self._detected_installed_skills = bool(find_skill_plugins())
        if not self._detected_installed_skills:
            LOG.warning(
                "No installed skills detected! if you are running skills in standalone mode ignore this warning,"
                " otherwise you probably want to install skills first!")

        self.config = Configuration()

        # When enabled, skills with network_before_load or internet_before_load
        # wait for that connectivity; by default every skill loads at startup.
        self._use_deferred_loading = self.config.get("skills", {}).get("use_deferred_loading", False)

        self.plugin_skills = {}
        self._plugin_skills_lock = threading.RLock()
        self._loading_plugin_skills = set()
        # attempt serial of each tracked loader or reserved load, so a pass
        # judging a snapshot can tell its attempt from a later one for the same id
        self._plugin_skill_serials: Dict[str, int] = {}
        self._plugin_skill_last_serial = 0
        # ids whose package went undiscoverable while their load held the
        # reservation; `_load_plugin_skill` honours the verdict.
        self._plugin_skill_unload_pending = set()
        # skill id -> token of the candidate a discovery pass queued and no
        # worker has started yet; an uninstall sweep withdraws the token
        self._queued_plugin_skills: Dict[str, object] = {}
        # skill id -> token of the queued candidate the current attempt (a
        # reservation, then a tracked loader) was started from
        self._plugin_skill_attempt_tokens: Dict[str, object] = {}
        #: installed version each loaded plugin skill was built from
        self._plugin_skill_versions: Dict[str, str] = {}
        # skill_id -> (attempt_count, last_attempt_time) of loads that raised
        # before a loader existed; retried with exponential backoff
        self._plugin_skill_failures = {}
        self.num_install_retries = 0
        self.empty_skill_dirs = set()  # Save a record of empty skill dirs.

        self._define_message_bus_events()
        self.daemon = True

        self.status.bind(self.bus)

        # speak(wait=True) needs SessionManager.bus, also in skills-only
        # processes. The guard keeps IntentService.__init__ from registering
        # the SessionManager bus handlers a second time.
        if SessionManager.bus is not self.bus:
            SessionManager.connect_to_bus(self.bus)

        # init subsystems
        self.osm = SkillsStore(self.bus) if enable_installer else None
        self.event_scheduler = EventScheduler(self.bus, autostart=False) if enable_event_scheduler else None
        if self.event_scheduler:
            self.event_scheduler.daemon = True  # TODO - add kwarg in EventScheduler
            self.event_scheduler.start()
        self.intents = IntentService(self.bus) if enable_intent_service else None
        if enable_skill_api:
            SkillApi.connect_bus(self.bus)
        if enable_file_watcher:
            self._init_filewatcher()

    @property
    def blacklist(self) -> List[str]:
        """Blacklisted skill ids, read from the config on each access."""
        return Configuration().get("skills", {}).get("blacklisted_skills", [])

    def _init_filewatcher(self) -> None:
        """Watch the skill settings files."""
        sspath = f"{get_xdg_config_save_path()}/skills/"
        os.makedirs(sspath, exist_ok=True)
        self._settings_watchdog = FileWatcher([sspath],
                                              callback=self._handle_settings_file_change,
                                              recursive=True,
                                              ignore_creation=True)

    def _handle_settings_file_change(self, path: str) -> None:
        """Announce a changed skill `settings.json` on the bus."""
        if path.endswith("/settings.json"):
            skill_id = path.split("/")[-2]
            LOG.info(f"skill settings.json change detected for {skill_id}")
            self.bus.emit(Message("ovos.skills.settings_changed",
                                  {"skill_id": skill_id}))

    def _sync_skill_loading_state(self) -> None:
        """Ask for connectivity and emit the matching connected message."""
        resp = self.bus.wait_for_response(Message("ovos.PHAL.internet_check"))
        network = False
        internet = False
        if not self._gui_event.is_set() and is_gui_connected(self.bus):
            self._gui_event.set()

        if resp:
            if resp.data.get('internet_connected'):
                network = internet = True
            elif resp.data.get('network_connected'):
                network = True
        else:
            LOG.debug("ovos-phal-plugin-connectivity-events not detected, performing direct network checks")
            network = internet = is_connected_http()

        if internet and not self._connected_event.is_set():
            LOG.debug("Notify internet connected")
            self.bus.emit(Message("mycroft.internet.connected"))
        elif network and not self._network_event.is_set():
            LOG.debug("Notify network connected")
            self.bus.emit(Message("mycroft.network.connected"))

    def _define_message_bus_events(self) -> None:
        """Register the bus handlers."""
        self.bus.on('skillmanager.list', self.send_skill_list)
        self.bus.on('skillmanager.deactivate', self.deactivate_skill)
        self.bus.on('skillmanager.keep', self.deactivate_except)
        self.bus.on('skillmanager.activate', self.activate_skill)
        self.bus.on('skillmanager.rescan', self.handle_rescan_request)

        # The installer reloads the plugin manager before it reports a
        # completed install, so a scan on that report sees the new entry points
        self.bus.on('ovos.skills.install.complete', self.handle_install_complete)
        self.bus.on('ovos.pip.install.complete', self.handle_install_complete)

        # likewise on uninstall: discovery no longer returns the removed package
        self.bus.on('ovos.skills.uninstall.complete', self.handle_uninstall_complete)
        self.bus.on('ovos.pip.uninstall.complete', self.handle_uninstall_complete)

        if self._use_deferred_loading:
            self.bus.on("mycroft.network.connected", self.handle_network_connected)
            self.bus.on("mycroft.internet.connected", self.handle_internet_connected)
            self.bus.on("mycroft.gui.available", self.handle_gui_connected)
            self.bus.on("mycroft.network.disconnected", self.handle_network_disconnected)
            self.bus.on("mycroft.internet.disconnected", self.handle_internet_disconnected)
            self.bus.on("mycroft.gui.unavailable", self.handle_gui_disconnected)

    @property
    def skills_config(self) -> dict:
        """The ``skills`` section of the config."""
        return self.config['skills']

    def _is_plugin_skill_tracked(self, skill_id):
        """Check whether a skill is loaded or currently being loaded."""
        with self._plugin_skills_lock:
            return (skill_id in self.plugin_skills or
                    skill_id in self._loading_plugin_skills)

    def _reserve_plugin_skill_load(self, skill_id):
        """Mark a skill as loading so overlapping scans skip it; False if already tracked."""
        with self._plugin_skills_lock:
            if skill_id in self.plugin_skills or skill_id in self._loading_plugin_skills:
                return False
            self._loading_plugin_skills.add(skill_id)
            self._plugin_skill_last_serial += 1
            self._plugin_skill_serials[skill_id] = self._plugin_skill_last_serial
            # a new attempt: a candidate's token is attached by its caller
            self._plugin_skill_attempt_tokens.pop(skill_id, None)
            # an older uninstall verdict must not discard this attempt
            self._plugin_skill_unload_pending.discard(skill_id)
            return True

    def _release_plugin_skill_load(self, skill_id):
        """Clear the in-progress marker for a skill load attempt."""
        with self._plugin_skills_lock:
            self._loading_plugin_skills.discard(skill_id)
            self._plugin_skill_serials.pop(skill_id, None)

    def _record_plugin_skill_version(self, skill_id: str,
                                     version: Optional[str] = None) -> None:
        """Remember the installed version a freshly loaded skill was read from.

        The caller passes the version it read before the load. Reading it here
        would record an upgrade that landed during the load against the old
        code, and the upgrade check would then leave that code answering.
        """
        if version is None:
            version = skill_upgrades.declared_skill_versions().get(skill_id)
        if version is None:
            return
        with self._plugin_skills_lock:
            self._plugin_skill_versions[skill_id] = version

    def _should_retry_plugin_skill(self, skill_id: str) -> bool:
        """True when the backoff of a previously failed load has elapsed."""
        with self._plugin_skills_lock:
            failure = self._plugin_skill_failures.get(skill_id)
        if failure is None:
            return True
        attempts, last_attempt = failure
        delay = min(PLUGIN_SKILL_RETRY_BASE_SECONDS * (2 ** (attempts - 1)),
                    PLUGIN_SKILL_RETRY_MAX_SECONDS)
        return time.time() - last_attempt >= delay

    def _record_plugin_skill_failure(self, skill_id: str) -> None:
        """Record a failed load, extending the backoff."""
        with self._plugin_skills_lock:
            attempts, _ = self._plugin_skill_failures.get(skill_id, (0, 0.0))
            self._plugin_skill_failures[skill_id] = (attempts + 1, time.time())

    def _clear_plugin_skill_failure(self, skill_id: str) -> None:
        """Forget the backoff of a skill."""
        with self._plugin_skills_lock:
            self._plugin_skill_failures.pop(skill_id, None)

    def _defer_skill_load_until_startup_complete(self):
        """True when startup is not complete, and the load is queued for it."""
        with self._startup_lock:
            if self._startup_complete_event.is_set():
                return False
            self._deferred_skill_load_event.set()
            return True

    def _mark_startup_complete_and_consume_deferred(self):
        """Mark startup complete; True if a load was deferred meanwhile."""
        with self._startup_lock:
            self._startup_complete_event.set()
            deferred_skill_load_pending = self._deferred_skill_load_event.is_set()
            self._deferred_skill_load_event.clear()
            return deferred_skill_load_pending

    def _process_deferred_skill_load(self):
        """Replay the deferred load for the best connectivity reached."""
        if self._connected_event.is_set():
            self._load_on_internet()
        elif self._network_event.is_set():
            self._load_on_network()
        elif self._gui_event.is_set():
            self._load_new_skills()

    def handle_gui_connected(self, message):
        """Handle ``mycroft.gui.available``."""
        # a GUI such as mobile may ask that skills never unload
        self._allow_state_reloads = not message.data.get("permanent", False)
        if not self._gui_event.is_set():
            LOG.debug("GUI Connected")
            self._gui_event.set()
            if self._defer_skill_load_until_startup_complete():
                return
            self._load_new_skills()

    def handle_gui_disconnected(self, message: Message) -> None:
        """Handle ``mycroft.gui.unavailable``."""
        if self._allow_state_reloads:
            self._gui_event.clear()
            self._unload_on_gui_disconnect()

    def handle_internet_disconnected(self, message: Message) -> None:
        """Handle ``mycroft.internet.disconnected``."""
        if self._allow_state_reloads:
            self._connected_event.clear()
            self._unload_on_internet_disconnect()

    def handle_network_disconnected(self, message: Message) -> None:
        """Handle ``mycroft.network.disconnected``."""
        if self._allow_state_reloads:
            self._network_event.clear()
            self._unload_on_network_disconnect()

    def handle_internet_connected(self, message: Message) -> None:
        """Handle ``mycroft.internet.connected``."""
        if not self._connected_event.is_set():
            LOG.debug("Internet Connected")
            self._network_event.set()
            self._connected_event.set()
            if self._defer_skill_load_until_startup_complete():
                return
            self._load_on_internet()

    def handle_network_connected(self, message: Message) -> None:
        """Handle ``mycroft.network.connected``."""
        if not self._network_event.is_set():
            LOG.debug("Network Connected")
            self._network_event.set()
            if self._defer_skill_load_until_startup_complete():
                return
            self._load_on_network()

    def load_plugin_skills(self, network: Optional[bool] = None, internet: Optional[bool] = None) -> bool:
        """Load the untracked plugin skills; True if any was loaded."""
        return bool(self._load_untracked_plugin_skills(network=network, internet=internet))

    def _load_untracked_plugin_skills(self, network: Optional[bool] = None,
                                      internet: Optional[bool] = None) -> List[str]:
        """Load every discoverable untracked plugin skill; returns the loaded ids in discovery order."""
        # every startup path reaches here
        self._upgrades.set_baseline()
        loaded: List[str] = []
        if network is None:
            network = self._network_event.is_set()
        if internet is None:
            internet = self._connected_event.is_set()
        plugins = find_skill_plugins()
        # one metadata scan per pass, not one per skill: each scan walks every
        # installed distribution's entry points
        versions = skill_upgrades.declared_skill_versions()
        blacklist = self.blacklist
        candidates: List[Tuple[str, type]] = []
        for skill_id, plug in plugins.items():
            if skill_id in blacklist:
                if skill_id not in self._logged_skill_warnings:
                    self._logged_skill_warnings.add(skill_id)
                    LOG.warning(f"{skill_id} is blacklisted, it will NOT be loaded")
                    LOG.info(f"Consider uninstalling {skill_id} instead of blacklisting it")
                continue
            if (self._is_plugin_skill_tracked(skill_id)
                    or not self._should_retry_plugin_skill(skill_id)):
                continue
            skill_loader = self._get_plugin_skill_loader(skill_id, init_bus=False,
                                                         skill_class=plug)
            requirements = skill_loader.runtime_requirements
            if not network and requirements.network_before_load:
                continue
            if not internet and requirements.internet_before_load:
                continue
            candidates.append((skill_id, plug))

        # Every candidate is queued with a token. A worker loads it only if
        # its token is still the queued one: an uninstall sweep that runs while
        # it waits withdraws the token (`_unload_undiscoverable_plugin_skills`),
        # and a later pass that queues the same id again replaces it.
        queued = [(skill_id, plug, object()) for skill_id, plug in candidates]
        with self._plugin_skills_lock:
            for skill_id, _, token in queued:
                self._queued_plugin_skills[skill_id] = token
        try:
            workers = min(self.skill_load_workers, len(queued))
            if workers <= 1:
                for skill_id, plug, token in queued:
                    if self._load_candidate_skill(skill_id, plug, versions.get(skill_id), token):
                        loaded.append(skill_id)
                return loaded
            LOG.info(f"Loading {len(queued)} skills with {workers} parallel workers")
            results = self._load_candidates_in_parallel(queued, versions, workers)
            return [skill_id for skill_id, _, _ in queued if results.get(skill_id)]
        finally:
            # candidates the pass did not start (the manager stopped) leave the queue
            with self._plugin_skills_lock:
                for skill_id, _, token in queued:
                    if self._queued_plugin_skills.get(skill_id) is token:
                        del self._queued_plugin_skills[skill_id]

    def _load_candidates_in_parallel(self, queued: List[Tuple[str, type, object]],
                                     versions: Dict[str, str], workers: int) -> Dict[str, bool]:
        """Load queued candidates on `workers` daemon threads; returns id -> loaded.

        Daemon threads, not a ``ThreadPoolExecutor``: the interpreter joins an
        executor's threads at exit, so a skill whose ``initialize()`` never
        returns would keep the process from exiting. The pass itself still
        waits for every load it started, as the sequential pass does.

        Args:
            queued (list): ``(skill_id, skill class, token)`` in discovery order.
            versions (dict): Installed versions read by the pass.
            workers (int): Number of threads, at least 2.

        Returns:
            Dict[str, bool]: Whether each started candidate loaded.
        """
        pending = list(queued)
        results: Dict[str, bool] = {}
        lock = threading.Lock()

        def work() -> None:
            while True:
                with lock:
                    if not pending:
                        return
                    skill_id, plug, token = pending.pop(0)
                try:
                    ok = self._load_candidate_skill(skill_id, plug, versions.get(skill_id), token)
                except Exception:
                    LOG.exception(f"Parallel load of skill {skill_id} failed")
                    ok = False
                with lock:
                    results[skill_id] = ok

        threads = [Thread(target=work, name=f"skill-load_{index}", daemon=True)
                   for index in range(workers)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()
        return results

    @property
    def skill_load_workers(self) -> int:
        """How many skills a discovery pass loads at once.

        Read from ``skills.parallel_load_workers`` of the current configuration
        on each pass, so a reloaded ``mycroft.conf`` applies to the next pass.
        ``1`` (the default), ``0``, a negative number, a fraction such as
        ``2.5`` or a value that is not a number loads one skill after another.

        Returns:
            int: The number of worker threads, at least 1.
        """
        value = Configuration().get("skills", {}).get("parallel_load_workers", 1)
        if isinstance(value, bool):
            return 1
        try:
            if isinstance(value, float) and not value.is_integer():
                raise ValueError(value)
            return max(1, int(value))
        except (TypeError, ValueError, OverflowError):
            LOG.warning(f"skills.parallel_load_workers must be a whole number, "
                        f"not {value!r}; loading skills one at a time")
            return 1

    def _load_candidate_skill(self, skill_id: str, skill_plugin: type,
                              version: Optional[str], token: object) -> bool:
        """Reserve and load one skill a discovery pass queued.

        Args:
            skill_id (str): ID of the skill.
            skill_plugin (type): The skill class discovery returned.
            version (str): The installed version read by the pass, or None.
            token (object): The token the pass queued the skill with.

        Returns:
            bool: True if this call loaded the skill.
        """
        with self._plugin_skills_lock:
            # withdrawn by an uninstall sweep, or queued again by a later pass
            if self._queued_plugin_skills.get(skill_id) is not token:
                return False
            del self._queued_plugin_skills[skill_id]
            if self._stop_event.is_set():
                return False
            if not self._reserve_plugin_skill_load(skill_id):
                return False
            # the attempt keeps the candidate's identity, so an uninstall
            # sweep that saw it queued still judges it once it has started
            self._plugin_skill_attempt_tokens[skill_id] = token
        return self._load_plugin_skill(skill_id, skill_plugin, reserved=True,
                                       version=version,
                                       version_read=True) is not None

    def _get_internal_skill_bus(self) -> MessageBusClient:
        """The shared bus, or a private connection per skill when ``shared_connection`` is off."""
        if self.config["websocket"].get("shared_connection", True):
            return self.bus
        # a skill on the shared bus can manipulate the bus of every other skill
        # (https://github.com/EvilJarbas/BusBrickerSkill)
        bus = MessageBusClient(cache=True)
        bus.run_in_thread()
        return bus

    def _get_plugin_skill_loader(self, skill_id: str, init_bus: bool = True,
                                  skill_class: Optional[type] = None) -> PluginSkillLoader:
        """Build a loader, with a skill bus only when `init_bus` is set."""
        bus = self._get_internal_skill_bus() if init_bus else None
        loader = PluginSkillLoader(bus, skill_id)
        if skill_class:
            loader.skill_class = skill_class
        return loader

    def _load_plugin_skill(self, skill_id: str, skill_plugin: type, reserved: bool = False,
                           version: Optional[str] = None,
                           version_read: bool = False) -> Optional[PluginSkillLoader]:
        """Load a plugin skill; returns its loader, or None if the load failed or was abandoned.

        `reserved`: the caller already reserved the load. `version_read`: the
        caller already read the versions, so a None `version` means none declared.
        """
        if not reserved and not self._reserve_plugin_skill_load(skill_id):
            LOG.debug(f"Skipping duplicate load attempt for {skill_id}; load already in progress")
            return None

        # Read before the load so it belongs to `skill_plugin`, not to an
        # upgrade landing during the load.
        if version is None and not version_read:
            version = skill_upgrades.declared_skill_versions().get(skill_id)

        skill_loader = None
        try:
            skill_loader = self._get_plugin_skill_loader(skill_id, skill_class=skill_plugin)
            load_status = skill_loader.load(skill_plugin)
        except Exception:
            LOG.exception(f'Load of skill {skill_id} failed!')
            load_status = False
        finally:
            with self._plugin_skills_lock:
                # one step: a sweep lands before (honoured here) or after
                # (detaches the loader itself)
                abandoned = skill_id in self._plugin_skill_unload_pending
                self._plugin_skill_unload_pending.discard(skill_id)
                if skill_loader is not None and not abandoned:
                    # the loader keeps the attempt's serial while it is tracked
                    self.plugin_skills[skill_id] = skill_loader
                else:
                    self._plugin_skill_serials.pop(skill_id, None)
                    self._plugin_skill_attempt_tokens.pop(skill_id, None)
                self._loading_plugin_skills.discard(skill_id)
            if abandoned:
                # not a failure: a reinstall must load on the next scan
                self._clear_plugin_skill_failure(skill_id)
                self._logged_skill_warnings.discard(skill_id)
                LOG.info(f"Discarding {skill_id}: its package was uninstalled "
                         f"while the skill was loading")
                self._shutdown_skill_loader(skill_loader)
            elif skill_loader is not None:
                if load_status:
                    self._clear_plugin_skill_failure(skill_id)
                    self._record_plugin_skill_version(skill_id, version)
                    # emitted after tracking, never for an abandoned load
                    self.bus.emit(Message("mycroft.skill.loaded", {"skill_id": skill_id}))
            else:
                # raised before a loader existed: back off, or every scan retries
                self._record_plugin_skill_failure(skill_id)

        if abandoned:
            return None
        return skill_loader if load_status else None

    def wait_for_intent_service(self) -> None:
        """Block until the intent service is ready; raises RuntimeError on stop or timeout."""
        max_wait: int = self.config.get("skills", {}).get("intent_service_timeout", 300)
        elapsed: int = 0
        start_time = time.monotonic()
        if self.intents is not None:
            # in-process: read its state instead of a bus round trip per poll
            while not self._stop_event.is_set() and elapsed < max_wait:
                if self.intents.status.state >= ProcessState.READY:
                    return
                self._stop_event.wait(0.05)
                elapsed = int(time.monotonic() - start_time)
        while not self._stop_event.is_set() and elapsed < max_wait:
            response = self.bus.wait_for_response(
                Message('mycroft.intents.is_ready',
                        context={"source": "skills", "destination": "intents"}),
                timeout=5)
            if response and response.data.get('status'):
                return
            self._stop_event.wait(1)
            elapsed = int(time.monotonic() - start_time)
        if self._stop_event.is_set():
            raise RuntimeError("Skill manager stopped while waiting for intent service")
        raise RuntimeError(
            f"IntentService did not become ready within {max_wait} seconds; "
            "check that the intent service process is running and connected to the bus"
        )

    def run(self) -> None:
        """Run the skill manager thread."""
        self.status.set_alive()

        LOG.debug("Waiting for IntentService startup")
        self.wait_for_intent_service()
        LOG.debug("IntentService reported ready")

        if self._use_deferred_loading:
            # Legacy deferred loading: defer connectivity-triggered loads until intent service is ready
            self._load_on_startup()
            if self._mark_startup_complete_and_consume_deferred():
                self._process_deferred_skill_load()

            # trigger a sync so we dont need to wait for the plugin to volunteer info
            self._sync_skill_loading_state()

            if not all((self._network_loaded.is_set(),
                        self._internet_loaded.is_set())):
                self.bus.emit(Message(
                    'mycroft.skills.error',
                    {'internet_loaded': self._internet_loaded.is_set(),
                     'network_loaded': self._network_loaded.is_set()}))
        else:
            # Default: load all skills unconditionally at startup
            self._load_new_skills()

        self.bus.emit(Message('mycroft.skills.initialized'))

        self.status.set_ready()

        LOG.info("ovos-core is ready! additional skills can now be loaded")

        while not self._stop_event.wait(30):
            try:
                self._load_new_skills()
                self._watchdog()
            except Exception:
                LOG.exception('Something really unexpected has occurred '
                              'and the skill manager loop safety harness was '
                              'hit.')

    def _load_on_network(self) -> None:
        """Load skills that require a network connection."""
        if self._detected_installed_skills:  # ensure we have skills installed
            LOG.info('Loading skills that require network...')
            self._load_new_skills(network=True, internet=False)
        self._network_loaded.set()

    def _load_on_internet(self) -> None:
        """Load skills that require both internet and network connections."""
        if self._detected_installed_skills:  # ensure we have skills installed
            LOG.info('Loading skills that require internet (and network)...')
            self._load_new_skills(network=True, internet=True)
        self._internet_loaded.set()
        self._network_loaded.set()

    def _unload_on_network_disconnect(self) -> None:
        """Unload skills that require a network connection to work."""
        # TODO - implementation missing

    def _unload_on_internet_disconnect(self) -> None:
        """Unload skills that require an internet connection to work."""
        # TODO - implementation missing

    def _unload_on_gui_disconnect(self) -> None:
        """Unload skills that require a GUI to work."""
        # TODO - implementation missing

    def _load_on_startup(self) -> None:
        """Handle offline skills load on startup."""
        if self._detected_installed_skills:  # ensure we have skills installed
            LOG.info('Loading offline skills...')
            self._load_new_skills(network=False, internet=False)

    def _load_new_skills(self, network: Optional[bool] = None,
                          internet: Optional[bool] = None) -> List[str]:
        """Load the skills installed since startup; returns the loaded ids.

        Unset `network`/`internet` come from the connectivity events when
        deferred loading is on, and are True otherwise.
        """
        if network is None:
            network = self._network_event.is_set() if self._use_deferred_loading else True
        if internet is None:
            internet = self._connected_event.is_set() if self._use_deferred_loading else True

        loaded = self._load_untracked_plugin_skills(network=network, internet=internet)

        if loaded:
            # fire-and-forget: engines with a deferred training step (padatious)
            # train now; no reply exists to wait for
            LOG.debug("Requesting pipeline intent training")
            self.bus.emit(Message("mycroft.skills.train"))
        return loaded

    def _rescan_plugin_skills(self) -> List[str]:
        """Run one discovery pass now; returns the loaded ids.

        Before the manager is ready ``run()`` owns the first load, which waits
        for the intent service so no registration is lost.
        """
        if not self.is_all_loaded():
            LOG.debug("Skill manager is not ready yet, leaving the new skills to the startup load")
            return []
        try:
            return self._load_new_skills()
        except Exception:
            LOG.exception("Failed to load newly installed skills")
            return []

    def handle_install_complete(self, message: Message) -> None:
        """Reload upgraded skills and load new ones after an install.complete message."""
        # Order matters: a skill built while an upgraded dependency is still
        # cached uses the old library, and a rescan first would record a skill
        # built from stale modules against the new version.
        forgotten = self._upgrades.forget_upgraded_dependencies()
        if forgotten:
            LOG.info(f"Forgot upgraded dependencies before reloading: {forgotten}")
        reloaded = self._reload_upgraded_plugin_skills()
        if reloaded:
            LOG.info(f"Reloaded skills the installer upgraded: {reloaded}")
        loaded = self._rescan_plugin_skills()
        if loaded:
            LOG.info(f"Loaded skills reported by the installer: {loaded}")
        if reloaded and not loaded:
            # a reload registers intents too, and the scan trains only after a load
            self.bus.emit(Message("mycroft.skills.train"))

    def handle_rescan_request(self, message: Message) -> None:
        """Rescan on ``skillmanager.rescan``; the response carries the loaded ids as ``loaded``."""
        loaded = self._rescan_plugin_skills()
        self.bus.emit(message.response({"loaded": loaded}))

    def _unload_plugin_skill(self, skill_id: str) -> None:
        """Unload a plugin skill."""
        # shut down outside the lock: skill shutdown code may re-enter it
        skill_loader = None
        with self._plugin_skills_lock:
            if skill_id in self.plugin_skills:
                LOG.info('Unloading plugin skill: ' + skill_id)
                skill_loader = self.plugin_skills.pop(skill_id)
                self._plugin_skill_serials.pop(skill_id, None)
                self._plugin_skill_versions.pop(skill_id, None)

        self._shutdown_skill_loader(skill_loader)

    def _shutdown_skill_loader(self, skill_loader: Optional[PluginSkillLoader]) -> None:
        """Shut down a detached loader; the caller must not hold ``_plugin_skills_lock``."""
        if skill_loader is None or skill_loader.instance is None:
            return
        try:
            skill_loader.instance.shutdown()
        except Exception:
            LOG.exception('Failed to run skill specific shutdown code: ' + skill_loader.skill_id)
        try:
            skill_loader.instance.default_shutdown()
        except Exception:
            LOG.exception('Failed to shutdown skill: ' + skill_loader.skill_id)

    def _forget_skill_modules(self, skill_id: str) -> None:
        """Drop a skill's package from the import cache, or a reload gets the old code."""
        loader = self.plugin_skills.get(skill_id)
        skill_class = loader.skill_class if loader else None
        module = getattr(skill_class, "__module__", "") or ""
        package = module.split(".")[0]
        if not package:
            LOG.debug(f"No module recorded for {skill_id}, leaving the import cache alone")
            return
        for name in [n for n in list(sys.modules)
                     if n == package or n.startswith(f"{package}.")]:
            sys.modules.pop(name, None)
        importlib.invalidate_caches()

    def _reload_upgraded_plugin_skills(self) -> List[str]:
        """Reload the loaded plugin skills whose installed version changed.

        Discovery only loads new skills, so an upgrade in place would keep the
        old code answering until a restart. Returns the reloaded ids.
        """
        installed = skill_upgrades.declared_skill_versions()
        if not installed:
            return []
        with self._plugin_skills_lock:
            loaded = dict(self._plugin_skill_versions)
        upgraded = [skill_id for skill_id, was in loaded.items()
                    if skill_id in installed and installed[skill_id] != was]
        reloaded: List[str] = []
        for skill_id in upgraded:
            now = installed[skill_id]
            LOG.info(f"{skill_id} was upgraded {loaded[skill_id]} -> {now}, reloading it")
            self._forget_skill_modules(skill_id)
            self._unload_plugin_skill(skill_id)
            # Hold the reservation for the whole attempt: `_load_plugin_skill()`
            # returns None both for "my load failed" and "a scan got there
            # first", and the detach below must only drop this attempt's loader.
            if not self._reserve_plugin_skill_load(skill_id):
                LOG.debug(f"{skill_id} is already being loaded, leaving its upgrade to that attempt")
                continue
            try:
                plugins = find_skill_plugins()
            except Exception:
                LOG.exception(f"Could not rediscover {skill_id} after its upgrade")
                self._release_plugin_skill_load(skill_id)
                continue
            # re-read after the purge: the version behind the rediscovered class
            now = skill_upgrades.declared_skill_versions().get(skill_id, now)
            plug = plugins.get(skill_id)
            if plug is None:
                # package gone or import broken; the undiscoverable pass owns this
                LOG.warning(f"{skill_id} is not discoverable after its upgrade, leaving it unloaded")
                with self._plugin_skills_lock:
                    self._plugin_skill_versions.pop(skill_id, None)
                self._release_plugin_skill_load(skill_id)
                continue
            # `_load_plugin_skill()` releases the reservation itself; releasing
            # again would take the serial from the tracked loader
            if self._load_plugin_skill(skill_id, plug, reserved=True, version=now):
                reloaded.append(skill_id)
            else:
                # a failed load stays tracked with no version or retry record,
                # so no scan would ever load it again
                LOG.warning(f"{skill_id} failed to load after its upgrade, detaching it for retry")
                self._unload_plugin_skill(skill_id)
                self._record_plugin_skill_failure(skill_id)
        return reloaded

    def _unload_undiscoverable_plugin_skills(self) -> List[str]:
        """Unload the tracked plugin skills whose package is gone; returns their ids."""
        # Snapshot before reading the packages: an attempt started after this
        # point is not this pass's to remove, and its serial tells it apart.
        with self._plugin_skills_lock:
            judged = {skill_id: self._plugin_skill_serials.get(skill_id)
                      for skill_id in set(self.plugin_skills) | self._loading_plugin_skills}
            queued = dict(self._queued_plugin_skills)
        try:
            discoverable = set(find_skill_plugins())
        except Exception:
            LOG.exception("Plugin skill discovery failed, keeping the loaded skills")
            return []
        # a broken import looks like an uninstall in `discoverable`; the
        # declared entry points tell them apart, so never unload on import failure
        declared = skill_upgrades.declared_skill_plugins()
        if declared is None:
            LOG.warning("The installed skill entry points could not be read, so a "
                        "missing plugin skill cannot be told from one that would not "
                        "import; keeping the loaded skills")
            return []
        installed = discoverable | declared
        if not discoverable and declared:
            LOG.warning(f"Plugin skill discovery returned nothing while {len(declared)} "
                        f"skill entry points are still installed; keeping them")
        with self._plugin_skills_lock:
            gone = [skill_id for skill_id, serial in judged.items()
                    if skill_id not in installed
                    and self._plugin_skill_serials.get(skill_id) == serial]
            # a candidate that was queued when this pass looked and that a
            # worker has claimed since: its attempt (loading, or loaded) carries
            # the token this pass saw, so the verdict reaches it
            gone += [skill_id for skill_id, token in queued.items()
                     if skill_id not in installed and skill_id not in judged
                     and self._plugin_skill_attempt_tokens.get(skill_id) is token]
            removed = [skill_id for skill_id in gone if skill_id in self.plugin_skills]
            # detach under the deciding lock and keep the loader, not the id:
            # a replacement may be loaded under the same id once it is untracked
            detached = [(skill_id, self.plugin_skills.pop(skill_id))
                        for skill_id in removed]
            for skill_id in removed:
                self._plugin_skill_serials.pop(skill_id, None)
                self._plugin_skill_attempt_tokens.pop(skill_id, None)
            # a failed load leaves a backoff record, which a reinstall must not wait out
            stale_failures = [skill_id for skill_id in self._plugin_skill_failures
                              if skill_id not in installed]
            # a load in flight has no loader to detach; leave the verdict for
            # `_load_plugin_skill`. Only reservations judged above get it: a
            # later one belongs to a reinstall.
            self._plugin_skill_unload_pending.update(
                skill_id for skill_id in gone
                if skill_id in self._loading_plugin_skills)
            # a candidate still waiting for a worker is withdrawn, so it never
            # loads the class its pass captured; a token queued after the
            # snapshot belongs to a reinstall and stays
            for skill_id, token in queued.items():
                if (skill_id not in installed
                        and self._queued_plugin_skills.get(skill_id) is token):
                    del self._queued_plugin_skills[skill_id]
        for skill_id, skill_loader in detached:
            LOG.info('Unloading plugin skill: ' + skill_id)
            self._shutdown_skill_loader(skill_loader)
        for skill_id in set(removed) | set(stale_failures):
            self._clear_plugin_skill_failure(skill_id)
            self._logged_skill_warnings.discard(skill_id)
        return removed

    def handle_uninstall_complete(self, message: Message) -> None:
        """Unload the plugin skills an uninstall.complete message removed."""
        removed = self._unload_undiscoverable_plugin_skills()
        if removed:
            LOG.info(f"Unloaded skills removed by the installer: {removed}")

    def is_alive(self, message: Optional[Message] = None) -> bool:
        """True once the manager is alive."""
        return self.status.state >= ProcessState.ALIVE

    def is_all_loaded(self, message: Optional[Message] = None) -> bool:
        """True once the manager is ready."""
        return self.status.state == ProcessState.READY

    def send_skill_list(self, message: Optional[Message] = None) -> None:
        """Send list of loaded skills."""
        try:
            message_data = {}
            # TODO handle external skills, OVOSAbstractApp/Hivemind skills are not accounted for
            with self._plugin_skills_lock:
                skills = dict(self.plugin_skills)
            for skill_loader in skills.values():
                message_data[skill_loader.skill_id] = {
                    "active": skill_loader.active and skill_loader.loaded,
                    "id": skill_loader.skill_id}

            self.bus.emit(Message('mycroft.skills.list', data=message_data))
        except Exception:
            LOG.exception('Failed to send skill list')

    def deactivate_skill(self, message: Message) -> None:
        """Deactivate a skill."""
        try:
            # TODO handle external skills, OVOSAbstractApp/Hivemind skills are not accounted for
            with self._plugin_skills_lock:
                skills = dict(self.plugin_skills)
            for skill_loader in skills.values():
                if message.data['skill'] == skill_loader.skill_id:
                    LOG.info("Deactivating (unloading) skill: " + skill_loader.skill_id)
                    skill_loader.deactivate()
                    self.bus.emit(message.response())
        except Exception as err:
            LOG.exception('Failed to deactivate ' + message.data['skill'])
            self.bus.emit(message.response({'error': f'failed: {err}'}))

    def deactivate_except(self, message: Message) -> None:
        """Deactivate all skills except the provided."""
        try:
            skill_to_keep = message.data['skill']
            LOG.info(f'Deactivating (unloading) all skills except {skill_to_keep}')
            # TODO handle external skills, OVOSAbstractApp/Hivemind skills are not accounted for
            with self._plugin_skills_lock:
                skills = dict(self.plugin_skills)
            for skill in skills.values():
                if skill.skill_id != skill_to_keep:
                    skill.deactivate()
            if not any(skill.skill_id == skill_to_keep for skill in skills.values()):
                LOG.warning(f"Couldn't find skill {skill_to_keep}")
        except Exception:
            LOG.exception('An error occurred during skill deactivation!')

    def activate_skill(self, message: Message) -> None:
        """Activate a deactivated skill."""
        try:
            # TODO handle external skills, OVOSAbstractApp/Hivemind skills are not accounted for
            with self._plugin_skills_lock:
                skills = dict(self.plugin_skills)
            for skill_loader in skills.values():
                if (message.data['skill'] in ('all', skill_loader.skill_id)
                        and not skill_loader.active):
                    skill_loader.activate()
                    self.bus.emit(message.response())
        except Exception as err:
            LOG.exception(f'Couldn\'t activate (load) skill {message.data["skill"]}')
            self.bus.emit(message.response({'error': f'failed: {err}'}))

    def stop(self) -> None:
        """Alias for `shutdown`."""
        self.shutdown()

    def shutdown(self) -> None:
        """Tell the manager to shutdown."""
        self.status.set_stopping()
        self._stop_event.set()

        # Do a clean shutdown of all skills
        for skill_id in list(self.plugin_skills.keys()):
            try:
                self._unload_plugin_skill(skill_id)
            except Exception as e:
                LOG.error(f"Failed to cleanly unload skill '{skill_id}' ({e})")
        if self.intents:
            try:
                self.intents.shutdown()
            except Exception as e:
                LOG.error(f"Failed to cleanly unload intent service ({e})")
        if self.osm:
            try:
                self.osm.shutdown()
            except Exception as e:
                LOG.error(f"Failed to cleanly unload skill installer ({e})")
        if self.event_scheduler:
            try:
                self.event_scheduler.shutdown()
            except Exception as e:
                LOG.error(f"Failed to cleanly unload event scheduler ({e})")
        if self._settings_watchdog:
            try:
                self._settings_watchdog.shutdown()
            except Exception as e:
                LOG.error(f"Failed to cleanly unload settings watchdog ({e})")
