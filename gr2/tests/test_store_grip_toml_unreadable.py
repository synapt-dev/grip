"""A grip.toml the owner edited by hand and left unreadable (a quote not closed) is refused in one line.

The store verbs that read the document (`store status`, `check`, `push`, `materialize`, `init`) and `footprint` print
which file, the reader's words with the line, and that nothing was done, at exit 2: never a traceback, and nothing is
written first. A root whose grip.toml reads still runs each verb as before.

Each row names what must make it go red:
  * the shared reader raises the parse error as before            -> U1 (every verb), U2
  * the HEAD check in `store push` comes after its first write     -> U2
  * the sentence leaves out the file                                -> U1, U2
  * the push reads HEAD's copy only on the shadow road               -> U5
  * the bytes are decoded outside the reader's refusal              -> U4
  * the writer's readers of the disk copy take an unreadable one as empty, or init reads it after `git init` -> U6
  * the file is opened outside the reader's refusal (a mode-000 file, not as root) -> U7
  * the root's `inside_member` read leaves the decode outside its refusal -> U8
"""
from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

import pytest

ENV = {**os.environ, "PYTHONPATH": str(Path(__file__).parents[1]), "GIT_CONFIG_NOSYSTEM": "1",
       "GIT_CONFIG_GLOBAL": os.devnull, "GIT_AUTHOR_NAME": "T", "GIT_AUTHOR_EMAIL": "t@example.invalid",
       "GIT_COMMITTER_NAME": "T", "GIT_COMMITTER_EMAIL": "t@example.invalid"}
VERBS = [["store", "status"], ["store", "check"], ["store", "push"], ["store", "materialize"], ["store", "init"],
         ["footprint"]]


