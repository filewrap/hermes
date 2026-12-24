"""The small fork runners partition the same JS work, even after a batch fails."""
from __future__ import annotations

import os
import subprocess
from pathlib import Path

from ruamel.yaml import YAML

WORKFLOW = Path(__file__).resolve().parents[2] / ".github/workflows/js-tests.yml"


def _run(tmp_path, repository, job, count, failing=""):
    step = next(
        s for s in YAML(typ="base").load(WORKFLOW.read_text(encoding="utf-8"))["jobs"]["check"]["steps"]
        if s.get("name") == "Run all workspace checks"
    )
    log = tmp_path / f"{job}.log"
    just = tmp_path / "just"
    just.write_text(
        '#!/bin/sh\nprintf "%s|%s\\n" "$*" "$NODE_OPTIONS" >> "$LOG"\n'
        'test "$*" != "$FAILING"\n', encoding="utf-8", newline="\n"
    )
    just.chmod(0o755)
    env = {
        **os.environ, "PATH": f"{tmp_path}{os.pathsep}{os.environ['PATH']}", "LOG": log.as_posix(),
        "GITHUB_REPOSITORY": repository, "JOB_INDEX": str(job), "JOB_COUNT": str(count),
        "FAILING": failing, "NODE_OPTIONS": "--trace-warnings",
    }
    run = subprocess.run(["bash", "-eo", "pipefail", "-c", step["run"]], env=env)
    return run.returncode, [line.split("|") for line in log.read_text(encoding="utf-8").splitlines()]


def test_small_runners_cover_every_slice_and_do_not_hide_a_failure(tmp_path):
    jobs = [
        _run(tmp_path, "filewrap/hermes-agent", i, 2, failing="check-js-ci --concurrency 1 --shard 1/8")
        for i in (1, 2)
    ]
    assert [rc for rc, _ in jobs] == [1, 0]
    calls = [row for _, calls in jobs for row in calls]
    assert [argv for argv, _ in calls] == [f"check-js-ci --concurrency 1 --shard {i}/8" for i in range(1, 9)]
    assert all(opts == "--trace-warnings --max-old-space-size=3072" for _, opts in calls)


def test_upstream_keeps_its_original_single_call_and_heap(tmp_path):
    rc, calls = _run(tmp_path, "example/upstream", 2, 2)
    assert rc == 0
    assert calls == [["check-js-ci --shard 2/2", "--trace-warnings"]]
