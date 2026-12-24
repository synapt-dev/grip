"""A full-mode root goes to a remote on another host only when this clone has said that the remote is private.

The root's history holds its members' changed files and `.gitmodules` holds their addresses, so whoever reads the root's
remote reads the members. A made-up address that names a host is `file://localhost<path>`: git writes to the bare repo
there, so a row can look at what arrived.

What must turn a row red:
  * no look at all, or a look after the members were sent   -> P1, P2
  * the word is not kept, or counts for any address         -> P3, P4
  * the fetch address is judged and not the push address    -> P5, P6
  * members' own words are asked for and then trusted       -> P7
  * the look also stops a path on this machine              -> P0
"""
from __future__ import annotations

from pathlib import Path

import pytest

from gr2.python_cli import griplink
from tests.test_root_push_default import git, gr2, no_trace, refs
from tests.test_griplink_step1 import ENV


def _far(bare: Path) -> str:
    return f"file://localhost{bare}"


@pytest.fixture
def ws(tmp_path: Path, monkeypatch) -> Path:
    """A root with one member whose change is committed at the root, and no remote yet; `root.git` is empty."""
    for k, v in ENV.items():
        monkeypatch.setenv(k, v)
    src = tmp_path / "src-api"
    src.mkdir()
    git(src, "init", "-q", "-b", "main")
    (src / "a.txt").write_text("v1\n")
    git(src, "add", "a.txt")
    git(src, "commit", "-q", "-m", "base")
    git(tmp_path, "clone", "-q", "--bare", str(src), "api.git")
    for bare in ("root.git", "other.git"):
        git(tmp_path, "init", "-q", "--bare", "-b", "main", bare)
    root = tmp_path / "ws"
    griplink.init(root)
    griplink.add(root, "api", str(tmp_path / "api.git"))
    (root / "api" / "a.txt").write_text("marker-QZX\n")
    griplink.commit(root, "a change", stage_all=True)
    return root


def _refused(result, *bares: Path) -> str:
    no_trace(result)
    assert result.exit_code == 2, f"{result.exit_code}\n{result.stdout}\n{result.stderr}"
    assert "nothing was pushed" in result.stderr and "--private-remote" in result.stderr, result.stderr
    for bare in bares:
        assert refs(bare) == ""
    return result.stderr


def _holds_marker(bare: Path) -> bool:
    ids = [row.split()[0] for row in git(bare, "cat-file", "--batch-all-objects", "--batch-check").splitlines()
           if row.split()[1] == "blob"]
    return any(git(bare, "cat-file", "blob", oid) == "marker-QZX" for oid in ids)


def test_p0_control_a_path_on_this_machine_needs_no_word(ws, monkeypatch):
    bare = ws.parent / "root.git"
    git(ws, "remote", "add", "origin", str(bare))
    assert gr2(ws, monkeypatch, "push").exit_code == 0
    assert _holds_marker(bare)   # what the refusal is about


def test_p1_a_remote_nobody_spoke_for_is_refused_and_the_printed_command_goes_on(ws, monkeypatch):
    bare = ws.parent / "root.git"
    git(ws, "remote", "add", "origin", _far(bare))
    said = _refused(gr2(ws, monkeypatch, "push"), bare)
    assert _far(bare) in said
    typed = said.split("run gr2 ", 1)[1].split(" (", 1)[0].split()
    assert gr2(ws, monkeypatch, *typed).exit_code == 0
    assert _holds_marker(bare)


def test_p2_a_refusal_sends_no_member_either(ws, monkeypatch):
    bare, member = ws.parent / "root.git", ws.parent / "api.git"
    griplink.promote(ws, "api")   # the member's pin is now a commit its own remote lacks
    git(ws, "remote", "add", "origin", _far(bare))
    before = refs(member)
    _refused(gr2(ws, monkeypatch, "push"), bare)
    assert refs(member) == before
    assert gr2(ws, monkeypatch, "push", "--private-remote").exit_code == 0
    assert refs(member) != before   # the row had a member to send


def test_p3_the_word_is_kept_for_this_address_in_this_clone(ws, monkeypatch):
    bare = ws.parent / "root.git"
    git(ws, "remote", "add", "origin", _far(bare))
    assert gr2(ws, monkeypatch, "push", "--private-remote").exit_code == 0
    assert gr2(ws, monkeypatch, "push").exit_code == 0
    desk = ws.parent / "desk-b"
    git(ws.parent, "clone", "-q", _far(bare), str(desk))
    result = gr2(desk, monkeypatch, "push")
    assert result.exit_code == 2 and "--private-remote" in result.stderr, result.stderr


def test_p4_the_word_for_one_address_does_not_cover_another(ws, monkeypatch):
    bare, other = ws.parent / "root.git", ws.parent / "other.git"
    git(ws, "remote", "add", "origin", _far(bare))
    assert gr2(ws, monkeypatch, "push", "--private-remote").exit_code == 0
    git(ws, "remote", "set-url", "origin", _far(other))
    _refused(gr2(ws, monkeypatch, "push"), other)
    git(ws, "config", "--local", f"gr2.{_far(other)}.visibility", "public")
    _refused(gr2(ws, monkeypatch, "push"), other)   # any other word is not that word


def test_p5_the_address_git_pushes_to_is_judged_not_the_one_it_fetches_from(ws, monkeypatch):
    bare, other = ws.parent / "root.git", ws.parent / "other.git"
    git(ws, "remote", "add", "origin", str(bare))
    git(ws, "remote", "set-url", "--push", "origin", _far(other))
    _refused(gr2(ws, monkeypatch, "push"), bare, other)


def test_p6_every_push_address_needs_the_word(ws, monkeypatch):
    bare, other = ws.parent / "root.git", ws.parent / "other.git"
    git(ws, "remote", "add", "origin", _far(bare))
    assert gr2(ws, monkeypatch, "push", "--private-remote").exit_code == 0
    before = refs(bare)
    git(ws, "remote", "set-url", "--push", "origin", _far(bare))
    git(ws, "remote", "set-url", "--push", "--add", "origin", _far(other))
    said = _refused(gr2(ws, monkeypatch, "push"), other)
    assert _far(other) in said and _far(bare) not in said and refs(bare) == before


def test_p7_a_file_that_calls_every_member_public_does_not_open_it(ws, monkeypatch):
    bare = ws.parent / "root.git"
    (ws / "grip.toml").write_text('[[members]]\nname = "api"\nvisibility = "public"\n')
    git(ws, "remote", "add", "origin", _far(bare))
    _refused(gr2(ws, monkeypatch, "push"), bare)


def test_p8_a_named_remote_is_named_in_the_way_on_and_a_token_is_not_printed(ws, monkeypatch):
    git(ws, "remote", "add", "team", "https://user:tok-QZX@example.invalid/root.git")
    result = gr2(ws, monkeypatch, "push", "--remote", "team")
    assert result.exit_code == 2 and "gr2 push --remote=team --private-remote" in result.stderr, result.stderr
    assert "tok-QZX" not in result.stdout + result.stderr


def test_p9_outside_a_root_the_flag_is_refused(tmp_path, monkeypatch):
    git(tmp_path, "init", "-q")
    result = gr2(tmp_path, monkeypatch, "push", "--private-remote")
    assert result.exit_code == 2 and "no full-mode workspace root" in result.stderr
