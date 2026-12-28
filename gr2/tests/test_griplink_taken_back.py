"""A change its person takes back is taken back: gr2 commit records it, a colleague's copy follows, and promote never
writes it into the file again. A checkout that never held a change does not count as taking it back."""
from __future__ import annotations

import os
import shutil
import subprocess
from pathlib import Path

import pytest

from gr2.python_cli import griplink
from gr2.python_cli.app import app
from tests.conftest import make_cli_runner

ENV = {"GIT_AUTHOR_NAME": "Ada", "GIT_AUTHOR_EMAIL": "ada@x", "GIT_COMMITTER_NAME": "Ada", "GIT_COMMITTER_EMAIL": "ada@x",
       "GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_NOSYSTEM": "1", "GIT_TERMINAL_PROMPT": "0",
       "GIT_CONFIG_COUNT": "1", "GIT_CONFIG_KEY_0": "protocol.file.allow", "GIT_CONFIG_VALUE_0": "always"}


def git(repo: Path, *args: str) -> str:
    return subprocess.run(["git", "-C", str(repo), *args], check=True, capture_output=True, text=True).stdout.strip()


def write(path: Path, text: str) -> None:
    path.write_text(text, newline="")


@pytest.fixture
def gr2(monkeypatch):
    for k, v in ENV.items():
        monkeypatch.setenv(k, v)

    def run(cwd: Path, *args: str, code: int = 0) -> str:
        monkeypatch.chdir(cwd)
        done = make_cli_runner().invoke(app, list(args))
        assert done.exit_code == code, (args, done.exit_code, done.stdout, done.stderr, done.exception)
        return done.stdout + done.stderr

    return run


@pytest.fixture
def ada(tmp_path: Path, gr2) -> Path:
    """Ada's workspace: one member, app, with f.txt and g.txt at v1, and v2 of f.txt committed and pushed."""
    src = tmp_path / "src"
    src.mkdir()
    git(src, "init", "-q", "-b", "main")
    write(src / "f.txt", "v1\n")
    write(src / "g.txt", "one\ntwo\n")
    git(src, "add", ".")
    git(src, "commit", "-q", "-m", "base")
    git(tmp_path, "clone", "-q", "--bare", str(src), "app.git")
    git(tmp_path, "init", "-q", "--bare", "-b", "main", "R.git")
    gr2(tmp_path, "store", "init", "--mode", "full", "R")
    root = tmp_path / "R"
    git(root, "remote", "add", "origin", str(tmp_path / "R.git"))
    gr2(root, "add", str(tmp_path / "app.git"), "app")
    write(root / "app" / "f.txt", "v2\n")
    gr2(root, "commit", "-a", "-m", "v2")
    gr2(root, "push")
    return root


@pytest.fixture
def ben(ada: Path, tmp_path: Path, gr2) -> Path:
    git(tmp_path, "clone", "-q", "R.git", "B")
    gr2(tmp_path / "B", "checkout")
    assert (tmp_path / "B" / "app" / "f.txt").read_text() == "v2\n"
    return tmp_path / "B"


def take_back(root: Path) -> None:
    write(root / "app" / "f.txt", "v1\n")


def held(root: Path) -> tuple:
    return griplink._change_in(root, "HEAD", "app")


# ---- one person --------------------------------------------------------------------------------------------------
def test_commit_records_a_change_taken_back(ada, gr2):
    take_back(ada)
    gr2(ada, "commit", "-a", "-m", "taken back")
    assert held(ada) == ([], [])
    assert git(ada, "log", "-1", "--format=%s") == "taken back"
    assert "nothing to commit" in gr2(ada, "commit", "-a", "-m", "again", code=1)
    assert gr2(ada, "status").splitlines()[0].endswith("; nothing to commit")


def test_promote_does_not_write_the_change_back_into_the_file(ada, gr2):
    take_back(ada)
    git(ada / "app", "add", "f.txt")  # staged, and not committed at the root yet
    assert "not all in a commit yet" in gr2(ada, "promote", "app", code=3)
    assert (ada / "app" / "f.txt").read_text() == "v1\n"
    gr2(ada, "commit", "-m", "taken back")
    assert "nothing to promote" in gr2(ada, "promote", "app")
    assert (ada / "app" / "f.txt").read_text() == "v1\n"


