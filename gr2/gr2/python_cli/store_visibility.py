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

Both kinds stand in one more place. A store may hold FIELD-COMMITS (`member_field_tree`): the record of a member is
then a commit of its own, a parent of the root's commit, with the layers in its entry 7 and the records in its entry 9.
The root's tree names no path for them, so they are looked for by commit, in the same history, and judged by the same
rule.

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
_FIELD_ENTRY = re.compile(r"([0-9]{3})\.")
_FIELD_ENTRIES = (":(top,glob)007.*/**", ":(top,glob)009.*/**")   # layers and records, by number: the name is a hint
_FIELD_SCHEMA = "dev.synapt.grip.field."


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


def field_commits(root: Path, tips: list[str]) -> list[tuple[str, dict[int, tuple[str, str]]]]:
    """Every field-commit in the history of `tips` that carries a layer or a record, as (commit, {field number: (entry
    name, object)}). It is told by its schema entry, so a folder of the user's own that has such a name is not one."""
    # --no-literal-pathspecs: with GIT_LITERAL_PATHSPECS set, git would read the two patterns as plain file names
    walk = _git(root, "--no-literal-pathspecs", "log", "--full-history", "--format=%H", *tips, "--", *_FIELD_ENTRIES)
    if walk.returncode:
        raise RuntimeError(walk.stderr.strip() or "git log of the pushed history failed")
    found: list[tuple[str, dict[int, tuple[str, str]]]] = []
    for commit in walk.stdout.split():
        listed = _git(root, "ls-tree", "-z", commit)
        if listed.returncode:
            raise RuntimeError(listed.stderr.strip() or f"git ls-tree of {commit} failed")
        entries: dict[int, tuple[str, str]] = {}
        for row in filter(None, listed.stdout.split("\0")):
            head, name = row.split("\t", 1)
            if number := _FIELD_ENTRY.match(name):
                entries[int(number[1])] = (name, head.split()[2])
        if 1 in entries and _text(root, entries[1][1]).startswith(_FIELD_SCHEMA) and entries.keys() & {7, 9}:
            found.append((commit, entries))
    return found


def _text(root: Path, blob: str) -> str:
    shown = _git(root, "cat-file", "blob", blob)
    if shown.returncode:
        raise RuntimeError(shown.stderr.strip() or f"git cat-file of {blob} failed")
    return shown.stdout


def _member_dir(path: str) -> str:
    """The member directory of a `<fields dir>/<member>/...` path."""
    return path.split("/")[len(FIELDS_DIR.split("/"))]


def _host_local(destination: str) -> bool:
    from urllib.parse import urlsplit
    try:
        parts = urlsplit(destination)
    except ValueError:  # git takes ssh://git@[myhost]:22/x.git; unread, it is not host-local (the careful side)
        return Path(destination).is_absolute()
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
    from .read_review import _redact

    shown = _redact(destination)
    origin_line = f"origin = \"{shown}\"" + (" (its login left out as ***)"
                                             if shown != destination else "")

    def judge(path: str, states: dict[str, dict[str, str]] | None, exc: Exception | None) -> None:
        if exc is not None:
            raise NativeStoreRefusal(
                f"visibility_unreadable_record: the record at {path} cannot be read ({exc}), so its visibility is "
                f"unknown and the push is refused", 2) from exc
        refusal = grip_mod.visibility_target_refusal(states, destination)
        if refusal:
            way_out = (f"push to a host-local target instead: gr2 store push --to <path>" if first_push else
                       "declare the store private for this address in grip.toml: [store] visibility = \"private\" "
                       f"and {origin_line} (gr2 does not check the host; the line is your claim)")
            raise NativeStoreRefusal(
                f"visibility_mismatch: a record in this store ({path}) names {refusal[1]}. The record travels with "
                f"every push of this branch. To go on: {way_out}", 2)

    undeclared = undeclared_work(root, tips, destination, declaration_revision or tips[0], judge=judge)
    if undeclared:
        way_out = ("push to a host-local target instead: gr2 store push --to <path>" if first_push else
                   "declare the store private for this address in grip.toml: [store] visibility = \"private\" "
                   f"and {origin_line} (gr2 does not check the host; the line is your claim)")
        raise NativeStoreRefusal(
            f"visibility_mismatch: this store carries layers ({undeclared[0]}, {len(undeclared)} in all), the commits a "
            f"member's own upstream lacks, for a member no review record declares, and the target {shown!r} is "
            f"not host-local, so it reads public and no store visibility declaration covers it. The layers travel with "
            f"every push of this branch. To go on: {way_out}", 2)


def undeclared_work(root: Path, tips: list[str], destination: str, declaration_revision: str, *,
                    judge=None) -> list[str]:
    """THE ONE ANSWER to "does the history of `tips` hold a member's unpushed work (a layer) that would travel to
    `destination` undeclared", for the push (which refuses) and for store commit (which prints a note). The answer is
    the layers in that history of members no review record names, by path (a field-commit's as `<commit>:<entry>`);
    empty when `destination` is host-local or the declaration at `declaration_revision` names it.

    `judge(path, states, exc)` is called for every review record on the way (`exc` set when it cannot be read); the
    push refuses there. With no judge, an unreadable record raises GripCorruptError: it must never read as "nothing
    undeclared"."""
    from . import grip as grip_mod

    declared = declared_private_origin(root, declaration_revision)
    if declared is not None and identity(destination) == identity(declared):
        return []
    recorded: set[str] = set()
    remotes: set[str] = set()
    commits = field_commits(root, tips)
    trees = record_trees(root, tips)
    for commit, entries in commits:
        if 9 in entries:
            name, held = entries[9]
            listed = _git(root, "ls-tree", "-z", held)
            if listed.returncode:
                raise RuntimeError(listed.stderr.strip() or f"git ls-tree of {held} failed")
            for row in filter(None, listed.stdout.split("\0")):
                head, number = row.split("\t", 1)
                trees.append((f"{commit[:12]}:{name}/{number}", head.split()[2]))
    for path, tree in trees:
        if _shape(root, tree) != "review":
            continue
        try:
            states = review_states(root, tree)
        except grip_mod.GripCorruptError as exc:
            if judge is None:
                raise
            judge(path, None, exc)
            raise
        recorded.update(states)  # the members the record NAMES, not the directory it is filed under
        remotes.update(identity(state["remote"]) for state in states.values())
        if judge is not None:
            judge(path, states, None)

    undeclared = [p for p in layer_paths(root, tips) if _member_dir(p) not in recorded]
    # a field-commit names its member by address (entry 4)
    undeclared += [f"{commit[:12]}:{entries[7][0]}" for commit, entries in commits if 7 in entries
                   and (4 not in entries or identity(_text(root, entries[4][1])) not in remotes)]
    return undeclared if undeclared and not _host_local(destination) else []
