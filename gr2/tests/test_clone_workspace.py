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
    out = gr2("push") if request.param == "full" else gr2("store", "push")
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


def _member_lines() -> dict[str, str]:
    out = gr2("status")
    assert out.exit_code == 0, out.output
    return {ln.split()[0]: ln for ln in out.stdout.splitlines() if ln.split()[0] in MEMBERS}


def test_status_has_a_line_for_every_member_in_either_kind_of_root(here, pushed, monkeypatch):
    root, pins = here / "desk" / "mine", pushed["pins"]
    assert gr2("clone", str(pushed["bare"]), "mine").exit_code == 0
    monkeypatch.chdir(root)
    branch = {m: git(root / m, "branch", "--show-current") or "-" for m in MEMBERS}
    line = "{0} {1} branch={2} head={3} pin={3} ahead=0 behind={4} dirty=0{5}"
    assert _member_lines() == {
        "api": line.format("api", "stale", branch["api"], pins["api"][:7], 1, "  (the upstream has moved past the pin)"),
        "web": line.format("web", "upstream", branch["web"], pins["web"][:7], 0, "")}


def test_status_names_a_checkout_that_has_moved_off_its_pin(here, pushed, monkeypatch):
    root, pins = here / "desk" / "mine", pushed["pins"]
    assert gr2("clone", str(pushed["bare"]), "mine").exit_code == 0
    monkeypatch.chdir(root)
    api = _member_lines()["api"]
    git(root / "web", "commit", "-q", "--allow-empty", "-m", "own")
    (root / "web" / "new.txt").write_text("new\n")
    lines = _member_lines()
    assert lines["api"] == api
    assert lines["web"].startswith("web unpinned ") and f"pin={pins['web'][:7]} ahead=1 behind=0 dirty=1" in lines["web"]
    assert lines["web"].endswith("(the checkout has moved off the pin)")


def test_status_says_when_the_upstream_has_moved_past_the_pin(here, pushed, monkeypatch):
    root = here / "desk" / "mine"
    assert gr2("clone", str(pushed["bare"]), "mine").exit_code == 0
    other = here / "other-desk"
    git(here, "clone", "-q", str(pushed["urls"]["web"]), str(other))
    git(other, "commit", "-q", "--allow-empty", "-m", "moved on")
    git(other, "push", "-q", "origin", "HEAD")
    monkeypatch.chdir(root)
    web = _member_lines()["web"]
    assert web.startswith("web stale ") and "ahead=0 behind=1 dirty=0" in web
    assert web.endswith("(the upstream has moved past the pin)")


def test_status_of_a_full_mode_root_says_when_no_upstream_has_the_pin(here, pushed, monkeypatch):
    if pushed["shape"] != "full":
        pytest.skip("a store root says it in its own words")
    root = here / "desk" / "mine"
    assert gr2("clone", str(pushed["bare"]), "mine").exit_code == 0
    empty = here / "empty.git"
    git(here, "init", "-q", "--bare", "-b", "main", str(empty))
    seed = here / "seed-other"
    git(here, "init", "-q", "-b", "main", str(seed))
    git(seed, "commit", "-q", "--allow-empty", "-m", "another history")
    git(seed, "push", "-q", str(empty), "main")
    git(root / "web", "remote", "set-url", "origin", str(empty))
    monkeypatch.chdir(root)
    web = _member_lines()["web"]
    assert web.startswith("web missing ") and web.endswith("(the upstream branch does not contain the pin)")


def test_status_of_a_full_mode_root_says_when_a_remote_cannot_be_read(here, pushed, monkeypatch):
    if pushed["shape"] != "full":
        pytest.skip("a store root says it in its own words")
    root = here / "desk" / "mine"
    assert gr2("clone", str(pushed["bare"]), "mine").exit_code == 0
    shutil.move(pushed["urls"]["web"], here / "gone.git")
    monkeypatch.chdir(root)
    lines = _member_lines()
    assert lines["api"].startswith("api stale ")
    assert lines["web"].startswith("web cannot-measure ") and "ahead=? behind=? dirty=0" in lines["web"]
    assert lines["web"].endswith("(its remote could not be read)")


def test_status_moves_nothing_in_a_member(here, pushed, monkeypatch):
    """The remote has moved on: status says so, and the member's refs and FETCH_HEAD are what they were."""
    root = here / "desk" / "mine"
    assert gr2("clone", str(pushed["bare"]), "mine").exit_code == 0
    other = here / "other-desk"
    git(here, "clone", "-q", str(pushed["urls"]["web"]), str(other))
    git(other, "commit", "-q", "--allow-empty", "-m", "moved on")
    git(other, "tag", "later")
    git(other, "push", "-q", "origin", "HEAD", "later")
    web = root / "web"
    fetch_head = Path(git(web, "rev-parse", "--absolute-git-dir")) / "FETCH_HEAD"
    refs, before = git(web, "for-each-ref"), fetch_head.read_bytes() if fetch_head.exists() else None
    assert "refs/remotes/origin/" in refs  # control: there is a ref a plain fetch would move
    monkeypatch.chdir(root)
    assert "behind=1" in _member_lines()["web"]  # control: the move was seen
    assert git(web, "for-each-ref") == refs
    assert (fetch_head.read_bytes() if fetch_head.exists() else None) == before
    git(web, "fetch", "-q", "origin")
    assert git(web, "for-each-ref") != refs  # control: a plain fetch does move them


def test_status_says_when_the_upstream_branch_is_gone(here, pushed, monkeypatch):
    root = here / "desk" / "mine"
    assert gr2("clone", str(pushed["bare"]), "mine").exit_code == 0
    git(Path(pushed["urls"]["web"]), "branch", "-m", "main", "renamed")
    monkeypatch.chdir(root)
    out = gr2("status")
    assert out.exit_code == (0 if pushed["shape"] == "full" else 5), out.output
    lines = {ln.split()[0]: ln for ln in out.stdout.splitlines()}
    assert lines["web"].startswith("web cannot-measure ")
    if pushed["shape"] == "full":
        assert lines["web"].endswith("(its upstream branch is not on the remote)")
    assert lines["api"].startswith("api stale ")


def test_status_of_a_full_mode_root_names_a_member_that_is_not_here(here, pushed, monkeypatch):
    if pushed["shape"] != "full":
        pytest.skip("a store root lists its members already")
    git(here, "clone", "-q", str(pushed["bare"]), str(here / "desk" / "bare-root"))
    monkeypatch.chdir(here / "desk" / "bare-root")
    out = gr2("status")
    assert out.exit_code == 4 and "gr2 checkout (or gr2 pull)" in out.stderr, out.stderr  # a plain clone has main only
    git(Path.cwd(), "fetch", "-q", "origin", "refs/dev.synapt.grip/*:refs/dev.synapt.grip/*")
    assert _member_lines() == {
        m: f"{m} cannot-measure branch=- head=- pin={pushed['pins'][m][:7]} ahead=? behind=? dirty=?"
           "  (not checked out here; gr2 checkout brings it)" for m in MEMBERS}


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
    ("https://user:hunter2@example.invalid/team.git", 4), ("-uevil", 2), ("-uevil/team.git", 2), ("", 2), ("/", 2)])
def test_an_address_that_cannot_be_used_is_refused_before_git_runs(here, monkeypatch, address, code):
    from gr2.python_cli import gitops

    monkeypatch.setattr(gitops, "clone", lambda *a, **k: pytest.fail("git clone ran"))
    out = gr2("clone", "--", address)
    assert out.exit_code == code, out.output
    assert "hunter2" not in out.output
