"""Briefs for the dedicated UInalogy sub-agent and its verifier.

The child agent receives the whole engine in its context: twelve passes
in order, states, anatomy, concept fields, difference tests, the law
catalogue, the source shelf and checklist, gating, and add-on rules.
It returns one JSON object; the parent parses and validates it, stores
state, and only then reports. A parent live-scroll pass, when supplied,
rides along as extra input the agent must verify against its measured
evidence -- final findings are the agent's, signed after verification.
"""

from __future__ import annotations

import json
from typing import Any, Mapping, Optional

from .engine import (
    ADDON_RULES, ADDONS, ALWAYS_KEEP_UP, ANATOMY, CONCEPT_FIELDS,
    DIFFERENCE_TESTS, HARD_RULES, LAWS, OUTPUTS, PASSES, REA_COMPANIONS,
    SCORING_RULE, SOURCES, STATES, VIEWPORTS,
)

OUTPUT_SHAPE = {
    "passes": {"<pass_id>": "measured summary for that pass, or "
                            "'unknown: <plain reason>'"},
    "claims": [{"claim": "...", "confidence": "measured|inferred|unknown",
                "evidence": "element, viewport, method, value",
                "location": "section/element"}],
    "evidence": [{"pass_id": "...", "element": "...",
                  "viewport": "1440|768|390", "method": "...",
                  "value": "...", "confidence": "measured"}],
    "anatomy": {"<layer_id>": {"verdict": "strong|ordinary|weak",
                               "earning_fact": "measured fact"}},
    "concept": {name: "..." for name, _ in CONCEPT_FIELDS},
    "difference_tests": {"<test_id>": {"result": "pass|fail|unknown",
                                       "evidence": "..."}},
    "laws": [{"name": "...", "result": "match|break|not-applicable|unknown",
              "location": "...", "measured": "...",
              "fixed_or_selected": "fixed|selected once, and why"}],
    "findings": ["..."], "opinion": ["labelled opinion, separate"],
    "custom_designs": [{"item": "...", "evidence_not_default": "...",
                        "confidence": "measured|inferred|unknown"}],
    "highest_leverage_fixes": ["exactly three"],
    "do_not_touch": ["exactly three load-bearing parts"],
    "not_checked": ["everything not measured, plainly"],
    "output_content": "only when a gated output was asked; else null",
    "rea_web_loaded": False,
    "rea_web_reason": "agent's recorded choice either way",
}


def _pass_block() -> str:
    lines = []
    for p in PASSES:
        lines.append(f"{p['order']}. {p['title']} (id: {p['id']})")
        lines.append(f"   Measure: {'; '.join(p['measures'])}.")
        lines.append(f"   Method: {p['method']}")
    return "\n".join(lines)


def _law_block() -> str:
    lines = []
    group = ""
    for law in LAWS:
        if law["group"] != group:
            group = law["group"]
            lines.append(f"[{group}]")
        threshold = f" Threshold: {law['threshold']}." if law["threshold"] else ""
        lines.append(f"- {law['name']}: {law['says']}. "
                     f"Measure: {law['measure']}.{threshold}")
    return "\n".join(lines)


