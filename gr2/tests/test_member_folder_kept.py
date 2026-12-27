"""No step gr2 prints for a member checkout it cannot read asks a person to remove the folder.

The folder may hold the only copy of a commit: a pin promoted there and not pushed. A checkout with no index (an index
removed by hand, or a clone that stopped) is mended in place: `git reset -q` writes the index and changes no file,
`git checkout-index -a -q` writes only the files that are missing. Every row types the printed commands through a
shell from a folder outside the root, as a person pastes them. A .git git cannot read is repaired, or moved aside and
kept; never removed.
"""
from __future__ import annotations

import ast
import inspect
import os
import re
import shlex
import subprocess
import textwrap
from pathlib import Path

import pytest

try:
    from typer._click.utils import strip_ansi
except ImportError:
    from click.utils import strip_ansi

from gr2.python_cli import griplink
from gr2.python_cli.app import app

from tests.conftest import make_cli_runner
from tests.test_checkout_half_clone import _cli as _child
from tests.test_griplink_step1 import git, world  # noqa: F401  (api and web, pushed once)
from tests.test_root_push_members_cli import _promote
from tests.test_store_break_attempts import _assert_init_ran, _cli as _store_cli, two_member_ws  # noqa: F401

CURE = re.compile(r"next: rebuild it with (git .+?), then put back any missing file with (git .+?) \(")


def _gr2(cwd: Path, monkeypatch, *args: str) -> tuple[int, str]:
    monkeypatch.chdir(cwd)
    r = make_cli_runner().invoke(app, list(args))
    return r.exit_code, " ".join(strip_ansi((r.stdout or "") + (r.stderr or "")).split())


def _said(verb: str, done: str | None, api: Path) -> str:
    nothing = f"; nothing was {done}" if done else ""
    return (f"api: its checkout in api.griplink/001.2_pin has no index (a clone that stopped, or an index removed by "
            f"hand){nothing}. next: rebuild it with git -C {shlex.quote(str(api))} reset -q, then put back any missing "
            f"file with git -C {shlex.quote(str(api))} checkout-index -a -q (neither changes a file that is there; the "
            f"second exits 1 when a file there holds a change of yours, which is fine), then gr2 {verb} again")


def _typed(text: str, where: Path) -> list[int]:
    """Runs the two printed commands through a shell, from `where`, as pasted; returns their exit codes."""
    m = CURE.search(text)
    assert m, text
    return [subprocess.run(["bash", "-c", c], cwd=where, capture_output=True).returncode for c in m.groups()]


def _on_api_remote(w: dict, pin: str) -> bool:
    return subprocess.run(["git", "--git-dir", str(w["tmp"] / "remote-api.git"), "cat-file", "-e", f"{pin}^{{commit}}"],
                          capture_output=True).returncode == 0


def _elsewhere(w: dict) -> Path:
    d = w["tmp"] / "elsewhere"
    d.mkdir(exist_ok=True)
    return d


VERBS = [(("checkout",), "checkout", "checked out", 0), (("commit", "-a", "-m", "x"), "commit", "committed", 1),
         (("promote", "api"), "promote", "promoted", 0), (("status",), "status", None, 0),
         (("pull",), "pull", "pulled", 0)]


@pytest.mark.parametrize("args,verb,done,again", VERBS, ids=[v[1] for v in VERBS])
def test_r1_a_promoted_pin_with_no_index_is_mended_in_place_and_pushed(world, monkeypatch, args, verb, done, again):
    w, ws = world, world["ws"]
    _promote(ws, "api")
    pin = git(ws, "rev-parse", "HEAD:api.griplink/001.2_pin")
    api = griplink.member_dir(ws, "api")
    assert not _on_api_remote(w, pin)  # the precondition: the folder holds the only copy of the pin
    (api / ".git" / "index").unlink()
    head, member_head = git(ws, "rev-parse", "HEAD"), git(api, "rev-parse", "HEAD")
    rc, text = _gr2(ws, monkeypatch, *args)
    assert (rc, text) == (3, _said(verb, done, api))
    assert git(ws, "rev-parse", "HEAD") == head and git(api, "rev-parse", "HEAD") == member_head
    assert _typed(text, _elsewhere(w)) == [0, 0]  # no file there differs from the pin: the second exits 0
    assert git(api, "status", "--porcelain") == ""
    rc, text = _gr2(ws, monkeypatch, *args)
    assert rc == again and "no index" not in text, (rc, text)
    rc, text = _gr2(ws, monkeypatch, "push")
    assert rc == 0 and _on_api_remote(w, pin), (rc, text)


