"""What this machine can do, asked once per run, for rows that need it.

Each question asks for the missing thing itself, never a platform name or a git version: a row that needs
`git init --ref-format` asks git whether it has it. A question that cannot get an answer (git missing, an answer it
does not know) raises, so the row goes red instead of skipping past a real failure.
"""
from __future__ import annotations

import functools
import os
import subprocess
import tempfile
from pathlib import Path

import pytest

NO_REF_FORMAT = "this git has no `git init --ref-format` (it came in git 2.45); a newer git runs this row"
NO_MISSING_PARENT_STOP = ("this git answers 'not an ancestor' for a commit whose parent is missing instead of "
                          "stopping with an error; a newer git runs this row")
AS_ROOT = "running as root, which reads and writes past file permissions; run the tests as a normal user to run this row"

# The question's own spawns read no user or system config, so the answer is the git binary's.
_ENV = dict(os.environ, GIT_CONFIG_NOSYSTEM="1", GIT_CONFIG_GLOBAL=os.devnull)


def _run(git: str, *args: str, cwd: Path | None = None, stdin: str = "") -> subprocess.CompletedProcess:
    return subprocess.run([git, *args], cwd=cwd, input=stdin, capture_output=True, text=True, env=_ENV)


@functools.cache
def git_has_ref_format(git: str = "git") -> bool:
    with tempfile.TemporaryDirectory() as d:
        done = _run(git, "init", "-q", "--bare", "--ref-format=files", str(Path(d, "probe.git")))
    if done.returncode == 0:
        return True
    if done.returncode == 129 and "ref-format" in done.stderr:
        return False
    raise RuntimeError(f"cannot tell whether {git} has --ref-format: rc {done.returncode}: {done.stderr.strip()}")


@functools.cache
def git_stops_on_missing_parent(git: str = "git") -> bool:
    """`merge-base --is-ancestor` from a commit to one whose parent is missing: stop (rc 128) or answer no (rc 1)."""
    with tempfile.TemporaryDirectory() as d:
        repo = Path(d)
        _ok(git, repo, "init", "-q")
        tree = _ok(git, repo, "mktree")
        root = _ok(git, repo, "-c", "user.name=t", "-c", "user.email=t@example.invalid", "commit-tree", tree, "-m", "a")
        body = f"tree {tree}\nparent {'2' * 40}\nauthor t <t@x> 1 +0000\ncommitter t <t@x> 1 +0000\n\nx\n"
        orphan = _ok(git, repo, "hash-object", "-t", "commit", "-w", "--stdin", stdin=body)
        done = _run(git, "merge-base", "--is-ancestor", root, orphan, cwd=repo)
    if done.returncode == 128:
        return True
    if done.returncode == 1:
        return False
    raise RuntimeError(f"cannot tell whether {git} stops on a missing parent: rc {done.returncode}: {done.stderr}")


def _ok(git: str, repo: Path, *args: str, stdin: str = "") -> str:
    done = _run(git, *args, cwd=repo, stdin=stdin)
    if done.returncode:
        raise RuntimeError(f"cannot ask {git} about a missing parent: {args[0]} rc {done.returncode}: {done.stderr}")
    return done.stdout.strip()


def runs_as_root(os_module=os) -> bool:
    """Windows has no geteuid, and no root that reads past a permission."""
    geteuid = getattr(os_module, "geteuid", None)
    return geteuid is not None and geteuid() == 0


def skip_unless_ref_format(git: str = "git") -> None:
    __tracebackhide__ = True  # the skip names the row that asked, not this line
    if not git_has_ref_format(git):
        pytest.skip(NO_REF_FORMAT)


def skip_unless_git_stops_on_missing_parent(git: str = "git") -> None:
    __tracebackhide__ = True  # the skip names the row that asked, not this line
    if not git_stops_on_missing_parent(git):
        pytest.skip(NO_MISSING_PARENT_STOP)


def skip_as_root(os_module=os) -> None:
    __tracebackhide__ = True  # the skip names the row that asked, not this line
    if runs_as_root(os_module):
        pytest.skip(AS_ROOT)


def init_bare(path: Path, ref_format: str, git: str = "git") -> None:
    """`git init --bare --ref-format=<ref_format> <path>`. A git without the flag knows only the files backend, so a
    files repo is made there by a plain init and the row runs; a reftable repo skips."""
    __tracebackhide__ = True
    if git_has_ref_format(git):
        subprocess.run([git, "init", "-q", "--bare", f"--ref-format={ref_format}", str(path)], check=True)
        return
    if ref_format != "files":
        pytest.skip(NO_REF_FORMAT)
    subprocess.run([git, "init", "-q", "--bare", str(path)], check=True)
