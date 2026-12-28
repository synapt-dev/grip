"""`workspace status`, `sync status`, `sync run`, `plan` and `apply` on a moved root list the members grip.toml names at HEAD.

A gr1 workspace moved to gr2 keeps the spec the migration wrote (.grip/workspace_spec.toml), which can name a
repository the root never took. `repo status` already reads grip.toml at HEAD for its shared rows; these verbs read
the spec, so `workspace status` counted and declared the old list, and `sync run` cloned the repository the root never
took into the root. All of them now take their shared repositories from the same rule `repo status` uses. A workspace
with only a spec, and a root before its first commit, read the spec exactly as before.

Premium boundary: OSS (grip). Local workspace status and sync over git; no identity, org, or entitlement semantics.
"""
from __future__ import annotations

import json
import shutil
import subprocess
from pathlib import Path

import pytest

from tests.test_repo_status_native_members import _env, _checkouts, _remote, cli, git  # noqa: F401  (_env: autouse)


def _moved(tmp_path: Path, monkeypatch, *, init: bool = True, commit: bool = True) -> Path:
    """alpha, beta and reference/gone taken by the root; the spec names alpha and gamma (a local remote, never taken)."""
    gamma = _remote(tmp_path, "gamma", {})
    root = _checkouts(tmp_path)
    spec = root / ".grip" / "workspace_spec.toml"
    spec.write_text(spec.read_text().replace("https://example.invalid/gamma.git", gamma.as_uri()))
    monkeypatch.chdir(root)
    if init:
        done = cli("store", "init", str(root), "--member", "alpha", "--member", "beta", "--member", "reference/gone")
        assert done.exit_code == 0, done.output
    if commit:
        done = cli("store", "commit", "-C", str(root), "-m", "first")
        assert done.exit_code == 0, done.output
    return root


@pytest.fixture
def moved(tmp_path, monkeypatch) -> Path:
    return _moved(tmp_path, monkeypatch)


def workspace_status(root: Path) -> dict:
    done = cli("workspace", "status", str(root), "--json")
    assert done.exit_code == 0, done.output
    assert "grip.toml" not in done.stderr
    return json.loads(done.stdout)


def sync_ops(root: Path) -> list[tuple[str, str, str]]:
    done = cli("sync", "status", str(root), "--json")
    assert done.exit_code == 0, done.output
    assert "grip.toml" not in done.stderr
    return [(op["kind"], op["subject"], op["target_path"]) for op in json.loads(done.stdout)["operations"]]


def test_w1_workspace_status_counts_and_declares_the_root_members(moved):
    status = workspace_status(moved)
    assert status["gr2_repo_count"] == 3
    assert [item["name"] for item in status["declared"]] == ["alpha", "beta", "reference-gone"]


def test_w2_workspace_status_text_counts_the_root_members(moved):
    done = cli("workspace", "status", str(moved))
    assert done.exit_code == 0, done.output
    assert "gr2 = true (repos: 3, units: 1)" in done.stdout


def test_s1_sync_status_plans_the_root_members_and_not_the_one_never_taken(moved):
    subjects = {subject for _, subject, _ in sync_ops(moved)}
    assert subjects == {"alpha", "beta", "reference-gone"}


def test_s2_sync_run_does_not_clone_the_one_never_taken(moved):
    done = cli("sync", "run", str(moved))
    assert done.exit_code == 0, done.output
    assert not (moved / "gamma").exists()
    assert not (moved / ".grip" / "cache" / "repos" / "gamma.git").exists()
    assert "?? gamma/" not in git(moved, "status", "--porcelain")


def test_s3_a_member_under_a_folder_is_planned_at_its_path(moved):
    targets = {target for kind, subject, target in sync_ops(moved) if subject == "reference-gone"
               and kind == "fetch_shared_repo"}
    assert targets == {str(moved / "reference" / "gone")}


def test_s4_a_member_added_but_not_committed_is_named_by_none_of_the_verbs(moved, tmp_path):
    delta = _remote(tmp_path, "delta", {})
    done = cli("store", "add", f"delta={delta.as_uri()}")
    assert done.exit_code == 0, done.output
    members = ["alpha", "beta", "reference-gone"]
    assert [item["name"] for item in workspace_status(moved)["declared"]] == members
    done = cli("repo", "status", str(moved), "--json")
    assert done.exit_code == 0, done.output
    assert [item["repo"] for item in json.loads(done.stdout) if item["scope"] == "shared"] == members
    assert {subject for _, subject, _ in sync_ops(moved)} == set(members)


def test_n1_a_workspace_with_only_a_spec_reads_the_spec(tmp_path, monkeypatch):
    root = _moved(tmp_path, monkeypatch, init=False, commit=False)
    assert workspace_status(root)["gr2_repo_count"] == 2
    assert ("clone_shared_repo", "gamma", str(root / "gamma")) in sync_ops(root)


def test_n2_before_the_first_root_commit_reads_the_spec(tmp_path, monkeypatch):
    root = _moved(tmp_path, monkeypatch, commit=False)
    assert workspace_status(root)["gr2_repo_count"] == 2
    assert ("clone_shared_repo", "gamma", str(root / "gamma")) in sync_ops(root)


