"""Repo-tier review primitive.

`gr review open` materializes a PR head into an isolated review lane over the
grip#807 reference-clone seam (``ensure_lane_checkout``), and adds the review
behavior the raw lane materialization does not carry:

* the lane must land at the EXPECTED head sha, and the expected sha is bound
  from the host's own advertisement of the PR head, independently of the fetch
  that brings the bytes down — a mismatch REFUSES, never warns (verdict
  binding);
* the import resolution is PRINTED, so the reviewer sees which tree their run
  imports and cannot mistake a machine-wide install for the reviewed code;
* every dispatched execution first asserts its cwd is CONTAINED by the lane
  (a child-routing defect: a dispatched child must not run against the base tree);
* the review is recorded as the (repo, base, head) triple plus a required
  ``lane_kind`` stamp — where ``repo`` is the canonical, transport-independent
  GitHub source identity — a one-entry pin-delta so the project tier can adopt
  it without a second pin spelling, and ``lane_kind`` tells a reader whether the
  head reconstructs independently (``materialized``) or from the author's
  worktree under the bind-time guard (``bound``).

Two destructive operations are fenced: a REUSED lane is never deleted (cleanup
may only remove what this call created), and ``close`` refuses any path that is
not a review lane this tool opened.

This module is the pure, testable core. The Typer verbs are thin shells that
resolve the source repo from the workspace spec and the PR pins from the host,
then call in here.
"""

from __future__ import annotations

import json
import re
import shutil
import subprocess
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from pathlib import Path

from . import gitops
from .clone_exec import CloneExecutionError, IncompleteRemoval, rmtree_or_refuse
from .gitops import ensure_lane_checkout
from .review_records import (
    ReviewRecordLocationError,
    ReviewRecordPaths,
    is_recorded_folder,
    legacy_review_record_path,
    _refuse_pending_publication,
    read_review_record,
    read_review_record_at,
    review_record_paths,
    write_review_record,
    read_close_recovery,
    stage_close_recovery,
    finish_close_recovery,
)

_SHA40 = re.compile(r"\A[0-9a-f]{40}\Z")

# A review receipt is stamped with the KIND of lane it came from, so a reader
# never has to infer the reconstruction guarantee. ``materialized``: an isolated
# clone pinned at the recorded head, reconstructible independently of anything
# else on disk. ``bound``: derived from an author's own worktree at bind time,
# honest only under the clean-tree/HEAD-matches guard the bind imposes. The
# field is REQUIRED on every receipt (by design).
LANE_KINDS = ("materialized", "bound", "review-ephemeral")

Echo = Callable[[str], None]


class ReviewError(Exception):
    """A review-lane operation refused: a wrong head, a broken isolation
    invariant, a dispatched execution whose cwd escapes the lane, or a
    destructive operation whose target could not be proven safe. A refusal is
    terminal — the caller must not proceed as if it were a warning."""


# --------------------------------------------------------------------------- #
# repository identity (transport-independent)
# --------------------------------------------------------------------------- #
_GITHUB_SSH_SCP = re.compile(r"\Agit@github\.com:(?P<owner>[^/]+)/(?P<repo>.+?)(?:\.git)?\Z")
_GITHUB_SSH_URL = re.compile(
    r"\Assh://git@github\.com/(?P<owner>[^/]+)/(?P<repo>[^/?#]+?)(?:\.git)?(?:[/?#].*)?\Z"
)
_GITHUB_HTTPS = re.compile(
    r"\Ahttps?://(?:[^@/]+@)?github\.com/(?P<owner>[^/]+)/(?P<repo>[^/?#]+?)(?:\.git)?(?:[/?#].*)?\Z"
)


