"""User-visible research rejection reasons, evidence gates and durable receipts (offline)."""
import hashlib

import pytest

from gateway.deep_research_sessions import (
    RESEARCH_PROCESS_ID, create_session, load_checkpoint, load_session, review_research_artifacts,
    save_checkpoint, update_session, validate_research_artifacts,
)

A = "https://agency.example/review_(2024)"
B = "https://museum.example/object?entry=8"
C = "https://library.example/volume"
UNREAD = "https://index.example/snippet"
EVIDENCE = {"read_urls": [A, B], "result_urls": [UNREAD]}


def write(directory, *, body="The catalog [1] corroborates the agency finding [2].",
          heading="## References", rows=None, notes=None, evidence=None):
    data = "\r\n".join([body, "", heading, *(rows or [f"1. [Catalog](<{A}>)", f"[2]: <{B}>"])]) + "\r\n"
    (directory / "report.md").write_bytes(data.encode())
    (directory / "research_notes.md").write_text(notes if notes is not None else f"Observed: <{A}>\nObserved: <{B}>\n")
    return review_research_artifacts(directory, EVIDENCE if evidence is None else evidence)


@pytest.mark.parametrize("heading", ["## References", "### **References** ###", "**References:**",
                                      "__Sources__:", "Bibliography\n============", "References\n----------", "SOURCES:"])
def test_standard_headings_pass_same_gate_and_digest_identifies_raw_bytes(tmp_path, heading):
    reviewed = write(tmp_path, heading=heading)
    assert reviewed.ok and not reviewed.issues
    assert reviewed.report_sha256 == hashlib.sha256((tmp_path / "report.md").read_bytes()).hexdigest()
    assert validate_research_artifacts(tmp_path, EVIDENCE) == (True, "")


@pytest.mark.parametrize("body", ["Corroborated [1, 2].", "Corroborated [1; 2].", "Corroborated [1–2].",
                                  "Corroborated [1][2]. Appendix [99] is a table label."])
def test_grouped_or_qualified_numeric_references(tmp_path, body):
    assert write(tmp_path, body=body).ok


@pytest.mark.parametrize("heading", ["References to the flood were common.", "Sources indicate that:", "### Referenceable",
                                      "\x60\x60\x60md\n## References\n[1] https://agency.example/a\n\x60\x60\x60"])
def test_prose_and_fenced_examples_are_not_reference_headings(tmp_path, heading):
    assert [i.code for i in write(tmp_path, heading=heading).issues] == ["missing_references"]


def test_inline_code_numbers_do_not_supply_evidence(tmp_path):
    reviewed = write(tmp_path, body="The identifiers \x60[1]\x60 and \x60[2]\x60 appear in example code.")
    assert [i.code for i in reviewed.issues] == ["insufficient_independent_citations"]


@pytest.mark.parametrize("body", ["The study [1] was independently confirmed [2]; an unrelated claim was reported [7].",
                                  "A pooled result [1–7] was reported."])
def test_missing_formal_citations_are_actionable_not_silently_dropped(tmp_path, body):
    reviewed = write(tmp_path, body=body)
    assert not reviewed.ok and reviewed.report_sha256 is None
    assert reviewed.issues[0].code == "missing_reference_rows" and reviewed.issues[0].items


def test_secondary_url_in_a_cited_row_and_direct_inline_destination_both_must_be_observed(tmp_path):
    reviewed = write(tmp_path, body=f"Archives [1]({UNREAD}) and museum [2].",
                     rows=[f"1) [Archive]({A})", f"[2] <{B}> and <{UNREAD}>"])
    assert [(i.code, i.items) for i in reviewed.issues] == [("unread_reference", ("1", "2"))]
    assert reviewed.report_sha256 is None
    assert "successfully read page" in validate_research_artifacts(tmp_path, EVIDENCE)[1]


def test_wrapped_rows_and_parenthesized_destinations(tmp_path):
    reviewed = write(tmp_path, body=f"The archive [1]({A}) agrees with the museum [2].",
                     rows=["- [1] Archive materials", f"  [Paper]({A})", f"- [Object]({B})"])
    assert reviewed.ok


