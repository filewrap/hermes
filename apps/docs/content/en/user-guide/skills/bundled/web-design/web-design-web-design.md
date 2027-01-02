---
title: "Web Design — Build a site through gated checkpoints and five judgers"
sidebar_label: "Web Design"
description: "Build a site through gated checkpoints and five judgers"
---

<!-- This page is auto-generated from the skill's SKILL.md by apps/docs/scripts/generate-skill-docs.py. Edit the source SKILL.md, not this page. -->

# Web Design

Build a site through gated checkpoints and five judgers.

## Skill metadata

| | |
|---|---|
| Source | Bundled (installed by default) |
| Path | `skills/web-design` |
| Version | `1.0.0` |
| Author | Hermes Agent |
| License | MIT |
| Platforms | linux, macos, windows |
| Tags | `web`, `design`, `website` |
| Related skills | [`telegram-rich-messages`](../../bundled/messaging/messaging-telegram-rich-messages.md), [`telegram-widgets`](../../bundled/messaging/messaging-telegram-widgets.md) |

## Reference: full SKILL.md

:::info
The following is the complete skill definition that Hermes loads when this skill is triggered. This is what the agent sees as instructions when the skill is active.
:::

# Web Design Skill

Design and deliver a website through a fixed 30-stage pipeline with five judgers, human checkpoint gates, and executor-enforced safety boundaries. The gateway may select this coordinator for an explicit website-design request in an authenticated owner DM. Otherwise load it on demand. Selection is not approval to start a run, spend, or publish. It covers websites and webapps (HTML/CSS/JS/TS) only — never mobile apps, branding, print, or general coding.

## When to Use

- The user asks for a website, webapp, landing page, or site redesign.
- The user asks to revise a site this skill already delivered (revision rounds, not a new run).
- Do not use for a mobile app, a logo or brand system, a print layout, or a general coding task — decline with a one-line redirect to the right lane.
- Do not use for a single-file fix or a quick snippet: the pipeline is for a site, not a patch.

## Prerequisites

- The user is admitted (owner or an admitted user); the load gate declines anyone else.
- The `web-designer` toolset is available in this conversation: `web_designer_start`, `web_designer_status`, `web_designer_approve`, `web_designer_stop`, `web_designer_judge`.
- Cards render through `telegram-rich-messages`; the preview entry rides the existing widget/local-viewer path (`telegram-widgets`). Never build a second browser or preview system.
- One active run per user/thread. A second run on the same thread is refused while one is active.

## How to Run

1. **Run the load gate.** Call `web_designer_start` with the request in the user's own words. It reports `started` with a `run_id`, or `declined` with a reason. A decline ends here — do not start the pipeline anyway.
2. **Drive the stages in order** (see Procedure). Before starting a stage, read its skills from `web_designer_status` (the `skills` field) and load each one with `skill_view` — the skill files live under `skills/web-design/<name>/` and the stage-to-skill map is `gateway/web_designer/skills.py`, which the machine reads. Load-on-demand only: a skill loads for its stages and never auto-loads, and no skill contacts the user directly — this coordinator is the only router. After each stage, checkpoint state before starting the next; never advance on uncheckpointed state.
3. **Pause at each checkpoint gate** and send the card. Resume only on an explicit human decision on the current human review card; a model tool cannot grant approval.
4. **Judge, fix, re-judge.** All five judgers run over every build. A failure goes back into the fix loop. Keep going only with comparable evidence of progress; otherwise report the unresolved issue and best measured version.
5. **Deliver preview plus handoff package.** There is no deploy target and no publish step in Phase 1.

## Quick Reference

Pipeline (30 stages, in order): load gate, intake, brief, scope freeze, research, IA, wireframe, copy, direction, font, colour, theme, icon, tokens, components, stack, build, preview, visual judger, a11y judger, performance judger, content judger, responsive judger, fix loop, checkpoints, delivery, checkpointing, rollback, revisions, routing/audit.

Checkpoint gates (pause, card, explicit decision): brief, wireframe + IA, design direction, pre-delivery preview.

Run policy: no mandatory Designer-specific cost, token, tool, time, attempt, revision, fan-out, or file-size ceilings. Usage, costs and attempts stay visible. Existing provider, platform, workspace and delegation restrictions still apply; only a trusted owner-controlled configuration can supply additional limits.

