"""Full mode, two people on one workspace, the way a person types it: the root's remote is named without raw git, two
people change one file on different lines and both changes stay, and a change the other side published is let go."""
from __future__ import annotations

import json
import subprocess
from pathlib import Path

import pytest

from gr2.python_cli import griplink
from gr2.python_cli.app import app
from gr2.python_cli.griplink import GriplinkRefusal
from tests.conftest import make_cli_runner
from tests.test_griplink_step1 import git, world  # noqa: F401  (api and web, pushed once)
from tests.test_griplink_step3 import _peer, _read, _state, _write

NINE = "".join(f"{n}\n" for n in range(1, 10))
runner = make_cli_runner()


def _nine_lines_in_api(world) -> tuple[Path, Path]:
    """src/n.txt with nine lines is part of api's own history, and both people stand on it."""
    ws = world["ws"]
    _write(ws, "api", "src/n.txt", NINE)
    git(griplink.member_dir(ws, "api"), "add", "src/n.txt")
    griplink.commit(ws, "nine lines", stage_all=True)
    griplink.promote(ws, "api")
    griplink.push(ws, push_members=True)
    return ws, _peer(world)


def _edit(root: Path, was: str, now: str) -> None:
    _write(root, "api", "src/n.txt", _read(root, "api", "src/n.txt").replace(was, now))


def test_two_people_on_different_lines_of_one_file_keep_both(world):
    ws, peer = _nine_lines_in_api(world)
    _edit(peer, "1\n", "one\n")
    griplink.commit(peer, "peer", stage_all=True)
    griplink.push(peer)
    _edit(ws, "9\n", "nine\n")
    griplink.commit(ws, "ws", stage_all=True)
    assert griplink.pull(ws)["merged"] == ["api"]
    assert _read(ws, "api", "src/n.txt") == NINE.replace("1\n", "one\n").replace("9\n", "nine\n")
    griplink.push(ws)
    griplink.pull(peer)
    assert _read(peer, "api", "src/n.txt") == _read(ws, "api", "src/n.txt")


def test_the_same_line_stops_by_member_and_file_and_nothing_moves(world):
    ws, peer = _nine_lines_in_api(world)
    _edit(peer, "5\n", "peer\n")
    griplink.commit(peer, "peer", stage_all=True)
    griplink.push(peer)
    _edit(ws, "5\n", "ws\n")
    griplink.commit(ws, "ws", stage_all=True)
    before = _state(ws)
    with pytest.raises(GriplinkRefusal) as exc:
        griplink.pull(ws)
    assert exc.value.code == 3 and str(exc.value).startswith("api: a real conflict in 'src/n.txt'"), str(exc.value)
    assert _state(ws) == before and "ws\n" in _read(ws, "api", "src/n.txt")


def test_one_side_deletes_what_the_other_changed_is_a_conflict_and_not_both(world):
    ws, peer = _nine_lines_in_api(world)
    git(griplink.member_dir(peer, "api"), "rm", "-q", "src/n.txt")
    griplink.commit(peer, "peer", stage_all=True)
    griplink.push(peer)
    _edit(ws, "5\n", "ws\n")
    griplink.commit(ws, "ws", stage_all=True)
    with pytest.raises(GriplinkRefusal) as exc:
        griplink.pull(ws)
    assert "one side deleted what the other changed" in str(exc.value), str(exc.value)


def test_a_change_the_other_side_published_is_let_go_by_the_pull(world):
    ws = world["ws"]
    _write(ws, "api", "src/f1.py", "one change\n")
    _write(ws, "web", "src/f3.py", "one change\n")
    griplink.commit(ws, "one change in two", stage_all=True)
    griplink.push(ws)
    peer = _peer(world)
    for m in ("api", "web"):
        griplink.promote(peer, m)
    griplink.push(peer, push_members=True)
    got = griplink.pull(ws)
    assert sorted(got["dropped"]) == ["api", "web"], got
    assert griplink.status(ws)["moved"] == []
    assert git(ws, "status", "--porcelain") == ""
    assert git(ws, "for-each-ref", "--format=%(refname)", f"{griplink.NS}/__members__/") == ""
    assert griplink.promote(ws, "api")["commit"] is None  # no second, empty commit


def test_the_same_when_this_desk_never_noted_what_it_sent(world):
    ws = world["ws"]
    _write(ws, "api", "src/f1.py", "one change\n")
    griplink.commit(ws, "one", stage_all=True)
    griplink.push(ws)
    for ref in git(ws, "for-each-ref", "--format=%(refname)", "refs/remotes/origin/grip/").split():
        git(ws, "update-ref", "-d", ref)  # as a desk that pushed with an earlier gr2 stands
    peer = _peer(world)
    griplink.promote(peer, "api")
    griplink.push(peer, push_members=True)
    assert griplink.pull(ws)["dropped"] == ["api"]


