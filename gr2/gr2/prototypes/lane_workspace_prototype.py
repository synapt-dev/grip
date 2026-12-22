#!/usr/bin/env python3
"""Prototype lane metadata, execution planning, and shared scratchpads for gr2.

This prototype does not mutate git state. It explores three UX questions:

1. are lane records legible enough to guide multi-repo work?
2. can lightweight shared scratchpads fill the collaboration gap without
   violating private-workspace rules?
3. can the tool tell the user what to do next instead of forcing them to infer
   the workflow?
"""

from __future__ import annotations

import argparse
import contextlib
import contextvars
import copy
import dataclasses
import fcntl
import json
import os
import re
import shlex
import sys
import tempfile
import time
import tomllib
from datetime import UTC, datetime, timedelta
from pathlib import Path

import tomli_w
from gr2.prototypes.jsonl_store import (
    JsonlRead,
    append_jsonl,
    read_jsonl,
    warn_unreadable,
)
from gr2.python_cli import gitops
from gr2.python_cli import review as _review
from gr2.python_cli import push as _push
from gr2.python_cli import review_records as _records
from gr2.python_cli.layout import grip_dir as _layout_grip_dir

LANE_SCHEMA_VERSION = 1
SCRATCHPAD_SCHEMA_VERSION = 1
MAX_PORTABLE_COMPONENT_BYTES = 255


def serialize_toml(document: dict[str, object]) -> str:
    """Serialize structured data without interpolating values into TOML source."""
    return tomli_w.dumps(document)


def validate_lane_path_component(value: str, field: str) -> None:
    """Require one portable path component while allowing TOML-significant text."""
    try:
        encoded_length = len(value.encode("utf-8"))
    except UnicodeEncodeError:
        encoded_length = MAX_PORTABLE_COMPONENT_BYTES + 1
    invalid = (
        not value
        or len(value) > 128
        or encoded_length > MAX_PORTABLE_COMPONENT_BYTES
        or value != value.strip()
        or value in {".", ".."}
        or "/" in value
        or "\\" in value
        or any(ord(char) < 32 or ord(char) == 127 for char in value)
    )
    if invalid:
        raise SystemExit(
            f"invalid {field}: expected 1-128 characters and at most "
            f"{MAX_PORTABLE_COMPONENT_BYTES} UTF-8 bytes forming one path component; "
            "no separators, control characters, dot components, or outer whitespace"
        )


@dataclasses.dataclass
class LaneMetadata:
    schema_version: int
    lane_name: str
    owner_unit: str
    agent_id: str | None
    lane_type: str
    repos: list[str]
    branch_map: dict[str, str]
    pr_associations: list[str]
    shared_context_roots: list[str]
    private_context_roots: list[str]
    exec_defaults: dict[str, object]
    creation_source: str
    shared_with: list[str]
    handoff_source: dict[str, str] | None
    # By design, lane_kind is required on every
    # lane document so a reader never infers the reconstruction guarantee. A
    # "materialized" lane holds an isolated clone pinned at a head; a "bound"
    # lane is a label on the author's own existing worktree (single-repo only),
    # honest under the clean-tree/HEAD guard bind re-checks. bound_worktree is
    # the resolved worktree path, present only for bound lanes. bound_head is the
    # worktree HEAD recorded at create time — the drift baseline a review bind on a
    # bound lane re-checks against (a moved HEAD or a dirty tree refuses).
    lane_kind: str = "materialized"
    bound_worktree: str | None = None
    bound_head: str | None = None
    # Absent on older materialized lanes: their checkout stays beside lane.toml.
    checkout_root: str | None = None
    # The fork base: the per-repo coordinate the lane
    # forked from on its integration branch, recorded ONCE at create and never
    # recomputed. Each entry is {branch: <integration branch, e.g. dev>, sha: <its
    # tip when the lane was cut>}. The reproduction paths (workspace snapshot,
    # review bind) read `base` from here; a lane with no entry reads base as
    # unknown (explicit), never HEAD^. Recorded, not derived: the caller that knows
    # the integration tip (materialization) supplies it; create_lane only stores it.
    fork_base: dict[str, dict[str, str]] = dataclasses.field(default_factory=dict)

    def as_toml(self) -> str:
        document: dict[str, object] = {
            "schema_version": self.schema_version,
            "lane_name": self.lane_name,
            "owner_unit": self.owner_unit,
            "agent_id": self.agent_id or "",
            "lane_type": self.lane_type,
            "lane_kind": self.lane_kind,
            "creation_source": self.creation_source,
            "repos": self.repos,
            "shared_with": self.shared_with,
            "branch_map": dict(sorted(self.branch_map.items())),
            "context": {
                "shared_roots": self.shared_context_roots,
                "private_roots": self.private_context_roots,
            },
            "exec_defaults": self.exec_defaults,
        }
        if self.bound_worktree is not None:
            document["bound_worktree"] = self.bound_worktree
        if self.bound_head is not None:
            document["bound_head"] = self.bound_head
        if self.checkout_root is not None:
            document["checkout_root"] = self.checkout_root
        if self.fork_base:
            document["fork_base"] = {
                repo: {"branch": entry["branch"], "sha": entry["sha"]}
                for repo, entry in sorted(self.fork_base.items())
            }
        if self.pr_associations:
            document["pr_associations"] = [{"ref": ref} for ref in self.pr_associations]
        if self.handoff_source:
            document["handoff"] = self.handoff_source
        return serialize_toml(document)


@dataclasses.dataclass
class SharedScratchpad:
    schema_version: int
    name: str
    kind: str
    purpose: str
    participants: list[str]
    linked_refs: list[str]
    lifecycle: str
    creation_source: str
    docs_root: str
    notes_root: str
    context_root: str
    created_at: str
    updated_at: str

    def as_toml(self) -> str:
        return serialize_toml(
            {
                "schema_version": self.schema_version,
                "name": self.name,
                "kind": self.kind,
                "purpose": self.purpose,
                "lifecycle": self.lifecycle,
                "creation_source": self.creation_source,
                "created_at": self.created_at,
                "updated_at": self.updated_at,
                "participants": self.participants,
                "linked_refs": self.linked_refs,
                "paths": {
                    "docs_root": self.docs_root,
                    "notes_root": self.notes_root,
                    "context_root": self.context_root,
                },
            }
        )


@dataclasses.dataclass(frozen=True)
class LaneTransitionOutcome:
    """One authoritative result for a lane state transition.

    The prototype CLI and the Typer CLI both render this result.  Neither is
    allowed to infer success from a path print while the state writer reports a
    different outcome.
    """

    action: str
    owner_unit: str
    previous_lane: str | None
    current_lane: str | None
    state_path: Path
    status: str = "ok"
    repo_paths: dict[str, str] = dataclasses.field(default_factory=dict)

    @property
    def exit_code(self) -> int:
        return 0 if self.status == "ok" else 1

    def as_dict(self) -> dict[str, object]:
        return {
            "status": self.status,
            "action": self.action,
            "owner_unit": self.owner_unit,
            "previous_lane": self.previous_lane,
            "current_lane": self.current_lane,
            "state_path": str(self.state_path),
            "repo_paths": dict(self.repo_paths),
        }


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Prototype gr2 lanes + shared scratchpads")
    sub = parser.add_subparsers(dest="command", required=True)

    create = sub.add_parser("create-lane")
    create.add_argument("workspace_root", type=Path)
    create.add_argument("owner_unit")
    create.add_argument("lane_name")
    create.add_argument("--type", default="feature")
    create.add_argument("--repos", required=True, help="comma-separated repo names")
    create.add_argument(
        "--branch",
        required=True,
        help="default branch or repo=branch mappings separated by commas",
    )
    create.add_argument("--source", default="manual")
    create.add_argument(
        "--command",
        dest="default_commands",
        action="append",
        default=[],
        help="default lane command",
    )

    review = sub.add_parser("create-review-lane")
    review.add_argument("workspace_root", type=Path)
    review.add_argument("owner_unit")
    review.add_argument("repo")
    review.add_argument("pr_number", type=int)
    review.add_argument("--lane-name")
    review.add_argument("--branch")

    share_lane = sub.add_parser("share-lane")
    share_lane.add_argument("workspace_root", type=Path)
    share_lane.add_argument("owner_unit")
    share_lane.add_argument("lane_name")
    share_lane.add_argument("target_unit")

    continuation = sub.add_parser("create-continuation-lane")
    continuation.add_argument("workspace_root", type=Path)
    continuation.add_argument("source_owner_unit")
    continuation.add_argument("source_lane_name")
    continuation.add_argument("target_unit")
    continuation.add_argument("target_lane_name")

    handoff = sub.add_parser("plan-handoff")
    handoff.add_argument("workspace_root", type=Path)
    handoff.add_argument("source_owner_unit")
    handoff.add_argument("source_lane_name")
    handoff.add_argument("target_unit")
    handoff.add_argument("--mode", choices=["shared", "continuation"], required=True)
    handoff.add_argument("--target-lane-name")
    handoff.add_argument("--json", action="store_true")

    show = sub.add_parser("show-lane")
    show.add_argument("workspace_root", type=Path)
    show.add_argument("owner_unit")
    show.add_argument("lane_name")

    lane_list = sub.add_parser("list-lanes")
    lane_list.add_argument("workspace_root", type=Path)
    lane_list.add_argument("--owner-unit")

    next_step = sub.add_parser("next-step")
    next_step.add_argument("workspace_root", type=Path)
    next_step.add_argument("owner_unit")
    next_step.add_argument("lane_name")

    plan = sub.add_parser("plan-exec")
    plan.add_argument("workspace_root", type=Path)
    plan.add_argument("owner_unit")
    plan.add_argument("lane_name")
    plan.add_argument("command_text")
    plan.add_argument("--repos", help="optional comma-separated repo subset")
    plan.add_argument("--json", action="store_true")

    enter = sub.add_parser("enter-lane")
    enter.add_argument("workspace_root", type=Path)
    enter.add_argument("owner_unit")
    enter.add_argument("lane_name")
    enter.add_argument(
        "--actor", required=True, help="actor label, e.g. human:layne or agent:atlas"
    )
    enter.add_argument("--notify-channel", action="store_true")
    enter.add_argument("--recall", action="store_true")

    exit_lane = sub.add_parser("exit-lane")
    exit_lane.add_argument("workspace_root", type=Path)
    exit_lane.add_argument("owner_unit")
    exit_lane.add_argument("--actor", required=True)
    exit_lane.add_argument("--notify-channel", action="store_true")
    exit_lane.add_argument("--recall", action="store_true")

    current = sub.add_parser("current-lane")
    current.add_argument("workspace_root", type=Path)
    current.add_argument("owner_unit")
    current.add_argument("--json", action="store_true")

    history = sub.add_parser("lane-history")
    history.add_argument("workspace_root", type=Path)
    history.add_argument("owner_unit")
    history.add_argument("--json", action="store_true")

    lease = sub.add_parser("acquire-lane-lease")
    lease.add_argument("workspace_root", type=Path)
    lease.add_argument("owner_unit")
    lease.add_argument("lane_name")
    lease.add_argument("--actor", required=True)
    lease.add_argument("--mode", choices=["edit", "exec", "review"], required=True)
    lease.add_argument(
        "--ttl-seconds",
        type=int,
        default=900,
        help="lease TTL in seconds before it is considered stale",
    )
    lease.add_argument(
        "--force",
        action="store_true",
        help="break conflicting stale leases with a warning",
    )

    release = sub.add_parser("release-lane-lease")
    release.add_argument("workspace_root", type=Path)
    release.add_argument("owner_unit")
    release.add_argument("lane_name")
    release.add_argument("--actor", required=True)

    show_leases = sub.add_parser("show-lane-leases")
    show_leases.add_argument("workspace_root", type=Path)
    show_leases.add_argument("owner_unit")
    show_leases.add_argument("lane_name")
    show_leases.add_argument("--json", action="store_true")

    scratch = sub.add_parser("create-shared-scratchpad")
    scratch.add_argument("workspace_root", type=Path)
    scratch.add_argument("name")
    scratch.add_argument("--kind", default="doc")
    scratch.add_argument("--purpose", required=True)
    scratch.add_argument("--participant", action="append", default=[])
    scratch.add_argument("--ref", action="append", default=[])
    scratch.add_argument("--source", default="manual")

    scratch_show = sub.add_parser("show-shared-scratchpad")
    scratch_show.add_argument("workspace_root", type=Path)
    scratch_show.add_argument("name")

    scratch_list = sub.add_parser("list-shared-scratchpads")
    scratch_list.add_argument("workspace_root", type=Path)

    scratch_audit = sub.add_parser("audit-shared-scratchpads")
    scratch_audit.add_argument("workspace_root", type=Path)
    scratch_audit.add_argument(
        "--stale-days",
        type=int,
        default=7,
        help="mark scratchpads as stale when untouched for this many days",
    )

    promote = sub.add_parser("plan-promote-scratchpad")
    promote.add_argument("workspace_root", type=Path)
    promote.add_argument("name")
    promote.add_argument("--target-repo", required=True)
    promote.add_argument("--target-path", required=True)
    promote.add_argument("--owner-unit", required=True)
    promote.add_argument("--lane", help="optional lane that should carry the promotion")

    recommend = sub.add_parser("recommend-surface")
    recommend.add_argument("--kind", choices=["code", "doc", "review", "planning"], required=True)
    recommend.add_argument("--collaborative", action="store_true")
    recommend.add_argument("--formal-review", action="store_true")
    recommend.add_argument("--repos", type=int, default=1)
    recommend.add_argument("--shared-draft", action="store_true")

    review_check = sub.add_parser("check-review-requirements")
    review_check.add_argument("workspace_root", type=Path)
    review_check.add_argument("repo")
    review_check.add_argument("pr_number", type=int)
    review_check.add_argument("--json", action="store_true")

    return parser.parse_args()


