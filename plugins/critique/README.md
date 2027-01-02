# critique plugin

Configurable 4-level critique audit for Hermes. A general plugin package:
copy this directory into `~/.hermes/plugins/critique/` or keep it in-tree
under `plugins/critique/`, enable it, and the `critique_run` tool appears.
Editable and handable to another user or agent as-is; no core changes
needed beyond the generic lifecycle narrowing it uses.

## Rules baked in

- **No budgets.** No token, time, or call caps, no score, no criticism-rate
  quota. An audit runs to completion; a failed or refused critic slice
  reports `INCOMPLETE`, never a pass.
- **No write tools for critics.** Each slice spawns with a read-only toolset
  allowlist (`nanobot_readonly`, plus `vision` for visual slices), checked in
  code against a write-capable deny set, launched with the one spawner
  contract (`allowed_toolsets` + `exact_toolsets=True` +
  `blocked_tools` naming every write-capable tool, enforced in child tool
  resolution; uinalogy spawns the same way) so inherited MCP toolsets are
  never appended and no write tool survives inside a mixed bundle. The
  lifecycle validator accepts the allowlist as a composite-expanded subset
  of the parent's tools, so no parent config change is needed. A refused
  spawn never falls back to a write-capable toolset. Exposed tools are
  recorded in every report.
- **State is mandatory.** Findings persist in SQLite at
  `<hermes home>/plugin-data/critique/findings.db` from the first audit.
  Lifecycle: `OPEN -> FIXED_PENDING_VERIFY -> RESOLVED / REOPENED`, resolved
  only on recheck proof. Ignoring a major/critical finding is user-only,
  with reason and expiry; an expired ignore reopens the finding. Dropped
  findings stay in the ledger with a reason; dropping a critical/major, and
  any severity downgrade, needs refuting evidence. Findings without
  non-empty evidence, reference, and why, or with a standard outside the
  registry, are refused. A slice reporting nothing checked is unaudited:
  `PASS` is impossible with empty coverage. Level 4 overrides are
  user-only and recorded in the ledger; they never rewrite the verdict.
- **User surfaces.** `/critique force-level <1-4>` (next audit, consumed
  once), `/critique list`, `/critique ignore <id> <days> <reason>`,
  `/critique mark-fixed <id>`, `/critique resolve <id> <proof>`. These live
  on the slash command, never the model tool, so the builder cannot fake
  user authority.
- **Critics see the artifact.** Purpose and artifact content (named files
  are read, bounded) ride in the critic context, not the hash alone.
- **Severity verdict.** Critical open = `FAIL`, major open =
  `CONDITIONAL`, minor alone = `PASS` with findings. Level 4 wording is
  `NO CRITICAL FOUND`, never `PASS`; only the user overrides Level 4.
- **Risk-based levels.** Auth, payment, deletion, migration, deploy, and
  public-surface signals force Level 3+. Risk is derived from the artifact's
  file paths, content, and URL, not only caller-supplied signals; caller
  signals can add triggers, never remove derived ones. A builder request
  can raise the level, never downgrade below the risk floor. The selection
  reason and derived signals are in every report.
- **Visual capture protocol.** Visual sequence slices require the manifest
  capture fields: viewport, device profile, cache state, scroll steps,
  timestamps, spacing measurements, and evidence bundle paths. Without the
  bundle those slices are unaudited and sequence findings are rejected.

## Levels

1. Sanity Checker: visible breaks, missing requirements, claims without evidence.
2. Peer Reviewer: sequence and flow, arrival, spacing, edge cases, state cycles.
3. Strict Auditor: three specialists in parallel per artifact type (visual
   arrival/scroll-spacing/root-cause; code logic/spec/live-path; text
   accuracy/logic/requirement), then Lead Critic synthesis verifying
   evidence, deduping by fingerprint, final severity, coverage. The parent
   spawns the batch and the Lead; the Lead never spawns.
4. Red-Teamer: the full Level 3 specialist crew plus attack wave and
   Devil's Advocate premise challenge (coverage never thinner than
   Level 3), Lead synthesis, then a sequential dispute wave on open
   critical/major findings only. Disputed critical stays critical until
   evidence refutes it. Crew threads inherit the parent context
   (ContextVars), so the lifecycle parent binding reaches every spawn.

## Limits, plainly

- Critic quality is the model's; the plugin enforces structure, state, and
  read-only tools, not judgement. Held-out seeded-fault tests measure the
  pipeline with a fake spawner; live-model precision is measured only by
  running real audits.
- Standards registry v1 is frozen in `standards.py`. Changing it needs a
  version bump and owner approval.
- Unknown artifact types audit as generic and cap at `CONDITIONAL`.