def test_r2_an_edit_an_untracked_file_and_a_missing_file_come_through_the_two_commands(world, monkeypatch):
    w, ws = world, world["ws"]
    _promote(ws, "api")
    pin = git(ws, "rev-parse", "HEAD:api.griplink/001.2_pin")
    api = griplink.member_dir(ws, "api")
    (api / ".git" / "index").unlink()
    (api / "src" / "f1.py").write_text("my edit\n")
    (api / "src" / "f3.py").unlink()
    (api / "mine.txt").write_text("my own notes\n")
    rc, text = _gr2(ws, monkeypatch, "checkout")
    assert rc == 3, text
    assert _typed(text, _elsewhere(w)) == [0, 1]  # the edit is a file there that differs: 1, as the text says
    assert (api / "src" / "f1.py").read_text() == "my edit\n" and (api / "mine.txt").read_text() == "my own notes\n"
    assert (api / "src" / "f3.py").read_text() == git(api, "show", f"{pin}:src/f3.py") + "\n"
    assert git(api, "status", "--porcelain") == "M src/f1.py\n?? mine.txt"
    assert git(api, "rev-parse", "HEAD") == pin


def test_r3_a_folder_holding_only_its_git_checks_out_after_the_two_commands(world, monkeypatch):
    """A clone that stopped before its files: reset alone leaves every file reading as deleted, and checkout refuses
    them as uncommitted work."""
    w, ws = world, world["ws"]
    api = griplink.member_dir(ws, "api")
    (api / ".git" / "index").unlink()
    for f in (api / "src").iterdir():
        f.unlink()
    (api / "src").rmdir()
    rc, text = _gr2(ws, monkeypatch, "checkout")
    assert (rc, text) == (3, _said("checkout", "checked out", api))
    assert _typed(text, _elsewhere(w)) == [0, 0]
    rc, text = _gr2(ws, monkeypatch, "checkout")
    assert rc == 0 and git(api, "status", "--porcelain") == "", (rc, text)
    assert sorted(p.name for p in (api / "src").iterdir()) == ["f1.py", "f2.py", "f3.py"]


def test_r4_a_file_missing_with_no_index_is_never_committed_as_deleted(world, monkeypatch):
    w, ws = world, world["ws"]
    api = griplink.member_dir(ws, "api")
    (api / ".git" / "index").unlink()
    (api / "src" / "f2.py").unlink()
    head = git(ws, "rev-parse", "HEAD")
    rc, text = _gr2(ws, monkeypatch, "commit", "-a", "-m", "x")
    assert (rc, text) == (3, _said("commit", "committed", api))
    assert _typed(text, _elsewhere(w)) == [0, 0]
    rc, text = _gr2(ws, monkeypatch, "commit", "-a", "-m", "x")
    assert rc == 1 and "nothing to commit" in text, (rc, text)
    assert git(ws, "rev-parse", "HEAD") == head and (api / "src" / "f2.py").exists()


def _files(d: Path) -> list[tuple[str, bytes]]:
    return sorted((str(p.relative_to(d)), p.read_bytes()) for p in d.rglob("*") if p.is_file())


