# ovos-core documentation
<!-- agent-hint
covers: the reading order of the ovos-core docs and the packages that the service works with
source: docs/*.md, pyproject.toml
generated: no
verify: python3 docs/check_examples.py
see: install-and-run.md
-->

`ovos-core` loads the skills of an OpenVoiceOS assistant and sends each utterance to the skill that handles it.

```mermaid
flowchart LR
    L[listener or client] -- ovos.utterance.handle --> T[transformers]
    T --> P{pipeline: matchers in order}
    P -- match --> S[skill handler]
    P -- no match --> F[ovos.intent.unmatched]
    S -- speak --> A[audio service]
```

## Quickstart

The [README](../README.md) gives the reason for `--prerelease=allow`.

```bash
uv pip install --prerelease=allow "ovos-core[plugins,skills-essential]" ovos-messagebus
ovos-messagebus &
ovos-core
```

## Pages

| Page | What you get there |
| :--- | :--- |
| [install-and-run.md](install-and-run.md) | Commands, flags and extras |
| [architecture.md](architecture.md) | The components in the process, the startup order and the shutdown |
| [configuration.md](configuration.md) | Each configuration key and environment variable, with its default |
| [skill-manager.md](skill-manager.md) | How skills are found, loaded, gated by connectivity and unloaded |
| [intent-service.md](intent-service.md) | How an utterance becomes a match and a dispatch |
| [pipeline.md](pipeline.md) | How to set the order of the matchers, and the matcher IDs |
| [transformers.md](transformers.md) | The four transformer stages |
| [converse-fallback.md](converse-fallback.md) | How converse, fallback and stop pick a skill |
| [skill-installer.md](skill-installer.md) | How to install and uninstall packages over the bus |
| [bus-events.md](bus-events.md) | The messages that the service sends and handles |
| [performance-metrics.md](performance-metrics.md) | How to turn on the latency histograms |
| [testing.md](testing.md) | How to run the unit and end-to-end tests |
| [prerelease-quirks.md](prerelease-quirks.md) | What the stable release 2.1.1 does differently |

## Related packages

| Package | Role |
| :--- | :--- |
| [ovos-messagebus](https://github.com/OpenVoiceOS/ovos-messagebus) | The WebSocket broker that all services connect to |
| [ovos-bus-client](https://github.com/OpenVoiceOS/ovos-bus-client) | `MessageBusClient`, `Message` and `Session` |
| [ovos-workshop](https://github.com/OpenVoiceOS/ovos-workshop) | `OVOSSkill`, `FallbackSkill` and the skill loader. Start here to write a skill. |
| [ovos-plugin-manager](https://github.com/OpenVoiceOS/ovos-plugin-manager) | Plugin discovery. Start here to write a pipeline or transformer plugin. |
| [ovos-config](https://github.com/OpenVoiceOS/ovos-config) | The `Configuration` that reads `mycroft.conf` |
| [ovos-utils](https://github.com/OpenVoiceOS/ovos-utils) | Logging, process status, file watching and the metrics endpoint |
| [ovos-dinkum-listener](https://github.com/OpenVoiceOS/ovos-dinkum-listener) | Turns speech into utterance messages |
| [ovos-audio](https://github.com/OpenVoiceOS/ovos-audio) | Speaks the answers and plays `mycroft.audio.play_sound` |
