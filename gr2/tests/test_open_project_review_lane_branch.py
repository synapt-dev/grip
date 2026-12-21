"""`gr2 review open-project` on a real two-repo workspace whose members are checked out on main.

On grip dev 61768541 the review lane's branch label was hard-coded "main", the branch every member clone had checked out,
so the lane isolation check refused every open on such a workspace; the unit fixtures passed only because their members
had no checkout at the spec path. These rows build the workspace the README builds and drive the verbs as a user does.
"""

from __future__ import annotations

import hashlib
import json
import subprocess
from pathlib import Path

import pytest
from typer.testing import CliRunner

from gr2.python_cli import app as app_module
from gr2.python_cli.app import app
from gr2.python_cli.push import review_lane_write_refusal

runner = CliRunner()
REOPEN_HINT = "A project review opens into a lane name not yet in use: pass a new <lane_name>, such as review-<name>."


def _git(cwd: Path, *args: str) -> str:
    return subprocess.run(["git", *args], cwd=cwd, check=True, capture_output=True, text=True).stdout.strip()


def _gr2(*args: str):
    return runner.invoke(app, [str(a) for a in args], catch_exceptions=False)


@pytest.fixture
def world(tmp_path: Path, monkeypatch) -> dict:
    """Two members cloned side by side and checked out on main, a feature lane committed, recorded and pushed."""
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    monkeypatch.setenv("GIT_TERMINAL_PROMPT", "0")
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    (tmp_path / "home").mkdir()
    for name in ("GIT_AUTHOR_NAME", "GIT_COMMITTER_NAME"):
        monkeypatch.setenv(name, "Probe")
    for name in ("GIT_AUTHOR_EMAIL", "GIT_COMMITTER_EMAIL"):
        monkeypatch.setenv(name, "probe@example.invalid")
    ws = tmp_path / "ws"
    ws.mkdir()
    remotes = {}
    for name in ("repo-a", "repo-b"):
        remote = tmp_path / "remotes" / f"{name}.git"
        remote.parent.mkdir(exist_ok=True)
        _git(tmp_path, "init", "-q", "--bare", "-b", "main", str(remote))
        _git(tmp_path, "clone", "-q", str(remote), str(ws / name))
        clone = ws / name
        _git(clone, "checkout", "-q", "-B", "main")
        (clone / "README").write_text(f"{name}\n")
        _git(clone, "add", "README")
        _git(clone, "commit", "-qm", "init")
        _git(clone, "push", "-q", "origin", "main")
        remotes[name] = remote
    monkeypatch.chdir(ws)
    for argv in (
        ("workspace", "init", ws),
        ("store", "init", ws),
        ("store", "commit", "-C", ws, "-m", "first snapshot"),
        ("lane", "create", ws, "default", "feat-x", "--repos", "repo-a,repo-b", "--branch", "feat/x"),
        ("lane", "enter", ws, "default", "feat-x", "--actor", "human:you"),
    ):
        result = _gr2(*argv)
        assert result.exit_code == 0, (argv, result.output)
    lane_repos = {name: ws / "agents" / "default" / "lanes" / "feat-x" / name for name in remotes}
    for name, path in lane_repos.items():
        (path / "README").write_text(f"{name}: a change\n")
        assert _gr2("add", ".", "--repo-path", path).exit_code == 0
    assert _gr2("commit", "-m", "change", "--workspace-root", ws, "--owner-unit", "default").exit_code == 0
    created = _gr2("review", "create-project", ws, "default", "feat-x")
    assert created.exit_code == 0, created.output
    review_id = created.stdout.split()[0]
    assert review_id.startswith("gr:"), created.output
    pushed = _gr2("lane", "push", ws, "default", "feat-x")
    assert pushed.exit_code == 0, pushed.output
    heads = {name: _git(path, "rev-parse", "HEAD") for name, path in lane_repos.items()}
    for name in remotes:
        assert _git(ws / name, "branch", "--show-current") == "main", "fixture check: each member is checked out on main"
    return {"ws": ws, "id": review_id, "remotes": remotes, "lane_repos": lane_repos, "heads": heads}


def _open(world: dict, lane: str, *extra: str):
    return _gr2("review", "open-project", world["ws"], world["id"], "default", lane, "--enter", "--allow-local", *extra)


def _review_repo(world: dict, lane: str, name: str) -> Path:
    return world["ws"] / "reviews" / "default" / lane / "repos" / name


def _lane_doc(world: dict, lane: str) -> Path:
    return world["ws"] / ".grip" / "state" / "lanes" / "default" / lane / "lane.toml"


def _remote_review_refs(world: dict) -> int:
    return sum(_git(r.parent, "ls-remote", str(r)).count("refs/heads/review/") for r in world["remotes"].values())


def _sources_json(world: dict, tmp_path: Path) -> Path:
    path = tmp_path / "sources.json"
    path.write_text(json.dumps({name: {"source": str(repo), "branch": "feat/x"} for name, repo in world["lane_repos"].items()}))
    return path


def _tree_digest(root: Path) -> str:
    digest = hashlib.sha256()
    for path in sorted(root.rglob("*")):
        rel = path.relative_to(root).as_posix()
        digest.update(rel.encode() + b"\0")
        if path.is_file() and not path.is_symlink():
            digest.update(path.read_bytes())
    return digest.hexdigest()


