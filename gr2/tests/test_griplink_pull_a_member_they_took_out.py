"""gr2 pull when the other person took a member out of the root by hand: with work of mine in it the pull refuses before
anything moves, and with none the member goes and my other work stays."""
from __future__ import annotations

from pathlib import Path

import pytest

from gr2.python_cli import griplink
from gr2.python_cli.app import app
from gr2.python_cli.griplink import GriplinkRefusal
from tests.conftest import make_cli_runner
from tests.test_griplink_pull_a_change_the_remote_lost import _lose_the_change_on_the_server
from tests.test_griplink_pull_onto_a_published_commit import FIFTH, LAST, _commit, _has
from tests.test_griplink_step1 import git, world  # noqa: F401  (api and web, pushed once)
from tests.test_griplink_step3 import _read, _state, _write
from tests.test_griplink_two_people_one_file import _nine_lines_in_api


def _take_api_out(peer: Path, push: bool = True, m: str = "api") -> None:
    git(peer, "rm", "-r", "-q", "--cached", f"{m}.griplink")
    git(peer, "config", "-f", ".gitmodules", "--remove-section", f"submodule.{m}")
    git(peer, "add", ".gitmodules")
    git(peer, "commit", "-q", "-m", f"{m} taken out by hand")
    if push:
        git(peer, "push", "-q", "origin", "HEAD:refs/heads/main")


def _refused(ws: Path) -> str:
    before = _state(ws)
    for _ in range(2):  # again, since the first one must leave a root that still pulls
        with pytest.raises(GriplinkRefusal, match="^api: the other side took api out of this workspace") as e:
            griplink.pull(ws)
        assert e.value.code == 3 and _state(ws) == before
    said = str(e.value)
    assert git(ws, "rev-parse", "--short", "HEAD") in said and "ask them to put it back, then gr2 pull again" in said, said
    return said


@pytest.mark.parametrize("sent", ["not sent", "sent", "sent, then deleted on the server"])
def test_my_commits_in_a_member_they_took_out_refuse_and_both_printed_ways_end_well(world, sent):
    ws, peer = _nine_lines_in_api(world)
    if sent != "not sent":
        _commit(ws, "sent", LAST)
        griplink.push(ws)
        griplink.pull(peer)
    if "deleted" in sent:
        _lose_the_change_on_the_server(world["remote"])
    _take_api_out(peer)
    _commit(ws, "gone on", FIFTH)
    assert _refused(ws).endswith(
        "put the files back as they were, gr2 commit -a, then gr2 pull; the folder api stays on your disk"
    )
    assert _has(ws, FIFTH)
    _commit(ws, "put back", ("five\n", "5\n"))
    done = griplink.pull(ws)
    assert done["taken_out"] == ["api"] and done["dropped"] == [], done
    assert "api" not in griplink._links(ws, griplink._tree_of(ws, "HEAD"))
    assert not (ws / "api.griplink" / griplink.HEADF).exists()
    assert not [f for f in griplink._fields(ws, griplink._tree_of(ws, griplink.STOOK)) if f.startswith("api.")]
    assert griplink.pull(ws)["how"] == "up to date"
    _write(ws, "web", "src/after.txt", "after\n")  # the workspace goes on without it
    git(griplink.member_dir(ws, "web"), "add", "src/after.txt")
    griplink.commit(ws, "after", stage_all=True)
    griplink.push(ws, push_members=True)
    griplink.pull(peer)
    assert _read(peer, "web", "src/after.txt") == "after\n"


def test_the_other_way_they_put_it_back_and_my_work_goes_on(world):
    ws, peer = _nine_lines_in_api(world)
    _take_api_out(peer)
    _commit(ws, "gone on", FIFTH)
    _refused(ws)
    git(peer, "revert", "--no-edit", "HEAD")
    git(peer, "push", "-q", "origin", "HEAD:refs/heads/main")
    assert griplink.pull(ws)["how"] == "merged"
    assert _has(ws, FIFTH)
    griplink.promote(ws, "api")
    griplink.push(ws, push_members=True)
    assert _has(ws, FIFTH)


def test_work_i_published_there_is_refused_with_the_one_way_that_is_true(world):
    ws, peer = _nine_lines_in_api(world)
    _take_api_out(peer)
    _commit(ws, "gone on", FIFTH)
    griplink.promote(ws, "api")
    assert _refused(ws).endswith("ask them to put it back, then gr2 pull again")


