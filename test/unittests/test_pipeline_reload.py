"""``intent.service.pipelines.reload``: replace every plugin, then restore what skills registered."""
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from unittest.mock import patch

import pytest
from ovos_bus_client.message import Message
from ovos_bus_client.session import Session
from ovos_plugin_manager.pipeline import OVOSPipelineFactory
from ovos_plugin_manager.templates.pipeline import IntentHandlerMatch, PipelinePlugin
from ovos_utils.fakebus import FakeBus
from ovos_workshop.intents import IntentBuilder
from pyee.executor import ExecutorEventEmitter
from ovos_workshop.skills.fallback import FallbackSkill

from ovos_core.intent_services import registrations
from ovos_core.intent_services.registrations import RegistrationLog
from ovos_core.intent_services.service import IntentService

RELOAD = "intent.service.pipelines.reload"
SKILL = "garage.test"


def _template(name="open", samples=("open the door",), skill_id=SKILL, session_id="default"):
    return Message("ovos.intent.register.template",
                   {"skill_id": skill_id, "intent_name": name, "lang": "en-US",
                    "samples": list(samples)},
                   {"skill_id": skill_id, "session": {"session_id": session_id}})


def _deregister(name="open", skill_id=SKILL):
    return Message("ovos.intent.deregister",
                   {"skill_id": skill_id, "intent_name": name, "lang": "en-US"},
                   {"skill_id": skill_id})


def _utterance(text, pipeline, session_id="a-session"):
    session = Session(session_id, pipeline=pipeline, lang="en-US")
    return Message("recognizer_loop:utterance", {"utterances": [text], "lang": "en-US"},
                   {"session": session.serialize()})


# ---------------------------------------------------------------------------
# the real engines
# ---------------------------------------------------------------------------

# the m2v engines download a model, hivemind needs a server
NOT_LOADED = ["ovos-m2v-pipeline", "ovos-m2v-prototype-pipeline", "ovos-hivemind-pipeline-plugin"]

# Listeners that shutdown() of a plugin leaves on the bus. Each one is a defect of
# that plugin. A fixed plugin leaves fewer; any other plugin, or more, is a new leak.
KNOWN_LEFTOVERS = {
    "ovos-adapt-pipeline-plugin": 14,  # no handler is removed
    "ovos-adapt-domain-pipeline-plugin": 14,
    "ovos-adapt-hierarchical-pipeline-plugin": 14,
    "ovos-persona-pipeline-plugin": 34,  # no handler is removed
    "ovos-ocp-pipeline-plugin": 3,  # is_alive, is_ready and all_loaded of ProcessStatus
    "ovos-ocp-pipeline-plugin-legacy": 26,  # only play:query.response is removed
    "ovos-padatious-pipeline-plugin": 1,  # mycroft.skills.train
}
LOADABLE = [p for p in OVOSPipelineFactory.get_installed_pipeline_ids() if p not in NOT_LOADED]


class GarageSkill(FallbackSkill):
    def __init__(self, *args, **kwargs):
        self.hits = []
        super().__init__(*args, **kwargs)

    def initialize(self):
        self.register_intent_file("garage.intent", self.handle_garage)
        self.register_intent(IntentBuilder("LampIntent").require("lamp"), self.handle_lamp)
        self.register_fallback(self.handle_fallback, 50)

    def handle_garage(self, message):
        self.hits.append("garage")

    def handle_lamp(self, message):
        self.hits.append("lamp")

    def can_answer(self, *args, **kwargs):
        return True

    def handle_fallback(self, message):
        self.hits.append("fallback")
        return True


@pytest.fixture
def real(tmp_path):
    locale = tmp_path / "locale" / "en-us"
    locale.mkdir(parents=True)
    (locale / "garage.intent").write_text("open the garage door\nopen the garage\n")
    (locale / "lamp.voc").write_text("lamp\n")
    bus = FakeBus()
    service = IntentService(bus, config={"blacklisted_pipelines": NOT_LOADED})
    skill = GarageSkill(skill_id=SKILL, bus=bus, resources_dir=str(tmp_path))
    trained = threading.Event()
    bus.on("mycroft.skills.trained", lambda _: trained.set())
    bus.emit(Message("mycroft.skills.train"))
    assert trained.wait(60)
    yield bus, service, skill
    skill.default_shutdown()
    service.shutdown()