def canonical_source_identity(remote_url: str, *, allow_local: bool = False) -> str:
    """Reduce a clone URL to the repository's portable identity.

    Clone transport (SSH vs HTTPS, credentials, a machine path) answers *how the
    bytes arrive*; repository identity answers *which repository they are*. A
    cross-workspace lock needs one key per repository, so SSH and HTTPS clones of
    the same GitHub repo MUST canonicalize to the same bytes:
    ``https://github.com/<owner>/<repo>`` (lowercase, no ``.git``, no
    credentials, no query or fragment).

    A filesystem origin supports local test materialization but is not a
    portable committed-lock identity; it is refused unless ``allow_local`` is
    set, in which case it is marked ``local:<path>`` so it can never masquerade
    as a projectable identity."""
    from .read_review import _redact

    # Checked raw, before any strip: str.strip() drops U+0085, U+001C..U+001F and \t, which would hide them. A caller
    # reading git output removes git's one trailing newline itself (gitops.remote_origin_url). Past the check every
    # control character is refused, so the full strip() only drops whitespace that prints as nothing (U+00A0, U+3000).
    if gitops.unsafe_in_identifier(remote_url or ""):
        # Never a repository identity, a display spoof where printed raw, and a NUL reaches the filesystem as a ValueError.
        raise ReviewError(f"remote_control_character: origin {_redact(remote_url)!r} carries a control character")
    url = (remote_url or "").strip()
    for pattern in (_GITHUB_SSH_SCP, _GITHUB_SSH_URL, _GITHUB_HTTPS):
        match = pattern.match(url)
        if match:
            return f"https://github.com/{match.group('owner').lower()}/{match.group('repo').lower()}"
    if allow_local:
        path = url
        if url.lower().startswith("file://"):
            # A file:// URL and the path it spells are one repository. A
            # non-local host names another machine's path; refuse it rather
            # than alias whatever sits at that path on this one.
            # Slice the raw text, not urlsplit: git reads '#' and '?' in a
            # file:// path literally, and urlsplit would cut them off.
            host, _, rest = url[len("file://"):].partition("/")
            if host.lower() not in ("", "localhost"):
                raise ReviewError(
                    f"origin {_redact(url)!r} names host {host.rpartition('@')[2]!r}; a local "
                    "identity must be a path on this machine."
                )
            # url2pathname is the platform's own reading: /C:/p is C:\p on
            # Windows and stays /p on POSIX, with %-escapes decoded on both.
            # It splits off '#' and '?' itself (3.14), so they go in escaped.
            # A second leading slash (file:////p, file://localhost//p; git
            # takes both) is a UNC-style path, not a local one. url2pathname
            # raises on it only on 3.14 and returns '//p' before that, so it
            # is refused here, the same on every version.
            if rest.startswith("/"):
                raise ReviewError(
                    f"origin {_redact(url)!r} has an extra slash after file://; "
                    "it does not read as a local path."
                )
            # Imported here, not at module top: urllib.request is one of the slow modules the CLI
            # keeps out of its import (tests/test_cli_import_deferred.py).
            from urllib.request import url2pathname

            try:
                path = url2pathname("/" + rest.replace("#", "%23").replace("?", "%3F"))
            except OSError as exc:
                raise ReviewError(
                    f"origin {_redact(url)!r} does not read as a local path: {exc}"
                ) from exc
        return f"local:{Path(path).resolve()}"
    raise ReviewError(
        f"origin {_redact(url)!r} is not a canonical GitHub source; a review record's repo "
        "identity must be a portable https://github.com/<owner>/<repo> (no .git). "
        "A filesystem origin is clone transport, not a lock-projectable identity; "
        "pass allow_local only for a non-portable local test lane."
    )


@dataclass(frozen=True)
class ReviewRecord:
    """The repo-tier review IS this triple: a one-entry pin-delta.

    ``repo`` is the canonical, transport-independent source identity (never a
    clone URL or a local working path), ``base`` and ``head`` are lowercase full
    40-hex commit object IDs. Kept minimal on purpose so a project-tier lock can
    project this record without a second pin spelling.

    ``lane_kind`` (``materialized`` | ``bound``) is REQUIRED so a reader never
    infers the reconstruction guarantee: a materialized lane reconstructs from a
    carried range independently of the author's disk; a bound lane's bytes live
    in the author's worktree and are honest only under the bind-time guard."""

    repo: str
    base: str
    head: str
    lane_kind: str

    def __post_init__(self) -> None:
        if self.lane_kind not in LANE_KINDS:
            raise ReviewError(
                f"review record lane_kind must be one of {LANE_KINDS}, got "
                f"{self.lane_kind!r}"
            )

    def to_dict(self) -> dict[str, str]:
        return {"repo": self.repo, "base": self.base, "head": self.head, "lane_kind": self.lane_kind}


def review_record_path(workspace_root: Path | str, owner_unit: str | None = None,
                       lane_name: str | None = None, member: str | None = None,
                       lane_repo_root: Path | str | None = None) -> Path:
    """The Git-resolved safety receipt for one exact lane member."""
    if lane_repo_root is None:
        return legacy_review_record_path(workspace_root)
    return review_record_paths(workspace_root, owner_unit, lane_name, member, lane_repo_root).current


def assert_cwd_contained(cwd: Path | str, lane_root: Path | str) -> Path:
    """Refuse any execution whose working directory is not the lane or a
    descendant of it (a dispatched child must not route its execution out of the
    isolated lane). Returns the resolved cwd on success."""
    cwd_r = Path(cwd).resolve()
    lane_r = Path(lane_root).resolve()
    if cwd_r != lane_r and lane_r not in cwd_r.parents:
        raise ReviewError(
            f"dispatched execution cwd {cwd_r} escapes the review lane {lane_r}; "
            "refusing to run — a review command must execute inside its lane"
        )
    return cwd_r


def _require_sha(label: str, value: str) -> str:
    if not isinstance(value, str) or not _SHA40.match(value):
        raise ReviewError(f"{label} must be a lowercase full 40-hex commit sha, got {value!r}")
    return value


