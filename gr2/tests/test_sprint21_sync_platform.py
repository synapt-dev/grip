from __future__ import annotations

import fcntl
import json
import subprocess
import sys
import textwrap
from pathlib import Path
from types import SimpleNamespace

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from gr2.prototypes import lane_workspace_prototype as lane_proto
from gr2.python_cli import app as app_module
from gr2.python_cli.app import app
from gr2.python_cli.platform import (
    AdapterError,
    CreatePRRequest,
    MergeMethod,
    MergeReceipt,
    PRCheck,
    PRRef,
    PRStatus,
)
from gr2.python_cli.syncops import run_sync

from tests.conftest import make_cli_runner

runner = make_cli_runner()


def _merge_receipt(repo: str, number: int, method: MergeMethod) -> MergeReceipt:
    return MergeReceipt(
        requested=PRRef(repo=repo, number=number),
        observed=PRRef(
            repo=repo,
            number=number,
            url=f"https://example.test/{repo}/{number}",
        ),
        commit_sha=None,
        requested_method=method,
    )


def _git(cwd: Path, *args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["git", *args],
        cwd=cwd,
        capture_output=True,
        text=True,
        check=False,
    )


def _init_bare_remote(tmp_path: Path, name: str) -> tuple[Path, str]:
    source = tmp_path / f"{name}-src"
    source.mkdir(parents=True, exist_ok=True)
    assert _git(source, "init", "-b", "main").returncode == 0
    assert _git(source, "config", "user.name", "Atlas").returncode == 0
    assert _git(source, "config", "user.email", "atlas@example.com").returncode == 0
    (source / "README.md").write_text(f"# {name}\n")
    assert _git(source, "add", "README.md").returncode == 0
    assert _git(source, "commit", "-m", "initial").returncode == 0

    remote = tmp_path / f"{name}.git"
    assert subprocess.run(
        ["git", "clone", "--bare", str(source), str(remote)],
        capture_output=True,
        text=True,
        check=False,
    ).returncode == 0
    return remote, remote.as_uri()


def _init_bare_remote_with_projection_hook(tmp_path: Path, name: str) -> tuple[Path, str]:
    source = tmp_path / f"{name}-src"
    source.mkdir(parents=True, exist_ok=True)
    assert _git(source, "init", "-b", "main").returncode == 0
    assert _git(source, "config", "user.name", "Atlas").returncode == 0
    assert _git(source, "config", "user.email", "atlas@example.com").returncode == 0
    (source / "README.md").write_text(f"# {name}\n")
    (source / "shared").mkdir(parents=True, exist_ok=True)
    (source / "shared" / "CLAUDE.shared.md").write_text("shared claude\n")
    (source / ".gr2").mkdir(parents=True, exist_ok=True)
    (source / ".gr2" / "hooks.toml").write_text(
        textwrap.dedent(
            """
            [repo]
            name = "app"

            [[files.copy]]
            src = "shared/CLAUDE.shared.md"
            dest = "{repo_root}/CLAUDE.md"
            """
        ).strip()
        + "\n"
    )
    assert _git(source, "add", "README.md", "shared/CLAUDE.shared.md", ".gr2/hooks.toml").returncode == 0
    assert _git(source, "commit", "-m", "initial").returncode == 0

    remote = tmp_path / f"{name}.git"
    assert subprocess.run(
        ["git", "clone", "--bare", str(source), str(remote)],
        capture_output=True,
        text=True,
        check=False,
    ).returncode == 0
    return remote, remote.as_uri()


def _init_bare_remote_with_failing_on_enter_hook(tmp_path: Path, name: str) -> tuple[Path, str]:
    source = tmp_path / f"{name}-src"
    source.mkdir(parents=True, exist_ok=True)
    assert _git(source, "init", "-b", "main").returncode == 0
    assert _git(source, "config", "user.name", "Atlas").returncode == 0
    assert _git(source, "config", "user.email", "atlas@example.com").returncode == 0
    (source / "README.md").write_text(f"# {name}\n")
    (source / ".gr2").mkdir(parents=True, exist_ok=True)
    (source / ".gr2" / "hooks.toml").write_text(
        textwrap.dedent(
            """
            [repo]
            name = "app"

            [[lifecycle.on_enter]]
            name = "boom"
            command = "sh -c 'echo hook boom >&2; exit 7'"
            when = "always"
            on_failure = "block"
            """
        ).strip()
        + "\n"
    )
    assert _git(source, "add", "README.md", ".gr2/hooks.toml").returncode == 0
    assert _git(source, "commit", "-m", "initial").returncode == 0

    remote = tmp_path / f"{name}.git"
    assert subprocess.run(
        ["git", "clone", "--bare", str(source), str(remote)],
        capture_output=True,
        text=True,
        check=False,
    ).returncode == 0
    return remote, remote.as_uri()


def _write_workspace_spec(workspace_root: Path, repo_name: str, repo_url: str) -> None:
    spec_path = workspace_root / ".grip" / "workspace_spec.toml"
    spec_path.parent.mkdir(parents=True, exist_ok=True)
    spec_path.write_text(
        textwrap.dedent(
            f"""
            workspace_name = "{workspace_root.name}"

            [[repos]]
            name = "{repo_name}"
            path = "repos/{repo_name}"
            url = "{repo_url}"

            [[units]]
            name = "atlas"
            path = "agents/atlas/home"
            repos = ["{repo_name}"]
            """
        ).strip()
        + "\n"
    )


def _write_workspace_spec_multi(workspace_root: Path, repos: list[tuple[str, str]]) -> None:
    spec_path = workspace_root / ".grip" / "workspace_spec.toml"
    spec_path.parent.mkdir(parents=True, exist_ok=True)
    repo_blocks = []
    for repo_name, repo_url in repos:
        repo_blocks.append(
            textwrap.dedent(
                f"""
                [[repos]]
                name = "{repo_name}"
                path = "repos/{repo_name}"
                url = "{repo_url}"
                """
            ).strip()
        )
    joined_repo_blocks = "\n\n".join(repo_blocks)
    unit_repo_names = ", ".join(f'"{name}"' for name, _ in repos)
    spec_path.write_text(
        textwrap.dedent(
            f"""
            workspace_name = "{workspace_root.name}"

            {joined_repo_blocks}

            [[units]]
            name = "atlas"
            path = "agents/atlas/home"
            repos = [{unit_repo_names}]
            """
        ).strip()
        + "\n"
    )


def _read_outbox(workspace_root: Path) -> list[dict[str, object]]:
    outbox = workspace_root / ".grip" / "events" / "outbox.jsonl"
    rows: list[dict[str, object]] = []
    if not outbox.exists():
        return rows
    for line in outbox.read_text().splitlines():
        if not line.strip():
            continue
        rows.append(json.loads(line))
    return rows


def _stash_list(repo_root: Path) -> list[str]:
    proc = _git(repo_root, "stash", "list")
    assert proc.returncode == 0
    return [line for line in proc.stdout.splitlines() if line.strip()]


