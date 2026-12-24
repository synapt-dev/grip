"""Workspace-owned disposal authority, distinct from a lane's discovery marker."""
from __future__ import annotations

import hashlib
import json
import os
import tempfile
import time
import tomllib
from pathlib import Path

from .gitops import git, is_ancestor
from .keys import member_path_key
from .layout import grip_dir
from .review_records import is_recorded_folder


class ReviewAllocationError(ValueError):
    pass


class _AbsentTarget(ReviewAllocationError):
    """An open allocation whose target is gone: refused with its own state and next step, not the generic text."""


def allocation_path(workspace: Path, target: Path) -> Path:
    """The allocation record for a lane: `.grip/state/review-allocations` at a native or spec root. At a full-mode
    (griplink) root gr2's own working files live under the root's git dir (spec 13.5 item 8), so `review open` there
    leaves no `.grip/` in the work tree; every writer and reader resolves through here."""
    from .workspace_guidance import is_full_mode_root  # lazy: workspace_guidance reaches root_verbs and grip

    key = hashlib.sha256(str(target.resolve()).encode()).hexdigest()
    root = workspace.resolve()
    if is_full_mode_root(root):
        from .griplink import _git_dir

        return _git_dir(root) / "grip-state" / "review-allocations" / f"{key}.json"
    return grip_dir(root) / "state" / "review-allocations" / f"{key}.json"


def _physical(path: Path) -> list[int]:
    stat = path.stat()
    return [stat.st_dev, stat.st_ino]


def save_allocation(workspace: Path, target: Path, doc: dict) -> None:
    path = allocation_path(workspace, target)
    if path.is_symlink():
        raise ReviewAllocationError("allocation path is a symlink")
    path.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(dir=path.parent, prefix=".allocation-", delete=False) as stream:
        temporary = Path(stream.name)
        stream.write((json.dumps(doc, indent=2) + "\n").encode())
    try:
        os.replace(temporary, path)
    finally:
        temporary.unlink(missing_ok=True)


def record_created_allocation(workspace: Path, target: Path, owner_unit: str,
                              lane_name: str, members: list[Path], *, disposable: bool) -> dict:
    """Called by successful owning creation, never by the marker writer."""
    workspace, target = workspace.resolve(), target.resolve()
    if target == workspace or target in workspace.parents or target in allocation_path(workspace, target).parents:
        raise ReviewAllocationError("review target cannot contain its workspace")
    path = allocation_path(workspace, target)
    if path.exists():
        return require_allocation(workspace, target, owner_unit=owner_unit)
    observed = []
    for member in members:
        member = member.resolve()
        if member != target and target not in member.parents:
            raise ReviewAllocationError("review member escapes allocation")
        gd = member / ".git"
        if not gd.is_dir() or gd.is_symlink():
            raise ReviewAllocationError("allocation requires owned ordinary Git members")
        head = git(member, "rev-parse", "HEAD")
        if head.returncode:
            raise ReviewAllocationError("cannot identify allocated member HEAD")
        observed.append({"path": str(member.relative_to(target)), "identity": _physical(member),
                         "git_identity": _physical(gd), "head": head.stdout.strip()})
    doc = {"version": 1, "workspace": str(workspace), "target": str(target),
           "identity": _physical(target), "owner_unit": owner_unit, "lane_name": lane_name,
           "disposable": disposable, "members": observed, "state": "open"}
    save_allocation(workspace, target, doc)
    return doc