@pytest.mark.parametrize("text, matcher, answer", [
    ("lamp", "ovos-adapt-pipeline-plugin-high", "lamp"),
    ("open the garage door", "ovos-padatious-pipeline-plugin-high", "garage"),
    ("open the garage door", "ovos-padacioso-pipeline-plugin-high", "garage"),
    ("qwerty asdf", "ovos-fallback-pipeline-plugin-medium", "fallback"),
])
def test_each_engine_answers_once_after_two_reloads(real, text, matcher, answer):
    bus, service, skill = real
    for reloads in (0, 1, 2):
        if reloads:
            bus.emit(Message(RELOAD))
        skill.hits.clear()
        bus.emit(_utterance(text, [matcher], f"s{reloads}"))
        time.sleep(0.5)  # for a second answer
        assert skill.hits == [answer], f"after {reloads} reloads"


@pytest.mark.parametrize("plugin", LOADABLE)
def test_three_reloads_leave_no_listener(plugin):
    bus = FakeBus()
    others = [p for p in OVOSPipelineFactory.get_installed_pipeline_ids() if p != plugin]
    service = IntentService(bus, config={"blacklisted_pipelines": others})
    assert list(service.pipeline_plugins) == [plugin]

    def listeners():
        return sum(len(bus.ee.listeners(topic)) for topic in bus.ee.event_names())

    before = listeners()
    for _ in range(3):
        bus.emit(Message(RELOAD))
    # fewer than before: the old instance removed a handler of the new one
    assert 0 <= listeners() - before <= 3 * KNOWN_LEFTOVERS.get(plugin, 0)
    service.shutdown()


# ---------------------------------------------------------------------------
# the steps of a reload, with plugins that record what they get
# ---------------------------------------------------------------------------

class Engine(PipelinePlugin):
    """Matches the samples it heard, with the answer that its settings give."""
    instances = []

    def __init__(self, bus, config=None):
        super().__init__(bus, config)
        self.samples = {}
        self.down = False
        self.bus.on("ovos.intent.register.template", self.register)
        self.bus.on("ovos.intent.deregister", self.deregister)
        self.bus.on("mycroft.skills.train", self.train)
        Engine.instances.append(self)

    def register(self, message):
        self.samples[message.data["intent_name"]] = message.data["samples"]

    def deregister(self, message):
        self.samples.pop(message.data["intent_name"], None)

    def train(self, message):
        self.bus.emit(Message("mycroft.skills.trained"))

    def match(self, utterances, lang, message):
        if any(utterances[0] in samples for samples in self.samples.values()):
            return IntentHandlerMatch(match_type=self.config.get("answer", "engine:answer"),
                                      match_data={}, skill_id="engine", utterance=utterances[0])

    def shutdown(self):
        self.down = True
        self.bus.remove("ovos.intent.register.template", self.register)
        self.bus.remove("ovos.intent.deregister", self.deregister)
        self.bus.remove("mycroft.skills.train", self.train)


@contextmanager
def _service_with_one_engine(bus):
    """A service with one plugin, the plugin class to load, and the settings of ``intents``."""
    Engine.instances = []
    settings = {"engine": {}}
    classes = {"engine": Engine}

    def load(plugin_id, bus=None):
        return classes[plugin_id](bus, dict(settings["engine"]))

    with patch("ovos_core.intent_services.service.OVOSPipelineFactory") as factory, \
            patch("ovos_core.intent_services.service.Configuration") as configuration:
        factory.get_installed_pipeline_ids.side_effect = lambda: list(classes)
        factory.load_plugin.side_effect = load
        configuration.return_value.get.side_effect = lambda key, default=None: (
            settings if key == "intents" else default)
        service = IntentService(bus)
        yield bus, service, classes, settings
        service.shutdown()


@pytest.fixture
def one_engine():
    with _service_with_one_engine(FakeBus()) as parts:
        yield parts


def _until(condition):
    deadline = time.monotonic() + 10
    while not condition():
        assert time.monotonic() < deadline
        time.sleep(0.01)


def test_a_late_reload_request_runs_after_a_reload_that_fails(one_engine):
    bus, service, _, _ = one_engine
    asked = []

    def fail_once(_):
        if not asked:
            asked.append(None)
            bus.emit(Message(RELOAD))
            raise ValueError("no")

    with patch.object(service, "_restore_registrations", side_effect=fail_once):
        bus.emit(Message(RELOAD))
    assert [e.down for e in Engine.instances] == [True, True, False]
    # and the one after them
    bus.emit(Message(RELOAD))
    assert len(Engine.instances) == 4


