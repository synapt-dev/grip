from __future__ import annotations

import dataclasses
import fcntl
import json
import os
import time
from pathlib import Path
from datetime import UTC, datetime

from gr2.prototypes import lane_workspace_prototype as lane_proto

from .clone_exec import clone_and_pin
from .gitops import (
    ahead_behind,
    commits_between,
    conflicting_files,
    current_branch,
    current_head_sha,
    discard_if_dirty,
    ensure_lane_checkout,
    ensure_repo_cache,
    fast_forward_to,
    fetch_repo,
    is_git_dir,
    probe_remote,
    repo_dirty,
    repo_path_state,
    stash_if_dirty,
)
from .events import EventType, emit, emit_after_outcome
from .hooks import load_repo_hooks
from .workspace_guidance import init_unless_inside_workspace, workspace_init_command
from .spec_apply import (
    ValidationIssue,
    _run_materialize_hooks,
    _find_repo,
    _record_apply_state,
    derived_spec_doc,
    load_workspace_spec_doc,
    repo_cache_path,
    validate_spec,
    workspace_spec_path,
)


SYNC_ROLLBACK_CONTRACT = (
    "sync preserves completed operations, stops on blocking failure, and reports partial state explicitly; "
    "it does not attempt automatic cross-repo rollback"
)
VALID_DIRTY_MODES = {"stash", "block", "discard"}
SYNC_STRATEGY = "reference-cache"


@dataclasses.dataclass(frozen=True)
class SyncIssue:
    level: str
    code: str
    scope: str
    subject: str
    message: str
    blocks: bool
    path: str | None = None
    details: dict[str, object] = dataclasses.field(default_factory=dict)

    def as_dict(self) -> dict[str, object]:
        return dataclasses.asdict(self)


@dataclasses.dataclass(frozen=True)
class SyncOperation:
    kind: str
    scope: str
    subject: str
    target_path: str
    reason: str
    details: dict[str, object] = dataclasses.field(default_factory=dict)

    def as_dict(self) -> dict[str, object]:
        return dataclasses.asdict(self)


@dataclasses.dataclass(frozen=True)
class SyncPlan:
    workspace_root: str
    spec_path: str
    status: str
    dirty_mode: str
    dirty_targets: list[str]
    issues: list[SyncIssue]
    operations: list[SyncOperation]
    # The spec the plan was built from (with a moved root's members), so sync run reads the root once; not reported.
    spec: dict[str, object] | None = dataclasses.field(default=None, repr=False, compare=False)

    def as_dict(self) -> dict[str, object]:
        return {
            "workspace_root": self.workspace_root,
            "spec_path": self.spec_path,
            "status": self.status,
            "dirty_mode": self.dirty_mode,
            "dirty_targets": list(self.dirty_targets),
            "issue_count": len(self.issues),
            "operation_count": len(self.operations),
            "issues": [item.as_dict() for item in self.issues],
            "operations": [item.as_dict() for item in self.operations],
        }


@dataclasses.dataclass(frozen=True)
class SyncResult:
    workspace_root: str
    status: str
    plan_status: str
    dirty_mode: str
    dirty_targets: list[str]
    applied: list[str]
    blocked: list[SyncIssue]
    failures: list[SyncIssue]
    rollback_contract: str
    operation_id: str | None = None

    def as_dict(self) -> dict[str, object]:
        return {
            "workspace_root": self.workspace_root,
            "status": self.status,
            "plan_status": self.plan_status,
            "dirty_mode": self.dirty_mode,
            "dirty_targets": list(self.dirty_targets),
            "applied": list(self.applied),
            "blocked": [item.as_dict() for item in self.blocked],
            "failures": [item.as_dict() for item in self.failures],
            "rollback_contract": self.rollback_contract,
            "operation_id": self.operation_id,
        }


def _spec_issue_to_sync(issue: ValidationIssue) -> SyncIssue:
    return SyncIssue(
        level=issue.level,
        code=issue.code,
        scope="workspace_spec",
        subject=issue.path or "workspace_spec",
        message=issue.message,
        blocks=issue.level == "error",
        path=issue.path,
    )


def _iter_lane_docs(workspace_root: Path) -> list[tuple[str, str, dict[str, object]]]:
    lanes_root = lane_proto.lane_state_root(workspace_root)
    docs: list[tuple[str, str, dict[str, object]]] = []
    if not lanes_root.exists():
        return docs
    for owner_dir in sorted(lanes_root.iterdir()):
        if not owner_dir.is_dir():
            continue
        for lane_dir in sorted(owner_dir.iterdir()):
            lane_toml = lane_dir / "lane.toml"
            if not lane_toml.exists():
                continue
            try:
                doc = lane_proto.load_lane_doc(workspace_root, owner_dir.name, lane_dir.name)
            except Exception as exc:  # pragma: no cover - defensive against prototype parser issues
                docs.append(
                    (
                        owner_dir.name,
                        lane_dir.name,
                        {
                            "lane_name": lane_dir.name,
                            "owner_unit": owner_dir.name,
                            "_load_error": str(exc),
                        },
                    )
                )
                continue
            docs.append((owner_dir.name, lane_dir.name, doc))
    return docs