def _read_allocation(workspace: Path, target: Path, *, owner_unit: str | None,
                     check_head: bool) -> dict:
    if target.is_symlink():
        raise ReviewAllocationError("review target is a symlink")
    workspace, target = workspace.resolve(), target.resolve()
    path = allocation_path(workspace, target)
    if target == workspace or target in workspace.parents or target in path.parents:
        raise ReviewAllocationError("refusing workspace/root or allocation-containing target")
    try:
        if path.is_symlink():
            raise ValueError("allocation is a symlink")
        doc = json.loads(path.read_text())
        if doc["version"] != 1 or doc["workspace"] != str(workspace) or doc["target"] != str(target):
            raise ValueError("allocation coordinates differ")
        if owner_unit is not None and doc["owner_unit"] != owner_unit:
            raise ValueError("allocation unit differs")
        if type(doc["disposable"]) is not bool or doc["state"] not in {"open", "closing"} or not isinstance(doc["members"], list) or not doc["members"]:
            raise ValueError("invalid allocation state or members")
        if target.exists():
            if not is_recorded_folder(doc["identity"], target):
                raise ValueError("allocated target physical identity changed")
            for item in doc["members"]:
                relative = Path(item["path"])
                if relative.is_absolute() or ".." in relative.parts:
                    raise ValueError("allocated member escapes target")
                member = target / relative
                if member.is_symlink() or (member != target and target not in member.resolve().parents):
                    raise ValueError("allocated member changed location")
                gd = member / ".git"
                if not gd.is_dir() or gd.is_symlink() or not is_recorded_folder(item["identity"], member) or not is_recorded_folder(item["git_identity"], gd):
                    raise ValueError("allocated Git identity unavailable or changed; operator recovery required")
                if check_head:
                    head = git(member, "rev-parse", "HEAD")
                    if head.returncode or head.stdout.strip() != item["head"]:
                        raise ValueError("allocated member HEAD changed")
        elif doc["state"] != "closing":
            # Still a refusal: a moved lane may hold work, and this record is what lets gr2 reclaim it once back.
            raise _AbsentTarget(
                f"open allocation target is absent: {target} is absent, and gr2 keeps its allocation for it because a "
                "moved lane may hold work. If you moved it, move it back to that path and close the review again.")
        return doc
    except _AbsentTarget:
        raise
    except (OSError, ValueError, KeyError, TypeError) as exc:
        raise ReviewAllocationError(
            f"no valid owning allocation for {target}: {exc}; marker alone cannot authorize deletion. "
            "For an existing managed project review use explicit legacy adoption. Otherwise save work/run "
            "artifacts and reopen into a newly allocated lane; unavailable identity requires operator recovery."
        ) from exc


def require_allocation(workspace: Path, target: Path, *, owner_unit: str | None = None) -> dict:
    """Validate disposal authority, including unchanged member HEADs."""
    return _read_allocation(workspace, target, owner_unit=owner_unit, check_head=True)


def require_member_relationship(workspace: Path, target: Path, owner: str,
                                lane: str, member: Path) -> None:
    """Validate physical project membership without granting disposal or pinning HEAD."""
    doc = _read_allocation(workspace, target, owner_unit=owner, check_head=False)
    if doc["lane_name"] != lane or doc["state"] != "open":
        raise ReviewAllocationError("project review relationship is not active in this lane")
    expected = member_path_key(member.relative_to(target))
    if not any(member_path_key(item["path"]) == expected for item in doc["members"]):
        raise ReviewAllocationError("project allocation does not declare this member")



def _legacy_transport_source(member: Path, expected_repo: str) -> str:
    """Resolve only the existing materializer's expected local mirror transport.

    Workspace/source receipts remain the authority. A cache origin is not an
    arbitrary redirect and this local provenance check is not publisher auth.
    """
    from urllib.parse import unquote, urlsplit
    from .review import canonical_source_identity
    from .open_gr_review import review_cache_root, _pin_transport_location, _mirror_basename

    def location(value: str) -> str:
        if value.startswith("file:"):
            parsed = urlsplit(value)
            if parsed.scheme != "file" or parsed.netloc not in {"", "localhost"} or parsed.query or parsed.fragment:
                raise ValueError("unrecognized local file transport")
            return unquote(parsed.path)
        return value.removeprefix("local:")

    origin = git(member, "remote", "get-url", "origin")
    if origin.returncode:
        raise ValueError("legacy member source origin unavailable")
    transport = location(origin.stdout.removesuffix("\n"))
    direct = canonical_source_identity(transport, allow_local=True)
    if direct == expected_repo:
        return direct
    expected_location = _pin_transport_location(expected_repo)
    cache = review_cache_root().resolve()
    mirror = cache / f"{_mirror_basename(expected_location)}.git"
    actual = Path(transport)
    if not actual.is_absolute() or actual != mirror or actual.is_symlink() or actual.resolve() != mirror or mirror.resolve() != mirror or mirror.is_symlink():
        raise ValueError("legacy member transport is not the owning materializer's expected mirror")
    bare = git(mirror, "rev-parse", "--is-bare-repository")
    source = git(mirror, "remote", "get-url", "origin")
    if bare.returncode or bare.stdout.strip() != "true" or source.returncode:
        raise ValueError("legacy mirror source provenance unavailable")
    identity = canonical_source_identity(location(source.stdout.removesuffix("\n")), allow_local=True)
    if identity != expected_repo:
        raise ValueError("legacy mirror source identity differs from workspace")
    return identity