def test_merge_target_uses_source_identity_and_declared_local_path(
    tmp_path: Path,
) -> None:
    workspace_root = tmp_path / "workspace"
    repo_root = workspace_root / "shared" / "product-checkout"
    repo_root.mkdir(parents=True)
    assert _git(repo_root, "init", "-b", "main").returncode == 0
    spec_path = workspace_root / ".grip" / "workspace_spec.toml"
    spec_path.parent.mkdir(parents=True)
    spec_path.write_text(
        textwrap.dedent(
            """
            workspace_name = "alias-test"

            [[repos]]
            name = "product"
            path = "shared/product-checkout"
            url = "https://github.com/example/actual-repository.git"
            """
        ).strip()
        + "\n"
    )

    targets = app_module._merge_verification_targets(workspace_root)

    assert set(targets) == {"example/actual-repository"}
    target = targets["example/actual-repository"]
    assert target.repo_root == repo_root.resolve()
    assert target.remote == "https://github.com/example/actual-repository.git"


def test_missing_local_merge_dag_refuses_with_a_domain_error(tmp_path: Path) -> None:
    workspace_root = tmp_path / "workspace"
    spec_path = workspace_root / ".grip" / "workspace_spec.toml"
    spec_path.parent.mkdir(parents=True)
    spec_path.write_text(
        textwrap.dedent(
            """
            workspace_name = "missing-dag"

            [[repos]]
            name = "product"
            path = "repos/missing"
            url = "https://github.com/example/product.git"
            """
        ).strip()
        + "\n"
    )

    with pytest.raises(SystemExit, match="local merge-verification DAG is unavailable"):
        app_module._merge_verification_targets(workspace_root)


def test_sync_run_emits_contract_payloads_and_cache_events(tmp_path: Path) -> None:
    workspace_root = tmp_path / "workspace"
    workspace_root.mkdir()
    _, repo_url = _init_bare_remote(tmp_path, "app")
    _write_workspace_spec(workspace_root, "app", repo_url)

    result = run_sync(workspace_root)
    assert result.status == "success"

    outbox = _read_outbox(workspace_root)
    event_types = [str(row["type"]) for row in outbox]
    assert "sync.started" in event_types
    assert "sync.repo_updated" in event_types
    assert "sync.completed" in event_types
    assert "sync.cache_seeded" in event_types

    started = next(row for row in outbox if row["type"] == "sync.started")
    assert started["repos"] == ["app"]
    assert isinstance(started["strategy"], str)

    updated = next(row for row in outbox if row["type"] == "sync.repo_updated")
    assert updated["repo"] == "app"
    assert isinstance(updated["commits_pulled"], int)
    assert updated["commits_pulled"] >= 0

    completed = next(row for row in outbox if row["type"] == "sync.completed")
    assert completed["status"] == "success"
    assert completed["repos_updated"] == 1
    assert completed["repos_skipped"] == 0
    assert completed["repos_failed"] == 0
    assert isinstance(completed["duration_ms"], int)
    assert completed["duration_ms"] >= 0


def test_sync_core_events_match_hook_event_contract_field_names(tmp_path: Path) -> None:
    workspace_root = tmp_path / "workspace"
    workspace_root.mkdir()
    _, repo_url = _init_bare_remote(tmp_path, "app")
    _write_workspace_spec(workspace_root, "app", repo_url)

    result = run_sync(workspace_root)
    assert result.status == "success"

    outbox = _read_outbox(workspace_root)
    started = next(row for row in outbox if row["type"] == "sync.started")
    updated = next(row for row in outbox if row["type"] == "sync.repo_updated")
    completed = next(row for row in outbox if row["type"] == "sync.completed")

    started_expected = {
        "version",
        "event_id",
        "seq",
        "timestamp",
        "type",
        "workspace",
        "actor",
        "owner_unit",
        "repos",
        "strategy",
    }
    updated_expected = {
        "version",
        "event_id",
        "seq",
        "timestamp",
        "type",
        "workspace",
        "actor",
        "owner_unit",
        "repo",
        "old_sha",
        "new_sha",
        "strategy",
        "commits_pulled",
    }
    completed_expected = {
        "version",
        "event_id",
        "seq",
        "timestamp",
        "type",
        "workspace",
        "actor",
        "owner_unit",
        "status",
        "repos_updated",
        "repos_skipped",
        "repos_failed",
        "duration_ms",
    }

    assert set(started.keys()) == started_expected
    assert set(updated.keys()) == updated_expected
    assert set(completed.keys()) == completed_expected


def test_sync_run_emits_cache_refresh_event_when_cache_exists(tmp_path: Path) -> None:
    workspace_root = tmp_path / "workspace"
    workspace_root.mkdir()
    _, repo_url = _init_bare_remote(tmp_path, "app")
    _write_workspace_spec(workspace_root, "app", repo_url)

    first = run_sync(workspace_root)
    assert first.status == "success"
    before_count = len(_read_outbox(workspace_root))

    second = run_sync(workspace_root)
    assert second.status == "success"

    outbox = _read_outbox(workspace_root)[before_count:]
    event_types = [str(row["type"]) for row in outbox]
    assert "sync.cache_refreshed" in event_types


def test_workspace_materialize_emits_workspace_materialized_event(tmp_path: Path) -> None:
    workspace_root = tmp_path / "workspace"
    workspace_root.mkdir()
    _, repo_url = _init_bare_remote(tmp_path, "app")
    _write_workspace_spec(workspace_root, "app", repo_url)

    result = runner.invoke(app, ["workspace", "materialize", str(workspace_root), "--json", "--yes"])
    assert result.exit_code == 0

    outbox = _read_outbox(workspace_root)
    materialized = next(row for row in outbox if row["type"] == "workspace.materialized")
    assert materialized["workspace"] == workspace_root.name
    assert materialized["actor"] == "system"
    assert materialized["owner_unit"] == "workspace"
    # _write_workspace_spec declares both a workspace-level "app" repo
    # (repos/app) and a unit ("atlas") referencing the same repo name for its
    # own checkout (agents/atlas/home/app) -- two distinct physical clones.
    # Pre-grip#539, the unit's own checkout was silently never scheduled on a
    # fresh workspace (the exact bug), so only the workspace-level clone
    # appeared here. Both are expected now.
    assert materialized["repos"] == [
        {"repo": "app", "first_materialize": True},
        {"repo": "app", "first_materialize": True},
    ]