def host_pr_head_oid(source_repo_root: Path, pr_number: int, *, remote: str = "origin") -> str:
    """The host's own OID for a PR head, read straight from the remote's ref
    advertisement (``ls-remote``) — independent of any local fetch. This is the
    authority ``expected_head_sha`` must be bound from, so that a wrong or
    tampered fetch (whose local ref would otherwise be compared against itself)
    is detectable."""
    from .read_review import _redact

    ref = f"refs/pull/{pr_number}/head"
    result = gitops.git(Path(source_repo_root), "ls-remote", remote, ref)
    try:
        oid = gitops.ls_remote_oid(result.stdout, ref) if result.returncode == 0 else None
    except ValueError as exc:
        raise ReviewError(f"cannot read the host OID for PR {pr_number} on {_redact(remote)!r}: {exc}") from None
    if not oid:
        raise ReviewError(
            f"cannot read the host OID for PR {pr_number} ({ref}) on {_redact(remote)!r}: "
            f"{result.stderr.strip() or 'ref not advertised'}"
        )
    oid = oid.lower()
    if not _SHA40.match(oid):
        raise ReviewError(f"host advertised a non-sha OID for PR {pr_number}: {oid!r}")
    return oid


def preflight_review_lane(
    *,
    source_repo_root: Path,
    review_branch: str,
    expected_head_sha: str,
    base_sha: str,
    lane_repo_root: Path,
    workspace_root: Path,
    owner_unit: str | None = None,
    lane_name: str | None = None,
    member: str | None = None,
    ephemeral: bool = False,
):
    """Every refusal ``open_review_lane`` can make before it clones, as a pure read.

    Nothing here writes. A caller that opens several members (a project review) runs this for each
    member BEFORE it materializes any of them, so a later member's refusal leaves no earlier member on
    disk. ``open_review_lane`` calls it first, so a single-repo open refuses exactly as it did.
    Returns the review record paths, which the open then writes to."""
    source_repo_root = Path(source_repo_root)
    lane_repo_root = Path(lane_repo_root)
    try:
        record_paths = review_record_paths(
            workspace_root, owner_unit, lane_name, member, lane_repo_root
        )
    except ReviewRecordLocationError as exc:
        raise ReviewError(str(exc)) from exc
    _require_sha("expected head", expected_head_sha)
    _require_sha("base pin", base_sha)

    # Verdict binding, BEFORE materializing: the fetched source ref must equal
    # the host-observed head. A mismatch refuses; it never warps the lane into
    # a different commit and calls it the PR, and it never reaches the seam.
    actual = gitops.git(source_repo_root, "rev-parse", "--verify", f"{review_branch}^{{commit}}")
    if actual.returncode != 0:
        raise ReviewError(
            f"review branch {review_branch!r} does not resolve in {source_repo_root}: "
            f"{actual.stderr.strip() or actual.stdout.strip()}"
        )
    if actual.stdout.strip() != expected_head_sha:
        raise ReviewError(
            f"review head mismatch: {review_branch} fetched {actual.stdout.strip()} but the "
            f"host advertises {expected_head_sha} for this PR; refusing to open a review on a "
            "head that is not the one the host is serving"
        )

    # A lane dir that already exists at another head is preserved, never reused: the same refusal the
    # clone seam makes later, read here without touching the dir. The ephemeral arm words it its own way.
    if lane_repo_root.exists():
        existing = gitops.current_head_sha(lane_repo_root)
        if existing != expected_head_sha:
            if ephemeral:
                raise ReviewError(
                    f"an existing review lane at {lane_repo_root} is at {existing!r}, not the "
                    f"requested head {expected_head_sha}; run `review close` to drop it, then reopen."
                )
            raise ReviewError(
                f"an existing review lane at {lane_repo_root} is not the requested head "
                f"{expected_head_sha}. It is preserved unchanged (it may hold uncommitted "
                "review notes); run `review close` to drop it, then reopen."
            )
    return record_paths


