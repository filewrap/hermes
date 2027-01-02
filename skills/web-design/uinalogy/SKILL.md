---
name: uinalogy
description: "Study a website through the dedicated UInalogy agent."
version: 1.0.0
author: Kailash (filewrap), Hermes Agent
license: MIT
platforms: [linux, macos, windows]
metadata:
  hermes:
    tags: [web, design, ui, analysis, measurement]
    category: web
    related_skills: [web-design]
---

# Uinalogy Skill

UInalogy is the UI analogy engine defined by Kailash on 2026-12-28: a
dedicated sub-agent drives it at one target website and works
systematically, test then crawl then read then measure then verify.
Nothing is claimed from a screenshot alone; every number comes from
the live page, and every claim is labelled measured, inferred, or
unknown with its evidence. It does not design a site from nothing
(that is `web-design`) and it does not produce any of its five outputs
until the owner asks for that one, for that target.

## When to Use

- The owner names a target website for UInalogy or says "study" it.
- The owner asks for one of the five outputs (1-5) for a target.
- The owner gives a screenshot and wants a website like it
  (design-to-code add-on).
- The owner gives a URL and says case-study it and build exactly like
  it (reverse-engineer add-on).
- Do not use for a quick opinion about a page, a screenshot-only
  judgement, or building a new site with no target.

## Prerequisites

- The `uinalogy_run` tool is available (uinalogy plugin). If it is
  missing, say so plainly; do not imitate the engine in prose.
- A target URL. Optionally a scope (for example hero and footer
  only), one gated output number, or an add-on trigger.
- No login, payment, or personal data for a target unless the owner
  orders it for that target.

## How to Run

Call `uinalogy_run` with `target`. Default mode `study` returns
findings only. For a gated output, pass `mode: "output"`, the
`output` number, and `owner_asked: true` only when the owner actually
asked for that output for that target; the tool refuses otherwise.
For add-ons pass `mode: "design_to_code"` with `screenshot_note`, or
`mode: "reverse_engineer"`. A parent live-scroll pass rides in
`live_scroll_input` as extra input for the agent to verify, never as
a replacement for its measurement.

## Quick Reference

- Twelve passes in order: arrive, frame, sections, type, hero,
  colour/material, everything clickable, footer, stack four levels
  deep, does-the-website-know, findings, real-life laws.
- Viewports every pass: desktop 1440, tablet 768, mobile 390.
- Nine-layer anatomy, concept extraction, seven difference tests,
  law-by-law check, evidence ledger, signed findings.
- Outputs: 1 design.md, 2 per-section md, 3 single-HTML copy (only
  at 99.99% certainty, else blocker list), 4 seven-level recon zip,
  5 build-vs-target compare loop with a stop rule.

## Procedure

1. Name the target back exactly as given. Do not start before a
   target exists; nothing runs and no output is produced before that.
2. Call `uinalogy_run` once for the run. The dedicated agent works
   the passes one by one; a second spawn verifies findings against
   the evidence ledger before signing.
3. Report progress and outcomes only, piece by piece on long runs,
   ending with what was left behind and where state is saved
   (plugin-data run store, run id in the report).
4. Present findings with confidence labels intact. Opinion stays
   labelled opinion, separate from measurement. Unknowns plain.
5. If an output was asked, deliver that one only. Asking for one
   does not start the others.

## Pitfalls

- Screenshots are evidence, not the review. Never judge from one.
- A value is fixed/system only when repetition proves it; otherwise
  selected once, with the reason.
- Custom-design count needs evidence per item: not a framework
  default, bespoke geometry, motion, or material.
- Engine additions and patches are allowed; removals never.
- Exact-build after a completed study loads REA-Web over the studied
  design to fill gaps. Loading REA-Web during study is the agent's
  decision, recorded per run. REA-Web scripts are bundled in the
  plugin (`plugins/uinalogy/rea_web/`) and run only through
  `uinalogy_rea_run` under the owner-word gate: named script, named
  target, owner_asked true. Context.dev key from host environment
  only, never pasted, never written to a file.
- No hype about what a copy or rebuild will do before the owner has
  seen and tested it.

## Verification

The report carries coverage (twelve passes done or missing named),
signed or unsigned verification, stands-high test results, revisit
diff against the saved run when one exists, and not_checked plainly.
INCOMPLETE means exactly that; never present it as a pass.