def lane_state_root(workspace_root: Path) -> Path:
    """The one home for workspace lane state.

    Lane state is grip plumbing: it lives beside the rest of the lane control
    plane under ``.grip/state/`` -- the same tree that already holds
    ``current_lane``, ``lane_transitions``, ``lane_creation`` and the lease
    locks. The historical ``workspace_root/agents/`` location for lane metadata
    has been replaced by this state owner. Physical agent homes and checkouts
    remain separate coordinates, including their visible ``agents/`` locations.
    Every path that reaches into lane metadata funnels through this owner.

    Deliberately NOT ``.grip/lanes``:
    the boundary test (``test_oss_gr2_has_no_external_lane_envelope_reader``)
    reserves the ``.grip/lanes`` fragment; records go beside the control plane
    at ``.grip/state/lanes`` instead.
    """
    return workspace_root / ".grip" / "state" / "lanes"


def lane_dir(workspace_root: Path, owner_unit: str, lane_name: str) -> Path:
    return lane_state_root(workspace_root) / owner_unit / lane_name


def lane_checkout_root(workspace_root: Path, owner_unit: str, lane_name: str) -> Path:
    """Recorded physical location, never inferred from directories that happen to exist."""
    from gr2.python_cli.spec_apply import canonicalize_workspace_path, MaterializationPlanError

    doc = load_lane_doc(workspace_root, owner_unit, lane_name)
    kind = doc.get("lane_kind", "materialized")
    if kind == "bound":
        if "checkout_root" in doc or not isinstance(doc.get("bound_worktree"), str) or not doc["bound_worktree"]:
            raise SystemExit("bound lane needs its explicit bound_worktree and no checkout_root")
        # A relative path would resolve against the process CWD, not the workspace; create --bind writes it absolute.
        if not Path(doc["bound_worktree"]).is_absolute():
            raise SystemExit(f"bound lane {owner_unit}/{lane_name} needs an absolute bound_worktree, "
                             f"not {doc['bound_worktree']!r}")
        return Path(doc["bound_worktree"]).resolve()
    if kind not in {"materialized", "review-ephemeral"} or doc.get("bound_worktree") is not None:
        raise SystemExit("invalid or conflicting lane checkout coordinates")
    if "checkout_root" not in doc:
        return lane_dir(workspace_root, owner_unit, lane_name)
    value = doc["checkout_root"]
    if not isinstance(value, str) or not value:
        raise SystemExit("lane checkout_root must be a nonempty workspace-relative path")
    try:
        return canonicalize_workspace_path(workspace_root, value, field_name="lane.checkout_root")
    except MaterializationPlanError as exc:
        raise SystemExit(str(exc)) from exc


def lane_repo_root(workspace_root: Path, owner_unit: str, lane_name: str, repo: str) -> Path:
    doc = load_lane_doc(workspace_root, owner_unit, lane_name)
    if repo not in doc.get("repos", []):
        raise SystemExit(f"repo is not in lane: {repo}")
    root = lane_checkout_root(workspace_root, owner_unit, lane_name)
    members = native_lane_members(workspace_root, doc)
    if members is not None:
        member = next((m for m in members if m["name"] == repo), None)
        if member is None:
            raise SystemExit(f"repo is not in selected lane workspace commit: {repo}")
        return root / member["path"]
    return root if doc.get("lane_kind") == "bound" else root / "repos" / repo


def lane_file(workspace_root: Path, owner_unit: str, lane_name: str) -> Path:
    return lane_dir(workspace_root, owner_unit, lane_name) / "lane.toml"


def shared_scratchpad_dir(workspace_root: Path, name: str) -> Path:
    return workspace_root / "shared" / "scratchpads" / name


def shared_scratchpad_file(workspace_root: Path, name: str) -> Path:
    return shared_scratchpad_dir(workspace_root, name) / "scratchpad.toml"


def current_lane_file(workspace_root: Path, owner_unit: str) -> Path:
    return workspace_root / ".grip" / "state" / "current_lane" / f"{owner_unit}.json"


def lane_transition_lock_file(workspace_root: Path, owner_unit: str) -> Path:
    """One unit-scoped lock covers complete enter/exit metadata transitions."""
    return workspace_root / ".grip" / "state" / "lane_transitions" / f"{owner_unit}.lock"


def lane_creation_lock_file(workspace_root: Path, owner_unit: str, lane_name: str) -> Path:
    return workspace_root / ".grip" / "state" / "lane_creation" / owner_unit / f"{lane_name}.lock"


def scratchpad_creation_lock_file(workspace_root: Path, name: str) -> Path:
    return workspace_root / ".grip" / "state" / "scratchpad_creation" / f"{name}.lock"


@contextlib.contextmanager
def exclusive_lock(path: Path):
    """Lock a complete read/modify/write scope, releasing on every path."""
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a+", encoding="utf-8") as handle:
        fcntl.flock(handle.fileno(), fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(handle.fileno(), fcntl.LOCK_UN)


def atomic_replace_text(path: Path, content: str) -> None:
    """Publish complete metadata bytes or retain the preceding file."""
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, temporary_name = tempfile.mkstemp(prefix=f".{path.name}.", dir=path.parent)
    temporary = Path(temporary_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(content)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary, path)
    finally:
        if temporary.exists():
            temporary.unlink()


def lane_leases_file(workspace_root: Path, owner_unit: str, lane_name: str) -> Path:
    return lane_dir(workspace_root, owner_unit, lane_name) / "leases.json"


def lane_leases_lock_file(workspace_root: Path, owner_unit: str, lane_name: str) -> Path:
    return lane_dir(workspace_root, owner_unit, lane_name) / "leases.lock"


def workspace_edit_leases_lock_file(workspace_root: Path) -> Path:
    return workspace_root / ".grip" / "state" / "workspace_edit_leases.lock"


def shared_lane_access_file(workspace_root: Path, owner_unit: str, lane_name: str) -> Path:
    return (
        workspace_root / ".grip" / "state" / "shared_lane_access" / owner_unit / f"{lane_name}.json"
    )


def events_dir(workspace_root: Path) -> Path:
    return workspace_root / ".grip" / "events"


def lane_events_file(workspace_root: Path) -> Path:
    return events_dir(workspace_root) / "lane_events.jsonl"


def recall_lane_events_file(workspace_root: Path) -> Path:
    return events_dir(workspace_root) / "recall_lane_history.jsonl"


class WorkspaceSpecMissing(SystemExit):
    """The root has no `.grip/workspace_spec.toml`. A SystemExit, so every verb that reaches the seam refuses in one
    line with exit 1, under the console script and under a test runner alike, with no handler at each call site; and
    so a caller that degrades on a missing spec (`except SystemExit`, as commit does) keeps working. Before, the bare
    open raised FileNotFoundError, a traceback on a native root and on a gr1 desk not yet adopted."""


def load_workspace_spec(workspace_root: Path) -> dict:
    """The one spec loader (`spec_apply.load_workspace_spec_doc`): a spec file when the root has one, else the spec
    derived from a native root's grip.toml, else the named WorkspaceSpecMissing refusal. Delegated, not copied, so the
    two seams cannot disagree about a root."""
    from gr2.python_cli.spec_apply import load_workspace_spec_doc

    return load_workspace_spec_doc(workspace_root)


def find_unit_spec(workspace_root: Path, owner_unit: str) -> dict:
    spec = load_workspace_spec(workspace_root)
    for unit in spec.get("units", []):
        if unit.get("name") == owner_unit:
            return unit
    from gr2.python_cli.spec_apply import workspace_spec_path

    if not workspace_spec_path(workspace_root).exists():
        # A derived spec (no spec FILE: grip.toml is the record) declares no units, so every unit works over every
        # member, as the unit a spec file was once written for would have.
        return {"name": owner_unit, "path": f"agents/{owner_unit}/home", "repos": [r["name"] for r in spec.get("repos", [])]}
    raise SystemExit(f"unit not found in workspace spec: {owner_unit}")


# One command's lane reads, shared by its call path: None outside a `lane_read_scope`, so nothing is
# kept between commands (the test suite runs many in one process).
_lane_reads: contextvars.ContextVar[dict | None] = contextvars.ContextVar("gr2_lane_reads", default=None)


@contextlib.contextmanager
def lane_read_scope():
    """Read each lane record and native member set once for the enclosed command.

    A lane record is keyed by its text, so a rewrite inside the scope is read fresh; native members are
    keyed by the lane root alone, so a scope must not move a native lane root's HEAD."""
    if _lane_reads.get() is not None:
        yield
        return
    token = _lane_reads.set({})
    try:
        yield
    finally:
        _lane_reads.reset(token)


def load_lane_doc(workspace_root: Path, owner_unit: str, lane_name: str) -> dict:
    path = lane_file(workspace_root, owner_unit, lane_name)
    if not path.exists():
        raise SystemExit(f"lane not found: {owner_unit}/{lane_name}")
    text = path.read_text()
    reads = _lane_reads.get()
    key = ("doc", str(path), text)
    if reads is not None and key in reads:
        return copy.deepcopy(reads[key])
    doc = _load_lane_doc_text(workspace_root, owner_unit, lane_name, text)
    if reads is not None:
        reads[key] = copy.deepcopy(doc)
    return doc


def _load_lane_doc_text(workspace_root: Path, owner_unit: str, lane_name: str, text: str) -> dict:
    doc = tomllib.loads(text)
    members = native_lane_members(workspace_root, doc)
    if members is not None:
        doc["repos"] = [m["name"] for m in members]
        old_map = doc.get("branch_map", {})
        doc["branch_map"] = {m["name"]: old_map.get(m["name"], lane_name) for m in members}
    # Refused at the load, so every reader of branch_map gets it: a value reaches `git checkout` as the branch.
    for repo, branch in dict(doc.get("branch_map", {})).items():
        refusal = gitops.branch_name_refusal(branch)
        if refusal is not None:
            raise SystemExit(f"lane {owner_unit}/{lane_name} branch_map[{repo!r}]: {refusal}")
    return doc


def native_lane_members(workspace_root: Path, doc: dict) -> list[dict[str, str]] | None:
    """A native lane's current root commit owns its children. Legacy lanes stay unchanged."""
    from gr2.python_cli.spec_apply import canonicalize_workspace_path

    if doc.get("lane_kind", "materialized") != "materialized" or not doc.get("checkout_root"):
        return None
    root = canonicalize_workspace_path(workspace_root, doc["checkout_root"], field_name="lane.checkout_root")
    if not (root / ".git").exists():
        return None
    reads = _lane_reads.get()
    key = ("native", str(root))
    if reads is not None and key in reads:
        return copy.deepcopy(reads[key])
    members = _read_native_lane_members(root)
    if reads is not None:
        reads[key] = copy.deepcopy(members)
    return members


def _read_native_lane_members(root: Path) -> list[dict[str, str]]:
    from gr2.python_cli import grip_cli

    top = gitops.git(root, "rev-parse", "--show-toplevel")
    if top.returncode or Path(top.stdout.strip()).resolve() != root.resolve():
        raise SystemExit(f"native lane root is not its own Git checkout: {root}")
    head = gitops.current_head_sha(root)
    try:
        return grip_cli._native_members(root, head)
    except grip_cli.NativeStoreRefusal as exc:
        print(exc, file=sys.stderr)
        raise SystemExit(exc.code) from None


def record_fork_base(
    workspace_root: Path, owner_unit: str, lane_name: str, fork_base: dict[str, dict[str, str]]
) -> None:
    """Record the fork base (the materialization point) into an existing lane doc.

    ``create_lane`` records ONLY the fork base the caller supplies
    (record, do not derive). The CLI `lane create` clones each repo at its
    branch AFTER the doc is written, so the materialization point — the branch the
    lane forked from and the sha it started at — is not known until then; this writes
    it back. Without it a CLI-created lane has no fork base and `review create-project`
    refuses — the multi-repo review producer failing its own fruit test for a stranger.

    ``fork_base`` maps repo -> {"branch": <name>, "sha": <40-hex>}. Each repo must be in
    the lane; a non-hex sha or empty branch is refused, matching create_lane's checks.
    """
    path = lane_file(workspace_root, owner_unit, lane_name)
    document = load_lane_doc(workspace_root, owner_unit, lane_name)
    repos_in_lane = set(document.get("repos", []))
    validated: dict[str, dict[str, str]] = {}
    for repo, entry in fork_base.items():
        if repo not in repos_in_lane:
            raise SystemExit(f"fork_base references repo outside lane: {repo}")
        branch = str(entry.get("branch", "")).strip()
        sha = str(entry.get("sha", "")).strip()
        if not branch:
            raise SystemExit(f"fork_base for {repo} has no branch")
        if not re.fullmatch(r"[0-9a-f]{40}", sha):
            raise SystemExit(f"fork_base sha for {repo} must be a 40-hex commit, got: {sha!r}")
        validated[repo] = {"branch": branch, "sha": sha}
        if "start" in entry:
            if entry["start"] not in ("tip", "pin", "local"):
                raise SystemExit(f"fork_base start for {repo} must be tip, pin or local, got: {entry['start']!r}")
            validated[repo]["start"] = entry["start"]
    document["fork_base"] = {repo: validated[repo] for repo in sorted(validated)}
    atomic_replace_text(path, serialize_toml(document))


def load_shared_scratchpad_doc(workspace_root: Path, name: str) -> dict:
    path = shared_scratchpad_file(workspace_root, name)
    if not path.exists():
        raise SystemExit(f"shared scratchpad not found: {name}")
    return tomllib.loads(path.read_text())


def load_current_lane_doc(workspace_root: Path, owner_unit: str) -> dict:
    path = current_lane_file(workspace_root, owner_unit)
    if not path.exists():
        raise SystemExit(f"no current lane recorded for unit: {owner_unit}")
    return json.loads(path.read_text())


def require_current_lane(workspace_root: Path, owner_unit: str) -> dict:
    """The current lane record, refusing when there is not one.

    ``load_current_lane_doc`` raises only when the FILE is absent.  After a
    ``lane exit`` the file is present and holds ``{"current": null}``, so every
    caller that went straight to ``doc["current"]["lane_name"]`` raised
    ``TypeError: 'NoneType' object is not subscriptable`` and put a traceback in
    front of the user -- for a state gr2 writes itself, by the most ordinary
    sequence there is: enter, then exit.

    Two absent-shapes, one of them guarded, was the whole defect.  This exists
    so callers cannot read the field without the check: three separate call
    sites had each written the unguarded read, and a fourth copy of the guard
    would only postpone the fifth.
    """
    doc = load_current_lane_doc(workspace_root, owner_unit)
    current = doc.get("current")
    if not current:
        raise SystemExit(f"no current lane recorded for unit: {owner_unit}")
    return current


def emit_lane_event(workspace_root: Path, payload: dict) -> None:
    append_jsonl(lane_events_file(workspace_root), payload)


def emit_recall_lane_event(workspace_root: Path, payload: dict) -> None:
    append_jsonl(recall_lane_events_file(workspace_root), payload)


def iter_lane_events(workspace_root: Path) -> JsonlRead:
    """Rows AND the lines that could not be read. See ``jsonl_store.JsonlRead``."""

    return read_jsonl(lane_events_file(workspace_root))


def write_json(path: Path, payload: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload, indent=2) + "\n")


