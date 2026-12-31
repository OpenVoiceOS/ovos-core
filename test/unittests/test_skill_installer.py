from unittest.mock import Mock, patch, MagicMock

import pytest

from ovos_bus_client import Message
from ovos_core.skill_installer import SkillsStore, FAILURE_DETAIL_CHARS


def _make_github_response(status_code: int = 200, file_names: list = None,
                          ok: bool = True) -> MagicMock:
    """Build a fake requests.Response for the GitHub contents API."""
    resp = MagicMock()
    resp.status_code = status_code
    resp.ok = ok
    if file_names is not None:
        resp.json.return_value = [{"name": n} for n in file_names]
    else:
        resp.json.return_value = []
    return resp


def _make_manifest_response(text: str, ok: bool = True) -> MagicMock:
    """Build a fake requests.Response for a raw manifest file fetch."""
    resp = MagicMock()
    resp.ok = ok
    resp.text = text
    return resp


class MessageBusMock:
    """Replaces actual message bus calls in unit tests.

    The message bus should not be running during unit tests so mock it
    out in a way that makes it easy to test code that calls it.
    """

    def __init__(self):
        self.message_types = []
        self.message_data = []
        self.event_handlers = []

    def emit(self, message):
        self.message_types.append(message.msg_type)
        self.message_data.append(message.data)

    def on(self, event, _):
        self.event_handlers.append(event)

    def remove(self, event, _):
        self.event_handlers.remove(event)

    def once(self, event, _):
        self.event_handlers.append(event)

    def wait_for_response(self, message):
        self.emit(message)


@pytest.fixture(scope="function", autouse=True)
def skills_store(request):
    config = getattr(request, 'param', {})
    return SkillsStore(bus=MessageBusMock(), config=config)


def test_shutdown(skills_store):
    assert skills_store.shutdown() is None


def test_play_error_sound(skills_store):
    skills_store.play_error_sound()
    assert skills_store.bus.message_data[-1] == {
        "uri": "snd/error.mp3"
    }
    assert skills_store.bus.message_types[-1] == "mycroft.audio.play_sound"


@pytest.mark.parametrize("skills_store", [{"sounds": {"pip_error": "snd/custom_error.mp3"}}], indirect=True)
def test_play_error_sound_custom(skills_store):
    skills_store.play_error_sound()
    assert skills_store.bus.message_data[-1] == {
        "uri": "snd/custom_error.mp3"
    }
    assert skills_store.bus.message_types[-1] == "mycroft.audio.play_sound"


def test_play_success_sound(skills_store):
    skills_store.play_success_sound()
    assert skills_store.bus.message_data[-1] == {
        "uri": "snd/acknowledge.mp3"
    }
    assert skills_store.bus.message_types[-1] == "mycroft.audio.play_sound"


@pytest.mark.parametrize("skills_store", [{"sounds": {"pip_success": "snd/custom_success.mp3"}}], indirect=True)
def test_play_success_sound_custom(skills_store):
    skills_store.play_success_sound()
    assert skills_store.bus.message_data[-1] == {
        "uri": "snd/custom_success.mp3"
    }
    assert skills_store.bus.message_types[-1] == "mycroft.audio.play_sound"


def test_pip_install_no_packages(skills_store):
    # TODO: This method should be refactored in 0.1.0 for easier unit testing
    skills_store.play_error_sound = Mock()
    res = skills_store.pip_install([])
    assert res is False
    skills_store.play_error_sound.assert_called_once()


def test_pip_install_no_constraints(skills_store):
    skills_store.play_error_sound = Mock()
    res = skills_store.pip_install(["foo", "bar"], constraints="not/real")
    assert res is False
    skills_store.play_error_sound.assert_called_once()


def test_pip_install_happy_path():
    # TODO: This method should be refactored in 0.1.0 for easier unit testing
    assert True


def test_pip_uninstall_no_packages(skills_store):
    # TODO: This method should be refactored in 0.1.0 for easier unit testing
    skills_store.play_error_sound = Mock()
    res = skills_store.pip_uninstall([])
    assert res is False
    skills_store.play_error_sound.assert_called_once()


def test_pip_uninstall_no_constraints(skills_store):
    skills_store.play_error_sound = Mock()
    res = skills_store.pip_uninstall(["foo", "bar"], constraints="not/real")
    assert res is False
    skills_store.play_error_sound.assert_called_once()


def test_pip_uninstall_happy_path():
    # TODO: This method should be refactored in 0.1.0 for easier unit testing
    assert True


@pytest.mark.parametrize("requested", ["ovos-core", "ovos_core", "OVOS-Core", "ovos.core"])
def test_pip_uninstall_protected_package_separator_and_case_variants(skills_store, requested):
    """The protected-package guard must reject "-", "_" and "." separator
    variants, and case variants, of a protected name -- not just the exact
    spelling used in the constraints list (pip/PyPI treat them as the same
    distribution, per PEP 503)."""
    skills_store.play_error_sound = Mock()
    # bypass the constraints-file existence check so we exercise the
    # built-in default protected-package list ("ovos-core", ...)
    skills_store.validate_constraints = Mock(return_value=True)
    res = skills_store.pip_uninstall([requested], constraints="not/a/real/constraints/path")
    assert res is False
    skills_store.play_error_sound.assert_called_once()


def test_validate_skill_non_github_urls(skills_store):
    """Non-GitHub URLs are always rejected without any network call."""
    assert skills_store.validate_skill("https://gitlab.com/foo/skill-bar") is False
    assert skills_store.validate_skill("literally-anything-else") is False
    assert skills_store.validate_skill("http://github.com/foo/bar") is False  # must be https


def test_validate_skill_missing_repo_segment(skills_store):
    """URLs with fewer than two path segments after github.com are rejected."""
    assert skills_store.validate_skill("https://github.com/openvoiceos") is False


@patch("ovos_core.skill_installer.requests.get")
def test_validate_skill_valid_ovos_skill(mock_get, skills_store):
    """A repo with pyproject.toml and no legacy class names is accepted."""
    mock_get.side_effect = [
        _make_github_response(file_names=["pyproject.toml", "README.md"]),
        _make_manifest_response("[tool.poetry]\nname = 'ovos-skill-foo'"),
    ]
    assert skills_store.validate_skill("https://github.com/openvoiceos/skill-foo") is True


@patch("ovos_core.skill_installer.requests.get")
def test_validate_skill_repo_not_found(mock_get, skills_store):
    """A 404 from the GitHub API means the repo does not exist — reject."""
    mock_get.return_value = _make_github_response(status_code=404, ok=False)
    assert skills_store.validate_skill("https://github.com/openvoiceos/nonexistent") is False