def test_workspace_materialize_emits_file_projected_event(tmp_path: Path) -> None:
    workspace_root = tmp_path / "workspace"
    workspace_root.mkdir()
    _, repo_url = _init_bare_remote_with_projection_hook(tmp_path, "app")
    _write_workspace_spec(workspace_root, "app", repo_url)

    result = runner.invoke(app, ["workspace", "materialize", str(workspace_root), "--json", "--yes"])
    assert result.exit_code == 0
    # the consent gate: the member's hooks table arrives WITH the clone, so the
    # first materialization skips and reports (exit 0); bind, then
    # re-materialize from a fresh clone so the projection actually runs.
    bind = runner.invoke(app, ["hooks", "trust", "app", "--workspace-root", str(workspace_root)])
    assert bind.exit_code == 0, bind.output
    # the pending first-materialize marker: the skipped hooks run
    # once on the next bound materialize — no rm -rf anywhere.
    result = runner.invoke(app, ["workspace", "materialize", str(workspace_root), "--json", "--yes"])
    assert result.exit_code == 0

    projected_path = workspace_root / "repos" / "app" / "CLAUDE.md"
    assert projected_path.exists()

    outbox = _read_outbox(workspace_root)
    projected = next(row for row in outbox if row["type"] == "workspace.file_projected")
    assert projected["workspace"] == workspace_root.name
    assert projected["actor"] == "system"
    assert projected["owner_unit"] == "workspace"
    assert projected["repo"] == "app"
    assert projected["kind"] == "copy"
    assert projected["src"] == "repos/app/shared/CLAUDE.shared.md"
    assert projected["dest"] == "repos/app/CLAUDE.md"


def test_lane_enter_hook_failure_writes_marker_and_resolve_emits_event(tmp_path: Path) -> None:
    workspace_root = tmp_path / "workspace"
    workspace_root.mkdir()
    _, repo_url = _init_bare_remote_with_failing_on_enter_hook(tmp_path, "app")
    _write_workspace_spec(workspace_root, "app", repo_url)

    materialize = runner.invoke(app, ["workspace", "materialize", str(workspace_root), "--yes", "--json"])
    assert materialize.exit_code == 0
    # the consent gate: bind after the first materialization (the hooks table
    # arrives with the clone); the on_enter failure under test then fires.
    bind = runner.invoke(app, ["hooks", "trust", "app", "--workspace-root", str(workspace_root)])
    assert bind.exit_code == 0, bind.output

    create = runner.invoke(
        app,
        [
            "lane",
            "create",
            str(workspace_root),
            "atlas",
            "feat-auth",
            "--repos",
            "app",
            "--branch",
            "feat/auth",
        ],
    )
    assert create.exit_code == 0

    enter = runner.invoke(
        app,
        ["lane", "enter", str(workspace_root), "atlas", "feat-auth", "--actor", "agent:atlas"],
    )
    assert enter.exit_code != 0

    failures_root = workspace_root / ".grip" / "state" / "failures"
    markers = sorted(failures_root.glob("*.json"))
    assert len(markers) == 1
    marker = json.loads(markers[0].read_text())
    assert marker["operation"] == "lane.enter"
    assert marker["stage"] == "on_enter"
    assert marker["hook_name"] == "boom"
    assert marker["repo"] == "app"
    assert marker["owner_unit"] == "atlas"
    assert marker["lane_name"] == "feat-auth"
    assert marker["resolved"] is False

    blocked = runner.invoke(
        app,
        ["lane", "enter", str(workspace_root), "atlas", "feat-auth", "--actor", "agent:atlas"],
    )
    assert blocked.exit_code != 0
    assert marker["operation_id"] in blocked.stdout

    resolve = runner.invoke(
        app,
        [
            "lane",
            "resolve",
            str(workspace_root),
            "atlas",
            marker["operation_id"],
            "--actor",
            "agent:atlas",
            "--resolution",
            "retry",
            "--json",
        ],
    )
    assert resolve.exit_code == 0
    resolved_payload = json.loads(resolve.stdout)
    assert resolved_payload["operation_id"] == marker["operation_id"]
    assert not markers[0].exists()

    outbox = _read_outbox(workspace_root)
    resolved = next(row for row in outbox if row["type"] == "failure.resolved")
    assert resolved["operation_id"] == marker["operation_id"]
    assert resolved["resolved_by"] == "agent:atlas"
    assert resolved["resolution"] == "retry"
    assert resolved["lane_name"] == "feat-auth"


def test_sync_conflict_emits_conflicting_files_for_unmerged_repo(tmp_path: Path) -> None:
    workspace_root = tmp_path / "workspace"
    workspace_root.mkdir()
    _, repo_url = _init_bare_remote(tmp_path, "app")
    _write_workspace_spec(workspace_root, "app", repo_url)
    run_sync(workspace_root)

    repo_root = workspace_root / "repos" / "app"
    assert _git(repo_root, "config", "user.name", "Atlas").returncode == 0
    assert _git(repo_root, "config", "user.email", "atlas@example.com").returncode == 0

    (repo_root / "README.md").write_text("left\n")
    assert _git(repo_root, "commit", "-am", "left").returncode == 0
    assert _git(repo_root, "checkout", "-b", "other", "HEAD~1").returncode == 0
    (repo_root / "README.md").write_text("right\n")
    assert _git(repo_root, "commit", "-am", "right").returncode == 0
    assert _git(repo_root, "checkout", "main").returncode == 0

    merge = _git(repo_root, "merge", "other")
    assert merge.returncode != 0
    assert str(repo_root / "README.md").endswith("README.md")

    result = runner.invoke(app, ["sync", "run", str(workspace_root), "--dirty", "block", "--json"])
    assert result.exit_code == 1

    outbox = _read_outbox(workspace_root)
    conflict = next(
        row
        for row in outbox
        if row["type"] == "sync.conflict" and row.get("repo") == "app" and row.get("conflicting_files")
    )
    assert conflict["conflicting_files"] == ["README.md"]


def test_pr_command_group_exists_in_python_cli() -> None:
    result = runner.invoke(app, ["pr", "--help"])
    assert result.exit_code == 0
    assert "create" in result.stdout
    assert "status" in result.stdout
    assert "merge" in result.stdout
    # `pr checks` is plumbing since the help surface split: listed by `gr2 help -a`.
    assert "gr2 pr checks " in runner.invoke(app, ["help", "-a"]).stdout


