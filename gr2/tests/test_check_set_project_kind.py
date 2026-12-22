"""`gr2 check set` on what `review create-project` writes (a project-review-KIND id).

check set runs over a PINNED review (what `review pin` prints). A stranger walk (12-20) passed the project id
from `review create-project` and got "bind_unreadable: GripCorruptError: not a gr2 pinned review commit": a
well-formed id called corrupt. Like `review verify`, check set now refuses it by kind and names `review pin`."""

import json
from pathlib import Path

from tests.test_review_cli import app, runner
from tests.test_review_show_verify_project_kind import _create_project, _workspace


def test_check_set_refuses_a_project_review_by_kind_and_names_review_pin(tmp_path: Path) -> None:
    ws, _ = _workspace(tmp_path, lane_commit=True)
    project = _create_project(ws)
    result = runner.invoke(app, ["check", "set", str(ws), project, "--", "true"])
    assert result.exit_code != 0, result.output
    reason = json.loads(result.output.strip().splitlines()[-1])["reason"]
    # the refusal keeps its own label: not rewrapped as "bind_unreadable: CheckRefused: ..." (Atlas BLOCK, 12-20)
    assert reason.startswith("project_review_not_checked"), reason
    assert "bind_unreadable" not in result.output, result.output
    assert "gr2 review pin" in result.output, result.output
    assert "corrupt" not in result.output.lower() and "not a gr2 pinned review commit" not in result.output, (
        result.output)
