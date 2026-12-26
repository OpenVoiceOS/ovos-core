# Install and run
<!-- agent-hint
covers: how to install ovos-core, which extras exist, and which commands start which services
source: pyproject.toml ([project.scripts], [project.optional-dependencies]), ovos_core/__main__.py
generated: no
verify: python3 docs/check_examples.py
see: architecture.md
-->

This page tells you how to install `ovos-core` and how to start each of its services.

## Example

```bash
uv venv
uv pip install --prerelease=allow "ovos-core[plugins,skills-essential]" ovos-messagebus
.venv/bin/ovos-messagebus &
.venv/bin/ovos-core
```

`--prerelease=allow` is necessary because the stable release does not have much of the behavior that these pages describe. See [prerelease-quirks.md](prerelease-quirks.md).

## Steps

1. Install a complete assistant with the [ovos-installer](https://github.com/OpenVoiceOS/ovos-installer) or the [RaspOVOS](https://github.com/OpenVoiceOS/RaspOVOS) image. To develop on `ovos-core` alone, use the example.
2. Install the system packages `swig`, `libssl-dev`, `portaudio19-dev` and `libpulse-dev` first, as the CI of this repository does.
3. Start `ovos-messagebus`. Every service connects to it.
4. Start `ovos-core`. It runs the skill manager, the intent service, the skill installer and the event scheduler in one process.
5. Install skills. Find them on [PyPI](https://pypi.org/search/?q=ovos-skill-) or in the [OpenVoiceOS organization](https://github.com/orgs/OpenVoiceOS/repositories?q=skill). The periodic scan of the skill manager finds an installed skill without a restart. See [skill-manager.md](skill-manager.md).

## Reference

### Commands

| Command | Function | Starts |
| :--- | :--- | :--- |
| `ovos-core` | `ovos_core.__main__:cli` | Skill manager, intent service, skill installer, event scheduler |
| `ovos-intent-service` | `ovos_core.intent_services.service:launch_standalone` | The intent service only |
| `ovos-skill-installer` | `ovos_core.skill_installer:launch_standalone` | The skill installer only |

### Flags of `ovos-core`

Each part runs by default. A flag stops one part. `python -m ovos_core` takes the same flags.

| Flag | Stops |
| :--- | :--- |
| `--disable-intent-service` | The intent service. Use it when `ovos-intent-service` runs in its own process. |
| `--disable-installer` | The skill installer. Use it when `ovos-skill-installer` runs in its own process. |
| `--disable-event-scheduler` | The bus event scheduler |
| `--disable-skill-api` | The skill bus API: the methods that skills give to other skills |
| `--disable-file-watcher` | The watcher of the `settings.json` files of the skills |

Without the flag, two processes answer the same messages. With `--disable-intent-service`, `ovos-core` waits for an intent service on the bus before it loads skills.

### Extras

| Extra | Adds |
| :--- | :--- |
| `mycroft` | PHAL, audio, GUI, messagebus and the dinkum listener: an assistant that listens and speaks |
| `plugins` | Intent engines and other pipeline plugins (Adapt, Padatious, Padacioso, M2V, common query, OCP, persona), translation, and transformers |
| `skills-essential` | A base set of skills, such as alerts, date and time, and the unknown-utterance fallback |
| `skills-extra` | More skills, such as WordNet, number facts and the camera |
| `skills-audio` | Audio recording, dictation, volume, nap time |
| `skills-desktop` | Application launcher, wallpapers, screenshot |
| `skills-internet` | Weather, web answers, speed test, IP address |
| `skills-gui` | Home screen, screenshot, color picker |
| `skills-media` | Radio, news, local media, YouTube Music |
| `skills-ca` | Catalan skills |
| `skills-pt` | Portuguese skills |
| `skills-gl` | Galician skills |
| `skills-en` | English skills |
| `test` | The test tools, the demo skills and the pipeline plugins that the tests load |

`pyproject.toml` lists each package of each extra.

---
[Home](index.md) · [Next →](architecture.md)