def test_pr_commands_route_through_platform_adapter(tmp_path: Path, monkeypatch) -> None:
    workspace_root = tmp_path / "workspace"
    workspace_root.mkdir()
    _, repo_url = _init_bare_remote(tmp_path, "app")
    _write_workspace_spec(workspace_root, "app", repo_url)
    spec_path = workspace_root / ".grip" / "workspace_spec.toml"
    spec_path.write_text(spec_path.read_text() + '\n[settings]\nmerge_method = "squash"\n')
    run_sync(workspace_root)

    ns = SimpleNamespace(
        workspace_root=workspace_root,
        owner_unit="atlas",
        lane_name="feat-auth",
        type="feature",
        repos="app",
        branch="feat/auth",
        default_commands=[],
        source="pytest",
    )
    lane_proto.create_lane(ns)

    calls: list[tuple[str, object]] = []

    class FakeAdapter:
        name = "fake"

        def create_pr(self, request: CreatePRRequest) -> PRRef:
            calls.append(("create", request))
            return PRRef(
                repo=request.repo,
                number=42,
                url="https://example.test/pr/42",
                head_branch=request.head_branch,
                base_branch=request.base_branch,
                title=request.title,
            )

        def edit_pr_body(self, repo: str, number: int, body: str) -> None:
            """Recording no-op. This double is not about the sibling pass, but the
            adapter Protocol declares the call, so a double that omits it fails the
            moment a group has more than one PR."""
            self.edited = getattr(self, "edited", [])
            self.edited.append((repo, number, body))

        def merge_pr(
            self,
            repo: str,
            number: int,
            *,
            method: MergeMethod,
            expected_head: str | None = None,
        ) -> MergeReceipt:
            calls.append(("merge", (repo, number, method)))
            return _merge_receipt(repo, number, method)

        def pr_status(self, repo: str, number: int) -> PRStatus:
            calls.append(("status", (repo, number)))
            ref = PRRef(repo=repo, number=number, url="https://example.test/pr/42")
            return PRStatus(ref=ref, state="OPEN", mergeable="MERGEABLE", checks=[PRCheck(name="ci", status="COMPLETED", conclusion="SUCCESS")])

        def list_prs(self, repo: str, *, head_branch: str | None = None) -> list[PRRef]:
            calls.append(("list", (repo, head_branch)))
            return [PRRef(repo=repo, number=42, url="https://example.test/pr/42", head_branch=head_branch, base_branch="main", title="feat/auth")]

        def pr_checks(self, repo: str, number: int) -> list[PRCheck]:
            calls.append(("checks", (repo, number)))
            return [PRCheck(name="ci", status="COMPLETED", conclusion="SUCCESS")]

    monkeypatch.setattr(app_module.platform_ops, "get_platform_adapter", lambda name="github": FakeAdapter())

    result = runner.invoke(app, ["pr", "create", str(workspace_root), "atlas", "feat-auth", "--json"])
    assert result.exit_code == 0
    assert any(kind == "create" for kind, _ in calls)

    result = runner.invoke(app, ["pr", "status", str(workspace_root), "atlas", "feat-auth", "--json"])
    assert result.exit_code == 0
    assert any(kind == "status" for kind, _ in calls)

    result = runner.invoke(app, ["pr", "checks", str(workspace_root), "atlas", "feat-auth", "--json"])
    assert result.exit_code == 0
    assert any(kind == "checks" for kind, _ in calls)

    pin = "a" * 40
    monkeypatch.setattr(app_module.pr_ops, "host_pr_head_oid", lambda root, number, *, remote="origin": pin)
    result = runner.invoke(
        app,
        ["pr", "merge", str(workspace_root), "atlas", "feat-auth", "--json", "--head", f"app={pin}"],
    )
    assert result.exit_code == 0
    assert ("merge", ("app", 42, MergeMethod.SQUASH)) in calls

    result = runner.invoke(
        app,
        [
            "pr",
            "merge",
            str(workspace_root),
            "atlas",
            "feat-auth",
            "--method",
            "rebase",
            "--json",
            "--head",
            f"app={pin}",
        ],
    )
    assert result.exit_code == 0, result.output
    assert ("merge", ("app", 42, MergeMethod.REBASE)) in calls


def test_pr_merge_success_consumes_the_returned_completed_subset(
    tmp_path: Path,
    monkeypatch,
) -> None:
    workspace_root = tmp_path / "workspace"
    workspace_root.mkdir()
    repo_rows: list[tuple[str, str]] = []
    for repo in ("app", "api", "web"):
        _, repo_url = _init_bare_remote(tmp_path, repo)
        repo_rows.append((repo, repo_url))
    _write_workspace_spec_multi(workspace_root, repo_rows)
    run_sync(workspace_root)

    pr_group_id = "pg_success_subset"
    group_path = workspace_root / ".grip" / "pr_groups" / f"{pr_group_id}.json"
    group_path.parent.mkdir(parents=True, exist_ok=True)
    group = {
        "pr_group_id": pr_group_id,
        "owner_unit": "atlas",
        "lane_name": "feat-subset",
        "platform": "github",
        "prs": [
            {"repo": repo, "pr_number": number}
            for number, repo in enumerate(("app", "api", "web"), start=41)
        ],
    }
    group_path.write_text(json.dumps(group))
    returned = {
        **group,
        "completed": [
            {
                "repo": "app",
                "pr_number": 41,
                "url": "https://example.test/app/41",
                "commit_sha": "a" * 40,
                "requested_method": "merge",
                "parent_verdict": {"kind": "verified"},
            }
        ],
    }

    def merge_subset(**_kwargs: object) -> dict[str, object]:
        group_path.write_text(json.dumps(returned))
        return returned

    monkeypatch.setattr(app_module.platform_ops, "get_platform_adapter", lambda name="github": object())
    monkeypatch.setattr(app_module.pr_ops, "merge_pr_group", merge_subset)

    result = runner.invoke(
        app,
        ["pr", "merge", str(workspace_root), "atlas", "feat-subset", "--json"],
    )

    assert result.exit_code == 0
    payload = json.loads(result.stdout)
    assert payload["merged"] == ["app"]
    assert payload["merged_receipts"] == returned["completed"]
    assert [item["repo"] for item in json.loads(group_path.read_text())["completed"]] == [
        "app"
    ]


def test_pr_merge_success_receipts_keep_adapter_provenance_when_membership_matches(
    tmp_path: Path,
    monkeypatch,
) -> None:
    workspace_root = tmp_path / "workspace"
    workspace_root.mkdir()
    repo_rows: list[tuple[str, str]] = []
    for repo in ("app", "api"):
        _, repo_url = _init_bare_remote(tmp_path, repo)
        repo_rows.append((repo, repo_url))
    _write_workspace_spec_multi(workspace_root, repo_rows)
    run_sync(workspace_root)

    pr_group_id = "pg_success_provenance"
    group_path = workspace_root / ".grip" / "pr_groups" / f"{pr_group_id}.json"
    group_path.parent.mkdir(parents=True, exist_ok=True)
    group = {
        "pr_group_id": pr_group_id,
        "owner_unit": "atlas",
        "lane_name": "feat-provenance",
        "platform": "github",
        "prs": [
            {"repo": repo, "pr_number": number}
            for number, repo in enumerate(("app", "api"), start=41)
        ],
    }
    group_path.write_text(json.dumps(group))
    returned = {
        **group,
        "completed": [
            {
                "repo": repo,
                "pr_number": number,
                "url": f"observed://{repo}/{number}",
                "commit_sha": "a" * 40,
                "requested_method": "merge",
                "parent_verdict": {"kind": "verified"},
            }
            for number, repo in enumerate(("app", "api"), start=41)
        ],
    }

    def merge_all(**_kwargs: object) -> dict[str, object]:
        group_path.write_text(json.dumps(returned))
        return returned

    monkeypatch.setattr(app_module.platform_ops, "get_platform_adapter", lambda name="github": object())
    monkeypatch.setattr(app_module.pr_ops, "merge_pr_group", merge_all)

    result = runner.invoke(
        app,
        ["pr", "merge", str(workspace_root), "atlas", "feat-provenance", "--json"],
    )

    assert result.exit_code == 0
    payload = json.loads(result.stdout)
    assert payload["merged"] == ["app", "api"]
    assert [item["url"] for item in payload["merged_receipts"]] == [
        "observed://app/41",
        "observed://api/42",
    ]


