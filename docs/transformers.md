# Transformers
<!-- agent-hint
covers: the four transformer stages of the intent service and how to enable their plugins
source: ovos_core/transformers.py, ovos_core/intent_services/service.py
generated: no
verify: python3 docs/check_examples.py
see: converse-fallback.md
-->

A transformer plugin changes an utterance, its metadata or its match. This page tells you when each stage runs and how to enable a plugin.

## Example

```json
{
  "utterance_transformers": {
    "ovos-utterance-normalizer": {},
    "my-transformer": {"active": false}
  }
}
```

## Steps

1. Install the plugin. `ovos-core[plugins]` installs a set of them.
2. Name the plugin in the section of its stage, or in the `order` list of that section. No other plugin loads. `"active": false` turns a plugin off.
3. Restart `ovos-core`.

## Stages

| Stage | Class | Section | Entry point group | Runs |
| :--- | :--- | :--- | :--- | :--- |
| Utterance | `UtteranceTransformersService` | `utterance_transformers` | `opm.transformer.text` | First. Changes the list of utterances and the context. |
| Metadata | `MetadataTransformersService` | `metadata_transformers` | `opm.transformer.metadata` | Second. Changes the context. |
| Typed slots | `TypedSlotsTransformersService` | `typed_slots_transformers` | `opm.transformer.typed_slots` | Before the first matcher. Reads numbers, dates and other typed values. |
| Intent | `IntentTransformersService` | `intent_transformers` | `opm.transformer.intent` | After a match. Changes the match data. |

## Order

In a stage, the plugin with the lowest `priority` runs first. A list `"order"` in the section sets the order instead. Then a plugin that is not in the list does not run.

The typed slots stage runs one plugin only: the first one in that order.

## Rules

- A transformer cancels an utterance with `canceled: true` and a `cancel_reason` in the context. The stage stops.
- An intent transformer cannot change the `skill_id` or the `match_type` of a match.
- When an utterance transformer changes the text, the service removes the `typed_slots` that the sender gave.
- The service drops the slot types that `ovos-spec-tools` does not know from the typed slots map, and drops a malformed map.

---
[← Pipeline](pipeline.md) · [Home](index.md) · [Next →](converse-fallback.md)
