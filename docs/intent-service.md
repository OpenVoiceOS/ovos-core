# Intent service
<!-- agent-hint
covers: how IntentService turns an utterance into a match and a dispatch
source: ovos_core/intent_services/service.py, ovos_core/intent_services/dispatcher.py, ovos_core/intent_services/manifest.py
generated: no
verify: python3 docs/check_examples.py
see: pipeline.md
-->

`IntentService` takes each `ovos.utterance.handle` message and finds the skill that handles it. A listener that sends `recognizer_loop:utterance` reaches the same handler, because `ovos-bus-client` translates the old name.

## Example

```text
ovos.utterance.handle   data: {"utterances": ["what time is it"], "lang": "en-US"}
```

## Steps

1. The service gives the utterance a fresh `context.utterance_id`.
2. The utterance and metadata [transformers](transformers.md) run. A transformer can cancel the utterance. Then the service plays `sounds.cancel` and sends `ovos.utterance.cancelled` and `ovos.utterance.handled`.
3. It picks the language.
4. It merges the session of the message into the session of the round.
5. It drops the expired intent context entries, and the typed slots transformer runs.
6. It calls each matcher of the session pipeline, in order. The first match wins.
7. Without a match, it plays `sounds.error` and sends `ovos.intent.unmatched` and `ovos.utterance.handled`.

A message whose `context.session` is not an object is dropped, with one `ovos.utterance.handled`.

## Language

The service takes the first of these `context` values that is close to an enabled language: `stt_lang`, `request_lang`, `detected_lang`. It tests closeness with `closest_lang` of `ovos-spec-tools`. The result is the tag of the value, so `en-AU` stays `en-AU` when `en-US` is enabled. Without such a value, it takes `data.lang`, then `context.lang`, the session language and the configuration.

For this test, the enabled languages are `lang` and `secondary_langs`, or `context.valid_langs` when the message has it.

With `intents.multilingual_matching`, each matcher also tries `lang` and `secondary_langs` before the next matcher runs.

A transformer that translates the utterance does not change the language of the match ([#1151](https://github.com/OpenVoiceOS/ovos-core/issues/1151)). With `multilingual_matching`, the service also tries the language of the translated text, when it is `lang` or one of `secondary_langs`.

## Sessions

The `ovos-core` process stores the default session. It does not store a named session: the client sends the session back with each utterance.

## Rejected matches

The service ignores a match and continues when one of these is true:

- The match has no `match_type`.
- The session blacklists the skill or the intent.
- A required slot of the registered intent is missing, and the intent context cannot fill it.
- A context gate of the registered intent is not satisfied.

## Dispatch

For an accepted match, the service does these steps:

1. The intent transformers run.
2. It builds a message with the match type as the topic. The data holds the utterance payload, then the match data, `utterance` and `lang`. A field of the payload can thus look like a slot value ([#1134](https://github.com/OpenVoiceOS/ovos-core/issues/1134)).
3. It makes the skill active in the session and sends `<skill_id>.activate`. Converse and common query matches, and the targeted stop, do not do this.
4. It fills empty slots from the intent context, then counts down the context entries.
5. It sends `ovos.intent.matched`, then `ovos.intent.handler.start`, then the match message. `pipeline_id` in `ovos.intent.matched` is the plugin ID, without a `-high`, `-medium` or `-low` suffix.
6. The skill reports `mycroft.skill.handler.complete` or `mycroft.skill.handler.error`. The service then sends `ovos.intent.handler.complete` or `ovos.intent.handler.error`, and `ovos.utterance.handled`.

When the skill reports nothing for `intents.handler_timeout` seconds, the service sends `ovos.intent.handler.error` and `ovos.utterance.handled`.

## Intent query

Send `intent.service.intent.get` with `utterance` to ask which intent would match. No handler runs. The reply is `intent.service.intent.reply` with `intent` (or null) and `utterance`. `exclude_pipeline` takes a list of substrings of matcher IDs to skip, for example `["converse"]`.

## Intent manifest

The service indexes the registration messages of the skills (`ovos.intent.register.keyword` and `ovos.intent.register.template`). It does not index the reserved intent names `converse`, `response`, `stop`, `fallback` and `common_query`. `ovos.intent.list`, `ovos.intent.describe` and `ovos.skills.list` read this index. See [bus-events.md](bus-events.md).

## Data upload

When `open_data.intent_urls` is set, the service sends a `POST` to each URL for each matched utterance. The form fields are `utterance`, `intent`, `lang`, `match_data`, `pipeline` and `core_version`. No URL is set by default. An utterance with no match is not sent.

---
[← Skill manager](skill-manager.md) · [Home](index.md) · [Next →](pipeline.md)
