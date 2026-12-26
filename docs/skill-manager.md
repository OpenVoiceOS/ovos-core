# Skill manager
<!-- agent-hint
covers: how SkillManager finds, loads, gates, reloads and unloads skills
source: ovos_core/skill_manager.py, ovos_core/skill_upgrades.py
generated: no
verify: python3 docs/check_examples.py
see: intent-service.md
-->

`SkillManager` finds the installed skill plugins, loads them, and unloads them. This page tells you when it does each of these.

## Discovery

A skill is a Python package with an entry point in the group `opm.skill`. The old group `ovos.plugin.skill` also counts. `find_skill_plugins()` of `ovos-plugin-manager` returns the skill IDs and classes.

The skill manager does not load a skill whose ID is in `skills.blacklisted_skills`. To remove a skill for all users, uninstall it.

The scan runs at startup and then every 30 seconds. It loads each skill that is not loaded. When no skill is installed at startup, the log shows `No installed skills detected!`. Ignore this message when the skills run in their own processes.

## Loading

Each skill gets a `PluginSkillLoader` of `ovos-workshop`. When `websocket.shared_connection` is false, each skill also gets its own bus connection. A skill on a shared connection can read and change the bus of the other skills.

A skill whose constructor or `initialize()` raises stays on the list of the skill manager. The scan does not try it again. Correct the cause and restart `ovos-core`. When the load fails before the loader exists, the scan tries again after 30 seconds. The wait doubles after each failure, to a maximum of 15 minutes.

After each loaded skill, the manager sends `mycroft.skill.loaded`. After a pass that loaded a skill, it sends `mycroft.skills.train`. It does not wait for the training.

## Parallel loading

By default, one skill loads after another. Set `skills.parallel_load_workers` to load that many skills at the same time:

```json
{"skills": {"parallel_load_workers": 4}}
```

- A value that is not a whole number above 0 means `1`. The manager reads the value at each pass.
- The workers are threads of the `ovos-core` process. Skills that wait on the bus, a file or the network gain the most.
- `__init__` and `initialize()` of two skills can run at the same time. A skill that changes shared state there must use a lock.
- A skill whose `initialize()` never returns does not keep the process from exit.

## Connectivity gate

By default, every skill loads at startup. Set `skills.use_deferred_loading` to `true` to hold back a skill until its `RuntimeRequirements` are met:

| Requirement of the skill | The skill loads after |
| :--- | :--- |
| `network_before_load` | `mycroft.network.connected` or `mycroft.internet.connected` |
| `internet_before_load` | `mycroft.internet.connected` |

A skill that does not declare its requirements has both, so it waits for the internet. `ovos-core` does not read `gui_before_load`.

At startup, the manager first loads the skills that need no network. Then it sends `ovos.PHAL.internet_check`. When nothing answers, it does its own HTTP check. It sends `mycroft.skills.error` when the skills that need the network, or the skills that need the internet, did not load at this point.

The manager does not unload a skill when the network, the internet or the GUI goes away.

## Control over the bus

| Message | Data | Effect |
| :--- | :--- | :--- |
| `skillmanager.list` | | Replies `mycroft.skills.list` with `{skill_id: {active, id}}` |
| `skillmanager.deactivate` | `skill` | Shuts down that skill. The scan does not load it again. |
| `skillmanager.keep` | `skill` | Shuts down all other skills |
| `skillmanager.activate` | `skill`: a skill ID, or the value `all` | Loads that deactivated skill again. `all` loads each deactivated skill. |
| `skillmanager.rescan` | | Runs one scan. Replies `skillmanager.rescan.response` with `{"loaded": [...]}`. |

## After an install

The installer sends `ovos.skills.install.complete` or `ovos.pip.install.complete`. The manager then does these steps:

1. It drops the cached modules of each upgraded dependency. It keeps the runtime packages, such as `ovos_bus_client` and `ovos_workshop`, and each package that was imported at startup. A change to one of these needs a restart.
2. It reloads each loaded skill whose package version changed.
3. It runs one scan for the skills that are not loaded.

A scan that a message asks for does nothing before the manager is ready. The startup load finds the skill.

## After an uninstall

On `ovos.skills.uninstall.complete` or `ovos.pip.uninstall.complete`, the manager shuts down each skill whose package is gone. A skill whose import fails but whose package is installed stays loaded.

## Settings files

The manager watches `skills/<skill_id>/settings.json` in the configuration folder, by default `~/.config/mycroft/`. When a file changes, it sends `ovos.skills.settings_changed` with the `skill_id`.

---
[← Configuration](configuration.md) · [Home](index.md) · [Next →](intent-service.md)