def _status_from_issues(issues: list[SyncIssue]) -> str:
    if any(item.blocks for item in issues):
        return "blocked"
    if issues:
        return "attention"
    return "ready"


def _dirty_targets(issues: list[SyncIssue], operations: list[SyncOperation]) -> list[str]:
    targets: list[str] = []
    for issue in issues:
        if issue.code in {"dirty_shared_repo", "dirty_lane_repo"}:
            targets.append(issue.subject)
    for op in operations:
        if op.kind in {"stash_dirty_repo", "discard_dirty_repo"}:
            targets.append(op.subject)
    return sorted(dict.fromkeys(targets))


def _normalize_dirty_mode(dirty_mode: str) -> str:
    normalized = dirty_mode.strip().lower()
    if normalized not in VALID_DIRTY_MODES:
        raise SystemExit(f"invalid --dirty value '{dirty_mode}'; expected one of: stash, block, discard")
    return normalized


def _operation_id() -> str:
    return os.urandom(8).hex()


def _sync_lock_file(workspace_root: Path) -> Path:
    return workspace_root / ".grip" / "state" / "sync.lock"


def _emit_sync_event(
    workspace_root: Path,
    payload: dict[str, object],
    *,
    after_outcome: bool = False,
) -> None:
    event_type = EventType(str(payload.pop("type")))
    payload.pop("workspace", None)
    agent_id = payload.pop("agent_id", None)
    emitter = emit_after_outcome if after_outcome else emit
    emitter(
        event_type=event_type,
        workspace_root=workspace_root,
        actor=str(payload.pop("actor")),
        owner_unit=str(payload.pop("owner_unit")),
        payload=payload,
        agent_id=None if agent_id is None else str(agent_id),
    )


def _sync_context(workspace_root: Path, *, actor: str = "system", owner_unit: str = "workspace") -> dict[str, object]:
    return {
        "workspace": workspace_root.name,
        "actor": actor,
        "owner_unit": owner_unit,
    }


def _root_repos(workspace_root: Path, spec: dict[str, object], spec_path: Path,
                verb: str = "sync") -> tuple[dict[str, object], list]:
    """(spec, shared repos). On a moved root the shared repositories are grip.toml's members at HEAD
    (`grip_cli.root_shared_repos`); the spec's own rows stay after them in the returned spec, so a lane still finds
    its source repository by name. Any other root: the spec and its own rows, unchanged."""
    from .grip_cli import root_shared_repos

    repos = root_shared_repos(workspace_root, verb, spec_path)
    if repos is None:
        return spec, list(spec.get("repos", []))
    # A member the spec also names keeps the spec's pin: record_pin takes the store's record and says when they differ.
    own = {str(repo.get("name")): repo for repo in spec.get("repos", [])}
    repos = [{**repo, "pin": own[repo["name"]].get("pin")} if repo["name"] in own else repo for repo in repos]
    names = {repo["name"] for repo in repos}
    rest = [repo for repo in spec.get("repos", []) if str(repo.get("name")) not in names]
    return {**spec, "repos": repos + rest}, repos


def _plan_repo_names(plan: SyncPlan) -> list[str]:
    repo_names: list[str] = []
    for op in plan.operations:
        if op.scope in {"shared_repo", "lane"}:
            repo_names.append(op.subject.split(":")[-1])
    return sorted(dict.fromkeys(repo_names))


def _require_spec(workspace_root: Path) -> Path:
    """Return the spec path; refuse, writing nothing, when the root has no spec to sync from. `run_sync` asks this before it takes its
    lock: the lock lives under .grip/state, so a refusal reached after it left a .grip/ behind, and every later verb
    on that root read the stray directory as a broken store."""
    spec_path = workspace_spec_path(workspace_root)
    # A native root with no spec file is answered by the spec derived from grip.toml (spec_apply.derived_spec_doc).
    if not spec_path.exists() and derived_spec_doc(workspace_root) is None:
        next_step = init_unless_inside_workspace(
            workspace_root,
            f"run {workspace_init_command(workspace_root)} first or create .grip/workspace_spec.toml explicitly",
        )
        raise SystemExit(
            f"workspace spec not found: {spec_path}\n"
            f"{next_step}"
        )
    return spec_path


