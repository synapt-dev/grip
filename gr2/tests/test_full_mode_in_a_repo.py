"""`gr2 store init --mode full` in a repository that is there already: made at a host with a README, or by `git init`."""
from __future__ import annotations

import json
import os
import re
import shlex
import subprocess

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


def _all_of(folder):
    """Every file, link and folder under it, with its bytes. Not the index, whose time stamps git status refreshes."""
    seen = {}
    for path in sorted(folder.rglob("*")):
        name = str(path.relative_to(folder))
        if path.name != "index":
            seen[name] = os.readlink(path) if path.is_symlink() else path.read_bytes() if path.is_file() else None
    return seen


def _two_files(repo):
    for name in ("a.txt", "b.txt"):
        (repo / name).write_text(f"{name}\n")
    git(repo, "add", "a.txt", "b.txt")
    git(repo, "commit", "-q", "-m", "two files")
    return repo


def _bare_copy(repo, head):
    """A host whose HEAD names `head`, there or not."""
    up = repo.parent / "up.git"
    git(repo.parent, "clone", "-q", "--bare", str(repo), str(up))
    git(up, "symbolic-ref", "HEAD", f"refs/heads/{head}")
    return up


def _clone_of(up):
    git(up.parent, "clone", "-q", str(up), "C")
    return up.parent / "C"


def orphan_branch_beside_main(repo):
    git(_two_files(repo), "switch", "-q", "--orphan", "fresh")
    return repo


def clone_whose_host_names_a_missing_branch(repo):
    return _clone_of(_bare_copy(_two_files(repo), "master"))


def clone_with_no_main_at_all(repo):
    git(_two_files(repo), "branch", "-m", "trunk")
    return _clone_of(_bare_copy(repo, "main"))


def fetched_and_never_checked_out(repo):
    up, new = _bare_copy(_two_files(repo), "main"), repo.parent / "C"
    new.mkdir()
    git(new, "init", "-q", "-b", "main")
    git(new, "remote", "add", "origin", str(up))
    git(new, "fetch", "-q", "origin")
    return new


def only_a_local_branch_of_another_name(repo):
    git(_two_files(repo), "branch", "-m", "trunk")
    git(repo, "switch", "-q", "--orphan", "fresh")
    return repo


def remote_names_its_branch_and_none_is_here(repo):
    """origin/HEAD is there too, a name for another branch that cannot be switched to."""
    git(_two_files(repo), "branch", "-m", "trunk")
    new = _clone_of(_bare_copy(repo, "trunk"))
    git(new, "switch", "-q", "--orphan", "fresh")
    git(new, "branch", "-D", "trunk")
    return new


def main_is_at_the_remote_beside_another_branch_here(repo):
    git(_two_files(repo), "branch", "another")
    new = _clone_of(_bare_copy(repo, "main"))
    git(new, "switch", "-q", "another")
    git(new, "branch", "-D", "main")
    git(new, "switch", "-q", "--orphan", "fresh")
    return new


def only_tags(repo):
    git(_two_files(repo), "tag", "v1")
    git(repo, "switch", "-q", "--orphan", "fresh")
    git(repo, "branch", "-D", "main")
    return repo


def only_a_stash(repo):
    (_two_files(repo) / "a.txt").write_text("later\n")
    git(repo, "stash", "-q")
    git(repo, "switch", "-q", "--orphan", "fresh")
    git(repo, "branch", "-D", "main")
    return repo


def detached_head(repo):
    git(_two_files(repo), "switch", "-q", "--detach")
    return repo


def _side_and_main(repo):
    """main and side both change a.txt, so neither merges into the other by itself."""
    git(_two_files(repo), "switch", "-q", "-c", "side")
    (repo / "a.txt").write_text("side\n")
    git(repo, "commit", "-q", "-a", "-m", "side")
    git(repo, "switch", "-q", "main")
    (repo / "a.txt").write_text("main\n")
    git(repo, "commit", "-q", "-a", "-m", "main")
    return repo


