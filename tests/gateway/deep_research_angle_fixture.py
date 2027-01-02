"""Angle-ledger fixture for deep-research artifact tests.

These fixtures exercise citation/ledger/delivery mechanics, not fan-out, so
they declare an honest shortfall with one angle of each type instead of
fabricating 22 angles. The 22+ gate itself is covered in
test_deep_research_22plus.py.
"""


def angle_ledger_notes(urls):
    types = ["plain", "dork", "forum", "news"]
    rows = [
        f"- A{i + 1:02d} | type: {t} | angle: fixture angle {i + 1} | "
        f"worker: completed | sources: {urls[i % len(urls)]}"
        for i, t in enumerate(types)
    ]
    unique = len(set(urls[i % len(urls)] for i in range(4)))
    return (
        "## Angle ledger\n" + "\n".join(rows)
        + f"\nDedupe: returned 4, duplicates removed {4 - unique}, unique {unique}"
        + "\nShortfall declared: fixture topic.\n"
    )
