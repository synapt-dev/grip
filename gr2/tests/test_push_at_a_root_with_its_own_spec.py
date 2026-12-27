"""`gr2 push` at a native root that keeps its own .grip/workspace_spec.toml and whose branch has a shadow.

The root verbs take any spec at or above a store root as a lane's workspace and run their one-repository form there,
so `gr2 push` at such a root pushed the branch alone and left the shadow name `gr2 store push` sends behind. Now it
refuses there, at exit 4, sends nothing, and prints the `gr2 store push` call as it must be typed from that folder.
Without a shadow, below a spec, and in a member or unit checkout, it runs as before. The older refusal at a store root
without a spec prints its call the same way.

Premium boundary: OSS (grip). Local workspace verbs over git; no identity, org, or entitlement semantics.
"""
from __future__ import annotations

import os
import re
import shlex
import subprocess
from pathlib import Path

import pytest

from gr2.python_cli import grip_cli, root_verbs
from gr2.python_cli.app import app
from tests.conftest import make_cli_runner

ENV = {"GIT_AUTHOR_NAME": "fx", "GIT_AUTHOR_EMAIL": "fx@example.invalid", "GIT_COMMITTER_NAME": "fx",
       "GIT_COMMITTER_EMAIL": "fx@example.invalid", "GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_NOSYSTEM": "1",
       "GIT_TERMINAL_PROMPT": "0"}

SPEC = """workspace_name = "ws"

[[repos]]
name = "alpha"
path = "alpha"
url = "https://example.invalid/alpha.git"
"""

SHADOW = "refs/dev.synapt.grip/__branches__/trunk/SHADOW"


@pytest.fixture(autouse=True)
def _env(monkeypatch):
    for key, value in ENV.items():
        monkeypatch.setenv(key, value)


def git(repo: Path, *args: str) -> str:
    return subprocess.run(["git", "-C", str(repo), *args], check=True, capture_output=True, text=True).stdout.strip()


def run(monkeypatch, cwd: Path, *args: str):
    monkeypatch.chdir(cwd)
    result = make_cli_runner().invoke(app, list(args))
    return result.exit_code, result.stdout, result.stderr


def _alpha(base: Path) -> Path:
    bare = base / "alpha.git"
    if not bare.exists():
        src = base / "src" / "alpha"
        src.mkdir(parents=True)
        git(src, "init", "-q", "-b", "trunk")
        git(src, "commit", "-q", "--allow-empty", "-m", "init")
        subprocess.run(["git", "clone", "-q", "--bare", str(src), str(bare)], check=True, capture_output=True)
    return bare


def _root(monkeypatch, base: Path, root: Path, *, spec: bool) -> Path:
    """A native root at `root` with member alpha, its own spec when `spec`, one store commit on trunk (so the branch
    has a shadow), and an empty bare remote origin of its own."""
    alpha = _alpha(base)
    (root / ".grip").mkdir(parents=True)
    if spec:
        (root / ".grip" / "workspace_spec.toml").write_text(SPEC)
    subprocess.run(["git", "clone", "-q", str(alpha), str(root / "alpha")], check=True, capture_output=True)
    code, out, err = run(monkeypatch, root, "store", "init", str(root), "--member", "alpha")
    assert code == 0, out + err
    git(root, "checkout", "-q", "-b", "trunk")
    code, out, err = run(monkeypatch, root, "store", "commit", "-C", str(root), "-m", "first")
    assert code == 0, out + err
    assert grip_cli._shadow_value(root)
    origin = root.parent / f"{root.name}-root.git"
    git(root.parent, "init", "-q", "--bare", str(origin))
    git(root, "remote", "add", "origin", str(origin))
    (root / "notes").mkdir()
    return origin


def _refs(bare: Path) -> list[str]:
    return sorted(line for line in git(bare, "for-each-ref", "--format=%(refname)").splitlines() if line)


@pytest.mark.parametrize("where", ["", "notes"])
def test_push_at_a_root_with_its_own_spec_and_a_shadow_sends_nothing_and_names_store_push(tmp_path, monkeypatch,
                                                                                          where):
    origin = _root(monkeypatch, tmp_path, tmp_path / "R", spec=True)
    before = _refs(origin)
    code, out, err = run(monkeypatch, tmp_path / "R" / where, "push")
    assert (code, out) == (4, ""), err
    assert "`gr2 store push" in err and len(err.strip().splitlines()) == 1 and "Traceback" not in err
    assert _refs(origin) == before == []


@pytest.mark.parametrize("where", ["", "notes"])
def test_the_command_that_refusal_prints_works_typed_where_it_was_printed(tmp_path, monkeypatch, where):
    r = tmp_path / "my root"
    origin = _root(monkeypatch, tmp_path, r, spec=True)
    code, _, err = run(monkeypatch, r / where, "push")
    assert code == 4 and "sends both to origin" in err, err
    printed = shlex.split(re.search(r"`(gr2 store push[^`]*)`", err).group(1))
    code, out, err = run(monkeypatch, r / where, *printed[1:])
    assert code == 0, out + err
    assert {"refs/heads/trunk", SHADOW} <= set(_refs(origin))


def test_push_to_another_remote_there_says_store_push_sends_to_origin_alone(tmp_path, monkeypatch):
    r = tmp_path / "R"
    origin = _root(monkeypatch, tmp_path, r, spec=True)
    fork = tmp_path / "fork.git"
    git(tmp_path, "init", "-q", "--bare", str(fork))
    git(r, "remote", "add", "fork", str(fork))
    code, out, err = run(monkeypatch, r, "push", "--remote", "fork")
    assert (code, out) == (4, ""), err
    assert "no gr2 verb sends both to fork: `gr2 store push` sends them to origin alone" in err
    assert "run `gr2 store push" not in err
    assert _refs(origin) == _refs(fork) == []