def test_r3_open_enter_and_exit_keep_each_review_repo_at_its_reviewed_head(world):
    opened = _open(world, "review-feat-x")
    assert opened.exit_code == 0 and "status=opened lane=review-feat-x" in opened.output, opened.output
    for name, head in world["heads"].items():
        repo = _review_repo(world, "review-feat-x", name)
        assert _git(repo, "rev-parse", "HEAD") == head, name
        assert _git(repo, "branch", "--show-current") == "review/review-feat-x", name
    exited = _gr2("lane", "exit", world["ws"], "default", "--actor", "human:you")
    assert exited.exit_code == 0, exited.output
    for name, head in world["heads"].items():
        assert _git(_review_repo(world, "review-feat-x", name), "rev-parse", "HEAD") == head, name


def test_r4_reusing_the_authors_lane_name_refuses_before_any_clone(world):
    refused = _open(world, "feat-x")
    assert refused.exit_code != 0 and "status=refused" in refused.output, refused.output
    assert "refusing to replace existing lane" in refused.output and REOPEN_HINT in refused.output
    assert not (world["ws"] / "reviews" / "default" / "feat-x").exists()


def test_r6_lane_push_refuses_a_default_project_review_lane(world):
    assert _open(world, "review-feat-x").exit_code == 0
    pushed = _gr2("lane", "push", world["ws"], "default", "review-feat-x")
    assert pushed.exit_code != 0
    assert "is a review-ephemeral lane (read-only, disposable): it cannot be pushed" in pushed.output, pushed.output
    assert _remote_review_refs(world) == 0


def test_r6_lane_push_refuses_a_full_clone_project_review_lane(world, tmp_path):
    opened = _open(world, "full-x", "--sources-json", _sources_json(world, tmp_path))
    assert opened.exit_code == 0, opened.output
    assert 'lane_kind = "materialized"' in _lane_doc(world, "full-x").read_text(), "fixture check: the full-clone kind"
    pushed = _gr2("lane", "push", world["ws"], "default", "full-x")
    assert pushed.exit_code != 0
    assert "is a project review lane (opened by `gr2 review open-project`): it cannot be pushed" in pushed.output, pushed.output
    assert _remote_review_refs(world) == 0


def test_r6_control_a_pull_request_review_lane_is_not_refused():
    doc = {"lane_type": "review", "lane_kind": "materialized", "creation_source": "pull-request"}
    assert review_lane_write_refusal(doc, "default", "review-7", "pushed") is None


def test_r7_reopening_the_same_lane_name_refuses_and_leaves_the_first_open_untouched(world):
    assert _open(world, "review-feat-x").exit_code == 0
    review_root = world["ws"] / "reviews" / "default" / "review-feat-x"
    before_tree = _tree_digest(review_root)
    before_doc = _lane_doc(world, "review-feat-x").read_bytes()
    before_reviews = sorted(p.name for p in (world["ws"] / "reviews" / "default").iterdir())
    again = _open(world, "review-feat-x")
    assert again.exit_code != 0 and "status=refused" in again.output, again.output
    assert REOPEN_HINT in again.output, again.output
    assert _tree_digest(review_root) == before_tree
    assert _lane_doc(world, "review-feat-x").read_bytes() == before_doc
    assert sorted(p.name for p in (world["ws"] / "reviews" / "default").iterdir()) == before_reviews
    for name, head in world["heads"].items():
        assert _git(_review_repo(world, "review-feat-x", name), "rev-parse", "HEAD") == head, name


def test_r8_a_lane_name_git_cannot_take_as_a_branch_refuses_before_any_clone(world):
    refused = _open(world, "a b")
    assert refused.exit_code != 0, refused.output
    assert "lane name 'a b' cannot name a review branch: 'review/a b' is not a valid branch name" in refused.output
    assert not (world["ws"] / "reviews" / "default" / "a b").exists()
    assert not _lane_doc(world, "a b").exists()
    control = _open(world, "ab")
    assert control.exit_code == 0 and "status=opened lane=ab" in control.output, control.output


def test_r9_pr_create_refuses_a_project_review_lane_before_the_platform(world, monkeypatch):
    calls: list[str] = []

    def adapter(platform):
        calls.append(platform)
        raise AssertionError("pr create reached the platform adapter for a review lane")

    monkeypatch.setattr(app_module.platform_ops, "get_platform_adapter", adapter)
    assert _open(world, "review-feat-x").exit_code == 0
    created = _gr2("pr", "create", world["ws"], "default", "review-feat-x")
    assert created.exit_code != 0
    assert "is a review-ephemeral lane (read-only, disposable): it cannot be opened as a PR" in created.output, created.output
    assert calls == []


def test_r9_pr_create_refuses_a_full_clone_project_review_lane_before_the_platform(world, tmp_path, monkeypatch):
    calls: list[str] = []

    def adapter(platform):
        calls.append(platform)
        raise AssertionError("pr create reached the platform adapter for a review lane")

    monkeypatch.setattr(app_module.platform_ops, "get_platform_adapter", adapter)
    assert _open(world, "full-x", "--sources-json", _sources_json(world, tmp_path)).exit_code == 0
    created = _gr2("pr", "create", world["ws"], "default", "full-x")
    assert created.exit_code != 0
    assert "is a project review lane (opened by `gr2 review open-project`): it cannot be opened as a PR" in created.output, created.output
    assert calls == []