def adopt_legacy_project_allocation(workspace: Path, owner_unit: str, lane_name: str) -> dict:
    """Deliberate compatibility operation based on independent workspace state.

    The marker/project receipt does not choose the target or grant ownership.
    Standalone lanes without this managed state require operator recovery.
    """
    from gr2.prototypes import lane_workspace_prototype as lanes
    from .review import canonical_source_identity
    from .review_records import review_record_paths, read_review_record_at

    workspace = workspace.resolve()
    lanes.validate_lane_path_component(owner_unit, "owner_unit")
    lanes.validate_lane_path_component(lane_name, "lane_name")
    target = workspace / "reviews" / owner_unit / lane_name
    managed = workspace / "reviews" / owner_unit
    if target.resolve() != target or target.is_symlink() or target.resolve().parent != managed.resolve() or managed.resolve() not in target.resolve().parents:
        raise ReviewAllocationError("legacy project target is outside its managed workspace boundary")
    try:
        definition = tomllib.loads(lanes.lane_file(workspace, owner_unit, lane_name).read_text())
        if definition.get("owner_unit") != owner_unit or definition.get("lane_name") != lane_name or definition.get("lane_type") != "review" or definition.get("creation_source") != "project-review":
            raise ValueError("no independent owning project-review lane definition")
        kind = definition.get("lane_kind", "materialized")
        if kind not in {"materialized", "review-ephemeral"}:
            raise ValueError("legacy lane is not an owned project review")
        unit = lanes.find_unit_spec(workspace, owner_unit)
        spec = lanes.load_workspace_spec(workspace)
        allowed = {r["name"]: r["url"] for r in spec.get("repos", [])}
        members = definition.get("repos", [])
        if not members or len(set(members)) != len(members) or not set(members) <= set(unit.get("repos", [])):
            raise ValueError("legacy review membership is not independently authorized")
        actual = []
        for name in members:
            lanes.validate_lane_path_component(name, "member")
            member = target / "repos" / name
            if member.is_symlink() or target.resolve() not in member.resolve().parents:
                raise ValueError("legacy member target escapes owned root")
            paths = review_record_paths(workspace, owner_unit, lane_name, name, member)
            selected = read_review_record_at(paths, notice=lambda _s: None)
            # Allocation is recovered from workspace-owned canonical evidence, not
            # a member-local legacy receipt that could be planted with the marker.
            if selected is None or not paths.legacy.is_file() or paths.legacy.is_symlink():
                raise ValueError("independent canonical safety evidence unavailable")
            record = json.loads(paths.legacy.read_text())
            if record != selected[0]:
                raise ValueError("active safety differs from independent workspace evidence")
            if set(record) != {"repo", "base", "head", "lane_kind"} or record["lane_kind"] != kind:
                raise ValueError("legacy workspace receipt schema/kind mismatch")
            expected_repo = canonical_source_identity(allowed[name], allow_local=True)
            if record["repo"] != expected_repo or _legacy_transport_source(member, expected_repo) != expected_repo:
                raise ValueError("legacy member source identity differs from workspace")
            head = git(member, "rev-parse", "HEAD")
            base = is_ancestor(member, record["base"], record["head"], via_cwd=True)
            if head.returncode or head.stdout.strip() != record["head"] or base is not True:
                raise ValueError("legacy member HEAD/base differs from workspace safety evidence")
            actual.append(member)
        doc = record_created_allocation(workspace, target, owner_unit, lane_name, actual,
                                        disposable=kind == "review-ephemeral")
        doc["origin"] = "explicit-legacy-workspace-adoption"
        save_allocation(workspace, target, doc)
        return doc
    except (OSError, ValueError, KeyError, TypeError) as exc:
        raise ReviewAllocationError(f"legacy adoption refused: {exc}; preserve evidence for operator recovery") from exc