@pytest.mark.parametrize("spec", [True, False])
def test_a_typed_address_with_a_login_is_shown_without_it(tmp_path, monkeypatch, spec):
    _root(monkeypatch, tmp_path, tmp_path / "R", spec=spec)
    typed = "https://" + "fx:made-up" + "@example.invalid/r.git"
    code, out, err = run(monkeypatch, tmp_path / "R", "push", "--remote", typed)
    assert code == 4 and "example.invalid/r.git" in err and "made-up" not in out + err, out + err


def test_the_older_refusal_at_a_root_without_a_spec_prints_a_command_that_works_below_it(tmp_path, monkeypatch):
    r = tmp_path / "my root"
    origin = _root(monkeypatch, tmp_path, r, spec=False)
    code, _, err = run(monkeypatch, r / "notes", "push", "--remote", "fork")
    assert code == 4 and err.strip().endswith("pushes this store to origin alone, not to fork"), err
    code, _, err = run(monkeypatch, r / "notes", "push")
    assert code == 4 and _refs(origin) == [], err
    printed = shlex.split(re.search(r"; (gr2 store push.*) pushes this store$", err.strip()).group(1))
    code, out, err = run(monkeypatch, r / "notes", *printed[1:])
    assert code == 0, out + err
    assert {"refs/heads/trunk", SHADOW} <= set(_refs(origin))


def test_push_at_a_root_with_its_own_spec_and_no_shadow_runs_the_one_repo_form(tmp_path, monkeypatch):
    r = tmp_path / "R"
    origin = _root(monkeypatch, tmp_path, r, spec=True)
    git(r, "update-ref", "-d", SHADOW)
    code, out, err = run(monkeypatch, r, "push")
    assert code == 0 and out.startswith("Pushed trunk to origin at ") and "(remote ref verified)" in out, out + err
    assert _refs(origin) == ["refs/heads/trunk"]


def _assert_one_repo_push(monkeypatch, checkout: Path, origin: Path) -> None:
    code, out, err = run(monkeypatch, checkout, "push")
    assert code == 0 and "(remote ref verified)" in out, out + err
    assert SHADOW not in _refs(origin)


def test_push_in_a_member_and_a_unit_checkout_of_that_root_runs_the_one_repo_form(tmp_path, monkeypatch):
    r = tmp_path / "R"
    _root(monkeypatch, tmp_path, r, spec=True)
    unit, unit_origin = r / "agents" / "u1" / "alpha", tmp_path / "unit.git"
    unit.parent.mkdir(parents=True)
    for args in (("--bare", str(tmp_path / "alpha.git"), str(unit_origin)), (str(unit_origin), str(unit))):
        subprocess.run(["git", "clone", "-q", *args], check=True, capture_output=True)
    for checkout, origin in ((r / "alpha", tmp_path / "alpha.git"), (unit, unit_origin)):
        git(checkout, "commit", "-q", "--allow-empty", "-m", f"one repo in {checkout.parent.name}")
        _assert_one_repo_push(monkeypatch, checkout, origin)
        assert _refs(origin) == ["refs/heads/trunk"]
        assert git(origin, "rev-parse", "trunk") == git(checkout, "rev-parse", "HEAD")


def test_push_in_a_lane_root_below_a_spec_runs_the_one_repo_form(tmp_path, monkeypatch):
    w = tmp_path / "W"
    (w / ".grip").mkdir(parents=True)
    (w / ".grip" / "workspace_spec.toml").write_text(SPEC)
    lane = w / "lanes" / "L"
    origin = _root(monkeypatch, tmp_path, lane, spec=False)
    _assert_one_repo_push(monkeypatch, lane, origin)
    assert _refs(origin) == ["refs/heads/trunk"]


def test_store_push_at_that_root_sends_the_branch_and_its_shadow(tmp_path, monkeypatch):
    r = tmp_path / "R"
    origin = _root(monkeypatch, tmp_path, r, spec=True)
    code, out, err = run(monkeypatch, r, "store", "push")
    assert code == 0, out + err
    assert {"refs/heads/trunk", SHADOW} <= set(_refs(origin))
    assert git(origin, "rev-parse", SHADOW) == git(r, "rev-parse", SHADOW)


def test_push_at_that_root_with_an_unreadable_grip_toml_says_one_sentence_and_sends_nothing(tmp_path, monkeypatch):
    r = tmp_path / "R"
    origin = _root(monkeypatch, tmp_path, r, spec=True)
    (r / "grip.toml").write_text("this is [ not toml\n")
    code, out, err = run(monkeypatch, r, "push")
    assert code == 4 and "Traceback" not in out + err and len(err.strip().splitlines()) == 1, out + err
    assert _refs(origin) == []


def test_a_lanes_workspace_gr2_makes_has_no_shadow_so_push_there_is_not_refused(tmp_path):
    from tests.test_lane_create_fork_base_cli import _workspace

    ws, _ = _workspace(tmp_path, ["app"])
    assert (ws / ".grip" / "workspace_spec.toml").is_file() and root_verbs._is_store_root(ws)
    assert grip_cli._shadow_value(ws) == ""
    assert root_verbs.shadow_left_behind(ws) is None