def test_status_names_the_member_until_it_is_committed(ada, gr2):
    take_back(ada)
    assert "app: changes not staged" in gr2(ada, "status")
    git(ada / "app", "add", "f.txt")
    assert "app: changes staged for gr2 commit" in gr2(ada, "status")
    gr2(ada, "commit", "-m", "taken back")
    assert "app: changes" not in gr2(ada, "status")


@pytest.mark.parametrize("what", ["a deleted file", "a new file"])
def test_a_deletion_and_a_new_file_are_taken_back_too(ada, gr2, what):
    take_back(ada)
    gr2(ada, "commit", "-a", "-m", "clean")
    member = ada / "app"
    if what == "a deleted file":
        (member / "g.txt").unlink()
        gr2(ada, "commit", "-a", "-m", "do")
        write(member / "g.txt", "one\ntwo\n")
        git(member, "add", "g.txt")
    else:
        write(member / "new.txt", "new\n")
        git(member, "add", "new.txt")
        gr2(ada, "commit", "-m", "do")
        git(member, "rm", "-q", "-f", "new.txt")
    assert held(ada) != ([], [])
    gr2(ada, "commit", "-a", "-m", "undo")
    assert held(ada) == ([], [])


def test_a_new_change_after_one_taken_back_goes_all_the_way(ada, gr2, tmp_path):
    take_back(ada)
    gr2(ada, "commit", "-a", "-m", "taken back")
    write(ada / "app" / "f.txt", "v3\n")
    gr2(ada, "commit", "-a", "-m", "v3")
    gr2(ada, "promote", "app")
    gr2(ada, "push")
    assert git(tmp_path / "app.git", "show", "main:f.txt") == "v3"
    assert git(tmp_path / "app.git", "rev-list", "--count", "main") == "2"


# ---- two people --------------------------------------------------------------------------------------------------
def test_a_colleague_who_has_the_change_gets_it_taken_back(ada, ben, gr2):
    take_back(ada)
    gr2(ada, "commit", "-a", "-m", "taken back")
    gr2(ada, "push")
    gr2(ben, "pull")
    assert (ben / "app" / "f.txt").read_text() == "v1\n"
    assert git(ben / "app", "status", "--porcelain") == ""
    assert gr2(ben, "status").splitlines()[0].endswith("; nothing to commit")


def test_what_the_colleague_wrote_themself_stays(ada, ben, gr2):
    write(ben / "app" / "g.txt", "one\ntwo\nben\n")
    gr2(ben, "commit", "-a", "-m", "ben's own")
    take_back(ada)
    gr2(ada, "commit", "-a", "-m", "taken back")
    gr2(ada, "push")
    gr2(ben, "pull")
    assert (ben / "app" / "f.txt").read_text() == "v1\n"
    assert (ben / "app" / "g.txt").read_text() == "one\ntwo\nben\n"
    assert [p for p, _, _ in held(ben)[0]] == ["g.txt"]


def test_what_the_colleague_wrote_on_the_same_file_is_not_lost(ada, ben, gr2):
    write(ben / "app" / "f.txt", "v2\nben\n")
    gr2(ben, "commit", "-a", "-m", "ben's line on top")
    take_back(ada)
    gr2(ada, "commit", "-a", "-m", "taken back")
    gr2(ada, "push")
    assert "f.txt" in gr2(ben, "pull", code=3)
    assert (ben / "app" / "f.txt").read_text() == "v2\nben\n"


def test_a_pull_over_a_change_taken_back_and_not_committed_refuses(ada, ben, gr2):
    write(ada / "app" / "g.txt", "one\ntwo\nada\n")
    gr2(ada, "commit", "-a", "-m", "more")
    gr2(ada, "push")
    take_back(ben)
    git(ben / "app", "add", "f.txt")
    assert "not committed" in gr2(ben, "pull", code=3)
    assert (ben / "app" / "f.txt").read_text() == "v1\n"


# ---- a checkout that never held the change -----------------------------------------------------------------------
def test_a_member_checked_out_by_plain_git_does_not_drop_the_colleagues_change(ada, tmp_path, gr2):
    git(tmp_path, "clone", "-q", "R.git", "C")
    c = tmp_path / "C"
    git(c, "fetch", "-q", "origin", f"{griplink.NS}/*:{griplink.NS}/*")
    git(c, "submodule", "update", "-q", "--init")
    assert (c / "app" / "f.txt").read_text() == "v1\n"
    before = git(c, "rev-parse", griplink.member_ref("app"))
    said = gr2(c, "commit", "-a", "-m", "nothing of mine", code=1)
    assert "nothing to commit" in said and "app: this checkout is not known to hold" in said and "gr2 checkout" in said
    assert git(c, "rev-parse", griplink.member_ref("app")) == before
    gr2(c, "checkout")
    assert (c / "app" / "f.txt").read_text() == "v2\n"
    take_back(c)  # now it is
    gr2(c, "commit", "-a", "-m", "taken back")
    assert held(c) == ([], [])