# A lane of several repos says of each one what it is, or `pr create` refuses it.
DECLARED = ["--visibility", "app=public", "--visibility", "api=public"]


def test_pr_create_persists_group_state_by_pr_group_id(tmp_path: Path, monkeypatch) -> None:
    workspace_root = tmp_path / "workspace"
    workspace_root.mkdir()
    _, app_url = _init_bare_remote(tmp_path, "app")
    _, api_url = _init_bare_remote(tmp_path, "api")
    _write_workspace_spec_multi(workspace_root, [("app", app_url), ("api", api_url)])
    run_sync(workspace_root)

    ns = SimpleNamespace(
        workspace_root=workspace_root,
        owner_unit="atlas",
        lane_name="feat-router",
        type="feature",
        repos="app,api",
        branch="feat/router",
        default_commands=[],
        source="pytest",
    )
    lane_proto.create_lane(ns)

    class FakeAdapter:
        name = "fake"

        def create_pr(self, request: CreatePRRequest) -> PRRef:
            number = 41 if request.repo == "app" else 42
            return PRRef(
                repo=request.repo,
                number=number,
                url=f"https://example.test/{request.repo}/pull/{number}",
                head_branch=request.head_branch,
                base_branch=request.base_branch,
                title=request.title,
            )

        def edit_pr_body(self, repo: str, number: int, body: str) -> None:
            """Recording no-op. This double is not about the sibling pass, but the
            adapter Protocol declares the call, so a double that omits it fails the
            moment a group has more than one PR."""
            self.edited = getattr(self, "edited", [])
            self.edited.append((repo, number, body))

        def merge_pr(
            self,
            repo: str,
            number: int,
            *,
            method: MergeMethod,
            expected_head: str | None = None,
        ) -> MergeReceipt:  # pragma: no cover - not used here
            raise AssertionError("merge_pr should not be called")

        def pr_status(self, repo: str, number: int) -> PRStatus:  # pragma: no cover - not used here
            raise AssertionError("pr_status should not be called")

        def list_prs(self, repo: str, *, head_branch: str | None = None) -> list[PRRef]:  # pragma: no cover
            return []

        def pr_checks(self, repo: str, number: int) -> list[PRCheck]:  # pragma: no cover
            return []

    monkeypatch.setattr(app_module.platform_ops, "get_platform_adapter", lambda name="github": FakeAdapter())

    result = runner.invoke(app, ["pr", "create", str(workspace_root), "atlas", "feat-router", *DECLARED, "--json"])
    assert result.exit_code == 0
    payload = json.loads(result.stdout)
    assert payload["pr_group_id"].startswith("pg_")
    assert len(payload["prs"]) == 2

    group_path = workspace_root / ".grip" / "pr_groups" / f'{payload["pr_group_id"]}.json'
    assert group_path.exists(), "group state should be stored by pr_group_id, not lane name"
    stored = json.loads(group_path.read_text())
    assert {item["repo"]: item["pr_number"] for item in stored["prs"]} == {"app": 41, "api": 42}


def test_pr_status_aggregates_group_state(tmp_path: Path, monkeypatch) -> None:
    workspace_root = tmp_path / "workspace"
    workspace_root.mkdir()
    _, app_url = _init_bare_remote(tmp_path, "app")
    _, api_url = _init_bare_remote(tmp_path, "api")
    _write_workspace_spec_multi(workspace_root, [("app", app_url), ("api", api_url)])
    run_sync(workspace_root)

    pr_group_id = "pg_deadbeef"
    group_path = workspace_root / ".grip" / "pr_groups" / f"{pr_group_id}.json"
    group_path.parent.mkdir(parents=True, exist_ok=True)
    group_path.write_text(
        json.dumps(
            {
                "pr_group_id": pr_group_id,
                "owner_unit": "atlas",
                "lane_name": "feat-router",
                "platform": "github",
                "prs": [
                    {"repo": "app", "pr_number": 41, "url": "https://example.test/app/41"},
                    {"repo": "api", "pr_number": 42, "url": "https://example.test/api/42"},
                ],
                "status": {"app": "OPEN", "api": "OPEN"},
            }
        )
    )

    class FakeAdapter:
        name = "fake"

        def create_pr(self, request: CreatePRRequest) -> PRRef:  # pragma: no cover
            raise AssertionError("create_pr should not be called")

        def edit_pr_body(self, repo: str, number: int, body: str) -> None:
            """Recording no-op. This double is not about the sibling pass, but the
            adapter Protocol declares the call, so a double that omits it fails the
            moment a group has more than one PR."""
            self.edited = getattr(self, "edited", [])
            self.edited.append((repo, number, body))

        def merge_pr(
            self,
            repo: str,
            number: int,
            *,
            method: MergeMethod,
            expected_head: str | None = None,
        ) -> MergeReceipt:  # pragma: no cover
            raise AssertionError("merge_pr should not be called")

        def pr_status(self, repo: str, number: int) -> PRStatus:
            state = "OPEN" if repo == "app" else "MERGED"
            ref = PRRef(repo=repo, number=number, url=f"https://example.test/{repo}/{number}")
            return PRStatus(ref=ref, state=state, mergeable="MERGEABLE", checks=[])

        def list_prs(self, repo: str, *, head_branch: str | None = None) -> list[PRRef]:  # pragma: no cover
            return []

        def pr_checks(self, repo: str, number: int) -> list[PRCheck]:  # pragma: no cover
            return []

    monkeypatch.setattr(app_module.platform_ops, "get_platform_adapter", lambda name="github": FakeAdapter())

    result = runner.invoke(app, ["pr", "status", str(workspace_root), "atlas", "feat-router", "--json"])
    assert result.exit_code == 0
    payload = json.loads(result.stdout)
    assert payload["pr_group_id"] == pr_group_id
    assert payload["group_state"] == "partially_merged"