@patch("ovos_core.skill_installer.requests.get")
def test_validate_skill_network_error_fail_open(mock_get, skills_store):
    """If GitHub is unreachable (exception), validate_skill returns True (fail open)."""
    mock_get.side_effect = ConnectionError("no network")
    assert skills_store.validate_skill("https://github.com/openvoiceos/skill-foo") is True


@patch("ovos_core.skill_installer.requests.get")
def test_validate_skill_unexpected_api_error_fail_open(mock_get, skills_store):
    """A non-404 API error (e.g. 503) returns True (fail open)."""
    mock_get.return_value = _make_github_response(status_code=503, ok=False)
    assert skills_store.validate_skill("https://github.com/openvoiceos/skill-foo") is True


@patch("ovos_core.skill_installer.requests.get")
def test_validate_skill_setup_cfg_valid(mock_get, skills_store):
    """setup.cfg without legacy class names is accepted."""
    mock_get.side_effect = [
        _make_github_response(file_names=["setup.cfg", "README.md"]),
        _make_manifest_response("[metadata]\nname = ovos-skill-foo"),
    ]
    assert skills_store.validate_skill("https://github.com/openvoiceos/skill-foo") is True


@patch("ovos_core.skill_installer.requests.get")
def test_validate_skill_dot_git_suffix_stripped(mock_get, skills_store):
    """.git suffix in URL is stripped when constructing the API call."""
    mock_get.side_effect = [
        _make_github_response(file_names=["pyproject.toml"]),
        _make_manifest_response("name = 'ovos-skill-foo'"),
    ]
    result = skills_store.validate_skill("https://github.com/openvoiceos/skill-foo.git")
    assert result is True
    # Verify .git was stripped: repo segment in API URL should be 'skill-foo', not 'skill-foo.git'
    call_url = mock_get.call_args_list[0][0][0]
    assert "skill-foo.git" not in call_url
    assert "skill-foo/contents/" in call_url


@pytest.mark.parametrize('skills_store', [{"allow_pip": False}], indirect=True)
def test_handle_install_skill_not_allowed(skills_store):
    skills_store.play_error_sound = Mock()
    skills_store.validate_skill = Mock()
    skills_store.handle_install_skill(Message(msg_type="test", data={}))
    skills_store.play_error_sound.assert_called_once()
    assert skills_store.bus.message_types[-1] == "ovos.skills.install.failed"
    assert skills_store.bus.message_data[-1] == {"error": "pip disabled in mycroft.conf", "detail": ""}
    skills_store.validate_skill.assert_not_called()


@pytest.mark.parametrize('skills_store', [{"allow_pip": True}], indirect=True)
def test_handle_install_skill_not_from_github(skills_store):
    skills_store.play_error_sound = Mock()
    skills_store.handle_install_skill(Message(msg_type="test", data={"url": "beautifulsoup4"}))
    skills_store.play_error_sound.assert_called_once()
    assert skills_store.bus.message_types[-1] == "ovos.skills.install.failed"
    assert skills_store.bus.message_data[-1] == {"error": "skill url validation failed", "detail": ""}


@pytest.mark.parametrize('skills_store', [{"allow_pip": True}], indirect=True)
def test_handle_install_skill_from_github(skills_store):
    skills_store.play_error_sound = Mock()
    skills_store.pip_install = Mock(return_value=True)
    skills_store.validate_skill = Mock(return_value=True)
    skills_store.handle_install_skill(
        Message(msg_type="test", data={"url": "https://github.com/OpenVoiceOS/skill-foo"}))
    skills_store.play_error_sound.assert_not_called()
    skills_store.pip_install.assert_called_once_with(["git+https://github.com/OpenVoiceOS/skill-foo"])
    assert skills_store.bus.message_types[-1] == "ovos.skills.install.complete"
    assert skills_store.bus.message_data[-1] == {}


@pytest.mark.parametrize('skills_store', [{"allow_pip": True}], indirect=True)
def test_handle_install_skill_from_github_failure(skills_store):
    skills_store.play_error_sound = Mock()
    skills_store.pip_install = Mock(return_value=False)
    skills_store.validate_skill = Mock(return_value=True)
    skills_store.handle_install_skill(
        Message(msg_type="test", data={"url": "https://github.com/OpenVoiceOS/skill-foo"}))
    skills_store.play_error_sound.assert_not_called()
    skills_store.pip_install.assert_called_once_with(["git+https://github.com/OpenVoiceOS/skill-foo"])
    assert skills_store.bus.message_types[-1] == "ovos.skills.install.failed"


@pytest.mark.parametrize('skills_store', [{"allow_pip": False}], indirect=True)
def test_handle_uninstall_skill_not_allowed(skills_store):
    skills_store.play_error_sound = Mock()
    skills_store.handle_uninstall_skill(Message(msg_type="test", data={}))
    skills_store.play_error_sound.assert_called_once()
    assert skills_store.bus.message_types[-1] == "ovos.skills.uninstall.failed"
    assert skills_store.bus.message_data[-1] == {"error": "pip disabled in mycroft.conf", "detail": ""}


@pytest.mark.parametrize('skills_store', [{"allow_pip": True}], indirect=True)
def test_handle_uninstall_skill(skills_store):
    skills_store.play_error_sound = Mock()
    # Test with no skill specified
    skills_store.handle_uninstall_skill(Message(msg_type="test", data={}))
    skills_store.play_error_sound.assert_called_once()
    assert skills_store.bus.message_types[-1] == "ovos.skills.uninstall.failed"
    assert skills_store.bus.message_data[-1]["error"] == "no packages to install"


@pytest.mark.parametrize('skills_store', [{"allow_pip": False}], indirect=True)
def test_handle_install_python_not_allowed(skills_store):
    skills_store.play_error_sound = Mock()
    skills_store.pip_install = Mock()
    skills_store.handle_install_python(Message(msg_type="test", data={}))
    skills_store.play_error_sound.assert_called_once()
    assert skills_store.bus.message_types[-1] == "ovos.pip.install.failed"
    assert skills_store.bus.message_data[-1] == {"error": "pip disabled in mycroft.conf", "detail": ""}
    skills_store.pip_install.assert_not_called()


@pytest.mark.parametrize('skills_store', [{"allow_pip": True}], indirect=True)
def test_handle_install_python_no_packages(skills_store):
    skills_store.pip_install = Mock()
    skills_store.handle_install_python(Message(msg_type="test", data={}))
    assert skills_store.bus.message_types[-1] == "ovos.pip.install.failed"
    assert skills_store.bus.message_data[-1] == {"error": "no packages to install", "detail": ""}
    skills_store.pip_install.assert_not_called()


