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


def _theirs(world, name, text="theirs\n"):
    """A colleague puts a file at the root and pushes it."""
    peer = _peer(world)
    (peer / name).parent.mkdir(exist_ok=True)
    (peer / name).write_text(text)
    git(peer, "add", "-f", name)
    griplink.commit(peer, "a root file")
    griplink.push(peer)


@pytest.mark.parametrize("merge", [False, True])
@pytest.mark.parametrize("name, mine", [("local.env", "local.env"), ("notes/a.md", "notes")])
def test_pull_refuses_over_an_ignored_file_and_over_one_where_a_folder_comes(world, merge, name, mine):
    ws = world["ws"]
    _theirs(world, name)
    if merge:
        _write(ws, "web", "src/f3.py", "w\n")
        griplink.commit(ws, "w", stage_all=True)
    (ws / ".git" / "info").mkdir(exist_ok=True)
    (ws / ".git" / "info" / "exclude").write_text(f"{mine}\n")
    (ws / mine).write_text("mine\n")
    before = _state(ws)
    with pytest.raises(GriplinkRefusal) as exc:
        griplink.pull(ws)
    assert exc.value.code == 3 and f"would overwrite {mine} at the root" in str(exc.value)
    assert _state(ws) == before and (ws / mine).read_text() == "mine\n"
    (ws / mine).rename(ws / "aside")
    griplink.pull(ws)
    assert (ws / name).read_text() == "theirs\n" and (ws / "aside").read_text() == "mine\n"


def test_a_file_i_took_out_of_the_workspace_and_kept_here_does_not_stop_a_later_pull(world):
    ws = world["ws"]
    (ws / "local.env").write_text("first\n")
    git(ws, "add", "local.env")
    griplink.commit(ws, "env")
    griplink.push(ws)
    peer = _peer(world)
    _write(peer, "api", "src/f1.py", "p\n")
    griplink.commit(peer, "p", stage_all=True)
    griplink.push(peer)
    git(ws, "rm", "-q", "--cached", "local.env")
    griplink.commit(ws, "env goes")
    (ws / "local.env").write_text("mine\n")
    griplink.pull(ws)
    assert (ws / "local.env").read_text() == "mine\n" and _read(ws, "api", "src/f1.py") == "p\n"


def test_a_folder_where_a_members_link_was_is_left_alone_and_the_member_stays(world):
    ws = world["ws"]
    (ws / "api").unlink()
    (ws / "api").mkdir()
    (ws / "api" / "notes").write_text("mine\n")
    git(ws / "api", "init", "-q")
    _write(ws, "web", "src/f3.py", "w\n")
    griplink.commit(ws, "w", stage_all=True)
    assert (ws / "api" / "notes").read_text() == "mine\n" and not (ws / "api").is_symlink()
    assert "api" in git(ws, "ls-tree", "--name-only", "HEAD").split()


def test_promote_refuses_to_drop_a_commit_made_after_a_pin(world):
    ws = world["ws"]
    _write(ws, "api", "src/f1.py", "v1\n")
    griplink.commit(ws, "one", stage_all=True)
    griplink.pin(ws, "api")
    _write(ws, "api", "src/f1.py", "v2\n")
    griplink.commit(ws, "two", stage_all=True)
    before = _state(ws)
    with pytest.raises(GriplinkRefusal) as exc:
        griplink.promote(ws, "api")
    assert exc.value.code == 3 and "next: gr2 follow api, gr2 commit, then promote again" in str(exc.value)
    assert _state(ws) == before and _read(ws, "api", "src/f1.py") == "v2\n"
    griplink.follow(ws, "api")
    griplink.commit(ws, "follow")
    griplink.promote(ws, "api")
    assert _read(ws, "api", "src/f1.py") == "v2\n"
    assert git(griplink.member_dir(ws, "api"), "show", "HEAD:src/f1.py") == "v2"


@pytest.mark.parametrize("stands", ["nothing", "a folder"])
def test_a_members_link_that_is_gone_has_a_way_back(world, stands):
    ws, peer = world["ws"], _peer(world)
    _write(peer, "web", "src/f3.py", "p\n")
    griplink.commit(peer, "p", stage_all=True)
    griplink.push(peer)
    (ws / "api").unlink()
    if stands == "a folder":
        (ws / "api").mkdir()
        (ws / "api" / "notes").write_text("mine\n")
    said = "\n".join(griplink.status_lines(griplink.status(ws)))
    assert "api: its link at the root is gone" in said and "the root's own files" not in said, said
    before = _state(ws)
    with pytest.raises(GriplinkRefusal) as exc:
        griplink.pull(ws)
    assert "next: move that aside, gr2 checkout, then pull again" in str(exc.value) and _state(ws) == before
    if stands == "a folder":
        (ws / "api").rename(ws / "aside")
    griplink.checkout(ws)
    griplink.pull(ws)
    assert (ws / "api").is_symlink() and _read(ws, "web", "src/f3.py") == "p\n"
    assert stands == "nothing" or (ws / "aside" / "notes").read_text() == "mine\n"
