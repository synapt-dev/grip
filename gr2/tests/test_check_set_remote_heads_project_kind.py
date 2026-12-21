"""`gr2 check set --at-remote-heads` on what `review create-project` writes (a project-review-KIND id).

`check set` refuses a project review by kind and names `review pin` (tests/test_check_set_project_kind.py). The
`--at-remote-heads` path reads the bind through a different function and wrapped the same well-formed id as
"bind_unreadable: GripCorruptError: not a gr2 pinned review commit". It refuses by kind too,
with the same words, and a refusal raised on the way keeps its own label instead of being rewrapped.
"""
from pathlib import Path

import pytest

from gr2.python_cli import check_records, set_check
from tests.test_review_show_verify_project_kind import _create_project, _workspace


def test_at_remote_heads_refuses_a_project_review_by_kind_and_names_review_pin(tmp_path: Path) -> None:
    ws, _ = _workspace(tmp_path, lane_commit=True)
    project = _create_project(ws)

    with pytest.raises(check_records.CheckRefused) as caught:
        set_check.run_set_check_at_remote_heads(ws, project, "feat", ["true"])

    reason = str(caught.value)
    assert reason.startswith("project_review_not_checked"), reason
    assert "bind_unreadable" not in reason, reason
    assert "gr2 review pin" in reason, reason
    assert "not a gr2 pinned review commit" not in reason, reason
