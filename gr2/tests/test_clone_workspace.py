"""`gr2 clone ADDRESS [FOLDER]`: one command from a workspace's address to a filled workspace, in both root shapes."""

from __future__ import annotations

import os
import shutil
import subprocess
from pathlib import Path

import pytest

from gr2.python_cli.app import app

from tests.conftest import make_cli_runner

ENV = {"GIT_AUTHOR_NAME": "x", "GIT_AUTHOR_EMAIL": "x@x", "GIT_COMMITTER_NAME": "x", "GIT_COMMITTER_EMAIL": "x@x",
       "GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_NOSYSTEM": "1", "GIT_TERMINAL_PROMPT": "0",
       "GIT_CONFIG_COUNT": "1", "GIT_CONFIG_KEY_0": "protocol.file.allow", "GIT_CONFIG_VALUE_0": "always"}
MEMBERS = ("api", "web")


def git(repo: Path, *args: str) -> str:
    return subprocess.run(["git", "-C", str(repo), *args], check=True, capture_output=True, text=True).stdout.strip()


def gr2(*args: str):
    return make_cli_runner().invoke(app, list(args))


@pytest.fixture
def here(tmp_path, monkeypatch) -> Path:
    for k, v in ENV.items():
        monkeypatch.setenv(k, v)
    (tmp_path / "desk").mkdir()
    monkeypatch.chdir(tmp_path / "desk")
    return tmp_path


def _bare(tmp: Path, name: str) -> Path:
    seed = tmp / f"seed-{name}"
    seed.mkdir()
    git(seed, "init", "-q", "-b", "main")
    (seed / "f").write_text(f"{name} v1\n")
    git(seed, "add", "f")
    git(seed, "commit", "-q", "-m", "base")
    git(tmp, "clone", "-q", "--bare", str(seed), str(tmp / f"{name}.git"))
    return tmp / f"{name}.git"


@pytest.fixture(params=["compat", "full"])
def pushed(here, monkeypatch, request) -> dict:
    """A workspace of api and web, made and pushed as a user does it. api moves on after its pin, so a clone at the
    branch tip and a clone at the pin differ."""
    urls = {m: _bare(here, m) for m in MEMBERS}
    root, bare = here / "made", here / "team.git"
    git(here, "init", "-q", "--bare", "-b", "main", str(bare))
    clones = [a for m in MEMBERS for a in ("--clone", f"{m}={urls[m]}")]
    assert gr2("store", "init", "--mode", request.param, str(root), *clones).exit_code == 0
    monkeypatch.chdir(root)
    if request.param == "compat":
        assert gr2("commit", "-m", "pins").exit_code == 0
    git(root, "remote", "add", "origin", str(bare))
    out = gr2("push")
    assert out.exit_code == 0, out.output
    pins = {m: git(root / m, "rev-parse", "HEAD") for m in MEMBERS}
    (here / "seed-api" / "f").write_text("api v2\n")
    git(here / "seed-api", "commit", "-qam", "later")
    git(here / "seed-api", "push", "-q", str(urls["api"]), "main")
    monkeypatch.chdir(here / "desk")
    return {"bare": bare, "pins": pins, "urls": urls, "shape": request.param}


def test_one_command_brings_the_root_and_every_member_at_its_pin(here, pushed):
    out = gr2("clone", str(pushed["bare"]))
    assert out.exit_code == 0, out.output
    root = here / "desk" / "team"
    assert {m: git(root / m, "rev-parse", "HEAD") for m in MEMBERS} == pushed["pins"]
    assert (root / "api" / "f").read_text() == "api v1\n"
    assert out.stdout.splitlines()[-1] == f"workspace at {root}"


def test_the_workspace_is_ready_for_the_next_command(here, pushed, monkeypatch):
    assert gr2("clone", str(pushed["bare"]), "mine").exit_code == 0
    monkeypatch.chdir(here / "desk" / "mine")
    out = gr2("status")
    assert out.exit_code == 0, out.output


