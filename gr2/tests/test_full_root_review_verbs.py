"""`review publish` at a full-mode root publishes a pinned review's member commits, and refuses by name what it cannot;
`review merge` there still refuses with the full-mode sentence. Every refusal pushes nothing.

A full-mode root (`store init --mode full`) has no grip.toml and no .grip/ store; its binds live in the root's own git
dir (spec 13.5 item 8), and publish reads them there (item 10(a), (c)). Written by the author of the change (not by an
independent reader). Each row names what must make it go red:
  * publish refuses a full root before it reads the bind                -> the publish rows (root and member cwd)
  * a refused publish at a full root dies in its refusal path            -> the visibility row
  * publish sends a pinned head while a carried change waits on the root -> the carried row
  * merge stops refusing at a full root                                  -> the merge row
"""
from __future__ import annotations

import os
import subprocess
from pathlib import Path

import pytest

from gr2.python_cli.app import app

from tests.conftest import make_cli_runner
from tests.test_full_root_declared_sets import MEMBERS, full as members_full  # noqa: F401
from tests.test_griplink_cli import git, gr2
from tests.test_review_pin_full_root import _ahead, _checkout, _out

ENV = {"GIT_AUTHOR_NAME": "x", "GIT_AUTHOR_EMAIL": "x@x", "GIT_COMMITTER_NAME": "x", "GIT_COMMITTER_EMAIL": "x@x",
       "GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_NOSYSTEM": "1", "GIT_TERMINAL_PROMPT": "0",
       "GIT_CONFIG_COUNT": "1", "GIT_CONFIG_KEY_0": "protocol.file.allow", "GIT_CONFIG_VALUE_0": "always"}


def _git(*args: str) -> str:
    return subprocess.run(["git", *args], check=True, capture_output=True, text=True).stdout.strip()


@pytest.fixture
def full(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    for k, v in ENV.items():
        monkeypatch.setenv(k, v)
    src = tmp_path / "app-src"
    _git("init", "-q", "-b", "main", str(src))
    (src / "a.txt").write_text("v1\n")
    _git("-C", str(src), "add", "a.txt")
    _git("-C", str(src), "commit", "-q", "-m", "base")
    bare = tmp_path / "app.git"
    _git("clone", "-q", "--bare", str(src), str(bare))
    monkeypatch.chdir(tmp_path)
    r = make_cli_runner().invoke(app, ["store", "init", "--mode", "full", "--clone", f"app=file://{bare}", "root"])
    assert r.exit_code == 0, (r.stdout, r.stderr)
    root = (tmp_path / "root").resolve()
    assert not (root / "grip.toml").exists() and not (root / ".grip").exists()  # control: the full-mode shape
    return root, bare, _git("-C", str(bare), "rev-parse", "main"), _git("ls-remote", str(bare))


def _sentence(root: Path) -> str:
    return (f"{root} is a full-mode gr2 root (no grip.toml; members under <member>.griplink), and this "
            "verb does not read a full-mode root yet; `gr2 status` reads it")


def test_review_merge_at_a_full_root_refuses_with_the_full_mode_sentence(full, monkeypatch):
    root, bare, sha, refs_before = full
    monkeypatch.chdir(root)
    r = make_cli_runner().invoke(app, ["review", "merge", "--approvals", "0"])
    assert r.exit_code == 3, (r.stdout, r.stderr)
    assert _sentence(root) in r.stdout + r.stderr, (r.stdout, r.stderr)
    assert _git("ls-remote", str(bare)) == refs_before


def _pinned(members_full, monkeypatch, *visibility: str) -> tuple[Path, str, dict]:
    root = members_full["root"]
    heads = {m: _ahead(root, m) for m in MEMBERS}
    flags = [f for v in visibility for f in ("--visibility", v)]
    r = gr2(root, monkeypatch, "review", "pin", *flags)
    out = _out(r)
    assert r.exit_code == 0, out
    rid = [w for w in out.split() if w.startswith("gr:")][-1]
    return root, rid, heads


def _remote_refs(members_full) -> dict:
    return {m: git(members_full["tmp"], "ls-remote", str(members_full["urls"][m])) for m in MEMBERS}


@pytest.mark.parametrize("where", [".", "api"], ids=["from-root", "from-member"])
def test_publish_at_a_full_root_sends_every_pinned_member_and_leaves_the_root_clean(members_full, monkeypatch, where):
    root, rid, heads = _pinned(members_full, monkeypatch, "api=private", "web=private")
    r = gr2(root if where == "." else _checkout(root, where), monkeypatch, "review", "publish", rid)
    out = _out(r)
    assert r.exit_code == 0, out
    assert "does not read a full-mode root yet" not in out, out
    assert r.exception is None or isinstance(r.exception, SystemExit), repr(r.exception)
    assert "published: 2 of 2 members" in out, out
    for m in MEMBERS:
        bare = members_full["urls"][m]
        assert git(bare, "rev-parse", "refs/heads/feat/f1") == heads[m], (m, out)
        assert len(git(bare, "for-each-ref", "refs/dev.synapt.grip/__reviews__/").splitlines()) == 1, (m, out)
    assert not (root / "grip.toml").exists() and not (root / ".grip").exists()
    assert git(root, "status", "--porcelain", "--ignored", "-uall", "--ignore-submodules=all") == "", out


def test_refused_publish_at_a_full_root_prints_its_refusal_and_pushes_nothing(members_full, monkeypatch):
    """No visibility declared at pin: publish refuses visibility_mismatch through its own refusal path (that path read
    the bind store natively and raised before item 10(a))."""
    root, rid, _heads = _pinned(members_full, monkeypatch)
    before = _remote_refs(members_full)
    r = gr2(root, monkeypatch, "review", "publish", rid)
    out = _out(r)
    assert r.exit_code == 2, out
    assert "refused: visibility_mismatch: api" in out, out
    assert isinstance(r.exception, SystemExit), repr(r.exception)
    assert "does not read a full-mode root yet" not in out, out
    assert _remote_refs(members_full) == before


def test_publish_refuses_a_member_carried_since_the_pin_by_name_and_pushes_nothing(members_full, monkeypatch):
    """Item 10(c): publish sends member commits only; a change committed at the root after the pin is not in the pinned
    head, so publish refuses it by name. Before this change publish sent the pinned heads and exited 0."""
    root, rid, _heads = _pinned(members_full, monkeypatch, "api=private", "web=private")
    with (_checkout(root, "api") / "api.txt").open("a") as fh:
        fh.write("carried after the pin\n")
    c = gr2(root, monkeypatch, "commit", "-a", "-m", "carry api")
    assert c.exit_code == 0, _out(c)
    before = _remote_refs(members_full)
    r = gr2(root, monkeypatch, "review", "publish", rid)
    out = _out(r)
    assert r.exit_code == 2, out
    assert "refused: member_carried: api: `gr2 promote api`" in out, out
    assert any(line.startswith("check: ") for line in out.replace(" check: ", "\ncheck: ").splitlines()), out
    assert _remote_refs(members_full) == before