def test_a_reload_runs_after_one_that_fails_alone(one_engine):
    bus, service, _, _ = one_engine
    with patch.object(service, "_restore_registrations", side_effect=ValueError("no")):
        with pytest.raises(ValueError):
            service.handle_reload_pipelines(Message(RELOAD))
    bus.emit(Message(RELOAD))
    assert [e.down for e in Engine.instances] == [True, True, False]


@contextmanager
def _reload_in_progress(bus, classes, base=Engine):
    """Hold a reload at the load of the new ``base`` instance for the time of the block."""
    loading, load = threading.Event(), threading.Event()

    class LoadsLate(base):
        def __init__(self, bus, config=None):
            loading.set()
            assert load.wait(10)
            super().__init__(bus, config)

    classes["engine"] = LoadsLate
    reload = threading.Thread(target=bus.emit, args=(Message(RELOAD),))
    reload.start()
    try:
        assert loading.wait(10)
        yield
    finally:
        load.set()
        reload.join(10)


def _sessions(messages):
    return [m.context["session"]["session_id"] for m in messages]


def _answers(bus, topic="engine:answer"):
    got = []
    bus.on(topic, got.append)
    return got


def test_a_changed_setting_applies(one_engine):
    bus, service, _, settings = one_engine
    bus.emit(_template())
    old, new = _answers(bus), _answers(bus, "engine:other")
    settings["engine"]["answer"] = "engine:other"
    settings["handler_timeout"] = 7
    bus.emit(Message(RELOAD))
    bus.emit(_utterance("open the door", ["engine"]))
    assert (len(old), len(new)) == (0, 1)
    assert service.intent_dispatcher.timeout == 7


@pytest.mark.parametrize("gone", ["blacklisted", "uninstalled"])
def test_a_plugin_that_is_gone_is_silent(one_engine, gone):
    bus, service, classes, settings = one_engine
    bus.emit(_template())
    answers = _answers(bus)
    if gone == "blacklisted":
        settings["blacklisted_pipelines"] = ["engine"]
    else:
        del classes["engine"]
    bus.emit(Message(RELOAD))
    bus.emit(_utterance("open the door", ["engine"]))
    assert answers == []
    assert service.pipeline_plugins == {}
    assert [e.down for e in Engine.instances] == [True]


def test_a_plugin_that_does_not_load_leaves_the_old_instance_in_service(one_engine):
    bus, service, classes, _ = one_engine
    bus.emit(_template())
    answers = _answers(bus)

    class Broken(Engine):
        def __init__(self, bus, config=None):
            raise RuntimeError("no model")

    classes["engine"] = Broken
    bus.emit(Message(RELOAD))
    bus.emit(_utterance("open the door", ["engine"]))
    assert service.pipeline_plugins == {"engine": Engine.instances[0]}
    assert Engine.instances[0].down is False
    assert len(answers) == 1


def test_a_registration_while_both_instances_are_on_the_bus(one_engine):
    """The replay reads the log, so what both instances heard reaches the new one and stays."""
    bus, service, classes, _ = one_engine
    bus.emit(_template("open", ["old words"]))
    old = Engine.instances[0]
    seen = []

    def stop():  # runs after the new instance is made and before the old one is shut down
        bus.emit(_template("open", ["new words"]))
        bus.emit(_template("close", ["close the door"]))
        seen.extend(dict(e.samples) for e in Engine.instances)

    old.stop = stop
    bus.emit(Message(RELOAD))
    expected = {"open": ["new words"], "close": ["close the door"]}
    assert seen == [expected, expected]
    assert Engine.instances[1].samples == expected
    assert old.down is True


def test_a_registration_during_the_replay_wins_over_the_older_one(one_engine):
    bus, service, classes, _ = one_engine
    for name in ("first", "second", "third"):
        bus.emit(_template(name, ["old words"]))

    class Slow(Engine):
        def register(self, message):
            if message.data["samples"] == ["old words"] and message.data["intent_name"] == "first":
                # they arrive on the bus before the replay reaches "second" and "third"
                self.bus.emit(_template("second", ["new words"]))
                self.bus.emit(_deregister("third"))
            super().register(message)

    classes["engine"] = Slow
    bus.emit(Message(RELOAD))
    assert Engine.instances[1].samples == {"first": ["old words"], "second": ["new words"]}


