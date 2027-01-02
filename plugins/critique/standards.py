"""Frozen standards registry v1 for the critique plugin.

Provenance: authored for this plugin, frozen at registry version 1 before any
test artifact is audited against it. Changing a standard, category, or rubric
line requires a registry version bump and owner approval; findings record the
standard id and registry version they were judged under, so an old finding
never silently changes meaning when the registry moves.

Conflict precedence, highest first: owner instruction for this audit, then
the artifact's stated purpose, then this registry, then a reference artifact.
A lower source never overrides a higher one; a conflict is itself a finding.
"""

from __future__ import annotations

REGISTRY_VERSION = 1
REGISTRY_PROVENANCE = {
    "author": "critique plugin authors",
    "owner": "plugin owner",
    "frozen_at_version": REGISTRY_VERSION,
    "change_rule": "version bump plus owner approval",
    "conflict_precedence": ["owner_instruction", "artifact_purpose", "registry", "reference"],
}

# Controlled category vocabulary. Fingerprints use these exact strings so a
# reworded category cannot escape dedupe.
CATEGORIES = frozenset({
    "correctness", "spec_compliance", "state_lifecycle", "security_boundary",
    "evidence_gap", "sequence_flow", "spacing_rhythm", "excess_element",
    "missing_element", "accuracy", "logic", "requirement_fit",
    "premise", "direction", "coverage",
})

SEVERITIES = ("critical", "major", "minor")

SEVERITY_RUBRIC = {
    "critical": (
        "Breaks the artifact's purpose, loses or corrupts user work or data, "
        "crosses a security or permission boundary, or ships a claim with no "
        "evidence on a path users rely on. Example: delete path removes the "
        "wrong record; first screen flashes broken layout before settling."
    ),
    "major": (
        "A real fault a user will hit: wrong result on a common path, ignored "
        "error branch, repeated labels or empty stretches that break the "
        "sequence, requirement met in wording but not in behaviour."
    ),
    "minor": (
        "Polish or edge fault with a workaround: spacing inconsistency, "
        "unclear wording, rare edge case handled badly but recoverably."
    ),
}

# Per-type standards. Each entry: id, rule, reference compared against.
STANDARDS = {
    "code": [
        {"id": "code.live_path", "rule": "Every claimed behaviour is traced on the live path, not a mock or a summary.",
         "reference": "running code path and its logs"},
        {"id": "code.state_cycle", "rule": "Repeat, restart, delete-and-return, and failure branches preserve or clean state as specified.",
         "reference": "state transitions in the artifact"},
        {"id": "code.spec", "rule": "Stated requirements are met in behaviour, including the negative cases.",
         "reference": "artifact purpose and requirement list"},
        {"id": "code.evidence", "rule": "No success claim without evidence a reader can recheck.",
         "reference": "tests, logs, or output named in the artifact"},
    ],
    "text": [
        {"id": "text.accuracy", "rule": "Every factual claim matches its source; numbers and names are exact.",
         "reference": "cited sources"},
        {"id": "text.logic", "rule": "Conclusions follow from stated premises; no dropped inconvenient fact changes the result.",
         "reference": "the text's own premises"},
        {"id": "text.requirement_fit", "rule": "The text answers the stated purpose in the stated scope, nothing added, nothing missing.",
         "reference": "artifact purpose"},
    ],
    "visual": [
        {"id": "visual.arrival", "rule": "First screen settles without flash, jump, or broken intermediate state.",
         "reference": "capture protocol evidence bundle"},
        {"id": "visual.sequence", "rule": "Scroll sequence keeps the visit alive: no dead empty stretches, no repeated labels without a job.",
         "reference": "capture protocol evidence bundle"},
        {"id": "visual.element_job", "rule": "Every element has a job; excess is removed, not decorated over.",
         "reference": "artifact purpose"},
        {"id": "visual.spacing", "rule": "Spacing follows one rhythm; breaks in rhythm are intentional and visible as such.",
         "reference": "capture protocol measurements"},
    ],
    "generic": [
        {"id": "generic.purpose", "rule": "The artifact serves its stated purpose; claims carry evidence.",
         "reference": "artifact purpose"},
    ],
}

ARTIFACT_TYPES = tuple(STANDARDS)


def standards_for(artifact_type: str) -> list[dict]:
    """Standards for a type; unknown types fall back to generic (verdict capped)."""
    return list(STANDARDS.get(artifact_type, STANDARDS["generic"]))


def is_known_type(artifact_type: str) -> bool:
    return artifact_type in STANDARDS and artifact_type != "generic"


ALL_STANDARD_IDS = frozenset(
    entry["id"] for entries in STANDARDS.values() for entry in entries)


def is_registry_standard(standard: str) -> bool:
    """True only for a standard id frozen in this registry version."""
    return standard in ALL_STANDARD_IDS