def list_allocations(workspace: Path) -> list[dict]:
    """Read-only: one row per allocation record under the workspace, oldest record first.

    A record is the workspace's own account of a lane it opened, so a lane removed by hand still has one; a
    marker walk could not see it. ``status`` is ABSENT when the target is gone (the record is kept on purpose:
    a moved lane may hold work), LIVE when the record validates (member HEADs are not checked), CHANGED with its
    ``reason`` when it does not or when the target cannot be stat'ed or read (the OS error is the reason), and
    UNREADABLE with its ``record`` file name when the record cannot be parsed or its target path is unusable.
    One bad row never stops the listing. The caller checks that ``.grip`` exists; a review-allocations path that
    is not a directory raises NotADirectoryError, and one that cannot be read raises its OSError.
    ``age_seconds`` is the RECORD's age (its mtime), not the lane's. ``gr`` and ``bound_heads`` come from the
    lane's marker when the target holds one. Takes no lock and writes nothing."""
    from . import review_run  # lazy: review_run is the marker's home and imports more of gr2 than this module

    workspace = workspace.resolve()
    directory = grip_dir(workspace) / "state" / "review-allocations"
    try:
        records = [p for p in directory.iterdir() if p.suffix == ".json" and not p.name.startswith(".")]
    except FileNotFoundError:
        return []
    now = time.time()
    rows = []
    for record in records:
        try:
            mtime = record.lstat().st_mtime
        except FileNotFoundError:
            continue  # gone between the listing and the read: a close finished, nothing to report
        # Any other error here (EACCES on a directory readable but not searchable) is the directory's, not this
        # record's, so it propagates and the caller refuses; skipping it would list a workspace's lanes as none.
        row: dict = {"record": record.name, "age_seconds": max(0, int(now - mtime)), "_mtime": mtime}
        try:
            if record.is_symlink():
                raise ValueError("record is a symlink")
            doc = json.loads(record.read_text())
            target = Path(doc["target"])
            row.update(lane_name=doc["lane_name"], target=str(target), owner_unit=doc["owner_unit"],
                       state=doc["state"])
        except (OSError, ValueError, KeyError, TypeError) as exc:
            row.update(status="UNREADABLE", reason=f"{type(exc).__name__}: {exc}")
            rows.append(row)
            continue
        # One bad row never stops the listing: a target the OS refuses to resolve is UNREADABLE, one it refuses
        # to stat or read is CHANGED with that error as the reason, and every other row still lists.
        try:
            name_matches = allocation_path(workspace, target).name == record.name
            present = target.exists() or target.is_symlink()
        except ValueError as exc:  # e.g. a NUL in the recorded path
            row.update(status="UNREADABLE", reason=f"target: {type(exc).__name__}: {exc}")
            rows.append(row)
            continue
        except (OSError, RuntimeError) as exc:  # EACCES on a parent; a symlink loop is RuntimeError before 3.13
            row.update(status="CHANGED", reason=f"{type(exc).__name__}: {exc}")
            rows.append(row)
            continue
        if not name_matches:
            row.update(status="CHANGED", reason="record file name does not match its target")
        elif not present:
            row["status"] = "ABSENT"
        else:
            try:
                _read_allocation(workspace, target, owner_unit=None, check_head=False)
                row["status"] = "LIVE"
            except ReviewAllocationError as exc:
                # The wrapped cause is the measured fact; the wrapper's recovery text belongs to the refusing verbs.
                row.update(status="CHANGED", reason=str(exc.__cause__ or exc))
            except (OSError, ValueError, RuntimeError) as exc:
                row.update(status="CHANGED", reason=f"{type(exc).__name__}: {exc}")
            try:
                marker = review_run.find_marker(target) if target.is_dir() else None
                if marker is not None:
                    data = json.loads(marker.read_text())
                    commit = str(data["gr_commit"]).removeprefix("gr:")
                    row["gr"] = f"gr:{commit}"
                    row["bound_heads"] = {str(r["key"]): r.get("bound_head") for r in data.get("repos", [])}
            except (OSError, ValueError, KeyError, TypeError, RuntimeError) as exc:
                row["marker_unreadable"] = f"{type(exc).__name__}: {exc}"
        rows.append(row)
    rows.sort(key=lambda r: (r["_mtime"], r["record"]))
    for row in rows:
        del row["_mtime"]
    return rows
