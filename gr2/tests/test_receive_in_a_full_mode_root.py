"""The second person's half: a review published from a full-mode root, received and opened in a workspace of either kind.

Written by the author of the change (not by an independent reader).
"""
from __future__ import annotations

import pytest

from gr2.python_cli.grip import is_full_mode_root

from tests.test_clone_workspace import MEMBERS, git, gr2, here  # noqa: F401


@pytest.fixture
def shared(here, monkeypatch):  # noqa: F811
    """Two repositories, and a review of one change in both, pinned and published from a full-mode root."""
    for m in MEMBERS:
        src = here / f"{m}-src"
        git(here, "init", "-q", "-b", "main", str(src))
        (src / "f").write_text(f"{m}\n")
        git(src, "add", "f")
        git(src, "commit", "-q", "-m", "base")
        git(here, "clone", "-q", "--bare", str(src), str(here / f"{m}.git"))
    _workspace(here, "first", "full")
    monkeypatch.chdir(here / "first")
    for m in MEMBERS:
        (here / "first" / m / "f").write_text(f"{m} edited\n")
    _ok("change", "topic", "-m", "one line in each", *[a for m in MEMBERS for a in ("--repo-path", m)])
    pinned = _ok("review", "pin", *[a for m in MEMBERS for a in ("--visibility", f"{m}=private")])
    rid = [w for w in pinned.split() if w.startswith("gr:")][-1]
    _ok("review", "publish", rid)
    return here, rid


def _ok(*argv) -> str:
    out = gr2(*argv)
    assert out.exit_code == 0, (argv, out.output, out.stderr)
    return out.output


def _workspace(where, name: str, shape: str):
    _ok("store", "init", *(["--mode", "full"] if shape == "full" else []), str(where / name),
        *[a for m in MEMBERS for a in ("--clone", f"{m}={where / (m + '.git')}")])
    return where / name


@pytest.mark.parametrize("shape", ["full", "plain"])
def test_a_second_workspace_receives_the_review_and_opens_it(shared, shape, monkeypatch):
    here, rid = shared  # noqa: F811
    second = _workspace(here, "second", shape)
    assert is_full_mode_root(second) is (shape == "full")
    monkeypatch.chdir(second)
    before = git(second, "status", "--porcelain")
    receive = ("review", "receive", rid, "--remote", str(here / "api.git"), "--all")
    where = {m: second / m for m in MEMBERS}
    if shape == "plain":  # the review names the folders of the full-mode root; receive says where to clone, and is run again
        first = gr2(*receive)
        assert first.exit_code == 4, (first.output, first.stderr)
        where = {m: second / f"{m}.griplink" / "001.2_pin" for m in MEMBERS}
        for m in MEMBERS:
            assert f"next: clone {here / (m + '.git')} at {where[m]}, then receive again" in first.output, first.output
            git(here, "clone", "-q", str(here / f"{m}.git"), str(where[m]))
        before = git(second, "status", "--porcelain")
    out = gr2(*receive)
    assert out.exit_code == 0, (out.output, out.stderr)
    for m in MEMBERS:
        head = git(here / "first" / m, "rev-parse", "HEAD")
        assert git(where[m], "cat-file", "-t", head) == "commit", m
    assert git(second, "status", "--porcelain") == before
    shown = _ok("review", "show", rid)
    assert "(2 members)" in shown, shown
    opened = gr2("review", "open", rid)
    assert opened.exit_code == 0, (opened.output, opened.stderr)
    assert (opened.output + opened.stderr).count("tree_match=True") == 2, opened.output + opened.stderr
