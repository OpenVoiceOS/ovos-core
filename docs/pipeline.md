# Intent Pipeline
<!-- agent-hint
covers: how to configure the order of the intent matchers and which IDs exist
source: ovos_core/intent_services/service.py:_PIPELINE_MIGRATION_MAP
generated: no
verify: python3 docs/check_page.py docs/pipeline.md ovos-adapt ovos-ocp ovos-padacioso ovos_commonqa ovos-persona-pipeline-plugin ovos.persona.query ovos.common_play.search intent.service.adapt.manifest.get
see: transformers.md
-->

The pipeline is an ordered list of matchers. Each utterance is passed to matchers in sequence until one returns a match.

## Configuration

The pipeline is configured per-session. The default comes from `mycroft.conf`:

```json
{
  "intents": {
    "pipeline": [
      "stop_high",
      "converse",
      "ocp_high",
      "padatious_high",
      "adapt_high",
      "ocp_medium",
      "fallback_high",
      "stop_medium",
      "adapt_medium",
      "padatious_medium",
      "adapt_low",
      "common_qa",
      "fallback_medium",
      "fallback_low"
    ]
  }
}
```

Pipeline stages are also configurable per-`Session`, allowing HiveMind clients or individual users to have different pipelines.

## Plugin IDs and Stage Names

Pipeline plugins are loaded by `OVOSPipelineFactory` from the `opm.pipeline` entry point group. Each plugin ID maps to one or more stage names:

| Stage name(s) | Plugin ID | Matcher type |
|---|---|---|
| `converse` | `ovos-converse-pipeline-plugin` | `PipelinePlugin` |
| `common_qa` | `ovos-common-query-pipeline-plugin` | `PipelinePlugin` |
| `fallback_high/medium/low` | `ovos-fallback-pipeline-plugin` | `ConfidenceMatcherPipeline` |
| `stop_high/medium/low` | `ovos-stop-pipeline-plugin` | `ConfidenceMatcherPipeline` |
| `adapt_high/medium/low` | `ovos-adapt-pipeline-plugin` | `ConfidenceMatcherPipeline` |
| `padatious_high/medium/low` | `ovos-padatious-pipeline-plugin` | `ConfidenceMatcherPipeline` |
| `padacioso_high/medium/low` | `ovos-padacioso-pipeline-plugin` | `ConfidenceMatcherPipeline` |
| `ocp_high/medium/low/legacy` | `ovos-ocp-pipeline-plugin` | `ConfidenceMatcherPipeline` |

Plugins that implement `ConfidenceMatcherPipeline` expose `match_high`, `match_medium`, and `match_low` methods; the stage suffix selects which one is called.

## Plugin Resolution

`IntentService.get_pipeline_matcher(matcher_id)` resolves a stage name:

1. Apply legacy name migration map (e.g. `"converse"` → `"ovos-converse-pipeline-plugin"`)
2. Strip `-high`/`-medium`/`-low` suffix to get the plugin base ID
3. Look up the loaded plugin in `self.pipeline_plugins`
4. Return the appropriate method (`match`, `match_high`, `match_medium`, or `match_low`)

Unloaded or unknown plugins are skipped with a warning: they do not cause startup failures.

## Reloading

Send `intent.service.pipelines.reload` on the bus to replace every pipeline plugin without a restart. `IntentService` also runs these steps when it starts:

1. New utterances wait in a list. The utterance in progress ends first, and so does the answer that a pipeline plugin gives to it.
2. The configuration is read again, so changed settings apply.
3. Plugins that are blacklisted or not installed are stopped and removed.
4. For each installed plugin, a new instance loads and the old one is shut down. When the new instance does not load, the old one stays in service and the log has an error.
5. The new instances get every intent, vocabulary, entity, fallback skill, OCP keyword and lent persona that skills registered. Skills do nothing.
6. Each plugin that trains does so, one after the other. Then the utterances that waited run one after the other, each with its own session. A new utterance of the same session goes after them.

A reload request that arrives during a reload runs once after it, also when that reload fails.

### Time limits

Each limit is a key of `intents`, in seconds:

