"""The target half of the review visibility rule, applied to the records a push of the root's history would send.

A review record is committed into the root's own tree at `<fields dir>/<member>/records/<pin>/<n>`, so any push of the
root's branch carries it. This module is the one check both doors call: `store push` (inline, before anything is
sent) and the root's pre-push hook (a plain `git push`). It reads every record tree in the history being pushed, takes
each member's declared visibility from the review, and refuses a destination that reads public when a record names a
private member.

Three kinds of record tree sit under `records/<pin>/<n>` (see `grip_cli._member_records`), told apart by POSITIVE shape:
an approval link (a tree holding only `approval.json`), a checks tree (only two-hex-digit directories), and anything
else, which is read as a review and refused when it cannot be read. A test of the form "not a review, so skip" would
let a half-written record through.

A second kind of path travels the same way: a full-mode store commits each member's `layers/<pin>` (a bundle of the
commits that member's own upstream lacks) into the root's tree at `<fields dir>/<member>/layers/<pin>`, so any push of
the root carries a member's unpushed work. A layer names no visibility itself, so it is judged by the review records
beside it: a member that a review record in the pushed history names is judged by that record, like any record; a layer
of a member that NO record declares, sent to a destination that is not host-local, is refused unless the declaration
below names that address (the record's own per-member answer, not a layer-level one).

The store may declare itself private for ONE address: `[store] visibility = "private"` with `origin = "<address>"`
in the root's grip.toml, honoured only when the destination's canonical identity equals that address. gr2 does not
check a host's real visibility; the line is the user's claim.
"""
from __future__ import annotations

import re
import tomllib
from pathlib import Path

from . import gitops
from .layout import FIELDS_DIR, GRIP_DIR

_RECORD_PATH = re.compile(re.escape(FIELDS_DIR) + r"/[^/]+/records/[^/]+/[^/]+")
_LAYER_PATH = re.compile(re.escape(FIELDS_DIR) + r"/[^/]+/layers/[^/]+")
_HEX2 = re.compile(r"[0-9a-f]{2}")


def _git(root: Path, *args: str):
    return gitops.run_argv(["git", "-C", str(root), *args])


def identity(address: str) -> str:
    from .review import ReviewError, canonical_source_identity
    try:
        return canonical_source_identity(address, allow_local=True)
    except ReviewError:
        return address


def declared_private_origin(root: Path, revision: str) -> str | None:
    """The address `[store]` declares private at `revision`, or None. Both keys are required: a declaration with no
    address is not honoured for any."""
    shown = _git(root, "show", f"{revision}:grip.toml")
    if shown.returncode:
        return None
    try:
        store = tomllib.loads(shown.stdout).get("store")
    except tomllib.TOMLDecodeError:
        return None
    if isinstance(store, dict) and store.get("visibility") == "private" and isinstance(store.get("origin"), str):
        return store["origin"] or None
    return None


def record_trees(root: Path, tips: list[str]) -> list[tuple[str, str]]:
    """Every record tree in the history of `tips`, as (path, tree) once per tree. The WHOLE history is walked, never
    the part a tracking ref says the target lacks: tracking refs describe the origin at the last push, not the address
    now, so after a repoint they would skip records already sent elsewhere. `--full-history` keeps a side branch's
    commits that a merge dropped, because they are sent too."""
    walk = _git(root, "log", "--full-history", "--format=%H", *tips, "--", FIELDS_DIR)
    if walk.returncode:
        # a walk that failed found nothing, which must never read as "no records"
        raise RuntimeError(walk.stderr.strip() or "git log of the pushed history failed")
    commits = walk.stdout.split()
    seen: set[str] = set()
    found: list[tuple[str, str]] = []
    for commit in commits:
        listed = _git(root, "ls-tree", "-r", "-d", "-t", "-z", commit, "--", FIELDS_DIR).stdout
        for row in filter(None, listed.split("\0")):
            head, path = row.split("\t", 1)
            _mode, kind, oid = head.split()
            if kind == "tree" and _RECORD_PATH.fullmatch(path) and oid not in seen:
                seen.add(oid)
                found.append((path, oid))
    return found


