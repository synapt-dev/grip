"""gr2 pull after a promote and before the push: the root's remote still has the change I promoted. It is in my own
history already, so the pull brings nothing of it back."""
from __future__ import annotations

from pathlib import Path

import pytest

from gr2.python_cli import griplink
from tests.test_griplink_pull_onto_a_published_commit import FIFTH, FIRST, LAST, N, _commit, _has, _publish
from tests.test_griplink_step1 import git, world  # noqa: F401  (api and web, pushed once)
from tests.test_griplink_step3 import _read, _state, _write
from tests.test_griplink_two_people_one_file import _nine_lines_in_api


def _sent(world) -> list[str]:
    """The changes the root's remote holds."""
    return git(world["remote"], "for-each-ref", "--format=%(refname)", f"{griplink.NS}/__members__/").split()


def _nothing_open(root: Path) -> None:
    found = griplink.status(root)
    assert not (found["staged"] or found["moved"] or found["travelling"] or found["unstaged"]), found
    assert git(root, "status", "--porcelain") == ""


@pytest.mark.parametrize("pulls", [0, 1, 2], ids=["no pull (control)", "one pull", "two pulls"])
def test_send_promote_pull_push_leaves_nothing_open_for_either_person(world, pulls):
    ws, peer = _nine_lines_in_api(world)
    _commit(ws, "mine", LAST)
    griplink.push(ws)
    assert len(_sent(world)) == 1
    griplink.promote(ws, "api")
    before = _state(ws)
    for _ in range(pulls):
        done = griplink.pull(ws)
        assert done["how"] == "up to date" and done["updated"] == done["merged"] == [], done
        assert _state(ws) == before
        _nothing_open(ws)
    griplink.push(ws, push_members=True)
    assert _sent(world) == []
    griplink.pull(peer)
    _nothing_open(peer)
    _commit(peer, "theirs", FIRST)
    _publish(peer)
    griplink.pull(ws)  # it used to stop here: "your changes in api are not committed"
    _nothing_open(ws)
    assert _has(ws, FIRST, LAST) and _has(peer, FIRST, LAST)


@pytest.mark.parametrize("next_edit", [FIFTH, ("nine\n", "NINE\n"), ("nine\n", "9\n")],
                         ids=["another line", "the same line again", "taken out again"])
def test_a_new_change_after_the_promote_is_not_merged_with_the_old_one(world, next_edit):
    ws, peer = _nine_lines_in_api(world)
    _commit(ws, "mine", LAST)
    griplink.push(ws)
    griplink.promote(ws, "api")
    _commit(ws, "my next", next_edit)
    want, before = _read(ws, "api", N), _state(ws)
    done = griplink.pull(ws)
    assert done["merged"] == [] and _state(ws) == before, done
    assert _read(ws, "api", N) == want
    _publish(ws)
    assert _sent(world) == [] and _read(ws, "api", N) == want
    said = git(griplink.member_dir(ws, "api"), "log", "--format=%s").splitlines()
    assert said[:2] == ["my next", "mine"], said
    griplink.pull(peer)
    assert _read(peer, "api", N) == want
    _nothing_open(peer)


def test_a_change_i_sent_and_took_back_does_not_return(world):
    ws, peer = _nine_lines_in_api(world)
    _commit(ws, "mine", LAST)
    griplink.push(ws)
    griplink.pull(peer)
    _commit(ws, "not after all", (LAST[1], LAST[0]))
    griplink.pull(ws)
    assert "9\n" in _read(ws, "api", N) and "nine\n" not in _read(ws, "api", N)
    griplink.push(ws, push_members=True)
    griplink.pull(peer)
    assert _read(peer, "api", N) == _read(ws, "api", N)