def test_pr_merge_reports_partial_failure_and_preserves_state(tmp_path: Path, monkeypatch) -> None:
    workspace_root = tmp_path / "workspace"
    workspace_root.mkdir()
    _, app_url = _init_bare_remote(tmp_path, "app")
    _, api_url = _init_bare_remote(tmp_path, "api")
    _, web_url = _init_bare_remote(tmp_path, "web")
    _write_workspace_spec_multi(
        workspace_root,
        [("app", app_url), ("api", api_url), ("web", web_url)],
    )
    run_sync(workspace_root)

    pr_group_id = "pg_badmerge"
    group_path = workspace_root / ".grip" / "pr_groups" / f"{pr_group_id}.json"
    group_path.parent.mkdir(parents=True, exist_ok=True)
    group_path.write_text(
        json.dumps(
            {
                "pr_group_id": pr_group_id,
                "owner_unit": "atlas",
                "lane_name": "feat-router",
                "platform": "github",
                "prs": [
                    {"repo": "app", "pr_number": 41, "url": "declared://app/41"},
                    {"repo": "api", "pr_number": 42, "url": "declared://api/42"},
                    {"repo": "web", "pr_number": 43, "url": "declared://web/43"},
                ],
                "status": {"app": "OPEN", "api": "OPEN", "web": "OPEN"},
            }
        )
    )
    calls: list[str] = []

    class FakeAdapter:
        name = "fake"

        def create_pr(self, request: CreatePRRequest) -> PRRef:  # pragma: no cover
            raise AssertionError("create_pr should not be called")

        def edit_pr_body(self, repo: str, number: int, body: str) -> None:
            """Recording no-op. This double is not about the sibling pass, but the
            adapter Protocol declares the call, so a double that omits it fails the
            moment a group has more than one PR."""
            self.edited = getattr(self, "edited", [])
            self.edited.append((repo, number, body))

        def merge_pr(
            self,
            repo: str,
            number: int,
            *,
            method: MergeMethod,
            expected_head: str | None = None,
        ) -> MergeReceipt:
            calls.append(repo)
            if repo == "api":
                from gr2.python_cli.platform import AdapterError

                raise AdapterError("merge conflict")
            return _merge_receipt(repo, number, method)

        def pr_status(self, repo: str, number: int) -> PRStatus:
            return PRStatus(ref=PRRef(repo=repo, number=number), state="OPEN")

        def list_prs(self, repo: str, *, head_branch: str | None = None) -> list[PRRef]:  # pragma: no cover
            return []

        def pr_checks(self, repo: str, number: int) -> list[PRCheck]:  # pragma: no cover
            return []

    monkeypatch.setattr(app_module.platform_ops, "get_platform_adapter", lambda name="github": FakeAdapter())

    pin = "b" * 40
    monkeypatch.setattr(app_module.pr_ops, "host_pr_head_oid", lambda root, number, *, remote="origin": pin)
    pins = [arg for repo in ("app", "api", "web") for arg in ("--head", f"{repo}={pin}")]
    result = runner.invoke(app, ["pr", "merge", str(workspace_root), "atlas", "feat-router", "--json", *pins])
    assert result.exit_code == 1
    payload = json.loads(result.stdout)
    assert payload["status"] == "partial_failure"
    assert payload["pr_group_id"] == pr_group_id
    assert payload["merged"] == ["app"]
    assert [item["url"] for item in payload["merged_receipts"]] == [
        "https://example.test/app/41"
    ]
    assert payload["failed"][0]["repo"] == "api"
    assert calls == ["app", "api"]

    # Stream-channel contract, pinned by fruit rather than by the ambient click
    # version: the UNVERIFIABLE merge-parent warning (app merged with no commit_sha)
    # goes to STDERR, and stdout carries the JSON payload ALONE. Under click<8.2 with
    # the default mix_stderr this exact case folded the warning onto stdout, prepended
    # it to the JSON, and broke json.loads(result.stdout) above. Asserting the split
    # keeps a future regression to that routing from reading as a version-specific flake.
    assert "merge parent verification unverifiable" in result.stderr
    assert "merge parent verification unverifiable" not in result.stdout

    stored = json.loads(group_path.read_text())
    assert stored["group_state"] == "partially_merged"
    assert stored["merged"] == ["app"]
    assert [item["url"] for item in stored["completed"]] == [
        "https://example.test/app/41"
    ]


