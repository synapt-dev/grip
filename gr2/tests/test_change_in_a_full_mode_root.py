"""`gr2 change` and `gr2 status` at a full-mode root: a change on a branch of its own in each member, one review of all.

Written by the author of the change (not by an independent reader).
"""
from __future__ import annotations

import subprocess

import pytest

from gr2.python_cli import griplink
from gr2.python_cli.review_run import strip_ansi

from tests.test_clone_workspace import MEMBERS, git, gr2, here, pushed  # noqa: F401


@pytest.fixture
def root(here, pushed, monkeypatch):  # noqa: F811
    if pushed["shape"] != "full":
        pytest.skip("a full-mode root's rows")
    monkeypatch.chdir(here / "made")
    return here / "made"


def _edit(root, *members) -> None:
    for m in members:
        (root / m / "f").write_text(f"{m} edited\n")


def _change(*members):
    return gr2("change", "topic", "-m", "one line in each", *[a for m in members for a in ("--repo-path", m)])


def _heads(root) -> dict:
    return {m: git(root / m, "rev-parse", "HEAD") for m in MEMBERS}


def test_the_road_status_names_ends_in_one_review_of_every_member(root):
    """The remote of api has moved on since the pin, as it does when somebody else lands work meanwhile."""
    _edit(root, *MEMBERS)
    said = gr2("status").stdout.splitlines()
    assert "gr2 change <branch> -m <message> --repo-path api --repo-path web, at the root" in "\n".join(said)
    out = _change(*MEMBERS)
    assert out.exit_code == 0, out.stderr
    heads = _heads(root)
    assert out.stdout.splitlines() == [f"{m}: topic {heads[m][:7]} (1 paths)" for m in MEMBERS]
    before = git(root, "for-each-ref")
    out = gr2("review", "pin")
    said = " ".join(strip_ansi(out.output + out.stderr).replace("│", " ").split())
    assert out.exit_code == 2 and "base_not_live_head" in said and " rebase origin/main), then pin again" in said, said
    fetch = said.split("remote-tracking tip; ", 1)[1].split(", then ", 1)[0]
    assert subprocess.run(["sh", "-c", fetch], cwd=root).returncode == 0, fetch  # the step it names, as printed
    out = gr2("review", "pin")
    said = " ".join(strip_ansi(out.output + out.stderr).replace("│", " ").split())
    assert out.exit_code == 2 and "no review id was minted" in said, said
    assert "cannot pin: api (" in said and "git -C api rebase origin/main, then pin" in said, said
    assert git(root, "for-each-ref") == before, "half of a change is never pinned"
    git(root, "-C", "api", "rebase", "-q", "-X", "theirs", "origin/main")  # the step it names, from the root
    out = gr2("review", "pin")
    assert out.exit_code == 0, out.output + out.stderr
    assert all(sha[:12] in out.output + out.stderr for sha in _heads(root).values()), out.output + out.stderr


def test_a_member_left_out_on_purpose_does_not_stop_the_pin_of_the_other(root):
    _edit(root, *MEMBERS)
    assert _change(*MEMBERS).exit_code == 0
    out = gr2("review", "pin", "--members", "web")
    said = strip_ansi(out.output + out.stderr)
    assert out.exit_code == 0 and _heads(root)["web"][:12] in said and "api (excluded by --members)" in said, said


def test_a_member_with_nothing_of_its_own_is_left_alone_and_said(root):
    """api is only behind its remote: nothing of this change is in it, so web is pinned and the exit stays 0."""
    _edit(root, "web")
    assert _change("web").exit_code == 0
    out = gr2("review", "pin")
    said = strip_ansi(out.output + out.stderr)
    assert out.exit_code == 0 and _heads(root)["web"][:12] in said and "not pinned: api (" in said, said


def test_a_member_whose_change_is_still_on_the_root_stops_the_pin_of_the_other(root):
    _edit(root, "web")
    assert _change("web").exit_code == 0
    _edit(root, "api")
    git(root / "api", "add", "f")
    out = gr2("commit", "-m", "api's part, on the root")
    assert out.exit_code == 0, out.output + out.stderr
    before = git(root, "for-each-ref")
    out = gr2("review", "pin")
    said = " ".join(strip_ansi(out.output + out.stderr).replace("│", " ").split())
    assert out.exit_code == 2 and "cannot pin: api (carries a change on the root" in said and "gr2 promote api" in said, said
    assert git(root, "for-each-ref") == before


def test_status_reads_a_members_own_commit_as_a_commit_never_as_staged_work(root):
    _edit(root, *MEMBERS)
    assert _change(*MEMBERS).exit_code == 0
    said, heads = gr2("status").stdout.splitlines(), _heads(root)
    assert said[0] == "status: on main, upstream origin/main; nothing to commit", said
    for m in MEMBERS:
        assert f"{m}: its own commit {heads[m][:12]} on topic is past the pin (gr2 review pin takes it into a review)" in said
    assert "gr2 commit" not in "\n".join(said), said


