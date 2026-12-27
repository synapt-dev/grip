"""`repo status` on a native root reads its shared rows from the members grip.toml names at HEAD.

A gr1 workspace moved to gr2 keeps the spec the migration wrote (.grip/workspace_spec.toml). That spec can name a
repository the root never took: `store init --member ...` declared only the checkouts that were there. Status read the
old list, so every such repository printed a `shared ... clone_missing` row, and a member the root commit has but the
spec does not had no row at all.

On a native root (grip.toml beside a root .git) with a root commit and no --spec, the shared rows are now the members
of grip.toml at HEAD, each at its path. Unit rows still come from the spec, unchanged. A workspace with only a spec,
`--spec FILE`, and a root before its first commit read the spec exactly as before. A grip.toml at HEAD that cannot be
read is said in one sentence on stderr, and the rows come from the spec.

Premium boundary: OSS (grip). Local workspace status over git; no identity, org, or entitlement semantics.
"""
from __future__ import annotations

import json
import os
import subprocess
from pathlib import Path

import pytest

from gr2.prototypes import repo_maintenance_prototype as repo_proto
from gr2.python_cli.app import app
from tests.conftest import make_cli_runner

ENV = {"GIT_AUTHOR_NAME": "fx", "GIT_AUTHOR_EMAIL": "fx@example.invalid", "GIT_COMMITTER_NAME": "fx",
       "GIT_COMMITTER_EMAIL": "fx@example.invalid", "GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_NOSYSTEM": "1",
       "GIT_TERMINAL_PROMPT": "0"}

HOOKS_TOML = '[[lifecycle.on_enter]]\nname = "marker"\ncommand = "touch {repo_root}/marker"\nwhen = "always"\n'

# The spec a migration left: alpha, and gamma, which was never cloned. beta and reference/gone are not in it.
SPEC = """workspace_name = "ws"

[[repos]]
name = "alpha"
path = "alpha"
url = "https://example.invalid/alpha.git"

[[repos]]
name = "gamma"
path = "gamma"
url = "https://example.invalid/gamma.git"

[[units]]
name = "u1"
path = "agents/u1"
repos = ["alpha", "gamma"]
"""


@pytest.fixture(autouse=True)
def _env(monkeypatch):
    for key, value in ENV.items():
        monkeypatch.setenv(key, value)


def git(repo: Path, *args: str) -> str:
    return subprocess.run(["git", "-C", str(repo), *args], check=True, capture_output=True, text=True).stdout.strip()


def cli(*args: str):
    return make_cli_runner().invoke(app, list(args))


def _remote(tmp_path: Path, name: str, files: dict[str, str]) -> Path:
    src = tmp_path / "src" / name
    src.mkdir(parents=True)
    git(src, "init", "-q", "-b", "main")
    for rel, text in files.items():
        (src / rel).parent.mkdir(parents=True, exist_ok=True)
        (src / rel).write_text(text)
    git(src, "add", "-A")
    git(src, "commit", "-q", "--allow-empty", "-m", "init")
    bare = tmp_path / f"{name}.git"
    subprocess.run(["git", "clone", "-q", "--bare", str(src), str(bare)], check=True, capture_output=True)
    return bare


def _checkouts(tmp_path: Path) -> Path:
    """A workspace root holding alpha, beta (with a hooks table) and reference/gone, and the migration's spec."""
    root = tmp_path / "ws"
    (root / ".grip").mkdir(parents=True)
    (root / ".grip" / "workspace_spec.toml").write_text(SPEC)
    for name, path, files in (("alpha", "alpha", {}), ("beta", "beta", {".gr2/hooks.toml": HOOKS_TOML}),
                              ("gone", "reference/gone", {})):
        bare = _remote(tmp_path, name, files)
        subprocess.run(["git", "clone", "-q", str(bare), str(root / path)], check=True, capture_output=True)
    return root


def _native(tmp_path: Path, monkeypatch, *, commit: bool = True) -> Path:
    root = _checkouts(tmp_path)
    monkeypatch.chdir(root)
    done = cli("store", "init", str(root), "--member", "alpha", "--member", "beta", "--member", "reference/gone")
    assert done.exit_code == 0, done.output
    if commit:
        done = cli("store", "commit", "-C", str(root), "-m", "first")
        assert done.exit_code == 0, done.output
    return root


@pytest.fixture
def native(tmp_path, monkeypatch) -> Path:
    return _native(tmp_path, monkeypatch)


def rows(root: Path, *extra: str) -> list[dict]:
    done = cli("repo", "status", str(root), "--json", *extra)
    assert done.exit_code == 0, done.output
    return json.loads(done.stdout)


def keys(items: list[dict]) -> list[tuple[str, str, str, str]]:
    return [(item["scope"], item["target"], item["repo"], item["path"]) for item in items]


