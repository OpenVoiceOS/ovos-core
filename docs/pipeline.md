# Intent pipeline
<!-- agent-hint
covers: how to set the order of the matchers, which matchers ovos-core ships, and the old matcher names
source: ovos_core/intent_services/service.py, pyproject.toml ([project.entry-points."opm.pipeline"])
generated: no
verify: python3 docs/check_examples.py
see: converse-fallback.md
-->

The pipeline is an ordered list of matcher IDs. The intent service calls them in order until one matches.

## Example

```json
{
  "intents": {
    "pipeline": [
      "ovos-stop-pipeline-plugin-high",
      "ovos-converse-pipeline-plugin",
      "ovos-padatious-pipeline-plugin-high",
      "ovos-adapt-pipeline-plugin-high",
      "ovos-fallback-pipeline-plugin-high",
      "ovos-stop-pipeline-plugin-medium",
      "ovos-adapt-pipeline-plugin-medium",
      "ovos-fallback-pipeline-plugin-medium",
      "ovos-fallback-pipeline-plugin-low"
    ]
  }
}
```

## Steps

1. Install the plugins. `ovos-core[plugins]` installs the common ones.
2. Set `intents.pipeline` in `mycroft.conf`. The `mycroft.conf` of `ovos-config` holds a default list.
3. Restart `ovos-core`.

A session can carry its own `pipeline`, so each client of a server can have a different order.

## Matcher IDs

A matcher ID is a plugin ID. A plugin with confidence levels adds `-high`, `-medium` or `-low` to its ID. Such a plugin without a suffix tries the three levels in turn.

The service skips a matcher ID that no installed plugin gives. The log names the ID in a warning on each utterance.

## Plugins of this repository

| Plugin ID | Class | Levels |
| :--- | :--- | :--- |
| `ovos-converse-pipeline-plugin` | `ConverseService` | none |
| `ovos-fallback-pipeline-plugin` | `FallbackService` | high, medium, low |
| `ovos-stop-pipeline-plugin` | `StopService` | high, medium, low |

Other matchers come from other packages. The `ovos-persona` package gives the persona matchers. See the [persona pipeline](https://openvoiceos.github.io/beta-technical-manual/persona-pipeline/) page of the manual.

## Loading

The intent service loads each installed `opm.pipeline` plugin, also the ones that are not in the pipeline. Each plugin gets the block `intents.<plugin id>` as its configuration.

| To stop | Use |
| :--- | :--- |
| A plugin for all sessions | `intents.blacklisted_pipelines`, with plugin IDs. The service does not load the plugin. |
| A plugin for one session | `session.blacklisted_pipelines`. An entry blocks all levels of the plugin. |

The service sends `intent.service.pipelines.reload` to itself at startup. Do not send it to a running assistant. The service then creates fresh plugin instances that do not have the intents of the skills, and the old instances stay on the bus. Restart `ovos-core` to change the plugins.

## Old matcher names

The service accepts these short names and translates them.

| Old name | Matcher ID |
| :--- | :--- |
| `converse` | `ovos-converse-pipeline-plugin` |
| `common_qa` | `ovos-common-query-pipeline-plugin` |
| `fallback_high` | `ovos-fallback-pipeline-plugin-high` |
| `fallback_medium` | `ovos-fallback-pipeline-plugin-medium` |
| `fallback_low` | `ovos-fallback-pipeline-plugin-low` |
| `stop_high` | `ovos-stop-pipeline-plugin-high` |
| `stop_medium` | `ovos-stop-pipeline-plugin-medium` |
| `stop_low` | `ovos-stop-pipeline-plugin-low` |
| `adapt_high` | `ovos-adapt-pipeline-plugin-high` |
| `adapt_medium` | `ovos-adapt-pipeline-plugin-medium` |
| `adapt_low` | `ovos-adapt-pipeline-plugin-low` |
| `padacioso_high` | `ovos-padacioso-pipeline-plugin-high` |
| `padacioso_medium` | `ovos-padacioso-pipeline-plugin-medium` |
| `padacioso_low` | `ovos-padacioso-pipeline-plugin-low` |
| `padatious_high` | `ovos-padatious-pipeline-plugin-high` |
| `padatious_medium` | `ovos-padatious-pipeline-plugin-medium` |
| `padatious_low` | `ovos-padatious-pipeline-plugin-low` |
| `ocp_high` | `ovos-ocp-pipeline-plugin-high` |
| `ocp_medium` | `ovos-ocp-pipeline-plugin-medium` |
| `ocp_low` | `ovos-ocp-pipeline-plugin-low` |
| `ocp_legacy` | `ovos-ocp-pipeline-plugin-legacy` |

---
[← Intent service](intent-service.md) · [Home](index.md) · [Next →](transformers.md)
