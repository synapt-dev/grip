"""Full mode: a commit a person made with plain git inside a member is never left behind without a word."""
from __future__ import annotations

import pytest

from gr2.python_cli import griplink
from gr2.python_cli.griplink import GriplinkRefusal
from tests.test_griplink_step1 import git, world  # noqa: F401  (api and web, pushed once)
from tests.test_griplink_step3 import _peer, _read, _state, _write


def _own_commit(root, text="my own commit\n") -> str:
    api = griplink.member_dir(root, "api")
    git(api, "checkout", "-q", "--detach")
    _write(root, "api", "src/f1.py", text)
    git(api, "commit", "-q", "-a", "-m", "with plain git")
    return git(api, "rev-parse", "HEAD")


def _refused(root, verb, sha) -> None:
    before = _state(root)
    with pytest.raises(GriplinkRefusal) as exc:
        verb(root)
    said = str(exc.value)
    assert exc.value.code == 3 and said.startswith(f"api: your own commit {sha[:12]} there is on no branch"), said
    assert "gr2 commit takes its files" in said and "git -C api branch <name>" in said, said
    assert git(griplink.member_dir(root, "api"), "rev-parse", "HEAD") == sha
    assert _state(root) == before and _read(root, "api", "src/f1.py") == "my own commit\n"


def test_checkout_refuses_and_names_the_commit(world):
    sha = _own_commit(world["ws"])
    _refused(world["ws"], griplink.checkout, sha)


def test_pull_refuses_and_names_the_commit(world):
    ws, peer = world["ws"], _peer(world)
    _write(peer, "web", "src/f3.py", "peer\n")
    griplink.commit(peer, "peer", stage_all=True)
    griplink.push(peer)
    sha = _own_commit(ws)
    before = _state(ws)
    with pytest.raises(GriplinkRefusal) as exc:
        griplink.pull(ws)
    assert exc.value.code == 3 and "api" in str(exc.value)
    assert _state(ws) == before and git(griplink.member_dir(ws, "api"), "rev-parse", "HEAD") == sha


def test_after_gr2_commit_its_files_are_in_the_workspace_and_checkout_goes_on(world):
    ws = world["ws"]
    _own_commit(ws)
    griplink.commit(ws, "taken in", stage_all=True)
    griplink.checkout(ws)
    assert _read(ws, "api", "src/f1.py") == "my own commit\n"


def test_a_branch_on_it_is_enough(world):
    ws = world["ws"]
    sha = _own_commit(ws)
    git(griplink.member_dir(ws, "api"), "branch", "keep")
    griplink.checkout(ws)
    assert git(griplink.member_dir(ws, "api"), "rev-parse", "keep") == sha


def test_a_promoted_commit_that_is_not_pushed_is_no_lone_commit(world):
    ws = world["ws"]
    _write(ws, "api", "src/f1.py", "promoted\n")
    griplink.commit(ws, "change", stage_all=True)
    griplink.promote(ws, "api")
    griplink.checkout(ws)
    assert _read(ws, "api", "src/f1.py") == "promoted\n"


def test_a_second_own_commit_after_gr2_commit_is_still_named(world):
    ws = world["ws"]
    _own_commit(ws, "first\n")
    griplink.commit(ws, "taken in", stage_all=True)
    sha = _own_commit(ws)
    _refused(ws, griplink.checkout, sha)


def test_the_way_out_of_two_promoted_commits_still_works(world):
    """pull names it: "merge them in the member, gr2 commit -a, promote, then pull again"."""
    ws, peer = world["ws"], _peer(world)
    _write(peer, "api", "src/f3.py", "peer\n")
    griplink.commit(peer, "peer", stage_all=True)
    theirs = griplink.promote(peer, "api")["commit"]
    griplink.push(peer, push_members=True)
    _write(ws, "api", "src/f1.py", "mine\n")
    griplink.commit(ws, "mine", stage_all=True)
    griplink.promote(ws, "api")
    with pytest.raises(GriplinkRefusal) as exc:
        griplink.pull(ws)
    assert "merge them in the member, gr2 commit -a, promote, then pull again" in str(exc.value)
    api = griplink.member_dir(ws, "api")
    git(api, "fetch", "-q", "origin")
    git(api, "merge", "-q", "-m", "both", theirs)
    griplink.commit(ws, "both", stage_all=True)
    done = griplink.promote(ws, "api")
    assert done["commit"] == git(api, "rev-parse", "HEAD") and git(api, "merge-base", "--is-ancestor", theirs, "HEAD") == ""
    griplink.pull(ws)
    assert _read(ws, "api", "src/f1.py") == "mine\n" and _read(ws, "api", "src/f3.py") == "peer\n"


def test_a_colleague_who_only_pulls_goes_on_from_one_published_commit_to_the_next(world):
    ws, peer = world["ws"], _peer(world)
    for text in ("one\n", "one\ntwo\n"):
        _write(ws, "api", "src/f1.py", text)
        griplink.commit(ws, text, stage_all=True)
        griplink.promote(ws, "api")
        griplink.push(ws, push_members=True)
        griplink.pull(peer)
        assert _read(peer, "api", "src/f1.py") == text
