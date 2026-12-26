# Differences from ovos-core 2.1.1
<!-- agent-hint
covers: what the stable release ovos-core 2.1.1 does differently from the code that these pages describe
source: ovos_core/ at the git tag 2.1.1 and at the branch dev
generated: no
verify: python3 docs/check_examples.py
see: index.md
-->

The other pages describe the prereleases. This page lists what the stable release `ovos-core` 2.1.1 does differently. Read it before you use the stable release. `CHANGELOG.md` lists each change by version.

| Topic | `ovos-core` 2.1.1 |
| :--- | :--- |
| Utterance topic | Handles `recognizer_loop:utterance` |
| Command flags | The `ovos-core` command ignores the `--disable-*` flags. `python -m ovos_core` takes them. |
| Connectivity gate | Always on. There is no `skills.use_deferred_loading`. |
| Parallel loading | None. There is no `skills.parallel_load_workers`. |
| After an install or uninstall | The skill manager does not react. The scan finds a fresh skill. A removed skill stays loaded until a restart. |
| `skillmanager.rescan` | Not handled |
| Installer failure replies | No `detail` field |
| Match time limit | None. There is no `intents.match_timeout`. |
| Handler lifecycle | No `ovos.intent.matched` and no `ovos.intent.handler.*` messages |
| Intent manifest | No `ovos.intent.list` and `ovos.intent.describe` |
| Stop | Sends `stop:global` and `stop:skill` |
| Fallback poll time | 0.5 seconds, with no setting |
| Typed slots | No stage |
| Metrics | None |
| Data upload | No `pipeline` and `core_version` fields |

---
[← Testing](testing.md) · [Home](index.md)