@pytest.mark.parametrize("argv,verb", [
    (("workspace", "status", "--json"), "workspace status"),
    (("sync", "status", "--json"), "sync"),
    (("sync", "run"), "sync"),
])
def test_n3_a_grip_toml_at_head_that_cannot_be_read_is_said_once_and_the_spec_is_read(moved, argv, verb):
    (moved / "grip.toml").write_text("this is [[[ not toml\n")
    git(moved, "add", "grip.toml")
    git(moved, "commit", "-q", "--no-verify", "-m", "broken")
    done = cli(*argv[:2], str(moved), *argv[2:])
    said = [line for line in done.stderr.splitlines() if "cannot read grip.toml at HEAD" in line]
    assert len(said) == 1, done.stderr
    assert said[0].startswith(f"gr2 {verb}: "), said
    if argv[:2] == ("sync", "status"):
        assert done.exit_code == 0, done.output
        assert "gamma" in {op["subject"] for op in json.loads(done.stdout)["operations"]}


def plan_ops(root: Path) -> list[tuple[str, str, str]]:
    done = cli("plan", str(root), "--json")
    assert done.exit_code == 0, done.output
    assert "grip.toml" not in done.stderr
    return [(op["kind"], op["subject"], op["target_path"]) for op in json.loads(done.stdout)]


def test_p1_plan_names_no_clone_of_the_one_never_taken(moved):
    assert {subject for kind, subject, _ in plan_ops(moved) if kind == "seed_repo_cache"} == {"alpha", "beta", "reference-gone"}
    assert not [op for op in plan_ops(moved) if op[1] == "gamma"]


def test_p2_apply_clones_none_and_says_what_it_did(moved):
    done = cli("apply", str(moved), "--yes", "--json")
    assert done.exit_code == 0, done.output
    applied = json.loads(done.stdout)["applied"]
    assert not [line for line in applied if "'gamma'" in line], applied
    assert {line.split("'")[1] for line in applied if line.startswith("seeded repo cache")} == \
        {"alpha", "beta", "reference-gone"}
    assert not (moved / "gamma").exists()
    assert not (moved / ".grip" / "cache" / "repos" / "gamma.git").exists()


def test_p3_a_member_only_the_root_names_is_planned_at_its_path(moved):
    shutil.rmtree(moved / "reference" / "gone")
    assert ("clone_repo", "reference-gone", str(moved / "reference" / "gone")) in plan_ops(moved)


@pytest.mark.parametrize("argv,verb", [(("plan", "{root}", "--json"), "plan"), (("apply", "{root}", "--yes"), "apply"),
                                       (("workspace", "materialize", "{root}", "--yes"), "workspace materialize")])
def test_p4_plan_and_apply_say_an_unreadable_grip_toml_once(moved, argv, verb):
    (moved / "grip.toml").write_text("this is [[[ not toml\n")
    git(moved, "add", "grip.toml")
    git(moved, "commit", "-q", "--no-verify", "-m", "broken")
    done = cli(*(arg.format(root=moved) for arg in argv))
    said = [line for line in done.stderr.splitlines() if "cannot read grip.toml at HEAD" in line]
    assert len(said) == 1, done.stderr
    assert said[0].startswith(f"gr2 {verb}: "), said
    if verb == "plan":
        assert done.exit_code == 0, done.output
        assert "gamma" in {op["subject"] for op in json.loads(done.stdout)}


@pytest.mark.parametrize("commit", [False, True])
def test_p5_a_spec_only_workspace_and_a_root_before_its_commit_plan_as_before(tmp_path, monkeypatch, commit):
    from gr2.python_cli import grip_cli

    root = _moved(tmp_path, monkeypatch, init=commit, commit=False)
    assert ("clone_repo", "gamma", str(root / "gamma")) in plan_ops(root)
    now = cli("plan", str(root), "--json")
    monkeypatch.setattr(grip_cli, "root_shared_repos", lambda *args: None)
    assert cli("plan", str(root), "--json").stdout == now.stdout


MATERIALIZE_HOOK = ('[[lifecycle.on_materialize]]\nname = "ran"\ncommand = "touch {repo_root}/ran"\n'
                    'when = "first_materialize"\n')


@pytest.mark.parametrize("name,ran", [("gamma", True), ("beta", False), ("alpha", True)])
def test_q_the_pending_pass_serves_the_markers_it_served_before(moved, tmp_path, name, ran):
    """gamma only the spec names, beta only the root, alpha both: which hooks run and which marker is left."""
    from gr2.python_cli.consent import member_key, pending_marker_path, write_consent, write_pending_marker

    spec = moved / ".grip" / "workspace_spec.toml"  # so an apply before this change reaches the pass too
    spec.write_text(spec.read_text().replace("https://example.invalid/alpha.git", (tmp_path / "alpha.git").as_uri()))
    if name == "gamma":
        subprocess.run(["git", "clone", "-q", str(tmp_path / "gamma.git"), str(moved / "gamma")], check=True)
    repo = moved / name
    (repo / ".gr2").mkdir(exist_ok=True)
    (repo / ".gr2" / "hooks.toml").write_text(MATERIALIZE_HOOK)
    key = member_key(moved, repo, name)
    write_consent(moved, key, repo)
    write_pending_marker(moved, key)
    done = cli("apply", str(moved), "--yes")
    assert done.exit_code == 0, done.output
    assert ((repo / "ran").exists(), pending_marker_path(moved, key).exists()) == (ran, not ran)
