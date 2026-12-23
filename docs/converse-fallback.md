# Converse and Fallback Services
<!-- agent-hint
covers: how the converse and fallback pipeline plugins pick a skill
source: ovos_core/intent_services/converse_service.py, ovos_core/intent_services/fallback_service.py
generated: no
verify: python3 docs/check_page.py docs/converse-fallback.md ovos_workshop.skills.ovos ovos.converse.active.list ovos.converse.active.list.response skills.converse.response_timeout
see: skill-installer.md
-->

Both services are pipeline plugins shipped inside `ovos-core` and registered via its own entry points.

---

## ConverseService

**Module:** `ovos_core.intent_services.converse_service.ConverseService`
**Pipeline plugin ID:** `ovos-converse-pipeline-plugin`
**Stage name:** `converse`

Converse allows active skills to intercept utterances before general intent matching. A skill is "active" if it recently handled an utterance. Active skills are stored in the `Session` object.

### How It Works

1. `converse` stage is hit in the pipeline
2. `ConverseService.match()` iterates active skills in priority order
3. For each skill, emits `{skill_id}.converse.request` and waits for a response
4. If the skill returns `True`, the utterance is consumed
5. If not, the next active skill is tried

### Converse Modes

Controlled by `ConverseMode` and `ConverseActivationMode` from `ovos-workshop`:

- **ConverseMode** — restricts which skills may participate in converse
- **ConverseActivationMode** — controls when a skill becomes active (e.g. only when it handled the last utterance)

### `get_response` Support

During `skill.get_response`, the skill temporarily holds the converse channel:
- `skill.converse.get_response.enable` → lock converse to this skill
- `skill.converse.get_response.disable` → release lock

The lock lasts while `session.response_mode["expires_at"]` is a number later than the current time. After that time, or when the value is not a number, the skill takes part in the converse poll like each other active skill and receives no `get_response` utterance. The window lasts `skills.converse.response_timeout` seconds (default 300, read by ovos-bus-client) from the `enable` message, and one `get_response()` call sends one `enable` message. An answer that arrives later in the same call goes to intent matching.

### Bus Events Handled

| Event | Handler |
|---|---|
| `intent.service.skills.activate` | `handle_activate_skill_request` |
| `intent.service.skills.deactivate` | `handle_deactivate_skill_request` |
| `intent.service.active_skills.get` | `handle_get_active_skills` |
| `skill.converse.get_response.enable` | `handle_get_response_enable` |
| `skill.converse.get_response.disable` | `handle_get_response_disable` |
| `converse:skill` | `handle_converse` |
| `ovos.converse.active.list` | `handle_converse_active_list` |

An allowed `intent.service.skills.activate` request puts the skill at the head of `active_handlers` and of `converse_handlers` in one session write. The `intent.service.skills.activated` Message carries both lists. A refused request changes neither list.

`ovos.converse.active.list` is an observer request (OVOS-CONVERSE-1 §6.1).
`ConverseService` prunes the `converse_handlers` of the request's session by the
TTL, then replies on `ovos.converse.active.list.response`. The reply data holds
`converse_handlers`, a list of `{skill_id, activated_at}`. The reply context
names the session that the list describes.

### Broadcast Contest Poll (OVOS-CONVERSE-1 §4.2)

Alongside the sequential per-skill `{skill_id}.converse.request` above,
`ConverseService` also emits one broadcast `ovos.converse.ping` per round on
the static spec topic. It carries no candidate identity — the session
already names the active skills — and every active skill answers on the
shared pong topic. The legacy per-skill pings still go out alongside it: no
released `ovos-workshop` vintage binds the broadcast topic yet, so dropping
the legacy leg would silence every skill in the field. Each poll round is
correlated by `utterance_id` and session, so a late pong from a stale round
is discarded instead of winning the wrong round.

---

## FallbackService

