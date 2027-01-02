# UInalogy in Hermes

Dedicated UI-analogy sub-agent, defined by Kailash 2026-12-28, built
from the UInalogy bible (`~/workspace/uinalogy/UINALOGY-BIBLE.md` in
the owner's workspace: SPEC, ANALYSIS, LAWS, OUTPUTS, ADDONS, SOURCES,
STATE, and the custom skill). Code depth is double the bible by owner
order: the bible explains, this plugin executes and enforces.

## Shape

- `engine.py` — the bible as executable data and pure checks: twelve
  passes, states, hard rules, nine-layer anatomy, concept fields,
  seven difference tests, 54-law catalogue with measurement method and
  thresholds, source shelf, always-keep-up checklist, five gated
  outputs, design-to-code and reverse-engineer (REA-Web) add-ons,
  REA companions, gating, target validation, fixed-vs-selected,
  system-vs-decoration, WCAG contrast, target size, spacing scale,
  type scale, motion bands, revisit diff, coverage, claim validation,
  agent-output parsing, stands-high, single-HTML certainty verdict.
- `prompts.py` — briefs for the dedicated agent and its verifier; the
  whole engine rides in context (about 22k chars, under the lifecycle
  32k limit), parent live-scroll input as extra input to verify.
- `dispatcher.py` — spawn through `PluginContext.subagent_lifecycle`
  (verified seam: `launch` with `allowed_toolsets` + `blocked_tools`,
  `wait` with no timeout, `result().summary`), verify spawn, store,
  report. Refused spawn or malformed output is INCOMPLETE, never a
  pass. Study toolsets browser+web+vision; file+terminal join only
  for owner-asked build outputs (3, 5) and add-ons. Messaging, cron,
  memory, skill editing, further delegation, browser vault/dialog
  blocked in every mode.
- `store.py` — mandatory run state in plugin-data SQLite: runs,
  evidence ledger, claims, gated outputs. Interrupted runs resume
  from disk; revisits diff against the saved run.
- `rea.py` + `rea_web/` — bundled REA-Web runner and skill.
- `__init__.py` — general plugin registering `uinalogy_run` and
  `uinalogy_rea_run`. Gating
  enforced in code: an output without `owner_asked` refuses before
  any spawn.
- Skill: `skills/web-design/uinalogy/SKILL.md`.

## Rules that do not bend

- Test, crawl, read, measure, verify. Screenshots are evidence, not
  the review. Scroll the whole page at 1440/768/390.
- Every claim measured / inferred / unknown, with evidence. Unknown
  plain, never filled in. Opinion labelled opinion.
- Findings only by default. Outputs 1-5 gated, each separately, only
  when the owner asks for that one for that target. Output 3 yes only
  at 99.99% certainty, else the blocker list.
- Never log in, pay, or submit personal data unless the owner orders
  it for that target.
- A value is fixed/system only when repetition proves it.
- Engine additions/patches freely; removals never. Add-ons widen
  study/build area; original engine, anatomy, laws, verification and
  gating unchanged. Exact-build after study loads REA-Web over the
  studied design; REA-Web during study is the agent's recorded choice.
- The dedicated agent receives every target and is the verifier.

## Limits, plain

- Live proof needs a real target run on a host with browser toolset
  available to the parent; a parent without browser gets an honest
  INCOMPLETE spawn refusal, never a fabricated study.
- REA-Web is bundled under `rea_web/` (reverse-engineer-website
  skill, references, capture/slice/snapshot/compare/probe scripts,
  MIT LICENSE; provenance Atharvsinh-codez/REA-Web c34aeaa). Fully
  runnable: node >= 20 on the host, `npm ci` in `rea_web/scripts`
  once on first gated run. Scripts execute only through
  `uinalogy_rea_run` under the owner-word gate: owner_asked true,
  named script, named target; refusal otherwise, in code.
- Context.dev capture needs `CONTEXT_DEV_API_KEY` in the host
  environment only; --env-file is stripped, the key is never an
  argument, never printed (output scrubbed), never in a site.