def build_sync_plan(
    workspace_root: Path, *, dirty_mode: str = "block", probe_remotes: bool = False
) -> SyncPlan:
    """Build the sync plan. ``probe_remotes`` (step 4 of this fix, default OFF)
    runs one ``git ls-remote`` per DISTINCT remote url among the spec's repos
    and turns a refusal into a non-blocking ``remote_unreachable`` issue --
    surfacing it in ``sync status`` before ``sync run`` would hit it mid-way
    through an operation. ``sync run``'s own internal plan-building never
    passes this (it dials the network for real via seed/fetch anyway; a
    second network round trip ahead of that would add nothing)."""
    workspace_root = workspace_root.resolve()
    dirty_mode = _normalize_dirty_mode(dirty_mode)
    spec_path = _require_spec(workspace_root)

    issues: list[SyncIssue] = []
    operations: list[SyncOperation] = []

    issues.extend(_spec_issue_to_sync(issue) for issue in validate_spec(workspace_root))
    if any(item.blocks for item in issues):
        return SyncPlan(
            workspace_root=str(workspace_root),
            spec_path=str(spec_path),
            status=_status_from_issues(issues),
            dirty_mode=dirty_mode,
            dirty_targets=[],
            issues=issues,
            operations=operations,
        )

    spec, shared_repos = _root_repos(workspace_root, load_workspace_spec_doc(workspace_root), spec_path)

    if probe_remotes:
        repos_by_url: dict[str, list[str]] = {}
        for repo in shared_repos:
            repos_by_url.setdefault(str(repo["url"]), []).append(str(repo["name"]))
        for url, repo_names in repos_by_url.items():
            reachable, detail = probe_remote(url)
            if reachable:
                continue
            for repo_name in repo_names:
                issues.append(
                    SyncIssue(
                        level="warning",
                        code="remote_unreachable",
                        scope="shared_repo",
                        subject=repo_name,
                        message=f"remote unreachable for '{repo_name}': {detail or 'ls-remote failed'}",
                        blocks=False,
                        details={"url": url},
                    )
                )

    for repo in shared_repos:
        repo_name = str(repo["name"])
        repo_root = workspace_root / str(repo["path"])
        cache_root = repo_cache_path(workspace_root, repo_name)

        if not cache_root.exists():
            operations.append(
                SyncOperation(
                    kind="seed_repo_cache",
                    scope="repo_cache",
                    subject=repo_name,
                    target_path=str(cache_root),
                    reason="shared repo cache missing",
                    details={"url": str(repo["url"])},
                )
            )
        elif not is_git_dir(cache_root):
            issues.append(
                SyncIssue(
                    level="error",
                    code="cache_path_conflict",
                    scope="repo_cache",
                    subject=repo_name,
                    message=f"repo cache path exists but is not a bare git dir: {cache_root}",
                    blocks=True,
                    path=str(cache_root),
                )
            )
        else:
            operations.append(
                SyncOperation(
                    kind="refresh_repo_cache",
                    scope="repo_cache",
                    subject=repo_name,
                    target_path=str(cache_root),
                    reason="shared repo cache present; refresh remote state",
                    details={"url": str(repo["url"])},
                )
            )

        if not repo_root.exists() or repo_path_state(repo_root) == "empty_placeholder":
            # An empty placeholder is a member NOT materialized yet: the
            # ordinary state of a freshly cloned superproject, planned as a
            # clone exactly like a missing path, not a conflict and not a
            # fetch into a directory that is not a repository.
            operations.append(
                SyncOperation(
                    kind="clone_shared_repo",
                    scope="shared_repo",
                    subject=repo_name,
                    target_path=str(repo_root),
                    reason="shared repo checkout missing"
                    if not repo_root.exists()
                    else "shared repo path holds an unmaterialized placeholder",
                    details={"url": str(repo["url"])},
                )
            )
        elif repo_path_state(repo_root) != "repo_root":
            # The state helper, not is_git_repo: the read-through let a plain
            # directory at the declared shared repo path skip this conflict,
            # and the plan then scheduled a fetch INTO the directory (or,
            # whenever the enclosing repository was dirty, answered a FALSE
            # dirty_shared_repo block, because repo_dirty walked up and read
            # the enclosing repo's state). With the placeholder answered by
            # the branch above, this branch is exactly a present path that is
            # not a repo root and holds something.
            issues.append(
                SyncIssue(
                    level="error",
                    code="shared_repo_path_conflict",
                    scope="shared_repo",
                    subject=repo_name,
                    message=f"shared repo path exists but is not a git repo: {repo_root}",
                    blocks=True,
                    path=str(repo_root),
                )
            )
        else:
            if repo_dirty(repo_root):
                repo_conflicts = conflicting_files(repo_root)
                if dirty_mode == "block":
                    issues.append(
                        SyncIssue(
                            level="error",
                            code="dirty_shared_repo",
                            scope="shared_repo",
                            subject=repo_name,
                            message=f"shared repo has uncommitted changes and blocks sync: {repo_root}",
                            blocks=True,
                            path=str(repo_root),
                            details={"dirty_mode": dirty_mode, "conflicting_files": repo_conflicts},
                        )
                    )
                else:
                    operations.append(
                        SyncOperation(
                            kind="stash_dirty_repo" if dirty_mode == "stash" else "discard_dirty_repo",
                            scope="shared_repo",
                            subject=repo_name,
                            target_path=str(repo_root),
                            reason=f"shared repo is dirty and will be handled via --dirty={dirty_mode}",
                            details={"dirty_mode": dirty_mode},
                        )
                    )
            operations.append(
                SyncOperation(
                    kind="fetch_shared_repo",
                    scope="shared_repo",
                    subject=repo_name,
                    target_path=str(repo_root),
                    reason="fetch remote refs into existing shared repo checkout",
                )
            )
            hooks = load_repo_hooks(repo_root)
            if hooks:
                operations.append(
                    SyncOperation(
                        kind="evaluate_repo_hooks",
                        scope="shared_repo",
                        subject=repo_name,
                        target_path=str(repo_root),
                        reason="repo hook config present; sync must account for lifecycle/policy rules",
                        details={"hook_config": str(repo_root / ".gr2" / "hooks.toml")},
                    )
                )

    for owner_unit, lane_name, lane_doc in _iter_lane_docs(workspace_root):
        if lane_doc.get("_load_error"):
            issues.append(
                SyncIssue(
                    level="error",
                    code="lane_doc_load_failed",
                    scope="lane",
                    subject=f"{owner_unit}/{lane_name}",
                    message=f"failed to load lane metadata: {lane_doc['_load_error']}",
                    blocks=True,
                    path=str(lane_proto.lane_file(workspace_root, owner_unit, lane_name)),
                )
            )
            continue

        lane_root = lane_proto.lane_dir(workspace_root, owner_unit, lane_name)
        active_leases = [
            lease
            for lease in lane_proto.load_lane_leases(workspace_root, owner_unit, lane_name)
            if not lane_proto.is_stale_lease(lease)
        ]
        if active_leases:
            issues.append(
                SyncIssue(
                    level="error",
                    code="lease_blocked_sync",
                    scope="lane",
                    subject=f"{owner_unit}/{lane_name}",
                    message=f"lane has active leases that block sync mutation: {owner_unit}/{lane_name}",
                    blocks=True,
                    path=str(lane_proto.lane_dir(workspace_root, owner_unit, lane_name)),
                    details={
                        "leases": [
                            {"actor": lease["actor"], "mode": lease["mode"], "acquired_at": lease["acquired_at"]}
                            for lease in active_leases
                        ]
                    },
                )
            )

        for repo_name in lane_doc.get("repos", []):
            lane_repo_root = lane_proto.lane_repo_root(workspace_root, owner_unit, lane_name, str(repo_name))
            expected_branch = str(dict(lane_doc.get("branch_map", {})).get(repo_name, ""))
            if not lane_repo_root.exists() or repo_path_state(lane_repo_root) == "empty_placeholder":
                # An empty placeholder is a lane checkout NOT materialized
                # yet: planned exactly like a missing checkout, not a
                # conflict and not a dirty read of a directory that is not a
                # repository.
                operations.append(
                    SyncOperation(
                        kind="materialize_lane_repo",
                        scope="lane",
                        subject=f"{owner_unit}/{lane_name}:{repo_name}",
                        target_path=str(lane_repo_root),
                        reason="lane checkout missing"
                        if not lane_repo_root.exists()
                        else "lane path holds an unmaterialized placeholder",
                        details={"expected_branch": expected_branch},
                    )
                )
                continue
            if repo_path_state(lane_repo_root) != "repo_root":
                # The state helper, not is_git_repo: the read-through let a
                # plain directory at the lane repo path skip this conflict
                # and answered a FALSE dirty_lane_repo block instead
                # (repo_dirty read the enclosing repo's state). With the
                # placeholder answered above, this branch is exactly a
                # present path that is not a repo root and holds something.
                issues.append(
                    SyncIssue(
                        level="error",
                        code="lane_repo_path_conflict",
                        scope="lane",
                        subject=f"{owner_unit}/{lane_name}:{repo_name}",
                        message=f"lane repo path exists but is not a git repo: {lane_repo_root}",
                        blocks=True,
                        path=str(lane_repo_root),
                    )
                )
                continue
            if repo_dirty(lane_repo_root):
                repo_conflicts = conflicting_files(lane_repo_root)
                if dirty_mode == "block":
                    issues.append(
                        SyncIssue(
                            level="error",
                            code="dirty_lane_repo",
                            scope="lane",
                            subject=f"{owner_unit}/{lane_name}:{repo_name}",
                            message=f"lane repo has uncommitted changes and blocks sync: {lane_repo_root}",
                            blocks=True,
                            path=str(lane_repo_root),
                            details={
                                "expected_branch": expected_branch,
                                "dirty_mode": dirty_mode,
                                "conflicting_files": repo_conflicts,
                            },
                        )
                    )
                else:
                    operations.append(
                        SyncOperation(
                            kind="stash_dirty_repo" if dirty_mode == "stash" else "discard_dirty_repo",
                            scope="lane",
                            subject=f"{owner_unit}/{lane_name}:{repo_name}",
                            target_path=str(lane_repo_root),
                            reason=f"lane repo is dirty and will be handled via --dirty={dirty_mode}",
                            details={"expected_branch": expected_branch, "dirty_mode": dirty_mode},
                        )
                    )
            operations.append(
                SyncOperation(
                    kind="inspect_lane_repo_branch",
                    scope="lane",
                    subject=f"{owner_unit}/{lane_name}:{repo_name}",
                    target_path=str(lane_repo_root),
                    reason="lane checkout present; verify branch alignment before any sync run",
                    details={"expected_branch": expected_branch},
                )
            )

    return SyncPlan(
        workspace_root=str(workspace_root),
        spec_path=str(spec_path),
        status=_status_from_issues(issues),
        dirty_mode=dirty_mode,
        dirty_targets=_dirty_targets(issues, operations),
        issues=issues,
        operations=operations,
        spec=spec,
    )


