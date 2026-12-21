"""`gr2 review open-project`: a refusal one member's pin earns leaves no earlier member on disk.

On grip dev 2f02a534 the clone loop in open_project_review materializes member 1 before member 2's branch is
compared with its pin, so a later refusal returns `partial` with member 1's repo left in the review root.
These rows drive the verb as a user does, on the world the sibling file builds (two members on main, a pushed lane).
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from test_open_project_review_lane_branch import (  # noqa: F401  (world is a fixture)
    _git,
    _gr2,
    _open,
    _review_repo,
    _tree_digest,
    world,
)


def _sources(world: dict, tmp_path: Path, branches: dict[str, str]) -> Path:
    path = tmp_path / "sources.json"
    path.write_text(json.dumps({name: {"source": str(world["lane_repos"][name]), "branch": branch} for name, branch in branches.items()}))
    return path


def _branch_at_another_commit(world: dict, name: str, branch: str) -> None:
    """A branch in member `name`'s source that exists but holds a commit other than the pinned head."""
    src = world["lane_repos"][name]
    _git(src, "branch", "-f", branch, "HEAD~1")


def test_r1_a_later_member_on_the_wrong_commit_refuses_and_leaves_no_earlier_member(world, tmp_path):
    _branch_at_another_commit(world, "repo-b", "stale")
    sources = _sources(world, tmp_path, {"repo-a": "feat/x", "repo-b": "stale"})
    refused = _open(world, "full-r1", "--sources-json", sources)
    assert refused.exit_code != 0, refused.output
    assert "status=refused" in refused.output and "status=partial" not in refused.output, refused.output
    assert "repo-b" in refused.output, refused.output
    assert not _review_repo(world, "full-r1", "repo-a").exists(), "member 1 was cloned before member 2 was checked"


def test_r2_a_later_member_whose_branch_is_missing_refuses_and_leaves_no_earlier_member(world, tmp_path):
    sources = _sources(world, tmp_path, {"repo-a": "feat/x", "repo-b": "no-such-branch"})
    refused = _open(world, "full-r2", "--sources-json", sources)
    assert refused.exit_code != 0, refused.output
    assert "status=refused" in refused.output and "status=partial" not in refused.output, refused.output
    assert not _review_repo(world, "full-r2", "repo-a").exists()


def test_r3_control_a_clean_two_member_open_still_opens_both(world, tmp_path):
    sources = _sources(world, tmp_path, {"repo-a": "feat/x", "repo-b": "feat/x"})
    opened = _open(world, "full-r3", "--sources-json", sources)
    assert opened.exit_code == 0 and "status=opened" in opened.output, opened.output
    for name, head in world["heads"].items():
        assert _git(_review_repo(world, "full-r3", name), "rev-parse", "HEAD") == head, name
