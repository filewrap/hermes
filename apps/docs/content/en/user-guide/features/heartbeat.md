---
sidebar_position: 17
title: "Session Heartbeats"
description: "/heartbeat retired into /loop: /heartbeat every 10m X is now /loop 10m X --later --forever."
---

# Session Heartbeats (now `/loop`)

`/heartbeat` (alias `/hb`) retired into [`/loop`](./loops.md). Typing it runs nothing and answers:

```
`/heartbeat` is now `/loop … --later --forever`.
```

A heartbeat is a loop whose first run waits one interval and that has no run limit:

| Old | New |
|---|---|
| `/heartbeat every 10m Check the deployment` | `/loop 10m Check the deployment --later --forever` |
| `/heartbeat` or `/heartbeat status` | `/loop status` |
| `/heartbeat pause` / `/heartbeat resume` | `/loop pause` / `/loop resume` |
| `/heartbeat clear` | `/loop stop` (or `/loop off`) |

The interval spellings `/heartbeat` accepted (`90s`, `10min`, `1.5h`, `2hours`, `1d`) work in `/loop` too. A fixed-interval `/loop` tick that comes due while a reply is running waits its turn behind that reply, as a heartbeat did.

## Heartbeats you already set

A heartbeat saved before the change keeps firing, uncapped, on its old schedule. `/loop status` shows it as a loop:

```
↻ Loop (active, every 10m, no limit, next in 4m): Check the deployment
```

`/loop pause`, `/loop resume` and `/loop stop` act on it while the session has no `/loop` of its own.

See [Recurring Loops](./loops.md) for everything `/loop` does, and [`hermes cron`](./cron) for durable schedules that run outside a conversation.

## Agent-scheduled wakeups

`/loop` is a schedule **you** set. The agent has its own one-shot counterpart: the `schedule_wakeup` tool. When it cannot keep a turn open — CI finishes in twenty minutes, a deploy settles in an hour, a slow job needs a later poll — it schedules a wakeup and ends the turn; when the time comes, the same conversation resumes with the prompt it chose, marked `[Scheduled wakeup <id>]` and noting that no user may be present.

```
Agent: CI is running on PR #1234; I'll check back in 20 minutes.
       ⏰ schedule_wakeup(prompt="Check CI on PR #1234 and summarize", delay="20m")

[20 minutes later, session idle]
  ⏰ scheduled wakeup firing…
Agent: CI is green — 412 tests passed, no new warnings.
```

- **One-shot, agent-owned.** `delay` (`30s`, `5m`, `2h`, `1d`; 10s minimum, 7-day maximum) or an absolute ISO-8601 `when`. Up to 10 pending per session; `action="list"` and `action="cancel"` manage them.
- **Same drivers as heartbeats.** Fires idle-only, as a plain user turn, from the CLI idle poll, the TUI/Desktop poller, or the gateway idle watch (restored after a gateway restart). A dispatch that never starts a turn re-arms the wakeup instead of consuming it. State is `SessionDB.state_meta` under `wakeups:<session_id>` and follows compression rotations.
- **Where it is absent.** Cron jobs, delegated subagents and Kanban workers have no live owner to wake, so the tool is not offered there; a one-shot `cronjob_manage` schedule (`in 30m`) is the equivalent for a fresh session.