def open_review_lane(
    *,
    source_repo_root: Path,
    review_branch: str,
    expected_head_sha: str,
    base_sha: str,
    lane_repo_root: Path,
    workspace_root: Path,
    allow_local: bool = False,
    ephemeral: bool = False,
    repo_name: str | None = None,
    owner_unit: str | None = None,
    lane_name: str | None = None,
    member: str | None = None,
    workspace_evidence: bool = False,
    echo: Echo = print,
) -> ReviewRecord:
    """Materialize the review lane at the expected head and record the triple.

    ``expected_head_sha`` is the host-observed PR head (see ``host_pr_head_oid``);
    ``review_branch`` must exist in the source and hold the fetched head. A
    source ref that does not match ``expected_head_sha`` is a raced or tampered
    head and REFUSES before anything is materialized. A REUSED lane is never
    deleted: cleanup removes only a lane this call created."""
    source_repo_root = Path(source_repo_root)
    lane_repo_root = Path(lane_repo_root)
    record_paths = preflight_review_lane(
        source_repo_root=source_repo_root,
        review_branch=review_branch,
        expected_head_sha=expected_head_sha,
        base_sha=base_sha,
        lane_repo_root=lane_repo_root,
        workspace_root=workspace_root,
        owner_unit=owner_unit,
        lane_name=lane_name,
        member=member,
        ephemeral=ephemeral,
    )

    # 2. Canonical, transport-independent repo identity — never the clone URL or
    #    a local working path.
    repo_identity = canonical_source_identity(
        gitops.remote_origin_url(source_repo_root) or "", allow_local=allow_local
    )

    # 3. Materialize over the #807 seam. Capture created-vs-reused: it decides
    #    whether cleanup below is permitted to delete anything.
    # ``review_branch`` selects the source object. The local lane branch is a
    # separate safe name, so a caller that supplies an immutable SHA never turns
    # that SHA into a mutable branch selector at the clone seam.
    # The destination is one review lane, so its local branch is intentionally
    # stable across a later reopen. The immutable seed, not this branch spelling,
    # decides which commit is reviewed.
    lane_branch = "grip-review/open"
    if ephemeral:
        # A review-ephemeral lane is a blobless+sparse clone from the persistent
        # mirror -- NEVER the work-lane clone seam (materialize_lane_clone), whose
        # 8.1/8.2 invariants guard MUTABLE lanes. It is read-only and rm -rf'd on
        # close, so those invariants exceed its needs; blobless keeps the whole
        # commit+tree graph the review uses.
        from . import review_ephemeral
        if lane_repo_root.exists():
            existing = gitops.current_head_sha(lane_repo_root)
            if existing != expected_head_sha:
                raise ReviewError(
                    f"an existing review lane at {lane_repo_root} is at {existing!r}, not the "
                    f"requested head {expected_head_sha}; run `review close` to drop it, then reopen."
                )
            first_materialize = False
        else:
            review_ephemeral.materialize_review_ephemeral(
                mirror=source_repo_root, dest=lane_repo_root,
                head=expected_head_sha, base=base_sha,
                repo_name=(repo_name or source_repo_root.name.removesuffix(".git")),
            )
            first_materialize = True
        lane_head = gitops.git(lane_repo_root, "rev-parse", "HEAD")
        if lane_head.returncode != 0 or lane_head.stdout.strip() != expected_head_sha:
            if first_materialize:
                try:
                    rmtree_or_refuse(lane_repo_root)
                except IncompleteRemoval as cleanup_exc:
                    raise ReviewError(
                        f"review-ephemeral lane is at {lane_head.stdout.strip()!r}, not the "
                        f"expected head {expected_head_sha}, AND it could not be fully "
                        f"discarded: {cleanup_exc}"
                    ) from cleanup_exc
            raise ReviewError(
                f"review-ephemeral lane is at {lane_head.stdout.strip()!r}, not the expected "
                f"head {expected_head_sha}; lane discarded"
            )
        echo(f"review lane (ephemeral): {lane_repo_root.resolve()}")
        record = ReviewRecord(repo=repo_identity, base=base_sha, head=expected_head_sha,
                              lane_kind=review_ephemeral.REVIEW_EPHEMERAL_KIND)
        write_review_record(record_paths, record.to_dict(), workspace_evidence=workspace_evidence)
        return record
    try:
        first_materialize = ensure_lane_checkout(
            source_repo_root=source_repo_root,
            target_repo_root=lane_repo_root,
            branch=lane_branch,
            seed_commit=expected_head_sha,
            workspace_root=workspace_root,
        )
    except CloneExecutionError as exc:
        # The clone seam checks the requested seed during reuse, before it can
        # mutate a reviewer-owned lane. Translate that refusal into the review
        # contract's existing preservation wording.
        if lane_repo_root.exists() and gitops.current_head_sha(lane_repo_root) != expected_head_sha:
            raise ReviewError(
                f"an existing review lane at {lane_repo_root} is not the requested head "
                f"{expected_head_sha}. It is preserved unchanged (it may hold uncommitted "
                "review notes); run `review close` to drop it, then reopen."
            ) from exc
        raise ReviewError(str(exc)) from exc

    # 4. The lane must be at the expected head. On a FRESH lane, materialize
    #    binds HEAD to the seed, so a mismatch is a genuine fault and the lane we
    #    just made is discarded. On a REUSED lane, materialize leaves it
    #    byte-for-byte (grip#807 never resets/fetches/switches), so a mismatch
    #    means the reviewer already has an open lane at another head — REFUSE and
    #    PRESERVE it (their uncommitted notes are exactly what this primitive
    #    exists to protect); only an explicit `review close` may remove it.
    lane_head = gitops.git(lane_repo_root, "rev-parse", "HEAD")
    if lane_head.returncode != 0 or lane_head.stdout.strip() != expected_head_sha:
        if first_materialize:
            try:
                rmtree_or_refuse(lane_repo_root)
            except IncompleteRemoval as cleanup_exc:
                raise ReviewError(
                    f"freshly materialized lane is at {lane_head.stdout.strip()!r}, not "
                    f"the expected head {expected_head_sha}, AND it could not be fully "
                    f"discarded: {cleanup_exc}"
                ) from cleanup_exc
            raise ReviewError(
                f"freshly materialized lane is at {lane_head.stdout.strip()!r}, not the "
                f"expected head {expected_head_sha}; lane discarded"
            )
        raise ReviewError(
            f"an existing review lane at {lane_repo_root} is at "
            f"{lane_head.stdout.strip()!r}, not the requested head {expected_head_sha}. "
            "It is preserved unchanged (it may hold uncommitted review notes); run "
            "`review close` to drop it, then reopen."
        )

    # 5. Print import resolution: name the lane so a reviewer cannot mistake a
    #    machine-wide install for the reviewed tree (the PYTHONPATH trap).
    src_dir = lane_repo_root / "src"
    pythonpath = src_dir if src_dir.is_dir() else lane_repo_root
    echo(f"review lane: {lane_repo_root.resolve()}")
    echo(
        f"import resolution: PYTHONPATH={pythonpath.resolve()} — run the review "
        "from the lane so imports resolve to the reviewed tree, not a "
        "machine-wide install"
    )

    # 6. Record the triple plus the lane kind. This path always materializes an
    #    isolated clone pinned at the expected head, so the receipt is stamped
    #    ``materialized`` — reconstructible independently of any author worktree.
    record = ReviewRecord(repo=repo_identity, base=base_sha, head=expected_head_sha, lane_kind="materialized")
    write_review_record(record_paths, record.to_dict(), workspace_evidence=workspace_evidence)
    return record