def build_context(*, target: str, mode: str,
                  output: Optional[int] = None, scope: str = "",
                  live_scroll_input: str = "",
                  previous_report: Optional[Mapping[str, Any]] = None,
                  screenshot_note: str = "") -> str:
    """Full engine context for the dedicated agent. Capped by the
    lifecycle context limit at dispatch; registry text is the floor,
    live-scroll and previous-report extras trim first."""
    parts = [
        "You are the dedicated UInalogy sub-agent inside Hermes. You "
        "receive the target and you are the verifier. Work "
        "systematically: test -> crawl -> read -> measure -> verify, "
        "pass by pass in order, one by one.",
        f"Target: {target}",
        f"Mode: {mode}" + (f"; gated output asked: {output} "
                           f"({OUTPUTS[output]['name']})" if output else
                           "; findings only, no output asked, produce none"),
    ]
    if scope:
        parts.append(f"Owner scope for this run: {scope}. Stay inside "
                     "it; everything outside scope is not_checked.")
    if screenshot_note:
        parts.append(f"Screenshot/mockup supplied: {screenshot_note}. "
                     "Screenshot is evidence, not the review; unknowns "
                     "the image never showed stay labelled inferred.")
    parts.append("Viewports, every pass: " + ", ".join(
        f"{v['name']} {v['width']}px" for v in VIEWPORTS) +
        ". Scroll the whole page at desktop and mobile widths. "
        "Screenshots are evidence filed with the run, never the review.")
    parts.append("HARD RULES:\n" + "\n".join(f"- {r}" for r in HARD_RULES))
    parts.append("TWELVE PASSES, IN ORDER:\n" + _pass_block())
    parts.append("STATES, NOT JUST REST: check every interactive "
                 "surface in each applicable state: " +
                 ", ".join(STATES) +
                 ". A state never entered is unknown.")
    parts.append(
        "EXTRAS EVERY RUN: performance numbers (LCP, CLS, INP where "
        "measurable, asset weight by type, request count, heaviest "
        "items named); accessibility pass (contrast ratios, focus "
        "visibility, tap-target sizes, alt-text quality, heading order, "
        "motion sensitivity); evidence ledger (every measured value "
        "keeps element, viewport, method); revisit diff against the "
        "saved run when one exists; confidence labels on every claim.")
    parts.append("NINE-LAYER ANATOMY (verdict per layer with earning "
                 "fact):\n" + "\n".join(
                     f"- {layer['id']}: {layer['asks']}. "
                     f"Evidence: {layer['evidence']}." for layer in ANATOMY))
    parts.append("CONCEPT EXTRACTION, IN THIS ORDER:\n" + "\n".join(
        f"- {name}: {desc}." for name, desc in CONCEPT_FIELDS))
    parts.append("SEVEN DIFFERENCE TESTS (stands high only on "
                 "evidence):\n" + "\n".join(
                     f"- {t['id']}: {t['method']}."
                     for t in DIFFERENCE_TESTS))
    parts.append("LAW CATALOGUE (match/break/not-applicable/unknown, "
                 "with location and measured value; fixed token vs "
                 "selected once and why):\n" + _law_block())
    parts.append("STANDING SOURCES (keep up while analysing):\n" +
                 "\n".join(f"- {s['name']} ({s['url']}): {s['role']}."
                           for s in SOURCES))
    parts.append("ALWAYS-KEEP-UP CHECKLIST:\n" +
                 "\n".join(f"- {item}" for item in ALWAYS_KEEP_UP))
    parts.append(SCORING_RULE)
    if output:
        spec = OUTPUTS[output]
        parts.append(
            f"GATED OUTPUT {output}: {spec['title']}. Contains: " +
            "; ".join(spec.get("contains") or spec.get("levels") or ()) +
            f". Rule: {spec['rule']} Put the produced content in "
            "output_content. The other four outputs stay gated; do "
            "not produce them.")
    if mode in ADDONS:
        addon = ADDONS[mode]
        parts.append(f"{addon['title']}. Trigger: {addon['trigger']}.")
        parts.append("Method:\n" + "\n".join(
            f"- {step}" for step in addon["method"]))
        if addon.get("limits"):
            parts.append("Limits:\n" + "\n".join(
                f"- {limit}" for limit in addon["limits"]))
        if addon.get("verdicts"):
            parts.append("Readiness verdicts: " +
                         ", ".join(addon["verdicts"]) + ".")
        parts.append(f"UInalogy fit: {addon['fit']}.")
        if mode == "reverse_engineer":
            from .rea import bundled_rea_dir
            parts.append(
                "REA-Web is bundled in this plugin at "
                f"{bundled_rea_dir()} (SKILL.md, references, scripts "
                "capture/slice/snapshot/compare/probe). Scripts run "
                "only through the uinalogy_rea_run tool under the "
                "owner-word gate: named script, named target, "
                "owner_asked true. Context.dev key comes from the "
                "host environment only; never ask for it, never "
                "write it anywhere.")
    parts.append("ADD-ON RULES:\n" + "\n".join(f"- {r}" for r in ADDON_RULES))
    parts.append("REA-Web companions, on request only, never loaded "
                 "wholesale: " + ", ".join(REA_COMPANIONS) + ".")
    if live_scroll_input:
        parts.append(
            "PARENT LIVE-SCROLL INPUT (extra input only, never a "
            "replacement): verify each point against your measured "
            "evidence before signing findings. Where it disagrees with "
            "measurement, measurement wins and the disagreement is a "
            f"finding.\n{live_scroll_input}")
    if previous_report:
        parts.append(
            "PREVIOUS SAVED RUN for this host (revisit diff baseline; "
            "report what changed, not a fresh guess):\n" +
            json.dumps(previous_report, default=str)[:6000])
    parts.append(
        "RETURN exactly one JSON object, no prose around it, shaped:\n" +
        json.dumps(OUTPUT_SHAPE, indent=1))
    return "\n\n".join(parts)


def build_goal(*, target: str, mode: str,
               output: Optional[int] = None) -> str:
    if mode == "design_to_code":
        return (f"UInalogy design-to-code add-on for {target}: forensic "
                "pixel read, fidelity contract, macro-to-micro build, "
                "rendered comparison with at least two correction "
                "passes, one readiness verdict. Original engine, "
                "verification and gating unchanged.")
    if mode == "reverse_engineer":
        return (f"UInalogy reverse-engineer add-on for {target}: full "
                "engine case study first, findings signed, then "
                "capture/probe/build/compare pipeline; stop at "
                "thresholds or proven blocker with diff list. Never "
                "claim 1:1 beyond evidence.")
    if output:
        return (f"UInalogy study of {target}, then gated output "
                f"{output} ({OUTPUTS[output]['name']}) only. Twelve "
                "passes measured live, anatomy, concept, difference "
                "tests, law check, evidence ledger; output content "
                "from measured values only, unknowns marked unknown.")
    return (f"UInalogy study of {target}: twelve passes measured live "
            "at 1440/768/390, nine-layer anatomy, concept extraction, "
            "seven difference tests, law-by-law check, evidence "
            "ledger. Findings only; no output was asked, produce none.")


def build_verify_goal(*, target: str) -> str:
    return (f"Verify the UInalogy findings for {target} against the "
            "evidence ledger in context. You are the verifier: every "
            "measured claim needs ledger evidence, every law "
            "match/break needs location and measured value, opinion "
            "stays labelled opinion, unknowns stay plain. Return the "
            "same JSON shape with corrections applied and disagreements "
            "named in findings; sign only what evidence carries.")


def build_verify_context(*, target: str, report: Mapping[str, Any],
                         evidence: list[Mapping[str, Any]]) -> str:
    return (
        "Verification pass for the dedicated UInalogy agent. The "
        "findings below are untrusted until checked against the "
        "ledger. Screenshots are evidence, not the review. A value is "
        "fixed/system only when repetition proves it.\n\n"
        f"Target: {target}\n\n"
        "REPORT TO VERIFY:\n" +
        json.dumps(report, default=str)[:16000] +
        "\n\nEVIDENCE LEDGER:\n" +
        json.dumps(evidence, default=str)[:8000] +
        "\n\nRETURN exactly one JSON object in the same shape:\n" +
        json.dumps(OUTPUT_SHAPE, indent=1))