@pytest.mark.parametrize('skills_store', [{"allow_pip": True}], indirect=True)
def test_handle_install_python_success(skills_store):
    skills_store.play_error_sound = Mock()
    skills_store.pip_install = Mock()
    packages = ["requests", "fastapi"]
    skills_store.handle_install_python(Message(msg_type="test", data={"packages": packages}))
    skills_store.play_error_sound.assert_not_called()
    skills_store.pip_install.assert_called_once_with(packages)
    assert skills_store.bus.message_types[-1] == "ovos.pip.install.complete"
    assert skills_store.bus.message_data[-1] == {}


@pytest.mark.parametrize('skills_store', [{"allow_pip": False}], indirect=True)
def test_handle_uninstall_python_not_allowed(skills_store):
    skills_store.play_error_sound = Mock()
    skills_store.pip_uninstall = Mock()
    skills_store.handle_uninstall_python(Message(msg_type="test", data={}))
    skills_store.play_error_sound.assert_called_once()
    assert skills_store.bus.message_types[-1] == "ovos.pip.uninstall.failed"
    assert skills_store.bus.message_data[-1] == {"error": "pip disabled in mycroft.conf", "detail": ""}
    skills_store.pip_uninstall.assert_not_called()


@pytest.mark.parametrize('skills_store', [{"allow_pip": True}], indirect=True)
def test_handle_uninstall_python_no_packages(skills_store):
    skills_store.pip_uninstall = Mock()
    skills_store.handle_uninstall_python(Message(msg_type="test", data={}))
    assert skills_store.bus.message_types[-1] == "ovos.pip.uninstall.failed"
    assert skills_store.bus.message_data[-1] == {"error": "no packages to install", "detail": ""}
    skills_store.pip_uninstall.assert_not_called()


@pytest.mark.parametrize('skills_store', [{"allow_pip": True}], indirect=True)
def test_handle_uninstall_python_success(skills_store):
    skills_store.play_error_sound = Mock()
    skills_store.pip_uninstall = Mock()
    packages = ["requests", "fastapi"]
    skills_store.handle_uninstall_python(Message(msg_type="test", data={"packages": packages}))
    skills_store.play_error_sound.assert_not_called()
    skills_store.pip_uninstall.assert_called_once_with(packages)
    assert skills_store.bus.message_types[-1] == "ovos.pip.uninstall.complete"
    assert skills_store.bus.message_data[-1] == {}


@pytest.mark.parametrize('skills_store', [{"allow_pip": True}], indirect=True)
def test_handle_install_python_pip_raises(skills_store):
    # pip_install raises RuntimeError on a genuine pip failure (non-zero
    # exit); the handler must still emit a .failed reply instead of
    # letting the exception propagate and leaving the caller hanging.
    skills_store.play_error_sound = Mock()
    skills_store.pip_install = Mock(side_effect=RuntimeError("pip exited with status 1"))
    packages = ["some-broken-package"]
    skills_store.handle_install_python(Message(msg_type="test", data={"packages": packages}))
    skills_store.pip_install.assert_called_once_with(packages)
    assert skills_store.bus.message_types[-1] == "ovos.pip.install.failed"
    assert skills_store.bus.message_data[-1] == {"error": "error in pip subprocess",
                                                 "detail": "pip exited with status 1"}


@pytest.mark.parametrize('skills_store', [{"allow_pip": True}], indirect=True)
def test_handle_uninstall_python_pip_raises(skills_store):
    skills_store.play_error_sound = Mock()
    skills_store.pip_uninstall = Mock(side_effect=RuntimeError("pip exited with status 1"))
    packages = ["some-broken-package"]
    skills_store.handle_uninstall_python(Message(msg_type="test", data={"packages": packages}))
    skills_store.pip_uninstall.assert_called_once_with(packages)
    assert skills_store.bus.message_types[-1] == "ovos.pip.uninstall.failed"
    assert skills_store.bus.message_data[-1] == {"error": "error in pip subprocess",
                                                 "detail": "pip exited with status 1"}


@pytest.mark.parametrize('skills_store', [{"allow_pip": True}], indirect=True)
def test_handle_install_skill_pip_raises(skills_store):
    skills_store.play_error_sound = Mock()
    skills_store.pip_install = Mock(side_effect=RuntimeError("pip exited with status 1"))
    skills_store.validate_skill = Mock(return_value=True)
    skills_store.handle_install_skill(
        Message(msg_type="test", data={"url": "https://github.com/OpenVoiceOS/skill-foo"}))
    skills_store.pip_install.assert_called_once_with(["git+https://github.com/OpenVoiceOS/skill-foo"])
    assert skills_store.bus.message_types[-1] == "ovos.skills.install.failed"
    assert skills_store.bus.message_data[-1] == {"error": "error in pip subprocess",
                                                 "detail": "pip exited with status 1"}


# ---------------------------------------------------------------------------
# the installer's output reaches the .failed reply
# ---------------------------------------------------------------------------

def _fake_uv(tmp_path, stderr_text: str, exit_code: int = 1) -> str:
    """A stand-in for the uv binary that prints ``stderr_text`` and exits."""
    script = tmp_path / "uv"
    script.write_text("#!/usr/bin/env python3\n"
                      "import sys\n"
                      f"sys.stderr.write({stderr_text!r})\n"
                      f"sys.exit({exit_code})\n")
    script.chmod(0o755)
    return str(script)


def _store_with_fake_uv(tmp_path, monkeypatch, stderr_text: str) -> SkillsStore:
    """A store whose pip backend is a failing fake uv and whose constraints file exists."""
    monkeypatch.setattr(SkillsStore, "UV", _fake_uv(tmp_path, stderr_text))
    constraints = tmp_path / "constraints.txt"
    constraints.write_text("ovos-core>=2.1.0\n")
    store = SkillsStore(bus=MessageBusMock(), config={"allow_pip": True, "constraints": str(constraints)})
    store.play_error_sound = Mock()
    return store


UNPUBLISHED = ("error: No solution found when resolving dependencies:\n"
               "  Because ovos-skill-foo==9.9.9 was not found in the package registry")


def test_failed_reply_carries_the_installers_output(tmp_path, monkeypatch):
    """A remote caller can tell "not published yet" from "conflict" only if the
    reply carries what pip or uv actually said."""
    store = _store_with_fake_uv(tmp_path, monkeypatch, UNPUBLISHED)

    store.handle_install_python(Message("ovos.pip.install", {"packages": ["ovos-skill-foo==9.9.9"]}))

    assert store.bus.message_types[-1] == "ovos.pip.install.failed"
    reply = store.bus.message_data[-1]
    assert reply["error"] == "error in pip subprocess"
    assert "ovos-skill-foo==9.9.9 was not found" in reply["detail"]
    store.play_error_sound.assert_called_once()


