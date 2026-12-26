# Architecture
<!-- agent-hint
covers: which components run in the ovos-core process, how they start and how they stop
source: ovos_core/__main__.py, ovos_core/skill_manager.py, ovos_core/intent_services/service.py
generated: no
verify: python3 docs/check_examples.py
see: skill-manager.md
-->

This page shows the parts of the `ovos-core` process and the order in which they start and stop.

## Components

```mermaid
flowchart TD
    BUS([ovos-messagebus]) --- CORE[ovos-core]
    CORE --- SM[SkillManager]
    CORE --- IS[IntentService]
    CORE --- SI[SkillsStore]
    CORE --- ES[EventScheduler]
    IS --- TR[transformer services]
    IS --- PL[pipeline plugins]
    IS --- DI[IntentDispatcher]
    IS --- MA[IntentManifest]
```

| Component | File | Job |
| :--- | :--- | :--- |
| `SkillManager` | `ovos_core/skill_manager.py` | Loads and unloads the skill plugins |
| `IntentService` | `ovos_core/intent_services/service.py` | Runs each utterance through the pipeline |
| `IntentDispatcher` | `ovos_core/intent_services/dispatcher.py` | Sends the match to the skill and reports how the handler ended |
| `IntentManifest` | `ovos_core/intent_services/manifest.py` | Keeps the intents that skills registered |
| `SkillsStore` | `ovos_core/skill_installer.py` | Installs and uninstalls Python packages on request |
| `EventScheduler` | `ovos-bus-client` | Sends bus messages at a set time |

The converse, fallback and stop matchers are pipeline plugins of this repository.

## Startup

1. The process reads `log_level` and `logs` from the configuration.
2. When `OVOS_METRICS_ENABLED` is on, the process starts the [metrics endpoint](performance-metrics.md).
3. It connects to the messagebus and waits for the connection.
4. `SkillManager` creates the installer, the event scheduler, the intent service, the skill API connection and the settings watcher. A [flag](install-and-run.md#flags-of-ovos-core) can stop each one.
5. `IntentService` loads the transformers. Then it loads the pipeline plugins and reports ready.
6. The skill manager thread waits for the intent service. It reads the state directly when the intent service is in the same process. Otherwise it sends `mycroft.intents.is_ready`.
7. It loads the skills, sends `mycroft.skills.initialized` and reports ready.
8. Every 30 seconds, it looks for skills that are not loaded.

When the intent service is not ready after `skills.intent_service_timeout` seconds, the skill manager thread stops with a `RuntimeError`. The process stays up and loads no skill.

## Shutdown

On an exit signal, the process shuts down the skills, then the intent service, the installer, the event scheduler and the settings watcher. Then it stops the metrics endpoint and closes the bus connection.

## Process status

| Request | Answer |
| :--- | :--- |
| `mycroft.skills.is_alive`, `mycroft.skills.is_ready`, `mycroft.skills.all_loaded` | The state of the skill manager, as `{"status": bool}` |
| `mycroft.intents.is_alive`, `mycroft.intents.is_ready`, `mycroft.intents.all_loaded` | The state of the intent service, as `{"status": bool}` |

---
[← Install and run](install-and-run.md) · [Home](index.md) · [Next →](configuration.md)