def render_sync_plan(plan: SyncPlan) -> str:
    lines = [
        "SyncPlan",
        f"workspace_root = {plan.workspace_root}",
        f"status = {plan.status}",
        f"dirty_mode = {plan.dirty_mode}",
        f"issue_count = {len(plan.issues)}",
        f"operation_count = {len(plan.operations)}",
    ]
    if plan.dirty_targets:
        lines.append("DIRTY_TARGETS")
        lines.extend(f"- {item}" for item in plan.dirty_targets)
    if plan.issues:
        lines.append("ISSUES")
        for issue in plan.issues:
            subject = f" [{issue.subject}]" if issue.subject else ""
            lines.append(f"- {issue.level}:{issue.code}{subject} {issue.message}")
    if plan.operations:
        lines.append("OPERATIONS")
        for op in plan.operations:
            lines.append(f"- {op.kind} [{op.scope}] {op.subject} -> {op.target_path} ({op.reason})")
    return "\n".join(lines)


def sync_status_payload(workspace_root: Path) -> dict[str, object]:
    return build_sync_plan(workspace_root, probe_remotes=True).as_dict()


def sync_status_json(workspace_root: Path) -> str:
    return json.dumps(sync_status_payload(workspace_root), indent=2)


def _issue_from_exception(op: SyncOperation, exc: BaseException) -> SyncIssue:
    message = str(exc).strip() or f"sync operation failed: {op.kind}"
    return SyncIssue(
        level="error",
        code=f"{op.kind}_failed",
        scope=op.scope,
        subject=op.subject,
        message=message,
        blocks=True,
        path=op.target_path,
        details={"operation": op.kind},
    )