def spec_keys(root: Path, spec: Path) -> list[tuple[str, str, str, str]]:
    """The rows the spec alone derives: what status printed before this change."""
    return [(t.scope, t.target_name, t.repo_name, str(t.path))
            for t in repo_proto.derive_targets(root, repo_proto.read_workspace_spec(spec))]


def shared(items: list[dict]) -> dict[str, dict]:
    return {item["repo"]: item for item in items if item["scope"] == "shared"}


def test_r1_a_repository_only_the_spec_names_has_no_shared_row(native):
    assert "gamma" not in shared(rows(native))


def test_r2_a_member_only_the_root_commit_names_has_a_shared_row(native):
    beta = shared(rows(native))["beta"]
    assert beta["action"] != "clone_missing", beta
    assert beta["path"] == str(native / "beta")


def test_r3_a_member_is_found_at_its_path_not_its_name(native):
    gone = shared(rows(native))["reference-gone"]
    assert gone["path"] == str(native / "reference" / "gone")
    assert gone["action"] != "clone_missing", gone


def test_r4_unit_rows_are_byte_for_byte_what_the_spec_gives(native):
    spec = native / ".grip" / "workspace_spec.toml"
    now = [item for item in rows(native) if item["scope"] == "unit"]
    before = [item for item in rows(native, "--spec", str(spec)) if item["scope"] == "unit"]
    assert json.dumps(now) == json.dumps(before)
    assert keys(now) == [key for key in spec_keys(native, spec) if key[0] == "unit"]
    table = cli("repo", "status", str(native)).stdout.splitlines()
    table_spec = cli("repo", "status", str(native), "--spec", str(spec)).stdout.splitlines()
    assert [line for line in table if line.startswith("unit\t")] == \
        [line for line in table_spec if line.startswith("unit\t")] != []


def test_r5_a_workspace_with_only_a_spec_reads_the_spec(tmp_path, monkeypatch):
    root = _checkouts(tmp_path)
    monkeypatch.chdir(root)
    assert keys(rows(root)) == spec_keys(root, root / ".grip" / "workspace_spec.toml")


def test_r6_spec_file_given_reads_that_file(native, tmp_path):
    other = tmp_path / "other.toml"
    other.write_text(SPEC + '\n[[repos]]\nname = "delta"\npath = "delta"\nurl = "https://example.invalid/delta.git"\n')
    got = rows(native, "--spec", str(other))
    assert keys(got) == spec_keys(native, other)
    assert {"gamma", "delta"} <= set(shared(got))


def test_r7_before_the_first_root_commit_reads_the_spec(tmp_path, monkeypatch):
    root = _native(tmp_path, monkeypatch, commit=False)
    assert keys(rows(root)) == spec_keys(root, root / ".grip" / "workspace_spec.toml")


def test_r8_an_uncommitted_edit_of_grip_toml_does_not_change_the_rows(native):
    before = keys(rows(native))
    doc = (native / "grip.toml").read_text()
    head, *blocks = doc.split("[[members]]")
    kept = [block for block in blocks if 'name = "beta"' not in block]
    assert len(kept) == len(blocks) - 1
    (native / "grip.toml").write_text("[[members]]".join([head, *kept]))
    assert keys(rows(native)) == before


def test_r9_json_and_table_carry_the_same_rows(native):
    table = cli("repo", "status", str(native)).stdout.splitlines()
    from_table = [tuple(line.split("\t")[:4]) for line in table[1:] if line.split("\t")[0] in {"shared", "unit"}]
    from_json = [(item["scope"], item["target"], item["repo"], item["action"]) for item in rows(native)]
    assert from_table == from_json


def test_r10_a_hooks_line_for_a_member_only_the_root_commit_names(native):
    done = cli("repo", "status", str(native))
    assert done.exit_code == 0, done.output
    assert "hooks unbound beta" in done.stdout


def test_r11_gr2_status_and_repo_status_print_the_same(native, monkeypatch):
    monkeypatch.chdir(native)
    status = cli("status")
    repo = cli("repo", "status", str(native))
    assert status.exit_code == repo.exit_code == 0, status.output
    assert status.stdout == repo.stdout
    assert "\tbeta\t" in status.stdout and "\tgamma\t" not in status.stdout.split("\nunit")[0]


def test_r12_a_grip_toml_at_head_that_cannot_be_read_is_said(native):
    (native / "grip.toml").write_text("this is [[[ not toml\n")
    git(native, "add", "grip.toml")
    git(native, "commit", "-q", "--no-verify", "-m", "broken")
    done = cli("repo", "status", str(native), "--json")
    assert done.exit_code == 0, done.output
    assert "cannot read grip.toml at HEAD" in done.stderr
    assert len(done.stderr.strip().splitlines()) == 1
    spec = native / ".grip" / "workspace_spec.toml"
    assert keys(json.loads(done.stdout)) == spec_keys(native, spec)
