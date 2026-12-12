"""The merge-verification refusal names the cure for a member never made on this desk.

Found by using gr2 on our own work: `gr2 pr merge` refused "local merge-verification DAG is
unavailable: <path>" for a member the workspace declares but this desk never made.
The refusal named the path and not the cure, and the cure already exists: the sync
planner plans a clone for a member whose path is missing or an empty placeholder,
and `gr2 sync run` executes that plan.

The split keys on the PLANNER'S OWN predicate (`not exists() or empty_placeholder`),
never on `repo_path_state` alone: a missing path reads "neither" there, the same word
as a directory holding files, so the helper cannot tell the cure case from a conflict.

PRINTED rows run the printed line through the real verb and then re-ask the check;
matching the words is not a row.
"""
from __future__ import annotations

import os
import shlex
import subprocess
import sys
from pathlib import Path

import pytest

from gr2.python_cli import gitops
from gr2.python_cli.app import _merge_verification_targets

GR2 = Path(sys.executable).with_name("gr2")


def _git(*args: str, cwd: Path) -> None:
    subprocess.run(["git", *args], cwd=cwd, check=True, capture_output=True, text=True)


def _upstream(base: Path, name: str) -> Path:
    up = base / f"up-{name}"
    up.mkdir()
    _git("init", "-q", "-b", "main", cwd=up)
    (up / "f.txt").write_text("x\n")
    _git("add", "-A", cwd=up)
    _git("-c", "user.name=t", "-c", "user.email=t@example.com", "commit", "-qm", "c", cwd=up)
    return up


def _workspace(tmp_path: Path, members: dict[str, str]) -> Path:
    """A workspace declaring each member at repos/<name>; ``members`` maps name to the
    shape left at its path: missing, placeholder, plain (dir with a file), file."""
    root = tmp_path / "w s"  # a space: the printed line must quote the root
    root.mkdir()
    _git("init", "-q", "-b", "main", cwd=root)
    spec = ['workspace_name = "ws"\n']
    for name, shape in members.items():
        up = _upstream(tmp_path, name)
        spec.append(f'\n[[repos]]\nname = "{name}"\npath = "repos/{name}"\nurl = "file://{up}"\n')
        path = root / "repos" / name
        if shape == "placeholder":
            path.mkdir(parents=True)
        elif shape == "plain":
            path.mkdir(parents=True)
            (path / "a-file.txt").write_text("not a repository\n")
        elif shape == "file":
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text("a file where a member should be\n")
        else:
            assert shape == "missing", shape
    (root / ".grip").mkdir()
    (root / ".grip" / "workspace_spec.toml").write_text("".join(spec))
    return root


def _refusal(root: Path) -> str:
    with pytest.raises(SystemExit) as exc:
        _merge_verification_targets(root)
    return str(exc.value)


def _printed_line(message: str, verb: str) -> list[str]:
    """The printed `gr2 sync <verb> <root>` command, cut from the message."""
    marker = f"gr2 sync {verb} "
    lines = [ln for ln in message.splitlines() if marker in ln]
    assert len(lines) == 1, (verb, message)
    argv = shlex.split(lines[0][lines[0].index(marker):])
    assert argv[:3] == ["gr2", "sync", verb], argv
    return [str(GR2), *argv[1:]]


# -- the cure arm: missing, empty placeholder ---------------------------------

@pytest.mark.parametrize("shape", ["missing", "placeholder"])
def test_r1_r2_a_member_not_made_names_sync_run(tmp_path: Path, shape: str) -> None:
    root = _workspace(tmp_path, {"m": shape})
    msg = _refusal(root)
    assert "local merge-verification DAG is unavailable: " in msg, msg
    assert str(root / "repos" / "m") in msg, msg
    q = shlex.quote(str(root))
    assert f"  then run: gr2 sync run {q}" in msg.splitlines(), msg
    assert f"  see the plan first: gr2 sync status {q}" in msg.splitlines(), msg
    assert "plans every member" in msg, msg


def test_r1p_the_printed_sync_run_makes_the_member_and_the_check_passes(tmp_path: Path) -> None:
    root = _workspace(tmp_path, {"m": "missing"})
    argv = _printed_line(_refusal(root), "run")
    r = subprocess.run(argv, capture_output=True, text=True)
    assert r.returncode == 0, r.stdout + r.stderr
    assert gitops.repo_path_state(root / "repos" / "m") == "repo_root"
    assert set(_merge_verification_targets(root)) == {"m"}


def test_r1q_sync_run_with_a_second_member_in_conflict(tmp_path: Path) -> None:
    """The printed cure runs the WHOLE plan. With a second member whose path holds a
    plain file, the plan carries a blocking conflict; assert what sync run does there:
    it refuses non-zero, makes nothing, and the merge check still refuses on the
    conflict member's path, which names sync status."""
    root = _workspace(tmp_path, {"m": "missing", "n": "file"})
    msg = _refusal(root)
    argv = _printed_line(msg, "run")
    r = subprocess.run(argv, capture_output=True, text=True)
    out = r.stdout + r.stderr
    assert r.returncode != 0, out
    assert "repos/n" in out, out
    assert not (root / "repos" / "m").exists(), "sync run must not half-apply past a blocking plan"
    status = subprocess.run(_printed_line(msg, "status"), capture_output=True, text=True)
    assert "repos/n" in status.stdout + status.stderr, status.stdout + status.stderr


# -- the conflict arm: a directory with files, a file, an unreadable directory ---

@pytest.mark.parametrize("shape", ["plain", "file"])
def test_r3_r3b_a_non_repo_at_the_path_names_sync_status_not_sync_run(tmp_path: Path, shape: str) -> None:
    root = _workspace(tmp_path, {"m": shape})
    msg = _refusal(root)
    assert "local merge-verification DAG is unavailable: " in msg, msg
    assert f"  see it: gr2 sync status {shlex.quote(str(root))}" in msg.splitlines(), msg
    assert "sync run" not in msg, msg


def test_r3p_the_printed_sync_status_names_the_conflict(tmp_path: Path) -> None:
    root = _workspace(tmp_path, {"m": "plain"})
    argv = _printed_line(_refusal(root), "status")
    r = subprocess.run(argv, capture_output=True, text=True)
    out = r.stdout + r.stderr
    assert "repos/m" in out, out
    assert "shared_repo_path_conflict" in out or "conflict" in out, out
    assert not (root / "repos" / "m" / ".git").exists(), "status must not clone"


@pytest.mark.skipif(hasattr(os, "geteuid") and os.geteuid() == 0, reason="root reads a chmod 000 dir")
def test_r3c_an_unreadable_directory_takes_the_conflict_arm(tmp_path: Path) -> None:
    root = _workspace(tmp_path, {"m": "plain"})
    path = root / "repos" / "m"
    os.chmod(path, 0)
    try:
        msg = _refusal(root)
    finally:
        os.chmod(path, 0o755)
    assert f"  see it: gr2 sync status {shlex.quote(str(root))}" in msg.splitlines(), msg
    assert "sync run" not in msg, msg