def test_every_pip_backed_failed_reply_carries_detail(tmp_path, monkeypatch):
    store = _store_with_fake_uv(tmp_path, monkeypatch, UNPUBLISHED)
    store.validate_skill = Mock(return_value=True)

    store.handle_install_skill(Message("ovos.skills.install", {"url": "https://github.com/OpenVoiceOS/skill-foo"}))
    store.handle_uninstall_python(Message("ovos.pip.uninstall", {"packages": ["ovos-skill-foo"]}))
    store.handle_uninstall_skill(Message("ovos.skills.uninstall", {"skill": "skill-foo.openvoiceos"}))

    assert store.bus.message_types[-3:] == ["ovos.skills.install.failed",
                                            "ovos.pip.uninstall.failed",
                                            "ovos.skills.uninstall.failed"]
    for reply in store.bus.message_data[-3:]:
        assert "ovos-skill-foo" in reply["detail"]
        assert reply["error"]


def test_refusals_before_pip_runs_carry_an_empty_detail():
    """The reply shape is stable: ``detail`` is present and empty when pip never ran."""
    store = SkillsStore(bus=MessageBusMock(), config={"allow_pip": True})
    store.play_error_sound = Mock()

    store.handle_install_python(Message("ovos.pip.install", {"packages": []}))

    assert store.bus.message_types[-1] == "ovos.pip.install.failed"
    assert store.bus.message_data[-1] == {"error": "no packages to install", "detail": ""}


def test_pip_output_is_still_logged_when_print_logs_is_true(tmp_path, monkeypatch):
    store = _store_with_fake_uv(tmp_path, monkeypatch, "first line\nsecond line\n")

    with patch("ovos_core.skill_installer.LOG") as log:
        with pytest.raises(RuntimeError) as raised:
            store.pip_install(["ovos-skill-foo"], print_logs=True)
    logged = [call.args[0] for call in log.info.call_args_list]
    assert "(pip) first line" in logged
    assert "(pip) second line" in logged
    assert str(raised.value) == "first line\nsecond line"

    with patch("ovos_core.skill_installer.LOG") as log:
        with pytest.raises(RuntimeError):
            store.pip_install(["ovos-skill-foo"], print_logs=False)
    assert not [call for call in log.info.call_args_list if "first line" in call.args[0]]


def test_detail_is_bounded_to_the_tail_of_the_output(tmp_path, monkeypatch):
    """A long resolver trace must not turn a bus reply into a multi-kilobyte
    payload; the end of the output is the part that explains the failure."""
    marker = "the reason is at the end"
    store = _store_with_fake_uv(tmp_path, monkeypatch, "x" * (3 * FAILURE_DETAIL_CHARS) + marker)

    store.handle_install_python(Message("ovos.pip.install", {"packages": ["ovos-skill-foo"]}))

    detail = store.bus.message_data[-1]["detail"]
    assert len(detail) == FAILURE_DETAIL_CHARS
    assert detail.endswith(marker)


if __name__ == "__main__":
    pytest.main()


# ---------------------------------------------------------------------------
# OVOS-INSTALL-1 §2.2 — data.service_name addresses one installer
# ---------------------------------------------------------------------------

@pytest.mark.parametrize('skills_store', [{"allow_pip": True}], indirect=True)
def test_a_pip_request_for_another_service_is_ignored_in_silence(skills_store):
    """Naming another service, this one installs nothing and answers
    nothing: a decline from every installer would bury the real answer."""
    skills_store.pip_install = Mock(return_value=True)
    skills_store.handle_install_python(Message(
        "ovos.pip.install",
        {"packages": ["some-plugin"], "service_name": "ovos_audio"}))
    skills_store.pip_install.assert_not_called()
    assert skills_store.bus.message_types == []


@pytest.mark.parametrize('skills_store', [{"allow_pip": True}], indirect=True)
def test_a_pip_request_naming_the_skills_service_is_acted_on(skills_store):
    skills_store.pip_install = Mock(return_value=True)
    skills_store.handle_install_python(Message(
        "ovos.pip.install",
        {"packages": ["some-plugin"], "service_name": "ovos_core"}))
    skills_store.pip_install.assert_called_once()
    assert skills_store.bus.message_types == ["ovos.pip.install.complete"]


@pytest.mark.parametrize('skills_store', [{"allow_pip": True}], indirect=True)
def test_a_pip_request_naming_nobody_still_reaches_this_service(skills_store):
    """The guard that this change did not narrow the broadcast."""
    skills_store.pip_install = Mock(return_value=True)
    skills_store.handle_install_python(
        Message("ovos.pip.install", {"packages": ["some-plugin"]}))
    skills_store.pip_install.assert_called_once()
    assert skills_store.bus.message_types == ["ovos.pip.install.complete"]


@pytest.mark.parametrize('skills_store', [{"allow_pip": True}], indirect=True)
@pytest.mark.parametrize('near_miss', ["OVOS_CORE", "ovos_core_extra", "ovos"])
def test_the_service_name_comparison_is_exact(skills_store, near_miss):
    skills_store.pip_install = Mock(return_value=True)
    skills_store.handle_install_python(Message(
        "ovos.pip.install",
        {"packages": ["p"], "service_name": near_miss}))
    skills_store.pip_install.assert_not_called()
    assert skills_store.bus.message_types == []


@pytest.mark.parametrize('skills_store', [{"allow_pip": True}], indirect=True)
def test_pip_uninstall_is_addressed_the_same_way(skills_store):
    skills_store.pip_uninstall = Mock(return_value=True)
    skills_store.handle_uninstall_python(Message(
        "ovos.pip.uninstall",
        {"packages": ["some-plugin"], "service_name": "ovos_audio"}))
    skills_store.pip_uninstall.assert_not_called()
    assert skills_store.bus.message_types == []


def test_no_suffixed_pip_topic_is_registered(skills_store):
    """OVOS-MSG-1 §2.1.1 keeps the target out of the topic, so the skills
    service never subscribes to a service-suffixed pip topic."""
    suffixed = [e for e in skills_store.bus.event_handlers
                if e.startswith("ovos.pip.") and e.count(".") > 2]
    assert suffixed == []


@pytest.mark.parametrize("line,expected", [
    ("ovos-core==3.7.0a1", "ovos-core"),
    ("  ovos-core==1.0", "ovos-core"),                      # indented
    ("ovos-core[extra]==1.0", "ovos-core"),                 # extras
    ("ovos-core ; python_version < '3.12'", "ovos-core"),   # marker, no version
    ("OVOS_Core >= 1.0", "ovos-core"),
    ("ovos-core!=1.0", "ovos-core"),
    ("ovos-persona==0.9.0a26  # pinned to the fork", "ovos-persona"),
    ("# Keep runtime skill installs on the validated OVOS line.", None),
    ("", None),
    ("   ", None),
    ("-r other-constraints.txt", None),
    ("--index-url https://example.invalid/simple", None),
])
def test_constrained_name_reads_only_requirement_lines(line, expected):
    """A constraints file is not a list of package names."""
    assert SkillsStore._constrained_name(line) == expected


