# Bus messages
<!-- agent-hint
covers: each bus message that the code of ovos-core sends or handles
source: ovos_core/**/*.py
generated: no
verify: python3 docs/check_examples.py
see: performance-metrics.md
-->

This page lists the messages of `ovos-core`. "In" means that the service handles the message. "Out" means that it sends it.

`ovos-bus-client` translates some spec topics to older names, and back. For example, `ovos.intent.unmatched` also reaches a listener of `complete_intent_failure`. The [process status](architecture.md#process-status) requests are on the architecture page.

## Utterance lifecycle

| Message | Way | Meaning |
| :--- | :--- | :--- |
| `ovos.utterance.handle` | in | An utterance to handle |
| `ovos.utterance.cancelled` | out | A transformer cancelled the utterance |
| `ovos.utterance.handled` | out, in | The end of the utterance |
| `ovos.intent.matched` | out, in | `skill_id`, `intent_name`, `lang`, `utterance`, `slots`, `pipeline_id` |
| `ovos.intent.unmatched` | out | No matcher matched |
| `ovos.intent.handler.start` | out, in | The match is sent to the skill |
| `<skill_id>:<intent_name>` | out | The match message. It starts the intent handler of the skill. See [intent-service](intent-service.md#dispatch). |
| `ovos.intent.handler.complete` | out | The handler ended |
| `ovos.intent.handler.error` | out | The handler raised or took too long |
| `mycroft.skill.handler.start` | out | The converse, fallback or stop plugin reports the start of a handler |
| `mycroft.skill.handler.complete` | in, out | A skill, or the converse, fallback or stop plugin, reports the end of a handler |
| `mycroft.skill.handler.error` | in, out | The same, for an error of a handler |
| `<skill_id>.activate` | out | The skill became active |
| `mycroft.audio.play_sound` | out | A sound for the audio service |

## Intent service

| Message | Way | Meaning |
| :--- | :--- | :--- |
| `intent.service.intent.get` | in | Ask which intent matches |
| `intent.service.intent.reply` | out | The answer |
| `intent.service.pipelines.reload` | in, out | Load the pipeline plugins. See [pipeline](pipeline.md#loading). |
| `intent.service.skills.activate` | in | A skill asks to be active |
| `intent.service.skills.activated` | out | The request was allowed |
| `intent.service.skills.deactivate` | in | A skill asks to leave |
| `intent.service.skills.deactivated` | out | The skill left |
| `intent.service.active_skills.get` | in | Ask for the converse candidates |
| `intent.service.active_skills.reply` | out | The answer |
| `add_context` | in | Add an intent context entry |
| `remove_context` | in | Remove one entry |
| `clear_context` | in | Remove all entries |
| `mycroft.intents.is_ready` | out | The skill manager asks for an intent service in another process |

## Intent manifest

| Message | Way | Meaning |
| :--- | :--- | :--- |
| `ovos.intent.register.keyword` | in | A keyword intent of a skill |
| `ovos.intent.register.template` | in | A template intent of a skill |
| `ovos.intent.deregister` | in | Remove an intent |
| `ovos.intent.enable` | in | Enable an intent |
| `ovos.intent.disable` | in | Disable an intent |
| `ovos.skill.deregister` | in | Remove a skill |
| `ovos.skill.loaded` | in | A skill and its capabilities |
| `ovos.intent.list` | in | Optional `skill_id`, `lang`, `session_id` |
| `ovos.intent.list.response` | out | `ok`, `intents` |
| `ovos.intent.describe` | in | `skill_id`, and optional `intent_name`, `lang`, `method`, `session_id` |
| `ovos.intent.describe.response` | out | `ok`, `definitions` or `error` |
| `ovos.skills.list` | in | Optional `session_id` |
| `ovos.skills.list.response` | out | `ok`, `skills` |

## Converse

| Message | Way | Meaning |
| :--- | :--- | :--- |
| `converse:skill` | out, in | The converse match, handled by the converse plugin |
| `ovos.converse.ping` | out | Ask all candidates |
| `<skill_id>.converse.ping` | out | Ask one candidate |
| `ovos.converse.pong` | in | An answer |
| `skill.converse.pong` | in | An answer on the older topic |
| `<skill_id>.converse.request` | out | Give the utterance to the skill |
| `skill.converse.response` | in | The skill ended converse |
| `<skill_id>.converse.get_response` | out | Give the utterance to a `get_response` call |
| `skill.converse.get_response.enable` | in | Start the window |
| `skill.converse.get_response.disable` | in | End the window |
| `ovos.converse.active.list` | in | Ask for the candidates of the session |
| `ovos.converse.active.list.response` | out | `converse_handlers` with `skill_id` and `activated_at` |

## Fallback

| Message | Way | Meaning |
| :--- | :--- | :--- |
| `ovos.skills.fallback.register` | in | `skill_id`, `priority` |
| `ovos.skills.fallback.deregister` | in | `skill_id` |
| `ovos.skills.fallback.ping` | out | Ask which skills can handle the utterance |
| `ovos.skills.fallback.pong` | in | `skill_id`, `can_handle` |
| `ovos.skills.fallback.<skill_id>.request` | out | The fallback dispatch |
| `ovos.skills.fallback.<skill_id>.start` | in | The skill started |
| `ovos.skills.fallback.<skill_id>.response` | in | The skill ended |

## Stop

| Message | Way | Meaning |
| :--- | :--- | :--- |
| `ovos.stop.ping` | out | Ask which skills can stop |
| `<skill_id>.stop.ping` | out | The same, to one skill |
| `ovos.stop.pong` | in | `skill_id`, `can_handle` |
| `ovos.audio.stop` | out | Stop the speech before a targeted stop |
| `<skill_id>:stop` | out | Targeted stop |
| `<skill_id>.stop.response` | in | The result of the stop |
| `mycroft.skills.abort_question` | out | End a `get_response` call of the stopped skill |
| `ovos.skills.converse.force_timeout` | out | End converse of the stopped skill |
| `<pipeline_id>:global_stop` | out, in | Global stop, handled by the stop plugin |
| `ovos.stop` | out | Stop everything |
| `stop:global` | out, in | Older global stop topic |
| `stop:skill` | out, in | Older targeted stop topic |
| `mycroft.stop` | out | Older stop broadcast |
| `<skill_id>.stop` | out | Older stop of one skill |
| `stop.openvoiceos.activate` | out | Older activation of the stop skill |

## Skill manager

| Message | Way | Meaning |
| :--- | :--- | :--- |
| `skillmanager.list` | in | Ask for the loaded skills |
| `mycroft.skills.list` | out | The answer |
| `skillmanager.deactivate` | in | Shut down a skill |
| `skillmanager.deactivate.response` | out | The answer |
| `skillmanager.keep` | in | Shut down all skills but one |
| `skillmanager.activate` | in | Load a deactivated skill |
| `skillmanager.activate.response` | out | The answer |
| `skillmanager.rescan` | in | Scan for skills |
| `skillmanager.rescan.response` | out | `loaded` |
| `mycroft.skill.loaded` | out | A skill loaded |
| `mycroft.skills.train` | out | Train the intent engines |
| `mycroft.skills.initialized` | out | The first load ended |
| `mycroft.skills.error` | out | `internet_loaded`, `network_loaded` |
| `ovos.skills.settings_changed` | out | `skill_id` |
| `ovos.PHAL.internet_check` | out | Ask for the network state |
| `mycroft.network.connected` | in, out | The network is up |
| `mycroft.internet.connected` | in, out | The internet is up |
| `mycroft.gui.available` | in | A GUI is connected |
| `mycroft.network.disconnected` | in | The network is down |
| `mycroft.internet.disconnected` | in | The internet is down |
| `mycroft.gui.unavailable` | in | No GUI is connected |

The connectivity messages apply only with `skills.use_deferred_loading`.

## Installer

| Message | Way | Meaning |
| :--- | :--- | :--- |
| `ovos.skills.install` | in | Install a skill |
| `ovos.skills.install.complete` | out, in | Success |
| `ovos.skills.install.failed` | out | Failure |
| `ovos.skills.uninstall` | in | Uninstall a skill |
| `ovos.skills.uninstall.complete` | out, in | Success |
| `ovos.skills.uninstall.failed` | out | Failure |
| `ovos.pip.install` | in | Install packages |
| `ovos.pip.install.complete` | out, in | Success |
| `ovos.pip.install.failed` | out | Failure |
| `ovos.pip.uninstall` | in | Uninstall packages |
| `ovos.pip.uninstall.complete` | out, in | Success |
| `ovos.pip.uninstall.failed` | out | Failure |

---
[← Skill installer](skill-installer.md) · [Home](index.md) · [Next →](performance-metrics.md)