def test_sync_run_reports_terminal_blocked_event_on_lock_contention(tmp_path: Path) -> None:
    workspace_root = tmp_path / "workspace"
    workspace_root.mkdir()
    _, repo_url = _init_bare_remote(tmp_path, "app")
    _write_workspace_spec(workspace_root, "app", repo_url)
    run_sync(workspace_root)

    lock_path = workspace_root / ".grip" / "state" / "sync.lock"
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    with lock_path.open("a+", encoding="utf-8") as lock_fh:
        fcntl.flock(lock_fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        result = runner.invoke(app, ["sync", "run", str(workspace_root), "--json"])

    assert result.exit_code == 1
    payload = json.loads(result.stdout)
    assert payload["status"] == "blocked"
    assert any(item["code"] == "sync_lock_held" for item in payload["blocked"])

    outbox = _read_outbox(workspace_root)
    assert any(row["type"] == "sync.conflict" for row in outbox)
    terminal = [row for row in outbox if row["type"] == "sync.completed" and row.get("status") == "blocked"]
    assert terminal, "lock contention must still emit terminal sync.completed status=blocked"


def test_sync_run_dirty_block_reports_blocked_without_mutation(tmp_path: Path) -> None:
    workspace_root = tmp_path / "workspace"
    workspace_root.mkdir()
    _, repo_url = _init_bare_remote(tmp_path, "app")
    _write_workspace_spec(workspace_root, "app", repo_url)
    run_sync(workspace_root)

    repo_root = workspace_root / "repos" / "app"
    (repo_root / "README.md").write_text("dirty block\n")

    result = runner.invoke(app, ["sync", "run", str(workspace_root), "--dirty", "block", "--json"])
    assert result.exit_code == 1
    payload = json.loads(result.stdout)
    assert payload["status"] == "blocked"
    assert payload["dirty_mode"] == "block"
    assert "app" in payload["dirty_targets"]
    assert any(item["code"] == "dirty_shared_repo" for item in payload["blocked"])
    assert repo_root.joinpath("README.md").read_text() == "dirty block\n"
    assert _stash_list(repo_root) == []


def test_sync_run_default_dirty_mode_blocks_without_a_flag(tmp_path: Path) -> None:
    """`gr2 repo status` describes a dirty repo's default policy as "stop by
    default" (block_dirty); `sync run` now matches those words instead of
    defaulting to stash-then-proceed. This is the same scenario as
    test_sync_run_dirty_block_reports_blocked_without_mutation, with the
    --dirty flag OMITTED, so the assertion is entirely about the DEFAULT
    rather than an explicitly requested mode."""
    workspace_root = tmp_path / "workspace"
    workspace_root.mkdir()
    _, repo_url = _init_bare_remote(tmp_path, "app")
    _write_workspace_spec(workspace_root, "app", repo_url)
    run_sync(workspace_root)

    repo_root = workspace_root / "repos" / "app"
    (repo_root / "README.md").write_text("dirty by default\n")

    result = runner.invoke(app, ["sync", "run", str(workspace_root), "--json"])  # no --dirty
    assert result.exit_code == 1
    payload = json.loads(result.stdout)
    assert payload["status"] == "blocked"
    assert payload["dirty_mode"] == "block"
    assert "app" in payload["dirty_targets"]
    assert any(item["code"] == "dirty_shared_repo" for item in payload["blocked"])
    assert repo_root.joinpath("README.md").read_text() == "dirty by default\n"
    assert _stash_list(repo_root) == []


def test_sync_run_dirty_stash_stashes_changes_and_continues(tmp_path: Path) -> None:
    workspace_root = tmp_path / "workspace"
    workspace_root.mkdir()
    _, repo_url = _init_bare_remote(tmp_path, "app")
    _write_workspace_spec(workspace_root, "app", repo_url)
    run_sync(workspace_root)

    repo_root = workspace_root / "repos" / "app"
    (repo_root / "README.md").write_text("dirty stash\n")

    result = runner.invoke(app, ["sync", "run", str(workspace_root), "--dirty", "stash", "--json"])
    assert result.exit_code == 0
    payload = json.loads(result.stdout)
    assert payload["status"] == "success"
    assert payload["dirty_mode"] == "stash"
    assert "app" in payload["dirty_targets"]
    assert _git(repo_root, "status", "--porcelain").stdout.strip() == ""
    assert _stash_list(repo_root), "stash mode should leave a git stash entry"

    outbox = _read_outbox(workspace_root)
    assert any(
        row["type"] == "sync.repo_skipped" and row.get("repo") == "app" and row.get("reason") == "dirty_stashed"
        for row in outbox
    )


def test_sync_run_dirty_discard_discards_changes_without_stash(tmp_path: Path) -> None:
    workspace_root = tmp_path / "workspace"
    workspace_root.mkdir()
    _, repo_url = _init_bare_remote(tmp_path, "app")
    _write_workspace_spec(workspace_root, "app", repo_url)
    run_sync(workspace_root)

    repo_root = workspace_root / "repos" / "app"
    (repo_root / "README.md").write_text("dirty discard\n")

    result = runner.invoke(app, ["sync", "run", str(workspace_root), "--dirty", "discard", "--json"])
    assert result.exit_code == 0
    payload = json.loads(result.stdout)
    assert payload["status"] == "success"
    assert payload["dirty_mode"] == "discard"
    assert "app" in payload["dirty_targets"]
    assert repo_root.joinpath("README.md").read_text() == "# app\n"
    assert _stash_list(repo_root) == []

    outbox = _read_outbox(workspace_root)
    assert any(
        row["type"] == "sync.repo_skipped" and row.get("repo") == "app" and row.get("reason") == "dirty_discarded"
        for row in outbox
    )


def test_pr_create_exits_non_zero_when_a_sibling_edit_fails(tmp_path: Path, monkeypatch) -> None:
    """A half-linked set must FAIL the command and NAME the repo it could not link.

    The sibling block is the only thing that lets a reviewer on one PR reach the
    others, so a set with a failed edit reads as navigable and is not. This drives the
    CLI rather than the library because the EXIT CODE is the half a caller depends on:
    a library exception nobody checks is not a gate.

    The failure is a PR closed between create and edit, which is the shape the adapter
    actually reports when `gh pr edit` is pointed at a closed PR.
    """
    workspace_root = tmp_path / "workspace"
    workspace_root.mkdir()
    _, app_url = _init_bare_remote(tmp_path, "app")
    _, api_url = _init_bare_remote(tmp_path, "api")
    _write_workspace_spec_multi(workspace_root, [("app", app_url), ("api", api_url)])
    run_sync(workspace_root)

    ns = SimpleNamespace(
        workspace_root=workspace_root,
        owner_unit="atlas",
        lane_name="feat-router",
        type="feature",
        repos="app,api",
        branch="feat/router",
        default_commands=[],
        source="pytest",
    )
    lane_proto.create_lane(ns)

    class HalfLinkedAdapter:
        name = "fake"

        def create_pr(self, request: CreatePRRequest) -> PRRef:
            number = 41 if request.repo == "app" else 42
            return PRRef(
                repo=request.repo,
                number=number,
                url=f"https://example.test/{request.repo}/pull/{number}",
                head_branch=request.head_branch,
                base_branch=request.base_branch,
                title=request.title,
            )

        def edit_pr_body(self, repo: str, number: int, body: str) -> None:
            if repo.endswith("api"):
                raise AdapterError(
                    f"gh pr edit failed for {repo}#{number}: pull request is closed"
                )

        def merge_pr(self, *args: object, **kwargs: object) -> MergeReceipt:  # pragma: no cover
            raise AssertionError("merge_pr should not be called")

        def pr_status(self, *args: object, **kwargs: object) -> PRStatus:  # pragma: no cover
            raise AssertionError("pr_status should not be called")

        def list_prs(self, *args: object, **kwargs: object) -> list[PRRef]:  # pragma: no cover
            return []

        def pr_checks(self, *args: object, **kwargs: object) -> list[PRCheck]:  # pragma: no cover
            return []

    monkeypatch.setattr(app_module.platform_ops, "get_platform_adapter", lambda name="github": HalfLinkedAdapter())

    result = runner.invoke(app, ["pr", "create", str(workspace_root), "atlas", "feat-router", *DECLARED, "--json"])

    assert result.exit_code != 0, "a half-linked set must NOT exit 0"
    # AND IT MUST FAIL DELIBERATELY. `exit_code != 0` alone is satisfied by a crash:
    # with the handler's `raise typer.Exit(code=1)` removed, execution falls through to
    # a name that was never assigned and the command dies of an UnboundLocalError, which
    # is also non-zero. This assertion is what makes the witness discriminate, and it is
    # here because the mutation PASSED without it.
    assert result.exception is None or isinstance(result.exception, SystemExit), (
        f"the command must fail deliberately, not crash; got {result.exception!r}"
    )
    assert "api#42" in (result.stderr + result.stdout), (
        f"the unlinked PR must be named; stderr={result.stderr!r}"
    )
    payload = json.loads(result.stdout)
    # The recorded reason must be the ADAPTER's own message, not merely the word
    # "FAILED". A double that raises for an unintended reason (a name it never
    # imported, say) also records FAILED -- the caller catches Exception -- so the
    # weaker assertion passes while the mechanism under test never ran. Static
    # analysis caught that here; this assertion is what stops a later one.
    assert "pull request is closed" in payload["sibling_edits"]["api"], (
        f"the recorded failure must be the adapter's reason; got {payload['sibling_edits']['api']!r}"
    )
    assert payload["sibling_edits"]["app"] == "linked", "the repo that DID link must report linked"


class _NeverCreateAdapter:
    """An adapter that records creations, so a refusal can be proven to precede them."""

    name = "fake"

    def __init__(self) -> None:
        self.created: list[CreatePRRequest] = []

    def create_pr(self, request: CreatePRRequest) -> PRRef:  # pragma: no cover - must not run
        self.created.append(request)
        raise AssertionError("the adapter must not be reached when the options are refused")

    def edit_pr_body(self, *args: object, **kwargs: object) -> None:  # pragma: no cover
        raise AssertionError("edit_pr_body must not be reached")

    def merge_pr(self, *args: object, **kwargs: object) -> MergeReceipt:  # pragma: no cover
        raise AssertionError("merge_pr must not be reached")

    def pr_status(self, *args: object, **kwargs: object) -> PRStatus:  # pragma: no cover
        raise AssertionError("pr_status must not be reached")

    def list_prs(self, *args: object, **kwargs: object) -> list[PRRef]:  # pragma: no cover
        return []

    def pr_checks(self, *args: object, **kwargs: object) -> list[PRCheck]:  # pragma: no cover
        return []


def _pr_create_lane(tmp_path: Path) -> Path:
    """A synced two-repo workspace holding one lane, ready for `pr create`."""
    workspace_root = tmp_path / "workspace"
    workspace_root.mkdir()
    _, app_url = _init_bare_remote(tmp_path, "app")
    _, api_url = _init_bare_remote(tmp_path, "api")
    _write_workspace_spec_multi(workspace_root, [("app", app_url), ("api", api_url)])
    run_sync(workspace_root)
    lane_proto.create_lane(
        SimpleNamespace(
            workspace_root=workspace_root,
            owner_unit="atlas",
            lane_name="feat-router",
            type="feature",
            repos="app,api",
            branch="feat/router",
            default_commands=[],
            source="pytest",
        )
    )
    return workspace_root


def test_pr_create_refuses_body_and_body_file_together(tmp_path: Path, monkeypatch) -> None:
    """Both options say the same thing, so passing both is an ambiguity rather than a
    precedence question: the caller is told, instead of one silently winning."""
    workspace_root = _pr_create_lane(tmp_path)
    adapter = _NeverCreateAdapter()
    monkeypatch.setattr(app_module.platform_ops, "get_platform_adapter", lambda name="github": adapter)
    body_file = tmp_path / "body.md"
    body_file.write_text("from a file\n")

    result = runner.invoke(
        app,
        [
            "pr", "create", str(workspace_root), "atlas", "feat-router",
            "--body", "inline", "--body-file", str(body_file),
        ],
    )

    assert result.exit_code == 2, (
        f"expected the usage refusal, got {result.exit_code}: {result.output}"
    )
    assert "not both" in (result.stderr + result.stdout), (
        f"the refusal must say which pair is ambiguous; stderr={result.stderr!r}"
    )
    assert adapter.created == [], "the refusal must land before any PR is created"


def test_pr_create_refuses_a_body_file_it_cannot_read(tmp_path: Path, monkeypatch) -> None:
    """A body file that cannot be read is refused rather than falling back to the
    default body: a silent fallback sends a PR out carrying text the caller did not
    write, and the caller has no way to notice."""
    workspace_root = _pr_create_lane(tmp_path)
    adapter = _NeverCreateAdapter()
    monkeypatch.setattr(app_module.platform_ops, "get_platform_adapter", lambda name="github": adapter)
    unreadable = tmp_path / "a-directory"
    unreadable.mkdir()  # exists, but is not readable as text

    result = runner.invoke(
        app,
        [
            "pr", "create", str(workspace_root), "atlas", "feat-router",
            "--body-file", str(unreadable),
        ],
    )

    assert result.exit_code == 2, (
        f"expected the read refusal, got {result.exit_code}: {result.output}"
    )
    assert str(unreadable) in (result.stderr + result.stdout), (
        f"the refusal must name the file; stderr={result.stderr!r}"
    )
    assert adapter.created == [], "the refusal must land before any PR is created"


@pytest.mark.parametrize(
    "url",
    [
        "https://github.com/",
        "git@github.com:",
        "https://github.com/.git",
        "git@github.com:.git",
        "https://github.com/owner",
        "git@github.com:owner.git",
        "https://github.com/owner/repo/extra",
        "https://github.com/owner/re po",
    ],
)
def test_a_github_url_that_names_no_owner_repo_falls_back_to_the_bare_name(url: str) -> None:
    assert app_module._repo_slug_from_url(url, "product") == "product"


@pytest.mark.parametrize(
    "url",
    [
        "https://github.com/example/product.git",
        "https://github.com/example/product",
        "git@github.com:example/product.git",
        " git@github.com:example/product\n",
        "https://github.com/example/product/",
        "https://github.com/example/product.git/",
        " https://github.com/example/product.git/\n",
        "ssh://git@github.com/example/product.git",
        "ssh://git@github.com/example/product/",
    ],
)
def test_a_github_url_that_names_owner_repo_gives_that_slug(url: str) -> None:
    assert app_module._repo_slug_from_url(url, "fallback") == "example/product"


@pytest.mark.parametrize("url", ["https://github.com/", "git@github.com:", "https://github.com/.git"])
def test_merge_target_for_a_github_url_without_owner_repo_is_keyed_by_the_bare_name(
    tmp_path: Path, url: str
) -> None:
    workspace_root = tmp_path / "workspace"
    repo_root = workspace_root / "repos" / "product"
    repo_root.mkdir(parents=True)
    assert _git(repo_root, "init", "-b", "main").returncode == 0
    spec_path = workspace_root / ".grip" / "workspace_spec.toml"
    spec_path.parent.mkdir(parents=True)
    spec_path.write_text(
        'workspace_name = "no-slug"\n\n[[repos]]\nname = "product"\npath = "repos/product"\n'
        f'url = "{url}"\n'
    )

    targets = app_module._merge_verification_targets(workspace_root)

    assert set(targets) == {"product"}
    assert targets["product"].remote == url


@pytest.mark.parametrize("url", ["https://github.com/", "git@github.com:", "https://github.com/.git"])
def test_pr_create_for_a_github_url_without_owner_repo_hands_gh_the_bare_name(
    tmp_path: Path, monkeypatch, url: str
) -> None:
    workspace_root = _pr_create_lane(tmp_path)
    spec_path = workspace_root / ".grip" / "workspace_spec.toml"
    app_url = next(
        repo["url"] for repo in lane_proto.load_workspace_spec(workspace_root)["repos"] if repo["name"] == "app"
    )
    spec_path.write_text(spec_path.read_text().replace(app_url, url))
    adapter = _NeverCreateAdapter()
    monkeypatch.setattr(app_module.platform_ops, "get_platform_adapter", lambda name="github": adapter)

    result = runner.invoke(app, ["pr", "create", str(workspace_root), "atlas", "feat-router", *DECLARED])

    # The adapter records the first request and then raises, so one request is all this row reads.
    assert [request.repo for request in adapter.created] == ["app"], result.output


def test_pr_create_for_a_github_url_with_a_trailing_slash_hands_gh_owner_repo(tmp_path: Path, monkeypatch) -> None:
    workspace_root = _pr_create_lane(tmp_path)
    spec_path = workspace_root / ".grip" / "workspace_spec.toml"
    app_url = next(
        repo["url"] for repo in lane_proto.load_workspace_spec(workspace_root)["repos"] if repo["name"] == "app"
    )
    spec_path.write_text(spec_path.read_text().replace(app_url, "https://github.com/acme/api/"))
    adapter = _NeverCreateAdapter()
    monkeypatch.setattr(app_module.platform_ops, "get_platform_adapter", lambda name="github": adapter)

    result = runner.invoke(app, ["pr", "create", str(workspace_root), "atlas", "feat-router", *DECLARED])

    assert [request.repo for request in adapter.created] == ["acme/api"], result.output