def test_a_change_i_only_fetched_is_not_mine_and_comes_in(world):
    ws, peer = _nine_lines_in_api(world)
    _commit(peer, "theirs", FIRST)
    griplink.push(peer)
    git(ws, "fetch", "-q", "origin", "+refs/heads/*:refs/remotes/origin/*",
        f"+{griplink.NS}/*:refs/remotes/origin/grip/*")
    assert "1\n" in _read(ws, "api", N)
    griplink.pull(ws)
    assert _has(ws, FIRST) and griplink.status(ws)["travelling"] == ["api"]


def test_an_open_change_that_goes_on_from_what_i_sent_stays_open(world):
    ws, _ = _nine_lines_in_api(world)
    _commit(ws, "mine", LAST)
    griplink.push(ws)
    _commit(ws, "gone on, not promoted", FIFTH)
    before = _state(ws)
    griplink.pull(ws)
    assert _state(ws) == before and _has(ws, FIFTH, LAST)
    assert griplink.status(ws)["travelling"] == ["api"]


@pytest.mark.parametrize("next_edit", [None, FIFTH], ids=["nothing after", "a new change after"])
def test_the_other_person_moved_another_member_meanwhile(world, next_edit):
    """The root moved on the remote, so this pull merges two roots; the change I promoted is still in theirs."""
    ws, peer = _nine_lines_in_api(world)
    _commit(ws, "mine", LAST)
    griplink.push(ws)
    griplink.pull(peer)
    _write(peer, "web", "src/f1.py", "theirs\n")
    griplink.commit(peer, "web work", stage_all=True)
    griplink.push(peer)
    griplink.promote(ws, "api")
    if next_edit:
        _commit(ws, "my next", next_edit)
    want = _read(ws, "api", N)
    done = griplink.pull(ws)
    assert "api" not in done["merged"], done
    assert _read(ws, "api", N) == want and _read(ws, "web", "src/f1.py") == "theirs\n"
    found = griplink.status(ws)
    assert sorted(found["travelling"]) == (["api", "web"] if next_edit else ["web"]) and not found["staged"], found
    _publish(ws)
    griplink.pull(peer)
    assert _read(peer, "api", N) == want and _read(peer, "web", "src/f1.py") == "theirs\n"


def test_a_change_i_took_back_by_a_reset_comes_in_again_as_in_git(world):
    ws, _ = _nine_lines_in_api(world)
    was = git(ws, "rev-parse", "HEAD")
    _commit(ws, "mine", LAST)
    griplink.push(ws)
    git(ws, "reset", "-q", "--hard", was)
    git(ws, "update-ref", "-d", griplink.member_ref("api"))
    git(griplink.member_dir(ws, "api"), "reset", "-q", "--hard")  # the change stands staged there too
    assert not _has(ws, LAST)
    griplink.pull(ws)
    assert _has(ws, LAST) and griplink.status(ws)["travelling"] == ["api"]


@pytest.mark.parametrize("then", ["pull", "commit", "promote"])
def test_a_plain_git_clone_that_pulls_first_gets_the_open_change_with_its_name(world, then):
    """The open change is in the clone's history, but its root still carries it, so it is not over."""
    ws, _ = _nine_lines_in_api(world)
    _commit(ws, "mine", LAST)
    griplink.push(ws)
    new = world["tmp"] / "new"
    git(world["tmp"], "clone", "-q", str(world["remote"]), str(new))
    griplink.pull(new)
    ref = griplink.member_ref("api")
    assert git(new, "rev-parse", ref) == git(ws, "rev-parse", ref)
    griplink.checkout(new)
    assert _has(new, LAST) and griplink.status(new)["travelling"] == ["api"]
    if then == "pull":
        before = _state(new)
        griplink.pull(new)
        assert _state(new) == before
        return
    if then == "commit":
        _commit(new, "gone on", FIRST)
    griplink.promote(new, "api")
    griplink.push(new, push_members=True)
    assert _sent(world) == []
    griplink.pull(ws)
    assert _has(ws, LAST) and (then != "commit" or _has(ws, FIRST))
    _nothing_open(ws)