def layer_paths(root: Path, tips: list[str]) -> list[str]:
    """Every `<fields dir>/<member>/layers/<pin>` blob in the history of `tips`, once per path. A layer is a bundle of
    the commits a member's pin has that its own upstream lacks, committed into the root's tree, so any push of the root
    carries those commits to the destination. The whole history is walked for the reason `record_trees` gives."""
    walk = _git(root, "log", "--full-history", "--format=%H", *tips, "--", FIELDS_DIR)
    if walk.returncode:
        raise RuntimeError(walk.stderr.strip() or "git log of the pushed history failed")
    found: list[str] = []
    for commit in walk.stdout.split():
        listed = _git(root, "ls-tree", "-r", "--name-only", "-z", commit, "--", FIELDS_DIR).stdout
        for path in filter(None, listed.split("\0")):
            if _LAYER_PATH.fullmatch(path) and path not in found:
                found.append(path)
    return found


def _member_dir(path: str) -> str:
    """The member directory of a `<fields dir>/<member>/...` path."""
    return path.split("/")[len(FIELDS_DIR.split("/"))]


def _host_local(destination: str) -> bool:
    from urllib.parse import urlsplit
    parts = urlsplit(destination)
    return (parts.scheme == "file" and not parts.netloc) or Path(destination).is_absolute()


def _shape(root: Path, tree: str) -> str:
    rows = [row.split(None, 3) for row in _git(root, "ls-tree", tree).stdout.splitlines()]
    if rows and all(kind == "blob" and name == "approval.json" for _m, kind, _o, name in rows):
        return "approval"
    if rows and all(kind == "tree" and _HEX2.fullmatch(name) for _m, kind, _o, name in rows):
        return "checks"
    return "review"


def review_states(root: Path, tree: str) -> dict[str, dict[str, str]]:
    """{member key: {"remote", "visibility"?}} of a review record tree. Raises GripCorruptError when it is unreadable."""
    from . import grip as grip_mod
    if not grip_mod._is_field_tree_bind(root, tree):
        # The legacy shape: a schema entry and `repos/<key>/<field>` blobs. Read with the reader the bind path uses, so
        # an old store is judged like any other; a tree that claims no review schema is not a record at all.
        schema = _git(root, "show", f"{tree}:{GRIP_DIR}/schema").stdout.strip()
        if schema != grip_mod._REVIEW_BIND_SCHEMA:
            raise grip_mod.GripCorruptError("not a gr2 pinned review record")
    states = grip_mod._read_repo_state(root, tree, bind=True)
    if not states:
        # an empty answer is a reader that found nothing to read, never "no private member"
        raise grip_mod.GripCorruptError("the record names no member")
    return states


def refuse_private_records(root: Path, tips: list[str], destination: str, *, first_push: bool,
                           declaration_revision: str | None = None) -> None:
    """Raise NativeStoreRefusal (exit 2) when `destination` reads public and a record in the history of `tips` names a
    private member, or when a record cannot be read. Returns None when the push may go."""
    from . import grip as grip_mod
    from .grip_cli import NativeStoreRefusal

    declared = declared_private_origin(root, declaration_revision or tips[0])
    if declared is not None and identity(destination) == identity(declared):
        return
    recorded: set[str] = set()
    for path, tree in record_trees(root, tips):
        if _shape(root, tree) != "review":
            continue
        try:
            states = review_states(root, tree)
        except grip_mod.GripCorruptError as exc:
            raise NativeStoreRefusal(
                f"visibility_unreadable_record: the record at {path} cannot be read ({exc}), so its visibility is "
                f"unknown and the push is refused", 2) from exc
        recorded.update(states)  # the members the record NAMES, not the directory it is filed under
        refusal = grip_mod.visibility_target_refusal(states, destination)
        if refusal:
            way_out = (f"push to a host-local target instead: gr2 store push --to <path>" if first_push else
                       "declare the store private for this address in grip.toml: [store] visibility = \"private\" "
                       f"and origin = \"{destination}\" (gr2 does not check the host; the line is your claim)")
            raise NativeStoreRefusal(
                f"visibility_mismatch: a record in this store ({path}) names {refusal[1]}. The record travels with "
                f"every push of this branch. To go on: {way_out}", 2)

    undeclared = [p for p in layer_paths(root, tips) if _member_dir(p) not in recorded]
    if undeclared and not _host_local(destination):
        way_out = ("push to a host-local target instead: gr2 store push --to <path>" if first_push else
                   "declare the store private for this address in grip.toml: [store] visibility = \"private\" "
                   f"and origin = \"{destination}\" (gr2 does not check the host; the line is your claim)")
        raise NativeStoreRefusal(
            f"visibility_mismatch: this store carries layers ({undeclared[0]}, {len(undeclared)} in all), the commits a "
            f"member's own upstream lacks, for a member no review record declares, and the target {destination!r} is "
            f"not host-local, so it reads public and no store visibility declaration covers it. The layers travel with "
            f"every push of this branch. To go on: {way_out}", 2)