def _execute_operation(workspace_root: Path, spec: dict[str, object], op: SyncOperation) -> str:
    target_path = Path(op.target_path)
    before_sha = current_head_sha(target_path) if op.scope in {"shared_repo", "lane"} and target_path.exists() else None
    if op.kind in {"seed_repo_cache", "refresh_repo_cache"}:
        repo_spec = _find_repo(spec, op.subject)
        cache_path = repo_cache_path(workspace_root, str(repo_spec["name"]))
        repo_root = workspace_root / str(repo_spec["path"])
        # The state helper, not is_git_repo: a plain directory at the
        # declared repo path read as a repository (the enclosing checkout's
        # answer) and was handed to the seed as a local source, which then
        # failed with git's misleading "repository does not exist". Only a
        # real repo root is a usable local source; a placeholder and a plain
        # directory both mean "seed from the url".
        local_source = repo_root if repo_path_state(repo_root) == "repo_root" else None
        created = ensure_repo_cache(str(repo_spec["url"]), cache_path, local_source=local_source)
        _emit_sync_event(
            workspace_root,
            {
                "type": "sync.cache_seeded" if created else "sync.cache_refreshed",
                **_sync_context(workspace_root),
                "repo": op.subject,
                "strategy": SYNC_STRATEGY,
                "cache_path": str(cache_path),
            },
            after_outcome=True,
        )
        if op.kind == "seed_repo_cache":
            return f"seeded repo cache for '{op.subject}' at {cache_path}"
        if created:
            return f"seeded repo cache for '{op.subject}' at {cache_path}"
        return f"refreshed repo cache for '{op.subject}' at {cache_path}"

    if op.kind == "clone_shared_repo":
        repo_spec = _find_repo(spec, op.subject)
        repo_root = workspace_root / str(repo_spec["path"])
        cache_path = repo_cache_path(workspace_root, str(repo_spec["name"]))
        # A root member deleted from the workspace is re-cloned HERE, and cloning
        # straight onto the default tip left it on a commit the root never
        # declared while sync exited 0. On a native root the pin is the store's record, not the spec's copy, which
        # goes stale at the first advance.
        from .lane_downstream import record_pin
        first_materialize = clone_and_pin(
            str(repo_spec["url"]),
            repo_root,
            pin=str(record_pin(workspace_root, repo_spec["name"], repo_spec.get("path"), repo_spec.get("pin")) or ""),
            member=str(repo_spec["name"]),
            reference_repo_root=cache_path,
        )
        _run_materialize_hooks(workspace_root, repo_root, str(repo_spec["name"]), first_materialize, manual_hooks=False)
        after_sha = current_head_sha(repo_root)
        _emit_sync_event(
            workspace_root,
            {
                "type": "sync.repo_updated",
                **_sync_context(workspace_root),
                "repo": op.subject,
                "old_sha": before_sha,
                "new_sha": after_sha,
                "strategy": SYNC_STRATEGY,
                "commits_pulled": commits_between(repo_root, before_sha, after_sha),
            },
            after_outcome=True,
        )
        return f"cloned shared repo '{op.subject}' into {repo_root}"

    if op.kind == "fetch_shared_repo":
        repo_root = Path(op.target_path)
        branch = current_branch(repo_root) or "main"
        tracking_ref = f"origin/{branch}"
        from .gitops import git as _git_cmd
        proc = _git_cmd(repo_root, "rev-parse", "--verify", tracking_ref)
        old_ref = proc.stdout.strip() if proc.returncode == 0 else None
        fetch_repo(repo_root)
        proc = _git_cmd(repo_root, "rev-parse", "--verify", tracking_ref)
        new_ref = proc.stdout.strip() if proc.returncode == 0 else None

        # A CLEAN, non-diverged checkout fast-forwards to the
        # tracking ref -- fetch alone leaves a "green sync" desk stale on
        # code. Divergence (ahead>0, local commits origin lacks) is reported
        # and the checkout is NEVER force-moved; dirty is a defensive guard
        # only (stash_dirty_repo already ran ahead of this op in the plan).
        ahead, behind = ahead_behind(repo_root, tracking_ref) if new_ref else (0, 0)
        fast_forwarded = False
        if new_ref and ahead == 0 and behind > 0 and not repo_dirty(repo_root):
            fast_forwarded = fast_forward_to(repo_root, tracking_ref)

        _emit_sync_event(
            workspace_root,
            {
                "type": "sync.repo_fetched",
                **_sync_context(workspace_root),
                "repo": op.subject,
                "old_ref": old_ref,
                "new_ref": new_ref,
                "ahead": ahead,
                "behind": behind,
                "fast_forwarded": fast_forwarded,
            },
            after_outcome=True,
        )
        if fast_forwarded:
            return f"fetched and fast-forwarded shared repo '{op.subject}' ({behind} commit(s))"
        if ahead > 0:
            return (
                f"fetched remote refs for shared repo '{op.subject}'; "
                f"local branch diverged (ahead {ahead}, behind {behind}), left untouched"
            )
        return f"fetched remote refs for shared repo '{op.subject}'"

    if op.kind == "evaluate_repo_hooks":
        repo_root = Path(op.target_path)
        hooks = load_repo_hooks(repo_root)
        if hooks:
            return f"validated repo hooks for '{op.subject}'"
        return f"no repo hooks for '{op.subject}'"

    if op.kind == "materialize_lane_repo":
        owner_and_lane, repo_name = op.subject.split(":", 1)
        owner_unit, lane_name = owner_and_lane.split("/", 1)
        repo_spec = _find_repo(spec, repo_name)
        source_repo_root = workspace_root / str(repo_spec["path"])
        target_repo_root = Path(op.target_path)
        expected_branch = str(op.details.get("expected_branch", ""))
        first_materialize = ensure_lane_checkout(
            source_repo_root=source_repo_root,
            target_repo_root=target_repo_root,
            branch=expected_branch,
            workspace_root=workspace_root,
            cache_root=repo_cache_path(workspace_root, repo_name),
        )
        _run_materialize_hooks(workspace_root, target_repo_root, repo_name, first_materialize, manual_hooks=False)
        after_sha = current_head_sha(target_repo_root)
        _emit_sync_event(
            workspace_root,
            {
                "type": "sync.repo_updated",
                **_sync_context(workspace_root, owner_unit=owner_unit),
                "repo": repo_name,
                "old_sha": before_sha,
                "new_sha": after_sha,
                "strategy": SYNC_STRATEGY,
                "commits_pulled": commits_between(target_repo_root, before_sha, after_sha),
            },
            after_outcome=True,
        )
        return f"materialized lane repo '{op.subject}' at {target_repo_root}"

    if op.kind == "inspect_lane_repo_branch":
        expected_branch = str(op.details.get("expected_branch", "")).strip()
        repo_root = Path(op.target_path)
        actual_branch = current_branch(repo_root)
        if expected_branch and actual_branch != expected_branch:
            raise SystemExit(
                f"lane repo branch mismatch for {op.subject}: expected {expected_branch}, found {actual_branch}"
            )
        return f"verified lane branch for '{op.subject}' ({actual_branch or '-'})"

    if op.kind == "stash_dirty_repo":
        repo_root = Path(op.target_path)
        if stash_if_dirty(repo_root, f"gr2 sync auto-stash: {op.subject}"):
            _emit_sync_event(
                workspace_root,
                {
                    "type": "sync.repo_skipped",
                    **_sync_context(workspace_root),
                    "repo": op.subject.split(":")[-1],
                    "reason": "dirty_stashed",
                },
                after_outcome=True,
            )
            return f"stashed dirty repo state for '{op.subject}'"
        return f"repo already clean for '{op.subject}'"

    if op.kind == "discard_dirty_repo":
        repo_root = Path(op.target_path)
        if discard_if_dirty(repo_root):
            _emit_sync_event(
                workspace_root,
                {
                    "type": "sync.repo_skipped",
                    **_sync_context(workspace_root),
                    "repo": op.subject.split(":")[-1],
                    "reason": "dirty_discarded",
                },
                after_outcome=True,
            )
            return f"discarded dirty repo state for '{op.subject}'"
        return f"repo already clean for '{op.subject}'"

    raise SystemExit(f"unsupported sync operation kind: {op.kind}")


