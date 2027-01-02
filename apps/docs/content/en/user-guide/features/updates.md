---
sidebar_position: 18
title: "Updates Inbox"
description: "External events land as pointers in one inbox instead of interrupting a turn."
---

# Updates Inbox

Hermes does not know what happened outside the current conversation. The
Updates inbox is where external events — email, relay, other agents — land
instead of firing a turn with their full content. The agent only ever sees
a pointer line ("you have 2 pending updates") riding a turn, and opens an
update when it chooses. Nothing is bulk-fed into context.

## Lifecycle

- **Pending** until touched; an update never disappears on its own.
- **Opening moves it to Done** automatically. The content is delivered
  once, at open time.
- **Defer** a small task ("after work I'll handle it"): it returns to
  pending with a due time and a scheduled reminder.
- Unopened for 3 days, pending leaves for **draft** (almost-complete) —
  never Done. Drafts stay openable.
- The agent judges spam on sight from the pointer metadata (source,
  sender, summary) and can **reject** without opening, or **complete**
  what it handled.
- Away, the agent acts itself by **claiming**: one current update at a
  time (until it is cleared, no next pending update is delivered), under
  a per-day cap.

The agent works the inbox with the `updates` tool (`list`, `open`,
`claim`, `complete`, `reject`, `defer`, `add`, `status`). Anything outside
Hermes can record an event with:

```bash
python -m gateway.updates record --source relay --summary "..." --body "..."
```

## Configuration

```yaml
updates:
  enabled: true
  ingest_platforms: [email, a2a]
  daily_act_cap: 10
  draft_after_days: 3
```

- `updates.enabled` — master switch for ingestion and the pointer line.
- `updates.ingest_platforms` — inbound platforms diverted into the inbox
  instead of starting a turn. Empty list disables diversion; the inbox,
  tool and pointer line stay. Relay is opt-in only: it is a messaging
  transport, and diverting it silences relayed chats.
- `updates.daily_act_cap` — max updates the agent may claim per day
  while acting on its own. `0` disables away acting.
- `updates.draft_after_days` — unopened pending updates move to draft
  after this many days.

## Limits

A diverted email gets no automatic reply, and a diverted A2A task
completes empty for its caller; the content waits in the inbox until
opened or claimed. There is no background actor loop: away acting happens
when the agent runs — a turn, a wakeup, a cron job — and claims within
the cap.