def test_a_member_that_cannot_be_fetched_names_the_folder_and_the_next_step(here, pushed, monkeypatch):
    shutil.move(pushed["urls"]["web"], here / "gone.git")
    out = gr2("clone", str(pushed["bare"]), "mine")
    root = here / "desk" / "mine"
    assert out.exit_code != 0
    assert "workspace at" not in out.stdout
    assert f"next: cd {root}, then gr2 checkout" in out.stderr
    shutil.move(here / "gone.git", pushed["urls"]["web"])
    monkeypatch.chdir(root)
    again = gr2("checkout")
    assert again.exit_code == 0, again.output
    assert git(root / "web", "rev-parse", "HEAD") == pushed["pins"]["web"]


def test_a_repository_that_is_no_workspace_is_said_to_be_none(here):
    out = gr2("clone", str(_bare(here, "plain")))
    assert out.exit_code == 4
    assert "it is no gr2 workspace" in out.stderr
    assert (here / "desk" / "plain" / "f").is_file()


def test_a_workspace_above_is_not_taken_for_the_clone(here, pushed, monkeypatch):
    assert gr2("clone", str(pushed["bare"]), "outer").exit_code == 0
    monkeypatch.chdir(here / "desk" / "outer")
    out = gr2("clone", str(_bare(here, "plain")))
    assert out.exit_code == 4
    assert "it is no gr2 workspace" in out.stderr


def test_a_clone_inside_a_lane_workspace_says_why_it_is_not_filled(here, pushed):
    if pushed["shape"] == "full":
        pytest.skip("a full-mode root is filled wherever it is")
    (here / "desk" / ".grip").mkdir()
    (here / "desk" / ".grip" / "workspace_spec.toml").write_text('workspace_name = "desk"\n')
    out = gr2("clone", str(pushed["bare"]))
    assert out.exit_code == 4
    assert "inside the workspace of another root" in out.stderr


def test_workspace_status_sees_the_workspace_that_clone_brought(here, pushed):
    root = here / "desk" / "mine"
    assert gr2("clone", str(pushed["bare"]), "mine").exit_code == 0
    out = gr2("workspace", "status", str(root))
    assert out.exit_code == 0, out.output
    assert "No workspace detected" not in out.stdout
    assert "`gr2 status` shows its members" in out.stdout


def test_workspace_status_still_says_when_there_is_none(here):
    assert "No workspace detected" in gr2("workspace", "status", str(here / "desk")).stdout
    _bare(here, "plain")
    assert "No workspace detected" in gr2("workspace", "status", str(here / "seed-plain")).stdout


def test_a_folder_that_holds_something_is_left_as_it_is(here):
    (here / "desk" / "team").mkdir()
    (here / "desk" / "team" / "mine.txt").write_text("keep\n")
    out = gr2("clone", str(here / "team.git"))
    assert out.exit_code == 4
    assert "not an empty folder" in out.stderr
    assert [p.name for p in (here / "desk" / "team").iterdir()] == ["mine.txt"]


def test_an_address_that_does_not_exist_leaves_nothing(here):
    out = gr2("clone", str(here / "none.git"))
    assert out.exit_code == 5
    assert "the root could not be cloned" in out.stderr
    assert list((here / "desk").iterdir()) == []


@pytest.mark.parametrize("address, code", [
    ("https://user:hunter2@example.invalid/team.git", 4), ("-uevil", 2), ("", 2), ("/", 2)])
def test_an_address_that_cannot_be_used_is_refused_before_git_runs(here, monkeypatch, address, code):
    from gr2.python_cli import gitops

    monkeypatch.setattr(gitops, "clone", lambda *a, **k: pytest.fail("git clone ran"))
    out = gr2("clone", "--", address)
    assert out.exit_code == code, out.output
    assert "hunter2" not in out.output