@pytest.mark.parametrize("args,verb,done,again", VERBS, ids=[v[1] for v in VERBS])
@pytest.mark.parametrize("harm", ["head", "config"])
def test_r5_a_git_dir_git_cannot_read_is_moved_aside_and_kept_never_removed(world, monkeypatch, args, verb, done,
                                                                             again, harm):
    """head: its HEAD garbage, git passes the folder over (no words of git's); config: a config git refuses to read,
    and its words are in the refusal."""
    w, ws = world, world["ws"]
    _promote(ws, "api")
    api = griplink.member_dir(ws, "api")
    if harm == "head":
        (api / ".git" / "HEAD").write_text("garbage\n")
    else:
        (api / ".git" / "config").write_text("[core\n")
    before, head = _files(api), git(ws, "rev-parse", "HEAD")
    rc, text = _gr2(ws, monkeypatch, *args)
    nothing = f"; nothing was {done}" if done else ""
    fix = "repair its .git" if harm == "head" else "fix what git names"
    assert rc == 3 and text.startswith("api: api.griplink/001.2_pin is not read by git as a repository of its own ("), text
    if harm == "head":
        assert "(its .git is damaged or cannot be read)" in text, text
    else:
        assert "bad config" in text and "its .git is damaged" not in text, text
    tail = (f"){nothing}. next: {fix}, then gr2 {verb} again; if it cannot be repaired, move {shlex.quote(str(api))} "
            "aside and keep it, since it may hold commits no remote has")
    assert text.endswith(tail), text
    moved = re.search(r"move (.+) aside and keep it", text).group(1)
    assert shlex.split(moved) == [str(api)]  # absolute, quoted as a shell reads it
    assert not re.search(r"\bremove\b", text), text
    assert _files(api) == before and git(ws, "rev-parse", "HEAD") == head


def test_r6_materialize_over_a_folder_of_files_says_to_move_them_aside(two_member_ws):  # noqa: F811
    root = two_member_ws
    assert _store_cli("store", "init", str(root))[0] == 0
    _assert_init_ran(root)
    (root / "alpha").rename(root / "alpha-moved-away")
    (root / "alpha").mkdir()
    (root / "alpha" / "mine.txt").write_text("my own notes\n")
    rc, out = _store_cli("store", "materialize")
    assert rc == 3, out
    assert (f"alpha path {root / 'alpha'} is not an empty checkout placeholder; materialize will not clear it; move "
            "what is there aside, then run materialize again") in out, out
    assert "remove" not in out and (root / "alpha" / "mine.txt").read_text() == "my own notes\n"


def test_r7_the_installed_gr2_as_typed_mends_a_promoted_checkout_and_pushes_it(world):
    """Nothing patched: gr2 as a child process, the printed commands through a shell."""
    w, ws = world, world["ws"]
    _promote(ws, "api")
    pin = git(ws, "rev-parse", "HEAD:api.griplink/001.2_pin")
    api = griplink.member_dir(ws, "api")
    (api / ".git" / "index").unlink()
    env = {**os.environ}
    r = _child(ws, env, "checkout")
    text = " ".join(strip_ansi(r.stderr).split())
    assert (r.returncode, text) == (3, _said("checkout", "checked out", api)), (r.returncode, r.stdout, r.stderr)
    assert _typed(text, _elsewhere(w)) == [0, 0]
    r = _child(ws, env, "checkout")
    assert r.returncode == 0, (r.returncode, r.stdout, r.stderr)
    r = _child(ws, env, "push")
    assert r.returncode == 0 and _on_api_remote(w, pin), (r.returncode, r.stdout, r.stderr)


def test_r8_no_refusal_for_a_member_checkout_says_to_remove_it():
    tree = ast.parse(textwrap.dedent(inspect.getsource(griplink._refuse_unfinished)))
    said = [n.value for n in ast.walk(tree) if isinstance(n, ast.Constant) and isinstance(n.value, str)]
    assert len(said) > 5 and not [s for s in said if re.search(r"\bremove\b|\brm\b", s)], said
