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
from gr2.python_cli import grip, project_review  # noqa: E402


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


def _lane_dir(world: dict, lane: str) -> Path:
    return world["ws"] / ".grip" / "state" / "lanes" / "default" / lane


def _allocations(world: dict) -> list[Path]:
    root = world["ws"] / ".grip" / "state" / "review-allocations"
    return sorted(root.glob("*.json")) if root.exists() else []


def _enter_lane_fails(monkeypatch) -> None:
    from gr2.python_cli import project_review

    def _boom(_args):
        raise SystemExit("injected: enter_lane failed")

    monkeypatch.setattr(project_review.lanes, "enter_lane", _boom)


def test_r7_a_failure_after_the_lane_is_created_leaves_nothing_this_call_wrote(world, tmp_path, monkeypatch):
    """GUESS at the injection (enter_lane raises) and at the outcome word (`refused`); fix both at the base run."""
    _enter_lane_fails(monkeypatch)
    sources = _sources(world, tmp_path, {"repo-a": "feat/x", "repo-b": "feat/x"})
    failed = _open(world, "full-r7", "--sources-json", sources)
    assert failed.exit_code != 0, failed.output
    assert "injected: enter_lane failed" in failed.output, "the open never reached enter_lane: " + failed.output
    assert "status=refused" in failed.output and "status=partial" not in failed.output, failed.output
    for name in world["heads"]:
        assert not _review_repo(world, "full-r7", name).exists(), name
    assert not _lane_dir(world, "full-r7").exists(), "the lane record this call wrote is still there"
    assert _allocations(world) == [], "the allocation row this call wrote is still there"
    records = world["ws"] / ".grip" / "state" / "reviews" / "default" / "full-r7"
    assert not records.exists(), f"review records this call wrote are still there: {sorted(records.iterdir())}"


def test_r8b_a_reopen_into_an_existing_lane_name_refuses_and_leaves_it_as_it_was(world, tmp_path):
    """validate_lane refuses an existing lane name before any clone, so the cleanup never has an existing lane to
    restore; this row pins that the second open touches nothing of the first."""
    sources = _sources(world, tmp_path, {"repo-a": "feat/x", "repo-b": "feat/x"})
    first = _open(world, "full-r8b", "--sources-json", sources)
    assert first.exit_code == 0 and "status=opened" in first.output, first.output

    def _state() -> tuple:
        heads = {name: _git(_review_repo(world, "full-r8b", name), "rev-parse", "HEAD") for name in world["heads"]}
        return (heads, _tree_digest(_lane_dir(world, "full-r8b")), [p.read_bytes() for p in _allocations(world)])

    before = _state()
    second = _open(world, "full-r8b", "--sources-json", sources)
    assert second.exit_code != 0, second.output
    assert "status=refused" in second.output and "not yet in use" in second.output, second.output
    assert _state() == before, "a refused reopen changed the existing lane's clones, record or allocation"


def test_r3b_an_existing_member_dir_at_another_head_refuses_untouched_and_clones_no_other_member(world, tmp_path):
    """The real existing-dir case (the fixture shortcut in test_rmtree_or_refuse used to stand in for it).
    GUESS: validate_lane passes because no lane record exists, so the refusal comes from the preflight."""
    stale = _review_repo(world, "full-r3b", "repo-b")
    stale.mkdir(parents=True)
    _git(stale, "init", "-q")
    _git(stale, "-c", "user.name=t", "-c", "user.email=t@example.invalid", "commit", "-q", "--allow-empty", "-m", "elsewhere")
    before = _tree_digest(stale)
    sources = _sources(world, tmp_path, {"repo-a": "feat/x", "repo-b": "feat/x"})
    refused = _open(world, "full-r3b", "--sources-json", sources)
    assert refused.exit_code != 0, refused.output
    assert "preserved unchanged" in refused.output, refused.output
    assert "status=refused" in refused.output and "status=partial" not in refused.output, refused.output
    assert _tree_digest(stale) == before, "the existing dir was touched"
    assert not _review_repo(world, "full-r3b", "repo-a").exists(), "member 1 was cloned before member 2 was checked"


def test_a_member_clone_that_existed_before_survives_a_late_failure(world, tmp_path, monkeypatch):
    """The undo removes only what this call wrote: a clone already there, and the files in it, stay."""
    kept = _review_repo(world, "kept", "repo-a")
    kept.parent.mkdir(parents=True, exist_ok=True)
    origin = world["lane_repos"]["repo-a"]
    _git(kept.parent, "clone", "-q", "--no-local", str(origin), str(kept))
    _git(kept, "checkout", "-q", "-B", "grip-review/open", world["heads"]["repo-a"])
    _git(kept, "remote", "set-url", "origin", _git(origin, "remote", "get-url", "origin"))
    (kept / "notes.txt").write_text("reviewer notes")
    _enter_lane_fails(monkeypatch)
    failed = _open(world, "kept", "--sources-json",
                   _sources(world, tmp_path, {"repo-a": "feat/x", "repo-b": "feat/x"}))
    assert "injected: enter_lane failed" in failed.output, failed.output
    assert (kept / "notes.txt").read_text() == "reviewer notes"
    assert not _review_repo(world, "kept", "repo-b").exists()


def test_a_member_opened_at_an_override_head_passes_the_preflight(world, tmp_path):
    """`materialize_heads` names another commit for one member (a carried range rebuilt with a new committer: same tree,
    new sha). The preflight must compare the branch with that commit, not with the pin the review records."""
    src = world["lane_repos"]["repo-b"]
    pinned = world["heads"]["repo-b"]
    rebuilt = _git(src, "commit-tree", f"{pinned}^{{tree}}", "-p", f"{pinned}^", "-m", "rebuilt")
    assert rebuilt != pinned, "fixture check: the override is another commit"
    _git(src, "branch", "rebuilt", rebuilt)
    commit = world["id"].removeprefix("gr:")
    pins = tuple(project_review.ProjectReviewPin(**row) for row in grip.read_project_review_commit(world["ws"], commit))
    outcome = project_review.open_project_review(
        workspace=world["ws"], owner_unit="default", lane_name="override",
        spec=project_review.ProjectReviewSpec("gr2-project-review/v1", commit, pins),
        sources={"repo-a": (world["lane_repos"]["repo-a"], "feat/x"), "repo-b": (src, "rebuilt")},
        allow_local=True, materialize_heads={"repo-b": rebuilt},
    )
    assert outcome.status == "opened", outcome.failures
    assert _git(_review_repo(world, "override", "repo-b"), "rev-parse", "HEAD") == rebuilt
    assert _git(_review_repo(world, "override", "repo-a"), "rev-parse", "HEAD") == world["heads"]["repo-a"]