**Module:** `ovos_core.intent_services.fallback_service.FallbackService`
**Pipeline plugin ID:** `ovos-fallback-pipeline-plugin`
**Stage names:** `fallback_high`, `fallback_medium`, `fallback_low`

Fallback skills handle utterances that nothing else could match. They register with a priority number (lower = higher priority).

### How It Works

1. A fallback stage is hit in the pipeline
2. `FallbackService.match_high/medium/low()` filters registered fallbacks by priority range
3. For each fallback skill (sorted by priority), emits a converse-style request
4. The first skill that answers the ping with `can_handle: true` owns the utterance
5. When the handler raises, ovos-workshop adds an `error` field (the exception text) to the skill's fallback `.response` message. The service then plays the configured `sounds.error` sound, emits `mycroft.skill.handler.error` and `ovos.utterance.handled`, and no later fallback skill runs
6. A response without `error` completes the dispatch with `mycroft.skill.handler.complete` and no sound, whatever `result` says. A skill that declines or speaks its own reply reports `result: False` this way

### Priority Ranges

| Stage | Priority range |
|---|---|
| `fallback_high` | 0–49 |
| `fallback_medium` | 50–89 |
| `fallback_low` | 90–100+ |

The fallback plugin reads the block `skills.fallbacks`. A config under `intents.ovos-fallback-pipeline-plugin` that is not empty takes the place of that block.

Priority overrides can be set in config:

```json
{
  "skills": {
    "fallbacks": {
      "fallback_priorities": {
        "my-skill-id": 10
      }
    }
  }
}
```

### Poll ceiling

Each stage pings its fallback skills and waits for their answers. The wait ends when every registered skill has answered or when the ceiling passes. A skill that answers later is skipped. The ceiling is 0.5 seconds by default (OVOS-FALLBACK-1 §6.1). A deployment with a model-backed fallback skill must set a higher ceiling for the stage that skill runs in.

| Key | Meaning | Default |
|---|---|---|
| `poll_timeout` | Ceiling in seconds for every stage | `0.5` |
| `stage_poll_timeouts` | Object with the optional keys `high`, `medium` and `low`. A key overrides `poll_timeout` for that stage | none |

A value that is not a positive finite number is ignored, with one warning in the log for each key and value. A stage key then uses `poll_timeout`, and `poll_timeout` then uses 0.5. A `stage_poll_timeouts` value that is not an object is ignored in the same way. The service reads both keys at each poll.

```json
{
  "skills": {
    "fallbacks": {
      "stage_poll_timeouts": {
        "low": 5.0
      }
    }
  }
}
```

### FallbackMode

Controlled by `FallbackMode` from `ovos-workshop`:
- Restricts which skills are allowed to act as fallbacks (e.g. skill owner, anyone, or disabled)

### Bus Events Handled

| Event | Handler |
|---|---|
| `ovos.skills.fallback.register` | `handle_register_fallback` |
| `ovos.skills.fallback.deregister` | `handle_deregister_fallback` |

---

## StopService

**Module:** `ovos_core.intent_services.stop_service.StopService`
**Pipeline plugin ID:** `ovos-stop-pipeline-plugin`
**Stage names:** `stop_high`, `stop_medium`, `stop_low`

Handles "stop" / "cancel" utterances. Active skills are asked to handle the stop request in priority order. Configured under `skills.stop` in `mycroft.conf`. A config under `intents.ovos-stop-pipeline-plugin` that is not empty takes the place of that block.

The stop words of a language are in `stop.voc`. The medium tier also finds them inside a longer utterance. A stop word that is a common word too, such as the Portuguese "para" ("stop" and "for"), goes in `stop_exact.voc`: the medium tier does not read that file, and the word must be the whole utterance. The phrases that such a word starts, such as "para a música" ("stop the music"), go in `stop_medium.voc`: the high tier does not read that file, so the high tiers of the media and skill intents come first, and the phrase must be the whole utterance.

