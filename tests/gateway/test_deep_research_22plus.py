"""22+ angle deep-research broadening: reviewer gate, depth mapping, prompt/skill/help mandate."""
from pathlib import Path

from gateway.deep_research_sessions import (
    RESEARCH_ANGLE_TARGETS, angle_target_for_depth, review_research_artifacts,
)

ROOT = Path(__file__).resolve().parents[2]
TYPES = ["plain", "dork", "forum", "news"]


def _notes(count=22, *, dedupe=True, shortfall=False, worker="completed"):
    rows = []
    urls = []
    for i in range(1, count + 1):
        url = f"https://source{i}.example/page"
        urls.append(url)
        rows.append(
            f"- A{i:02d} | type: {TYPES[(i - 1) % 4]} | angle: angle {i} | "
            f"worker: {worker} | sources: {url}"
        )
    lines = ["## Angle ledger", *rows]
    if dedupe:
        lines.append(f"Dedupe: returned {count}, duplicates removed 0, unique {count}")
    if shortfall:
        lines.append("Shortfall declared: topic honestly supports fewer distinct angles.")
    lines += [f"Observed: <{u}>" for u in urls]
    return "\n".join(lines) + "\n", urls


def _write(tmp_path, count=22, **kw):
    notes, urls = _notes(count, **kw)
    (tmp_path / "research_notes.md").write_text(notes)
    refs = "\n".join(f"[{i}] Source {i} — {u}" for i, u in enumerate(urls, 1))
    cites = " ".join(f"[{i}]" for i in range(1, count + 1))
    extra = " Shortfall declared for this narrow topic." if kw.get("shortfall") else ""
    (tmp_path / "report.md").write_text(
        f"Findings across angles {cites}.{extra}\n\n## References\n{refs}\n")
    return {"read_urls": urls}


def test_depth_maps_to_angle_targets_at_least_22():
    assert RESEARCH_ANGLE_TARGETS == {"standard": 22, "deep": 33, "exhaustive": 44}
    assert angle_target_for_depth("standard") == 22
    assert angle_target_for_depth("deep") == 33
    assert angle_target_for_depth("exhaustive") == 44
    assert angle_target_for_depth("bogus") == 33


def test_reviewer_passes_full_22_angle_ledger(tmp_path):
    evidence = _write(tmp_path, 22)
    review = review_research_artifacts(tmp_path, evidence, depth="standard")
    assert review.ok, review.issues


def test_reviewer_rejects_parent_alone_two_sources(tmp_path):
    evidence = _write(tmp_path, 2)
    review = review_research_artifacts(tmp_path, evidence, depth="standard")
    codes = {i.code for i in review.issues}
    assert not review.ok
    assert "insufficient_angles" in codes


def test_reviewer_rejects_missing_dedupe_and_undeclared_worker_failure(tmp_path):
    evidence = _write(tmp_path, 22, dedupe=False, worker="failed")
    review = review_research_artifacts(tmp_path, evidence, depth="standard")
    codes = {i.code for i in review.issues}
    assert "missing_dedupe" in codes
    assert "worker_failure_undeclared" in codes


def test_honest_shortfall_passes_below_target(tmp_path):
    evidence = _write(tmp_path, 6, shortfall=True)
    review = review_research_artifacts(tmp_path, evidence, depth="deep")
    assert review.ok, review.issues


def test_prompt_skill_help_carry_mandate_without_permissive_wording():
    prompt_src = (ROOT / "gateway/run_turn_runner.py").read_text()
    skill = (ROOT / "skills/research/deep-research/SKILL.md").read_text()
    ui = (ROOT / "plugins/platforms/telegram/deep_research_ui.py").read_text()
    for text in (prompt_src, skill, ui):
        assert "22" in text
        assert "site:" in text and "inurl:" in text
        assert "intitle:" in text and "filetype:" in text
    for banned in ("Allow parallel", "when delegation", "unhelpful",
                   "at least two successfully read", "at least two distinct"):
        assert banned not in prompt_src
        assert banned not in skill
    assert "search-only" in prompt_src and "search-only" in skill
    assert "batches of at most 4" in prompt_src