def test_a_member_with_its_own_commit_and_more_staged_is_still_named_as_staged(root):
    _edit(root, "api")
    assert _change("api").exit_code == 0
    (root / "api" / "f").write_text("more\n")
    git(root / "api", "add", "f")
    said = gr2("status").stdout
    assert 'api: changes staged for gr2 commit (use "gr2 commit")' in said and "its own commit" not in said, said


def test_a_member_behind_its_pin_is_not_said_to_be_past_it(root):
    _edit(root, "api")
    assert _change("api").exit_code == 0
    git(root / "api", "checkout", "-q", "--orphan", "other")
    git(root / "api", "commit", "-q", "-m", "no shared history")
    assert "its own commit" not in gr2("status").stdout


def test_a_staged_or_detached_member_is_not_sent_to_a_verb_that_refuses_it(root):
    _edit(root, *MEMBERS)
    git(root / "api", "checkout", "-q", "--detach")
    assert "--repo-path web, at the root" in gr2("status").stdout and "--repo-path api" not in gr2("status").stdout
    git(root / "web", "add", "f")
    (root / "web" / "f").write_text("and more\n")
    assert "gr2 change" not in gr2("status").stdout


def test_a_member_staged_back_to_its_pin_is_not_sent_to_change_which_refuses_it(root):
    """The index holds the pin's files again and HEAD is past the pin: nothing for gr2 commit, and still a staged change."""
    pin = _heads(root)["api"]
    _edit(root, "api")
    assert _change("api").exit_code == 0
    git(root / "api", "read-tree", pin)
    (root / "api" / "f").write_text("and more\n")
    said = gr2("status").stdout
    assert "api" in said and "gr2 change" not in said, said
    assert "staged_index" in _change("api").stderr


def test_a_refusal_of_change_names_the_member_and_the_way_on(root):
    _edit(root, "api")
    git(root / "api", "add", "f")
    out = _change("api")
    assert out.exit_code == 2 and griplink.PIN not in out.stderr, out.stderr
    assert "staged_index: api: the index already differs from HEAD; next: git reset inside it unstages and keeps the edits" in out.stderr
    git(root / "api", "reset", "-q")
    assert (root / "api" / "f").read_text() == "api edited\n"
    assert _change("api").exit_code == 0


@pytest.mark.parametrize("where", ["on a branch at the pin", "detached", "on a branch past the pin"])
def test_promote_keeps_a_member_on_the_branch_it_stood_on(root, where):
    api = root / "api"
    pin = git(api, "rev-parse", "HEAD")
    git(api, "checkout", "-q", *(["--detach"] if where == "detached" else ["-B", "topic"]))
    git(api, "branch", "-f", "other", pin)
    _edit(root, "api")
    assert gr2("commit", "-a", "-m", "carried").exit_code == 0
    if where == "on a branch past the pin":
        tree = git(api, "rev-parse", f"{pin}^{{tree}}")
        later = git(api, "commit-tree", tree, "-p", pin, "-m", "later")
        git(api, "update-ref", "refs/heads/topic", later)
    out = gr2("promote", "api")
    if where == "on a branch past the pin":
        assert git(api, "rev-parse", "topic") == later  # never moved over a commit it holds
        assert out.exit_code == 0, out.output + out.stderr
        assert (git(api, "rev-parse", "HEAD~1"), git(api, "rev-parse", "--abbrev-ref", "HEAD")) == (pin, "HEAD")
        return
    assert out.exit_code == 0, out.output + out.stderr
    head = git(api, "rev-parse", "HEAD")
    assert git(api, "rev-parse", "HEAD~1") == pin
    assert git(api, "rev-parse", "--abbrev-ref", "HEAD") == ("HEAD" if where == "detached" else "topic")
    if where != "detached":
        assert git(api, "rev-parse", "topic") == head
    assert git(api, "rev-parse", "other") == pin
    assert git(api, "status", "--porcelain") == ""


@pytest.mark.parametrize("line", ["main", "dev"])
def test_a_member_whose_main_line_has_another_name_is_pinned_against_it(here, line, monkeypatch):  # noqa: F811
    src, bare, made = here / "src", here / "api.git", here / "one"
    git(here, "init", "-q", "-b", line, str(src))
    (src / "f").write_text("v1\n")
    git(src, "add", "f")
    git(src, "commit", "-q", "-m", "base")
    git(here, "clone", "-q", "--bare", str(src), str(bare))
    assert gr2("store", "init", "--mode", "full", str(made), "--clone", f"api={bare}").exit_code == 0
    said = (made / ".gitmodules").read_text()
    assert ("branch = dev" in said) is (line == "dev"), said
    assert ("branch =" in said) is (line == "dev"), said
    assert git(made, "status", "--porcelain") == ""
    monkeypatch.chdir(made)
    _edit(made, "api")
    assert _change("api").exit_code == 0
    out = gr2("review", "pin")
    assert out.exit_code == 0, out.output + out.stderr
    assert git(made / "api", "rev-parse", f"origin/{line}")[:12] in out.output + out.stderr