def test_redirect_alias_never_manufactures_independent_reads(tmp_path):
    old = "https://short.example/item"
    evidence = {"read_urls": [A], "result_urls": [B], "read_url_aliases": {old: A, B: C}}
    reviewed = write(tmp_path, rows=[f"[1] <{A}>", f"[2] <{old}>"], evidence=evidence)
    assert not reviewed.ok
    assert {i.code for i in reviewed.issues} == {"insufficient_reads", "insufficient_independent_citations"}
    assert reviewed.report_sha256 is None


def test_reports_multiple_independent_repair_items_without_mutating_draft(tmp_path):
    reviewed = write(tmp_path, body="Findings [1], [2], and [4].",
                     rows=[f"[1]: <{A}>", f"[2]: <{UNREAD}>"], notes=f"Recorded <{A}>")
    before = (tmp_path / "report.md").read_bytes()
    assert reviewed == review_research_artifacts(tmp_path, EVIDENCE)
    assert [(i.code, i.items) for i in reviewed.issues] == [
        ("unrecorded_reads", (B,)), ("missing_reference_rows", ("4",)), ("unread_reference", ("2",))
    ]
    assert (tmp_path / "report.md").read_bytes() == before


def test_search_results_cannot_manufacture_read_evidence_or_digest(tmp_path):
    checked = write(tmp_path, evidence={"result_urls": [A, B], "searches": 2})
    assert not checked.ok and checked.report_sha256 is None and checked.issues[0].code == "insufficient_reads"


def test_session_persists_only_valid_process_id_and_verified_digest(tmp_path):
    record = create_session(tmp_path, "12", "Research", chat_id="12", chat_type="dm")
    sid = record["session_id"]
    assert record["run_process_id"] == RESEARCH_PROCESS_ID and record["verified_report_sha256"] is None
    digest = hashlib.sha256(b"approved report").hexdigest()
    update_session(tmp_path, "12", sid, verified_report_sha256=digest)
    assert load_session(tmp_path, "12", sid)["verified_report_sha256"] == digest
    for field in ("run_process_id", "verified_report_sha256"):
        with pytest.raises(ValueError):
            update_session(tmp_path, "12", sid, **{field: "invalid"})
    update_session(tmp_path, "12", sid, verified_report_sha256=None)


def test_stale_inflight_todo_events_cannot_replace_the_newer_revised_checkpoint(tmp_path):
    record = create_session(tmp_path, "12", "Research", chat_id="12", chat_type="dm")
    sid = record["session_id"]
    def save(**kw):
        return save_checkpoint(tmp_path, "12", sid, **kw)

    new = [{"id": "read", "content": "Read sources", "status": "completed"}]
    old = [dict(new[0], status="in_progress")]
    assert "todo_revision" not in save(todos=old)
    assert save(todos=new, todo_revision=12)["todo_revision"] == 12
    assert save(todos=old, todo_revision=11, phase="late event")["phase"] == "late event"
    assert save(todos=old, todo_revision=12)["todos"] == new
    assert save(todos=old)["todos"] == new
    assert save(phase="review")["todo_revision"] == 12
    assert load_checkpoint(tmp_path, "12", sid)["todos"] == new
    assert save(todos=old, todo_revision=13)["todos"] == old


def test_nested_reference_subsections_remain_in_the_source_list(tmp_path):
    reviewed = write(tmp_path, rows=["### Primary", f"[1] <{A}>", "### Corroborating", f"[2] <{B}>"])
    assert reviewed.ok


def test_adjacent_inline_links_and_link_titles_agree_with_the_numbered_rows(tmp_path):
    assert write(tmp_path, body=f'Findings [1]({A} "Archive"),[2]({B}).').ok


def test_a_title_and_a_string_of_numbers_are_not_a_report(tmp_path):
    assert "missing_findings" in {i.code for i in write(tmp_path, body="# Research title\\n[1][2]").issues}