def merge_under_way_with_nothing_to_see(repo):
    git(_side_and_main(repo), "merge", "-q", "--no-commit", "-s", "ours", "side")
    assert git(repo, "status", "--porcelain") == ""
    return repo


def _stops(repo, *args):
    """A git command that stops halfway, and leaves nothing uncommitted behind."""
    assert subprocess.run(["git", "-C", str(repo), *args], capture_output=True).returncode != 0
    if git(repo, "status", "--porcelain", "--untracked-files=no"):
        git(repo, "restore", "--staged", "--worktree", ".")
    assert git(repo, "status", "--porcelain") == ""
    return repo


def cherry_pick_that_came_out_empty(repo):
    _side_and_main(repo)
    return _stops(repo, "cherry-pick", "HEAD")


def revert_that_stopped(repo):
    (_side_and_main(repo) / "a.txt").write_text("two\n")
    git(repo, "commit", "-qam", "two")
    (repo / "a.txt").write_text("three\n")
    git(repo, "commit", "-qam", "three")
    return _stops(repo, "revert", "--no-edit", "HEAD~1")


def patch_series_that_stopped(repo):
    _side_and_main(repo)
    (repo / ".git" / "one.patch").write_text(git(repo, "format-patch", "--stdout", "-1", "side") + "\n")
    return _stops(repo, "am", "-q", str(repo / ".git" / "one.patch"))


def picks_left_over_after_a_reset(repo):
    _side_and_main(repo)
    subprocess.run(["git", "-C", str(repo), "cherry-pick", "side", "main~1"], capture_output=True)
    git(repo, "reset", "-q", "--hard")
    assert not (repo / ".git" / "CHERRY_PICK_HEAD").exists() and (repo / ".git" / "sequencer").is_dir()
    return repo


def rebase_stopped_for_an_edit(repo):
    _two_files(repo)
    (repo / ".git" / "edit.sh").write_text("sed -e s/^pick/edit/ \"$1\" > \"$1.new\" && mv \"$1.new\" \"$1\"\n")
    git(repo, "-c", f"sequence.editor=sh {shlex.quote(str(repo / '.git' / 'edit.sh'))}", "rebase", "-q", "-i", "HEAD~1")
    assert git(repo, "status", "--porcelain") == ""
    return repo


def bisect_begun(repo):
    git(_two_files(repo), "bisect", "start")
    return repo


def bare_repository(repo):
    return _bare_copy(_two_files(repo), "main")


def bare_repository_that_git_cannot_read(repo):
    up = bare_repository(repo)
    (up / "HEAD").write_text("")
    return up


def folder_inside_a_git_folder(repo):
    (repo / ".git" / "inside").mkdir()
    return repo / ".git" / "inside"


def git_folder_marked_bare(repo):
    git(repo, "config", "core.bare", "true")
    return repo


def files_that_lie_elsewhere(repo):
    (repo.parent / "files").mkdir()
    git(repo, "config", "core.worktree", str(repo.parent / "files"))
    return repo


def linked_worktree(repo):
    git(_two_files(repo), "switch", "-q", "-c", "side")
    git(repo, "worktree", "add", "-q", str(repo.parent / "W"), "main")
    return repo.parent / "W"


def git_folder_that_is_a_link(repo):
    (repo / ".git").rename(repo.parent / "gitdir")
    (repo / ".git").symlink_to(repo.parent / "gitdir")
    return repo


def git_link_to_nowhere(repo):
    (repo.parent / "D").mkdir()
    (repo.parent / "D" / ".git").symlink_to(repo.parent / "gone")
    return repo.parent / "D"


def git_folder_that_git_cannot_read(repo):
    (repo.parent / "D" / ".git").mkdir(parents=True)
    return repo.parent / "D"


def a_file_marked_assume_unchanged(repo):
    git(_two_files(repo), "update-index", "--assume-unchanged", "a.txt")
    (repo / "a.txt").write_text("an edit nobody sees\n")
    return repo


def sparse_checkout(repo):
    git(_two_files(repo), "sparse-checkout", "set", "--no-cone", "/b.txt")
    return repo


