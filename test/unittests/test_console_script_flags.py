"""The `ovos-core` console script reads the same --disable-* flags as `python -m ovos_core`."""
import importlib
import sys
import tomllib
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

PYPROJECT = Path(__file__).parents[2] / "pyproject.toml"


def console_script_entry():
    target = tomllib.loads(PYPROJECT.read_text())["project"]["scripts"]["ovos-core"]
    module, func = target.split(":")
    return getattr(importlib.import_module(module), func)


@patch('ovos_core.__main__.init_service_logger')
@patch('ovos_core.__main__.wait_for_exit_signal')
@patch('ovos_core.__main__.SkillManager')
@patch('ovos_core.__main__.MessageBusClient', new=MagicMock())
class TestConsoleScriptFlags(unittest.TestCase):

    def run_entry(self, manager_cls, *flags):
        with patch.object(sys, "argv", ["ovos-core", *flags]):
            console_script_entry()()
        return manager_cls.call_args.kwargs

    def test_disable_installer(self, manager_cls, *_):
        kwargs = self.run_entry(manager_cls, "--disable-installer")
        self.assertIs(kwargs["enable_installer"], False)
        self.assertIs(kwargs["enable_intent_service"], True)

    def test_disable_all(self, manager_cls, *_):
        kwargs = self.run_entry(manager_cls, "--disable-file-watcher", "--disable-skill-api",
                                "--disable-intent-service", "--disable-event-scheduler")
        self.assertEqual([kwargs[k] for k in ("enable_file_watcher", "enable_skill_api",
                                              "enable_intent_service", "enable_event_scheduler")],
                         [False] * 4)
        self.assertIs(kwargs["enable_installer"], True)

    def test_no_flags_enable_everything(self, manager_cls, *_):
        kwargs = self.run_entry(manager_cls)
        self.assertTrue(all(kwargs[k] for k in kwargs if k.startswith("enable_")))