def fetched_review_head(source_repo_root: Path, review_branch: str) -> str:
    """The commit `review_branch` names in the source: the PR head a checkout fetched."""
    actual = gitops.git(Path(source_repo_root), "rev-parse", "--verify", f"{review_branch}^{{commit}}")
    if actual.returncode != 0:
        raise ReviewError(
            f"review branch {review_branch!r} does not resolve in {source_repo_root}: "
            f"{actual.stderr.strip() or actual.stdout.strip()}"
        )
    return actual.stdout.strip()


def pr_lane_record(*, source_repo_root: Path, head_sha: str, base_sha: str, allow_local: bool = False) -> ReviewRecord:
    """The ``(repo, base, head, lane_kind)`` receipt for a PR lane `review checkout-pr` is about to make,
    worked out BEFORE the lane exists, so a refusal here leaves nothing on disk. ``head_sha`` is the PR head
    the checkout fetched."""
    _require_sha("fetched head", head_sha)
    _require_sha("base pin", base_sha)
    repo_identity = canonical_source_identity(
        gitops.remote_origin_url(Path(source_repo_root)) or "", allow_local=allow_local
    )
    return ReviewRecord(repo=repo_identity, base=base_sha, head=head_sha, lane_kind="materialized")


def record_checked_out_pr_lane(
    record: ReviewRecord,
    *,
    lane_repo_root: Path,
    workspace_root: Path,
    owner_unit: str,
    lane_name: str,
    member: str,
    pr_number: int,
) -> None:
    """Write ``record`` for a lane `review checkout-pr` materialized, the same receipt `open_review_lane`
    writes, so `close_review_lane` can drop it. A lane whose HEAD is not the record's head (the PR head the
    checkout fetched) is refused and nothing is recorded; the refusal prints the one `review close` command,
    its lane named, that drops this lane as printed."""
    lane_repo_root = Path(lane_repo_root)
    try:
        record_paths = review_record_paths(workspace_root, owner_unit, lane_name, member, lane_repo_root)
    except ReviewRecordLocationError as exc:
        raise ReviewError(str(exc)) from exc
    lane_head = gitops.git(lane_repo_root, "rev-parse", "HEAD")
    if lane_head.returncode != 0 or lane_head.stdout.strip() != record.head:
        import shlex
        close = shlex.join(["gr2", "review", "close", str(workspace_root), owner_unit, member, str(pr_number),
                            "--lane", lane_name])
        raise ReviewError(
            f"review lane {lane_repo_root} is at {lane_head.stdout.strip()!r}, not the fetched PR head "
            f"{record.head}; refusing to record it as that review. If the PR moved since this lane was made, "
            f"run `{close}` and check it out again"
        )
    write_review_record(record_paths, record.to_dict())


def run_in_review_lane(
    lane_repo_root: Path,
    command: Sequence[str],
    *,
    cwd: Path | str | None = None,
    echo: Echo = print,
) -> subprocess.CompletedProcess:
    """Dispatch a review command inside the lane, refusing BEFORE spawning if
    its cwd escapes the lane.

    This is the one place the review primitive spawns a child, so it is where
    the cwd-containment gate must fire (a dispatched child routing its execution
    out of the isolated lane is the defect). The assertion runs before
    ``subprocess.run``, never after — a child that has already started outside
    the lane has already read the wrong tree."""
    lane_repo_root = Path(lane_repo_root)
    run_cwd = assert_cwd_contained(cwd if cwd is not None else lane_repo_root, lane_repo_root)
    echo(f"review dispatch (cwd={run_cwd}): {' '.join(command)}")
    return subprocess.run(list(command), cwd=run_cwd)