def run(cwd: Path, *args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(args, cwd=cwd, text=True, capture_output=True, env=ENV, stdin=subprocess.DEVNULL)


def git(cwd: Path, *args: str) -> str:
    result = run(cwd, "git", *args)
    assert result.returncode == 0, result.stderr
    return result.stdout


def gr2(cwd: Path, *args: str) -> subprocess.CompletedProcess[str]:
    return run(cwd, sys.executable, "-m", "gr2.python_cli.app", *args)


def _root(tmp_path: Path) -> Path:
    """A native store root with two members, committed and pushed to a local bare origin."""
    for name in ("alpha", "beta"):
        git(tmp_path, "init", "-q", "--bare", "-b", "main", str(tmp_path / f"{name}.git"))
        seed = tmp_path / f"seed-{name}"
        git(tmp_path, "init", "-q", "-b", "main", str(seed))
        (seed / "README").write_text(f"{name}\n")
        git(seed, "add", "README")
        git(seed, "commit", "-q", "-m", "seed")
        git(seed, "push", "-q", str(tmp_path / f"{name}.git"), "main")
    root = tmp_path / "ws"
    (root / ".gitgrip").mkdir(parents=True)
    for name in ("alpha", "beta"):
        git(root, "clone", "-q", str(tmp_path / f"{name}.git"), name)
    for args in (("store", "init"), ("store", "commit", "-m", "first")):
        assert gr2(root, *args).returncode == 0
    git(tmp_path, "init", "-q", "--bare", "-b", "main", str(tmp_path / "root.git"))
    git(root, "remote", "add", "origin", str(tmp_path / "root.git"))
    git(root, "push", "-q", "-u", "origin", "HEAD:main")
    return root


def _state(tmp_path: Path) -> list[str]:
    root = tmp_path / "ws"
    seen = [git(repo, "for-each-ref") for repo in (root, root / "alpha", root / "beta", tmp_path / "root.git")]
    seen += [git(repo, "status", "--porcelain", "--ignored", "-uall") for repo in (root, root / "alpha", root / "beta")]
    files = sorted(p for p in root.rglob("*") if p.is_file() and ".git" not in p.parts)
    return seen + [f"{p}:{p.read_bytes()!r}" for p in files]


def _break(root: Path) -> None:
    text = (root / "grip.toml").read_text()
    (root / "grip.toml").write_text(text.replace('workspace_name = "ws"', 'workspace_name = "ws', 1))


def _one_line(result, where: str) -> None:
    assert result.returncode == 2, f"{result.returncode}\n{result.stdout}\n{result.stderr}"
    out = result.stderr.strip()
    assert "Traceback" not in result.stderr + result.stdout, out
    assert len(out.splitlines()) == 1, out
    assert where in out and "is not valid TOML" in out and "line 2" in out and "nothing was done" in out, out


@pytest.mark.parametrize("verb", VERBS, ids=lambda v: " ".join(v))
def test_u1_a_hand_edited_grip_toml_on_disk_is_refused_in_one_line_and_nothing_is_written(tmp_path, verb):
    root = _root(tmp_path)
    _break(root)
    before = _state(tmp_path)
    _one_line(gr2(root, *verb), str(root / "grip.toml"))
    assert _state(tmp_path) == before


def test_u2_store_push_of_a_commit_whose_grip_toml_does_not_read_names_head_and_pushes_nothing(tmp_path):
    root = _root(tmp_path)
    _break(root)
    git(root, "commit", "-q", "--no-verify", "-am", "hand edit")  # the push reads HEAD's copy before the disk's
    before = _state(tmp_path)
    _one_line(gr2(root, "store", "push"), "grip.toml at HEAD")
    assert _state(tmp_path) == before


@pytest.mark.parametrize("verb", VERBS, ids=lambda v: " ".join(v))
def test_u3_a_root_whose_grip_toml_reads_runs_each_verb(tmp_path, verb):
    root = _root(tmp_path)
    result = gr2(root, *verb)
    assert result.returncode == 0, f"{result.stdout}\n{result.stderr}"
    assert "not valid TOML" not in result.stderr


ENCODED = [("utf-16", ["store", "status"]), ("latin-1", ["store", "init"])]


@pytest.mark.parametrize(("encoding", "verb"), ENCODED, ids=[e for e, _ in ENCODED])
def test_u4_a_grip_toml_saved_in_another_encoding_is_refused_in_one_line_and_nothing_is_written(tmp_path, encoding, verb):
    root = _root(tmp_path)
    text = (root / "grip.toml").read_text()
    (root / "grip.toml").write_bytes(("# Grüße\n" + text).encode(encoding))
    before = _state(tmp_path)
    result = gr2(root, *verb)
    assert result.returncode == 2, f"{result.returncode}\n{result.stdout}\n{result.stderr}"
    out = result.stderr.strip()
    assert "Traceback" not in result.stderr + result.stdout, out
    assert len(out.splitlines()) == 1, out
    assert f"{root / 'grip.toml'} is not UTF-8 text" in out and "nothing was done" in out, out
    assert _state(tmp_path) == before


def test_u5_store_push_without_a_shadow_reads_head_before_the_hook_does(tmp_path):
    root = _root(tmp_path)
    good = (root / "grip.toml").read_text()
    _break(root)
    git(root, "commit", "-q", "--no-verify", "-am", "hand edit")
    (root / "grip.toml").write_text(good)  # the disk copy reads; only HEAD's does not
    for ref in git(root, "for-each-ref", "--format=%(refname)", "refs/dev.synapt.grip/__branches__/").split():
        git(root, "update-ref", "-d", ref)
    before = _state(tmp_path)
    _one_line(gr2(root, "store", "push"), "grip.toml at HEAD")
    assert _state(tmp_path) == before


RICH = (
    'schema_version = 1\nmode = "full"\nworkspace_name = "ws\n\n'
    '[approvals]\nrequired = 2\n\n[[sets]]\nname = "pair"\nmembers = ["alpha", "beta"]\n'
)
ROADS = [("quote", ["store", "init"]), ("quote", ["store", "init", "--member", "alpha"]),
         ("latin-1", ["store", "init"])]


@pytest.mark.parametrize(("fault", "verb"), ROADS, ids=[f"{f} {' '.join(v)}" for f, v in ROADS])
def test_u6_store_init_beside_a_hand_written_grip_toml_that_does_not_read_keeps_it(tmp_path, fault, verb):
    """No root repository yet, a grip.toml written by hand: init must not replace it with one that forgot its mode,
    sets and approvals."""
    for name in ("alpha", "beta"):
        seed = tmp_path / "ws" / name
        git(tmp_path, "init", "-q", "-b", "main", str(seed))
        (seed / "README").write_text(f"{name}\n")
        git(seed, "add", "README")
        git(seed, "commit", "-q", "-m", "seed")
    root = tmp_path / "ws"
    text = RICH if fault == "quote" else "# Gr\u00fc\u00dfe\n" + RICH.replace('"ws\n', '"ws"\n', 1)
    (root / "grip.toml").write_bytes(text.encode("utf-8" if fault == "quote" else "latin-1"))
    before = (root / "grip.toml").read_bytes()
    result = gr2(root, *verb)
    assert result.returncode == 2, f"{result.returncode}\n{result.stdout}\n{result.stderr}"
    assert "Traceback" not in result.stderr + result.stdout, result.stderr
    assert str(root / "grip.toml") in result.stderr and "nothing was done" in result.stderr, result.stderr
    assert (root / "grip.toml").read_bytes() == before
    assert not (root / ".git").exists()


@pytest.mark.skipif(os.geteuid() == 0, reason="root reads a mode-000 file")
@pytest.mark.parametrize("verb", [["store", "status"], ["store", "init"]], ids=lambda v: " ".join(v))
def test_u7_a_grip_toml_this_user_may_not_read_is_refused_in_one_line_and_nothing_is_written(tmp_path, verb):
    root = _root(tmp_path)
    before = _state(tmp_path)
    (root / "grip.toml").chmod(0)
    try:
        result = gr2(root, *verb)
    finally:
        (root / "grip.toml").chmod(0o644)
    assert result.returncode == 2, f"{result.returncode}\n{result.stdout}\n{result.stderr}"
    out = result.stderr.strip()
    assert "Traceback" not in result.stderr + result.stdout, out
    assert len(out.splitlines()) == 1, out
    assert str(root / "grip.toml") in out and "cannot be read" in out and "nothing was done" in out, out
    assert _state(tmp_path) == before


def test_u8_a_root_verb_beside_a_grip_toml_saved_in_latin_1_is_refused_in_one_line(tmp_path):
    root = _root(tmp_path)
    (root / "grip.toml").write_bytes((root / "grip.toml").read_bytes() + "# caf\u00e9\n".encode("latin-1"))
    before = _state(tmp_path)
    result = gr2(root, "status")
    assert result.returncode == 2, f"{result.returncode}\n{result.stdout}\n{result.stderr}"
    assert "Traceback" not in result.stderr + result.stdout, result.stderr
    assert f"grip.toml at {root} cannot be read" in result.stderr, result.stderr
    assert _state(tmp_path) == before