@pytest.mark.parametrize("elsewhere", [False, True])
def test_a_member_they_took_out_that_holds_no_work_of_mine_goes_and_my_other_work_stays(world, elsewhere):
    ws, peer = _nine_lines_in_api(world)
    _take_api_out(peer)
    if elsewhere:
        _write(ws, "web", "src/mine.txt", "mine\n")
        git(griplink.member_dir(ws, "web"), "add", "src/mine.txt")
        griplink.commit(ws, "in web", stage_all=True)
    done = griplink.pull(ws)
    assert (done["how"], done["taken_out"]) == ("merged" if elsewhere else "fast-forward", ["api"])
    assert "api" not in griplink._links(ws, griplink._tree_of(ws, "HEAD"))
    assert griplink.pull(ws)["how"] == "up to date"
    if elsewhere:
        assert _read(ws, "web", "src/mine.txt") == "mine\n"
        griplink.push(ws)


@pytest.mark.parametrize("known", [False, True], ids=["I never had their change", "I had an earlier one"])
def test_a_change_the_server_still_holds_of_a_member_they_took_out_is_not_left_here(world, known):
    ws, peer = _nine_lines_in_api(world)
    if known:
        _commit(peer, "theirs", FIFTH)
        griplink.push(peer)
        griplink.pull(ws)
        assert griplink._cur(ws, griplink.member_ref("api"))
    _commit(peer, "theirs, last", LAST)
    griplink.push(peer)
    _take_api_out(peer)
    for _ in range(2):  # the second pull has no member to take out, and the server has the change still
        griplink.pull(ws)
        assert griplink._cur(ws, griplink.member_ref("api")) is None


def test_a_member_they_added_and_changed_and_took_out_between_two_of_my_pulls_leaves_nothing_here(world):
    ws, peer = _nine_lines_in_api(world)
    griplink.add(peer, "extra", str(world["tmp"] / "remote-web.git"))
    _write(peer, "extra", "src/f1.py", "theirs\n")
    griplink.commit(peer, "extra, changed", stage_all=True)
    griplink.push(peer)
    _take_api_out(peer, m="extra")
    ref = griplink.member_ref("extra")
    assert griplink._cur(world["remote"], ref)  # the server has the change still
    for _ in range(2):
        griplink.pull(ws)
        assert griplink._cur(ws, ref) is None and "extra" not in griplink._links(ws, griplink._tree_of(ws, "HEAD"))


@pytest.mark.parametrize("change", ["none", "sent", "not sent", "from the other side"])
def test_who_took_a_member_out_works_on_and_so_does_the_other_side(world, change):
    ws, peer = _nine_lines_in_api(world)
    if change != "none":
        _commit(ws if change.startswith("from") else peer, "before", LAST)
    if change == "sent":
        griplink.push(peer)
        griplink.pull(ws)
    elif change.startswith("from"):
        griplink.push(ws)
        griplink.pull(peer)
    _take_api_out(peer, push=False)
    for who, other, name in ((peer, ws, "one"), (ws, peer, "two"), (peer, ws, "three")):
        _write(who, "web", f"src/{name}.txt", f"{name}\n")
        git(griplink.member_dir(who, "web"), "add", f"src/{name}.txt")
        griplink.commit(who, name, stage_all=True)
        griplink.push(who, push_members=True)
        griplink.pull(other)
        assert _read(other, "web", f"src/{name}.txt") == f"{name}\n"
        for root in (who, other):
            for at in ("HEAD", griplink.STOOK):
                assert "api" not in griplink._links(root, griplink._tree_of(root, at)), (name, at)


def test_pull_and_push_say_that_a_member_is_gone_and_only_then(world, monkeypatch):
    ws, peer = _nine_lines_in_api(world)
    run = make_cli_runner()

    def said(root: Path, *argv: str) -> str:
        monkeypatch.chdir(root)
        r = run.invoke(app, list(argv))
        assert r.exit_code == 0, r.output
        return r.output

    _write(peer, "web", "src/one.txt", "1\n")
    git(griplink.member_dir(peer, "web"), "add", "src/one.txt")
    griplink.commit(peer, "one", stage_all=True)
    assert "no longer in the workspace" not in said(peer, "push") + said(ws, "pull")
    _take_api_out(peer, push=False)
    assert "api: no longer in the workspace\n" in said(peer, "push")
    assert "api: no longer in the workspace; its folder stays on your disk\n" in said(ws, "pull")
    assert "no longer in the workspace" not in said(ws, "pull") + said(peer, "push")