def test_a_commit_that_takes_another_members_change_still_names_the_one_left(ada, tmp_path, gr2):
    gr2(ada, "add", str(tmp_path / "app.git"), "two")
    write(ada / "two" / "f.txt", "v2 of two\n")
    griplink._note_held(ada, griplink.member_dir(ada, "app"), None)
    git(ada / "app", "reset", "-q", "--hard")
    said = gr2(ada, "commit", "-a", "-m", "two")
    assert "(two)" in said and "app: this checkout is not known to hold" in said
    assert held(ada) != ([], [])


def test_a_member_cloned_anew_does_not_inherit_the_note(ada, tmp_path, gr2):
    place = griplink.member_dir(ada, "app")
    shutil.rmtree(place)
    git(tmp_path, "clone", "-q", "app.git", str(place))
    gr2(ada, "commit", "-a", "-m", "nothing of mine", code=1)
    assert held(ada) != ([], [])


def test_the_note_is_of_the_change_the_stook_holds_now(ada, gr2):
    """A newer change that reached the STOOK and not this checkout is not taken back by an empty stage here."""
    old = git(ada, "rev-parse", griplink.member_ref("app"))
    write(ada / "app" / "g.txt", "one\n")
    gr2(ada, "commit", "-a", "-m", "newer")
    griplink._note_held(ada, griplink.member_dir(ada, "app"), old)
    git(ada / "app", "reset", "-q", "--hard")
    gr2(ada, "commit", "-a", "-m", "nothing of mine", code=1)
    assert held(ada) != ([], [])


def filled_by_git(tmp_path: Path) -> Path:
    """A root filled with plain git: the workspace's names are there, app is at its pin without Ada's change."""
    git(tmp_path, "clone", "-q", "R.git", "C")
    c = tmp_path / "C"
    git(c, "fetch", "-q", "origin", f"{griplink.NS}/*:{griplink.NS}/*")
    git(c, "submodule", "update", "-q", "--init")
    assert (c / "app" / "f.txt").read_text() == "v1\n"
    return c


@pytest.fixture
def cleo(ada: Path, tmp_path: Path) -> Path:
    return filled_by_git(tmp_path)


def test_a_commit_that_would_drop_a_colleagues_file_refuses_and_its_way_on_works(ada, cleo, gr2):
    write(cleo / "app" / "g.txt", "cleo\n")
    before = griplink._cur(cleo, griplink.member_ref("app")), git(cleo, "rev-parse", "HEAD")
    said = gr2(cleo, "commit", "-a", "-m", "mine", code=3)
    assert "app: the workspace's change to it also has f.txt," in said and "nothing was committed" in said
    assert before == (griplink._cur(cleo, griplink.member_ref("app")), git(cleo, "rev-parse", "HEAD"))
    assert "in app, git stash; at the root, gr2 checkout; in app, git stash pop; then gr2 commit -a" in said
    git(cleo / "app", "stash")
    gr2(cleo, "checkout")
    git(cleo / "app", "stash", "pop")
    gr2(cleo, "commit", "-a", "-m", "mine")
    assert [p for p, _, _ in held(cleo)[0]] == ["f.txt", "g.txt"]
    gr2(cleo, "push")
    gr2(ada, "pull")
    assert (ada / "app" / "f.txt").read_text() == "v2\n" and (ada / "app" / "g.txt").read_text() == "cleo\n"