def test_a_late_reload_request_runs_once_after_the_running_one(one_engine):
    bus, service, classes, _ = one_engine
    running = []

    class Asks(Engine):
        def __init__(self, bus, config=None):
            running.append(None)
            super().__init__(bus, config)
            if len(running) == 1:
                bus.emit(Message(RELOAD))
                bus.emit(Message(RELOAD))
                assert len(Engine.instances) == 2  # none of them ran in parallel

    classes["engine"] = Asks
    bus.emit(Message(RELOAD))
    assert len(running) == 2
    assert [e.down for e in Engine.instances] == [True, True, False]


def test_utterances_wait_until_the_reload_ends_and_keep_order_and_session(one_engine):
    bus, _, classes, _ = one_engine
    bus.emit(_template())
    answers = _answers(bus)
    with _reload_in_progress(bus, classes):
        for session_id in ("s2", "s1", "s3"):
            bus.emit(_utterance("open the door", ["engine"], session_id))
        assert answers == []
    _until(lambda: len(answers) == 3)
    assert _sessions(answers) == ["s2", "s1", "s3"]


def test_waiting_utterances_leave_the_bus_its_workers():
    """The bus client runs handlers on a small pool, and the end of a training needs a worker."""
    bus = FakeBus()
    with ThreadPoolExecutor(2) as workers:
        bus.ee = ExecutorEventEmitter(executor=workers)
        with _service_with_one_engine(bus) as (_, service, classes, settings):
            _until(lambda: service.pipeline_plugins)
            settings["reload_train_timeout"] = 2
            bus.emit(_template())
            _until(lambda: Engine.instances[0].samples and len(service.registrations) == 1)
            answers = _answers(bus)
            with patch("ovos_core.intent_services.service.LOG") as log:
                with _reload_in_progress(bus, classes):
                    for n in range(3):
                        bus.emit(_utterance("open the door", ["engine"], f"s{n}"))
                    time.sleep(0.5)  # for the workers to take them
                _until(lambda: len(answers) == 3)
            assert log.error.call_args_list == []
            assert sorted(_sessions(answers)) == ["s0", "s1", "s2"]


def test_the_user_of_an_utterance_above_the_limit_hears_the_error_sound(one_engine):
    bus, _, classes, settings = one_engine
    settings["reload_max_waiting"] = 1
    bus.emit(_template())
    bus.emit(Message(RELOAD))
    answers = _answers(bus)
    sounds, unmatched, ended = (_answers(bus, topic) for topic in (
        "mycroft.audio.play_sound", "ovos.intent.unmatched", "ovos.utterance.handled"))
    with _reload_in_progress(bus, classes):
        bus.emit(_utterance("open the door", ["engine"], "first"))
        bus.emit(_utterance("open the door", ["engine"], "second"))
        assert [_sessions(m) for m in (sounds, unmatched, ended)] == [["second"]] * 3
    _until(lambda: answers)
    assert _sessions(answers) == ["first"]


def test_a_reload_that_takes_too_long_no_longer_holds_utterances(one_engine):
    bus, _, classes, settings = one_engine
    settings["reload_intake_timeout"] = 0.3
    bus.emit(_template())
    answers = _answers(bus)
    with _reload_in_progress(bus, classes):
        bus.emit(_utterance("open the door", ["engine"]))
        assert answers == []
        _until(lambda: answers)  # from the old instance
        assert len(Engine.instances) == 1


def test_a_new_utterance_waits_only_behind_its_own_session(one_engine):
    bus, _, classes, _ = one_engine
    bus.emit(_template(samples=["kept", "next", "other"]))
    answers = _answers(bus)
    matching, go = threading.Event(), threading.Event()

    class SlowMatch(Engine):
        def match(self, utterances, lang, message):
            if utterances == ["kept"]:
                matching.set()
                go.wait(10)
            return super().match(utterances, lang, message)

    def say(text, session_id):
        bus.emit(_utterance(text, ["engine"], session_id))

    def heard():
        return [m.data["utterances"][0] for m in answers]

    with _reload_in_progress(bus, classes, SlowMatch):
        say("kept", "slow")
    assert matching.wait(10)
    say("next", "slow")
    say("other", "fast")
    assert heard() == ["other"]
    go.set()
    _until(lambda: len(answers) == 3)
    assert heard() == ["other", "kept", "next"]


def _blocked_utterance(bus, service):
    """An utterance that stays in the match of the engine until the event is set."""
    matching, go = threading.Event(), threading.Event()
    engine = service.pipeline_plugins["engine"]
    match = engine.match

    def slow_match(*args):
        matching.set()
        go.wait(10)
        return match(*args)

    engine.match = slow_match
    speak = threading.Thread(target=bus.emit, args=(_utterance("open the door", ["engine"]),))
    speak.start()
    assert matching.wait(10)
    return speak, go


