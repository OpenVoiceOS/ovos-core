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

import copy
import json
import re
import time
from contextlib import contextmanager
from concurrent.futures import ThreadPoolExecutor, TimeoutError as FutureTimeoutError
from functools import wraps
from threading import Condition, Event, Lock, Thread, Timer, get_ident
from uuid import uuid4
from collections import defaultdict, deque
from typing import Dict, Iterator, Optional, Sequence, Tuple, Callable, List

import requests
from ovos_bus_client.message import Message
from ovos_bus_client.session import (SessionManager, Session, MalformedSession,
                                     session_carrier, _CONTEXT_LOCK)
from ovos_bus_client.util import get_message_lang
from ovos_config.config import Configuration
from ovos_config.locale import get_valid_languages
from ovos_spec_tools import (closest_lang, drop_unregistered_typed_slots,
                             standardize_lang, validate_typed_slots,
                             MalformedTypedSlots, SpecMessage)
from ovos_spec_tools.context import resolve_key
from ovos_spec_tools.session import resolve_session_id
from ovos_utils.log import LOG
from ovos_utils.metrics import Stopwatch
from ovos_utils.process_utils import ProcessStatus, StatusCallbackMap
from ovos_utils.thread_utils import create_daemon

from ovos_core._metrics import (
    INTENT_ACTIVATION,
    INTENT_DISPATCH,
    INTENT_HANDLER_SCHEDULE,
    INTENT_MATCHED_EMIT,
    INTENT_MATCHING,
    INTENT_PIPELINE_BUILD,
    INTENT_TRANSFORM,
    LANGUAGE_RESOLUTION,
    SESSION_STAMP,
    SESSION_VALIDATION,
    SKILL_SELECTION,
    UTTERANCE_DISPATCH,
    UTTERANCE_FINALIZE,
    UTTERANCE_PREPROCESS,
    UTTERANCE_TRANSFORM,
    performance_histograms,
    pipeline_matching_histogram,
)
from ovos_core.transformers import (IntentTransformersService,
                                    MetadataTransformersService,
                                    TypedSlotsTransformersService,
                                    UtteranceTransformersService)
from ovos_core.intent_services.dispatcher import IntentDispatcher, DEFAULT_HANDLER_TIMEOUT
from ovos_core.intent_services.manifest import IntentManifest
from ovos_core.intent_services.registrations import Listeners, RegistrationLog
from ovos_core.intent_services.working_session import (
    close_round, open_round, pruned_entries, raw_session_id, record_pruned, round_session,
)
from ovos_core.version import OVOS_VERSION_STR, VERSION_MAJOR
from ovos_plugin_manager.pipeline import OVOSPipelineFactory
from ovos_plugin_manager.templates.pipeline import (IntentHandlerMatch, ConfidenceMatcherPipeline,
                                                    PipelinePlugin)

from ovos_spec_tools.context import (
    gate_satisfied,
    context_supplied_slots,
    prune as prune_intent_context,
    decrement as decrement_intent_context,
)


# legacy matcher id -> installed plugin id (with confidence suffix)
_PIPELINE_MIGRATION_MAP = {
    "converse": "ovos-converse-pipeline-plugin",
    "common_qa": "ovos-common-query-pipeline-plugin",
    "fallback_high": "ovos-fallback-pipeline-plugin-high",
    "fallback_medium": "ovos-fallback-pipeline-plugin-medium",
    "fallback_low": "ovos-fallback-pipeline-plugin-low",
    "stop_high": "ovos-stop-pipeline-plugin-high",
    "stop_medium": "ovos-stop-pipeline-plugin-medium",
    "stop_low": "ovos-stop-pipeline-plugin-low",
    "adapt_high": "ovos-adapt-pipeline-plugin-high",
    "adapt_medium": "ovos-adapt-pipeline-plugin-medium",
    "adapt_low": "ovos-adapt-pipeline-plugin-low",
    "padacioso_high": "ovos-padacioso-pipeline-plugin-high",
    "padacioso_medium": "ovos-padacioso-pipeline-plugin-medium",
    "padacioso_low": "ovos-padacioso-pipeline-plugin-low",
    "padatious_high": "ovos-padatious-pipeline-plugin-high",
    "padatious_medium": "ovos-padatious-pipeline-plugin-medium",
    "padatious_low": "ovos-padatious-pipeline-plugin-low",
    "ocp_high": "ovos-ocp-pipeline-plugin-high",
    "ocp_medium": "ovos-ocp-pipeline-plugin-medium",
    "ocp_low": "ovos-ocp-pipeline-plugin-low",
    "ocp_legacy": "ovos-ocp-pipeline-plugin-legacy"
}

_PIPELINE_RE = re.compile(r'-(high|medium|low)$')

# PIPELINE-1 §4.4 match bound in seconds; overrides: ``intents.<pipe_id>.match_timeout``,
# then ``intents.match_timeout``
DEFAULT_MATCH_TIMEOUT = 10
# Worker budget per plugin id. One pool per plugin, so a hung plugin only fills
# its own pool. Overrides: ``intents.<pipe_id>.match_workers``, then ``intents.match_workers``
DEFAULT_MATCH_WORKERS = 4

# Time limits of a pipeline reload in seconds, each one a key of ``intents``
RELOAD_LIMITS = {
    # for the utterance in progress, and the answer of a pipeline plugin, to end
    "reload_drain_timeout": 30,
    # for one plugin to take one restored registration
    "reload_replay_timeout": 1,
    # for one plugin to train the restored intents
    "reload_train_timeout": 120,
    # for the whole reload, before the utterances that wait go on without its end
    "reload_intake_timeout": 180,
}

# Utterances kept until a reload ends, key ``intents.reload_max_waiting``. They run
# one after the other, so the last of a long list gets a very late answer.
RELOAD_MAX_WAITING = 32

# PIPELINE-1 §5.5 / SESSION-1 §3: a plugin's ``updated_session`` cannot change these
_DEPLOYMENT_OWNED_SESSION_FIELDS = (
    "pipeline",
    "audio_transformers", "utterance_transformers", "metadata_transformers",
    "intent_transformers", "dialog_transformers", "tts_transformers",
    "blacklisted_skills", "blacklisted_intents", "blacklisted_pipelines",
    "site_id",
)

# PIPELINE-1 §7.3 reserved intent_names whose dispatch does not push an activation.
# ``fallback`` and ``global_stop`` are absent on purpose: they push (FALLBACK-1 §6.3, STOP-1 §2).
_ACTIVATION_PUSH_SUPPRESSED = {"converse", "response", "stop", "common_query"}

# Producers whose match_types carry no reserved intent_name, so §7.3 suppression is
# keyed on the pipeline id instead. Dropped in ovos-core
# _RESERVED_PIPELINE_FALLBACK_REMOVAL_VERSION. The fallback plugin must stay absent.
_RESERVED_NAME_PIPELINES = {
    "ovos-converse-pipeline-plugin",
    "ovos-common-query-pipeline-plugin",
}

_RESERVED_PIPELINE_FALLBACK_REMOVAL_VERSION = f"{VERSION_MAJOR + 1}.0.0"


def _produces_reserved_name(pipeline_id: Optional[str]) -> bool:
    """Whether ``pipeline_id`` is a producer listed in ``_RESERVED_NAME_PIPELINES``."""
    return bool(pipeline_id) and _PIPELINE_RE.sub("", pipeline_id) in _RESERVED_NAME_PIPELINES


def _replace_intent_context(sess, new_ctx: dict) -> None:
    """Replace the contents of ``sess.intent_context`` in place.

    Live views hold the same dict object (ovos-bus-client ``_CONTEXT_LOCK`` contract).
    """
    with _CONTEXT_LOCK:
        if sess.intent_context is None:
            sess.intent_context = {}
        sess.intent_context.clear()
        sess.intent_context.update(new_ctx)


def on_started():
    LOG.info('IntentService is starting up.')


def on_alive():
    LOG.info('IntentService is alive.')


def on_ready():
    LOG.info('IntentService is ready.')


def on_error(e='Unknown'):
    LOG.info(f'IntentService failed to launch ({e})')