def test_work_past_the_published_change_is_carried_onto_it_and_published_next(world):
    ws = world["ws"]
    _write(ws, "api", "src/f1.py", "one change\n")
    griplink.commit(ws, "one", stage_all=True)
    griplink.push(ws)
    peer = _peer(world)
    published = griplink.promote(peer, "api")["commit"]
    griplink.push(peer, push_members=True)
    _write(ws, "api", "src/f1.py", "one change\nand more\n")
    griplink.commit(ws, "more", stage_all=True)
    assert griplink.pull(ws)["merged"] == ["api"]
    assert _read(ws, "api", "src/f1.py") == "one change\nand more\n"
    mine = griplink.promote(ws, "api")["commit"]
    griplink.push(ws, push_members=True)
    api = griplink.member_dir(ws, "api")
    assert git(api, "rev-parse", f"{mine}^") == published
    assert git(api, "show", f"{mine}:src/f1.py") == "one change\nand more"
    griplink.pull(peer)
    assert _read(peer, "api", "src/f1.py") == _read(ws, "api", "src/f1.py") == "one change\nand more\n"


def _bare(at: Path) -> Path:
    subprocess.run(["git", "init", "-q", "--bare", "-b", "main", str(at)], check=True, capture_output=True)
    return at


def test_init_names_the_remote_and_the_first_push_says_what_it_did(tmp_path, monkeypatch):
    bare = _bare(tmp_path / "root.git")
    monkeypatch.chdir(tmp_path)
    made = runner.invoke(app, ["store", "init", "team", "--mode", "full", "--remote", "root.git"])
    assert made.exit_code == 0, made.output
    assert git(tmp_path / "team", "remote", "get-url", "origin") == str(bare.resolve())
    monkeypatch.chdir(tmp_path / "team")
    first = runner.invoke(app, ["push"])
    assert first.exit_code == 0 and first.stdout.startswith("pushed the root to origin: main at "), first.stderr
    assert griplink.status(tmp_path / "team")["upstream"] == "origin/main"
    again = runner.invoke(app, ["push"])
    assert again.stdout.startswith("nothing new to push: origin already holds the root at "), again.stderr
    assert json.loads(runner.invoke(app, ["push", "--json"]).stdout)["new"] is False


def test_push_to_names_the_remote_once_and_never_replaces_it(tmp_path, monkeypatch):
    one, two = _bare(tmp_path / "one.git"), _bare(tmp_path / "two.git")
    monkeypatch.chdir(tmp_path)
    assert runner.invoke(app, ["store", "init", "team", "--mode", "full"]).exit_code == 0
    monkeypatch.chdir(tmp_path / "team")
    none = runner.invoke(app, ["push"])
    assert none.exit_code == 5 and "next: gr2 push --to <address>" in none.stderr, none.stderr
    assert runner.invoke(app, ["push", "--to", str(one)]).exit_code == 0
    assert runner.invoke(app, ["push", "--to", str(one)]).exit_code == 0
    other = runner.invoke(app, ["push", "--to", str(two)])
    assert other.exit_code == 4 and "origin of this root is already" in other.stderr, other.stderr
    assert git(tmp_path / "team", "remote", "get-url", "origin") == str(one.resolve())


def test_push_to_knows_its_remote_when_git_settings_rewrite_the_address(tmp_path, monkeypatch):
    """url.<x>.insteadOf: `git remote get-url` answers the rewritten address, never the one that was typed."""
    typed, one = "https://made-up.invalid/one.git", _bare(tmp_path / "one.git")
    settings = tmp_path / "gitconfig"
    settings.write_text(f'[user]\n\tname = A\n\temail = a@example.invalid\n[url "{one.as_posix()}"]\n\tinsteadOf = {typed}\n')
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", str(settings))
    monkeypatch.chdir(tmp_path)
    assert runner.invoke(app, ["store", "init", "team", "--mode", "full"]).exit_code == 0
    monkeypatch.chdir(tmp_path / "team")
    for _ in range(2):
        sent = runner.invoke(app, ["push", "--to", typed])
        assert sent.exit_code == 0, sent.stderr
    assert git(tmp_path / "team", "remote", "get-url", "origin") == one.as_posix()  # the settings do rewrite it
    other = runner.invoke(app, ["push", "--to", "https://made-up.invalid/two.git"])
    assert other.exit_code == 4 and f"already {typed};" in other.stderr, other.stderr


@pytest.mark.parametrize("where", ["init", "push"])
def test_an_address_with_a_login_is_refused_and_not_shown(tmp_path, monkeypatch, where):
    monkeypatch.chdir(tmp_path)
    address = "https://ada:made-up-word@example.invalid/root.git"
    if where == "init":
        got = runner.invoke(app, ["store", "init", "team", "--mode", "full", "--remote", address])
        assert not (tmp_path / "team").exists()
    else:
        assert runner.invoke(app, ["store", "init", "team", "--mode", "full"]).exit_code == 0
        monkeypatch.chdir(tmp_path / "team")
        got = runner.invoke(app, ["push", "--to", address])
        assert git(tmp_path / "team", "remote") == ""
    assert got.exit_code == 4 and "made-up-word" not in got.stdout + got.stderr, got.stderr


def test_status_names_a_change_that_is_in_no_repository_of_its_own_yet(world):
    ws = world["ws"]
    line = "api: a committed change that is not in the member's own repository yet"
    assert line not in griplink.status_lines(griplink.status(ws))
    _write(ws, "api", "src/f1.py", "one change\n")
    griplink.commit(ws, "one", stage_all=True)
    assert line in griplink.status_lines(griplink.status(ws))
    griplink.push(ws)
    assert line in griplink.status_lines(griplink.status(ws))
    griplink.promote(ws, "api")
    assert line not in griplink.status_lines(griplink.status(ws))
