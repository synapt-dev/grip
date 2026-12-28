"""Full mode: the root's own files (its README) are the person's; no verb of gr2 drops an edit in them."""
from __future__ import annotations

import pytest

from gr2.python_cli import griplink
from gr2.python_cli.griplink import GriplinkRefusal
from tests.test_griplink_step1 import git, world  # noqa: F401  (api and web, pushed once)
from tests.test_griplink_step3 import _peer, _read, _state, _write

MINE = "# team\n\nmy own line\n"


def _edit(root, text=MINE):
    (root / "README.md").write_text(text)
    return root / "README.md"


def test_commit_without_a_leaves_an_unstaged_edit_alone_and_uncommitted(world):
    ws = world["ws"]
    readme = _edit(ws)
    _write(ws, "api", "src/f1.py", "x\n")
    git(griplink.member_dir(ws, "api"), "add", "-u")
    griplink.commit(ws, "api only")
    assert readme.read_text() == MINE
    assert git(ws, "show", "HEAD:README.md") != MINE.strip()
    assert "the root's own files: changes not staged for commit: README.md" in "\n".join(
        griplink.status_lines(griplink.status(ws)))


def test_commit_a_takes_it_in_beside_the_members(world):
    ws = world["ws"]
    readme = _edit(ws)
    _write(ws, "api", "src/f1.py", "x\n")
    done = griplink.commit(ws, "both", stage_all=True)
    assert done["root"] == ["README.md"] and done["moved"] == ["api"]
    assert readme.read_text() == MINE and git(ws, "show", "HEAD:README.md") == MINE.strip()
    assert griplink.root_changes(ws) == ([], [])


def test_commit_a_takes_it_alone_and_a_colleague_gets_it(world):
    ws, peer = world["ws"], _peer(world)
    _edit(ws)
    griplink.commit(ws, "readme", stage_all=True)
    griplink.push(ws)
    griplink.pull(peer)
    assert (peer / "README.md").read_text() == MINE


def test_a_removed_root_file_stays_removed(world):
    ws = world["ws"]
    (ws / "README.md").unlink()
    _write(ws, "api", "src/f1.py", "x\n")
    git(griplink.member_dir(ws, "api"), "add", "-u")
    griplink.commit(ws, "api only")
    assert not (ws / "README.md").exists()
    griplink.commit(ws, "and the readme goes", stage_all=True)
    assert "README.md" not in git(ws, "ls-tree", "--name-only", "HEAD").split()


@pytest.mark.parametrize("staged", [False, True])
def test_pull_refuses_over_an_edit_at_the_root(world, staged):
    ws, peer = world["ws"], _peer(world)
    _write(peer, "api", "src/f1.py", "p\n")
    griplink.commit(peer, "p", stage_all=True)
    griplink.push(peer)
    readme = _edit(ws)
    if staged:
        git(ws, "add", "README.md")
    before = _state(ws)
    with pytest.raises(GriplinkRefusal) as exc:
        griplink.pull(ws)
    assert exc.value.code == 3 and "the root's own files README.md" in str(exc.value)
    assert _state(ws) == before and readme.read_text() == MINE
    griplink.commit(ws, "mine", stage_all=True)
    griplink.pull(ws)
    assert readme.read_text() == MINE and _read(ws, "api", "src/f1.py") == "p\n"


def test_pull_refuses_over_an_untracked_file_the_remote_adds(world):
    ws, peer = world["ws"], _peer(world)
    (peer / "NOTES.md").write_text("theirs\n")
    git(peer, "add", "NOTES.md")
    griplink.commit(peer, "notes")
    griplink.push(peer)
    (ws / "NOTES.md").write_text("mine\n")
    before = _state(ws)
    with pytest.raises(GriplinkRefusal) as exc:
        griplink.pull(ws)
    assert exc.value.code == 3 and "would overwrite NOTES.md at the root" in str(exc.value)
    assert _state(ws) == before and (ws / "NOTES.md").read_text() == "mine\n"
    (ws / "NOTES.md").unlink()
    griplink.pull(ws)
    assert (ws / "NOTES.md").read_text() == "theirs\n"


def test_promote_leaves_an_edit_at_the_root_alone(world):
    ws = world["ws"]
    _write(ws, "api", "src/f1.py", "x\n")
    griplink.commit(ws, "x", stage_all=True)
    readme = _edit(ws)
    griplink.promote(ws, "api")
    assert readme.read_text() == MINE


def test_names_with_spaces_and_letters_beyond_ascii(world):
    ws = world["ws"]
    odd = ws / "a note \u00e9.md"
    odd.write_text("one\n")
    git(ws, "add", odd.name)
    griplink.commit(ws, "odd")
    odd.write_text("two\n")
    _write(ws, "api", "src/f1.py", "x\n")
    git(griplink.member_dir(ws, "api"), "add", "-u")
    griplink.commit(ws, "api only")
    assert odd.read_text() == "two\n"
    assert griplink.commit(ws, "odd again", stage_all=True)["root"] == [odd.name]


def test_the_line_commit_prints_names_the_root_file(world, monkeypatch):
    from typer.testing import CliRunner

    from gr2.python_cli.app import app
    ws = world["ws"]
    monkeypatch.chdir(ws)
    _edit(ws)
    got = CliRunner().invoke(app, ["commit", "-a", "-m", "readme"])
    assert got.exit_code == 0 and got.output.rstrip().endswith("(README.md)"), got.output


def test_add_leaves_an_edit_at_the_root_alone(world, tmp_path):
    ws = world["ws"]
    seed = tmp_path / "third"
    git(tmp_path, "init", "-q", "-b", "main", str(seed))
    (seed / "a.txt").write_text("a\n")
    git(seed, "add", "a.txt")
    git(seed, "-c", "user.name=t", "-c", "user.email=t@example.invalid", "commit", "-q", "-m", "a")
    readme = _edit(ws)
    griplink.add(ws, "third", str(seed))
    assert readme.read_text() == MINE and griplink.root_changes(ws) == ([], ["README.md"])
