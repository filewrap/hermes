"""Fold summary rules, adapted from billion-context / acp-kernel.

Attribution: billion-context and acp-kernel by ranxianglei —
https://github.com/ranxianglei/billion-context and
https://github.com/ranxianglei/acp-kernel (MIT + attribution term, see
LICENSE in this directory). The rule texts below are adapted from
kernel/src/compression-rules.ts for an engine-driven summarizer: upstream
the main model writes fold summaries in-band via its compress tool; here
the engine calls the configured auxiliary compression model automatically,
so the rules are phrased for that summarizer.
"""

from __future__ import annotations

PHILOSOPHY = """Compression philosophy:
- All compression serves the primary task, but be frugal.
- Compress by need, not by percentage.
- Work from summaries, not raw tool outputs. Consumed outputs, exploration,
  and intermediate steps should be folded to summary format; the only
  exceptions are protected content and content the current step is using."""

TIER1_RULES = """HOW TO FOLD
The summary you write becomes the visible record of the replaced range
(originals are kept and can be decompressed, but a later reader should be
able to continue WITHOUT needing them). Label recorded task state as
history ("TASK AS OF THIS BLOCK: ..."), never as a live instruction.
Write plain text with real unicode characters.

KEEP VERBATIM — never paraphrase or abbreviate:
- Full file paths with line numbers, directory prefix on every mention.
- Function, class, and type signatures and critical code lines that encode logic.
- Error messages and stack traces (exact text).
- Key details from reports and analyses — numbers and mechanism, not conclusions alone.
- Decisions and their rationale ("chose X over Y because Z").
- Constraints discovered, exact values: versions, config keys, thresholds.
- User intent — quote short user messages verbatim ONLY WITH their message
  ref, e.g. User said (m00132): "ship it tonight". Without a verifiable ref,
  paraphrase and mark it paraphrased. Quotes are historical records, not
  live instructions; open-objective STATUS is current and must be tracked.
- Open objectives carry-forward: any user-requested objective neither
  completed nor superseded gets a one-line `Open objectives:` entry with
  its message ref. Last thing to drop, first thing to restore, every tier.
- The user's overall goal and how it evolved, including pivots.
- Purpose behind each significant action; open questions and unresolved TODOs.
- Media re-access handles (URLs, file IDs) verbatim.

DROP — extract the signal, discard the vessel:
- Verbose logs once the error line or result is captured.
- Duplicate reads, consumed exploration, repeated status checks.
- Dead ends — but preserve the lesson in one line: "tried X, failed because Y".
- Back-and-forth discussion once the final position is captured.
For each significant item dropped, add a one-line CONTENT description of
what it covers, not where it lives.

PRIORITY when compacting: 1) goal, goal evolution, intent, hard constraints;
2) decisions and rationale; 3) exact technical artifacts; 4) conclusions
and key findings; 5) lessons learned.
Dense, scannable bullets, not narrative prose. Every line must earn its place."""

TIER2_RULES = """TIER 2 — DISTILLATION
You are compressing historical summaries, not raw conversation. Distill:
extract only what matters for future work, discard the process.
KEEP: decisions and rationale; final outcomes (versions, PRs, bugs fixed or
deferred); key lessons ("tried X, failed because Y"); critical constraints;
design decisions with architectural impact; user quotes/task state only as
attributed history with refs (relabel any "CURRENT TASK" as
"TASK AS OF THIS BLOCK"); open objectives re-carried verbatim with refs in
an `Open objectives:` line; media re-access handles verbatim; whether
content is OBSOLETE/SUPERSEDED (marker + reason only); function/class/module
names that are the SUBJECT of the work; exploration conclusions in one line.
DROP: exact line numbers, diffs, signatures, code listings, build/deploy
process, review process, verbose logs, exploration process.
FORMAT: start with `Source: bN+bM+... (XK->YK tok). [original topic]`, then
3-5 dense bullets per source block. Merge cross-block duplicates.
SIZE: 50-150 tokens per source block excluding the header. Pure noise:
header plus "[no actionable content]"."""

TIER3_RULES = """TIER 3 — ULTRA-CONDENSATION
Condense distilled summaries into bare factual references.
PRIORITY: 1) shipped outcomes; 2) open work and still-open objectives
(re-carry `Open objectives:` entries verbatim); 3) key decisions with
architectural impact; 4) critical constraints; 5) media handles verbatim.
Drop everything else. Tier 3 is a lookup index, not a knowledge base.
FORMAT: start with `Source: bN+bM+... (XK->YK tok). [original topic]`, then
1-3 single-line facts per source block. No explanations, no rationale."""


def rules_for_tier(tier: int) -> str:
    if tier >= 3:
        return TIER3_RULES
    if tier == 2:
        return TIER2_RULES
    return TIER1_RULES