@pytest.mark.parametrize("pin", [
    "  ovos-core==1.0",                      # leading whitespace survived canonicalize_name
    "ovos-core[extra]==1.0",                 # extras were left on the name
    "ovos-core ; python_version < '3.12'",   # the marker was split on '<', not stripped
])
def test_a_pin_still_protects_when_the_line_is_not_bare(skills_store, tmp_path, pin):
    """The real defect, and it under-protects.

    The name was taken by splitting on the version operators alone, so
    anything else on the line stayed attached to it: '  ovos-core==1.0'
    yielded '  ovos-core', which is not 'ovos-core' to canonicalize_name.
    A pin written any of these perfectly ordinary ways protected nothing,
    and the package it named could be uninstalled over the bus.
    """
    constraints = tmp_path / "constraints.txt"
    constraints.write_text(f"# a comment\n{pin}\n")
    skills_store.play_error_sound = Mock()
    skills_store._run_pip = Mock(return_value="ok")
    res = skills_store.pip_uninstall(["ovos-core"], constraints=str(constraints))
    assert res is False, f"{pin!r} must protect ovos-core"
    skills_store._run_pip.assert_not_called()
    skills_store.play_error_sound.assert_called_once()


def test_a_package_named_only_in_a_comment_is_not_protected(skills_store, tmp_path):
    """Comments are prose. They never named a distribution, and must not."""
    constraints = tmp_path / "constraints.txt"
    constraints.write_text(
        "# ovos-skill-foo is pinned elsewhere; this line is prose, not a pin.\n"
        "--index-url https://example.invalid/simple\n"
        "some-other-package==1.0\n"
    )
    skills_store.play_error_sound = Mock()
    skills_store._run_pip = Mock(return_value="ok")
    assert skills_store.pip_uninstall(["ovos-skill-foo"], constraints=str(constraints)) is True
    skills_store.play_error_sound.assert_not_called()


@pytest.mark.parametrize("entry", ["-r evil.txt", "--index-url https://evil.invalid",
                                   "  --break-system-packages", "-e ."])
def test_pip_uninstall_refuses_option_like_package_names(skills_store, tmp_path, entry):
    """Each requested name is forwarded to pip/uv on its own command line.

    An entry that is really an option is read as one, and canonicalizing it
    first does not help -- it matches no protected name, so the guard waves
    it through. It has to be refused before anything else looks at it.
    """
    constraints = tmp_path / "constraints.txt"
    constraints.write_text("ovos-core==1.0\n")
    skills_store.play_error_sound = Mock()
    skills_store._run_pip = Mock(return_value="ok")
    assert skills_store.pip_uninstall([entry], constraints=str(constraints)) is False
    skills_store._run_pip.assert_not_called()
    skills_store.play_error_sound.assert_called_once()


@pytest.mark.parametrize("include", ["-r base.txt", "-c shared.txt",
                                     "--requirement base.txt", "--constraint=shared.txt"])
def test_pip_uninstall_refuses_when_the_constraints_include_another_file(
        skills_store, tmp_path, include):
    """An include pulls in pins this file does not list.

    The protected set built from this text alone is then not the set pip would
    apply, so proceeding would under-protect -- the failure this guard exists
    to prevent. Refusing is the only safe answer.
    """
    constraints = tmp_path / "constraints.txt"
    constraints.write_text(f"# a comment\n{include}\nsome-package==1.0\n")
    skills_store.play_error_sound = Mock()
    skills_store._run_pip = Mock(return_value="ok")
    assert skills_store.pip_uninstall(["anything"], constraints=str(constraints)) is False
    skills_store._run_pip.assert_not_called()
    skills_store.play_error_sound.assert_called_once()


def test_an_ordinary_option_line_is_not_an_include(skills_store, tmp_path):
    """--index-url and friends add no pins, so they must not block a uninstall."""
    constraints = tmp_path / "constraints.txt"
    constraints.write_text("--index-url https://example.invalid/simple\nsome-package==1.0\n")
    skills_store.play_error_sound = Mock()
    skills_store._run_pip = Mock(return_value="ok")
    assert skills_store.pip_uninstall(["unrelated-package"], constraints=str(constraints)) is True
    skills_store.play_error_sound.assert_not_called()


# --------------------------------------------------------------------------
# A pin the parser cannot read must not fail open
# --------------------------------------------------------------------------


@pytest.mark.parametrize("pin", [
    "https://files.pythonhosted.org/packages/ovos_core-1.0.0-py3-none-any.whl",
    "/opt/wheels/ovos_core-1.0.0-py3-none-any.whl",
    "-e git+https://github.com/OpenVoiceOS/ovos-core@v1.0#egg=ovos-core",
    "git+https://github.com/OpenVoiceOS/ovos-core@v1.0#egg=ovos_core",
    "https://example.invalid/ovos_core-1.0.0.tar.gz",
])
def test_a_pin_by_url_or_vcs_still_protects(skills_store, tmp_path, pin):
    """Each of these names ovos-core to a reader, so each must protect it.

    Splitting on the version operators produced the whole URL as a "name",
    which matched no package, and an ``#egg=`` fragment was thrown away as a
    comment before it could be read. Both left ovos-core removable over the
    bus on a deployment that pins it this way.
    """
    constraints = tmp_path / "constraints.txt"
    constraints.write_text(f"# a comment\n{pin}\n")
    skills_store.play_error_sound = Mock()
    skills_store._run_pip = Mock(return_value="ok")

    assert skills_store.pip_uninstall(
        ["ovos-core"], constraints=str(constraints)) is False, \
        f"{pin!r} must protect ovos-core"
    skills_store._run_pip.assert_not_called()


def test_a_requirement_line_with_no_readable_name_is_refused(skills_store, tmp_path):
    """The same answer the include guard already gives, for the same reason.

    A line that carries a requirement but yields no distribution leaves the
    protected set smaller than the one pip would apply. Guessing is the
    fail-open this guard exists to prevent.
    """
    constraints = tmp_path / "constraints.txt"
    constraints.write_text("git+https://github.com/some/repo@main\n")
    skills_store.play_error_sound = Mock()
    skills_store._run_pip = Mock(return_value="ok")

    assert skills_store.pip_uninstall(
        ["something-else"], constraints=str(constraints)) is False
    skills_store._run_pip.assert_not_called()
    skills_store.play_error_sound.assert_called_once()