def _acquire_sync_lock(workspace_root: Path):
    lock_path = _sync_lock_file(workspace_root)
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    lock_fh = lock_path.open("a+", encoding="utf-8")
    try:
        fcntl.flock(lock_fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        lock_fh.close()
        return None
    return lock_fh


def _release_sync_lock(lock_fh) -> None:
    if lock_fh is None:
        return
    fcntl.flock(lock_fh.fileno(), fcntl.LOCK_UN)
    lock_fh.close()


def run_sync(workspace_root: Path, *, dirty_mode: str = "block") -> SyncResult:
    workspace_root = workspace_root.resolve()
    dirty_mode = _normalize_dirty_mode(dirty_mode)
    operation_id = _operation_id()
    started_at = time.monotonic()
    _require_spec(workspace_root)
    lock_fh = _acquire_sync_lock(workspace_root)
    if lock_fh is None:
        blocked_issue = SyncIssue(
            level="error",
            code="sync_lock_held",
            scope="workspace",
            subject=str(workspace_root),
            message="another sync run currently holds the workspace lock",
            blocks=True,
            path=str(_sync_lock_file(workspace_root)),
            details={"operation_id": operation_id},
        )
        _emit_sync_event(
            workspace_root,
            {
                "type": "sync.conflict",
                **_sync_context(workspace_root),
                "reason": "lock_held",
                "repo": workspace_root.name,
            },
        )
        _emit_sync_event(
            workspace_root,
            {
                "type": "sync.completed",
                **_sync_context(workspace_root),
                "status": "blocked",
                "repos_updated": 0,
                "repos_skipped": 0,
                "repos_failed": 1,
                "duration_ms": int((time.monotonic() - started_at) * 1000),
            },
        )
        return SyncResult(
            workspace_root=str(workspace_root),
            status="blocked",
            plan_status="blocked",
            dirty_mode=dirty_mode,
            dirty_targets=[],
            applied=[],
            blocked=[blocked_issue],
            failures=[],
            rollback_contract=SYNC_ROLLBACK_CONTRACT,
            operation_id=operation_id,
        )

    try:
        plan = build_sync_plan(workspace_root, dirty_mode=dirty_mode)
        _emit_sync_event(
            workspace_root,
            {
                "type": "sync.started",
                **_sync_context(workspace_root),
                "repos": _plan_repo_names(plan),
                "strategy": SYNC_STRATEGY,
            },
        )
    except Exception:
        _release_sync_lock(lock_fh)
        raise
    blocked = [issue for issue in plan.issues if issue.blocks]
    if blocked:
        try:
            for issue in blocked:
                if issue.code == "lease_blocked_sync":
                    _emit_sync_event(
                        workspace_root,
                        {
                            "type": "sync.conflict",
                            **_sync_context(workspace_root, owner_unit=issue.subject.split("/", 1)[0]),
                            "reason": "active_lease",
                            "repo": issue.subject,
                            "conflicting_files": [],
                        },
                    )
                elif issue.code in {"dirty_shared_repo", "dirty_lane_repo"} and issue.details.get(
                    "conflicting_files"
                ):
                    repo_name = issue.subject.split(":")[-1]
                    _emit_sync_event(
                        workspace_root,
                        {
                            "type": "sync.conflict",
                            **_sync_context(
                                workspace_root,
                                owner_unit=(
                                    issue.subject.split("/", 1)[0]
                                    if issue.scope == "lane"
                                    else "workspace"
                                ),
                            ),
                            "repo": repo_name,
                            "conflicting_files": list(issue.details.get("conflicting_files", [])),
                        },
                    )
            _emit_sync_event(
                workspace_root,
                {
                    "type": "sync.completed",
                    **_sync_context(workspace_root),
                    "status": "blocked",
                    "repos_updated": 0,
                    "repos_skipped": 0,
                    "repos_failed": len(blocked),
                    "duration_ms": int((time.monotonic() - started_at) * 1000),
                },
            )
        except Exception:
            _release_sync_lock(lock_fh)
            raise
        _release_sync_lock(lock_fh)
        return SyncResult(
            workspace_root=str(workspace_root),
            status="blocked",
            plan_status=plan.status,
            dirty_mode=dirty_mode,
            dirty_targets=list(plan.dirty_targets),
            applied=[],
            blocked=blocked,
            failures=[],
            rollback_contract=SYNC_ROLLBACK_CONTRACT,
            operation_id=operation_id,
        )

    spec = plan.spec
    applied: list[str] = []
    failures: list[SyncIssue] = []
    try:
        for op in plan.operations:
            try:
                applied.append(_execute_operation(workspace_root, spec, op))
            except Exception as exc:
                failures.append(_issue_from_exception(op, exc))
                break

        if applied:
            _record_apply_state(workspace_root, applied)

        status = "success"
        if failures and applied:
            status = "partial_failure"
        elif failures:
            status = "failed"

        _emit_sync_event(
            workspace_root,
            {
                "type": "sync.completed",
                **_sync_context(workspace_root),
                "status": status,
                "repos_updated": sum(1 for op in plan.operations if op.kind in {"clone_shared_repo", "materialize_lane_repo"}),
                "repos_skipped": sum(1 for op in plan.operations if op.kind in {"stash_dirty_repo", "discard_dirty_repo"}),
                "repos_failed": len(failures),
                "duration_ms": int((time.monotonic() - started_at) * 1000),
            },
            after_outcome=True,
        )

        return SyncResult(
            workspace_root=str(workspace_root),
            status=status,
            plan_status=plan.status,
            dirty_mode=dirty_mode,
            dirty_targets=list(plan.dirty_targets),
            applied=applied,
            blocked=[],
            failures=failures,
            rollback_contract=SYNC_ROLLBACK_CONTRACT,
            operation_id=operation_id,
        )
    finally:
        _release_sync_lock(lock_fh)


def render_sync_result(result: SyncResult) -> str:
    lines = [
        "SyncResult",
        f"workspace_root = {result.workspace_root}",
        f"status = {result.status}",
        f"plan_status = {result.plan_status}",
        f"dirty_mode = {result.dirty_mode}",
        f"operation_id = {result.operation_id or '-'}",
        f"applied_count = {len(result.applied)}",
        f"failure_count = {len(result.failures)}",
    ]
    if result.dirty_targets:
        lines.append("DIRTY_TARGETS")
        lines.extend(f"- {item}" for item in result.dirty_targets)
    if result.applied:
        lines.append("APPLIED")
        lines.extend(f"- {item}" for item in result.applied)
    if result.blocked:
        lines.append("BLOCKED")
        lines.extend(f"- {item.code}: {item.message}" for item in result.blocked)
    if result.failures:
        lines.append("FAILURES")
        lines.extend(f"- {item.code}: {item.message}" for item in result.failures)
    lines.append(f"rollback_contract = {result.rollback_contract}")
    return "\n".join(lines)