On the medium and low tiers, an utterance that reaches `min_conf` and contains global-stop vocabulary gives the global stop. A session that blacklists the global stop intent (OVOS-STOP-1 section 6.3) or the stop plugin (OVOS-PIPELINE-1 section 5.3) gets no global stop from the plugin on any tier, and runs the cascade on the medium and low tiers instead.

### Audio stop in a targeted stop

A targeted stop sends one `ovos.audio.stop` before the `<skill_id>:stop` dispatch reaches the skill. The message is a forward of the utterance message: `session`, `source` and `destination` stay as they are. The stop plugin sends it when it builds the targeted match, whether or not speech is playing.

OVOS-AUDIO-1 section 6 says: "When the audio output service receives a stop signal, it: 1. **clears** the scheduled playback queue of all pending items; 2. **terminates** any in-progress scheduled playback". The audio service therefore drops the speech it holds when the stop arrives. Core sends no `ovos.audio.stop` after the dispatch, or the spoken confirmation of the skill would be dropped. A global stop sends the one `ovos.stop` broadcast and no `ovos.audio.stop`.

Two cases send no audio stop. A read-only probe (`intent.service.intent.get`) builds the match but dispatches nothing, and its message carries no `utterance_id`. For an utterance without global-stop vocabulary, when each active skill is in `blacklisted_skills`, the stop plugin declines (OVOS-STOP-1 section 4.1), so nothing is dispatched. For an utterance without global-stop vocabulary, a skill whose `<skill_id>:stop` is in the session `blacklisted_intents` is not a stop candidate (OVOS-STOP-1 section 6.3), so the stop plugin declines when no other candidate survives (OVOS-STOP-1 section 4.1), and the next surviving skill in recency order is the target otherwise.

| Step | Message |
|---|---|
| 1 | `ovos.audio.stop` |
| 2 | `<skill_id>:stop` |
| 3 | `speak` from the skill, if it confirms aloud |
| 4 | `<skill_id>.stop.response` |

---

## Cross-References

### Skill base classes for converse and fallback
Skills that participate in converse or fallback inherit from special base classes in `ovos-workshop`:

| Class | Module | Docs |
|---|---|---|
| `ConversationalSkill` | `ovos_workshop.skills` | [`ovos-workshop/docs/skill-classes.md`](https://github.com/OpenVoiceOS/ovos-workshop/blob/dev/docs/skill-classes.md) |
| `FallbackSkill` | `ovos_workshop.skills` | [`ovos-workshop/docs/skill-classes.md`](https://github.com/OpenVoiceOS/ovos-workshop/blob/dev/docs/skill-classes.md) |
| `OVOSSkill` (base, has `self.converse()`) | `ovos_workshop.skills.ovos` | [`ovos-workshop/docs/ovos-skill.md`](https://github.com/OpenVoiceOS/ovos-workshop/blob/dev/docs/ovos-skill.md) |

### Mode enums (ovos-workshop)
`ConverseMode`, `ConverseActivationMode`, and `FallbackMode` control who can participate and when. All three are defined in `ovos_workshop.permissions` → [`ovos-workshop/docs/permissions.md`](https://github.com/OpenVoiceOS/ovos-workshop/blob/dev/docs/permissions.md).

### Session & active skills
Active skills are tracked in `Session.active_skills` — `ovos_bus_client.session.Session`. The converse service reads and updates this list via `sess.activate_skill()` / `sess.deactivate_skill()`. See [`ovos-bus-client/docs/session.md`](https://github.com/OpenVoiceOS/ovos-bus-client/blob/dev/docs/session.md).

### Intent decorators for converse
Skills declare converse handlers with `@converse_handler` from `ovos-workshop` → [`ovos-workshop/docs/decorators.md`](https://github.com/OpenVoiceOS/ovos-workshop/blob/dev/docs/decorators.md).

### Full bus events list
See [`bus-events.md`](bus-events.md) for the Converse and Fallback event reference.

---
[← Personas](personas.md) · [Home](index.md) · [Next →](skill-installer.md)