def test_the_way_on_works_with_a_second_member_edited(ada, tmp_path, gr2):
    """gr2 checkout refuses over work in ANY member, so the way on has to put every one of them aside."""
    gr2(ada, "add", str(tmp_path / "app.git"), "web")
    gr2(ada, "push")
    root = filled_by_git(tmp_path)
    for m in ("app", "web"):
        write(root / m / "g.txt", f"cleo {m}\n")
    said = gr2(root, "commit", "-a", "-m", "mine", code=3)
    assert "in app and in web, git stash; at the root, gr2 checkout; in app and in web, git stash pop; then" in said
    for m in ("app", "web"):
        git(root / m, "stash")
    gr2(root, "checkout")
    for m in ("app", "web"):
        git(root / m, "stash", "pop")
    gr2(root, "commit", "-a", "-m", "mine")
    gr2(root, "push")
    gr2(ada, "pull")
    assert (ada / "app" / "f.txt").read_text() == "v2\n"
    assert [(ada / m / "g.txt").read_text() for m in ("app", "web")] == ["cleo app\n", "cleo web\n"]


def test_a_colleagues_deletion_is_not_dropped_either(ada, tmp_path, gr2, cleo):
    (ada / "app" / "g.txt").unlink()
    gr2(ada, "commit", "-a", "-m", "g goes")
    gr2(ada, "push")
    git(cleo, "fetch", "-q", "origin", f"+{griplink.NS}/*:{griplink.NS}/*")
    write(cleo / "app" / "f.txt", "cleo\n")
    assert "also has g.txt," in gr2(cleo, "commit", "-a", "-m", "mine", code=3)


@pytest.mark.skipif(os.name == "nt", reason="Windows takes no control character in a file name")
def test_a_colleagues_file_name_cannot_colour_the_refusal(ada, cleo, gr2):
    write(ada / "app" / "\x1b[31mred", "a\n")
    git(ada / "app", "add", "-A")
    gr2(ada, "commit", "-m", "a name")
    gr2(ada, "push")
    git(cleo, "fetch", "-q", "origin", f"+{griplink.NS}/*:{griplink.NS}/*")
    write(cleo / "app" / "g.txt", "cleo\n")
    said = gr2(cleo, "commit", "-a", "-m", "mine", code=3)
    assert "[31mred" in said and "\x1b" not in said


def test_the_refusal_comes_before_another_members_change_is_taken(ada, tmp_path, gr2):
    """aaa sorts before app; its change must not be recorded by a commit that then refuses."""
    gr2(ada, "add", str(tmp_path / "app.git"), "aaa")
    write(ada / "aaa" / "f.txt", "mine\n")
    griplink._note_held(ada, griplink.member_dir(ada, "app"), None)
    git(ada / "app", "reset", "-q", "--hard")
    write(ada / "app" / "g.txt", "mine\n")
    before = griplink._cur(ada, griplink.member_ref("aaa"))
    gr2(ada, "commit", "-a", "-m", "both", code=3)
    assert griplink._cur(ada, griplink.member_ref("aaa")) == before


def test_one_who_held_the_change_may_leave_a_file_of_it_out(ada, gr2):
    write(ada / "app" / "g.txt", "three\n")
    gr2(ada, "commit", "-a", "-m", "two files")
    take_back(ada)
    gr2(ada, "commit", "-a", "-m", "only g")
    assert [p for p, _, _ in held(ada)[0]] == ["g.txt"]


def test_a_root_of_an_older_gr2_with_no_note_goes_on_working(ada, gr2):
    (griplink._git_dir(griplink.member_dir(ada, "app")) / griplink.HELD_NOTE).unlink()
    write(ada / "app" / "f.txt", "v3\n")
    gr2(ada, "commit", "-a", "-m", "v3")
    assert [p for p, _, _ in held(ada)[0]] == ["f.txt"]


def test_a_commit_with_nothing_new_learns_that_this_checkout_holds_the_change(ada, gr2):
    """An older gr2 left no note; once commit has seen the very change staged here, it can be taken back."""
    (griplink._git_dir(griplink.member_dir(ada, "app")) / griplink.HELD_NOTE).unlink()
    gr2(ada, "commit", "-a", "-m", "again", code=1)
    take_back(ada)
    gr2(ada, "commit", "-a", "-m", "back")
    assert held(ada) == ([], [])


def test_commit_says_in_words_that_a_change_is_taken_back(ada, tmp_path, gr2):
    take_back(ada)
    said = gr2(ada, "commit", "-a", "-m", "back")
    assert "app: its change is taken back; the workspace holds none for it now" in said and "stays staged" not in said
    gr2(ada, "add", str(tmp_path / "app.git"), "two")
    write(ada / "two" / "f.txt", "v2\n")
    said = gr2(ada, "commit", "-a", "-m", "two")
    assert "taken back" not in said and "stays staged" in said
