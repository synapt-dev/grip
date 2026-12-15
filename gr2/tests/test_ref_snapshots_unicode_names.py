"""The two "nothing moved" snapshots that guard the hostile-name rows read for-each-ref by "\\n" only
(gitops.for_each_ref_rows), so a ref whose name holds U+2028, U+0085 or U+2029 is read whole.

A ref name cannot hold "\\n", but it may hold U+2028, U+0085 and U+2029, and str.splitlines() cuts at each. Cut there:
- _local_state (test_griplink_member_names_in_tree) drops the tail as refs/remotes/ and keeps a head with no sha,
  so a move of refs/heads/y<U+2028>refs/remotes/z reads as nothing moved;
- hostile_names.snapshot keys the tail as its own ref, so a hostile name whose tail is a real ref that sorts first
  overwrites that ref's sha, and a move of the real ref reads as nothing moved.
"""
from __future__ import annotations

import subprocess
from pathlib import Path

import pytest

from tests import hostile_names
from tests.test_griplink_member_names_in_tree import _local_state

# Each separator is built with chr(), so the source holds no raw separator and no escape an editor or a tool can
# decode, strip or rewrite; test_each_separator_is_one_character and test_this_file_is_ascii pin that.
SEPARATORS = [("u2028", chr(0x2028)), ("u0085", chr(0x85)), ("u2029", chr(0x2029))]


def _git(repo: Path, *args: str) -> str:
    return subprocess.run(["git", "-C", str(repo), *args], check=True, capture_output=True, text=True).stdout


@pytest.fixture
def repo(tmp_path: Path):
    """A repository with two commits; returns (path, older sha, newer sha)."""
    r = tmp_path / "r"
    r.mkdir()
    _git(r, "init", "-q")
    for m in ("a", "b"):
        _git(r, "-c", "user.name=t", "-c", "user.email=t@example.invalid", "commit", "-q", "--allow-empty", "-m", m)
    return r, _git(r, "rev-parse", "HEAD~1").strip(), _git(r, "rev-parse", "HEAD").strip()


@pytest.mark.parametrize("label,sep", SEPARATORS, ids=[s[0] for s in SEPARATORS])
def test_hostile_names_snapshot_sees_a_real_ref_move_beside_a_name_whose_tail_is_that_ref(repo, label, sep):
    r, a, b = repo
    _git(r, "update-ref", "refs/heads/aa", a)
    hostile = f"refs/heads/y{sep}refs/heads/aa"  # sorts after refs/heads/aa
    _git(r, "update-ref", hostile, a)
    before = dict(hostile_names.snapshot(r).refs)
    assert before.get(f".:{hostile}") == a, before  # the hostile name is keyed whole
    _git(r, "update-ref", "refs/heads/aa", b)
    after = hostile_names.snapshot(r).refs
    assert after != before, "a ref moved and the snapshot read it as unchanged"
    assert after[".:refs/heads/aa"] == b


@pytest.mark.parametrize("label,sep", SEPARATORS, ids=[s[0] for s in SEPARATORS])
def test_local_state_sees_a_move_of_a_ref_whose_name_holds_a_line_separator(repo, label, sep):
    r, a, b = repo
    name = f"refs/heads/y{sep}refs/remotes/z"
    _git(r, "update-ref", name, a)
    before = _local_state(r)
    assert f"{name} {a}" in before[0], before[0]  # read whole, never dropped as refs/remotes/
    _git(r, "update-ref", name, b)
    assert _local_state(r) != before, "a ref moved and the snapshot read it as unchanged"


@pytest.mark.parametrize("label,sep", SEPARATORS, ids=[s[0] for s in SEPARATORS])
def test_control_nothing_moved_reads_equal(repo, label, sep):
    r, a, _ = repo
    _git(r, "update-ref", "refs/heads/aa", a)
    _git(r, "update-ref", f"refs/heads/y{sep}refs/heads/aa", a)
    assert hostile_names.snapshot(r).refs == hostile_names.snapshot(r).refs
    assert _local_state(r) == _local_state(r)


def test_each_separator_is_one_character():
    """A separator that an edit has emptied or widened would leave its rows green while testing nothing."""
    assert [(label, len(sep)) for label, sep in SEPARATORS] == [("u2028", 1), ("u0085", 1), ("u2029", 1)]
    assert [ord(sep) for _, sep in SEPARATORS] == [0x2028, 0x85, 0x2029]


def test_this_file_is_ascii():
    """The separators live in this file as chr() calls only; a raw one here is what an editor strips unseen."""
    assert Path(__file__).read_bytes().isascii()
