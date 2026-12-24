"""`gr2 store init --mode full` in a repository that is there already: made at a host with a README, or by `git init`."""
from __future__ import annotations

import json

import pytest

from tests.test_griplink_cli import ENV, _ref, git, gr2, world  # noqa: F401  (world is a fixture)

STOOK = "refs/dev.synapt.grip/STOOK"


@pytest.fixture
def repo(tmp_path, monkeypatch):
    for k, v in ENV.items():
        monkeypatch.setenv(k, v)
    made = tmp_path / "E"
    made.mkdir()
    git(made, "init", "-q", "-b", "main")
    (made / "README.md").write_text("# made at the host\n")
    git(made, "add", "README.md")
    git(made, "commit", "-q", "-m", "Initial commit")
    return made


def init(repo, monkeypatch, *more):
    return gr2(repo.parent, monkeypatch, "store", "init", "--mode", "full", repo.name, *more)


def test_a_repo_with_a_first_commit_becomes_the_root_and_keeps_it(repo, monkeypatch):
    first = git(repo, "rev-parse", "HEAD")
    made = init(repo, monkeypatch)
    assert made.exit_code == 0, made.output
    assert git(repo, "rev-parse", "HEAD") == first and _ref(repo, STOOK)
    assert (repo / "README.md").read_text() == "# made at the host\n"
    assert git(repo, "status", "--porcelain") == ""


def test_members_are_added_on_top_of_its_history(world, repo, monkeypatch):
    first = git(repo, "rev-parse", "HEAD")
    made = init(repo, monkeypatch, "--clone", f"api={world['url']}")
    assert made.exit_code == 0, made.output
    git(repo, "merge-base", "--is-ancestor", first, "HEAD")
    assert (repo / "api" / "a.txt").read_text() == "v1\n"
    assert (repo / "README.md").read_text() == "# made at the host\n"
    shown = gr2(repo, monkeypatch, "status")
    assert shown.exit_code == 0 and "nothing to commit" in shown.stdout, shown.output


@pytest.mark.parametrize("branch", ["main", "master"])
def test_a_repo_without_a_commit_gets_the_first_one_on_main(tmp_path, repo, monkeypatch, branch):
    empty = tmp_path / "empty"
    empty.mkdir()
    git(empty, "init", "-q", "-b", branch)
    made = init(empty, monkeypatch)
    assert made.exit_code == 0, made.output
    assert git(empty, "symbolic-ref", "--short", "HEAD") == "main"
    assert git(empty, "log", "--format=%s") == "workspace" and _ref(empty, STOOK)


def _refused(repo, monkeypatch, code, words):
    before = (git(repo, "for-each-ref"), git(repo, "status", "--porcelain"), (repo / ".git" / "config").read_text())
    made = init(repo, monkeypatch)
    assert made.exit_code == code and words in made.stderr, made.output
    assert (git(repo, "for-each-ref"), git(repo, "status", "--porcelain"), (repo / ".git" / "config").read_text()) == before


def test_what_is_not_committed_is_not_touched(repo, monkeypatch):
    (repo / "notes.txt").write_text("mine\n")
    _refused(repo, monkeypatch, 3, "not committed")


def test_a_file_in_a_repo_without_a_commit_is_not_touched(tmp_path, repo, monkeypatch):
    empty = tmp_path / "empty"
    empty.mkdir()
    git(empty, "init", "-q", "-b", "main")
    (empty / "README.md").write_text("mine\n")
    _refused(empty, monkeypatch, 3, "not committed")
    assert (empty / "README.md").read_text() == "mine\n"


def test_another_branch_is_refused_with_the_next_step(repo, monkeypatch):
    git(repo, "branch", "-m", "trunk")
    _refused(repo, monkeypatch, 3, "(or git branch -m trunk main), then gr2 store init --mode full again")


def test_a_repo_with_submodules_is_refused(repo, monkeypatch):
    git(repo, "update-index", "--add", "--cacheinfo", f"160000,{git(repo, 'rev-parse', 'HEAD')},lib/sub")
    git(repo, "commit", "-q", "-m", "a submodule")
    (repo / "lib" / "sub").mkdir(parents=True)
    _refused(repo, monkeypatch, 4, "holds submodules")


def test_a_member_cannot_take_the_name_of_a_folder_that_is_there(world, repo, monkeypatch):
    (repo / "api").mkdir()
    (repo / "api" / "mine.txt").write_text("mine\n")
    git(repo, "add", "api")
    git(repo, "commit", "-q", "-m", "a folder")
    assert init(repo, monkeypatch).exit_code == 0
    at = git(repo, "rev-parse", "HEAD")
    added = gr2(repo, monkeypatch, "add", str(world["url"]), "api")
    assert added.exit_code == 3 and "file or folder of that name" in added.stderr, added.output
    assert git(repo, "rev-parse", "HEAD") == at and not (repo / "api.griplink").exists()


def test_init_says_under_which_name_its_commits_are_written(tmp_path, repo, monkeypatch):
    for key in ("GIT_AUTHOR_NAME", "GIT_AUTHOR_EMAIL", "GIT_COMMITTER_NAME", "GIT_COMMITTER_EMAIL"):
        monkeypatch.delenv(key)
    git(repo, "config", "user.name", "Seat One")
    git(repo, "config", "user.email", "seat@example.invalid")
    made = init(repo, monkeypatch)
    assert made.exit_code == 0 and "written as Seat One <seat@example.invalid>\n" in made.stdout, made.output
    monkeypatch.setenv("GIT_AUTHOR_NAME", "x")
    monkeypatch.setenv("GIT_AUTHOR_EMAIL", "x@x")
    monkeypatch.setenv("GIT_COMMITTER_NAME", "x")
    monkeypatch.setenv("GIT_COMMITTER_EMAIL", "x@x")
    other = gr2(tmp_path, monkeypatch, "store", "init", "--mode", "full", "N", "--json")
    assert json.loads(other.stdout)["author"] == "x <x@x>"