| Key | Default | Limits the time for | When it passes |
|---|---|---|---|
| `reload_drain_timeout` | `30` | the utterance in progress to end | The reload starts. That utterance goes on with the old instances while they shut down, so it can end without an answer. |
| `reload_replay_timeout` | `1` | one plugin to take one registration | The reload goes on, and the plugin finishes in the background. |
| `reload_train_timeout` | `120` | one plugin to train | The new instance stays in service untrained, with an error in the log. It can miss intents until it trains. |
| `reload_intake_timeout` | `180` | the whole reload, for the utterances that wait | They go on with the plugins that are loaded at that time, and new utterances no longer wait. |

The log names the plugin that passes a limit.

`reload_train_timeout` counts for each plugin, and `reload_intake_timeout` once for all of them. With two plugins that train slowly, utterances can go on before the second one is trained.

`reload_max_waiting` limits how many utterances wait, `32` by default. The user of one more utterance hears the error sound at once, as for an utterance that nothing understands, and the log has an error.

### What a reload loses

- The conversation memory of personas.
- The counters of the converse plugin for skills that activate themselves.
- What the OCP plugin knows about the player of a satellite. Until that player sends its next state, a "stop" from the satellite does not find it, and its music goes on.
- The training of a plugin that fails or does not end in time.
- The registrations of a named session, when more than 32 named sessions registered something after it. The `default` session has no such limit.

### Requests that are not utterances

Only utterances wait. For a moment the old and the new instance of a plugin are both on the bus, and both can answer a direct request, such as `ovos.persona.query`, `ovos.common_play.search` or `intent.service.adapt.manifest.get`. Before that, a direct request goes to the old instance.

A plugin removes its own bus handlers in `shutdown()`. An old instance that keeps them goes on answering direct requests after the reload.

## Built-in Pipeline Plugins (this repo)

`ovos-core` ships three pipeline plugins registered via its own `pyproject.toml`:

- `ovos-converse-pipeline-plugin` → `ConverseService` (see [`converse-fallback.md`](converse-fallback.md))
- `ovos-fallback-pipeline-plugin` → `FallbackService` (high/medium/low)
- `ovos-stop-pipeline-plugin` → `StopService` (high/medium/low)

All other pipeline plugins (`adapt`, `padatious`, `ocp`, etc.) come from separate packages.

---

## Cross-References

### Plugin framework
- **`OVOSPipelineFactory`**: `ovos_plugin_manager.pipeline.OVOSPipelineFactory` → [`ovos-plugin-manager/docs/plugin-types.md`](https://github.com/OpenVoiceOS/ovos-plugin-manager/blob/dev/docs/plugin-types.md). Scans the `opm.pipeline` entry point group and instantiates each plugin with a `bus` connection.
- **`ConfidenceMatcherPipeline`** / **`PipelinePlugin`**: base templates in `ovos_plugin_manager.templates.pipeline`. Writing a new pipeline plugin: [`ovos-plugin-manager/docs/writing-plugins.md`](https://github.com/OpenVoiceOS/ovos-plugin-manager/blob/dev/docs/writing-plugins.md).

### Per-session pipeline
- The pipeline list is stored on the **`Session`** object: `ovos_bus_client.session.Session.pipeline`. Each HiveMind client or remote session can have an independent pipeline. See [`ovos-bus-client/docs/session.md`](https://github.com/OpenVoiceOS/ovos-bus-client/blob/dev/docs/session.md).

### External pipeline plugins (separate packages)
| Plugin | Package | Notes |
|---|---|---|
| `ovos-adapt-pipeline-plugin` | `ovos-adapt` | Keyword/entity intent matching |
| `ovos-padatious-pipeline-plugin` | `ovos-padatious` | ML intent matching (Padatious) |
| `ovos-padacioso-pipeline-plugin` | `ovos-padacioso` | Regex+Padatious hybrid |
| `ovos-ocp-pipeline-plugin` | `ovos-ocp` | OCP media player pipeline |
| `ovos-common-query-pipeline-plugin` | `ovos-common-query-pipeline-plugin` | `@common_query()` handler routing; the import package is `ovos_commonqa` |
| `ovos-persona-pipeline-plugin` | `ovos-persona` | LLM persona / chatbot routing; see [`ovos-persona`](https://github.com/OpenVoiceOS/ovos-persona) |

### Converse & Fallback detail
→ [`converse-fallback.md`](converse-fallback.md)

---
[← Intent service](intent-service.md) · [Home](index.md) · [Next →](transformers.md)
