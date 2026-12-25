"""`gr2 store init --mode full` in a repository that is there already: made at a host with a README, or by `git init`."""
from __future__ import annotations

import json
import os
import re
import shlex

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


def test_a_file_that_the_users_git_settings_hide_is_seen(repo, monkeypatch):
    git(repo, "config", "status.showUntrackedFiles", "no")
    (repo / "notes.txt").write_text("mine\n")
    _refused(repo, monkeypatch, 3, "files that are not committed")


@pytest.mark.parametrize("how", ["hidden", "ignored", "a dangling link"])
def test_a_readme_in_a_repo_without_a_commit_is_never_written_over(tmp_path, repo, monkeypatch, how):
    """HEAD is on another branch than main, so a refusal that comes late would show as a moved HEAD."""
    empty = tmp_path / "empty"
    empty.mkdir()
    git(empty, "init", "-q", "-b", "trunk")
    readme = empty / "README.md"
    readme.symlink_to(tmp_path / "gone") if how == "a dangling link" else readme.write_text("mine\n")
    if how == "hidden":
        git(empty, "config", "status.showUntrackedFiles", "no")
    else:
        (empty / ".git" / "info").mkdir(exist_ok=True)
        (empty / ".git" / "info" / "exclude").write_text("README.md\n")
    _refused(empty, monkeypatch, 3, "not committed")
    assert git(empty, "symbolic-ref", "HEAD") == "refs/heads/trunk"
    assert os.readlink(readme) == str(tmp_path / "gone") if how == "a dangling link" else readme.read_text() == "mine\n"
    assert not (tmp_path / "gone").exists()


def test_a_readme_in_a_folder_without_a_repo_is_kept_and_the_step_works(tmp_path, repo, monkeypatch):
    plain = tmp_path / "plain"
    plain.mkdir()
    (plain / "README.md").write_text("mine\n")
    made = init(plain, monkeypatch)
    assert made.exit_code == 3 and "Nothing was changed" in made.stderr, made.output
    assert [p.name for p in plain.iterdir()] == ["README.md"] and (plain / "README.md").read_text() == "mine\n"
    for step in re.search(r"\((git init.*?)\)", made.stderr)[1].split(", "):
        git(plain, *shlex.split(step)[1:])
    assert init(plain, monkeypatch).exit_code == 0
    assert (plain / "README.md").read_text() == "mine\n" and _ref(plain, STOOK)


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
    assert added.exit_code == 3 and "file, folder or link of that name" in added.stderr, added.output
    assert git(repo, "rev-parse", "HEAD") == at and not (repo / "api.griplink").exists()


@pytest.mark.parametrize("target", ["elsewhere", "nowhere"])
def test_a_member_cannot_take_the_name_of_a_link_of_the_users_own(world, repo, monkeypatch, target):
    (repo.parent / "elsewhere").mkdir()
    assert init(repo, monkeypatch).exit_code == 0
    (repo / "api").symlink_to(repo.parent / target)
    at = git(repo, "rev-parse", "HEAD")
    added = gr2(repo, monkeypatch, "add", str(world["url"]), "api")
    assert added.exit_code == 3 and "file, folder or link of that name" in added.stderr, added.output
    assert git(repo, "rev-parse", "HEAD") == at and not (repo / "api.griplink").exists()
    assert os.readlink(repo / "api") == str(repo.parent / target)


def test_a_link_that_an_earlier_add_left_is_taken_over(world, repo, monkeypatch):
    assert init(repo, monkeypatch).exit_code == 0
    (repo / "api").symlink_to("api.griplink/001.2_pin")
    added = gr2(repo, monkeypatch, "add", str(world["url"]), "api")
    assert added.exit_code == 0 and (repo / "api" / "a.txt").read_text() == "v1\n", added.output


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