# state, words of the refusal, the steps as printed (None: no step that can be typed as it stands), what a second init says
ODD = [
    (orphan_branch_beside_main, "the branch it is on has none", ["git switch main"], 0),
    (clone_whose_host_names_a_missing_branch, "the branch it is on has none", ["git switch --track origin/main"], 0),
    (clone_with_no_main_at_all, "the branch it is on has none",
     ["git switch --track origin/trunk", "git branch -m trunk main"], 0),
    (fetched_and_never_checked_out, "the branch it is on has none", ["git switch --track origin/main"], 0),
    (only_a_local_branch_of_another_name, "the branch it is on has none", ["git switch trunk", "git branch -m trunk main"], 0),
    (remote_names_its_branch_and_none_is_here, "the branch it is on has none",
     ["git switch --track origin/trunk", "git branch -m trunk main"], 0),
    (main_is_at_the_remote_beside_another_branch_here, "the branch it is on has none",
     ["git switch --track origin/main"], 0),
    (only_tags, "git switch -c main COMMIT", None, None),
    (only_a_stash, "git switch -c main COMMIT", None, None),
    (detached_head, "a detached HEAD", ["git switch main"], 0),
    (merge_under_way_with_nothing_to_see, "is not finished", None, None),
    (rebase_stopped_for_an_edit, "is not finished", None, None),
    (cherry_pick_that_came_out_empty, "is not finished", None, None),
    (revert_that_stopped, "is not finished", None, None),
    (patch_series_that_stopped, "is not finished", None, None),
    (picks_left_over_after_a_reset, "is not finished", None, None),
    (bisect_begun, "is not finished", None, None),
    (bare_repository, "bare repository or lies inside one", None, None),
    (bare_repository_that_git_cannot_read, "bare repository or lies inside one", None, None),
    (folder_inside_a_git_folder, "bare repository or lies inside one", None, None),
    (git_folder_marked_bare, "lie elsewhere", None, None),
    (files_that_lie_elsewhere, "lie elsewhere", None, None),
    (linked_worktree, "linked worktree", None, None),
    (git_folder_that_is_a_link, "lie elsewhere", None, None),
    (git_link_to_nowhere, "lie elsewhere", None, None),
    (git_folder_that_git_cannot_read, "git cannot read the repository there", None, None),
    (a_file_marked_assume_unchanged, "pass over some of its files", None, None),
    (sparse_checkout, "pass over some of its files", None, None),
]


@pytest.mark.parametrize("state,words,steps,then", ODD, ids=[row[0].__name__ for row in ODD])
def test_a_state_that_init_does_not_know_is_refused_and_not_written_into(repo, monkeypatch, state, words, steps, then):
    odd = state(repo)
    everything = _all_of(repo.parent)
    made = init(odd, monkeypatch) if odd.parent == repo.parent else gr2(odd, monkeypatch, "store", "init", "--mode", "full")
    assert made.exit_code == 3 and words in made.stderr and "Traceback" not in made.output, made.output
    assert _all_of(repo.parent) == everything
    for step in steps or []:
        assert step in made.stderr, made.output
        git(odd, *shlex.split(step)[1:])
        made = init(odd, monkeypatch)
    if steps:
        assert made.exit_code == then and _ref(odd, STOOK), made.output
        assert (odd / "a.txt").read_text() == "a.txt\n" and git(odd, "log", "-1", "--format=%s", "HEAD") == "two files"


def test_a_refusal_is_about_the_whole_history_and_main_keeps_its_files(repo, monkeypatch):
    """The state of the first row again, by what it cost: a commit on main that deleted every file in it, at exit 0."""
    at = git(_two_files(repo), "rev-parse", "main")
    git(repo, "switch", "-q", "--orphan", "fresh")
    assert init(repo, monkeypatch).exit_code == 3
    assert git(repo, "rev-parse", "main") == at and git(repo, "symbolic-ref", "HEAD") == "refs/heads/fresh"
    assert git(repo, "ls-tree", "--name-only", "main").split() == ["README.md", "a.txt", "b.txt"]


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