def close_review_lane(
    *, lane_repo_root: Path, review_lane_root: Path, workspace_root: Path | None = None,
    owner_unit: str | None = None, lane_name: str | None = None,
    member: str | None = None, echo: Echo = print
) -> None:
    """Drop a review lane, refusing anything the tool does not own.

    ``close`` is a recursive delete, and **provenance cannot come from the
    record**: every field of the record is attacker-suppliable, so a same-origin
    clone with a fully self-consistent planted record (matching repo, its own
    HEAD) could otherwise route a delete at an arbitrary directory. Repo identity
    is not lane provenance.

    So the PRIMARY gate is a property the tool owns and a foreign clone cannot
    forge: the target must resolve STRICTLY BENEATH ``review_lane_root`` — the
    lane tree this tool manages under the workspace. A path outside that tree, or
    the root ITSELF, is refused before anything it contains is read, whatever
    record it carries. The root itself is refused deliberately: a recursive delete
    of the managed root would take every sibling lane and the lane index with it,
    so a self-consistent record planted AT the root must not license it — only a
    strict descendant (an individual lane's own clone) is a legitimate target.

    The record checks — owned ``.git`` directory, a well-formed
    ``(repo, base, head, lane_kind)`` receipt, repo matching the lane's own
    origin, and HEAD matching the recorded head — are SECONDARY consistency checks INSIDE that
    boundary: they catch a corrupted or MOVED lane (a reviewer commit or reset
    that means the lane may hold work), not a foreign one. The base workspace is
    never touched — only the lane clone is removed."""
    if Path(lane_repo_root).is_symlink():
        raise ReviewError("refusing to close a symlink lane")
    lane = Path(lane_repo_root).resolve()
    root = Path(review_lane_root).resolve()

    # PRIMARY, forgery-proof: STRICTLY beneath the tool-managed review-lane root.
    # `root in lane.parents` is true only when root is a proper ancestor of lane,
    # so this refuses both a path outside the tree AND the root itself (aiming the
    # delete at the root would take every sibling lane and the index with it).
    if root not in lane.parents:
        raise ReviewError(
            f"{lane} is not strictly beneath the review-lane root {root} this tool manages "
            "(a path outside the tree, or the root itself, is refused); refusing to delete, "
            "whatever record it carries."
        )

    recovery = None
    paths = None
    if owner_unit is not None and lane_name is not None and member is not None:
        try:
            # On interrupted removal Git metadata may be absent. Canonical
            # coordinates are still known, and the retained legacy path is fixed.
            paths = review_record_paths(workspace_root, owner_unit, lane_name, member, lane)
            recovery = read_close_recovery(paths, lane, root)
        except (ReviewRecordLocationError, OSError) as exc:
            raise ReviewError(str(exc)) from exc
    if not lane.exists():
        if recovery is not None:
            try:
                finish_close_recovery(paths, lane, recovery)
            except (ReviewRecordLocationError, OSError) as exc:
                raise ReviewError(str(exc)) from exc
        echo(f"no review lane at {lane}")
        return

    # SECONDARY consistency, inside the owned boundary.
    git_dir = lane / ".git"
    if owner_unit is None or lane_name is None or member is None:
        try:
            local_record = legacy_review_record_path(lane)
            _refuse_pending_publication(ReviewRecordPaths(local_record, local_record, lane).publication_pending)
        except (ReviewRecordLocationError, OSError) as exc:
            raise ReviewError(str(exc)) from exc
        try:
            record = json.loads(local_record.read_text())
        except (OSError, json.JSONDecodeError, ReviewRecordLocationError):
            record = None
    else:
        try:
            if paths is None:
                paths = review_record_paths(workspace_root, owner_unit, lane_name, member, lane)
        except ReviewRecordLocationError as exc:
            raise ReviewError(str(exc)) from exc
        if recovery is not None:
            if not is_recorded_folder(recovery["target_identity"], lane):
                raise ReviewError("close target physical identity changed; retaining recovery")
            if not git_dir.is_dir() or git_dir.is_symlink():
                raise ReviewError("close target Git identity unavailable; retaining recovery for operator action")
            if not is_recorded_folder(recovery["git_identity"], git_dir):
                raise ReviewError("close target Git identity changed; retaining recovery")
            for name, retained in recovery["receipts"].items():
                path = Path(name)
                if path.is_symlink() or (path.exists() and path.read_bytes() != bytes.fromhex(retained)):
                    raise ReviewError("review receipt changed during close; retaining recovery")
            try:
                original = json.loads(bytes.fromhex(recovery["receipts"][recovery["selected"]]))
            except (ValueError, UnicodeError) as exc:
                raise ReviewError("retained selected receipt is malformed") from exc
            located = (original, Path(recovery["selected"]))
        else:
            located = read_review_record_at(paths, notice=echo)
        record, record_path = located if located is not None else (None, None)
    if not (git_dir.is_dir() and not git_dir.is_symlink()) or record is None:
        raise ReviewError(
            f"{lane} lacks an owned .git directory or the review record; refusing to "
            "delete even inside the lane tree."
        )
    if set(record) != {"repo", "base", "head", "lane_kind"} or not (
        isinstance(record.get("repo"), str)
        and record["repo"]
        and _SHA40.match(str(record.get("base", "")))
        and _SHA40.match(str(record.get("head", "")))
        and record.get("lane_kind") in LANE_KINDS
    ):
        raise ReviewError(
            f"{lane} review record is not a well-formed (repo, base, head, lane_kind) receipt; "
            "refusing to delete."
        )
    lane_identity = canonical_source_identity(
        gitops.remote_origin_url(lane) or "", allow_local=True
    )
    if record["repo"] != lane_identity:
        raise ReviewError(
            f"{lane} review record repo {record['repo']!r} does not match the lane's own "
            f"origin identity {lane_identity!r}; refusing to delete."
        )
    lane_head = gitops.git(lane, "rev-parse", "HEAD")
    if lane_head.returncode != 0 or lane_head.stdout.strip() != record["head"]:
        raise ReviewError(
            f"{lane} is at HEAD {lane_head.stdout.strip()!r}, not the recorded review head "
            f"{record['head']}; the lane has moved (a commit, reset, or repointed clone) and "
            "may hold work — refusing to delete. Reset it to the recorded head, or remove it "
            "by hand once you have saved anything you need."
        )

    # Keep exact current AND legacy safety bytes outside the clone. Incomplete
    # close evidence is never accepted as active PR identity by the readers.
    if owner_unit is not None and lane_name is not None and member is not None:
        try:
            assert record_path is not None
            if recovery is None:
                recovery = stage_close_recovery(paths, lane, root, record_path)
        except (OSError, ReviewRecordLocationError) as exc:
            raise ReviewError(
                f"close recovery could not be retained: {exc}; refusing to delete the lane"
            ) from exc

    try:
        shutil.rmtree(lane)
        if recovery is not None:
            finish_close_recovery(paths, lane, recovery)
    except (OSError, ReviewRecordLocationError) as exc:
        where = f"; recovery at {paths.closing}" if recovery is not None else ""
        raise ReviewError(f"review close did not complete: {exc}{where}") from exc
    echo(f"review lane dropped: {lane}")


