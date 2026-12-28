"""gr2 push at a full-mode root sends each promoted member to its own remote first, then the root (spec 13.2 push,
as amended for 13.8 q2). These rows drive the CLI, so they witness what an agent typing `gr2 push` gets; the
griplink-layer rows for the same behaviour are in test_griplink_step5.py.

Every row reads the member remotes and the root remote directly, before and after.
"""
from __future__ import annotations

import json
from pathlib import Path

import pytest

try:
    from typer._click.utils import strip_ansi
except ImportError:  # older Typer
    from click.utils import strip_ansi

from gr2.python_cli import griplink
from gr2.python_cli.app import app

from tests.conftest import make_cli_runner
from tests.test_griplink_step1 import git, world  # noqa: F401  (api and web, pushed once)
from tests.test_griplink_step3 import _write
from tests.test_griplink_step5 import _other_pusher, _remote_chain, _remote_main, _remote_tips


def gr2(cwd: Path, monkeypatch, *args: str):
    monkeypatch.chdir(cwd)
    return make_cli_runner().invoke(app, list(args))


def no_trace(r) -> None:
    assert "Traceback" not in (r.stdout or "") + (r.stderr or "")
    assert r.exception is None or isinstance(r.exception, SystemExit), repr(r.exception)


def _promote(ws: Path, *members: str) -> None:
    for m in members:   # a tracked file: commit -a stages changes to tracked files only, as git does
        _write(ws, m, "src/f2.py", f"{m} change\n")
    griplink.commit(ws, "change", stage_all=True)
    for m in members:
        griplink.promote(ws, m)


def _pin(ws: Path, m: str) -> str:
    return git(griplink.member_dir(ws, m), "rev-parse", "HEAD")


def test_r1_push_sends_both_promoted_members_then_the_root_and_deletes_their_chains(world, monkeypatch):
    ws = world["ws"]
    _write(ws, "api", "src/f1.py", "api change 1\n")
    _write(ws, "web", "src/f3.py", "web change 3\n")
    griplink.commit(ws, "both", stage_all=True)
    assert gr2(ws, monkeypatch, "push").exit_code == 0  # the chains go to the root remote first
    assert _remote_chain(world, "api") and _remote_chain(world, "web")
    griplink.promote(ws, "api")
    griplink.promote(ws, "web")
    r = gr2(ws, monkeypatch, "push", "--json")
    no_trace(r)
    assert r.exit_code == 0, (r.stdout, r.stderr)
    assert json.loads(r.stdout)["member_remotes"] == ["api", "web"]
    for m in ("api", "web"):
        assert _remote_main(world, m) == _pin(ws, m)  # each member remote's main is the promoted pin
        assert _remote_chain(world, m) == ""          # and the chain it carried is gone from the root remote


def test_r2_a_moved_member_remote_refuses_by_name_and_nothing_moves(world, monkeypatch):
    ws = world["ws"]
    _promote(ws, "api", "web")
    _other_pusher(world, "api", "src/other.py", "other desk\n")
    before = _remote_tips(world)
    r = gr2(ws, monkeypatch, "push")
    no_trace(r)
    assert r.exit_code != 0
    err = strip_ansi(r.stderr)
    assert "api: the member remote moved" in err and "gr2 promote api again, then push" in err
    assert _remote_tips(world) == before  # web was not sent, and the root did not move


def test_r2b_two_moved_member_remotes_are_both_named(world, monkeypatch):
    ws = world["ws"]
    _promote(ws, "api", "web")
    _other_pusher(world, "api", "src/other.py", "other desk\n")
    _other_pusher(world, "web", "src/other.py", "other desk\n")
    before = _remote_tips(world)
    r = gr2(ws, monkeypatch, "push")
    no_trace(r)
    assert r.exit_code != 0
    err = strip_ansi(r.stderr)
    assert "api: the member remote moved" in err and "web: the member remote moved" in err
    assert _remote_tips(world) == before


def test_r3_nothing_promoted_sends_no_member_and_says_so_by_an_empty_list(world, monkeypatch):
    ws = world["ws"]
    _write(ws, "api", "src/f1.py", "api change 1\n")
    griplink.commit(ws, "api only, not promoted", stage_all=True)
    before = (_remote_main(world, "api"), _remote_main(world, "web"))
    r = gr2(ws, monkeypatch, "push", "--json")
    no_trace(r)
    assert r.exit_code == 0, (r.stdout, r.stderr)
    got = json.loads(r.stdout)
    assert "member_remotes" in got and got["member_remotes"] == []  # present and empty, never absent
    assert "sent to their remotes" not in r.stdout + r.stderr
    assert (_remote_main(world, "api"), _remote_main(world, "web")) == before


def test_r4_the_roots_own_refusal_fires_before_any_member_is_touched(world, monkeypatch):
    ws = world["ws"]
    tip = git(ws, "rev-parse", "HEAD")   # another writer moves the root remote's main, as step 1's fetch-first row does
    other = git(ws, "commit-tree", f"{tip}^{{tree}}", "-p", tip, "-m", "another writer")
    git(ws, "push", "-q", str(world["remote"]), f"{other}:refs/heads/main")
    _promote(ws, "api")
    before_api = _remote_main(world, "api")
    r = gr2(ws, monkeypatch, "push")
    no_trace(r)
    assert r.exit_code != 0
    assert "fetch first" in strip_ansi(r.stderr)
    assert _remote_main(world, "api") == before_api  # the promoted member was not sent


def test_r5_push_help_names_the_member_send(monkeypatch, tmp_path):
    r = gr2(tmp_path, monkeypatch, "push", "--help")
    assert r.exit_code == 0
    text = " ".join(strip_ansi(r.stdout).split())
    assert "sends each promoted member to its own remote first, then pushes the root" in text


def test_r7_a_member_hook_that_refuses_stops_every_member_and_the_root(world, monkeypatch):
    ws = world["ws"]
    _promote(ws, "api", "web")
    hook = griplink.member_dir(ws, "web") / ".git" / "hooks" / "pre-push"
    hook.write_text("#!/bin/sh\necho 'web: this remote is gated' >&2\nexit 1\n")
    hook.chmod(0o755)
    before = _remote_tips(world)
    r = gr2(ws, monkeypatch, "push")
    no_trace(r)
    assert r.exit_code != 0
    err = strip_ansi(r.stderr)
    assert "web: the dry run to its remote refused" in err and "web: this remote is gated" in err
    assert _remote_tips(world) == before  # api sorts first and passed its own dry run, and still did not move
