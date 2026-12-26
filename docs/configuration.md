# Configuration
<!-- agent-hint
covers: each configuration key and environment variable that ovos-core reads, with the default in the code
source: ovos_core/**/*.py
generated: no
verify: python3 docs/check_examples.py
see: pipeline.md
-->

This page lists the keys of `mycroft.conf` that the code of `ovos-core` reads. The default column gives the value that the code uses when the key is absent. The `mycroft.conf` of `ovos-config` can set another value.

## Example

```json
{
  "skills": {
    "blacklisted_skills": ["ovos-skill-hello-world.openvoiceos"],
    "fallbacks": {"stage_poll_timeouts": {"low": 5.0}}
  },
  "intents": {"multilingual_matching": true}
}
```

`ovos-core` does not handle the `configuration.patch` bus messages ([#1132](https://github.com/OpenVoiceOS/ovos-core/issues/1132)). Change a configuration file instead.

## Language and logs

| Key | Default | Effect |
| :--- | :--- | :--- |
| `lang` | `en-US` in `ovos-config` | The main language of the assistant |
| `secondary_langs` | `[]` in `ovos-config` | Other enabled languages |
| `log_level` | `INFO` | Log level of the process |
| `logs` | `{}` | Options of the logger |

## Intent service

| Key | Default | Effect |
| :--- | :--- | :--- |
| `intents.pipeline` | from `ovos-config` | Matcher IDs in the order of the [pipeline](pipeline.md) |
| `intents.blacklisted_pipelines` | `[]` | Plugin IDs that the service does not load |
| `intents.blacklisted_intents` | `[]` | Intents that a session cannot match, when the session gives no list of its own. A `blacklisted_intents` list in the session that is not empty replaces this one. `ovos-bus-client` reads this key. |
| `intents.multilingual_matching` | unset | When true, each matcher also tries the other enabled languages |
| `intents.match_timeout` | `10` | Seconds that one match call can take |
| `intents.<plugin id>.match_timeout` | `intents.match_timeout` | The same, for one plugin |
| `intents.match_workers` | `4` | Threads in the match pool of each plugin |
| `intents.<plugin id>.match_workers` | `intents.match_workers` | The same, for one plugin |
| `intents.handler_timeout` | `300` | Seconds that a skill handler can take before the service reports an error. `0` or less removes the limit. |

A match call that does not end in time counts as no match. A slow start can make the converse plugin miss its time limit ([#1027](https://github.com/OpenVoiceOS/ovos-core/issues/1027)).

The block `intents.<plugin id>` is also the configuration that the plugin receives. For the converse, fallback and stop plugins, a block that is not empty replaces the whole `skills.converse`, `skills.fallbacks` or `skills.stop` block. This applies to a block that holds only `match_timeout`. Put the other keys of the plugin in the same block.

## Skill manager

| Key | Default | Effect |
| :--- | :--- | :--- |
| `skills.blacklisted_skills` | `[]` | Skill IDs that the service does not load |
| `skills.use_deferred_loading` | `false` | When true, skills [wait for network or internet](skill-manager.md#connectivity-gate) |
| `skills.parallel_load_workers` | `1` | Skills that load at the same time |
| `skills.intent_service_timeout` | `300` | Seconds that the skill manager waits for the intent service |
| `websocket.shared_connection` | `true` | When false, each skill gets its own bus connection |

## Converse

| Key | Default | Effect |
| :--- | :--- | :--- |
| `skills.converse.timeout` | `300` | Seconds that a skill stays a converse candidate |
| `skills.converse.skill_timeouts` | `{}` | The same, for one skill ID |
| `skills.converse.response_timeout` | `300` | Seconds that a `get_response` call keeps the utterances. `ovos-bus-client` reads this key. |
| `skills.converse.cross_activation` | unset | When true, a skill can activate or deactivate another skill. The `mycroft.conf` of `ovos-config` sets `true`. |
| `skills.converse.converse_mode` | `accept_all` | `accept_all`, `whitelist` or `blacklist`: which skills can converse |
| `skills.converse.converse_activation` | `accept_all` | `accept_all`, `priority`, `whitelist` or `blacklist`: which skills can be activated |
| `skills.converse.converse_whitelist` | `[]` | Skill IDs for the two `whitelist` modes |
| `skills.converse.converse_blacklist` | `[]` | Skill IDs for the two `blacklist` modes |
| `skills.converse.converse_priorities` | `{}` | Priority for each skill ID in the `priority` mode, 50 by default. A skill cannot be activated while a candidate has a higher number. |
| `skills.converse.max_activations` | `-1` | Activation requests in a row. `-1`: no limit. `0`: none. `N`: `N+1`, until the skill is deactivated. |
| `skills.converse.skill_activations` | `{}` | The same, for one skill ID |

## Fallback and stop

| Key | Default | Effect |
| :--- | :--- | :--- |
| `skills.fallbacks.fallback_priorities` | `{}` | Priority for each skill ID, in place of the priority of the skill |
| `skills.fallbacks.fallback_mode` | `accept_all` | `accept_all`, `whitelist` or `blacklist` |
| `skills.fallbacks.fallback_whitelist` | `[]` | Skill IDs for the `whitelist` mode |
| `skills.fallbacks.fallback_blacklist` | `[]` | Skill IDs for the `blacklist` mode |
| `skills.fallbacks.poll_timeout` | `0.5` | Seconds that a fallback stage waits for the answers of the skills |
| `skills.fallbacks.stage_poll_timeouts` | `{}` | The same, with the keys `high`, `medium` and `low` |
| `skills.stop.min_conf` | `0.5` | Lowest score for a fuzzy stop match |

## Skill installer

| Key | Default | Effect |
| :--- | :--- | :--- |
| `skills.installer.allow_pip` | unset | Must be true. Otherwise the installer refuses each request. |
| `skills.installer.constraints` | the stable list of `ovos-releases` | URL or path of the pip constraints file |
| `skills.installer.allow_alphas` | `false` | Adds `--pre` to the install command |
| `skills.installer.upgrade` | `false` | Adds `--upgrade` to the install command |
| `skills.installer.break_system_packages` | `false` | Adds `--break-system-packages` |
| `skills.installer.sounds.pip_error` | `snd/error.mp3` | Sound after a failure |
| `skills.installer.sounds.pip_success` | `snd/acknowledge.mp3` | Sound after a success |

## Sounds, context and data upload

| Key | Default | Effect |
| :--- | :--- | :--- |
| `sounds.error` | `snd/error.mp3` | Sound when nothing matches, or when a fallback handler fails |
| `sounds.cancel` | `snd/cancel.mp3` | Sound when a transformer cancels the utterance |
| `context.timeout` | `2` | Minutes that an `add_context` entry stays. `0`: no limit. |
| `session.ttl` | `-1` | Seconds before the default session resets. `-1`: never. `ovos-bus-client` reads this key. |
| `open_data.intent_urls` | `[]` | URLs that receive each matched utterance. See [intent-service.md](intent-service.md#data-upload). |
| `open_data.user_agent` | `ovos-metrics` | `User-Agent` of the upload |

## Transformers

| Key | Effect |
| :--- | :--- |
| `utterance_transformers` | Utterance transformer plugins and their settings |
| `metadata_transformers` | Metadata transformer plugins and their settings |
| `typed_slots_transformers` | Typed slots plugins and their settings |
| `intent_transformers` | Intent transformer plugins and their settings |

In each of these sections, a list `order` names the plugins that run, in order. See [transformers.md](transformers.md#order).

## Environment variables

| Variable | Default | Effect |
| :--- | :--- | :--- |
| `OVOS_METRICS_ENABLED` | off | Turns on the [metrics endpoint](performance-metrics.md) |
| `OVOS_METRICS_HOST` | `127.0.0.1` | Address of the endpoint |
| `OVOS_METRICS_PORT` | `9474` | Port of the endpoint |

---
[← Architecture](architecture.md) · [Home](index.md) · [Next →](skill-manager.md)