def test_comments_and_options_are_still_not_refused(skills_store, tmp_path):
    """Failing closed must not mean refusing an ordinary constraints file."""
    constraints = tmp_path / "constraints.txt"
    constraints.write_text(
        "# prose\n"
        "\n"
        "--index-url https://example.invalid/simple\n"
        "some-other-package==1.0\n"
        "ovos_core[extra]>=1.0 ; python_version > '3.9'\n"
    )
    skills_store.play_error_sound = Mock()
    skills_store._run_pip = Mock(return_value="ok")

    assert skills_store.pip_uninstall(
        ["some-unrelated-thing"], constraints=str(constraints)) is True
    skills_store.play_error_sound.assert_not_called()


@pytest.mark.parametrize("pin", [
    "ovos-core==1.0 #egg=other",
    "ovos-core==1.0   # pinned here; see #egg=other",
    "ovos-core @ git+https://github.com/OpenVoiceOS/ovos-core@v1.0#egg=other",
])
def test_a_fragment_cannot_rename_a_pin(skills_store, tmp_path, pin):
    """``#egg=`` names a distribution only on a URL or VCS target.

    Reading it before stripping comments let a comment rename the pin: the
    protected set held "other" and ovos-core could be uninstalled over the
    bus. pip treats a whitespace-prefixed ``#`` as a comment, and for a PEP 508
    ``name @ url`` it takes the name before ``@``; the guard has to agree.
    """
    constraints = tmp_path / "constraints.txt"
    constraints.write_text(f"{pin}\n")
    skills_store.play_error_sound = Mock()
    skills_store._run_pip = Mock(return_value="ok")

    assert skills_store.pip_uninstall(
        ["ovos-core"], constraints=str(constraints)) is False, \
        f"{pin!r} must protect ovos-core"
    skills_store._run_pip.assert_not_called()


# --------------------------------------------------------------------------
# A request is a name, not a requirement
# --------------------------------------------------------------------------


@pytest.mark.parametrize("requested", [
    "ovos-core>=0",
    "ovos-core==1.0",
    "OVOS_Core~=3.0",
    "ovos-core[extra]",
    'ovos-core ; python_version>"3"',
    "ovos-core @ https://example.invalid/ovos_core-1.0-py3-none-any.whl",
    "https://example.invalid/ovos_core-1.0-py3-none-any.whl",
    "/opt/wheels/ovos_core-1.0-py3-none-any.whl",
    "git+https://github.com/OpenVoiceOS/ovos-core@dev#egg=ovos-core",
    " ovos-core",
    "ovos-core ",
    "ovos-core (>=0)",
])
@pytest.mark.parametrize('skills_store', [{"allow_pip": True}], indirect=True)
def test_a_protected_package_cannot_be_uninstalled_as_a_requirement(
        skills_store, tmp_path, requested):
    """pip and uv uninstall by the distribution a requirement names.

    Every one of these removes ovos-core when handed to ``pip uninstall`` or
    ``uv pip uninstall``. The guard canonicalized the whole string and found
    no protected name in it, so each reached pip over the bus.
    """
    constraints = tmp_path / "constraints.txt"
    constraints.write_text("ovos-core==1.0\n")
    skills_store.config["constraints"] = str(constraints)
    skills_store.play_error_sound = Mock()
    skills_store._run_pip = Mock(return_value="ok")

    skills_store.handle_uninstall_python(
        Message("ovos.pip.uninstall", {"packages": [requested]}))

    skills_store._run_pip.assert_not_called()
    assert skills_store.bus.message_types[-1] == "ovos.pip.uninstall.failed"


@pytest.mark.parametrize('skills_store', [{"allow_pip": True}], indirect=True)
def test_a_skill_uninstall_cannot_name_a_requirement(skills_store, tmp_path):
    """ovos.skills.uninstall reaches the same guard with the same hole."""
    constraints = tmp_path / "constraints.txt"
    constraints.write_text("ovos-core==1.0\n")
    skills_store.config["constraints"] = str(constraints)
    skills_store.play_error_sound = Mock()
    skills_store._run_pip = Mock(return_value="ok")

    skills_store.handle_uninstall_skill(
        Message("ovos.skills.uninstall", {"skill": "ovos-core>=0"}))

    skills_store._run_pip.assert_not_called()
    assert skills_store.bus.message_types[-1] == "ovos.skills.uninstall.failed"


def test_one_requirement_refuses_the_whole_request(skills_store, tmp_path):
    """Nothing is removed when any entry is refused, as for a protected name."""
    constraints = tmp_path / "constraints.txt"
    constraints.write_text("ovos-core==1.0\n")
    skills_store.play_error_sound = Mock()
    skills_store._run_pip = Mock(return_value="ok")

    assert skills_store.pip_uninstall(
        ["some-skill", "ovos-core>=0"], constraints=str(constraints)) is False
    skills_store._run_pip.assert_not_called()
    skills_store.play_error_sound.assert_called_once()


@pytest.mark.parametrize("requested", ["some-skill", "Some_Skill", "skill.foo", "a", "x2"])
def test_a_bare_unprotected_name_still_uninstalls(skills_store, tmp_path, requested):
    """Refusing requirements must not refuse names."""
    constraints = tmp_path / "constraints.txt"
    constraints.write_text("ovos-core==1.0\n")
    skills_store.play_error_sound = Mock()
    skills_store._run_pip = Mock(return_value="ok")

    assert skills_store.pip_uninstall([requested], constraints=str(constraints)) is True
    assert skills_store._run_pip.call_args[0][0][-1] == requested
    skills_store.play_error_sound.assert_not_called()
def test_a_changed_installer_config_applies_without_a_restart(tmp_path, monkeypatch):
    """Switching the release channel (e.g. in ovos-control-panel) changes
    skills.installer.constraints and allow_alphas; the next install must use
    them, not the values read when ovos-core started."""
    stable = tmp_path / "stable.txt"
    alpha = tmp_path / "alpha.txt"
    stable.write_text("")
    alpha.write_text("")
    live = {"skills": {"installer": {"constraints": str(stable)}}}
    monkeypatch.setattr("ovos_core.skill_installer.Configuration", lambda: live)
    store = SkillsStore(bus=MessageBusMock())
    commands = []
    store._run_pip = lambda command, print_logs: commands.append(command) or ""

    store.pip_install(["ovos-skill-foo"])
    assert str(stable) in commands[-1] and "--pre" not in commands[-1]

    live["skills"]["installer"] = {"constraints": str(alpha), "allow_alphas": True}
    store.pip_install(["ovos-skill-foo"])
    assert str(alpha) in commands[-1] and "--pre" in commands[-1]


