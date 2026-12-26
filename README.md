[![License](https://img.shields.io/badge/License-Apache%202.0-blue.svg)](LICENSE)
![Unit Tests](https://github.com/OpenVoiceOS/ovos-core/actions/workflows/build_tests.yml/badge.svg)
[![codecov](https://codecov.io/gh/OpenVoiceOS/ovos-core/branch/dev/graph/badge.svg?token=CS7WJH4PO2)](https://codecov.io/gh/OpenVoiceOS/ovos-core)

# ovos-core
<!-- agent-hint
covers: what ovos-core is, how to install and start it, and where each topic is documented
source: pyproject.toml, ovos_core/__main__.py, ovos_core/skill_manager.py
generated: no
verify: python3 docs/check_examples.py
see: docs/index.md
-->

`ovos-core` is the skills and intents service of [OpenVoiceOS](https://openvoiceos.org/). It loads the skills, matches each utterance with an ordered list of matchers, and sends the match to the skill that handles it. It talks to the other services over the messagebus. It does not use the microphone or the speaker.

## Install

To install a full assistant, with audio, listener and GUI, use the [ovos-installer](https://github.com/OpenVoiceOS/ovos-installer) or the [RaspOVOS](https://github.com/OpenVoiceOS/RaspOVOS) image. To install this service with its intent engines and a base set of skills:

```bash
uv pip install --prerelease=allow "ovos-core[plugins,skills-essential]" ovos-messagebus
```

`--prerelease=allow` is necessary because the stable release 2.1.1 does not have much of the behavior that these pages describe. See [the differences from 2.1.1](docs/prerelease-quirks.md).

## Start

Start the messagebus. Then start the service:

```bash
ovos-messagebus &
ovos-core
```

The log shows `IntentService is ready.` and `Skills Manager is ready.` when the service can take utterances. An utterance is an `ovos.utterance.handle` message on the bus.

## Documentation

| Page | What you get there |
| :--- | :--- |
| [Install and run](docs/install-and-run.md) | Commands, flags and extras |
| [Configuration](docs/configuration.md) | Each `mycroft.conf` key that the service reads, with its default |
| [Intent pipeline](docs/pipeline.md) | How to set the order of the matchers |
| [Bus messages](docs/bus-events.md) | The messages that the service sends and handles |
| [Run the tests](docs/testing.md) | The unit tests and the end-to-end tests |
| [OVOS technical manual: ovos-core](https://openvoiceos.github.io/beta-technical-manual/core/) | The role of the service in the full platform |

[docs/index.md](docs/index.md) lists all pages. Ask questions in the [OpenVoiceOS chat](https://matrix.to/#/!XFpdtmgyCoPDxOMPpH:matrix.org?via=matrix.org). Translate OpenVoiceOS on [OVOS Localize](https://openvoiceos.github.io/ovos-localize/).

## Credits

OpenVoiceOS continues the work of Mycroft AI. The team thanks [NeonGecko](https://neon.ai), [KDE](https://kde.org) and [Blue Systems](https://blue-systems.com) for their support.

## License

[Apache 2.0](LICENSE)
