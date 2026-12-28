"""gr2 status names every member whose change `gr2 commit` would take.

A member with both staged and unstaged changes prints both lines; the staged line names no paths; a member whose
checkout lacks its pin is named and status still exits 0; a git call that fails or times out names the member as
unreadable, never clean. Each row has a mutant that turns it red, named in the row's last comment.
"""
from __future__ import annotations

import subprocess
from pathlib import Path

import pytest

from gr2.python_cli import griplink
from gr2.python_cli.griplink import GriplinkRefusal

from tests.test_griplink_step1 import _stage, git, world  # noqa: F401  (api and web, pushed once)
from tests.test_griplink_step3 import _desk, _peer, _pin_lost, _read, _state

FIRST = "status: on main, upstream origin/main; nothing to commit"
STAGED = '{m}: changes staged for gr2 commit (use "gr2 commit")'
UNSTAGED = '{m}: changes not staged for commit: {p} (use "git add" inside {m}, or "gr2 commit -a")'

CHANGE = ("for a branch in each member, which gr2 review pin takes: gr2 change <branch> -m <message> "
          "--repo-path {m}, at the root")


def _lines(ws) -> list[str]:
    return griplink.status_lines(griplink.status(ws))


def test_r1_a_clean_root_prints_only_the_first_line(world):
    assert _lines(world["ws"]) == [FIRST]


def test_r2_an_unstaged_only_member_prints_the_unstaged_line_and_no_staged_line(world):
    ws = world["ws"]
    (ws / "web" / "src" / "f2.py").write_text("web edit\n")
    assert _lines(ws) == [FIRST, UNSTAGED.format(m="web", p="src/f2.py"), CHANGE.format(m="web")]


def test_r3_a_staged_only_member_prints_the_staged_line_with_no_paths(world):  # M1: drop the staged loop -> red
    ws = world["ws"]
    _stage(ws / "api", "src/f2.py", "api staged\n")
    got = _lines(ws)
    assert got == [FIRST, STAGED.format(m="api")]
    assert "f2.py" not in got[1], "the staged line names no paths"


def test_r4_a_member_with_both_kinds_prints_both_lines(world):  # M2: skip members already unstaged -> red
    ws = world["ws"]
    _stage(ws / "web", "src/f1.py", "web staged\n")
    (ws / "web" / "src" / "f2.py").write_text("web unstaged\n")
    assert _lines(ws) == [FIRST, UNSTAGED.format(m="web", p="src/f2.py"), STAGED.format(m="web")]


def test_r4b_two_members_one_of_each_kind_print_each_once(world):
    ws = world["ws"]
    (ws / "web" / "src" / "f2.py").write_text("web unstaged\n")
    _stage(ws / "api", "src/f1.py", "api staged\n")
    assert _lines(ws) == [FIRST, UNSTAGED.format(m="web", p="src/f2.py"), CHANGE.format(m="web"),
                          STAGED.format(m="api")]


def test_r5_a_staged_change_already_in_a_gripcommit_is_not_named(world):  # M3: print any staged diff -> red
    ws = world["ws"]
    _stage(ws / "api", "src/f2.py", "api staged\n")
    assert STAGED.format(m="api") in _lines(ws)
    griplink.commit(ws, "api change")
    assert [x for x in _lines(ws) if "staged for gr2 commit" in x] == []


def test_r6_a_member_whose_checkout_lacks_its_pin_is_named_and_status_still_returns(world):  # M4: raw git error -> red
    d, pin = _pin_lost(world)
    found = griplink.status(d)
    assert found["pinless"] == {"api": pin[:12]}
    assert f"api: its checkout does not hold its recorded pin {pin[:12]}" in griplink.status_lines(found)


def test_r7_a_git_call_that_times_out_names_the_member_unreadable_never_clean(world, monkeypatch):  # M5: rc 124 clean
    ws = world["ws"]
    _stage(ws / "api", "src/f2.py", "api staged\n")
    real = griplink.gitops.run

    def timing_out(cwd, *args, **kw):
        if args and args[0] == "diff-index" and "api.griplink" in Path(cwd).parts:
            return subprocess.CompletedProcess(["git", *args], 124, stdout=b"", stderr=b"git timed out")
        return real(cwd, *args, **kw)

    monkeypatch.setattr(griplink.gitops, "run", timing_out)
    found = griplink.status(ws)
    assert found["unreadable"] == ["api"]
    assert any(x.startswith("api: git could not be read") for x in griplink.status_lines(found))
    assert STAGED.format(m="api") not in griplink.status_lines(found)


def test_r8_a_member_with_no_checkout_is_not_named_staged_pinless_or_unreadable(world):  # M6: drop the no-checkout skip
    d = _desk(world)  # a clone of the root, never checked out: no member has a checkout here
    found = griplink.status(d)
    assert (found["staged"], found["pinless"], found["unreadable"]) == ([], {}, [])
    assert not any(x.startswith(("api:", "web:")) for x in griplink.status_lines(found))
    griplink.checkout(d)  # the control: the same desk once api has a checkout and a staged change is named
    _stage(griplink.member_dir(d, "api"), "src/f2.py", "api staged\n")
    assert STAGED.format(m="api") in griplink.status_lines(griplink.status(d))


def test_r9_a_staged_only_member_refuses_the_pull_and_changes_nothing(world):  # M7: uncommitted() skips _staged_pending
    ws = world["ws"]
    p = _peer(world)
    (p / "web" / "src" / "f3.py").write_text("peer\n")
    griplink.commit(p, "peer", stage_all=True)
    griplink.push(p)
    _stage(ws / "api", "src/f2.py", "api staged\n")  # staged, never written unstaged: only the staged check can see it
    before = _state(ws)
    with pytest.raises(GriplinkRefusal) as exc:
        griplink.pull(ws)
    assert exc.value.code == 3 and str(exc.value).startswith("your changes in api are not committed"), str(exc.value)
    assert _state(ws) == before and _read(ws, "api", "src/f2.py") == "api staged\n"