def adopt_review_lane(
    *, lane_repo_root: Path, review_lane_root: Path, source_repo_root: Path, review_branch: str,
    workspace_root: Path, owner_unit: str, lane_name: str, member: str, echo: Echo = print
) -> ReviewRecord:
    """Write the review record an older build never wrote, for a lane the caller names, so the normal
    `close_review_lane` can drop it. Nothing here deletes, and nothing is relaxed in close.

    The record is earned from what the lane itself shows, never from the caller: the lane is strictly
    beneath the managed review-lane root, owns a real ``.git`` directory, carries no record yet, has the
    same origin identity as the workspace member, and its HEAD is the PR head the workspace fetched for this
    review (``review_branch`` in the member, the branch `review checkout-pr` fetched into). An ordinary clone
    of the same repo sits at some other commit and is refused; a directory that is not a repository has no
    HEAD and is refused. A lane holding local work (see `_adopt_local_work`) is refused before anything is
    written, since the close that follows deletes the lane."""
    if Path(lane_repo_root).is_symlink():
        raise ReviewError("refusing to adopt a symlink lane")
    lane = Path(lane_repo_root).resolve()
    root = Path(review_lane_root).resolve()
    if root not in lane.parents:
        raise ReviewError(f"{lane} is not strictly beneath the review-lane root {root}; refusing to adopt it.")
    git_dir = lane / ".git"
    if not (git_dir.is_dir() and not git_dir.is_symlink()):
        raise ReviewError(f"{lane} has no owned .git directory, so it is not a review lane; refusing to adopt it.")
    try:
        paths = review_record_paths(workspace_root, owner_unit, lane_name, member, lane)
        existing = read_review_record_at(paths, notice=echo)
    except (ReviewRecordLocationError, OSError) as exc:
        raise ReviewError(str(exc)) from exc
    if existing is not None:
        raise ReviewError(f"{lane} already carries a review record; close it without --adopt.")
    source = Path(source_repo_root)
    source_identity = canonical_source_identity(gitops.remote_origin_url(source) or "", allow_local=True)
    lane_identity = canonical_source_identity(gitops.remote_origin_url(lane) or "", allow_local=True)
    if lane_identity != source_identity:
        raise ReviewError(
            f"{lane} has origin identity {lane_identity!r}, not the workspace member's {source_identity!r}; "
            "it is not a review lane of this member, refusing to adopt it."
        )
    head = fetched_review_head(source, review_branch)
    lane_head = gitops.git(lane, "rev-parse", "HEAD")
    if lane_head.returncode != 0 or lane_head.stdout.strip() != head:
        raise ReviewError(
            f"{lane} is at HEAD {lane_head.stdout.strip()!r}, not the review head {head} the workspace "
            f"fetched as {review_branch!r}; it is not that review lane (or it has moved), refusing to adopt it."
        )
    work = _adopt_local_work(lane, head, source)
    if work:
        raise ReviewError(
            f"{lane} holds work that exists nowhere else, and close would delete it; commit and push it, "
            "or move it out, then adopt again (nothing was recorded):\n  " + "\n  ".join(work)
        )
    # The base an older build never recorded: where the review head meets the member's checkout.
    base = gitops.real_history_run(source, "merge-base", head, "HEAD", via_cwd=True)
    if base.returncode != 0 or not _SHA40.match(base.stdout.strip()):
        raise ReviewError(f"no merge-base between {head} and {source} HEAD; refusing to adopt {lane}.")
    # Close deletes the lane, so adopt only a review the member's checkout already holds. Any answer but
    # yes refuses: a squash or rebase merge leaves the head off the base and is refused on the safe side.
    if gitops.is_ancestor(source, head, "HEAD") is not True:
        raise ReviewError(
            f"the review head {head} is not merged into {source} HEAD, so {lane} may be the only copy of the "
            "review; refusing to adopt it (nothing was recorded). If the PR is merged another way, check the "
            "lane holds nothing you need and remove it by hand."
        )
    record = ReviewRecord(repo=lane_identity, base=base.stdout.strip(), head=head, lane_kind="materialized")
    write_review_record(paths, record.to_dict())
    echo(f"review lane adopted: {lane} (head {head})")
    return record