def test_the_reload_waits_for_the_utterance_in_progress(one_engine):
    bus, service, _, _ = one_engine
    bus.emit(_template())
    answers = _answers(bus)
    speak, go = _blocked_utterance(bus, service)
    reload = threading.Thread(target=bus.emit, args=(Message(RELOAD),))
    reload.start()
    reload.join(0.3)
    assert len(Engine.instances) == 1
    go.set()
    speak.join(10)
    reload.join(10)
    assert len(answers) == 1
    assert [e.down for e in Engine.instances] == [True, False]


def test_the_time_limits_are_settings(one_engine):
    bus, service, classes, settings = one_engine
    bus.emit(_template())

    class NeverTrained(Engine):
        def train(self, message):
            pass

    classes["engine"] = NeverTrained
    settings.update(reload_drain_timeout=0.1, reload_train_timeout=0.2)
    speak, go = _blocked_utterance(bus, service)
    with patch("ovos_core.intent_services.service.LOG") as log:
        start = time.monotonic()
        bus.emit(Message(RELOAD))
        assert time.monotonic() - start < 5
    go.set()
    speak.join(10)
    assert "reload_drain_timeout (0.1s)" in log.warning.call_args_list[0].args[0]
    assert "'engine' is not trained after reload_train_timeout (0.2s)" in log.error.call_args.args[0]
    # the untrained instance is the one in service
    assert service.pipeline_plugins["engine"] is Engine.instances[1]
    assert Engine.instances[1].samples == {"open": ["open the door"]}


# ---------------------------------------------------------------------------
# the log of registrations
# ---------------------------------------------------------------------------

def _replayed(log):
    got = []
    log.replay(got.append)
    return [(m.msg_type, m.data.get("intent_name") or m.data.get("name")) for m in got]


def test_the_log_does_not_grow_over_register_and_detach_cycles():
    bus = FakeBus()
    log = RegistrationLog(bus)
    bus.emit(_template("stays", skill_id="other.test"))
    for _ in range(100):
        bus.emit(_template())
        bus.emit(_template())
        bus.emit(Message("register_vocab", {"entity_value": "lamp", "entity_type": "garage_testlamp",
                                            "lang": "en-US"}, {"skill_id": SKILL}))
        bus.emit(Message("register_intent", {"name": f"{SKILL}:LampIntent"}, {"skill_id": SKILL}))
        bus.emit(Message("ovos.skills.fallback.register", {"skill_id": SKILL, "priority": 50}))
        assert len(log) == 5
        bus.emit(Message("detach_skill", {"skill_id": SKILL}, {"skill_id": SKILL}))
        assert len(log) == 1
    assert _replayed(log) == [("ovos.intent.register.template", "stays")]


def test_a_removed_intent_is_not_restored():
    bus = FakeBus()
    log = RegistrationLog(bus)
    for name in ("open", "close"):
        bus.emit(_template(name))
        bus.emit(Message("padatious:register_intent",
                         {"name": f"{SKILL}:{name}.intent", "samples": ["x"], "lang": "en-US"},
                         {"skill_id": SKILL}))
    bus.emit(Message("detach_intent", {"intent_name": f"{SKILL}:open.intent"}, {"skill_id": SKILL}))
    assert _replayed(log) == [("ovos.intent.register.template", "close"),
                              ("padatious:register_intent", f"{SKILL}:close.intent")]


def test_a_disabled_intent_is_restored_as_disabled():
    bus = FakeBus()
    log = RegistrationLog(bus)
    toggle = {"skill_id": SKILL, "intent_name": "open", "lang": "en-US"}
    bus.emit(_template())
    bus.emit(Message("ovos.intent.disable", toggle, {"skill_id": SKILL}))
    assert _replayed(log) == [("ovos.intent.register.template", "open"),
                              ("ovos.intent.disable", "open")]
    bus.emit(Message("ovos.intent.enable", toggle, {"skill_id": SKILL}))
    assert _replayed(log) == [("ovos.intent.register.template", "open")]


def test_the_oldest_named_session_is_dropped_at_the_limit():
    bus = FakeBus()
    log = RegistrationLog(bus)
    bus.emit(_template())
    with patch.object(registrations, "MAX_NAMED_SESSIONS", 3):
        for n in range(10):
            bus.emit(_template(session_id=f"session-{n}"))
    got = []
    log.replay(got.append)
    assert [m.context["session"]["session_id"] for m in got] == [
        "default", "session-7", "session-8", "session-9"]