def load_lane_leases(workspace_root: Path, owner_unit: str, lane_name: str) -> list[dict]:
    path = lane_leases_file(workspace_root, owner_unit, lane_name)
    if not path.exists():
        return []
    return json.loads(path.read_text())


def workspace_constraints(workspace_root: Path) -> dict:
    spec = load_workspace_spec(workspace_root)
    return spec.get("workspace_constraints", {})


def max_global_edit_leases(workspace_root: Path) -> int | None:
    value = workspace_constraints(workspace_root).get("max_concurrent_edit_leases_global")
    if value is None:
        return None
    return int(value)


def active_workspace_edit_leases(workspace_root: Path) -> list[dict]:
    rows: list[dict] = []
    for path in iter_lane_files(workspace_root):
        lane_doc = tomllib.loads(path.read_text())
        owner_unit = lane_doc["owner_unit"]
        lane_name = lane_doc["lane_name"]
        for lease in load_lane_leases(workspace_root, owner_unit, lane_name):
            if lease["mode"] != "edit" or is_stale_lease(lease):
                continue
            rows.append(
                {
                    "owner_unit": owner_unit,
                    "lane_name": lane_name,
                    **lease,
                }
            )
    return rows


def lease_locking_enabled() -> bool:
    return os.environ.get("GR2_DISABLE_LEASE_LOCKING") != "1"


def write_lane_leases(
    workspace_root: Path,
    owner_unit: str,
    lane_name: str,
    leases: list[dict],
    *,
    lock_fh=None,
) -> None:
    path = lane_leases_file(workspace_root, owner_unit, lane_name)
    path.parent.mkdir(parents=True, exist_ok=True)

    if lock_fh is None:
        lock_path = lane_leases_lock_file(workspace_root, owner_unit, lane_name)
        lock_path.parent.mkdir(parents=True, exist_ok=True)
        with lock_path.open("a+", encoding="utf-8") as owned_lock_fh:
            if lease_locking_enabled():
                fcntl.flock(owned_lock_fh.fileno(), fcntl.LOCK_EX)
            tmp = path.with_suffix(".json.tmp")
            tmp.write_text(json.dumps(leases, indent=2) + "\n")
            os.replace(tmp, path)
            if lease_locking_enabled():
                fcntl.flock(owned_lock_fh.fileno(), fcntl.LOCK_UN)
        return

    tmp = path.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(leases, indent=2) + "\n")
    os.replace(tmp, path)


def mutate_lane_leases(
    workspace_root: Path,
    owner_unit: str,
    lane_name: str,
    mutator,
):
    lock_path = lane_leases_lock_file(workspace_root, owner_unit, lane_name)
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    with lock_path.open("a+", encoding="utf-8") as lock_fh:
        if lease_locking_enabled():
            fcntl.flock(lock_fh.fileno(), fcntl.LOCK_EX)
        path = lane_leases_file(workspace_root, owner_unit, lane_name)
        if path.exists():
            leases = json.loads(path.read_text())
        else:
            leases = []
        if not lease_locking_enabled():
            delay = float(os.environ.get("GR2_LEASE_TEST_DELAY", "0"))
            if delay > 0:
                time.sleep(delay)
        result = mutator(leases)
        if result.get("write"):
            write_lane_leases(
                workspace_root,
                owner_unit,
                lane_name,
                result["leases"],
                lock_fh=lock_fh,
            )
        if lease_locking_enabled():
            fcntl.flock(lock_fh.fileno(), fcntl.LOCK_UN)
        return result


def mutate_workspace_edit_lease(
    workspace_root: Path,
    owner_unit: str,
    lane_name: str,
    actor: str,
    mutator,
):
    """Check the workspace cap and mutate one lane in a single critical section."""
    lock_path = workspace_edit_leases_lock_file(workspace_root)
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    with lock_path.open("a+", encoding="utf-8") as lock_fh:
        if lease_locking_enabled():
            fcntl.flock(lock_fh.fileno(), fcntl.LOCK_EX)

        cap = max_global_edit_leases(workspace_root)
        if cap is not None:
            active_edits = [
                lease
                for lease in active_workspace_edit_leases(workspace_root)
                if not (
                    lease["owner_unit"] == owner_unit
                    and lease["lane_name"] == lane_name
                    and lease["actor"] == actor
                )
            ]
            if len(active_edits) >= cap:
                return {
                    "status": "blocked",
                    "payload": {
                        "status": "blocked",
                        "reason": "workspace-edit-lease-cap",
                        "requested": {
                            "owner_unit": owner_unit,
                            "lane_name": lane_name,
                            "actor": actor,
                            "mode": "edit",
                        },
                        "active_edit_leases": active_edits,
                        "max_concurrent_edit_leases_global": cap,
                    },
                    "write": False,
                }

        delay = float(os.environ.get("GR2_WORKSPACE_CAP_TEST_DELAY", "0"))
        if delay > 0:
            time.sleep(delay)
        return mutate_lane_leases(workspace_root, owner_unit, lane_name, mutator)


def iter_lane_files(workspace_root: Path, owner_unit: str | None = None) -> list[Path]:
    state_root = lane_state_root(workspace_root)
    if not state_root.exists():
        return []
    if owner_unit:
        unit_roots = [state_root / owner_unit]
    else:
        unit_roots = [path for path in state_root.iterdir() if path.is_dir()]

    files: list[Path] = []
    for root in unit_roots:
        if not root.exists():
            continue
        files.extend(sorted(root.glob("*/lane.toml")))
    return files


def iter_shared_scratchpad_files(workspace_root: Path) -> list[Path]:
    root = workspace_root / "shared" / "scratchpads"
    if not root.exists():
        return []
    return sorted(root.glob("*/scratchpad.toml"))


def now_utc() -> str:
    return datetime.now(UTC).replace(microsecond=0).isoformat()


def parse_utc(raw: str) -> datetime:
    return datetime.fromisoformat(raw)


def is_stale_lease(lease: dict) -> bool:
    expires_at = lease.get("expires_at")
    if not expires_at:
        return False
    return parse_utc(expires_at) <= datetime.now(UTC)


def build_lease(actor: str, mode: str, ttl_seconds: int) -> dict:
    acquired = datetime.now(UTC).replace(microsecond=0)
    expires = acquired + timedelta(seconds=ttl_seconds)
    return {
        "actor": actor,
        "mode": mode,
        "ttl_seconds": ttl_seconds,
        "acquired_at": acquired.isoformat(),
        "expires_at": expires.isoformat(),
    }


def lease_conflicts(existing_mode: str, requested_mode: str) -> bool:
    matrix = {
        "edit": {"edit", "exec", "review"},
        "exec": {"edit", "review"},
        "review": {"edit", "exec", "review"},
    }
    return requested_mode in matrix.get(existing_mode, set())


def conflicting_leases(
    leases: list[dict], actor: str, requested_mode: str
) -> tuple[list[dict], list[dict]]:
    active: list[dict] = []
    stale: list[dict] = []
    for lease in leases:
        if lease["actor"] == actor:
            continue
        if not lease_conflicts(lease["mode"], requested_mode):
            continue
        if is_stale_lease(lease):
            stale.append(lease)
        else:
            active.append(lease)
    return active, stale