def _member_has(source: Path, shas: list[str]) -> list[str]:
    """The shas the workspace member has as commits, read offline by `cat-file --batch-check`."""
    if not shas:
        return []
    proc = gitops.run(source, "cat-file", "--batch-check=%(objectname) %(objecttype)", input="\n".join(shas) + "\n")
    if proc.returncode != 0:
        raise ReviewError(f"could not read the workspace member {source} (git cat-file); refusing to adopt.")
    return [parts[0] for parts in (line.split() for line in proc.stdout.splitlines()) if parts[1:] == ["commit"]]


def _member_publishes(source: Path, shas: list[str]) -> list[str]:
    """The shas some ref of the workspace member contains, read offline by `for-each-ref --contains`.
    Having the commit is not enough: an unreachable object lasts only until the member's gc."""
    published = []
    for sha in _member_has(source, shas):
        proc = gitops.run(source, "for-each-ref", "--count=1", "--format=%(objectname)", "--contains", sha)
        if proc.returncode != 0:
            raise ReviewError(f"could not read the workspace member {source} (git for-each-ref); refusing to adopt.")
        if proc.stdout.strip():
            published.append(sha)
    return published


def _adopt_local_work(lane: Path, head: str, source: Path) -> list[str]:
    """What a lane holds that exists nowhere else, by the same probes the reconstruction close uses: a
    staged, unstaged or untracked change, a stash, or a commit (on any ref or only in a reflog) that the
    workspace member does not have and the review head does not contain. Unlike that close, nothing is
    allowlisted: an old lane carries no run receipt to name the review's own files. Work `git status`
    cannot see is probed too: a file marked assume-unchanged or skip-worktree, and a linked worktree
    whose index and HEAD live inside the lane's `.git`. The lane's own remote-tracking refs are not
    taken on its word (one can outlive its branch upstream); a tip counts as published only when a
    ref of the member contains that commit. A probe git cannot answer refuses too. Files git ignores are not examined."""

    def ask(*args: str) -> str:
        proc = gitops.git(lane, *args)
        if proc.returncode != 0:
            raise ReviewError(
                f"could not read {lane} (its {args[0]} probe): {(proc.stderr or proc.stdout).strip()}; refusing to adopt it."
            )
        return proc.stdout

    found = [f"uncommitted work: {line}" for line in ask("status", "--porcelain", "--untracked-files=all").splitlines()]
    # `ls-files -v` tags a file marked assume-unchanged in lowercase and one marked skip-worktree `S`;
    # `git status` hides an edit to either.
    for line in ask("ls-files", "-v").splitlines():
        tag, _, name = line.partition(" ")
        if tag.islower() or tag.upper() == "S":
            found.append(f"a file git status does not show (assume-unchanged or skip-worktree): {name}")
    worktrees = [line for line in ask("worktree", "list", "--porcelain").splitlines() if line.startswith("worktree ")]
    if len(worktrees) > 1:
        found.append(f"linked worktrees, whose index and HEAD live in this lane: {', '.join(w[9:] for w in worktrees[1:])}")
    stashes = ask("stash", "list", "--format=%H").split()
    if stashes:
        found.append(f"a stash ({len(stashes)} entr{'y' if len(stashes) == 1 else 'ies'})")
    published = _member_publishes(source, ask("for-each-ref", "--format=%(objectname)", "refs/remotes").split())
    # A clone carries its remote's tags as local tags and git keeps no remote-tag refs, so what a remote holds under
    # a tag counts as published too, by the one reader lane remove uses; a remote that
    # cannot be asked refuses. Through stdin, as ^sha lines. The stashes are reported above, so their commits are
    # left out here.
    from .app import _remote_tag_shas
    try:
        held = _remote_tag_shas(lane, removing=lane)
    except SystemExit as exc:
        raise ReviewError(f"could not read {lane} (its tag probe): {exc}; refusing to adopt it.") from None
    listed = gitops.run_argv(["git", "rev-list", "--exclude=refs/stash", "--all", "--reflog", "--not", *published, head,
                              *stashes, "--stdin"], cwd=lane, input="".join(f"^{sha}\n" for sha in held))
    if listed.returncode != 0:
        raise ReviewError(f"could not read {lane} (its rev-list probe): {(listed.stderr or listed.stdout).strip()}; "
                          "refusing to adopt it.")
    unpublished = listed.stdout.split()
    if unpublished:
        found.append(f"unpublished commits: {', '.join(c[:12] for c in unpublished)}")
    return found