def test_an_installer_config_given_to_the_constructor_is_used_as_given(monkeypatch):
    monkeypatch.setattr("ovos_core.skill_installer.Configuration",
                        lambda: {"skills": {"installer": {"allow_pip": False}}})
    store = SkillsStore(bus=MessageBusMock(), config={"allow_pip": True})
    assert store.config == {"allow_pip": True}
    store.config = {"allow_pip": False}
    assert store.config == {"allow_pip": False}


def test_an_empty_config_set_later_is_used_as_given(monkeypatch):
    """An empty override must not fall back to the live configuration, which
    may allow pip."""
    monkeypatch.setattr("ovos_core.skill_installer.Configuration",
                        lambda: {"skills": {"installer": {"allow_pip": True}}})
    store = SkillsStore(bus=MessageBusMock(), config={"allow_pip": True})
    store.config = {}
    assert store.config == {}
    store.play_error_sound = Mock()
    store.pip_install = Mock()
    store.handle_install_python(Message(msg_type="test", data={"packages": ["x"]}))
    assert store.bus.message_types[-1] == "ovos.pip.install.failed"
    store.pip_install.assert_not_called()
    store.config = None
    assert store.config == {"allow_pip": True}, "None means the live configuration"


# --------------------------------------------------------------------------
# The protected list must be read from a real constraints file
# --------------------------------------------------------------------------

import requests as _requests

URL = "https://example.invalid/constraints.txt"

VALID_CONSTRAINTS = """\
# pins for the stable channel

ovos-core>=2.1.0,<3.0.0
ovos-utils==0.9.1  # inline comment
ovos-plugin-manager[extra]>=1.0
ovos-tts-plugin-demo>=0.7.1,<1.0.0;python_version<"3.14"
--extra-index-url https://example.invalid/simple
Some_Other.Package~=2.0
"""

MARKER_ONLY_HIT = 'ovos-core>=2.1.0 ; python_version >= "3.9"\n'


def _response(text="", status=200):
    resp = MagicMock()
    resp.status_code = status
    resp.text = text
    return resp


def _uninstall_over_http(store, response=None, get_error=None, packages=("ovos-core",)):
    """Run pip_uninstall against a mocked constraints URL; return (result, popen)."""
    store.play_error_sound = Mock()
    store.play_success_sound = Mock()
    get = Mock(side_effect=get_error) if get_error else Mock(return_value=response)
    with patch("ovos_core.skill_installer.requests.head", return_value=_response()), \
            patch("ovos_core.skill_installer.requests.get", get), \
            patch("ovos_core.skill_installer.Popen") as popen:
        res = store.pip_uninstall(list(packages), constraints=URL)
    return res, popen, get


@pytest.mark.parametrize("response", [
    _response("404: Not Found", 404),
    _response("", 500),
    _response("ovos-core==1.0\n", 403),
])
def test_pip_uninstall_refuses_a_non_200_constraints_fetch(skills_store, response):
    res, popen, _ = _uninstall_over_http(skills_store, response, packages=["unrelated"])
    assert res is False
    popen.assert_not_called()
    skills_store.play_error_sound.assert_called_once()


@pytest.mark.parametrize("error", [
    _requests.ConnectionError("down"),
    _requests.Timeout("slow"),
])
def test_pip_uninstall_refuses_when_the_constraints_fetch_raises(skills_store, error):
    res, popen, _ = _uninstall_over_http(skills_store, get_error=error,
                                         packages=["unrelated"])
    assert res is False
    popen.assert_not_called()
    skills_store.play_error_sound.assert_called_once()


def test_constraints_requests_carry_a_timeout(skills_store):
    skills_store.play_error_sound = Mock()
    with patch("ovos_core.skill_installer.requests.head",
               return_value=_response()) as head, \
            patch("ovos_core.skill_installer.requests.get",
                  return_value=_response(VALID_CONSTRAINTS)) as get, \
            patch.object(skills_store, "_run_pip", return_value="ok"):
        skills_store.pip_uninstall(["unrelated"], constraints=URL)
    assert head.call_args.kwargs["timeout"] == 10
    assert get.call_args.kwargs["timeout"] == 10


@pytest.mark.parametrize("body", [
    "",
    "\n\n  \n",
    "# only comments\n# ovos-core\n",
    "--index-url https://example.invalid/simple\n",
    "<html><body>Sign in to the network</body></html>",
    "<!DOCTYPE html>\n<html>\n<head><title>Portal</title></head>\n</html>\n",
    "Not Found",
    "404: Not Found",
    "ovos-core>=2.1.0\n<html>\n",
])
def test_pip_uninstall_refuses_a_200_body_that_is_not_a_constraints_file(skills_store, body):
    res, popen, _ = _uninstall_over_http(skills_store, _response(body),
                                         packages=["unrelated"])
    assert res is False
    popen.assert_not_called()
    skills_store.play_error_sound.assert_called_once()


@pytest.mark.parametrize("body", ["", "# nothing here\n", "--index-url https://example.invalid\n"])
def test_pip_uninstall_refuses_a_local_file_with_no_requirement_line(skills_store, tmp_path, body):
    constraints = tmp_path / "constraints.txt"
    constraints.write_text(body)
    skills_store.play_error_sound = Mock()
    with patch("ovos_core.skill_installer.Popen") as popen:
        res = skills_store.pip_uninstall(["unrelated"], constraints=str(constraints))
    assert res is False
    popen.assert_not_called()
    skills_store.play_error_sound.assert_called_once()


@pytest.mark.parametrize("body", [VALID_CONSTRAINTS, MARKER_ONLY_HIT])
def test_a_valid_fetched_file_protects_its_packages(skills_store, body):
    res, popen, _ = _uninstall_over_http(skills_store, _response(body))
    assert res is False
    popen.assert_not_called()
    skills_store.play_error_sound.assert_called_once()


def test_a_valid_fetched_file_lets_an_unprotected_package_go(skills_store):
    skills_store._run_pip = Mock(return_value="ok")
    res, _, _ = _uninstall_over_http(skills_store, _response(VALID_CONSTRAINTS),
                                     packages=["unrelated"])
    assert res is True
    skills_store._run_pip.assert_called_once()
    skills_store.play_error_sound.assert_not_called()


def test_the_built_in_protected_list_is_used_for_a_missing_constraints_path(skills_store):
    skills_store.play_error_sound = Mock()
    skills_store.validate_constraints = Mock(return_value=True)
    with patch("ovos_core.skill_installer.Popen") as popen:
        res = skills_store.pip_uninstall(["ovos-workshop"], constraints="not/a/real/path")
    assert res is False
    popen.assert_not_called()
    skills_store._run_pip = Mock(return_value="ok")
    assert skills_store.pip_uninstall(["unrelated"], constraints="not/a/real/path") is True