def age_days(path: Path) -> int:
    modified = datetime.fromtimestamp(path.stat().st_mtime, UTC)
    return max(0, int((datetime.now(UTC) - modified).total_seconds() // 86400))


def parse_repo_list(raw: str) -> list[str]:
    return [repo.strip() for repo in raw.split(",") if repo.strip()]


def parse_branch_arg(raw: str, repos: list[str]) -> dict[str, str]:
    if "=" not in raw:
        return {repo: raw for repo in repos}

    branch_map: dict[str, str] = {}
    for item in raw.split(","):
        item = item.strip()
        if not item:
            continue
        repo, branch = item.split("=", 1)
        repo = repo.strip()
        branch = branch.strip()
        if repo not in repos:
            raise SystemExit(f"branch mapping references repo outside lane: {repo}")
        if not branch:
            raise SystemExit(f"empty branch in mapping: {item}")
        branch_map[repo] = branch

    missing = [repo for repo in repos if repo not in branch_map]
    if missing:
        raise SystemExit("missing branch mapping for repos: " + ", ".join(missing))

    return branch_map


def _validate_bound_worktree(bind_path: Path, workspace_root: Path) -> tuple[str, str]:
    """Validate a worktree an author wants a bound lane to LABEL, returning
    ``(head_sha, branch)``.

    A bound lane derives its reviewed bytes from this worktree instead of a
    pinned clone, so the reconstruction guarantee holds only if the tree is a
    real, clean, non-detached git checkout — the same discipline the
    freeze-public-range gate applies before it trusts a range. Any failure is a
    hard refusal (``SystemExit``); a bound lane is never created over a tree that
    could make its recorded head fail to reconstruct the reviewed bytes.

    Containment: the resolved worktree must live UNDER ``workspace_root`` (a plain
    filesystem containment, same shape as ``close_review_lane``'s strict-descendant
    gate). This is the "path outside the author's own gripspace"
    refusal, implemented as a path check rather than via identity resolution — so
    it needs no owner-unit -> gripspace mapping and stays clear of the premium
    boundary."""
    resolved = bind_path.resolve()
    root = workspace_root.resolve()
    if resolved != root and root not in resolved.parents:
        raise SystemExit(
            f"--bind path {resolved} is not under the workspace root {root}: a bound lane may "
            "only label a worktree inside the author's own workspace"
        )
    if not resolved.is_dir():
        raise SystemExit(f"--bind path is not a directory: {resolved}")
    if not gitops.is_git_repo(resolved):
        raise SystemExit(f"--bind path is not a git work tree: {resolved}")
    branch = gitops.current_branch(resolved)
    if not branch:
        raise SystemExit(
            f"--bind refuses a detached HEAD at {resolved}: a bound lane's head must be a "
            "named branch so pr create has something to push"
        )
    if gitops.repo_dirty(resolved):
        raise SystemExit(
            f"--bind refuses a dirty tree at {resolved}: a bound lane's receipt records the "
            "worktree HEAD, and uncommitted changes (tracked OR untracked) would make the "
            "recorded head fail to reconstruct the reviewed bytes. Commit or stash first."
        )
    head = gitops.current_head_sha(resolved)
    if not head:
        raise SystemExit(f"--bind could not read HEAD at {resolved}")
    return head, branch


#: How long the origin may take to report its default branch before the answer is
#: "cannot tell". Generous for a symref read, and short enough that an origin which
#: accepts and never replies cannot block `lane create` with no output. Without it,
#: an offline laptop or a blackholed origin hangs the verb where it used to create a
#: lane without any network call at all.
_LS_REMOTE_TIMEOUT_SECONDS = 5.0


def _origin_default_branch(repo_path: Path, url: str | None = None) -> str | None:
    """The repo's integration branch, or None when it cannot be determined.

    A clone records it as `origin/HEAD`. That symref is ABSENT in a clone made
    before the remote had any refs — which is the normal state of a repo cloned
    empty and pushed later, and it is exactly the state in which a lane created on
    the default branch looks harmless. So when the local record is missing, ask the
    origin itself (`ls-remote --symref`), which is the same remote the lane is about
    to clone from anyway. A remote that cannot be reached gives None: "cannot tell"
    is never allowed to become a refusal. Unreachable includes UNANSWERED — the call
    is bounded, and an expiry is None on the same channel as any other git failure
    rather than an exception the caller has to remember to catch separately.
    """
    proc = gitops.git(repo_path, "rev-parse", "--abbrev-ref", "origin/HEAD")
    if proc.returncode == 0:
        ref = proc.stdout.strip()
        if ref.startswith("origin/"):
            return ref.split("/", 1)[1]
    if not url:
        return None
    # Bounded: an origin that accepts and never replies is "cannot tell", the same as one that refuses.
    return gitops.remote_head_branch(repo_path, url, timeout=_LS_REMOTE_TIMEOUT_SECONDS)


def _lane_branch_refusal(workspace_root: Path, spec: dict, repo: str, branch: str) -> str | None:
    """The one sentence that refuses a lane branch with no isolation, or None.

    A lane is the isolation primitive. A lane whose branch IS the repository's own
    branch has no isolation at all: work committed there and pushed with `gr2 push`
    lands on the branch the lane was supposed to be forked from, and the first
    refusal arrived at `pr create` — after the remote had already been written
    (measured on the released 2.0.0a2: `lane create --branch main`, push exit 0
    "Pushed main", then `pr create` exit 1 "head branch main is the same as base
    branch main"). Nothing refused at the point the choice was made.

    The comparison is against what is CHECKED OUT here and what the origin says its
    default is. A repo with no local checkout, or one whose origin cannot be
    reached, is skipped rather than refused: this guard may not invent a conflict it
    cannot see.
    """
    entry = next((row for row in spec.get("repos", []) if row.get("name") == repo), None)
    if entry is None:
        return None
    rel = entry.get("path")
    if not rel:
        return None
    checkout = workspace_root / str(rel)
    if not gitops.is_git_repo(checkout):
        return None
    matched: str | None = None
    if branch == gitops.current_branch(checkout):
        matched = f"the branch checked out at {rel}"
    else:
        default = _origin_default_branch(checkout, str(entry.get("url") or "") or None)
        if default and branch == default:
            matched = f"the repo's integration branch ({default})"
    if matched is None:
        return None
    return (
        f"lane branch '{branch}' for repo '{repo}' is {matched}: a lane forked from the branch it will "
        f"land on has no isolation, and a push would go straight to '{branch}'. Pass a lane branch that is "
        f"neither the repo's checked-out nor its integration branch (e.g. feat/<name>), or use --bind to "
        f"label an existing worktree."
    )


def validate_lane(args: argparse.Namespace) -> None:
    """Run every refusal create_lane would raise before it writes anything, and write nothing.

    A caller that must materialize clones before the lane doc exists (a project review)
    calls this first, so a lane create_lane would refuse never leaves clones behind. It is
    the same code as create_lane's own checks (_prepare_lane), not a copy of them, so a
    refusal added there is a refusal here. An existing, unchanged lane passes, as it does
    in create_lane.
    """
    _prepare_lane(args)


def create_lane(args: argparse.Namespace) -> int:
    prepared = _prepare_lane(args)
    workspace_root, metadata, expected, lane_root, metadata_path, lane_kind, unchanged = prepared
    if unchanged:
        print(f"lane already exists unchanged: {metadata_path}")
        return 0
    return _write_lane(args, workspace_root, metadata, expected, lane_root, metadata_path, lane_kind)


def _prepare_lane(args: argparse.Namespace):
    """create_lane's checks, in order, ending before the first write. Returns what the write needs."""
    workspace_root = args.workspace_root.resolve()
    validate_lane_path_component(args.owner_unit, "owner_unit")
    validate_lane_path_component(args.lane_name, "lane_name")
    spec = getattr(args, "workspace_spec", None) or load_workspace_spec(workspace_root)
    unit_spec = find_unit_spec(workspace_root, args.owner_unit)
    repo_names = [item["name"] for item in spec.get("repos", [])]
    repos = parse_repo_list(args.repos)

    missing = [repo for repo in repos if repo not in repo_names]
    if missing:
        raise SystemExit(f"unknown repos for lane: {', '.join(missing)}")

    # By design, --bind makes the lane a LABEL on
    # an existing worktree instead of a fresh materialization. A bound lane is
    # single-repo only, and its head/branch come from the worktree under the
    # clean-tree/HEAD guard; no clone is materialized (no repos/ subdir).
    bind = getattr(args, "bind", None)
    lane_kind = "materialized"
    bound_worktree: str | None = None
    bound_head: str | None = None
    if bind is not None:
        # Single-repo check comes BEFORE branch parsing: a bound lane's branch is
        # derived from the worktree, not the --branch arg, so parse_branch_arg
        # must not run (and must not mask the single-repo refusal with a
        # missing-mapping error for a repo a bound lane would never carry).
        if len(repos) != 1:
            raise SystemExit(
                "a bound lane is single-repo only: pass exactly "
                f"one repo to --repos, got {repos or '[]'}"
            )
        head, branch = _validate_bound_worktree(Path(bind), workspace_root)
        lane_kind = "bound"
        bound_worktree = str(Path(bind).resolve())
        # Record the worktree HEAD at create: the drift baseline a review bind on
        # this bound lane re-checks against (moved HEAD or dirty tree refuses).
        bound_head = head
        branch_map = {repos[0]: branch}
    else:
        branch_map = parse_branch_arg(args.branch, repos)
        # A materialized lane's branch may not be the repo's own branch: the lane
        # would have no isolation and its push would land on the integration
        # branch. Refused HERE, where the choice is made, rather than at the first
        # `pr create` after the remote had been written.
        for _repo in repos:
            refusal = _lane_branch_refusal(workspace_root, spec, _repo, branch_map[_repo])
            if refusal:
                raise SystemExit(refusal)

    # Fork base: record what the caller supplies, do not derive.
    # Each entry names a repo IN the lane and carries a 40-hex integration-branch tip.
    raw_fork_base = getattr(args, "fork_base", None) or {}
    fork_base: dict[str, dict[str, str]] = {}
    for repo, entry in raw_fork_base.items():
        if repo not in repos:
            raise SystemExit(f"fork_base references repo outside lane: {repo}")
        branch = str(entry.get("branch", "")).strip()
        sha = str(entry.get("sha", "")).strip()
        if not branch:
            raise SystemExit(f"fork_base for {repo} has no branch")
        if not re.fullmatch(r"[0-9a-f]{40}", sha):
            raise SystemExit(f"fork_base sha for {repo} must be a 40-hex commit, got: {sha!r}")
        fork_base[repo] = {"branch": branch, "sha": sha}

    metadata = LaneMetadata(
        schema_version=LANE_SCHEMA_VERSION,
        lane_name=args.lane_name,
        owner_unit=args.owner_unit,
        agent_id=unit_spec.get("agent_id"),
        lane_type=args.type,
        repos=repos,
        branch_map=branch_map,
        pr_associations=list(getattr(args, "pr_associations", [])),
        shared_context_roots=["config", ".grip/context/shared"],
        private_context_roots=[
            f"agents/{args.owner_unit}/home/context",
            str(
                lane_dir(workspace_root, args.owner_unit, args.lane_name).relative_to(
                    workspace_root
                )
                / "context"
            ),
        ],
        exec_defaults={
            "parallelism": "workspace-default",
            "fail_fast": True,
            "default_command_family": ["build", "test"],
            "commands": args.default_commands,
        },
        creation_source=args.source,
        shared_with=[],
        handoff_source=None,
        lane_kind=lane_kind,
        bound_worktree=bound_worktree,
        bound_head=bound_head,
        fork_base=fork_base,
        checkout_root=(f"agents/{args.owner_unit}/lanes/{args.lane_name}" if lane_kind == "materialized" else None),
    )
    lane_root = lane_dir(workspace_root, args.owner_unit, args.lane_name)
    metadata_path = lane_file(workspace_root, args.owner_unit, args.lane_name)
    if metadata_path.exists() and lane_kind == "materialized":
        existing = load_lane_doc(workspace_root, args.owner_unit, args.lane_name)
        lane_checkout_root(workspace_root, args.owner_unit, args.lane_name)
        metadata.checkout_root = existing.get("checkout_root")
    expected = metadata.as_toml()
    # Refuse the ordinary existing-target case before even publishing lock
    # scaffolding. The locked recheck below still protects a racing creator.
    if metadata_path.exists():
        if metadata_path.read_text() == expected:
            return workspace_root, metadata, expected, lane_root, metadata_path, lane_kind, True
        raise SystemExit(f"refusing to replace existing lane: {metadata_path}")
    if lane_root.exists():
        raise SystemExit(f"refusing to create lane over existing path: {lane_root}")
    if metadata.checkout_root is not None:
        physical = workspace_root / metadata.checkout_root
        if physical.exists() or physical.is_symlink():
            raise SystemExit(f"refusing to create lane over existing checkout path: {physical}")
    return workspace_root, metadata, expected, lane_root, metadata_path, lane_kind, False


def _write_lane(args, workspace_root, metadata, expected, lane_root, metadata_path, lane_kind) -> int:
    with exclusive_lock(lane_creation_lock_file(workspace_root, args.owner_unit, args.lane_name)):
        if metadata_path.exists():
            if metadata_path.read_text() == expected:
                print(f"lane already exists unchanged: {metadata_path}")
                return 0
            raise SystemExit(f"refusing to replace existing lane: {metadata_path}")
        if lane_root.exists():
            raise SystemExit(f"refusing to create lane over existing path: {lane_root}")
        if metadata.checkout_root is not None:
            physical = workspace_root / metadata.checkout_root
            if physical.exists() or physical.is_symlink():
                raise SystemExit(f"refusing to create lane over existing checkout path: {physical}")
        lane_root.mkdir(parents=True)
        # A bound lane owns no clone, so it has no repos/ subdir — the absence is
        # itself a signal to materialization that there is nothing to clone.
        if lane_kind != "bound" and metadata.checkout_root is None:
            (lane_root / "repos").mkdir()
        (lane_root / "context").mkdir()
        atomic_replace_text(metadata_path, expected)
        state = metadata_path.stat()
        args.created_lane_file = [metadata_path, state.st_dev, state.st_ino]
    print(metadata_path)
    # Native CLI materialization first installs the selected root commit. Its
    # member paths cannot be rendered from the pre-materialization legacy shape.
    if not getattr(args, "defer_checkout_paths", False):
        print_lane_repo_paths(workspace_root, args.owner_unit, args.lane_name)
    return 0


def print_lane_repo_paths(workspace_root: Path, owner_unit: str, lane_name: str) -> None:
    """Display the same physical coordinates that enter and other consumers use."""
    for repo in load_lane_doc(workspace_root, owner_unit, lane_name).get("repos", []):
        print(f"{repo}: {lane_repo_root(workspace_root, owner_unit, lane_name, repo)}")


def bind_bound_lane(
    workspace_root: Path, owner_unit: str, lane_name: str, *, base: str | None = None, allow_local: bool = False
) -> "_review.ReviewRecord":
    """Bind a review receipt for a BOUND lane, sourced LIVE from the author's
    worktree.

    A bound lane has no materialized clone and no carried range: its reviewed
    bytes are the author's own worktree, so reconstruction is "read the local
    tree". This re-checks, at bind time, the same invariants create imposed —
    the worktree is a clean, non-detached git checkout — AND that HEAD has not
    DRIFTED from the head recorded at create (``bound_head``). A moved HEAD or a
    dirty tree (tracked OR untracked) is a hard refusal: the receipt promises the
    recorded head reconstructs the reviewed bytes, and drift breaks that promise.

    On success it writes the ``(repo, base, head, lane_kind="bound")`` active
    receipt in Git-resolved per-worktree metadata. The per-worktree pointer names
    its workspace context coordinate, which need not contain a payload. An extant
    workspace compatibility payload participates in explicit rebind publication.

    ``base`` is the pin the reviewed range is measured from. It MUST be a full
    40-hex commit that is an ANCESTOR of the worktree head — a non-hex string, a
    well-formed-but-nonexistent sha (``ffff…``), or a commit head does not descend
    from is refused, so a nonsense base can never reach the receipt. Deriving base
    automatically from the lane branch's upstream is a follow-up (the open
    receipt-contract question flagged to review); the drift mechanism does not
    depend on how base is chosen.

    ``allow_local`` gates a non-portable ``local:<path>`` identity for a worktree
    with no GitHub origin. It defaults False (a review identity must be a portable
    GitHub source); pass it only for a local test worktree."""
    lane_doc = load_lane_doc(workspace_root.resolve(), owner_unit, lane_name)
    if lane_doc.get("lane_kind") != "bound":
        raise SystemExit(
            f"bind_bound_lane: lane {owner_unit}/{lane_name} is not a bound lane "
            f"(lane_kind={lane_doc.get('lane_kind')!r}); use the materialized review path"
        )
    # Base resolution: an explicit base wins; when omitted, read
    # the recorded fork base for this bound lane's single repo. A lane with neither
    # is refused with the unknown message — the review base is never HEAD^.
    if base is None:
        fork_base = lane_doc.get("fork_base", {})
        repos = lane_doc.get("repos", [])
        entry = fork_base.get(repos[0]) if repos else None
        recorded = (entry or {}).get("sha")
        if not recorded:
            raise SystemExit(
                f"bind refuses: lane {owner_unit}/{lane_name} has no recorded fork base and no "
                "--base was given; the review base is unknown (it is never HEAD^). Recreate the "
                "lane with a fork base, or pass --base explicitly."
            )
        base = recorded
    worktree = Path(lane_doc.get("bound_worktree") or "")
    recorded_head = lane_doc.get("bound_head")
    if not worktree or not recorded_head:
        raise SystemExit(
            f"bind_bound_lane: bound lane {owner_unit}/{lane_name} is missing "
            "bound_worktree or bound_head; it was not created by lane create --bind"
        )
    resolved = lane_checkout_root(workspace_root.resolve(), owner_unit, lane_name)
    if not gitops.is_git_repo(resolved):
        raise SystemExit(f"bind refuses: bound worktree {resolved} is no longer a git work tree")
    if not gitops.current_branch(resolved):
        raise SystemExit(f"bind refuses: bound worktree {resolved} is in detached HEAD")
    if gitops.repo_dirty(resolved):
        raise SystemExit(
            f"bind refuses (DRIFT): bound worktree {resolved} is dirty (tracked OR untracked "
            "changes); the recorded head would not reconstruct the reviewed bytes. Commit or "
            "stash, then re-bind."
        )
    current_head = gitops.current_head_sha(resolved)
    if current_head != recorded_head:
        raise SystemExit(
            f"bind refuses (DRIFT): bound worktree {resolved} HEAD is {current_head}, not the "
            f"head recorded at create ({recorded_head}); the lane has moved. Re-create the bound "
            "lane at the new head, or reset the worktree to the recorded head."
        )
    # base must be a real ancestor of head, not just a well-formed sha: a 40-hex
    # string that is not a commit (ffff...), or a commit head does not descend
    # from, would put a base into the receipt that does not bound the reviewed
    # range. The hex check refuses non-sha strings before git sees them; the
    # merge-base --is-ancestor check refuses a well-formed-but-wrong base.
    if len(base) != 40 or any(c not in "0123456789abcdef" for c in base):
        raise SystemExit(
            f"bind refuses: base {base!r} is not a full 40-hex commit sha"
        )
    if gitops.is_ancestor(resolved, base, current_head, via_cwd=True) is not True:
        raise SystemExit(
            f"bind refuses: base {base} is not an ancestor of the worktree head {current_head} "
            "(not a commit, or head does not descend from it); it cannot bound the reviewed range"
        )
    origin = gitops.remote_origin_url(resolved)
    try:
        repo_identity = _review.canonical_source_identity(origin or str(resolved), allow_local=allow_local)
    except _review.ReviewError as exc:
        raise SystemExit(
            f"bind refuses: bound worktree {resolved} has no portable GitHub origin "
            f"({exc}); pass --allow-local to bind a non-portable local: identity"
        ) from exc
    record = _review.ReviewRecord(
        repo=repo_identity, base=base, head=current_head, lane_kind="bound"
    )
    members = lane_doc.get("repos", [])
    if len(members) != 1:
        raise SystemExit("bind refuses: a bound lane must name exactly one member")
    paths = _records.review_record_paths(workspace_root, owner_unit, lane_name, members[0], resolved)
    try:
        _push._refuse_review_ephemeral_repo(resolved)
        _records.write_review_record(paths, record.to_dict())
    except (OSError, _records.ReviewRecordLocationError, _push.PushError) as exc:
        raise SystemExit(f"bind refuses: review receipt cannot be published safely ({exc})") from exc
    return record


def pr_create_bound_lane(
    workspace_root: Path, owner_unit: str, lane_name: str, *, remote: str | None = None,
    set_upstream: bool = True,
) -> "_push.PushReceipt":
    """`pr create` for a BOUND lane: push the reviewed head from the author's own
    worktree.

    A bound lane's PR is opened FROM the worktree, not from a materialized clone,
    so this reuses the ordinary push seam (``push_current_branch``, which verifies
    the remote ref equals HEAD). It is gated on the bind receipt:

    * the lane must be bound and must have a bind receipt (``gr2 lane bind`` first);
    * the reviewed range ``base..head`` must be NON-EMPTY — ``base == head`` is
      refused HERE, at pr create, not at bind: bind records whatever head the
      author is on, but there is nothing to open a PR for when the range is empty;
    * the worktree HEAD must still equal the receipt head — if it drifted since
      bind, the push would carry an unreviewed head, so re-bind first.

    The smallest end-to-end proof pushes to a local bare remote and opens nothing;
    the platform (gh) path sits behind this same push seam."""
    lane_doc = load_lane_doc(workspace_root.resolve(), owner_unit, lane_name)
    if lane_doc.get("lane_kind") != "bound":
        raise SystemExit(
            f"pr_create_bound_lane: lane {owner_unit}/{lane_name} is not a bound lane "
            f"(lane_kind={lane_doc.get('lane_kind')!r}); use the group/adapter pr path"
        )
    worktree = Path(lane_doc.get("bound_worktree") or "")
    if not worktree:
        raise SystemExit(f"pr create refuses: bound lane {owner_unit}/{lane_name} has no bound_worktree")
    resolved = lane_checkout_root(workspace_root.resolve(), owner_unit, lane_name)
    members = lane_doc.get("repos", [])
    if len(members) != 1:
        raise SystemExit("pr create refuses: a bound lane must name exactly one member")
    try:
        paths = _records.review_record_paths(workspace_root, owner_unit, lane_name, members[0], resolved)
        _push._refuse_review_ephemeral_repo(resolved)
        receipt = _records.read_review_record(paths)
    except (_records.ReviewRecordLocationError, _push.PushError) as exc:
        raise SystemExit(f"pr create refuses: review receipt cannot be read safely ({exc})") from exc
    if receipt is None:
        raise SystemExit(
            f"pr create refuses: bound lane {owner_unit}/{lane_name} has no review receipt at "
            f"{paths.current}; run `gr2 lane bind` first"
        )
    base, head = receipt.get("base"), receipt.get("head")
    identity = _review.canonical_source_identity(
        gitops.remote_origin_url(resolved) or str(resolved), allow_local=True
    )
    if (set(receipt) != {"repo", "base", "head", "lane_kind"}
            or receipt.get("repo") != identity or receipt.get("lane_kind") != "bound"
            or not all(isinstance(value, str) and re.fullmatch(r"[0-9a-f]{40}", value) for value in (base, head))
            or head != lane_doc.get("bound_head")
            or gitops.is_ancestor(resolved, base, head, via_cwd=True) is not True):
        raise SystemExit("pr create refuses: review receipt does not match the bound worktree identity/range")
    if base == head:
        raise SystemExit(
            f"pr create refuses: the reviewed range is EMPTY (base == head == {head}); there is "
            "nothing to open a PR for. Commit work, re-bind, then pr create."
        )
    current_head = gitops.current_head_sha(resolved)
    if current_head != head:
        raise SystemExit(
            f"pr create refuses: bound worktree HEAD {current_head} no longer equals the reviewed "
            f"head {head} recorded in the bind receipt; the worktree moved since bind. Re-bind, "
            "then pr create."
        )
    try:
        return _push.push_current_branch(resolved, remote=remote, set_upstream=set_upstream)
    except _push.PushError as exc:
        raise SystemExit(f"pr create refuses: push from the bound worktree failed ({exc})")


def enter_lane(args: argparse.Namespace) -> LaneTransitionOutcome:
    workspace_root = args.workspace_root.resolve()
    lane_doc = load_lane_doc(workspace_root, args.owner_unit, args.lane_name)
    unit_spec = find_unit_spec(workspace_root, args.owner_unit)
    path = current_lane_file(workspace_root, args.owner_unit)
    with exclusive_lock(lane_transition_lock_file(workspace_root, args.owner_unit)):
        previous: list[dict] = []
        previous_lane: str | None = None
        if path.exists():
            old = json.loads(path.read_text())
            previous = old.get("recent", [])
            current = old.get("current")
            if current:
                previous_lane = current.get("lane_name")
                previous.insert(0, current)

        lane_kind = lane_doc.get("lane_kind", "materialized")
        if lane_kind == "bound" and lane_doc.get("bound_worktree"):
            repo_paths = {
                r: str(lane_doc["bound_worktree"]) for r in lane_doc.get("repos", [])
            }
        else:
            lane_root = lane_dir(workspace_root, args.owner_unit, args.lane_name)
            repo_paths = {
                r: str(lane_repo_root(workspace_root, args.owner_unit, args.lane_name, r)) for r in lane_doc.get("repos", [])
            }

        deduped: list[dict] = []
        seen: set[tuple[str, str]] = set()
        for item in previous:
            key = (item["owner_unit"], item["lane_name"])
            if key in seen or key == (args.owner_unit, args.lane_name):
                continue
            seen.add(key)
            deduped.append(item)
        doc = {
            "current": {
                "owner_unit": args.owner_unit,
                "agent_id": unit_spec.get("agent_id"),
                "lane_name": args.lane_name,
                "lane_type": lane_doc["lane_type"],
                "repos": lane_doc.get("repos", []),
                "repo_paths": repo_paths,
                "actor": args.actor,
                "entered_at": now_utc(),
            },
            "recent": deduped[:5],
        }
        atomic_replace_text(path, json.dumps(doc, indent=2) + "\n")
        event = {
            "type": "lane_enter", "agent": args.actor, "agent_id": unit_spec.get("agent_id"),
            "owner_unit": args.owner_unit, "lane": args.lane_name,
            "lane_type": lane_doc["lane_type"], "repos": lane_doc.get("repos", []),
            "timestamp": now_utc(),
        }
        emit_lane_event(workspace_root, event)
    if args.notify_channel:
        event["channel_message"] = (
            f"{args.actor} entered {args.owner_unit}/{args.lane_name} "
            f"[{lane_doc['lane_type']}] repos={','.join(lane_doc.get('repos', []))}"
        )
    if args.recall:
        emit_recall_lane_event(
            workspace_root,
            {
                "kind": "lane_transition",
                "action": "enter",
                "owner_unit": args.owner_unit,
                "agent_id": unit_spec.get("agent_id"),
                "actor": args.actor,
                "lane": args.lane_name,
                "lane_type": lane_doc["lane_type"],
                "repos": lane_doc.get("repos", []),
                "timestamp": event["timestamp"],
            },
        )
    return LaneTransitionOutcome(
        "enter", args.owner_unit, previous_lane, args.lane_name, path,
        repo_paths=repo_paths,
    )


def exit_lane(args: argparse.Namespace) -> LaneTransitionOutcome:
    workspace_root = args.workspace_root.resolve()
    path = current_lane_file(workspace_root, args.owner_unit)
    with exclusive_lock(lane_transition_lock_file(workspace_root, args.owner_unit)):
        doc = load_current_lane_doc(workspace_root, args.owner_unit)
        current_doc = doc.get("current")
        if not current_doc:
            raise SystemExit(f"no current lane to exit for unit: {args.owner_unit}")
        event = {
            "type": "lane_exit", "agent": args.actor, "agent_id": current_doc.get("agent_id"),
            "owner_unit": args.owner_unit, "lane": current_doc["lane_name"],
            "lane_type": current_doc["lane_type"], "repos": current_doc.get("repos", []),
            "timestamp": now_utc(),
        }
        recent = doc.get("recent", [])
        next_current = recent[0] if recent else None
        updated = {"current": next_current, "recent": recent[1:] if next_current else []}
        atomic_replace_text(path, json.dumps(updated, indent=2) + "\n")
        emit_lane_event(workspace_root, event)
    if args.notify_channel:
        event["channel_message"] = (
            f"{args.actor} exited {args.owner_unit}/{current_doc['lane_name']} "
            f"[{current_doc['lane_type']}]"
        )
    if args.recall:
        emit_recall_lane_event(
            workspace_root,
            {
                "kind": "lane_transition",
                "action": "exit",
                "owner_unit": args.owner_unit,
                "agent_id": current_doc.get("agent_id"),
                "actor": args.actor,
                "lane": current_doc["lane_name"],
                "lane_type": current_doc["lane_type"],
                "repos": current_doc.get("repos", []),
                "timestamp": event["timestamp"],
            },
        )

    return LaneTransitionOutcome("exit", args.owner_unit, current_doc["lane_name"], next_current.get("lane_name") if next_current else None, path)


def current_lane(args: argparse.Namespace) -> int:
    doc = load_current_lane_doc(args.workspace_root.resolve(), args.owner_unit)
    if args.json:
        print(json.dumps(doc, indent=2))
        return 0
    current_doc = doc.get("current")
    if not current_doc:
        raise SystemExit(f"no current lane recorded for unit: {args.owner_unit}")
    print("gr2 prototype current-lane")
    print(
        f"owner={current_doc['owner_unit']} lane={current_doc['lane_name']} type={current_doc['lane_type']} actor={current_doc['actor']}"
    )
    print(f"entered_at={current_doc['entered_at']}")
    recent = doc.get("recent", [])
    if recent:
        print("recent:")
        for item in recent:
            print(f"  - {item['owner_unit']}/{item['lane_name']} ({item['lane_type']})")
    return 0


def lane_history(args: argparse.Namespace) -> int:
    read = iter_lane_events(args.workspace_root.resolve())
    warn_unreadable(read, "the lane event log")
    rows = [event for event in read.rows if event.get("owner_unit") == args.owner_unit]
    if args.json:
        print(json.dumps(rows, indent=2))
        return 0
    print("TIMESTAMP\tTYPE\tACTOR\tAGENT_ID\tLANE\tREPOS")
    for row in rows:
        print(
            f"{row.get('timestamp', '-')}\t{row.get('type', '-')}\t{row.get('agent', '-')}\t{row.get('agent_id', '-')}\t{row.get('lane', '-')}\t{','.join(row.get('repos', []))}"
        )
    return 0


def acquire_lane_lease(args: argparse.Namespace) -> int:
    workspace_root = args.workspace_root.resolve()
    load_lane_doc(workspace_root, args.owner_unit, args.lane_name)
    mutator = lambda leases: _acquire_lane_lease_mutation(leases, args)
    if args.mode == "edit":
        result = mutate_workspace_edit_lease(
            workspace_root,
            args.owner_unit,
            args.lane_name,
            args.actor,
            mutator,
        )
    else:
        result = mutate_lane_leases(
            workspace_root,
            args.owner_unit,
            args.lane_name,
            mutator,
        )
    if result["status"] == "blocked":
        print(json.dumps(result["payload"], indent=2))
        return 1
    if result["status"] == "warning":
        print(json.dumps(result["warning"], indent=2))
    lane_doc = load_lane_doc(workspace_root, args.owner_unit, args.lane_name)
    unit_spec = find_unit_spec(workspace_root, args.owner_unit)
    emit_lane_event(
        workspace_root,
        {
            "type": "lease_acquire",
            "agent": args.actor,
            "agent_id": unit_spec.get("agent_id"),
            "owner_unit": args.owner_unit,
            "lane": args.lane_name,
            "lane_type": lane_doc["lane_type"],
            "lease_mode": args.mode,
            "ttl_seconds": args.ttl_seconds,
            "repos": lane_doc.get("repos", []),
            "timestamp": now_utc(),
        },
    )
    print(lane_leases_file(workspace_root, args.owner_unit, args.lane_name))
    return 0


def _acquire_lane_lease_mutation(leases: list[dict], args: argparse.Namespace) -> dict:
    retained = [lease for lease in leases if lease["actor"] != args.actor]
    active_conflicts, stale_conflicts = conflicting_leases(retained, args.actor, args.mode)

    if active_conflicts:
        return {
            "status": "blocked",
            "payload": {
                "status": "blocked",
                "reason": "conflicting-active-lease",
                "lane": args.lane_name,
                "owner_unit": args.owner_unit,
                "requested": {"actor": args.actor, "mode": args.mode},
                "conflicting_leases": active_conflicts,
            },
            "write": False,
        }

    if stale_conflicts and not args.force:
        return {
            "status": "blocked",
            "payload": {
                "status": "blocked",
                "reason": "stale-conflicting-lease",
                "lane": args.lane_name,
                "owner_unit": args.owner_unit,
                "requested": {"actor": args.actor, "mode": args.mode},
                "conflicting_leases": stale_conflicts,
                "hint": "rerun with --force to break stale conflicting leases",
            },
            "write": False,
        }

    warning = None
    if stale_conflicts and args.force:
        warning = {
            "status": "warning",
            "reason": "breaking-stale-conflicting-leases",
            "broken_leases": stale_conflicts,
        }
        stale_actors = {lease["actor"] for lease in stale_conflicts}
        retained = [lease for lease in retained if lease["actor"] not in stale_actors]

    retained.append(build_lease(args.actor, args.mode, args.ttl_seconds))
    return {
        "status": "warning" if warning else "ok",
        "warning": warning,
        "leases": retained,
        "write": True,
    }


def release_lane_lease(args: argparse.Namespace) -> int:
    workspace_root = args.workspace_root.resolve()
    lane_doc = load_lane_doc(workspace_root, args.owner_unit, args.lane_name)
    unit_spec = find_unit_spec(workspace_root, args.owner_unit)
    mutate_lane_leases(
        workspace_root,
        args.owner_unit,
        args.lane_name,
        lambda leases: {
            "status": "ok",
            "leases": [lease for lease in leases if lease["actor"] != args.actor],
            "write": True,
        },
    )
    emit_lane_event(
        workspace_root,
        {
            "type": "lease_release",
            "agent": args.actor,
            "agent_id": unit_spec.get("agent_id"),
            "owner_unit": args.owner_unit,
            "lane": args.lane_name,
            "lane_type": lane_doc["lane_type"],
            "repos": lane_doc.get("repos", []),
            "timestamp": now_utc(),
        },
    )
    print(lane_leases_file(workspace_root, args.owner_unit, args.lane_name))
    return 0


def show_lane_leases(args: argparse.Namespace) -> int:
    leases = load_lane_leases(args.workspace_root.resolve(), args.owner_unit, args.lane_name)
    if args.json:
        print(json.dumps(leases, indent=2))
        return 0
    print("ACTOR\tMODE\tTTL\tACQUIRED_AT\tEXPIRES_AT\tSTATE")
    for lease in leases:
        state = "stale" if is_stale_lease(lease) else "active"
        print(
            f"{lease['actor']}\t{lease['mode']}\t{lease.get('ttl_seconds', '-')}\t{lease['acquired_at']}\t{lease.get('expires_at', '-')}\t{state}"
        )
    return 0


def create_review_lane(args: argparse.Namespace) -> int:
    lane_name = args.lane_name or f"review-{args.pr_number}"
    branch = args.branch or f"pr/{args.pr_number}"
    workspace_root = args.workspace_root.resolve()
    validate_lane_path_component(args.owner_unit, "owner_unit")
    validate_lane_path_component(lane_name, "lane_name")
    lane_path = lane_file(workspace_root, args.owner_unit, lane_name)
    association = f"{args.repo}#{args.pr_number}"
    if lane_path.exists():
        with exclusive_lock(lane_creation_lock_file(workspace_root, args.owner_unit, lane_name)):
            document = load_lane_doc(workspace_root, args.owner_unit, lane_name)
            if document.get("lane_type") != "review" or args.repo not in document.get("repos", []):
                raise SystemExit(
                    f"existing lane is not a review lane for repo {args.repo}: "
                    f"{args.owner_unit}/{lane_name}"
                )
            associations = document.setdefault("pr_associations", [])
            if association not in [item.get("ref") for item in associations]:
                associations.append({"ref": association})
            atomic_replace_text(lane_path, serialize_toml(document))
        print(f"created review lane {args.owner_unit}/{lane_name} for {association}")
        return 0

    create_args = argparse.Namespace(
        workspace_root=workspace_root,
        owner_unit=args.owner_unit,
        lane_name=lane_name,
        type="review",
        repos=args.repo,
        branch=f"{args.repo}={branch}",
        source="pull-request",
        default_commands=[],
        pr_associations=[association],
    )
    create_lane(create_args)
    args.created_lane_file = getattr(create_args, "created_lane_file", None)
    print(f"created review lane {args.owner_unit}/{lane_name} for {association}")
    return 0


def _pr_group_names(workspace_root: Path):
    for path in sorted((_layout_grip_dir(workspace_root) / "pr_groups").glob("*.json")):
        try:
            doc = json.loads(path.read_text())
        except (OSError, ValueError):
            continue
        prs = doc.get("prs") if isinstance(doc, dict) else None
        for item in prs if isinstance(prs, list) else []:
            if isinstance(item, dict) and item.get("repo") is not None:
                yield str(item.get("repo")), str(item.get("pr_number"))


def check_review_requirements(args: argparse.Namespace) -> int:
    workspace_root = args.workspace_root.resolve()
    ref = f"{args.repo}#{args.pr_number}"
    spec = load_workspace_spec(workspace_root)
    policy = spec.get("workspace_constraints", {}).get("required_reviewers", {})
    required = int(policy.get(args.repo, 0))
    group_prs = set(_pr_group_names(workspace_root))
    known_repos = {str(row.get("name")) for row in spec.get("repos", [])} | set(policy)
    known_repos.update(repo for repo, _ in group_prs)
    matching: list[dict] = []
    for path in iter_lane_files(workspace_root):
        doc = tomllib.loads(path.read_text())
        known_repos.update(doc.get("repos", []))
        if doc.get("lane_type") != "review":
            continue
        refs = [item["ref"] for item in doc.get("pr_associations", [])]
        if ref not in refs:
            continue
        matching.append(
            {
                "owner_unit": doc["owner_unit"],
                "lane_name": doc["lane_name"],
                "repos": doc.get("repos", []),
            }
        )
    # A FALSE YES IS WORSE THAN NO ANSWER. With no policy, 0 required >= 0 actual made any repo and any
    # number "satisfied". A repo nothing names is refused: the count would describe nothing. A PR of a declared
    # repo that no review lane, PR group or policy names is reported, but not satisfied, with the basis named:
    # the workspace cannot know which PR numbers exist upstream. A policy keeps 0/N as a true "not satisfied".
    if args.repo not in known_repos:
        print(json.dumps({"refused": "unknown_repo", "repo": args.repo, "pr_number": args.pr_number}))
        print(f"gr2: unknown_repo: no workspace member, review lane or PR group names repo {args.repo}", file=sys.stderr)
        return 2
    unnamed = not matching and required == 0 and (args.repo, str(args.pr_number)) not in group_prs
    reviewer_units = sorted({row["owner_unit"] for row in matching})
    payload = {
        "repo": args.repo,
        "pr_number": args.pr_number,
        "required_reviewers": required,
        "actual_reviewers": len(reviewer_units),
        "satisfied": len(reviewer_units) >= required and not unnamed,
        "review_lanes": matching,
    }
    if unnamed:
        payload["basis"] = "no_lane_or_group_names_this_pr"
    if args.json:
        print(json.dumps(payload, indent=2))
    else:
        print(json.dumps(payload, indent=2))
    return 0


def share_lane(args: argparse.Namespace) -> int:
    workspace_root = args.workspace_root.resolve()
    load_lane_doc(workspace_root, args.owner_unit, args.lane_name)
    find_unit_spec(workspace_root, args.target_unit)
    access_path = shared_lane_access_file(workspace_root, args.owner_unit, args.lane_name)
    with exclusive_lock(lane_creation_lock_file(workspace_root, args.owner_unit, args.lane_name)):
        if access_path.exists():
            doc = json.loads(access_path.read_text())
        else:
            doc = {
                "owner_unit": args.owner_unit,
                "lane_name": args.lane_name,
                "shared_with": [],
            }
        if args.target_unit not in doc["shared_with"]:
            doc["shared_with"].append(args.target_unit)
        atomic_replace_text(access_path, json.dumps(doc, indent=2) + "\n")
    print(access_path)
    return 0


def create_continuation_lane(args: argparse.Namespace) -> int:
    workspace_root = args.workspace_root.resolve()
    validate_lane_path_component(args.target_unit, "target_unit")
    validate_lane_path_component(args.target_lane_name, "target_lane_name")
    source = load_lane_doc(workspace_root, args.source_owner_unit, args.source_lane_name)
    unit_spec = find_unit_spec(workspace_root, args.target_unit)
    metadata = LaneMetadata(
        schema_version=LANE_SCHEMA_VERSION,
        lane_name=args.target_lane_name,
        owner_unit=args.target_unit,
        agent_id=unit_spec.get("agent_id"),
        lane_type=source["lane_type"],
        repos=source.get("repos", []),
        branch_map=source.get("branch_map", {}),
        pr_associations=[item["ref"] for item in source.get("pr_associations", [])],
        shared_context_roots=source.get("context", {}).get("shared_roots", []),
        private_context_roots=[
            f"agents/{args.target_unit}/home/context",
            str(
                lane_dir(
                    workspace_root, args.target_unit, args.target_lane_name
                ).relative_to(workspace_root)
                / "context"
            ),
        ],
        exec_defaults=source.get("exec_defaults", {}),
        creation_source="lane-handoff",
        checkout_root=f"agents/{args.target_unit}/lanes/{args.target_lane_name}",
        shared_with=[],
        handoff_source={
            "kind": "continuation",
            "source_owner_unit": args.source_owner_unit,
            "source_lane": args.source_lane_name,
        },
    )
    lane_root = lane_dir(workspace_root, args.target_unit, args.target_lane_name)
    metadata_path = lane_file(workspace_root, args.target_unit, args.target_lane_name)
    if metadata_path.exists():
        existing = load_lane_doc(workspace_root, args.target_unit, args.target_lane_name)
        lane_checkout_root(workspace_root, args.target_unit, args.target_lane_name)
        metadata.checkout_root = existing.get("checkout_root")
    expected = metadata.as_toml()
    if metadata_path.exists():
        if metadata_path.read_text() == expected:
            print(f"lane already exists unchanged: {metadata_path}")
            return 0
        raise SystemExit(f"refusing to replace existing lane: {metadata_path}")
    if lane_root.exists():
        raise SystemExit(f"refusing to create lane over existing path: {lane_root}")
    with exclusive_lock(lane_creation_lock_file(workspace_root, args.target_unit, args.target_lane_name)):
        if metadata_path.exists():
            if metadata_path.read_text() == expected:
                print(f"lane already exists unchanged: {metadata_path}")
                return 0
            raise SystemExit(f"refusing to replace existing lane: {metadata_path}")
        if lane_root.exists():
            raise SystemExit(f"refusing to create lane over existing path: {lane_root}")
        if metadata.checkout_root is not None:
            physical = workspace_root / metadata.checkout_root
            if physical.exists() or physical.is_symlink():
                raise SystemExit(f"refusing to create lane over existing checkout path: {physical}")
        lane_root.mkdir(parents=True)
        if metadata.checkout_root is None:
            (lane_root / "repos").mkdir()
        (lane_root / "context").mkdir()
        atomic_replace_text(metadata_path, expected)
    print(metadata_path)
    return 0


def plan_handoff(args: argparse.Namespace) -> int:
    workspace_root = args.workspace_root.resolve()
    source = load_lane_doc(workspace_root, args.source_owner_unit, args.source_lane_name)
    find_unit_spec(workspace_root, args.target_unit)
    if args.mode == "shared":
        access_path = shared_lane_access_file(
            workspace_root, args.source_owner_unit, args.source_lane_name
        )
        access = json.loads(access_path.read_text()) if access_path.exists() else None
        payload = {
            "mode": "shared",
            "source_owner_unit": args.source_owner_unit,
            "source_lane_name": args.source_lane_name,
            "target_unit": args.target_unit,
            "shared_access_present": bool(
                access and args.target_unit in access.get("shared_with", [])
            ),
            "exec_rows": [
                {
                    "acting_unit": args.target_unit,
                    "owner_unit": args.source_owner_unit,
                    "lane_name": args.source_lane_name,
                    "repo": repo,
                    "cwd": str(
                        lane_repo_root(workspace_root, args.source_owner_unit, args.source_lane_name, repo)
                    ),
                    "lease_scope": f"{args.source_owner_unit}/{args.source_lane_name}",
                }
                for repo in source.get("repos", [])
            ],
            "invariant_assessment": {
                "unit_scoped": False,
                "reason": "target unit must execute inside another unit's lane root and lease scope",
            },
        }
    else:
        target_lane_name = args.target_lane_name or f"{args.source_lane_name}-relay"
        payload = {
            "mode": "continuation",
            "source_owner_unit": args.source_owner_unit,
            "source_lane_name": args.source_lane_name,
            "target_unit": args.target_unit,
            "target_lane_name": target_lane_name,
            "exec_rows": [
                {
                    "acting_unit": args.target_unit,
                    "owner_unit": args.target_unit,
                    "lane_name": target_lane_name,
                    "repo": repo,
                    "cwd": str(
                        workspace_root / "agents" / args.target_unit / "lanes" / target_lane_name / "repos" / repo
                    ),
                    "lease_scope": f"{args.target_unit}/{target_lane_name}",
                }
                for repo in source.get("repos", [])
            ],
            "handoff_source": {
                "source_owner_unit": args.source_owner_unit,
                "source_lane_name": args.source_lane_name,
            },
            "invariant_assessment": {
                "unit_scoped": True,
                "reason": "target unit gets its own lane root, lease scope, and current-lane state while keeping source linkage",
            },
        }

    if args.json:
        print(json.dumps(payload, indent=2))
    else:
        print(json.dumps(payload, indent=2))
    return 0


def create_shared_scratchpad(args: argparse.Namespace) -> int:
    workspace_root = args.workspace_root.resolve()
    validate_lane_path_component(args.name, "name")
    scratchpad = SharedScratchpad(
        schema_version=SCRATCHPAD_SCHEMA_VERSION,
        name=args.name,
        kind=args.kind,
        purpose=args.purpose,
        participants=sorted(set(args.participant)),
        linked_refs=args.ref,
        lifecycle="draft",
        creation_source=args.source,
        docs_root=f"shared/scratchpads/{args.name}/docs",
        notes_root=f"shared/scratchpads/{args.name}/notes",
        context_root=f"shared/scratchpads/{args.name}/context",
        created_at=now_utc(),
        updated_at=now_utc(),
    )
    root = shared_scratchpad_dir(workspace_root, args.name)
    metadata_path = shared_scratchpad_file(workspace_root, args.name)
    expected = scratchpad.as_toml()
    if metadata_path.exists():
        if metadata_path.read_text() == expected:
            print(f"scratchpad already exists unchanged: {metadata_path}")
            return 0
        raise SystemExit(f"refusing to replace existing scratchpad: {metadata_path}")
    if root.exists():
        raise SystemExit(f"refusing to create scratchpad over existing path: {root}")
    with exclusive_lock(scratchpad_creation_lock_file(workspace_root, args.name)):
        if metadata_path.exists():
            if metadata_path.read_text() == expected:
                print(f"scratchpad already exists unchanged: {metadata_path}")
                return 0
            raise SystemExit(f"refusing to replace existing scratchpad: {metadata_path}")
        if root.exists():
            raise SystemExit(f"refusing to create scratchpad over existing path: {root}")
        root.mkdir(parents=True)
        (root / "docs").mkdir()
        (root / "notes").mkdir()
        (root / "context").mkdir()
        atomic_replace_text(metadata_path, expected)
        atomic_replace_text(root / "docs" / "README.md",
            f"# {args.name}\n\nPurpose: {args.purpose}\n\nParticipants: "
            + (", ".join(scratchpad.participants) if scratchpad.participants else "unassigned")
            + "\n"
        )
    print(metadata_path)
    return 0


def list_lanes(args: argparse.Namespace) -> int:
    workspace_root = args.workspace_root.resolve()
    print("OWNER\tLANE\tTYPE\tREPOS\tPRS")
    for path in iter_lane_files(workspace_root, args.owner_unit):
        doc = tomllib.loads(path.read_text())
        refs = ",".join(item["ref"] for item in doc.get("pr_associations", [])) or "-"
        print(
            f"{doc['owner_unit']}\t{doc['lane_name']}\t{doc['lane_type']}\t{len(doc.get('repos', []))}\t{refs}"
        )
    return 0


def show_lane(args: argparse.Namespace) -> int:
    print(lane_file(args.workspace_root.resolve(), args.owner_unit, args.lane_name).read_text())
    return 0


def show_shared_scratchpad(args: argparse.Namespace) -> int:
    print(shared_scratchpad_file(args.workspace_root.resolve(), args.name).read_text())
    return 0


def list_shared_scratchpads(args: argparse.Namespace) -> int:
    workspace_root = args.workspace_root.resolve()
    print("NAME\tKIND\tLIFECYCLE\tAGE_DAYS\tPARTICIPANTS\tPURPOSE")
    for path in iter_shared_scratchpad_files(workspace_root):
        doc = tomllib.loads(path.read_text())
        participants = ",".join(doc.get("participants", [])) or "-"
        print(
            f"{doc['name']}\t{doc['kind']}\t{doc['lifecycle']}\t{age_days(path)}\t{participants}\t{doc['purpose']}"
        )
    return 0


def audit_shared_scratchpads(args: argparse.Namespace) -> int:
    workspace_root = args.workspace_root.resolve()
    print("NAME\tSTATUS\tAGE_DAYS\tISSUES")
    for path in iter_shared_scratchpad_files(workspace_root):
        doc = tomllib.loads(path.read_text())
        root = path.parent
        issues: list[str] = []
        days = age_days(path)
        docs_root = root / "docs"
        notes_root = root / "notes"
        context_root = root / "context"

        if days >= args.stale_days and doc.get("lifecycle") not in {"done", "paused"}:
            issues.append("stale-active")
        if not doc.get("participants"):
            issues.append("no-participants")
        if not doc.get("linked_refs"):
            issues.append("no-refs")
        if not docs_root.exists():
            issues.append("missing-docs-root")
        if not notes_root.exists():
            issues.append("missing-notes-root")
        if not context_root.exists():
            issues.append("missing-context-root")
        if doc.get("kind") == "doc" and docs_root.exists() and not any(docs_root.iterdir()):
            issues.append("empty-docs")

        status = "ok" if not issues else "needs-attention"
        print(f"{doc['name']}\t{status}\t{days}\t{','.join(issues) or '-'}")
    return 0


def plan_promote_scratchpad(args: argparse.Namespace) -> int:
    workspace_root = args.workspace_root.resolve()
    doc = load_shared_scratchpad_doc(workspace_root, args.name)
    lane_name = args.lane or f"promote-{args.name}"
    print("gr2 prototype scratchpad-promotion plan")
    print(f"scratchpad: {doc['name']}")
    print(f"kind: {doc['kind']}")
    print(f"lifecycle: {doc['lifecycle']}")
    print(f"target repo: {args.target_repo}")
    print(f"target path: {args.target_path}")
    print(f"owner unit: {args.owner_unit}")
    print(f"suggested lane: {lane_name}")
    print("recommended:")
    print(f"  1. create or reuse a feature lane for {args.target_repo} under {args.owner_unit}")
    print(
        f"  2. copy content from shared/scratchpads/{doc['name']}/docs into {args.target_repo}:{args.target_path}"
    )
    print(f"  3. branch and commit in lane {lane_name}")
    print("  4. open a PR once the artifact is ready for formal review")
    if not doc.get("linked_refs"):
        print(
            "warning: scratchpad has no linked refs; traceability should be added before promotion"
        )
    return 0


def recommend_surface(args: argparse.Namespace) -> int:
    recommendation = "feature-lane"
    rationale: list[str] = []

    if args.kind == "review" or args.formal_review:
        recommendation = "review-lane"
        rationale.append("formal review or PR inspection should stay isolated")
    elif args.kind in {"doc", "planning"} and args.collaborative:
        recommendation = "shared-scratchpad"
        rationale.append("shared drafting is lighter than a PR and should not invade private lanes")
    elif args.shared_draft:
        recommendation = "shared-scratchpad"
        rationale.append("explicit shared draft requested")
    elif args.kind == "code" and args.repos > 1:
        recommendation = "feature-lane"
        rationale.append("cross-repo implementation needs one named task context")
    elif args.kind == "code":
        recommendation = "feature-lane"
        rationale.append("private implementation should start in an isolated lane")
    else:
        recommendation = "feature-lane"
        rationale.append("default safe choice is an isolated lane")

    print("gr2 prototype surface recommendation")
    print(f"recommended: {recommendation}")
    print(f"why: {'; '.join(rationale)}")
    print("rules:")
    print("  - use a review lane for formal PR inspection")
    print("  - use a shared scratchpad for collaborative drafting")
    print("  - use a feature lane for implementation work")
    return 0


def next_step(args: argparse.Namespace) -> int:
    workspace_root = args.workspace_root.resolve()
    lane_doc = load_lane_doc(workspace_root, args.owner_unit, args.lane_name)
    print("gr2 prototype next-step")
    print(f"lane: {args.owner_unit}/{lane_doc['lane_name']}")
    print(f"type: {lane_doc['lane_type']}")
    print(f"repos: {', '.join(lane_doc['repos'])}")
    if lane_doc.get("pr_associations"):
        print("mode: review")
        print("recommended:")
        print(
            f"  python3 gr2/gr2/prototypes/lane_workspace_prototype.py plan-exec {workspace_root} {args.owner_unit} {args.lane_name} 'cargo test'"
        )
        print("  inspect the review lane, then return to your feature or home lane")
    elif lane_doc["lane_type"] == "feature":
        print("mode: feature")
        print("recommended:")
        print(
            f"  python3 gr2/gr2/prototypes/lane_workspace_prototype.py plan-exec {workspace_root} {args.owner_unit} {args.lane_name} 'cargo test'"
        )
        print(
            f"  python3 gr2/gr2/prototypes/lane_workspace_prototype.py list-shared-scratchpads {workspace_root}"
        )
    else:
        print("mode: general")
        print("recommended:")
        print(
            f"  python3 gr2/gr2/prototypes/lane_workspace_prototype.py show-lane {workspace_root} {args.owner_unit} {args.lane_name}"
        )
    return 0


def plan_exec(args: argparse.Namespace) -> int:
    workspace_root = args.workspace_root.resolve()
    lane_doc = load_lane_doc(workspace_root, args.owner_unit, args.lane_name)
    leases = load_lane_leases(workspace_root, args.owner_unit, args.lane_name)
    active_conflicts, stale_conflicts = conflicting_leases(leases, "agent:exec-planner", "exec")
    if active_conflicts:
        payload = {
            "status": "blocked",
            "reason": "conflicting-active-lease",
            "lane": lane_doc["lane_name"],
            "owner_unit": lane_doc["owner_unit"],
            "requested_mode": "exec",
            "conflicting_leases": active_conflicts,
        }
        if args.json:
            print(json.dumps(payload, indent=2))
        else:
            print("gr2 lane-exec prototype")
            print("status=blocked reason=conflicting-active-lease")
            for lease in active_conflicts:
                print(
                    f"conflict: actor={lease['actor']} mode={lease['mode']} acquired_at={lease['acquired_at']}"
                )
        return 1
    if stale_conflicts:
        payload = {
            "status": "blocked",
            "reason": "stale-conflicting-lease",
            "lane": lane_doc["lane_name"],
            "owner_unit": lane_doc["owner_unit"],
            "requested_mode": "exec",
            "conflicting_leases": stale_conflicts,
            "hint": "break stale leases with acquire-lane-lease --force or clean them up first",
        }
        if args.json:
            print(json.dumps(payload, indent=2))
        else:
            print("gr2 lane-exec prototype")
            print("status=blocked reason=stale-conflicting-lease")
            for lease in stale_conflicts:
                print(
                    f"stale-conflict: actor={lease['actor']} mode={lease['mode']} expires_at={lease.get('expires_at', '-')}"
                )
        return 1

    selected_repos = lane_doc["repos"]
    if args.repos:
        requested = parse_repo_list(args.repos)
        selected_repos = [repo for repo in selected_repos if repo in requested]

    command_argv = shlex.split(args.command_text)
    rows = []
    for repo in selected_repos:
        rows.append(
            {
                "lane": lane_doc["lane_name"],
                "owner_unit": lane_doc["owner_unit"],
                "repo": repo,
                "branch": lane_doc["branch_map"].get(repo),
                "cwd": str(
                    lane_repo_root(workspace_root, args.owner_unit, args.lane_name, repo)
                ),
                "command": command_argv,
                "shared_context_roots": lane_doc.get("context", {}).get("shared_roots", []),
                "private_context_roots": lane_doc.get("context", {}).get("private_roots", []),
                "fail_fast": lane_doc["exec_defaults"]["fail_fast"],
            }
        )

    if args.json:
        print(json.dumps(rows, indent=2))
    else:
        print("gr2 lane-exec prototype")
        print(
            f"owner={lane_doc['owner_unit']} lane={lane_doc['lane_name']} type={lane_doc['lane_type']} fail_fast={lane_doc['exec_defaults']['fail_fast']}"
        )
        print("LANE\tREPO\tBRANCH\tCWD\tCOMMAND")
        for row in rows:
            print(
                f"{row['lane']}\t{row['repo']}\t{row['branch']}\t{row['cwd']}\t{' '.join(row['command'])}"
            )
    return 0


def main() -> int:
    args = parse_args()
    if args.command == "create-lane":
        return create_lane(args)
    if args.command == "enter-lane":
        outcome = enter_lane(args)
        print(json.dumps(outcome.as_dict(), indent=2))
        return outcome.exit_code
    if args.command == "exit-lane":
        outcome = exit_lane(args)
        print(json.dumps(outcome.as_dict(), indent=2))
        return outcome.exit_code
    if args.command == "current-lane":
        return current_lane(args)
    if args.command == "lane-history":
        return lane_history(args)
    if args.command == "create-review-lane":
        return create_review_lane(args)
    if args.command == "share-lane":
        return share_lane(args)
    if args.command == "create-continuation-lane":
        return create_continuation_lane(args)
    if args.command == "plan-handoff":
        return plan_handoff(args)
    if args.command == "show-lane":
        return show_lane(args)
    if args.command == "list-lanes":
        return list_lanes(args)
    if args.command == "next-step":
        return next_step(args)
    if args.command == "plan-exec":
        return plan_exec(args)
    if args.command == "acquire-lane-lease":
        return acquire_lane_lease(args)
    if args.command == "release-lane-lease":
        return release_lane_lease(args)
    if args.command == "show-lane-leases":
        return show_lane_leases(args)
    if args.command == "create-shared-scratchpad":
        return create_shared_scratchpad(args)
    if args.command == "show-shared-scratchpad":
        return show_shared_scratchpad(args)
    if args.command == "list-shared-scratchpads":
        return list_shared_scratchpads(args)
    if args.command == "audit-shared-scratchpads":
        return audit_shared_scratchpads(args)
    if args.command == "plan-promote-scratchpad":
        return plan_promote_scratchpad(args)
    if args.command == "recommend-surface":
        return recommend_surface(args)
    if args.command == "check-review-requirements":
        return check_review_requirements(args)
    raise SystemExit(f"unknown command: {args.command}")


if __name__ == "__main__":
    sys.exit(main())
