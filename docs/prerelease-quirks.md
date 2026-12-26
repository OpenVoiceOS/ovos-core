# Differences from ovos-core 2.1.1
<!-- agent-hint
covers: what the stable release ovos-core 2.1.1 does differently from the code that these pages describe
source: ovos_core/ at the git tag 2.1.1 and at the branch dev
generated: no
verify: grep -oE '`(skills|intents)\.[a-z_.]+`' docs/prerelease-quirks.md | tr -d '`' | sed 's/.*\.//' | sort -u | while read k; do git grep -q "$k" HEAD:ovos_core && ! git grep -q "$k" 2.1.1:ovos_core || exit 1; done
see: index.md
-->

The other pages describe the prereleases. This page lists the main differences of the stable release `ovos-core` 2.1.1. Read it before you use the stable release. `CHANGELOG.md` lists each change by version.

| Topic | `ovos-core` 2.1.1 |
| :--- | :--- |
| Utterance topic | Handles `recognizer_loop:utterance` |
| Command flags | The `ovos-core` command ignores the `--disable-*` flags. `python -m ovos_core` takes them. |
| Connectivity gate | Always on. There is no `skills.use_deferred_loading`. |
| Parallel loading | None. There is no `skills.parallel_load_workers`. |
| After an install or uninstall | The skill manager does not react. The scan finds a fresh skill. A removed skill stays loaded until a restart. |
| `ovos.skills.uninstall` | Not implemented. When `allow_pip` is true, it replies `ovos.skills.uninstall.failed` with the error `not implemented`. `ovos.pip.uninstall` works. |
| No match | Sends `complete_intent_failure`, not `ovos.intent.unmatched` |
| Plugin blacklist | None. There is no `intents.blacklisted_pipelines`. |
| Intent query | No `exclude_pipeline` field |
| Wait for the intent service | No limit. There is no `skills.intent_service_timeout`. |
| `skillmanager.rescan` | Not handled |
| Installer failure replies | No reply when the pip command fails. A failed install plays the error sound, and a failed uninstall does not. The other `.failed` replies have no `detail` field. |
| Match time limit | None. There is no `intents.match_timeout`. |
| Handler lifecycle | No `ovos.intent.matched` and no `ovos.intent.handler.*` messages |
| Intent manifest | No `ovos.intent.list` and `ovos.intent.describe` |
| Stop | Sends only the older topics: `stop:global` and `mycroft.stop`, or `stop:skill` and `<skill_id>.stop`. There is no `ovos.stop`, `ovos.stop.ping` or `<skill_id>:stop`. |
| Fallback poll time | 0.5 seconds, with no setting |
| Typed slots | No stage |
| Transformer order | The plugin with the highest `priority` runs first. There is no `order` list. |
| Upgrade on install | None. There is no `skills.installer.upgrade`. |
| Installer address | The installer ignores `service_name` and handles each `ovos.pip.*` request. |
| Install from GitHub | The service tests only that the `url` starts with `https://github.com/`. It does not ask the GitHub API. |
| Converse | Sends only `<skill_id>.converse.ping`. There is no `ovos.converse.ping` and no `ovos.converse.active.list`. |
| Cancelled utterance | The other transformers of the stage still run. |
| Training after a load | The skill manager waits up to 60 seconds for `mycroft.skills.trained`. |
| Rejected matches | The service ignores a match only for the skill and intent blacklists of the session. There is no check of required slots or context gates. |
| Metrics | None |
| Data upload | No `pipeline` and `core_version` fields |

---
[← Testing](testing.md) · [Home](index.md)