@pytest.mark.parametrize("line", [
    "pkg==1.0",
    "pkg[extra]>=1",
    "pkg>=1,<2 ; python_version<'3.12'",
    "pkg>=1  # note",
    "pkg @ https://example.invalid/pkg-1.0-py3-none-any.whl",
    "https://example.invalid/pkg-1.0-py3-none-any.whl",
    "/srv/wheels/pkg-1.0-py3-none-any.whl",
    "git+https://example.invalid/pkg.git#egg=pkg",
    "-e git+https://example.invalid/pkg.git#egg=pkg",
    "--extra-index-url https://example.invalid/simple",
    "-c other.txt",
    "pkg==1.0 --hash=sha256:" + "a" * 64,
    "pkg==1.0 \\",
    "    --hash=sha256:" + "b" * 64,
    "   ",
    "# comment",
])
def test_every_real_constraints_line_shape_is_accepted(line):
    assert SkillsStore._is_constraints_line(line) is True


@pytest.mark.parametrize("line", ["<html>", "404: Not Found", "Not Found", "Please sign in", "}"])
def test_prose_and_markup_are_not_constraints_lines(line):
    assert SkillsStore._is_constraints_line(line) is False


@pytest.mark.parametrize("body", ["404: Not Found", "ovos-core==1.0"])
def test_the_failed_bus_request_is_answered_when_the_fetch_is_refused(body):
    store = SkillsStore(bus=MessageBusMock(), config={"allow_pip": True})
    store.play_error_sound = Mock()
    status = 404 if body.startswith("404") else 200
    with patch("ovos_core.skill_installer.requests.head", return_value=_response()), \
            patch("ovos_core.skill_installer.requests.get",
                  return_value=_response(body, status)), \
            patch("ovos_core.skill_installer.Popen") as popen:
        store.config["constraints"] = URL
        store.handle_uninstall_python(Message("ovos.pip.uninstall", {"packages": ["ovos-core"]}))
    popen.assert_not_called()
    assert store.bus.message_types[-1] == "ovos.pip.uninstall.failed"
    assert store.bus.message_data[-1]["error"] == "error in pip subprocess"


HASH = "--hash=sha256:" + "a" * 64
HASH_PINNED = (
    "# generated by pip-compile --generate-hashes\n"
    f"pkg-one==1.0 {HASH}\n"
    f"pkg-two==2.0 \\\n    {HASH} \\\n    --hash=sha256:" + "b" * 64 + "\n"
)


@pytest.mark.parametrize("line", [f"pkg==1.0 {HASH}", "pkg==1.0 \\", f"    {HASH}"])
def test_a_hash_pin_line_names_its_package(line):
    assert SkillsStore._is_constraints_line(line) is True
    if not line.lstrip().startswith("-"):
        assert SkillsStore._constrained_name(line) == "pkg"


@pytest.mark.parametrize("line", ["Sign - in", "Sign --in", "pkg==1.0 --index-url x"])
def test_only_a_hash_option_may_follow_a_requirement(line):
    assert SkillsStore._is_constraints_line(line) is False


def test_a_hash_pinned_file_protects_its_packages_and_frees_the_rest(skills_store, tmp_path):
    constraints = tmp_path / "constraints.txt"
    constraints.write_text(HASH_PINNED)
    skills_store.play_error_sound = Mock()
    skills_store._run_pip = Mock(return_value="ok")
    assert skills_store.pip_uninstall(["unrelated"], constraints=str(constraints)) is True
    skills_store._run_pip.assert_called_once()
    for listed in ("pkg-one", "pkg-two"):
        assert skills_store.pip_uninstall([listed], constraints=str(constraints)) is False
    assert skills_store._run_pip.call_count == 1


@pytest.mark.parametrize("body", ["Forbidden", "OK"])
def test_a_one_word_body_still_protects_the_core_packages(skills_store, body):
    res, popen, _ = _uninstall_over_http(skills_store, _response(body))
    assert res is False
    popen.assert_not_called()
    skills_store._run_pip = Mock(return_value="ok")
    res, _, _ = _uninstall_over_http(skills_store, _response(body), packages=["unrelated"])
    assert res is True
    skills_store._run_pip.assert_called_once()


@pytest.mark.parametrize("name", ["ovos-core", "ovos-utils", "ovos-plugin-manager",
                                  "ovos-config", "ovos-bus-client", "ovos-workshop"])
def test_the_core_packages_are_protected_whatever_the_file_lists(skills_store, tmp_path, name):
    constraints = tmp_path / "constraints.txt"
    constraints.write_text("some-package==1.0\n")
    skills_store.play_error_sound = Mock()
    skills_store._run_pip = Mock(return_value="ok")
    assert skills_store.pip_uninstall([name], constraints=str(constraints)) is False
    skills_store._run_pip.assert_not_called()


def test_a_bom_at_the_start_of_a_local_file_is_ignored(skills_store, tmp_path):
    constraints = tmp_path / "constraints.txt"
    constraints.write_bytes(b"\xef\xbb\xbfpkg-one==1.0\n")
    skills_store.play_error_sound = Mock()
    skills_store._run_pip = Mock(return_value="ok")
    assert skills_store.pip_uninstall(["pkg-one"], constraints=str(constraints)) is False
    assert skills_store.pip_uninstall(["unrelated"], constraints=str(constraints)) is True


def test_a_bom_at_the_start_of_a_fetched_text_is_ignored(skills_store):
    body = "\ufeffpkg-one==1.0\n"
    res, popen, _ = _uninstall_over_http(skills_store, _response(body), packages=["pkg-one"])
    assert res is False
    popen.assert_not_called()
    skills_store._run_pip = Mock(return_value="ok")
    res, _, _ = _uninstall_over_http(skills_store, _response(body), packages=["unrelated"])
    assert res is True


def test_a_raised_fetch_error_is_answered_once_on_the_bus():
    store = SkillsStore(bus=MessageBusMock(), config={"allow_pip": True, "constraints": URL})
    store.play_error_sound = Mock()
    with patch("ovos_core.skill_installer.requests.head", return_value=_response()), \
            patch("ovos_core.skill_installer.requests.get",
                  side_effect=_requests.ConnectionError("down")), \
            patch("ovos_core.skill_installer.Popen") as popen:
        store.handle_uninstall_python(Message("ovos.pip.uninstall", {"packages": ["ovos-core"]}))
    popen.assert_not_called()
    assert store.bus.message_types.count("ovos.pip.uninstall.failed") == 1
    assert "ovos.pip.uninstall.complete" not in store.bus.message_types
