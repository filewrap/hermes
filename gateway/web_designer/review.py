"""Design review receipts bind durable stage data and, for preview, the served build."""
from __future__ import annotations

import hashlib
import json
from pathlib import Path

from .types import GATE_STAGES, STAGE_ORDER


def evidence(record, gate, preview_manifest=None):
    from .rehearsal import Unavailable, public_build
    payload = dict(record.stage_data[gate])
    if gate == "direction":
        payload.pop("chosen", None)  # the authenticated pick is recorded separately
    facts = {"stage": payload}
    if gate == "wireframe":
        facts["ia"] = record.stage_data.get("ia")
    if gate == "preview":
        try:
            _, entry, build_id = preview_manifest if preview_manifest is not None else public_build(record)
        except Unavailable as exc:
            raise ValueError(str(exc)) from exc
        facts.update(public_entry=entry, public_build_id=build_id)
        if payload.get("mode") == "supplied_stills":
            root = Path(record.project_dir)
            hashes = {}
            for width, filename in payload["screenshots"].items():
                path = root / filename
                if (not path.is_file() or path.resolve() != path.absolute()
                        or not path.resolve().is_relative_to(root.resolve())):
                    raise ValueError("The reviewed local screenshot is no longer available.")
                with path.open("rb") as f:
                    hashes[width] = hashlib.file_digest(f, "sha256").hexdigest()
            facts["supplied_still_digests"] = hashes
    return hashlib.sha256(json.dumps(facts, sort_keys=True, separators=(",", ":"),
                                    ensure_ascii=False, allow_nan=False).encode()).hexdigest()


def required(record, stage, *, check_files=True, preview_manifest=None):
    """Never treat a model-supplied stage record as human authorization."""
    reviews = record.stage_data.get("_design_reviews", {})
    receipts = []
    for gate in GATE_STAGES:
        if STAGE_ORDER[gate] >= STAGE_ORDER[stage]:
            continue
        binding = reviews.get(gate) or {}
        entry = next((d for d in reversed(record.checkpoint_decisions)
                      if d.get("gate") == gate and d.get("checkpoint_id") == binding.get("id")), None)
        if (not binding.get("id") or not entry or entry.get("decision") != "approve"
                or entry.get("evidence_id") != binding.get("evidence_id")):
            raise ValueError(f"No current human approval for {gate}; review the stage again.")
        if (gate != "preview" or check_files) and evidence(record, gate, preview_manifest) != binding["evidence_id"]:
            raise ValueError(f"{gate} changed after review; submit the revised {gate} for fresh review.")
        if gate == "direction" and entry.get("choice") != record.stage_data[gate].get("chosen"):
            raise ValueError("Design direction changed after the human choice.")
        receipts.append(dict(entry))
    return receipts
