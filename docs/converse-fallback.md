# Converse, fallback and stop
<!-- agent-hint
covers: how the converse, fallback and stop pipeline plugins pick a skill, and the stop languages
source: ovos_core/intent_services/converse_service.py, fallback_service.py, stop_service.py, stop_service_legacy.py, locale/
generated: no
verify: python3 docs/check_examples.py
see: skill-installer.md
-->

`ovos-core` ships three pipeline plugins. This page tells you which skill each one picks. Each plugin asks the skills with a ping and ignores an answer that has the `utterance_id` of another utterance.

## Converse

`ovos-converse-pipeline-plugin` lets a skill that was in use take the next utterance. The candidates are the skills in `session.converse_handlers`. A skill enters this list with each dispatch to it.

1. The plugin removes each candidate that is older than `skills.converse.timeout`. The holder of a `get_response` window stays.
2. When a candidate holds a `get_response` window, the match goes to `<skill_id>.converse.get_response`.
3. Otherwise it sends one `ovos.converse.ping`, and also `<skill_id>.converse.ping` to each candidate. It waits up to 0.5 seconds for the pongs.
4. It takes the most recent candidate that answers true, that the session does not blacklist and that `converse_mode` allows.
5. The dispatch sends `<skill_id>.converse.request`. The skill answers with `skill.converse.response` in 300 seconds or less.

A skill asks to become a candidate with `intent.service.skills.activate`, and to leave with `intent.service.skills.deactivate`. The [configuration](configuration.md#converse) keys decide which requests are allowed.

The `get_response` window starts with `skill.converse.get_response.enable` and lasts `skills.converse.response_timeout` seconds.

## Fallback

`ovos-fallback-pipeline-plugin` offers an utterance to the skills that registered as fallbacks. A skill registers with `ovos.skills.fallback.register`, with a priority. A lower number goes first. The default is 101. A registration with a named session applies to that session only.

| Matcher | Priority |
| :--- | :--- |
| `ovos-fallback-pipeline-plugin-high` | 1 to 5 |
| `ovos-fallback-pipeline-plugin-medium` | 6 to 90 |
| `ovos-fallback-pipeline-plugin-low` | 91 to 101 |

A skill with a priority outside these ranges is never picked.

1. The matcher sends `ovos.skills.fallback.ping` and waits for `ovos.skills.fallback.pong`. It waits until each registered skill of its range answers, or for the poll time.
2. It picks the skill with the lowest priority number that can handle the utterance, and that the session and `fallback_mode` allow.
3. The dispatch sends `ovos.skills.fallback.<skill_id>.request`.
4. A response with an `error` field gives the `sounds.error` sound and a handler error. A response without it ends the dispatch with success, also when `result` is false.

The default poll time is 0.5 seconds. A skill with a slow model needs a longer time for its stage:

```json
{"skills": {"fallbacks": {"stage_poll_timeouts": {"low": 5.0}}}}
```

A value that is not a positive finite number is ignored, with one warning.

## Stop

`ovos-stop-pipeline-plugin` reads the stop phrases of the language from two files: `stop.voc` (for example "stop") and `global_stop.voc` (for example "stop all").

| Matcher | Utterance |
| :--- | :--- |
| `ovos-stop-pipeline-plugin-high` | Is exactly a phrase of one of the files. Diacritics and punctuation do not count. |
| `ovos-stop-pipeline-plugin-medium` | Contains a phrase of one of the files, then scores as the low stage does |
| `ovos-stop-pipeline-plugin-low` | Is close to a phrase of `stop.voc`: the score is `skills.stop.min_conf` or more. An active skill adds 0.1. |

A match is one of two kinds:

- A global stop: the utterance has global stop phrases, or no skill is active. The service sends `<pipeline_id>:global_stop`, and the plugin then sends `ovos.stop`.
- A targeted stop: the service sends `<skill_id>:stop` to one skill. The plugin first sends `ovos.stop.ping` and waits up to 0.5 seconds. It picks the holder of the `get_response` window, then the most recent skill, among the ones that answer that they can stop. When none answers that, it picks among all active skills.

For a targeted stop, the plugin sends `ovos.audio.stop` before the dispatch, so that the audio service does not drop what the skill says after it. A session can block the global stop, or one skill's stop, with `blacklisted_intents`.

For listeners of the older topics, the plugin also sends `stop:global` or `stop:skill`, and `mycroft.stop` or `<skill_id>.stop` reach the skill.

Two limits apply. Some phrases of `global_stop.voc` are part of everyday requests ([#1092](https://github.com/OpenVoiceOS/ovos-core/issues/1092)). With `OVOS_BUS_EMIT_LEGACY=0` in the `ovos-core` process, `stop()` of a skill can run two times ([#1098](https://github.com/OpenVoiceOS/ovos-core/issues/1098)).

## Stop languages

A tag with no directory uses the nearest language directory, when one is close enough.

| Language | Directory | stop | global stop |
| :--- | :--- | :--- | :--- |
| pt-PT | `pt-pt` | yes | yes |
| pt-BR | `pt-br` | yes | yes |
| es-CO | nearest: `es-es` | yes | yes |
| fr-FR | `fr-fr` | yes | yes |
| it-IT | `it-it` | yes | yes |
| de-DE | `de-de` | yes | yes |
| nl-NL | `nl-nl` | yes | yes |
| da-DK | `da-dk` | yes | yes |
| kab | `kab` | yes | yes |
| hi-IN | not supported | no | no |
| bn-IN | not supported | no | no |
| mwr | not supported | no | no |
| ca-ES | `ca-es` | yes | yes |
| en-US | `en-us` | yes | yes |
| es-ES | `es-es` | yes | yes |
| eu-ES | `eu-ES` | yes | yes |
| fa-IR | `fa-ir` | yes | yes |
| gl-ES | `gl-es` | yes | yes |
| kab-DZ | `kab-DZ` | no | yes |
| nl-BE | `nl-be` | yes | no |
| pl-PL | `pl-pl` | yes | yes |
| uk-UA | `uk-ua` | yes | yes |

The files are in `ovos_core/intent_services/locale/`.

---
[← Transformers](transformers.md) · [Home](index.md) · [Next →](skill-installer.md)