Never-without-approval gates: publish/deploy, spend money, real user data and PII, contact third parties, DNS/domain/hosting changes, delete or destructive operations. New revision-bound design feedback stays pending for an explicit human decision. Legacy unbound card expiry does not grant approval. The user's stop halts immediately — `web_designer_stop` is the kill switch.

## Procedure

### 1. Load gate and intake

The gate loads the skill only for a website/webapp request from an admitted user. Intake asks adaptive questions to understand the wanting, not just the words: what the site must do, for whom, and what success looks like. Ask only questions whose answers would change the brief; decide cheap reversible choices alone.

### 2. Brief and scope freeze

Synthesise the brief and restate it back against the user's intent, not their literal wording: problem, audience, primary action, success measure, tone, non-goals. Send the brief card (Approve / Request revision). Freeze scope on approval: anything beyond the frozen brief is a change request, not a silent addition.

### 3. Research, IA, wireframe, copy

Use [From reference to verified design](https://github.com/NousResearch/hermes-agent/blob/main/skills/web-design/reference-decision.md) during research. For the relevant supplied sources, connect an actually observed interaction or visual principle to an original decision and a visitor check. Distinguish a directory listing, a visual inspection and a live interaction; do not claim the whole inventory was exercised. Record why a reference was selected or rejected. Draw the information architecture (sitemap, flows, content model), then the low-fidelity wireframe, then the copy skeleton. The wireframe gate sends the wireframe + IA card for approval before any visual direction work.

### 4. Direction and decisions

Compare distinct, named design directions in the direction card’s supported format; the user picks one, the others are dropped. The pick records the chosen direction on the run and approves the direction gate. Then decide, in order, by the coordinator's decision rules — never by free-form taste: font (test role, legibility and loading cost against the existing typography checks), colour, theme (light/dark and surface model), icon. Each decision is a card pick; the selected option is shown first with a clear selected state. A font, colour, or theme pick records the choice on the run for the agent to complete the stage — those stages have no checkpoint gate.

### 5. Tokens first

Define design tokens before building: primitive → semantic → component, three tiers, named by role not look (surface and text roles, never colour values). Tokens are the single source of truth; the build uses tokens only, never hardcoded values. Then inventory the components and choose the stack (TypeScript in scope) with a build plan.

### 6. Build and preview

Build from the tokens, components, and plan. Open the run-owned dev preview. Exercise the main visitor journey at 375, 768, and 1440 pixels. Scroll, activate the actual controls and inspect the resulting state, focus, layout and console; after an edit, reload and repeat the journey. Select screenshot captures when a visual question requires pixels, not to substitute for an interaction. An unavailable renderer or missing pixel review stays explicitly unchecked.

### 7. Judge

Run the five judgers over the project dir with `web_designer_judge`, one per call: `visual`, `a11y`, `performance`, `content`, `responsive`. Each verdict is pass or fail plus exact findings plus the rules it could not check — never a silent pass.

Judger contracts:

- `visual`: geometry, layout, typography, colour, spacing. Rules live in `gateway/web_designer/rules.py` (R001–R110; R070/R071 are merged, R071 resolves to R070).
- `a11y`: WCAG 2.2 AA — 4.5:1 for normal text, 3:1 for large text and non-text. The accessibility gate blocks delivery.
- `performance`: budgets and Core Web Vitals — LCP at most 2.5s, INP under 200ms, CLS under 0.1 at the 75th percentile. The performance gate blocks delivery.
- `content`: copy clarity, honesty, no fake urgency or fake scarcity.
- `responsive`: behaviour across the 1440/768/375 viewports; breakpoints only where content breaks.

A finding names the rule, severity (blocker, defect, change, observation), location, expected versus actual, and evidence (screenshot path, file and line, or measured value). Rules a judger could not evaluate are listed as unchecked in its verdict.

### 8. Fix loop

Fix in priority order. Re-judge changed output and continue only while comparable evidence improves. If judging fails, evidence is missing, the fix regresses, the run is stopped, or the evidence stops improving, report the unresolved issue and best measured state; do not repeat until a counter expires.

### 9. Checkpoints and delivery

The preview gate sends the preview card before delivery. Delivery is the preview plus the handoff package: package contents, judger summary, known limitations and defects, and revision instructions. No deploy target, no publish button. After delivery, revisions take consolidated feedback and are checked again against the brief.

### 10. State and audit

Every run lives under the active profile home at `<home>/web-designer/<run_id>/`: `state.json` (the run record), `audit.log` (append-only, one line per stage, decision, and tool result), and `project/` (the site). Interrupted active work is marked failed. The stored artifacts remain available for review, but the tools do not restart that failed run in place. A pending, version-bound human review survives restart and can be reopened in the same conversation. Use `web_designer_status` for run status, stage, measured usage, and last verdicts.

## Pitfalls

- Never skip a judger or report a pass for rules that were not evaluated — unchecked rules are listed, not hidden.
- Request revision reopens the stage without approving it. Collect feedback and present a fresh review card. If no authenticated review surface is available, report the pending gate; model arguments and silence are not approval.
- Never hardcode a font, colour, spacing, or size in the build; every value comes from the tokens.
- Never add scope after the freeze without a change request, and never ship a deploy or publish step — Phase 1 has no deploy path.
- Never present a probe or a single measurement as user-facing latency or a live result.
- Never resume a checkpoint gate on silence: a new design checkpoint remains pending until the owner decides on its current card.
- Never keep retrying without comparable evidence of progress. Report the best measured version and unresolved findings instead.

## Verification

- The load gate accepted the request and one run id exists under the profile home.
- The brief, wireframe, direction, and preview gates each show an explicit recorded decision in `audit.log`.
- All five judgers ran; each verdict lists its findings and its unchecked rules, with no unjudged judger at delivery.
- Report tokens, estimated cost, tool calls and iterations without implying a Designer cap. Workspace and provider controls still apply.
- Delivery contains the preview and the handoff package, with limitations stated and no deploy step.


### Live visitor rehearsal (run-owned builds)

At build time, record `preview_assets` (project-relative filenames of compiled,
public output only) and `preview_entry` (one HTML entry from that manifest).
Never include secrets, server-side sources, or an external server URL. Use
relative asset URLs within the compiled preview. Do not start arbitrary package
scripts or publish. Instrument the agreed journey's stable controls with
`data-testid`. For an active build, invoke `web_designer_rehearse` with its run
id, a journey name, and scroll/click/Tab and result/focus assertions. The tool
serves the local project over HTTP, uses a fresh sandboxed Chromium context
at phone/tablet/desktop sizes, and reports accessibility text, layout, errors,
actions, and the digest of the build. Missing browser evidence is unavailable,
not a pass. Rebuild and replay the same journey after a fix; compare both audit
receipts. A passing functional rehearsal is not a visual critic or publishing
approval. This is an isolated compiled-build preview, not Vite HMR or a running
production backend.

A real failing browser journey can be replayed with its `replay_regression_id`
in the same project/run. Pass the ID without new steps; it reuses the exact
previous actions, assertions and viewport sweep. After the public build changes,
a fresh successful sweep marks that case verified. A same-build flake, partial
trace or unavailable renderer is not a verified fix. Keep these receipts local to
the project and use them on later revisions of that run; never import another
project's cases or mistake a functional pass for visual approval.

For an edit-and-reload development loop, call the same rehearsal tool with
`phase: start_dev`. Keep the returned `dev_session`. After editing/rebuilding
the approved public project output, use `phase: reload_dev` with that session
and the same steps: the same local origin and browser pages reload the newly
published build without cache. The new measurements include the browser's own
navigation type and both build digests. End the browser using `close_dev` with
the session. An expired/closed session must be started again and is not a
same-session replay. This is a development server for public build output, not
arbitrary shell execution or Node/Vite hot-module replacement.

### Submitting stages and reopening a review

Use the scoped `web_designer_submit` tool for each stage. At build, declare the run-local public files as `preview_assets` and the HTML file as `preview_entry`. A successful run-owned browser journey can satisfy preview without still images; it does not certify visual quality. For a human checkpoint, give the user the returned `/design_review RUN_ID` command in the original Telegram conversation. That command shows the current proposal only; a separate owner tap decides it. Do not say a card was sent unless transport confirmed it. After an output edit submit a fresh preview, rehearse it again, and collect fresh review. Other transports without authenticated cards must report the pending checkpoint, not invent an approval.