def on_stopping():
    LOG.info('IntentService is shutting down...')


def _after_reload(handler: Callable) -> Callable:
    """Keep the utterance for later while a pipeline reload runs."""
    @wraps(handler)
    def wrapper(self, message: Message):
        self._run_or_keep(handler, message)
    return wrapper


class IntentService:
    """OVOS intent service: runs each utterance through the configured pipeline."""

    # class-level defaults for ``IntentService.__new__``-built test doubles that skip ``__init__``
    _match_executors: Optional[dict] = None
    _match_inflight: Optional[dict] = None
    _match_abandoned: Optional[dict] = None
    _match_lock: Optional[Lock] = None
    _intake: Condition = Condition()
    _pause: Optional[object] = None
    _rounds: tuple = ()
    _waiting: Sequence[tuple] = ()
    _waiting_runs: bool = False
    _waiting_now: Optional[tuple] = None
    _config_is_ours: bool = False

    def __init__(self, bus, config=None, preload_pipelines=True,
                 alive_hook=on_alive, started_hook=on_started,
                 ready_hook=on_ready,
                 error_hook=on_error, stopping_hook=on_stopping) -> None:
        callbacks = StatusCallbackMap(on_started=started_hook,
                                      on_alive=alive_hook,
                                      on_ready=ready_hook,
                                      on_error=error_hook,
                                      on_stopping=stopping_hook)
        self.bus = bus
        self.status: ProcessStatus = ProcessStatus('intents', bus=self.bus, callback_map=callbacks)
        self.status.set_started()
        self.config: dict = config or Configuration().get("intents", {})
        # a caller that passes a config owns it, so a reload does not replace it
        self._config_is_ours = not config

        # load and cache the plugins right away so they receive all bus messages
        self.pipeline_plugins: dict = {}

        self.utterance_plugins: UtteranceTransformersService = UtteranceTransformersService(bus)
        self.metadata_plugins: MetadataTransformersService = MetadataTransformersService(bus)
        self.intent_plugins: IntentTransformersService = IntentTransformersService(bus)
        self.typed_slots_plugins: TypedSlotsTransformersService = TypedSlotsTransformersService(bus)

        handler_timeout = self.config.get("handler_timeout", DEFAULT_HANDLER_TIMEOUT)
        self.intent_dispatcher: IntentDispatcher = IntentDispatcher(
            bus, timeout=handler_timeout, on_terminal=self._emit_utterance_handled,
            on_done_signal=self._sync_handler_mutations)

        # PIPELINE-1 §4.4: one pool per plugin id; a call that outlives its bound is abandoned, never joined
        self._match_executors = {}
        # §6.2 single-flight: one in-flight future per (pipeline entry, session id)
        self._match_inflight = {}
        # per plugin id, futures that outlived their bound and still hold a worker
        self._match_abandoned = {}
        # makes check-and-submit one step, so a burst cannot queue past the pool
        self._match_lock = Lock()

        # INTENT-4 §10 manifest
        self.intent_manifest: IntentManifest = IntentManifest(bus)

        # restored into the plugins that a reload replaces
        self.registrations: RegistrationLog = RegistrationLog(bus)
        self._reload_lock = Lock()
        self._reload_running = False
        self._reload_again = False
        # guards the fields below: a reload pauses the intake of utterances
        self._intake = Condition()
        # identifies the pause of the running reload
        self._pause = None
        # threads that run an utterance now
        self._rounds = ()
        # (session id, handler, message) of each utterance kept during the pause,
        # whether a thread runs them, and the one that it runs now
        self._waiting = deque()
        self._waiting_runs = False
        self._waiting_now = None

        # SkillManager may have connected this bus already; connecting twice
        # would register the SessionManager handlers twice
        if SessionManager.bus is not self.bus:
            SessionManager.connect_to_bus(self.bus)

        self.bus.on(SpecMessage.UTTERANCE, self.handle_utterance)

        # Context related handlers
        self.bus.on('add_context', self.handle_add_context)
        self.bus.on('remove_context', self.handle_remove_context)
        self.bus.on('clear_context', self.handle_clear_context)

        # Intents API
        self.bus.on('intent.service.intent.get', self.handle_get_intent)

        # skills that deactivated themselves during the round, per session id
        self._deactivations: defaultdict = defaultdict(list)
        self.bus.on('intent.service.skills.deactivate', self._handle_deactivate)
        self.bus.on('intent.service.pipelines.reload', self.handle_reload_pipelines)

        self.status.set_alive()
        if preload_pipelines:
            self.bus.emit(Message('intent.service.pipelines.reload'))

    def handle_reload_pipelines(self, message: Message) -> None:
        """Load every installed pipeline plugin again and restore what skills registered.

        Runs at startup too. A request that arrives during a reload makes one
        more reload run after it.
        """
        with self._reload_lock:
            self._reload_again = True
            if self._reload_running:
                LOG.info("a pipeline reload is running, the next one starts after it")
                return
            self._reload_running = True
        while True:
            with self._reload_lock:
                if not self._reload_again:
                    self._reload_running = False
                    break
                self._reload_again = False
            try:
                with self._paused_intake():
                    self._reload_pipelines()
            except Exception:
                with self._reload_lock:
                    if not self._reload_again:
                        self._reload_running = False  # or no later request ever runs
                        raise
                LOG.exception("the pipeline reload failed; the one that waits for it starts")
        self.status.set_ready()

    def _reload_limit(self, name: str) -> float:
        return self.config.get(name, RELOAD_LIMITS[name])

    @contextmanager
    def _paused_intake(self) -> Iterator[None]:
        """Hold new utterances back, after the one in progress has ended.

        When ``reload_drain_timeout`` passes first, the reload starts anyway:
        that utterance goes on with the old instances while they shut down, so
        it can end without an answer.
        """
        me = get_ident()
        pause = object()
        limit = self._reload_limit("reload_intake_timeout")
        timer = Timer(limit, self._end_pause, (pause, limit))
        timer.daemon = True
        with self._intake:
            self._pause = pause
        timer.start()
        try:
            timeout = self._reload_limit("reload_drain_timeout")
            deadline = time.monotonic() + timeout
            with self._intake:
                # a handler that asks for the reload from inside a round must not wait for itself
                if not self._intake.wait_for(lambda: all(t == me for t in self._rounds), timeout):
                    LOG.warning(f"an utterance still runs after reload_drain_timeout ({timeout}s); "
                                f"the pipeline reload starts, and the utterance can end without an answer")
            owners = {getattr(plugin, "skill_id", None): p for p, plugin in self.pipeline_plugins.items()}
            for skill_id in self.intent_dispatcher.wait_for_handlers(owners, deadline):
                LOG.warning(f"'{owners[skill_id]}' still answers after reload_drain_timeout "
                            f"({timeout}s); its answer can stop here")
            yield
        finally:
            timer.cancel()
            self._end_pause(pause)

    def _end_pause(self, pause: object, passed_limit: Optional[float] = None) -> None:
        """Take utterances again and start the ones that waited, unless ``pause`` ended already."""
        with self._intake:
            if self._pause is not pause:
                return
            self._pause = None
            if self._waiting and not self._waiting_runs:
                self._waiting_runs = True
                Thread(target=self._run_waiting, name="ovos-waiting-utterances", daemon=True).start()
        if passed_limit is not None:
            LOG.error(f"a pipeline reload still runs after reload_intake_timeout "
                      f"({passed_limit}s); utterances go on with the plugins loaded so far")

    def _run_or_keep(self, handler: Callable, message: Message) -> None:
        """Run an utterance now, or keep it while a reload runs.

        A kept utterance does not hold its thread: the bus client has few of them,
        and the reload needs one to hear that a plugin is trained.
        """
        me = get_ident()
        entry = (raw_session_id(message), handler, message)
        with self._intake:
            # an utterance also waits behind the older ones of its session
            sessions = {e[0] for e in (*self._waiting, self._waiting_now) if e}
            keep = me not in self._rounds and (self._pause is not None or entry[0] in sessions)
            limit = self.config.get("reload_max_waiting", RELOAD_MAX_WAITING) if keep else 0
            refuse = keep and len(self._waiting) >= limit
            if keep and not refuse:
                self._waiting.append(entry)
            if not keep:
                self._rounds = (*self._rounds, me)
        if refuse:
            LOG.error(f"{limit} utterances wait for the end of a pipeline reload (reload_max_waiting); "
                      f"refusing {message.data.get('utterances')} of session '{entry[0]}'")
            self._stamp_utterance_id(message)
            self.send_complete_intent_failure(message)
        elif not keep:
            self._run_round(handler, message)

    def _run_round(self, handler: Callable, message: Message) -> None:
        """Run an utterance that ``_rounds`` counts already."""
        try:
            handler(self, message)
        finally:
            with self._intake:
                rounds = list(self._rounds)
                rounds.remove(get_ident())
                self._rounds = tuple(rounds)
                self._intake.notify_all()

    def _run_waiting(self) -> None:
        """Run the kept utterances, oldest first, until none is left or a new reload starts."""
        while True:
            with self._intake:
                self._waiting_now = None
                if not self._waiting or self._pause is not None:
                    self._waiting_runs = False
                    return
                self._waiting_now = self._waiting.popleft()
                self._rounds = (*self._rounds, get_ident())
            _, handler, message = self._waiting_now
            try:
                self._run_round(handler, message)
            except Exception:
                LOG.exception(f"an utterance that waited for a reload failed: {message.data}")

    def _reload_pipelines(self) -> None:
        if self.pipeline_plugins and self._config_is_ours:
            Configuration.reload()
            self.config = Configuration().get("intents", {})
            self.intent_dispatcher.timeout = self.config.get("handler_timeout", DEFAULT_HANDLER_TIMEOUT)
        installed = OVOSPipelineFactory.get_installed_pipeline_ids()
        LOG.debug(f"Installed pipeline plugins: {installed}")

        # Every installed plugin loads, selected or not, because a session may pick
        # another pipeline at runtime. Blacklist entries are bare plugin ids
        # (not "-high"/"-medium"/"-low" matcher ids) and skip the load entirely.
        blacklist = set(self.config.get("blacklisted_pipelines", []))
        active_pipeline = self.config.get("pipeline", [])

        for p in [p for p in self.pipeline_plugins if p in blacklist or p not in installed]:
            LOG.info(f"Stopping pipeline plugin: '{p}'")
            self._replace_pipeline(p, None)

        loaded: Dict[str, Listeners] = {}
        for p in installed:
            if p in blacklist:
                LOG.info(f"Skipping blacklisted pipeline plugin: '{p}'")
                # legacy matcher ids (eg. "adapt_high") must be migrated before comparing
                migrated = (_PIPELINE_MIGRATION_MAP.get(matcher_id, matcher_id)
                            for matcher_id in active_pipeline)
                if any(m == p or m.startswith(f"{p}-") for m in migrated):
                    LOG.warning(f"Pipeline plugin '{p}' is blacklisted in "
                                f"'intents.blacklisted_pipelines' but also "
                                f"selected in 'intents.pipeline'; the "
                                f"blacklist wins and it will stay disabled")
                continue
            before = self._plugin_listeners()
            try:
                plugin = OVOSPipelineFactory.load_plugin(p, bus=self.bus)
            except Exception as e:
                old = "; the old instance stays in service" if p in self.pipeline_plugins else ""
                LOG.error(f"Failed to load pipeline plugin '{p}': {e}{old}")
                continue
            LOG.debug(f"Loaded pipeline plugin: '{p}'")
            loaded[p] = {topic: [f for f in listeners if f not in before[topic]]
                         for topic, listeners in self._plugin_listeners().items()}
            # Old and new are both on the bus here. A registration that arrives now
            # reaches both, and the log, which is the source of the replay below.
            self._replace_pipeline(p, plugin)
        self._restore_registrations(loaded)

    def _replace_pipeline(self, plugin_id: str, plugin: Optional[PipelinePlugin]) -> None:
        """Put ``plugin`` in service, or nothing when None, and stop the instance before it."""
        old = self.pipeline_plugins.pop(plugin_id, None)
        if plugin is not None:
            self.pipeline_plugins[plugin_id] = plugin
        if old is None:
            return
        self._stop_pipeline(old)
        # match calls that hang in the old instance do not count against the new one
        with self._match_lock:
            executor = self._match_executors.pop(plugin_id, None)
            self._match_abandoned.pop(plugin_id, None)
            for key in [k for k in self._match_inflight
                        if _PIPELINE_RE.sub('', _PIPELINE_MIGRATION_MAP.get(k[0], k[0])) == plugin_id]:
                del self._match_inflight[key]
        if executor is not None:
            executor.shutdown(wait=False)

    def _plugin_listeners(self) -> Listeners:
        return self.registrations.listeners("mycroft.skills.train", "mycroft.ready")

    def _restore_registrations(self, loaded: Dict[str, Listeners]) -> None:
        """Give the new instances every live registration, and wait until they are trained."""
        limit = self._reload_limit("reload_replay_timeout")
        slow = set()
        # like on the bus, one handler that sleeps does not hold back the next message
        with_threads = ThreadPoolExecutor(thread_name_prefix="ovos-pipeline-restore")

        def deliver(message: Message) -> None:
            for plugin_id, listeners in loaded.items():
                for listener in listeners[message.msg_type]:
                    try:
                        with_threads.submit(listener, message).result(limit)
                    except FutureTimeoutError:
                        slow.add(plugin_id)
                    except Exception:
                        LOG.exception(f"'{plugin_id}' did not take the restored '{message.msg_type}'")

        try:
            restored = self.registrations.replay(deliver)
            if not restored:
                return
            for plugin_id in sorted(slow):
                LOG.info(f"'{plugin_id}' takes longer than reload_replay_timeout ({limit}s) "
                         f"for a registration; the reload does not wait for it")
            for plugin_id, listeners in loaded.items():
                self._train_pipeline(plugin_id, listeners["mycroft.skills.train"])
            # an engine that reads the manifests of other engines reads them again now
            deliver(Message("mycroft.ready"))
            LOG.info(f"Restored {restored} registrations into {sorted(loaded)}")
        finally:
            with_threads.shutdown(wait=False)

    def _train_pipeline(self, plugin_id: str, trainers: List[Callable]) -> None:
        """Ask one plugin to train and wait for its ``mycroft.skills.trained``."""
        if not trainers:
            return
        trained = Event()

        def on_trained(_: Message) -> None:
            trained.set()

        limit = self._reload_limit("reload_train_timeout")
        self.bus.on("mycroft.skills.trained", on_trained)
        try:
            for train in trainers:
                train(Message("mycroft.skills.train"))
            if not trained.wait(limit):
                LOG.error(f"'{plugin_id}' is not trained after reload_train_timeout ({limit}s); "
                          f"it stays in service and can miss intents")
        except Exception:
            LOG.exception(f"'{plugin_id}' failed to train; it stays in service and can miss intents")
        finally:
            self.bus.remove("mycroft.skills.trained", on_trained)

    @staticmethod
    def _stop_pipeline(pipeline) -> None:
        if hasattr(pipeline, "stop"):
            try:
                pipeline.stop()
            except Exception as e:
                LOG.warning(f"Failed to stop pipeline {pipeline}: {e}")
                return
        if hasattr(pipeline, "shutdown"):
            try:
                pipeline.shutdown()
            except Exception as e:
                LOG.warning(f"Failed to shutdown pipeline {pipeline}: {e}")

    def _handle_transformers(self, message: Message) -> Message:
        """Run the utterance and metadata transformer chains on ``message``."""
        lang = get_message_lang(message)
        utterances = message.data.get('utterances', [])
        # TRANSFORM-1 §3.2 lets a transformer mutate the list in place, so snapshot it
        original = list(utterances)
        message.context["lang"] = lang
        utterances, message.context = self.utterance_plugins.transform(utterances, message.context)
        if original != utterances:
            message.data["utterances"] = utterances
            LOG.debug(f"utterances transformed: {original} -> {utterances}")
            # TRANSFORM-1 §3.2: typed-slot spans index the old text
            if message.data.pop("typed_slots", None) is not None:
                LOG.debug("discarding producer typed_slots: the utterance "
                          "chain rewrote the text its spans indexed")
        message.context = self.metadata_plugins.transform(message.context)
        return message

    @staticmethod
    def disambiguate_lang(message: Message) -> str:
        """Pick the query language, in order: ``stt_lang``, ``request_lang``,
        ``detected_lang`` (each only if enabled), else the message or config lang.

        "Enabled" means within ``closest_lang`` distance of an enabled language.
        The candidate's own tag is returned, not the enabled language it matched
        (``en-AU`` stays ``en-AU`` when ``en-US`` is enabled)."""
        default_lang = get_message_lang(message)
        valid_langs = message.context.get("valid_langs") or get_valid_languages()
        valid_langs = [standardize_lang(lang) for lang in valid_langs]
        lang_keys = ["stt_lang",
                     "request_lang",
                     "detected_lang"]
        for k in lang_keys:
            if k in message.context:
                v = standardize_lang(message.context[k])
                # inclusive distance bound: "arz" still matches "ar"
                best_lang = closest_lang(v, valid_langs)
                if best_lang is None:
                    LOG.warning(f"ignoring {k}, {v} is not in enabled languages: {valid_langs}")
                    continue
                LOG.info(f"replaced {default_lang} with {k}: {v}")
                return v

        return default_lang

    def _match_timeout(self, pipe_id: str) -> float:
        """PIPELINE-1 §4.4 bound in seconds for ``pipe_id``'s ``match`` calls."""
        default = self.config.get("match_timeout", DEFAULT_MATCH_TIMEOUT)
        return self.config.get(pipe_id, {}).get("match_timeout", default)

    def _match_workers(self, pipe_id: str) -> int:
        """Worker budget for ``pipe_id``'s pool."""
        default = self.config.get("match_workers", DEFAULT_MATCH_WORKERS)
        value = self.config.get(pipe_id, {}).get("match_workers", default)
        try:
            return max(1, int(value))
        except (TypeError, ValueError):
            LOG.warning(f"intents.{pipe_id}.match_workers is not a number "
                        f"({value!r}); using {DEFAULT_MATCH_WORKERS}")
            return DEFAULT_MATCH_WORKERS

    def _match_executor_for(self, pipe_id: str) -> ThreadPoolExecutor:
        if self._match_executors is None:
            self._match_executors = {}
        executor = self._match_executors.get(pipe_id)
        if executor is None:
            executor = ThreadPoolExecutor(
                max_workers=self._match_workers(pipe_id),
                thread_name_prefix=f"ovos-pipeline-match-{pipe_id}")
            self._match_executors[pipe_id] = executor
        return executor

    def _match_busy_workers(self, pipe_id: str) -> int:
        """Count the workers of ``pipe_id`` held by calls that outlived their bound.

        Also drops finished abandoned futures and finished in-flight entries.
        """
        if self._match_abandoned is None:
            self._match_abandoned = {}
        for key, future in list(self._match_inflight.items()):
            if future.done():
                self._match_inflight.pop(key, None)
        abandoned = self._match_abandoned.get(pipe_id)
        if not abandoned:
            return 0
        abandoned = {f for f in abandoned if not f.done()}
        self._match_abandoned[pipe_id] = abandoned
        return len(abandoned)

    def _call_match_bounded(self, pipeline: str, match_func: Callable,
                            utterances: List[str], intent_lang: str,
                            message: Message,
                            session_id: str) -> Optional[IntentHandlerMatch]:
        """Run one plugin ``match`` call bounded by PIPELINE-1 §4.4.

        A timeout, a full worker pool, or a still-running call from a previous
        round for this session (§6.2) all return ``None``, as if the plugin
        declined. The abandoned worker is never joined, and its late Match is
        never read; it may still write to the shared ``message``.

        The single-flight key is the full pipeline entry, so a hung ``-high``
        tier does not skip ``-medium`` of the same plugin.
        """
        pipe_id = _PIPELINE_RE.sub('', _PIPELINE_MIGRATION_MAP.get(pipeline, pipeline))
        timeout = self._match_timeout(pipe_id)
        if self._match_inflight is None:
            self._match_inflight = {}
        inflight_key = (pipeline, session_id)
        inflight = self._match_inflight.get(inflight_key)
        if inflight is not None and not inflight.done():
            LOG.warning(f"{pipeline} match call from a previous round is still "
                        f"running for session '{session_id}' (OVOS-PIPELINE-1 "
                        f"§6.2); skipping this round rather than queuing a "
                        f"second worker for it")
            return None
        workers = self._match_workers(pipe_id)
        if self._match_lock is None:
            self._match_lock = Lock()
        # check and submit in one step, or a burst of arrivals all pass the check and queue past the pool
        with self._match_lock:
            busy = self._match_busy_workers(pipe_id)
            if busy >= workers:
                LOG.warning(f"{pipeline} has all {workers} match workers held by "
                            f"calls that outlived their bound (OVOS-PIPELINE-1 "
                            f"§4.4); declining for session '{session_id}' without "
                            f"queuing. Raise intents.{pipe_id}.match_workers or "
                            f"fix the plugin")
                return None
            future = self._match_executor_for(pipe_id).submit(
                match_func, utterances, intent_lang, message)
            self._match_inflight[inflight_key] = future
        try:
            return future.result(timeout=timeout)
        except FutureTimeoutError:
            # a running call cannot be stopped and holds its worker until it returns
            if not future.cancel():
                with self._match_lock:
                    self._match_abandoned.setdefault(pipe_id, set()).add(future)
            LOG.warning(f"{pipeline} match call timed out after {timeout}s "
                        f"(OVOS-PIPELINE-1 §4.4); skipping to the next pipeline")
            return None

    def get_pipeline_matcher(self, matcher_id: str) -> Optional[Callable]:
        """Return the matcher for a configured id (e.g. ``adapt_high``), or None if no plugin provides it."""
        matcher_id = _PIPELINE_MIGRATION_MAP.get(matcher_id, matcher_id)
        pipe_id = _PIPELINE_RE.sub('', matcher_id)
        plugin = self.pipeline_plugins.get(pipe_id)
        if not plugin:
            # PIPELINE-1 §5.1: warn once per id; the pipeline is resolved on every utterance
            warned = self.__dict__.setdefault("_warned_unknown_matchers", set())
            if matcher_id in warned:
                LOG.debug(f"Skipping unknown pipeline matcher '{matcher_id}'")
            else:
                warned.add(matcher_id)
                LOG.warning(f"Unknown pipeline matcher '{matcher_id}': no installed plugin provides it, "
                            f"so it is skipped. Loaded pipeline plugins: {sorted(self.pipeline_plugins)}. "
                            f"Install ovos-core[plugins] or the plugin that provides it, "
                            f"or remove it from the configured pipeline.")
            return None

        if isinstance(plugin, ConfidenceMatcherPipeline):
            if matcher_id.endswith("-high"):
                return plugin.match_high
            if matcher_id.endswith("-medium"):
                return plugin.match_medium
            if matcher_id.endswith("-low"):
                return plugin.match_low
        return plugin.match

    def get_pipeline(self, session=None) -> List[Tuple[str, Callable]]:
        """Return ``(matcher_id, match_function)`` pairs for the session pipeline, in order."""
        session = session or SessionManager.get()

        # PIPELINE-1 §5.2/§5.5: blacklisted_pipelines beats session.pipeline. An entry
        # denies the whole plugin, not one confidence tier, so entries are bare plugin ids.
        blacklisted = {
            _PIPELINE_RE.sub('', _PIPELINE_MIGRATION_MAP.get(pipeline_id, pipeline_id))
            for pipeline_id in session.blacklisted_pipelines or []
        }

        requested = []
        skipped = []
        for p in session.pipeline:
            plugin_id = _PIPELINE_RE.sub('', _PIPELINE_MIGRATION_MAP.get(p, p))
            (skipped if plugin_id in blacklisted else requested).append(p)
        if skipped:
            LOG.debug(f"Session '{session.session_id}' blacklisted "
                      f"pipelines skipped: {skipped}")

        matchers: List[Tuple[str, Callable]] = [(p, self.get_pipeline_matcher(p)) for p in requested]
        matchers = [m for m in matchers if m[1] is not None]  # filter any that failed to load
        final_pipeline = [k[0] for k in matchers]
        if requested != final_pipeline:
            LOG.warning(f"Requested some invalid pipeline components! "
                        f"filtered: {[k for k in requested if k not in final_pipeline]}")
        LOG.debug(f"Session final pipeline: {final_pipeline}")
        return matchers

    @staticmethod
    def _validate_session(message: Message, lang: str) -> Session:
        """Fold the inbound carrier into session state and return the round's session.

        SESSION-2 §5.1: the only place a carrier is folded; a later fold of a
        stale snapshot would revise the working session (§2.6).
        """
        lang = standardize_lang(lang)
        sess = SessionManager.fold_inbound(message)
        # SESSION-1 §3.2.7: the resolved tag travels with the utterance;
        # session.lang stays as it is (§3.2.1: stable across the session)
        message.data["lang"] = lang
        if sess.is_default and sess.expired():
            sess = SessionManager.reset_default_session()
            SessionManager.update(sess)
            SessionManager.sync(message)
        sess.touch()
        return sess

    def _handle_deactivate(self, message: Message) -> None:
        """Record a skill that deactivated itself, so activation after the match skips it.

        Matters for fallback and converse, which activate only after the match.
        """
        sess = SessionManager.get(message)
        skill_id = message.data.get("skill_id")
        self._deactivations[sess.session_id].append(skill_id)

    def _sync_handler_mutations(self, done_msg: Message, dispatch_msg: Message):
        """SESSION-2 §2.6: merge the handler's session mutations into the round's session.

        The handler answers on the done-signal carrier. Only fields it owns are
        taken: ``intent_context`` (CONTEXT-1 §5.3), ``response_mode`` and
        removals from ``active_handlers`` (STOP-1 §4.4). Only the difference
        against the dispatch snapshot is applied, so two handlers cannot clobber
        each other with stale copies. An entry the pre-match prune dropped is
        not put back, but a fresh entry under the same key is a real write.
        """
        try:
            carrier = session_carrier(done_msg)
        except MalformedSession:
            LOG.error("done-signal carries a malformed session; skipping the "
                      "OVOS-SESSION-2 §2.6 completion sync")
            return
        if not carrier:
            return

        live = round_session(dispatch_msg)
        carried_id = resolve_session_id(carrier)
        if carried_id != live.resolved_session_id():
            # §2.6 scopes the sync to the round's own session; folding another one's
            # state would write it into this session
            LOG.error(f"done-signal for the round on "
                      f"'{live.resolved_session_id()}' carries session "
                      f"'{carried_id}'; not syncing it")
            return

        baseline = dispatch_msg.context.get("session") or {}
        base_ctx = baseline.get("intent_context") or {}
        new_ctx = carrier.get("intent_context") or {}
        # None is CONTEXT-1 §5.3's "remove this key" tombstone, not a value
        changed = {k: v for k, v in new_ctx.items() if base_ctx.get(k) != v}
        removed = {k: None for k in base_ctx if k not in new_ctx}
        payload = {**changed, **removed}
        for key, dropped in pruned_entries(dispatch_msg).items():
            # only the stale carry-over of a pruned entry loses
            if payload.get(key) == dropped:
                payload.pop(key)
        if payload:
            with _CONTEXT_LOCK:
                ctx = dict(live.intent_context or {})
                SessionManager.merge_intent_context(ctx, payload)
                _replace_intent_context(live, ctx)

        if carrier.get("response_mode") != baseline.get("response_mode"):
            live.response_mode = carrier.get("response_mode")

        baseline_handlers = {h.get("skill_id") for h in baseline.get("active_handlers") or []}
        carrier_handlers = {h.get("skill_id") for h in carrier.get("active_handlers") or []}
        for skill_id in baseline_handlers - carrier_handlers:
            live.remove_active_handler(skill_id)

        SessionManager.update(live)
        # the §8 terminal and §9.5 end-marker forward from dispatch_msg
        dispatch_msg.context["session"] = live.serialize()

    def _emit_utterance_handled(self, dispatch_msg: Message):
        """PIPELINE-1 §9.5: emit ``ovos.utterance.handled`` after a handler's §8 terminal.

        The dispatcher calls this right after the terminal is on the bus. The
        no-match and cancel paths emit their own end-marker.
        """
        msg = dispatch_msg.forward(SpecMessage.UTTERANCE_HANDLED, {})
        # no fold (SESSION-2 §2.6): stamp the working session with the tracked deactivations
        live = close_round(dispatch_msg)
        if live is not None:
            for skill_id in self._deactivations.pop(live.session_id, None) or []:
                if live.is_active(skill_id):
                    live.deactivate_skill(skill_id)
                # CONVERSE-1 §2.1: a self-deactivation also leaves converse_handlers; re-applied
                # here like the active_handlers removal so it survives to the round's close
                live.remove_converse_handler(skill_id)
            msg.context["session"] = live.serialize()
        self.bus.emit(msg)

    def _missing_required_slots(self, match: IntentHandlerMatch,
                                session_id: str, lang: str,
                                intent_context: Optional[dict] = None) -> List[str]:
        """PIPELINE-1 §6.2 backstop: the required slots absent from ``match.match_data``.

        Required slots come from the INTENT-4 §10 manifest; an intent absent
        from it has none. A slot that the live ``intent_context`` can fill
        (CONTEXT-1 §7) counts as present, because that fill runs after this check.
        """
        if not match.skill_id or not match.match_type or ":" not in match.match_type:
            return []
        intent_name = match.match_type.split(":", 1)[-1]
        required_slots = self.intent_manifest.get_required_slots(
            session_id, match.skill_id, intent_name, lang)
        if not required_slots:
            return []
        match_data = match.match_data or {}
        from_context = self._context_supplied_slots(
            match, session_id, lang, intent_context)
        return [slot for slot in required_slots
                if not match_data.get(slot) and not from_context.get(slot)]

    def _context_supplied_slots(self, match: IntentHandlerMatch, session_id: str, lang: str,
                                intent_context: Optional[dict]) -> dict:
        """CONTEXT-1 §7: the slots the live ``intent_context`` can fill for ``match``."""
        if not (isinstance(match, IntentHandlerMatch) and match.skill_id
                and match.match_type):
            return {}
        intent_name = match.match_type.split(":", 1)[-1]
        requires, _ = self.intent_manifest.get_context_requirements(
            session_id, match.skill_id, intent_name, lang)
        if not requires:
            return {}
        slot_names = self.intent_manifest.get_slot_names(
            session_id, match.skill_id, intent_name, lang)
        if not slot_names:
            return {}
        # judge "filled" on match_data: reply.data has framework fields that could collide
        return context_supplied_slots(
            intent_context=intent_context or {},
            requires=requires,
            slot_names=slot_names,
            owner_id=match.skill_id,
            filled_slots=match.match_data or {},
        )

    @staticmethod
    def _apply_post_match_decay(sess: Session, pre_match_entries: dict) -> Session:
        """CONTEXT-1 §4/§4.1: decrement the round session's context, skipping keys
        refreshed since the ``pre_match_entries`` snapshot (compared by value).

        Runs before the dispatch or any §9.3/§9.5 terminal is emitted. Takes the
        session itself because a named session has no registry entry (SESSION-2 §2.2).
        """
        post_ctx = dict(sess.intent_context or {})
        unchanged_keys = {k for k in pre_match_entries
                          if k in post_ctx and post_ctx[k] == pre_match_entries[k]}
        decrement_intent_context(post_ctx, only_keys=unchanged_keys)
        _replace_intent_context(sess, post_ctx)
        SessionManager.update(sess)
        return sess

    def _run_typed_slots_stage(self, message: Message, sess: Session) -> None:
        """TRANSFORM-1 §3.7 typed-slots stage, run before the first matcher.

        The selected transformer's map replaces any producer map. The closed-set
        drop and validation apply to whichever map survives; it rides
        ``message.data`` to dispatch (PIPELINE-1 §7.1).
        """
        # declared_slot_types scans every registered intent, so only compute it for a transformer
        if self.typed_slots_plugins.selected is not None:
            produced = self.typed_slots_plugins.transform(
                message.data.get("utterances", []),
                self.intent_manifest.declared_slot_types(sess.session_id),
                sess)
            if produced is not None:
                message.data["typed_slots"] = produced

        typed_slots = message.data.get("typed_slots")
        if typed_slots is None:
            return
        if not isinstance(typed_slots, dict):
            LOG.warning(f"discarding malformed typed_slots "
                        f"(expected a map, got {type(typed_slots).__name__})")
            message.data.pop("typed_slots")
            return

        # the library logs the dropped keys itself, in one warning naming them all
        kept = drop_unregistered_typed_slots(typed_slots)
        try:
            validate_typed_slots(kept)
        except MalformedTypedSlots as e:
            LOG.warning(f"discarding malformed typed_slots: {e}")
            message.data.pop("typed_slots")
            return
        message.data["typed_slots"] = kept

    def _adopt_updated_session(self, updated, sess, message: Message,
                               pipeline_id: Optional[str]):
        """Return the round's session after ``Match.updated_session`` (SESSION-2 §5.1).

        An updated_session for another session id is ignored. Deployment-owned
        fields keep their pre-plugin values (PIPELINE-1 §5.5).
        """
        if updated.resolved_session_id() != sess.resolved_session_id():
            LOG.error(
                f"pipeline '{pipeline_id}' returned an updated_session "
                f"for '{updated.resolved_session_id()}' but the round is "
                f"running on '{sess.resolved_session_id()}'; ignoring "
                f"the updated_session and continuing on the round's own "
                f"session")
            return sess
        for field in _DEPLOYMENT_OWNED_SESSION_FIELDS:
            setattr(updated, field, getattr(sess, field))
        sess = SessionManager.update(updated)
        open_round(message, sess)
        SessionManager.bind(message, sess)
        return sess

    def _activate_on_dispatch(self, match, sess, reply: Message,
                              pipeline_id: Optional[str]):
        """Stamp the skill id on the dispatch and push the skill as active (PIPELINE-1 §7.1)."""
        reply.context["skill_id"] = match.skill_id
        # §7.1 push, suppressed per reserved intent_name (§7.3) and pre-spec producers
        dispatched_intent = match.match_type.split(":", 1)[-1]
        if match.skill_id not in self._deactivations[sess.session_id] and \
                dispatched_intent not in _ACTIVATION_PUSH_SUPPRESSED and \
                not _produces_reserved_name(pipeline_id):
            sess.activate_skill(match.skill_id)
            self.bus.emit(reply.forward(f"{match.skill_id}.activate"))

    def _dispatch_match(self, match: IntentHandlerMatch, message: Message, lang: str,
                        pipeline_id: Optional[str] = None,
                        pre_match_entries: Optional[dict] = None) -> None:
        """PIPELINE-1 §6.1 post-match steps: transform, activate, decay, emit
        ``ovos.intent.matched`` (§9.2), then hand the dispatch to the IntentDispatcher.

        The CONTEXT-1 §4.2 decrement runs before the dispatch reaches the bus,
        so consumers see the decremented context. ``pre_match_entries`` is the
        §4.1 snapshot that tells a mid-round refresh from an untouched entry.
        """
        with INTENT_TRANSFORM.measure():
            try:
                match = self.intent_plugins.transform(match)
            except Exception:
                LOG.exception("_dispatch_match failed")

        reply = None
        # §5.1: a committed updated_session replaces the working session; no fold here (§2.6)
        sess = round_session(message)
        if match.updated_session is not None:
            sess = self._adopt_updated_session(match.updated_session, sess, message, pipeline_id)
        # the match lang goes to reply.data and ovos.intent.matched, never sess.lang (SESSION-1 §3.2.1)

        if match.match_type:
            data = dict(message.data)
            data.update(match.match_data)
            reply = message.reply(match.match_type, data)

            if Configuration().get("open_data", {}).get("intent_urls"):
                create_daemon(self._upload_match_data, (match.utterance,
                                                        match.match_type,
                                                        lang,
                                                        match.match_data,
                                                        sess.pipeline))

        if reply is not None:
            reply.data["utterance"] = match.utterance
            reply.data["lang"] = lang

            with INTENT_ACTIVATION.measure():
                if match.skill_id:
                    self._activate_on_dispatch(match, sess, reply, pipeline_id)
                # CONVERSE-1 §3.1: converse_handlers is stamped on every dispatch, unsuppressed
                sess.add_converse_handler(match.skill_id)

            # CONTEXT-1 §7: fill unfilled slots from live context
            self._apply_context_slots(match, sess, reply, lang)

            # CONTEXT-1 §4.2: decrement before dispatch
            sess = self._apply_post_match_decay(sess, pre_match_entries or {})

            reply.context["session"] = sess.serialize()

            # §3.1/§7.1: attribute to the bare plugin id, not the session.pipeline entry
            if pipeline_id:
                reply.context["pipeline_id"] = _PIPELINE_RE.sub(
                    '', _PIPELINE_MIGRATION_MAP.get(pipeline_id, pipeline_id))

            skill_id = (match.skill_id
                        or (match.match_data or {}).get("skill_id")
                        or reply.msg_type.split(":", 1)[0])
            intent_name = reply.msg_type.split(":", 1)[-1]
            with INTENT_MATCHED_EMIT.measure():
                self.bus.emit(reply.forward(SpecMessage.INTENT_MATCHED, {
                    "skill_id": skill_id,
                    "intent_name": intent_name,
                    "lang": lang,
                    "utterance": match.utterance,
                    "slots": dict(match.match_data or {}),
                    "pipeline_id": reply.context.get("pipeline_id"),
                }))

            with INTENT_HANDLER_SCHEDULE.measure():
                self.intent_dispatcher.dispatch(reply, skill_id, intent_name)

        else:
            if Configuration().get("open_data", {}).get("intent_urls"):
                create_daemon(self._upload_match_data, (match.utterance,
                                                        "complete_intent_failure",
                                                        lang,
                                                        match.match_data,
                                                        sess.pipeline))

    @staticmethod
    def _upload_match_data(utterance: str, intent: str, lang: str, match_data: dict, pipeline: List[str]):
        """Upload match data to the servers in ``open_data.intent_urls``, if configured.

        https://github.com/OpenVoiceOS/ovos-opendata-server
        """
        config = Configuration().get("open_data", {})
        endpoints: List[str] = config.get("intent_urls", [])  # eg. "http://localhost:8000/intents"
        if not endpoints:
            return  # user didn't configure any endpoints to upload metrics to
        if isinstance(endpoints, str):
            endpoints = [endpoints]
        headers = {"Content-Type": "application/x-www-form-urlencoded",
                   "User-Agent": config.get("user_agent", "ovos-metrics")}
        data = {
            "utterance": utterance,
            "intent": intent,
            "lang": lang,
            "match_data": json.dumps(match_data, ensure_ascii=False),
            "pipeline": "|".join(pipeline),
            "core_version": OVOS_VERSION_STR
        }
        for url in endpoints:
            try:
                response = requests.post(url, data=data, headers=headers, timeout=3)
                LOG.info(f"Uploaded intent metrics to '{url}' - Response: {response.status_code}")
            except Exception as e:
                LOG.warning(f"Failed to upload metrics: {e}")

    def send_cancel_event(self, message: Message) -> None:
        """PIPELINE-1 §6.4 cancellation: play the cancel sound, emit ``ovos.utterance.cancelled``, then the §9.5 end-marker."""
        LOG.info(f"utterance canceled, cancel_word:{message.context.get('cancel_word')}")
        sound = Configuration().get('sounds', {}).get('cancel', "snd/cancel.mp3")
        # NOTE: message.reply to ensure correct message destination
        self.bus.emit(message.reply('mycroft.audio.play_sound', {"uri": sound}))
        # TRANSFORM-1 §8.2: carry cancel_reason and cancel_by from the §8.1 signal
        cancel_data = {}
        if message.context.get("cancel_reason") is not None:
            cancel_data["cancel_reason"] = message.context["cancel_reason"]
        if message.context.get("cancel_by") is not None:
            cancel_data["cancel_by"] = message.context["cancel_by"]
        self.bus.emit(message.reply(SpecMessage.UTTERANCE_CANCELLED, cancel_data))
        self.bus.emit(message.reply(SpecMessage.UTTERANCE_HANDLED))

    @staticmethod
    def _stamp_utterance_id(message: Message) -> str:
        """PIPELINE-1 §9.1.1: stamp a fresh ``context.utterance_id`` at lifecycle entry, replacing any supplied one."""
        prior = message.context.get("utterance_id")
        uid = str(uuid4())
        if prior:
            LOG.debug(f"replacing supplied utterance_id '{prior}' with '{uid}' "
                      f"at lifecycle entry (OVOS-PIPELINE-1 §9.1.1)")
        message.context["utterance_id"] = uid
        return uid

    def _match_rejected(self, match, sess, lang: str) -> Optional[str]:
        """Return why a plugin's match is refused, or None to accept it."""
        if not match.match_type:
            LOG.warning(f"{type(match).__name__} has an empty match_type; skipping")
            return "empty match_type"
        if match.skill_id and match.skill_id in (sess.blacklisted_skills or []):
            return f"skill blacklisted by session '{sess.session_id}'"
        is_intent = isinstance(match, IntentHandlerMatch)
        if is_intent and match.match_type in (sess.blacklisted_intents or []):
            return f"intent blacklisted by session '{sess.session_id}'"
        # §6.2: a missing required slot counts as a decline
        missing = self._missing_required_slots(
            match, sess.session_id, lang, intent_context=sess.intent_context)
        if missing:
            return f"missing required slots {missing} (§6.2)"
        # CONTEXT-1 §6: gates come from the manifest
        if is_intent and match.skill_id:
            intent_name = match.match_type.split(":", 1)[-1]
            requires, excludes = self.intent_manifest.get_context_requirements(
                sess.session_id, match.skill_id, intent_name, lang)
            if (requires or excludes) and not gate_satisfied(
                    sess.intent_context or {}, requires, excludes,
                    owner_id=match.skill_id):
                return "context gate unsatisfied"
        return None

    def _drop_finished_matches(self, session_id: str):
        """Forget this session's finished single-flight match calls (§6.2); running ones stay."""
        if not self._match_inflight:
            return
        for key in [k for k in self._match_inflight if k[1] == session_id]:
            future = self._match_inflight.get(key)
            if future is not None and future.done():
                self._match_inflight.pop(key, None)

    @_after_reload
    @UTTERANCE_DISPATCH.timed
    def handle_utterance(self, message: Message):
        """Handle a user utterance: transform it, resolve the language, then try each
        pipeline matcher in order until one matches. With no match, emit
        ``send_complete_intent_failure``."""
        with UTTERANCE_PREPROCESS.measure():
            # §9.1.1: stamp once, before anything derives from this Message and
            # before the carrier check, so a dropped Message's end-marker has one
            uid = self._stamp_utterance_id(message)

            # SESSION-1 §2.5: drop a non-object carrier before SessionManager reads it.
            # PIPELINE-1 §9.5 still owes one end-marker, with no §8 terminal.
            carrier = message.context.get("session")
            if carrier is not None and not isinstance(carrier, dict):
                LOG.warning(f"OVOS-SESSION-1 §2.5: malformed session carrier on "
                            f"{message.msg_type} (got {type(carrier).__name__}, "
                            f"expected object); dropping utterance")
                self.bus.emit(message.forward(SpecMessage.UTTERANCE_HANDLED, {}))
                return

            with UTTERANCE_TRANSFORM.measure():
                message = self._handle_transformers(message)

            # the transformer services replace message.context wholesale, which can drop the id
            if message.context.get("utterance_id") != uid:
                LOG.debug("transformer chain dropped utterance_id; re-asserting")
                message.context["utterance_id"] = uid

            if message.context.get("canceled"):
                self.send_cancel_event(message)
                return

            with LANGUAGE_RESOLUTION.measure():
                lang = self.disambiguate_lang(message)

            utterances = message.data.get('utterances', [])
            LOG.info(f"Parsing utterance: {utterances}")

            stopwatch = Stopwatch()

        # SESSION-2 §5.1 arrival; the carrier is a JSON object here, so this cannot raise MalformedSession
        with SESSION_VALIDATION.measure():
            sess = self._validate_session(message, lang)
        # SESSION-2 §2.2: a named session lives only in this round cache
        open_round(message, sess)
        # every ``SessionManager.get(message)`` this round must see this object, not a rebuild of the stale carrier
        SessionManager.bind(message, sess)

        # CONTEXT-1 §4 pre-match prune: every matcher sees the same gating snapshot
        intent_ctx = dict(sess.intent_context or {})
        prune_intent_context(intent_ctx)
        # SESSION-2 §2.6: the completion sync must not restore what the prune removed
        record_pruned(message, {k: v for k, v in (sess.intent_context or {}).items()
                                if k not in intent_ctx})
        # §4.1: deep value snapshot, so a mid-dispatch refresh is exempt from decay
        pre_match_entries = copy.deepcopy(intent_ctx)
        _replace_intent_context(sess, intent_ctx)
        SessionManager.update(sess)
        with SESSION_STAMP.measure():
            message.context["session"] = sess.serialize()

        self._run_typed_slots_stage(message, sess)

        # the no-match terminal (§9.3/§9.5) waits for the §4.2 decay
        unmatched = False
        with stopwatch, SKILL_SELECTION.measure() as selection_measurement:
            self._deactivations[sess.session_id] = []
            with INTENT_PIPELINE_BUILD.measure():
                pipeline_matchers = self.get_pipeline(session=sess)
            langs = [lang]
            if self.config.get("multilingual_matching"):
                # try the other enabled languages if the main one fails
                langs += [candidate for candidate in get_valid_languages()
                          if candidate != lang]
            for pipeline, match_func in pipeline_matchers:
                for intent_lang in langs:
                    try:
                        # time the bounded call, not the plugin call: timeouts and declines are real latency
                        with (INTENT_MATCHING.measure(),
                              pipeline_matching_histogram(
                                  _PIPELINE_MIGRATION_MAP.get(pipeline, pipeline)
                              ).measure()):
                            match = self._call_match_bounded(
                                pipeline, match_func, utterances, intent_lang,
                                message, sess.session_id)
                    except Exception:
                        # a broken matcher must not abort the utterance
                        LOG.exception(f"{match_func} raised while matching "
                                      f"'{intent_lang}'; treating as no-match")
                        match = None
                    if match:
                        LOG.info(f"{pipeline} match ({intent_lang}): {match}")
                        reason = self._match_rejected(match, sess, intent_lang)
                        if reason:
                            LOG.debug(f"ignoring match '{match.match_type}': {reason}")
                            continue
                        try:
                            # FakeBus and the in-process bus run handlers inside emit()
                            selection_measurement.pause()
                            with INTENT_DISPATCH.measure():
                                self._dispatch_match(
                                    match, message, intent_lang, pipeline_id=pipeline,
                                    pre_match_entries=pre_match_entries)
                            break
                        except Exception:
                            selection_measurement.resume()
                            LOG.exception(f"{match_func} returned an invalid match")
                else:
                    LOG.debug(f"no match from {match_func}")
                    continue
                break
            else:
                unmatched = True
                selection_measurement.pause()

        LOG.debug(f"intent matching took: {stopwatch.time}")

        self._drop_finished_matches(sess.session_id)

        # CONTEXT-1 §4.2 no-match path; a match decays in _dispatch_match
        if unmatched:
            self._apply_post_match_decay(sess, pre_match_entries)
            message.data["lang"] = lang
            # §9.5: the end-marker carries the decayed session (for a named session, the only copy the client gets)
            message.context["session"] = sess.serialize()
            self.send_complete_intent_failure(message)
            close_round(message)

        with UTTERANCE_FINALIZE.measure():
            # sync default-session changes, eg by ConverseService
            if sess.session_id == "default":
                SessionManager.sync(message)
            else:
                self._deactivations.pop(sess.session_id, None)

    def send_complete_intent_failure(self, message):
        """PIPELINE-1 §9.3 no-match terminal: error sound, ``ovos.intent.unmatched``, then the §9.5 end-marker.

        The ovos-spec-tools MIGRATION_MAP re-delivers ``unmatched`` as the legacy
        ``complete_intent_failure``.
        """
        sound = Configuration().get('sounds', {}).get('error', "snd/error.mp3")
        # NOTE: message.reply to ensure correct message destination
        self.bus.emit(message.reply('mycroft.audio.play_sound', {"uri": sound}))
        self.bus.emit(message.reply(SpecMessage.INTENT_UNMATCHED, message.data))
        self.bus.emit(message.reply(SpecMessage.UTTERANCE_HANDLED))

    def _apply_context_slots(self, match: IntentHandlerMatch, sess: Session, reply: Message, lang: str) -> None:
        """CONTEXT-1 §7: fill unfilled slots of ``reply.data`` from ``sess.intent_context``,
        for engines that do not implement §7 themselves."""
        supplied = self._context_supplied_slots(
            match, sess.session_id, lang, sess.intent_context)
        for key, value in supplied.items():
            reply.data[key] = value
        if supplied:
            LOG.debug(f"context-supplied slots (§7): {supplied}")

    @staticmethod
    def handle_add_context(message: Message):
        """Add a context item (``data['context']``, optional alias ``data['word']``).

        LEGACY-COMPAT (CONTEXT-1 §5.0): not a spec topic. Older ovos-workshop
        ``set_context()`` emits it. For modern emitters that already wrote the
        session it is an idempotent re-set that refreshes the decay stamp (§5.3).
        """
        entity = {'confidence': 1.0}
        context = message.data.get('context')
        word = message.data.get('word') or ''
        origin = message.data.get('origin') or ''
        if not isinstance(word, str):
            word = str(word)
        entity['data'] = [(word, context)]
        entity['match'] = word
        entity['key'] = word
        entity['origin'] = origin
        sess = round_session(message)
        # one critical section with inject_context() (an RLock, so the nested calls
        # reacquire it), or a concurrent skill-side write between read and
        # reassign is lost
        with _CONTEXT_LOCK:
            sess.context.inject_context(entity)
            # ADAPT's munged key and CONTEXT-1's resolved key never coincide, so write
            # both, with one fresh expires_at (an entry without one never expires)
            context_cfg = Configuration().get('context', {})
            timeout_s = context_cfg.get('timeout', 2) * 60
            ctx = dict(sess.intent_context or {})
            munged_entry = {"value": word or context}
            expires_at = time.time() + timeout_s if timeout_s > 0 else None
            if expires_at is not None:
                munged_entry["expires_at"] = expires_at
            ctx[context] = munged_entry
            # the declarative gate looks up the resolved private key; write it too when
            # the producer names the original key and a skill_id
            key = message.data.get('key')
            skill_id = message.context.get('skill_id')
            if key and skill_id:
                resolved = resolve_key(key, "private", skill_id)
                if resolved:
                    # fall back to the original key: the munged spelling must not leak into §7 slot injection
                    resolved_entry = {"value": word or key}
                    if expires_at is not None:
                        resolved_entry["expires_at"] = expires_at
                    ctx[resolved] = resolved_entry
            _replace_intent_context(sess, ctx)

    @staticmethod
    def handle_remove_context(message: Message):
        """Remove the context item ``data['context']``.

        LEGACY-COMPAT (CONTEXT-1 §5.0), symmetric with ``handle_add_context``;
        re-applying a removal the session already carries is a no-op.
        """
        context = message.data.get('context')
        if context:
            sess = round_session(message)
            # lock across the whole read-modify-write, as in handle_add_context
            with _CONTEXT_LOCK:
                sess.context.remove_context(context)
                ctx = dict(sess.intent_context or {})
                ctx.pop(context, None)
                # also the resolved private key, if the producer named it
                key = message.data.get('key')
                skill_id = message.context.get('skill_id')
                if key and skill_id:
                    resolved = resolve_key(key, "private", skill_id)
                    if resolved:
                        ctx.pop(resolved, None)
                _replace_intent_context(sess, ctx)

    @staticmethod
    def handle_clear_context(message: Message):
        """Clears all keywords from context """
        sess = round_session(message)
        with _CONTEXT_LOCK:
            sess.context.clear_context()
            _replace_intent_context(sess, {})

    def handle_get_intent(self, message: Message) -> None:
        """Reply with the intent the pipeline would match for ``data['utterance']``; runs no handler.

        ``data['exclude_pipeline']`` (list of substrings, e.g. ["converse"]) skips
        matching stages, so a conversing skill can probe without re-entering converse.
        """
        utterance = message.data["utterance"]
        lang = get_message_lang(message)
        sess = SessionManager.get(message)
        excluded = message.data.get("exclude_pipeline") or []
        if isinstance(excluded, str):
            excluded = [excluded]
        else:
            excluded = [x for x in excluded if isinstance(x, str) and x]
        for pipeline, match_func in self.get_pipeline(session=sess):
            if excluded and any(x in pipeline for x in excluded):
                continue
            s = time.monotonic()
            match = match_func([utterance], lang, message)
            LOG.debug(f"matching '{pipeline}' took: {time.monotonic() - s} seconds")
            if match:
                if match.match_type:
                    intent_data = dict(match.match_data)
                    intent_data["intent_name"] = match.match_type
                    intent_data["intent_service"] = pipeline
                    intent_data["skill_id"] = match.skill_id
                    intent_data["handler"] = match_func.__name__
                    LOG.debug(f"final intent match: {intent_data}")
                    m = message.reply("intent.service.intent.reply",
                                      {"intent": intent_data, "utterance": utterance})
                    self.bus.emit(m)
                    return
                LOG.error(f"bad pipeline match! {match}")
        self.bus.emit(message.reply("intent.service.intent.reply",
                                    {"intent": None, "utterance": utterance}))

    def shutdown(self) -> None:
        with self._intake:
            if self._waiting:
                LOG.warning(f"{len(self._waiting)} utterances that waited for a reload get no answer")
            self._waiting = deque()
        for executor in (self._match_executors or {}).values():
            executor.shutdown(wait=False)
        self.intent_dispatcher.shutdown()
        self.intent_manifest.shutdown()
        self.registrations.shutdown()
        self.utterance_plugins.shutdown()
        self.metadata_plugins.shutdown()
        for pipeline in self.pipeline_plugins.values():
            self._stop_pipeline(pipeline)

        self.bus.remove(SpecMessage.UTTERANCE, self.handle_utterance)
        self.bus.remove('add_context', self.handle_add_context)
        self.bus.remove('remove_context', self.handle_remove_context)
        self.bus.remove('clear_context', self.handle_clear_context)
        self.bus.remove('intent.service.intent.get', self.handle_get_intent)
        self.bus.remove('intent.service.skills.deactivate', self._handle_deactivate)
        self.bus.remove('intent.service.pipelines.reload', self.handle_reload_pipelines)

        self.status.set_stopping()


def launch_standalone() -> None:
    """Run the intent service on its own, as ``ovos-intent-service``."""
    from ovos_bus_client import MessageBusClient
    from ovos_utils import wait_for_exit_signal
    from ovos_utils.log import init_service_logger
    from ovos_utils.prometheus import start_metrics_server, stop_metrics_server

    LOG.info("Launching IntentService in standalone mode")
    init_service_logger("intents")

    # no-op unless OVOS_METRICS_ENABLED is set
    metrics_server = start_metrics_server([("core", performance_histograms)])

    try:
        bus = MessageBusClient()
        bus.run_in_thread()
        bus.connected_event.wait()

        intents = IntentService(bus)

        wait_for_exit_signal()

        intents.shutdown()
    finally:
        stop_metrics_server(metrics_server)

    LOG.info('IntentService shutdown complete!')


if __name__ == "__main__":
    launch_standalone()
