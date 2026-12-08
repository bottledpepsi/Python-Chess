"""Static checks on the release workflow (finding B13).

The workflow is not executed in the test suite, so these tests read the file
and make sure the release job can only run after every build succeeded.
"""
from __future__ import annotations

import re
from pathlib import Path

WORKFLOW = Path(__file__).resolve().parent.parent / ".github" / "workflows" / "release.yml"


def _job_block(name: str) -> str:
    text = WORKFLOW.read_text(encoding="utf-8")
    match = re.search(rf"^  {name}:\n(.*?)(?=^  \S|\Z)", text, re.S | re.M)
    assert match, f"job {name!r} not found in release.yml"
    return match.group(1)


def test_release_job_needs_the_build_job():
    assert re.search(r"^    needs:\s*build\s*$", _job_block("release"), re.M)


def test_release_job_only_runs_when_the_build_succeeded():
    block = _job_block("release")
    condition = re.search(r"^    if:\s*(.+)$", block, re.M)
    assert condition, "release job must have an explicit condition"
    assert "needs.build.result == 'success'" in condition.group(1)


def test_release_job_does_not_use_the_always_true_cancelled_check():
    # `!cancelled()` is true after a failed build, which is how a release used
    # to be created from missing artefacts.
    assert "!cancelled()" not in _job_block("release")
