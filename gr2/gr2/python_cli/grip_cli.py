"""CLI commands for grip object model and config overlay.

Separate module so tests can import without pulling in all of app.py's
dependencies (gr2.prototypes, lane_workspace_prototype, etc.).
"""

from __future__ import annotations

import datetime
import json
import os
import re
import shlex
import shutil
import subprocess
import time
import tomllib
from pathlib import Path, PurePosixPath
from typing import Optional

import typer

from . import config as config_mod
from .check_records import JSON_SHAPES as CHECK_JSON_SHAPES
from . import gitops
from . import grip as grip_mod
from . import keys
from . import names as name_rules
from . import next_steps
from . import root_compose
from . import store_hooks
from . import store_visibility
from . import workspace_mode
from .gitops import git, repo_dirty
from .layout import FIELDS_DIR, MOVED_MARKER, grip_dir
from .root_option import ROOT_OPTION, RootOptionalCommand
from .spec_apply import unit_member_path, validate_grip_toml
from ..typer_settings import group_settings
from .workspace_guidance import init_unless_inside_workspace, workspace_init_command

grip_app = typer.Typer(
    help="Grip object model: workspace snapshots and history. Exit codes: 0 ok, "
    "2 usage, 3 refused on coverage or cleanliness, 4 refused as inconsistent or "
    "beta, 5 cannot measure (a verb that could not complete also reports 5 and "
    'prefixes its message with "cannot complete this store verb:")',
    **group_settings(),
)
config_cli_app = typer.Typer(help="Config base+overlay management", **group_settings())


def _resolve_repos(workspace: Path, repos_csv: str) -> dict[str, Path]:
    result: dict[str, Path] = {}
    for name in repos_csv.split(","):
        name = name.strip()
        if not name:
            continue
        result[name] = workspace / name
    return result


def _discover_repos(workspace: Path) -> dict[str, Path]:
    """Auto-discover repos from workspace_spec.toml."""
    spec_path = workspace / ".grip" / "workspace_spec.toml"
    if not spec_path.exists():
        typer.echo(
            f"No .grip/workspace_spec.toml at {workspace}. Use --repos or create a workspace spec."
        )
        raise typer.Exit(code=1)
    with spec_path.open("rb") as fh:
        spec = tomllib.load(fh)
    result: dict[str, Path] = {}
    for repo in spec.get("repos", []):
        name = repo.get("name", "")
        path = repo.get("path", name)
        if name:
            result[name] = workspace / path
    return result


def _member_working_root(workspace_root: Path, name: str, declared_path: Path) -> Path:
    """The path a store verb reads and writes for one member.

    The state helper answers what the declared path holds, because asking the
    path directly let git answer for the ENCLOSING root: on a workspace
    adopted from a superproject the declared path is the EMPTY placeholder,
    git answered every question there for the ENCLOSING root, `store snapshot`
    recorded the ROOT's HEAD as every member's head (rc 0), and the dirty
    check refused with the ROOT's untracked files as the members' dirt. A
    missing member keeps the old shape (skipped by the dirty check, recorded
    empty) -- a missing member is nothing to read, not a conflict. A present
    path that is a repo root is used as-is; an empty placeholder falls to the
    unit's materialized copy of that member, which is the clone `workspace
    materialize` placed at its pin; a present path that is neither refuses
    with the verb that fixes it.
    """
    if not declared_path.exists():
        return declared_path
    state = gitops.repo_path_state(declared_path)
    if state == "repo_root":
        return declared_path
    if state == "empty_placeholder":
        try:
            spec = tomllib.loads((workspace_root / ".grip" / "workspace_spec.toml").read_text())
        except (OSError, tomllib.TOMLDecodeError):
            raise SystemExit(
                f"run gr2 workspace materialize first: {declared_path} is an empty placeholder "
                "and the workspace spec cannot be read to find its materialized copy"
            )
        for unit in spec.get("units", []):
            if name not in [str(item) for item in unit.get("repos", [])]:
                continue
            candidate = unit_member_path(workspace_root, spec, unit, name)
            if gitops.repo_path_state(candidate) == "repo_root":
                return candidate
        raise SystemExit(
            f"run gr2 workspace materialize first: {name} is not materialized in any unit "
            f"(the declared path {declared_path} is an empty placeholder)"
        )
    raise SystemExit(f"run gr2 workspace materialize first: {declared_path} is not a repository")


def _member_map(workspace_root: Path, repos_csv: str) -> dict[str, Path]:
    """The store verbs' member map, resolved to working roots.

    The declared paths are what the spec says; what a store verb READS is the
    working root of each member, which on an adopted superproject is the
    unit's materialized copy, not the placeholder at the root.
    """
    if repos_csv:
        declared = _resolve_repos(workspace_root, repos_csv)
    else:
        declared = _discover_repos(workspace_root)
    return {name: _member_working_root(workspace_root, name, path) for name, path in declared.items()}


def _validate_grip_dir(workspace: Path) -> None:
    """Check .grip/ directory exists."""
    grip_dir = workspace / ".grip"
    if not grip_dir.exists():
        init_advice = f"Run {workspace_init_command('.')} first."
        typer.echo(f"No .grip/ directory at {workspace}. {init_unless_inside_workspace(workspace, init_advice)}")
        raise typer.Exit(code=1)


def _check_dirty_repos(repos: dict[str, Path]) -> list[str]:
    """Return list of dirty repo names."""
    dirty = []
    for name, path in sorted(repos.items()):
        if path.is_dir() and repo_dirty(path):
            dirty.append(name)
    return dirty


def _repo_head_state(repo_path: Path) -> dict[str, object]:
    """Get head state for a single repo."""
    if not repo_path.exists():
        # a missing path is nothing to read, not a conflict: record it empty
        # without invoking git, which would raise before the rc check below
        # could answer (the declared path can hold no placeholder and no repo)
        return {"head": None, "is_empty": True, "head_state": "empty"}
    head_proc = git(repo_path, "rev-parse", "HEAD")
    if head_proc.returncode != 0:
        return {"head": None, "is_empty": True, "head_state": "empty"}

    head_sha = head_proc.stdout.strip()
    branch = git(repo_path, "branch", "--show-current")
    branch_name = branch.stdout.strip() if branch.returncode == 0 else ""

    if branch_name:
        return {
            "head": head_sha,
            "is_empty": False,
            "head_state": "attached",
            "branch": branch_name,
        }
    return {"head": head_sha, "is_empty": False, "head_state": "detached"}


# ---------------------------------------------------------------------------
# THE ALPHA OBJECT MODEL'S READERS, NOW UNREFERENCED BY THE CLI (2026-09-28).
#
# Porting `store log` off `_read_snapshot_index` removed the LAST live caller of this group.
# The functions below are the alpha `.grip` snapshot object model -- snapshot index, its
# writes, snapshot-id resolution, the member map, the dirty check, the grip-dir guard. They
# are KEPT rather than deleted for ONE reason now: `store migrate` (design section 6a) READS
# the alpha store to convert it, so the readers stay until that step either adopts them or
# replaces them. Removing log's alpha branch, which was still live, made
# this group dead. `tests/test_grip_object_model.py` used to import three of them and is now RETIRED,
# so it is no longer a reason to keep anything -- corrected here because the first version of
# this comment named it as one.
# ---------------------------------------------------------------------------


def _read_snapshot_index(workspace: Path) -> list[dict[str, object]]:
    index_path = workspace / ".grip" / "snapshots" / "index.json"
    if not index_path.exists():
        return []
    return json.loads(index_path.read_text())


def _write_snapshot_index(workspace: Path, index: list[dict[str, object]]) -> None:
    snapshots_dir = workspace / ".grip" / "snapshots"
    snapshots_dir.mkdir(parents=True, exist_ok=True)
    index_path = snapshots_dir / "index.json"
    index_path.write_text(json.dumps(index, indent=2) + "\n")


class AmbiguousSnapshotId(Exception):
    """A prefix matching more than one snapshot. Never resolved by guessing."""

    def __init__(self, prefix: str, matches: list[str]) -> None:
        self.prefix = prefix
        self.matches = matches
        super().__init__(prefix)


def _find_snapshot_by_id(
    index: list[dict[str, object]],
    snapshot_id: str,
) -> dict[str, object] | None:
    """Resolve a snapshot by full id or by unique prefix.

    The store holds 40-character ids and ``grip log`` prints the first 12, so
    an exact-match-only lookup made the ONLY id a user can obtain from the CLI
    the one that does not work: ``grip checkout`` and ``grip diff`` answered
    ``Snapshot not found`` for an id ``grip log`` had just printed, while the
    working id existed solely inside ``.grip/snapshots/index.json``.

    Prefix resolution follows git's rule, including the part that matters most:
    an ambiguous prefix RAISES rather than picking the first match.  Silently
    resolving to one of several would make ``checkout`` land on an arbitrary
    snapshot, which is worse than the refusal this replaces.
    """
    if not snapshot_id:
        return None
    for entry in index:
        if entry.get("id") == snapshot_id:
            return entry
    matches = [e for e in index if str(e.get("id", "")).startswith(snapshot_id)]
    if len(matches) > 1:
        raise AmbiguousSnapshotId(snapshot_id, [str(e.get("id", "")) for e in matches])
    return matches[0] if matches else None


# ---------------------------------------------------------------------------
# gr grip
# ---------------------------------------------------------------------------


def _resolve_snapshot_or_exit(
    index: list[dict[str, object]],
    snapshot_id: str,
) -> dict[str, object] | None:
    """Resolve for a CLI verb, turning ambiguity into a refusal.

    ``_find_snapshot_by_id`` RAISES on an ambiguous prefix, which is right for
    a library: picking one of several arbitrarily is the thing we are trying
    not to do.  But every verb called it bare, so the raise reached the user as
    a traceback -- the exact class this whole range exists to remove,
    reintroduced by the fix for it.

    The verbs go through here rather than each carrying its own ``except``,
    for the same reason the current-lane fix added a required accessor: there
    were three call sites, and a per-site handler makes the fourth one's
    omission silent.  ``None`` (not found) still returns, because each verb
    words that message differently.
    """
    try:
        return _find_snapshot_by_id(index, snapshot_id)
    except AmbiguousSnapshotId as exc:
        typer.echo(
            f"Ambiguous snapshot id: {exc.prefix!r} matches {len(exc.matches)} snapshots:"
        )
        for match in exc.matches:
            typer.echo(f"  {match}")
        typer.echo("Use more characters to disambiguate.")
        raise typer.Exit(code=1)


def _store_git(root: Path, *args: str, check: bool = True, env: dict | None = None) -> subprocess.CompletedProcess[str]:
    result = gitops.run_argv(["git", "-C", str(root), *args], env=env)
    if check and result.returncode:
        raise RuntimeError(result.stderr.strip() or "git command failed")
    return result


def _store_git_input(root: Path, data: str, *args: str) -> str:
    """One git command fed ``data`` on stdin, through the shared spawn; its stripped stdout, or a refusal."""
    result = gitops.run(root, *args, input=data)
    if result.returncode:
        raise RuntimeError(result.stderr.strip() or "git command failed")
    return result.stdout.strip()


def _commit_identity_args(root: Path) -> list[str]:
    """The `-c user.*` overrides a store commit needs: none when git can name BOTH the author and the committer
    from config or the GIT_AUTHOR_*/GIT_COMMITTER_* variables, so the store commit carries the same identity a
    plain `git commit` in this root does. Asked of git itself under user.useConfigOnly, so its own guess (a name
    from the account, an email from the host name) never counts; otherwise the gr2 placeholder, which the
    identity variables still override for whichever side they name."""
    for ident in ("GIT_AUTHOR_IDENT", "GIT_COMMITTER_IDENT"):
        if _store_git(root, "-c", "user.useConfigOnly=true", "var", ident, check=False).returncode:
            return ["-c", "user.name=gr2", "-c", "user.email=gr2@example.invalid"]
    return []


class NativeStoreRefusal(RuntimeError):
    """A native-store refusal with a stable CLI status."""

    def __init__(self, message: str, code: int) -> None:
        super().__init__(message)
        self.code = code


class GripTomlUnreadable(NativeStoreRefusal):
    """grip.toml does not parse (exit 2). Its own type so a reader that takes a refusal as "no members" lets it through."""


class PinRewindRefusal(NativeStoreRefusal):
    """A pin that would move backwards (exit 3). Its own type because full mode reads a coverage exit 3 as "carry a
    layer": a rewind is never a layer, so callers that catch coverage refusals must let this one through."""


#: A moved workspace tracks `MOVED_MARKER` at its root, or holds its state under this ref: either
#: one means a newer gr2 owns this workspace and this one must not touch it.
#: gr2's own store ref root. The older store constants (reviews, approvals, checks, merge receipts, moved state)
#: each spell it; new store refs are built from this one.
GRIP_REF_ROOT = "refs/dev.synapt.grip/"
MOVED_STATE_REF = "refs/dev.synapt.grip/__state__/v1"


def _refuse_moved_workspace(root: Path) -> None:
    """Refuse, in one sentence, a workspace whose state has moved out of the files this gr2 reads.

    Without this, an older gr2 meeting a moved workspace says "run store init" (its root has no
    `grip.toml` and no gitlinks), and following that advice starts a second, divergent workspace
    beside the real one. It reads only the root's git objects, never the working tree: the marker
    must be in `HEAD`, so a stray untracked copy does not count."""
    if not (root / ".git").exists():
        return
    in_head = _store_git(root, "ls-tree", "--name-only", "HEAD", "--", MOVED_MARKER, check=False)
    has_ref = _store_git(root, "rev-parse", "--verify", "--quiet", MOVED_STATE_REF, check=False)
    if (in_head.returncode == 0 and in_head.stdout.strip()) or (has_ref.returncode == 0 and has_ref.stdout.strip()):
        raise NativeStoreRefusal(
            "this workspace's state has moved to a format this gr2 cannot read; "
            "use a newer gr2 (gr2 --version shows this one)",
            4,
        )


def _refuses_moved_workspace(fn):
    """Run `_refuse_moved_workspace` on the root (the first argument) before the verb does anything."""
    import functools

    @functools.wraps(fn)
    def wrapper(root: Path, *args, **kwargs):
        _refuse_moved_workspace(root)
        return fn(root, *args, **kwargs)

    return wrapper



# The beta list of design section 4. These fields are PARSED and REFUSED, never silently
# ignored: a later schema version must not discover that alpha users wrote them and nothing
# happened.
BETA_GRIP_KEYS = ("staged", "overlay", "nested", "files", "hooks", "target", "detached", "units")


def _grip_document(root: Path) -> dict:
    path = root / "grip.toml"
    if path.exists():
        return _parsed_grip_toml(_grip_toml_bytes(path), next_steps._shown(str(path)))
    # A root remote need not carry member objects.  Read the canonical spec
    # directly so materialize can populate those members before checkout.
    # ⚠ AND A ROOT WITH NEITHER IS A REFUSAL, NOT AN EXIT 1 (measured 2026-09-28). Asking
    # git for `HEAD:grip.toml` where there is no HEAD and no document raised the generic
    # RuntimeError, so `store status` and `store check` printed git's raw "fatal: invalid
    # object name 'HEAD'" and exited 1 -- a named refusal on an internal code. The group's
    # table has a code for this: 5, cannot measure.
    spec = _store_git(root, "show", "HEAD:grip.toml", check=False)
    if spec.returncode:
        raise NativeStoreRefusal(_no_spec_message(root), 5)
    return _parsed_grip_toml(spec.stdout, "grip.toml at HEAD")


def _grip_toml_bytes(path: Path) -> bytes:
    """The bytes of a grip.toml the shared reader then reads. A file this user may not read (mode 000) refuses at exit 2
    with its reason, as a broken one does, rather than as a traceback."""
    try:
        return path.read_bytes()
    except OSError as exc:
        raise GripTomlUnreadable(f"{next_steps._shown(str(path))} cannot be read ({exc.strerror}); nothing was done",
                                 2) from exc


def _parsed_grip_toml(text: str | bytes, where: str) -> dict:
    """A grip.toml TEXT (or the file's BYTES) read. A hand edit that does not parse (a quote left open) refuses at exit 2
    with the place, the reader's words and its line, before the verb writes anything, never as a traceback. So does a
    file saved in another encoding (UTF-16, Latin-1): TOML is UTF-8, and the decode is part of the read."""
    try:
        if isinstance(text, bytes):
            text = text.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise GripTomlUnreadable(f"{where} is not UTF-8 text ({exc.reason} at byte {exc.start}); save it as UTF-8; "
                                 f"nothing was done", 2) from exc
    try:
        return tomllib.loads(text)
    except tomllib.TOMLDecodeError as exc:
        raise GripTomlUnreadable(f"{where} is not valid TOML: {exc}; nothing was done", 2) from exc


def _no_spec_message(root: Path) -> str:
    """The refusal for a root with no spec. Init advice only where init belongs: a root that sits inside a workspace
    (a member checkout, or a directory in one) is named with the root above, found by the top-level verbs' own walk
    (`root_verbs.find`), because "store init here" would nest a second store inside a member.
    A griplink root above takes no store verb, so it is named without one, and a full-mode root itself (which the
    walk now finds) is named as one, never told to init: it is already a workspace."""
    from .workspace_guidance import full_mode_not_yet_sentence, is_full_mode_root

    head = f"no grip.toml at {root} and no committed spec at HEAD; "
    if is_full_mode_root(Path(root)):
        return head + full_mode_not_yet_sentence(Path(root))
    inside = _inside_workspace_message(root)
    if inside is not None:
        return head + inside
    return (head + "this root is not a store these verbs can measure -- run gr2 store init here (for full mode: "
            "gr2 store init --mode full <new dir> --clone NAME=URL for each member)")


def _inside_workspace_message(root: Path) -> str | None:
    """The workspace root above a root that is not one (a member checkout, or a directory in one), named for a
    refusal; None when nothing above is a workspace, where init advice belongs."""
    from . import root_verbs

    above = root_verbs.find(Path(root).resolve().parent)
    if above is not None and above.shape == root_verbs.STORE:
        return (f"{root} is inside the store at {above.path}, not a store root -- run this verb from "
                f"{above.path}, or name it with -C {shlex.quote(str(above.path))}")
    if above is not None:
        return f"{root} is inside the griplink workspace at {above.path}, and store verbs do not act on a griplink root"
    return None


def _workspace_mode(document: dict) -> str:
    """grip.toml's top-level `mode`: "compat" (the default, and what every store written so far is) or "full".

    A full-mode member entry in the grip tree is still a mode-160000 entry, but it points at a field-commit and not at
    the member's commit, so a reader that takes the entry for a pin must read this first. (A member table's own
    `mode = "full"` is a different key: how the member is checked out.)"""
    try:
        return workspace_mode.of_document(document)
    except workspace_mode.WorkspaceModeError as exc:
        raise NativeStoreRefusal(str(exc), 4) from exc


def _beta_fields(node: object) -> list[str]:
    """Every beta key name appearing ANYWHERE in the document, at any depth.

    Depth matters and is not a nicety: TOML keeps the last table header active to the end
    of the file, so a user who appends `staged = true` to a `grip.toml` written by
    `store init` lands it INSIDE `[members.remotes]`, not at the top level. A top-level-only
    scan reads that as an unknown sub-key of `remotes`, drops it, and reports success --
    which is the silent-ignore section 4 forbids (measured on break_11's fixture, which
    appends exactly that way).
    """
    found: list[str] = []

    def walk(value: object) -> None:
        if isinstance(value, dict):
            for key, child in value.items():
                if key in BETA_GRIP_KEYS:
                    found.append(key)
                walk(child)
        elif isinstance(value, list):
            for item in value:
                walk(item)

    walk(node)
    return found


def _refuse_beta(root: Path) -> None:
    """Exit 4 naming the beta field. A beta key accepted in silence is a contract the
    reader cannot see (design section 4)."""
    document = _grip_document(root)
    for key in _beta_fields(document):
        raise NativeStoreRefusal(f"{key} is beta and is not implemented in this slice", 4)
    for member in document.get("members", []):
        if not isinstance(member, dict):
            continue
        mode = str(member.get("mode", "full"))
        if mode != "full":
            raise NativeStoreRefusal(
                f"{member.get('name', 'member')} mode {mode!r} is beta; link mode is beta", 4
            )


def _refuse_symlinked_members(root: Path, members: list[dict[str, str]]) -> None:
    """Exit 4 naming the member. A gitlink needs a real checkout at its path, and
    `update-index --cacheinfo 160000` over a symlink leaves the root reporting a type
    change forever (design section 11.2)."""
    for member in members:
        if (root / member["path"]).is_symlink():
            raise NativeStoreRefusal(
                f"{member['name']} path {member['path']} is a symlink; link mode is beta "
                f"-- a gitlink needs a real checkout at its path",
                4,
            )


#: A remote name gr2 hands to git: no leading `-` or `.`, no `..`, nothing git or a shell reads specially.
_PLAIN_REMOTE = re.compile(r"^(?!.*\.\.)[A-Za-z0-9_][A-Za-z0-9._-]*$")


def _member_path_fold(path: object) -> str:
    """A member path key as the directory a case- and normalization-insensitive filesystem opens, each part folded on
    its own: the NTFS and HFS+ alias (grip._filesystem_alias: ASCII case, trailing dots and spaces, ignorable code
    points) and then the Unicode fold (grip.member_key_fold: casefold and NFD). Each misses what the other catches."""
    return "/".join(grip_mod.member_key_fold(grip_mod._filesystem_alias(part))
                    for part in keys.member_path_key(path).split("/"))


def _native_members(root: Path, revision: str | None = None) -> list[dict[str, str]]:
    # A selected workspace commit owns the whole document, not only its pins.
    data = (_grip_document(root) if revision is None else
            tomllib.loads(_store_git(root, "show", f"{revision}:grip.toml").stdout))
    members = data.get("members", [])
    if not isinstance(members, list) or not members:
        raise NativeStoreRefusal("grip.toml has no members; run store init against a root that has them", 4)
    full = _workspace_mode(data) == "full"
    result: list[dict[str, str]] = []
    for member in members:
        item = dict(member)
        remotes = item.pop("remotes", {})
        if not isinstance(remotes, dict) or not isinstance(remotes.get("origin"), str):
            raise NativeStoreRefusal(f"{item.get('name', 'member')} has no origin remote", 4)
        item["remote"] = remotes["origin"]
        # Refused at the read, so every verb that splits `upstream` gets it: its remote part reaches `git fetch` and
        # `git push` as the remote name, where `--upload-pack=...` runs a program.
        upstream = item.get("upstream")
        if upstream is not None and (not isinstance(upstream, str) or not _PLAIN_REMOTE.match(upstream.partition("/")[0])):
            raise NativeStoreRefusal(f"{item.get('name', 'member')} upstream {upstream!r} does not start with a plain remote name", 4)
        # Refused at the read, before any verb hands a url to git: a `<name>::` or unknown-scheme url runs a program
        # (owner: grip.url_transport_refusal; gitops.TRANSPORTS is the second layer).
        for remote_name, remote_url in remotes.items():
            # A url reaches `clone` and `ls-remote` as the repository, where one starting with '-' is read as an option.
            if isinstance(remote_url, str) and remote_url.startswith("-"):
                from .read_review import _redact
                raise NativeStoreRefusal(
                    f"{item.get('name', 'member')} remote {remote_name} url {_redact(remote_url)[:60]!r} starts with '-', "
                    f"which git reads as an option",
                    4,
                )
            transport = grip_mod.url_transport_refusal(remote_url) if isinstance(remote_url, str) else None
            if transport is not None:
                raise NativeStoreRefusal(
                    f"{item.get('name', 'member')} remote {remote_name} uses the {transport[:40]!r} transport, which "
                    f"runs a program on this machine; use an https, http, ssh, git or file url",
                    4,
                )
        if revision is not None:
            item["path"] = _normalise_member_path(root, str(item["path"]))
        # Keyed for the working document too: `./alpha` and `alpha` are one gitlink, so two members there collide.
        # There it compares PATHS only: a duplicate NAME is left to the fallback's containment (see
        # _native_member_working_root), which refuses only the collision it can act on. Paths compare as the directory
        # a case-folding filesystem opens (`.github`, `.GITHUB` and `.github.` are one).
        path_key = _member_path_fold(item.get("path"))
        if revision is None:
            twin = next((previous for previous in result
                         if _member_path_fold(previous.get("path")) == path_key), None)  # mut:pathsonly
            if twin is not None:
                raise NativeStoreRefusal(
                    f"grip.toml has duplicate member paths: {twin.get('path')!r} and {item.get('path')!r}", 4)
        else:
            twin = next((previous for previous in result if previous.get("name") == item.get("name")
                         or _member_path_fold(previous.get("path")) == path_key), None)
            if twin is not None:
                raise NativeStoreRefusal(
                    f"selected workspace commit has duplicate member names or paths: {twin.get('path')!r} and "
                    f"{item.get('path')!r}", 4)
        if revision is not None:
            link = _store_git(root, "ls-tree", revision, "--", item["path"]).stdout.split()
            entry = link[2] if len(link) >= 3 and link[0] == "160000" else None
            if full and entry is not None and _has_field_sidecar(root, revision):
                # The gitlink is the member's own commit and the only pin; the document's pin line is not consulted.
                item["pin"] = entry
            elif full and entry is not None:
                # A revision before the sidecar: the entry is a field-commit; the pin it records is what the document
                # must agree with.
                from . import member_field_tree as mft
                try:
                    entry = mft.read(root, f"{entry}^{{tree}}")["pin"]
                except (mft.FieldTreeError, RuntimeError, subprocess.SubprocessError, OSError) as exc:
                    raise NativeStoreRefusal(f"{item['name']} field record cannot be read: {exc}", 4) from exc
            if entry is None or entry != item["pin"]:
                raise NativeStoreRefusal(f"{item['name']} selected document pin disagrees with its gitlink", 4)
        result.append(item)
    if revision is None and not full:
        # Compat: the staged gitlink is the pin; the line is a derived copy. A member with no gitlink yet (store add,
        # before its first commit) keeps the line as its pending pin.
        for item in result:
            item["line"] = item.get("pin")  # the derived copy, for the verbs that report its disagreement
            item["pin"] = _member_pin(root, None, item) or item.get("pin")
    return result


def root_shared_repos(root: Path, verb: str, spec_path: Path) -> list[dict[str, object]] | None:
    """The shared repositories of a native root with a root commit: the members grip.toml names at HEAD, as spec
    `repos` rows (name, path, url, pin). The spec a gr1 migration wrote can still name a repository the root never took,
    so every root verb that lists the shared repositories reads these. None for a root with only a spec or before its
    first commit (the spec is the list), for a root with no spec file (its spec is already derived from grip.toml, edits
    included), and for a grip.toml at HEAD that cannot be read, said in one sentence on stderr."""
    if not grip_mod._is_native_workspace(root) or not spec_path.is_file():
        return None
    if gitops.run(root, "rev-parse", "-q", "--verify", "HEAD").returncode:
        return None
    try:
        return [{"name": member["name"], "path": member["path"], "url": member["remote"], "pin": member.get("pin")}
                for member in _native_members(root, "HEAD")]
    except (RuntimeError, ValueError, KeyError) as exc:
        typer.echo(f"gr2 {verb}: cannot read grip.toml at HEAD ({exc}); the shared rows come from {spec_path}",
                   err=True)
        return None


def root_targets(root: Path, spec_doc, repos: list[dict[str, object]] | None) -> list:
    """`derive_targets` with the shared rows from `repos`, the answer `root_shared_repos` already gave, when it has
    them (asked once per command, so its one sentence is said once); unit rows from the spec."""
    from gr2.prototypes import repo_maintenance_prototype as repo_proto

    targets = repo_proto.derive_targets(root, spec_doc)
    if repos is None:
        return targets
    shared = [repo_proto.RepoTarget(scope="shared", target_name=repo["name"], repo_name=repo["name"],
                                    path=root / repo["path"], url=repo["url"], pin=repo["pin"]) for repo in repos]
    return shared + [target for target in targets if target.scope != "shared"]


def _member_pin(root: Path, revision: str | None, member: dict) -> str | None:
    """THE compat pin reader: the gitlink at the member's path in ``revision``, or in the index when ``revision`` is
    None; None when there is no gitlink there. Compat only: a full-mode gitlink is a field-commit before the sidecar."""
    path = keys.member_path_key(member["path"])
    if revision is None:
        # A literal pathspec, or a directory path would match the gitlinks beneath it and a glob path its matches.
        out = _store_git(root, "ls-files", "-s", "-z", "--", f":(literal){path}", check=False).stdout
    else:
        out = _store_git(root, "ls-tree", "-z", revision, "--", path, check=False).stdout
    for record in out.split("\0"):
        meta, tab, name = record.partition("\t")
        if tab and name == path:  # only the entry AT the member's path is its pin
            fields = meta.split()
            mode, sha = (fields[0], fields[1] if revision is None else fields[2]) if len(fields) >= 3 else ("", "")
            return sha if mode == "160000" and _FULL_SHA.match(sha) else None
    return None


#: A file the engine writes from `grip.toml` and always accepts, whatever the owner's `.gitinclude` lists: a
#: declaration that omitted it would make the generated file unaddable and leave the feature silently inert.
ENGINE_WRITTEN_FILES = frozenset({".gitmodules"})
_GITMODULES_HEADER = "# generated by gr2 from grip.toml; edit grip.toml, never this file\n"


def _config_quote(value: str) -> str:
    """One git-config value or subsection name, quoted the way git reads it back."""
    return '"' + value.replace("\\", "\\\\").replace('"', '\\"') + '"'


def render_gitmodules(members: list[dict[str, str]]) -> str:
    """The `.gitmodules` text for these members: each one's path and origin URL, so a plain recursive clone fills them,
    and the branch its upstream names, so a plain `git submodule update --remote` follows the recorded branch instead
    of the remote's HEAD. The branch is the UPSTREAM's (`origin/feat/greet` -> `feat/greet`), not the local `ref`:
    `submodule.<name>.branch` names a branch on the member's remote. A member with no `<remote>/<branch>` upstream
    gets no branch line.

    A member with a branch line also gets `update = merge`, so that same plain `update --remote` advances the branch the
    member is on instead of leaving it detached at the tip: a fast-forward when nothing is local, a merge that keeps a
    local-only commit when something is. A local commit that conflicts with the tip stops the update with git's merge
    conflict inside the member, to finish or abort there. With no branch line there is no branch to stay on, so no
    update line.

    Never hand-kept: the first line says so, which is also how a file gr2 did not write is told apart."""
    chunks = [_GITMODULES_HEADER]
    for member in members:
        for key in ("name", "path", "remote", "upstream"):
            value = member.get(key, "")
            if "\n" in value or "\r" in value:
                raise NativeStoreRefusal(f"{member['name']!r} {key} contains a line break; .gitmodules cannot carry it", 4)
        if _url_has_credentials(member["remote"]):
            raise _credential_refusal(member["name"])
        _, separator, tracked = member.get("upstream", "").partition("/")
        branch = f"\tbranch = {_config_quote(tracked)}\n\tupdate = merge\n" if separator and tracked else ""
        chunks.append(
            f"[submodule {_config_quote(member['name'])}]\n"
            f"\tpath = {_config_quote(str(PurePosixPath(member['path'])))}\n"   # git's spelling: it never folds `./a` or `a/`
            f"\turl = {_config_quote(member['remote'])}\n"
            f"{branch}"
        )
    return "".join(chunks)


def has_foreign_gitmodules(root: Path) -> bool:
    """True when the root carries a `.gitmodules` that gr2 did not write (an adopted superproject's own file).

    That file belongs to its owner: gr2 generates nothing beside it and never overwrites it. The working file decides
    when it exists; a staged blob decides when the working file is gone."""
    path = root / ".gitmodules"
    if path.is_symlink():
        return True
    if path.exists():
        try:
            return not path.read_text(encoding="utf-8").startswith(_GITMODULES_HEADER)
        except (OSError, UnicodeDecodeError):
            return True
    staged = _store_git(root, "show", ":.gitmodules", check=False)
    return staged.returncode == 0 and not staged.stdout.startswith(_GITMODULES_HEADER)


def _registered_submodule_urls(root: Path) -> set[str]:
    """The `submodule.<name>.url` keys in the root's own config: what `git submodule init` writes and `deinit` removes."""
    found = _store_git(root, "config", "--local", "--name-only", "--get-regexp", r"^submodule\..*\.url$", check=False)
    return set(found.stdout.splitlines())


def _register_submodules(root: Path, paths: list[str]) -> None:
    """`git submodule init -- <paths>`: register each member from the `.gitmodules` gr2 owns, so plain
    `git submodule update --remote <member>` works with no hand-run init. Unregistered, git 2.50 prints "not
    initialized", leaves the member where it was and EXITS 0, so the gap read as success. Init writes only the root's
    own `submodule.<name>.*` config and reaches no network. Callers skip a full-mode root and a foreign `.gitmodules`.

    A convenience, never a gate: each member is registered on its own, and one git refuses (a name git calls
    suspicious, such as one carrying `..`) is named on stderr with the hand step, while the verb goes on.

    A NEW registration is said on stderr too. Git cannot tell a member never registered from one a user removed with
    `git submodule deinit` (both leave no config), so registering again is the rule, and saying so is what keeps it from
    silently undoing that choice. A new registration is read from the root's config (a `submodule.<name>.url` that
    was not there before the init), never from git's message, which a translated git words differently."""
    registered = _registered_submodule_urls(root)
    for path in paths:
        done = _store_git(root, "submodule", "init", "--", path, check=False)
        if done.returncode:
            typer.echo(f"{path}: not registered as a submodule ({_git_detail(done)}); plain `git submodule` verbs "
                       f"need `git submodule init -- {next_steps._shown(path)}` first", err=True)
            continue
        now = _registered_submodule_urls(root)
        new, registered = now - registered, now
        if new:
            typer.echo(f"{path}: registered as a submodule, so plain `git submodule` verbs act on it "
                       f"(`git submodule deinit -- {next_steps._shown(path)}` lasts until the next store commit)", err=True)


def _existing_sets(root: Path) -> list[dict]:
    """The `[[sets]]` tables of the grip.toml on disk, verbatim; none when there is no document."""
    sets = _existing_document(root).get("sets", [])
    # Every table, malformed ones included: carrying a bad entry through lets the reader refuse it by name, where
    # dropping it would turn a hand-edit mistake into a deleted declaration with no word.
    return [dict(s) for s in sets if isinstance(s, dict)] if isinstance(sets, list) else []


_TOML_SHORT_ESCAPES = {"\b": "\\b", "\t": "\\t", "\n": "\\n", "\f": "\\f", "\r": "\\r", '"': '\\"', "\\": "\\\\"}


def _toml_str(text: str) -> str:
    """A TOML basic string that is pure ASCII, so no reader has an encoding question (git's output is decoded with the
    locale encoding). JSON is not usable here: it writes a character outside the Basic Multilingual Plane as a
    surrogate pair, which TOML refuses, where TOML spells it as a single ``\\UXXXXXXXX``."""
    out = ['"']
    for ch in text:
        code = ord(ch)
        if ch in _TOML_SHORT_ESCAPES:
            out.append(_TOML_SHORT_ESCAPES[ch])
        elif code < 0x20 or code >= 0x7F:
            out.append(f"\\u{code:04x}" if code <= 0xFFFF else f"\\U{code:08x}")
        else:
            out.append(ch)
    out.append('"')
    return "".join(out)


def _toml_key(key: object) -> str:
    text = str(key)
    return text if re.fullmatch(r"[A-Za-z0-9_-]+", text) else _toml_str(text)


def _toml_value(value: object) -> str:
    """A TOML literal for a value the reader found in a hand-written table."""
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, (int, float)):
        return repr(value)
    if isinstance(value, str):
        return _toml_str(value)
    if isinstance(value, (datetime.datetime, datetime.date, datetime.time)):
        return value.isoformat()
    if isinstance(value, list):
        return "[" + ", ".join(_toml_value(v) for v in value) + "]"
    if isinstance(value, dict):
        return "{ " + ", ".join(f"{_toml_key(k)} = {_toml_value(v)}" for k, v in value.items()) + " }"
    raise ValueError(f"cannot carry a grip.toml value of type {type(value).__name__} through `store commit`")


#: What `_write_native_members` derives (or carries by name) itself. Every other key in the record is the owner's
#: declaration and is carried through verbatim (`[approvals]` was once dropped here, so the review gate read
#: `required = 0` from the second feature on).
_WRITER_OWNS = frozenset({"schema_version", "workspace_name", "mode", "members", "sets"})


def _existing_document(root: Path) -> dict:
    """The grip.toml on disk as a document; empty when there is none. One that cannot be read is refused through the
    shared reader: the writer fills its new file from this one, and an empty answer there wrote a grip.toml without the
    owner's mode, sets and tables."""
    path = root / "grip.toml"
    if not path.is_file():
        return {}
    return _parsed_grip_toml(_grip_toml_bytes(path), next_steps._shown(str(path)))


def _is_table_array(value: object) -> bool:
    return isinstance(value, list) and bool(value) and all(isinstance(v, dict) for v in value)


def _existing_mode(root: Path) -> str:
    """The workspace `mode` of the grip.toml on disk; compat when there is no document or it says nothing."""
    return _workspace_mode(_existing_document(root))


def _write_native_members(root: Path, members: list[dict[str, str]], mode: str | None = None) -> None:
    document = _existing_document(root)
    # The record's name, not this checkout's directory name: a second machine's clone sits in a directory of its own
    # choosing, and its first commit renamed the workspace to it. Derived only when there is no record.
    recorded_name = document.get("workspace_name")
    name = recorded_name if isinstance(recorded_name, str) and recorded_name.strip() else root.name
    lines = ["schema_version = 1", f"workspace_name = {_toml_str(name)}"]
    # `mode` is the owner's declaration, like `[[sets]]`: carried through, or the first `store commit` would turn a
    # full-mode workspace back into a compat one. Top-level, so it comes before the first table.
    if (mode or _existing_mode(root)) == "full":
        lines.append('mode = "full"')
    carried = {k: v for k, v in document.items() if k not in _WRITER_OWNS}
    # Other top-level values also come before the first table, or TOML would read them as the table's keys.
    lines.extend(f"{_toml_key(k)} = {_toml_value(v)}" for k, v in carried.items()
                 if not isinstance(v, dict) and not _is_table_array(v))
    lines.append("")
    for member in members:
        lines.extend([
            "[[members]]",
            f"name = {_toml_str(member['name'])}",
            f"path = {_toml_str(member['path'])}",
            f"upstream = {_toml_str(member.get('upstream', 'origin/main'))}",
            f"ref = {_toml_str(member.get('ref', 'main'))}",
            f"pin = {_toml_str(member['pin'])}",
            'mode = "full"',
            "[members.remotes]",
            f"origin = {_toml_str(member['remote'])}",
            "",
        ])
    # `[[sets]]` is the owner's declaration (hand-edited), not something this writer derives from the members: carry it
    # through, or the first `store commit` would drop every declared set the gate reads.
    for declared in _existing_sets(root):
        lines.append("[[sets]]")
        lines.extend(f"{_toml_key(key)} = {_toml_value(value)}" for key, value in declared.items())
        lines.append("")
    # Every table the owner declared (`[approvals]` among them), and every array of tables, carried verbatim. A nested
    # table is written inline, which TOML reads back as the same value.
    for key, value in carried.items():
        if isinstance(value, dict):
            lines.append(f"[{_toml_key(key)}]")
            lines.extend(f"{_toml_key(k)} = {_toml_value(v)}" for k, v in value.items())
            lines.append("")
        elif _is_table_array(value):
            for table in value:
                lines.append(f"[[{_toml_key(key)}]]")
                lines.extend(f"{_toml_key(k)} = {_toml_value(v)}" for k, v in table.items())
                lines.append("")
    (root / "grip.toml").write_text("\n".join(lines), encoding="utf-8")


def _url_has_credentials(url: str) -> bool:
    """Refuse URL userinfo except an SSH login, never by printing the URL (owner: grip.url_has_credentials)."""
    return grip_mod.url_has_credentials(url)


def _credential_refusal(name: str) -> NativeStoreRefusal:
    return NativeStoreRefusal(
        f"{name} origin contains credentials or cannot be parsed; remove URL userinfo and use a credential helper", 4
    )


def _infer_member_branch(path: Path) -> tuple[str, str]:
    """(ref, upstream) for the member checkout at `path`: the branch it is ON, not a literal.

    This used to be the fixed pair ("main", "origin/main") for every member, so a member on
    `core/main` had its pin checked against `origin/main` and the first `store commit` of a
    correct workspace was refused. The rule, with each edge decided:

      * attached to branch B: ref = B, and upstream = B's tracking ref when that ref's remote
        is `origin`, else `origin/B`. ORIGIN ONLY, because `grip.toml` carries the member's
        origin url and nothing else: a recorded upstream on any other remote (a fork whose
        branch tracks `upstream/main`) names a remote that a fresh clone and materialize does
        not have, and `store check` there exits 5 "cannot fetch upstream" where the original
        root passed. A branch tracking a LOCAL branch (its remote is ".") is the same case:
        its `@{upstream}` has no remote part, or one that is a local branch name, so it falls
        back too.
      * a branch with no upstream is NOT refused here: init is not where that is said, and the
        coverage check at commit then names the branch that is really missing ("not on
        origin/B; push it first") instead of naming main.
      * detached HEAD (or no readable branch): today's defaults, no refusal. A materialized
        workspace is detached at its pins, so refusing would break init there, and an
        uncovered pin is already refused at commit.

    One reader, so every caller that records a member agrees on what its branch is.
    """
    current = _store_git(path, "branch", "--show-current", check=False)
    branch = current.stdout.strip() if current.returncode == 0 else ""
    if not branch:
        return "main", "origin/main"
    tracking = _store_git(path, "rev-parse", "--abbrev-ref", "--symbolic-full-name", "@{upstream}", check=False)
    upstream = tracking.stdout.strip() if tracking.returncode == 0 else ""
    remote = _store_git(path, "config", "--get", f"branch.{branch}.remote", check=False).stdout.strip()
    if remote != "origin" or not upstream:
        upstream = f"origin/{branch}"
    return branch, upstream


def _member_from_path(root: Path, rel: str, name: str) -> dict[str, str]:
    """The member record for one checkout, wherever its path came from.

    One reader for all three sources (a declared spec, an explicit `--member`, direct-child
    discovery), so the credential refusal, the origin requirement and the pin read cannot
    drift between them.
    """
    path = root / rel
    remote = _store_git(path, "remote", "get-url", "origin", check=False)
    if remote.returncode:
        raise NativeStoreRefusal(
            f"{rel} has no origin remote; store init cannot pin a member it cannot fetch", 4
        )
    url = remote.stdout.strip()
    if _url_has_credentials(url):
        raise _credential_refusal(rel)
    ref, upstream = _infer_member_branch(path)
    return {
        "name": name,
        "path": rel,
        "remote": url,
        "upstream": upstream,
        "ref": ref,
        "pin": _store_git(path, "rev-parse", "HEAD").stdout.strip(),
    }


def _declared_member_paths(root: Path) -> list[tuple[str, str]]:
    """(name, path) for each member the root's OWN spec declares, or [] when it declares none.

    The alpha spec (`.grip/workspace_spec.toml`, `[[repos]]`) is read because it is what a real
    workspace carries BEFORE it is adopted: a real workspace declares its members' nested
    paths (`core/config`, `team-b/config`) there. Section 3a's rule that init never edits an adopted root's own
    files is untouched -- this only READS the declaration.
    """
    spec = root / ".grip" / "workspace_spec.toml"
    if not spec.is_file():
        return []
    try:
        doc = tomllib.loads(spec.read_text())
    except tomllib.TOMLDecodeError as exc:
        raise NativeStoreRefusal(f"the workspace spec at {spec} is not readable TOML: {exc}", 4)
    declared: list[tuple[str, str]] = []
    for entry in doc.get("repos", []):
        rel = str(entry.get("path", "")).strip()
        if not rel:
            continue
        declared.append((str(entry.get("name", "")).strip() or _name_for_path(rel), rel))
    return declared


def _name_for_path(rel: str) -> str:
    """`core/config` -> `core-config`: the name the alpha spec in this workspace already uses."""
    return rel.strip("/").replace("/", "-")


def _normalise_member_path(root: Path, rel: str) -> str:
    """The member path the store will record, or a refusal at 4 that names it.

    A member path becomes a gitlink path, so it has to be one git can write: relative, inside
    the root, and free of a `..` part. Measured 2026-09-28 -- `--member ../outside` inited rc 0
    and then failed at `store commit` rc 5 with `update-index: --cacheinfo cannot add
    ../outside`, i.e. the verb built a store that could never commit.
    """
    posix = PurePosixPath(rel.strip())
    normalised = str(posix)
    if posix.is_absolute() or normalised in ("", ".") or ".." in posix.parts:
        raise NativeStoreRefusal(
            f"member path {rel!r} is not usable: it must be a relative path inside the root",
            4,
        )
    target = (root / normalised).resolve()
    root_resolved = root.resolve()
    if target != root_resolved and root_resolved not in target.parents:
        raise NativeStoreRefusal(
            f"member path {rel!r} resolves outside the root ({target})",
            4,
        )
    return normalised


def _is_member_checkout(root: Path, rel: str) -> bool:
    path = root / rel
    if not path.is_dir():
        return False
    top = _store_git(path, "rev-parse", "--show-toplevel", check=False)
    return top.returncode == 0 and Path(top.stdout.strip()).resolve() == path.resolve()


# The one-release NAME fallback on the NATIVE STORE path, the sibling of
# `spec_apply._note_alpha_checkout`. gr2 alpha placed members by NAME, so a root whose
# member name differs from its declared path may hold the checkout at `<root>/<name>`
# with nothing at the path. Keyed on the two absolute paths, so a verb that resolves a
# member twice in one process still prints ONE line for one user action.
_NAME_PLACED_NOTED: set[tuple[str, str]] = set()


def _note_name_placed(member: dict[str, str], declared: Path, at_name: Path) -> None:
    """The one-release note for the native store: EXACTLY ONE line, naming BOTH coordinates.

    The line has to name where the checkout IS and the declaration that disagrees with it.
    A message naming only the path is the refusal this replaces, and one naming only the
    name leaves the reader unable to find the manifest line that disagrees with it.
    """
    key = (str(declared), str(at_name))
    if key in _NAME_PLACED_NOTED:
        return
    _NAME_PLACED_NOTED.add(key)
    typer.echo(
        f"note: '{member['name']}' is checked out at {at_name}, the name gr2 placed members "
        f"by until this release, while grip.toml declares its path as {member['path']!r} "
        f"({declared}). Reading the existing checkout where it is; nothing is moved and "
        "nothing is cloned over it.",
        err=True,
    )


def _claimed_member_paths(
    root: Path, members: list[dict[str, str]], exclude: dict[str, str] | None = None
) -> set[Path]:
    """Every OTHER member's TWO coordinates -- declared path AND name -- resolved.

    BOTH COORDINATES, and that is the whole point. The first cut of this built the set from
    DECLARED PATHS alone, and a SECOND reader broke it: a member whose checkout sits at its NAME
    coordinate (its declared path has nothing at it -- exactly the alpha-era placement this
    fallback exists for) contributed its declared path to the set and NOT the directory its
    checkout actually occupies. Another member whose name then landed on that directory found it
    UNCLAIMED and read it -- and pinned it -- as surely as the rename case, with no rename
    anywhere. Measured: `beta` declaring `beta-declared` while its checkout sits at `beta`, and
    `alpha` renamed to `beta`, put beta's HEAD on BOTH rows.

    `exclude` IS LOAD-BEARING, not tidiness: a member's OWN name coordinate must never be in its
    own claim set, or the fallback would refuse the very directory it exists to find.

    NAMED `_claimed_member_paths`, not `_declared_member_paths`: this module ALREADY defines
    `_declared_member_paths(root)` with a DIFFERENT signature, and a second definition under that
    name shadows the first silently -- it parses, and the existing one-argument caller fails only
    at RUNTIME with a TypeError. Found by grepping the name after writing it; no syntax check can
    see a redefinition at all.
    """
    claimed: set[Path] = set()
    for member in members:
        if member is exclude:
            continue
        claimed.add((root / member["path"]).resolve())
        name = str(member.get("name", ""))
        if name and keys.member_path_key(name) != keys.member_path_key(member["path"]):
            try:
                claimed.add((root / _normalise_member_path(root, name)).resolve())
            except NativeStoreRefusal:
                # A sibling whose name cannot be normalised claims nothing; its own reads are
                # refused elsewhere and it must not take the fallback away from anyone.
                continue
    return claimed


def _native_member_working_root(
    root: Path, member: dict[str, str], claimed: set[Path]
) -> Path:
    """Where this member's checkout actually IS: the PATH first, then the NAME.

    THE PATH WINS WHENEVER IT HOLDS A CHECKOUT, and the NAME is consulted only when it
    does not -- so every root whose two coordinates agree resolves exactly as before, and
    this cannot change which member a verb reads.

    When nothing is at the path and a checkout sits at the name, the checkout is read
    WHERE IT IS and both coordinates are named. Nothing is moved; nothing is cloned over
    it. The alternative was a refusal, and it is the wrong one here: the member is present
    and healthy, one directory over, and "cannot measure" tells the user nothing about
    where it went. Exit 5 stays for a member that really is unreadable.

    `claimed` IS EVERY OTHER MEMBER'S TWO COORDINATES, RESOLVED (`_claimed_member_paths`, called
    with `exclude=<this member>`), and the fallback REFUSES a name coordinate that lands **on OR
    INSIDE** one -- a subtree test, not an equality test. Landing on a different member's directory
    is what let a renamed member be measured, and PINNED, from its neighbour; landing *inside* one
    is the same wrong pin one level out, and equality alone cannot see it.

    IT IS REQUIRED, deliberately, on a reader's suggestion. It was typed `= None` with an
    `in (claimed or ())` test, so a caller that forgot the argument turned the guard OFF silently
    -- a guard failing in the one direction that has no symptom and no error. Every caller passes
    it today, so requiring it costs nothing and turns the omission into a TypeError.
    """
    declared = root / member["path"]
    if _is_member_checkout(root, member["path"]):
        return declared
    name = str(member.get("name", ""))
    if name and keys.member_path_key(name) != keys.member_path_key(member["path"]):
        try:
            # THE NAME IS A PATH COORDINATE, so it goes through the SAME normaliser the declared
            # path does. Without this the fallback was a second door into the escape that
            # normaliser exists to close: a name that is ABSOLUTE or carries `..` resolved
            # outside the root, `store status` reported the foreign checkout's HEAD, and
            # `store commit` ran git (fetch) inside it. Refused here exactly as a path is.
            at_name_rel = _normalise_member_path(root, name)
        except NativeStoreRefusal:
            # Falling back to `declared` keeps the refusal the parent already gives this shape:
            # the member stays unmeasurable, which is what a containing store should say.
            return declared
        if _is_member_checkout(root, at_name_rel):
            # A NAME THAT LANDS ON ANOTHER MEMBER'S DECLARED PATH IS NOT THIS MEMBER'S CHECKOUT.
            # Found by Apollo's r2 on this lane (2026-09-30): member `alpha` RENAMED to `beta` while
            # a member named `beta` exists, and alpha's declared path empty. The fallback resolved
            # alpha's name onto beta's checkout, so `store status` reported beta's HEAD on alpha's
            # row AND `store commit` REWROTE alpha's gitlink pin to beta's sha at rc 0. The parent
            # refuses this shape, so the fallback INTRODUCED it; a wrong READ is a bad answer, a
            # wrong PIN is a bad byte in the root snapshot.
            #
            # CONTAINMENT, NOT A CONFIG GATE: refusing a duplicate member NAME once at discovery is
            # a smaller diff and would close THIS example, but it refuses the whole WORKSPACE for a
            # collision that only the fallback can act on, and it misses the wider class -- a name
            # that lands on a path another member declares under a DIFFERENT name, where no
            # duplicate name exists at all. This closes the class that can write.
            # A SUBTREE TEST, not an equality test, and the difference is a whole class of shape.
            # Exact membership closes "the name lands ON another member's coordinate" and CANNOT
            # close "the name lands INSIDE one" -- measured by a reader (2026-09-30) on
            # `alpha.name = "beta/nested"` with `beta/nested` a real checkout carrying its own
            # fetchable origin: alpha's gitlink pin was rewritten to the NESTED checkout's HEAD at
            # rc 0, which is the same wrong-pin severity as the direct collision.
            #
            # ⚠ AND THAT SHAPE ALMOST READ AS CLOSED ANYWAY. With NO remote on the nested checkout
            # the read WAS stopped -- by §5a's coverage fetch (`cannot fetch origin`), not by this
            # guard. A refusal arriving from a DIFFERENT guard looks exactly like this predicate
            # working, so the row that witnesses it must give the nested checkout a real origin.
            target = (root / at_name_rel).resolve()
            if any(p == target or p in target.parents for p in claimed):
                return declared
            at_name = root / at_name_rel
            _note_name_placed(member, declared, at_name)
            return at_name
    return declared


def _discover_members(root: Path, declared: list[str] | None = None) -> list[dict[str, str]]:
    """The member checkouts `store init` records, in the order the sources are trusted.

    ⚠ PATHS THE ROOT DECLARES COME BEFORE ANY GUESS (measured 2026-09-28 on a root whose
    members sit one level down). This used to iterate `root.iterdir()` and nothing else, so a
    root whose members sit one level down (`core/config`, `team-b/config`) refused with "no
    sibling git repositories found to store" while its own spec named both paths. The depth-1/depth-2 control that found
    it: the SAME member clone moved to depth 1 inited rc 0.

    Order: explicit `--member` paths, then the root's declared spec, then direct children. A
    source that names members is never silently answered with "nothing found" -- if a named
    path is not a checkout, the refusal NAMES it, because that message is the only thing a
    stranger has to go on.
    """
    if declared:
        # ⚠ A NAMED PATH GETS THE SAME CHECKS AS A DECLARED ONE (found by two readers, 2026-09-28).
        # Without the checkout check, `--member plain` on a plain folder exited 0 and recorded the
        # ROOT's origin and HEAD as member "plain": `rev-parse --show-toplevel` inside a folder
        # that is not a checkout resolves to the ENCLOSING root, so the answer looked like a
        # member with an origin. And without the path checks, `--member ../outside` exited 0 and
        # built a store that could never commit -- `update-index --cacheinfo cannot add
        # ../outside` at rc 5, in git's own words. Every refusal here happens BEFORE a record is
        # built, and every one NAMES the path: "no origin remote" or a raw git fatal describes a
        # symptom the caller cannot act on.
        entries = [(None, rel) for rel in declared]
    else:
        spec_members = _declared_member_paths(root)
        if not spec_members:
            members: list[dict[str, str]] = []
            for path in sorted(root.iterdir()):
                if not path.is_dir() or path.name.startswith("."):
                    continue
                if not _is_member_checkout(root, path.name):
                    continue
                members.append(_member_from_path(root, path.name, path.name))
            return members
        entries = [(name, rel) for name, rel in spec_members]

    resolved: list[tuple[str, str]] = []
    seen_paths: set[str] = set()
    seen_names: dict[str, str] = {}
    seen_targets: dict[Path, str] = {}
    problems: list[str] = []
    root_resolved = root.resolve()
    for given_name, rel in entries:
        try:
            normalised = _normalise_member_path(root, rel)
        except NativeStoreRefusal as exc:
            problems.append(str(exc))
            continue
        # ⚠ THE NAME COMES FROM THE NORMALISED PATH, not the caller's spelling: `./core/config`
        # used to name a member `.-core-config`. A declared spec's own name wins where it gave one.
        name = given_name or _name_for_path(normalised)
        if normalised in seen_paths:
            # The SAME path named twice is one member, not a refusal: the caller has said the
            # same thing twice, which is a de-duplication and not a mistake to bounce.
            continue
        if name in seen_names:
            problems.append(
                f"{seen_names[name]!r} and {normalised!r} both resolve to the member name {name!r}"
            )
            continue
        target = (root / normalised).resolve()
        # ⚠ A MEMBER PATH MUST NOT BE THE ROOT OR AN ALIAS OF ANOTHER MEMBER (found by the reads
        # on the range that added the path checks; both cases are the base's behaviour too).
        # `self -> .` resolved to the root and was recorded as a member carrying the ROOT's
        # origin and HEAD; `alias -> core/config` is one checkout claiming two names. Both left
        # init exiting 0 and `store commit` refusing them at 4 afterwards.
        if target == root_resolved:
            problems.append(f"member path {normalised!r} resolves to the ROOT itself, not a member")
            continue
        if target in seen_targets:
            problems.append(
                f"member path {normalised!r} resolves to the same checkout as "
                f"{seen_targets[target]!r}: one checkout cannot be two members"
            )
            continue
        if not _is_member_checkout(root, normalised):
            # Each state named as what is at the path, so the fix matches it: nothing at all (a declared member
            # never cloned here) is not "a folder", and neither is a file or a link. A link is asked first, since
            # is_dir() follows it, and lexists() so a broken link is not read as nothing.
            at = root / normalised
            if not os.path.lexists(at):
                problems.append(
                    f"declared member {normalised!r} is ABSENT: nothing at {at}; clone it "
                    f"there, or drop it from the member list"
                )
            elif at.is_symlink():
                problems.append(
                    f"member path {normalised!r} is a symlink to {os.readlink(at)}, not a git checkout: "
                    f"point it at a clone, or drop it from the member list"
                )
            else:
                kind = "a folder" if at.is_dir() else "a file"
                problems.append(
                    f"member path {normalised!r} is {kind}, not a git checkout: a member is a checkout "
                    f"with its own origin; make it a clone, or drop it from the member list"
                )
            continue
        seen_paths.add(normalised)
        seen_names[name] = normalised
        seen_targets[target] = normalised
        resolved.append((name, normalised))
    # ONE refusal naming EVERY problem: a caller fixing paths one refusal at a time is the
    # failure mode this replaces, and the paths are the only thing they can act on.
    if problems:
        raise NativeStoreRefusal("cannot use these member paths: " + "; ".join(problems), 4)
    return [_member_from_path(root, rel, name) for name, rel in resolved]


def _refuse_init_disagreement(root: Path, members: list[dict[str, str]] | None = None) -> None:
    """Exit 4 when an existing `grip.toml` names a different root than this one is.

    `store init` is idempotent, and this is what makes the word mean something: a second
    init against a spec the root no longer matches is a disagreement, not a no-op
    (design section 5). Before this, a root carrying another root's `grip.toml` returned 0
    and said nothing (measured 2026-09-28).

    Identity only -- name, path, origin. PINS ARE NOT COMPARED ON PURPOSE: the pin belongs
    to `store commit`, so comparing it would make a re-init after any commit refuse, which
    is not what idempotent means. And an empty discovery is not a disagreement: a root
    whose members live at nested paths (the witness shape, `core/config`) is derived from
    `.grip/workspace_spec.toml`, not from siblings, and the document is the authority there.
    """
    if members is None:
        members = _discover_members(root)
    if not members:
        return
    document = _grip_document(root)

    def identity(entry: dict) -> str:
        return f"path={entry.get('path')} origin={(entry.get('remotes') or {}).get('origin')}"

    recorded = {
        str(member.get("name")): identity(member)
        for member in document.get("members", [])
        if isinstance(member, dict)
    }
    actual = {member["name"]: f"path={member['path']} origin={member['remote']}" for member in members}
    if recorded == actual:
        return
    from .read_review import _redact

    def shown(text: str) -> str:
        place, sep, origin = text.partition(" origin=")
        return f"{place}{sep}{_redact(origin)}"

    for name in sorted(set(recorded) | set(actual)):
        if recorded.get(name) != actual.get(name):
            raise NativeStoreRefusal(
                f"grip.toml disagrees with this root: {name} is recorded as "
                f"{shown(recorded.get(name, '<absent>'))} but the root has {shown(actual.get(name, '<absent>'))}",
                4,
            )


STORE_INCOMPLETE_PREFIX = "cannot complete this store verb: "
STORE_COMMIT_UNCHANGED = "Nothing to record: every pin already matches the root's last commit."

#: Every store verb names its root the same way: `--root/-C`, else the current directory (the shared spelling of
#: root_option.ROOT_OPTION). A walk run from outside a workspace, or from inside another one, names the one it means.
STORE_ROOT_OPTION = typer.Option(
    None, "--root", "-C", help="The workspace root to act on (default: the current directory).")


def _store_root(root: Path | None, positional: Path | None = None) -> Path:
    """The root a store verb acts on: `--root/-C`, the verb's own root argument (init, migrate-reviews), or cwd."""
    if root is not None and positional is not None:
        typer.echo("the workspace root was given twice: as the first argument and with --root/-C", err=True)
        raise typer.Exit(code=2)
    chosen = root if root is not None else positional
    return Path.cwd() if chosen is None else chosen.resolve()


def _store_root_upward(root: Path | None, verb: str, git_word: str) -> Path:
    """The root for a verb that may run from inside a member: `--root/-C`, else the nearest workspace at or above the
    current directory, by the review verbs' own walk (`workspace_root._resolve_workspace_root`). With no workspace up there it
    refuses at 5 naming where it started, and does not send the caller to init a store inside a member.

    Without -C it first decides as its top-level verb does (`root_verbs.resolve`): inside a member checkout it refuses
    at 2 naming `git_word` unless the store says inside_member = "root", and a bad inside_member value refuses at 2.
    A store root found there is the root returned. Inside a griplink member the same refusal applies, as for top-level
    add and commit. With no root (a lane's spec workspace), or a griplink root from outside a member, the walk below
    runs as before. store checkout inside a griplink member also takes the walk below, which refuses at 5 as before;
    top-level checkout acts there."""
    if root is not None:
        return _store_root(root)
    from . import root_verbs
    from .workspace_root import _is_workspace_root, _resolve_workspace_root

    try:
        decided = root_verbs.resolve(verb, git_word)
    except root_verbs.RootVerbRefusal as exc:
        typer.echo(str(exc), err=True)
        raise typer.Exit(code=exc.code) from exc
    if decided is not None and decided.shape == root_verbs.STORE:
        return decided.path  # the root that decided is the root acted on: one walk, not two

    found = _resolve_workspace_root(None)
    if not _is_workspace_root(found):
        try:
            _refuse_moved_workspace(found)  # a moved root has no grip.toml; it answers first, as from -C
        except NativeStoreRefusal as exc:
            typer.echo(str(exc), err=True)
            raise typer.Exit(code=exc.code)
        typer.echo(
            f"no workspace root at or above {found} (a store root's grip.toml, or .grip/workspace_spec.toml); "
            "run this inside a workspace, or name its root with -C <root>",
            err=True,
        )
        raise typer.Exit(code=5)
    return found


def _store_advice(root: Path | None, verb: str) -> str:
    """`gr2 store <verb>` as it must be typed from the current directory to act on `root`.

    Advice a verb prints is run from where the verb was run. A root named with -C that the advice did not carry
    acted on the current directory instead, with exit 0: the wrong workspace. So the root goes in as `-C <root>`,
    quoted to paste, whenever it is not the current directory (a hook runs at the root, so its advice stays bare).
    """
    advice = f"gr2 store {verb}"
    if root is None:
        return advice
    try:
        here = Path.cwd().resolve()
    except OSError:
        here = None
    if Path(root).resolve() != here:
        advice += f" -C {shlex.quote(str(root))}"
    return advice


def _echo_layered(root: Path, layered: list[str]) -> None:
    """One line per member whose pin went into the record as a layer."""
    import typer

    pins = {m["name"]: m["pin"] for m in _native_members(root)}
    for name in layered:
        typer.echo(f"{name}: pin {pins[name][:12]} is on no remote; carried as a layer in the record")
"""Section 5's exit table has no room for an internal error.

For the whole `store` group the table is 0 ok, 2 usage, 3 refused on coverage or cleanliness,
4 refused as inconsistent or beta, 5 cannot measure. A verb that could not COMPLETE -- an
unexpected git failure, an unreadable root -- has no code of its own in that set, so it
reports 5 and prefixes its message with this string. THE PREFIX IS PART OF THE SURFACE, not a
style choice: it is what tells a measured "cannot measure" apart from a wrapped exception, and
a caller reading the code alone cannot. Named as a constant so the ten handlers share one
spelling, and named in the change description so a reader can hold the contract.
"""

def _compile_workspace_gitignore(declaration: str) -> str:
    from .gitinclude import compile_gitignore

    generated, notices = compile_gitignore(declaration)
    if notices:
        detail = "; ".join(f"{n.line}: {n.reason}" for n in notices)
        raise NativeStoreRefusal(f".gitinclude cannot be compiled: {detail}", 4)
    return generated


def _regenerate_workspace_gitignore(root: Path) -> bool:
    declaration = root / ".gitinclude"
    if declaration.is_symlink():
        raise NativeStoreRefusal(".gitinclude must be a regular file, not a symlink", 4)
    if declaration.exists() and not declaration.is_file():
        raise NativeStoreRefusal(".gitinclude must be a regular file", 4)
    if not declaration.is_file():
        return False  # Historical adopted roots keep their owner's file.
    _validate_workspace_ignore_paths(root)
    generated = _compile_workspace_gitignore(declaration.read_text(encoding="utf-8"))
    _publish_workspace_gitignore(root, generated)
    return True


def _validate_workspace_ignore_paths(root: Path) -> None:
    for name in (".gitinclude", ".gitignore"):
        path = root / name
        if path.is_symlink() or (path.exists() and not path.is_file()):
            raise NativeStoreRefusal(f"{name} must be a regular file, not a symlink or directory", 4)
    tracked = _store_git(root, "ls-files", "--", ".gitignore").stdout
    if tracked:
        raise NativeStoreRefusal(".gitignore is tracked; preserve the owner's file and resolve the declaration conflict before generation", 4)


def _publish_workspace_gitignore(root: Path, generated: str) -> None:
    """Replace generated output without opening an existing owner path."""
    import os
    import stat
    import tempfile

    _validate_workspace_ignore_paths(root)
    target = root / ".gitignore"
    mode = stat.S_IMODE(target.stat().st_mode) if target.exists() else 0o644
    fd, temporary = tempfile.mkstemp(prefix=".gitignore-", dir=root)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as stream:
            stream.write(generated)
        os.chmod(temporary, mode)
        os.replace(temporary, target)
    finally:
        try:
            os.unlink(temporary)
        except OSError:
            pass  # Cleanup cannot replace a primary write/replace failure.


def _write_gitignore(root: Path, members: list[dict[str, str]]) -> None:
    """Seed the inclusion declaration, then use the existing compiler."""
    declaration = root / ".gitinclude"
    _validate_workspace_ignore_paths(root)
    if not declaration.exists():
        declaration.write_text("grip.toml\n" + "".join(f"{m['path']}\n" for m in members), encoding="utf-8")
    _regenerate_workspace_gitignore(root)


def _griplink_init(root: Path, *, member_paths, clone_values, ref_values, json_output: bool,
                   remote: str | None = None) -> None:
    """Full mode makes a griplink root (section 13): main and an empty STOOK, then each --clone added as a member.
    A repository that is there already, clean and on main, becomes the root with its history as it is. --member (adopt
    an existing checkout) is refused at 4; full mode has no adopt step."""
    from . import griplink

    if member_paths:
        typer.echo("--member: full mode adds members by url (--clone NAME=URL, or gr2 add <url>); adopting an existing "
                   "checkout is not a full-mode step", err=True)
        raise typer.Exit(code=4)
    checkouts = sorted(p.name for p in root.iterdir() if (p / ".git").exists()) if root.is_dir() else []
    if checkouts:
        typer.echo(f"{root} already holds git checkouts ({', '.join(checkouts)}); full mode adds members by url, so "
                   "make the root in a new directory with --clone NAME=URL for each", err=True)
        raise typer.Exit(code=4)
    try:
        clones = _parse_clone_values(clone_values) if clone_values else []
        refs = _parse_ref_values(ref_values or [], [name for name, _ in clones])
    except NativeStoreRefusal as exc:
        typer.echo(str(exc), err=True)
        raise typer.Exit(code=exc.code)
    try:
        if remote is not None:
            remote = griplink.remote_address(remote)  # before anything is made
            griplink.refuse_another_origin(root, remote)  # a repository that is there may have one
        griplink.init(root)
        if remote is not None:
            griplink.set_remote(root, remote)
        for name, url in clones:
            griplink.add(root, name, url, refs.get(name))
        author = griplink.writes_as(root)
    except griplink.GriplinkRefusal as exc:
        typer.echo(str(exc), err=True)
        raise typer.Exit(code=exc.code)
    except RuntimeError as exc:
        typer.echo(f"{STORE_INCOMPLETE_PREFIX}{exc}", err=True)
        raise typer.Exit(code=5)
    if json_output:
        typer.echo(json.dumps({"status": "initialized", "path": str(root), "store": "griplink", "author": author}))
    else:
        typer.echo(f"Initialized full-mode workspace root at {root}")
        typer.echo(f"Its commits are written as {author}")


def _parse_clone_values(values: list[str], label: str = "--clone values") -> list[tuple[str, str]]:
    """(name, url) for each `--clone NAME=URL`, or a usage error naming every bad value.

    A NAME is one path segment, because the member is cloned at `<root>/<NAME>` and recorded with
    that path: no separator, no leading dot or dash, not `..`. Checked before anything touches the
    disk, so a typo never leaves a half-made root behind.
    """
    parsed: list[tuple[str, str]] = []
    problems: list[str] = []
    seen: set[str] = set()
    for value in values:
        raw_name, sep, url = value.partition("=")
        name, url = raw_name.strip(), url.strip()
        if not sep or not name or not url:
            problems.append(f"{value!r} is not NAME=URL")
            continue
        if "/" in name or "\\" in name or name.startswith((".", "-")):
            problems.append(f"member name {name!r} must be one path segment, not starting with '.' or '-'")
            continue
        try:
            name_rules.git_ref(raw_name, "member name")
        except ValueError as exc:
            problems.append(str(exc))
            continue
        if url.startswith("-"):
            problems.append(f"member {name!r}: url must not start with '-', which git reads as an option")
            continue
        if name in seen:
            problems.append(f"member name {name!r} is given twice")
            continue
        seen.add(name)
        parsed.append((name, url))
    if problems:
        raise NativeStoreRefusal(f"cannot use these {label}: " + "; ".join(problems), 2)
    return parsed


def _parse_ref_values(values: list[str], members: list[str]) -> dict[str, str]:
    """{member: branch} for each `--ref NAME=BRANCH`, or a usage error naming every bad value, before any write."""
    refs: dict[str, str] = {}
    problems: list[str] = []
    for value in values:
        name, sep, branch = value.partition("=")
        if not sep or not name or not branch:
            problems.append(f"{value!r} is not NAME=BRANCH")
        elif name not in members:
            problems.append(f"{name!r} is not a member given with --clone")
        elif name in refs:
            problems.append(f"{name!r} is given twice")
        else:
            try:
                refs[name] = name_rules.git_ref(branch, "--ref")
            except ValueError as exc:
                problems.append(str(exc))
    if problems:
        raise NativeStoreRefusal("cannot use these --ref values: " + "; ".join(problems), 2)
    return refs


def _clone_url(url: str) -> str:
    """The url as it will be recorded: a local path that exists is made absolute, everything else is kept as given.

    A relative origin would resolve against whatever directory a later clone of the store runs in.
    """
    if "://" in url or (":" in url.split("/", 1)[0]):
        return url
    local = Path(url).expanduser()
    return str(local.resolve()) if local.exists() else url


def _plan_clones(root: Path, clones: list[tuple[str, str]]) -> list[tuple[str, str]]:
    """The clones still to make, after every refusal that can be decided before the first one runs.

    A checkout already at the name with the SAME origin is adopted (the rerun after a failed clone);
    another origin, or a folder with something in it, refuses at 4. A url carrying credentials refuses
    without being printed. On a root that is already a store, every name must already be a member with
    that origin: adding a member to an existing store is not this verb.
    """
    for name, url in clones:
        if _url_has_credentials(url):
            raise _credential_refusal(name)
    existing_store = (root / ".git").exists() and (root / "grip.toml").exists()
    recorded = {}
    if existing_store:
        recorded = {
            str(entry.get("name")): (entry.get("remotes") or {}).get("origin")
            for entry in _grip_document(root).get("members", [])
            if isinstance(entry, dict)
        }
    todo: list[tuple[str, str]] = []
    problems: list[str] = []
    for name, url in clones:
        if existing_store and recorded.get(name) != url:
            problems.append(
                f"{name} is not a member of this store with origin {url}; adding a member to an existing store "
                f"is not store init"
            )
            continue
        path = root / name
        if path.exists() and not path.is_dir():
            problems.append(f"{name}: {path} is a file, not a checkout")
        elif path.is_dir() and _is_member_checkout(root, name):
            origin = _store_git(path, "remote", "get-url", "origin", check=False)
            have = _clone_url(origin.stdout.strip()) if origin.returncode == 0 else None
            if have is None or keys.remote_url_key(have, path) != keys.remote_url_key(url, path):
                problems.append(f"{name}: the checkout at {path} has another origin; move it or name that origin")
        elif path.is_dir() and any(path.iterdir()):
            problems.append(f"{name}: {path} holds files and is not a checkout; init will not clone over it")
        else:
            todo.append((name, url))
    if problems:
        raise NativeStoreRefusal("cannot clone these members: " + "; ".join(problems), 4)
    return todo


def _make_clones(root: Path, todo: list[tuple[str, str]]) -> None:
    """Clone each planned member at its name. A failure names the member and the ones already done."""
    done: list[str] = []
    for name, url in todo:
        result = gitops.clone("--", url, str(root / name))
        if result.returncode:
            raise NativeStoreRefusal(
                f"{STORE_INCOMPLETE_PREFIX}{name} could not be cloned from its url "
                f"({_git_detail(result)}); done: {', '.join(done) or 'none'}; nothing was recorded, "
                f"so rerun the same command once the url is fixed",
                5,
            )
        done.append(name)


def _refuse_enclosing_repo(root: Path) -> None:
    """Exit 4 when `root` sits inside another repository's worktree. A root that does not exist yet is
    judged by its nearest existing parent, so `--clone` can refuse before it creates anything."""
    probe = root
    while not probe.exists() and probe != probe.parent:
        probe = probe.parent
    enclosing = _store_git(probe, "rev-parse", "--show-toplevel", check=False)
    if enclosing.returncode == 0:
        top = Path(enclosing.stdout.strip()).resolve()
        if top != root.resolve():
            raise NativeStoreRefusal(
                f"{root} is inside another repository's worktree ({top}); a store root is "
                f"its own repo -- clone or move the workspace out before store init",
                4,
            )


def _init_current_mode(root: Path) -> str | None:
    """The mode `store init --mode` must agree with: the grip.toml's own `mode` key when it has one, compat for an
    existing store (its own `.git` and a grip.toml) with no key, and None when nothing has declared a mode yet."""
    if not (root / "grip.toml").exists():
        return None
    try:
        document = tomllib.loads((root / "grip.toml").read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, tomllib.TOMLDecodeError):
        document = {}
    if "mode" in document:
        return _workspace_mode(document)
    return "compat" if (root / ".git").exists() else None


@_refuses_moved_workspace
def _native_store_init(root: Path, member_paths: list[str] | None = None,
                      clones: list[tuple[str, str]] | None = None, mode: str | None = None) -> dict[str, str]:
    """Initialize the store and return the per-hook install states (`installed`, `foreign`, `hidden`).

    `clones` are `(name, url)` members cloned at `<root>/<name>` first and then named like `--member`
    paths, so the record they get is the one an existing checkout would get.

    `mode` is the workspace mode a NEW store is written with ("compat" or "full"; None keeps what the root's
    grip.toml says, compat when it says nothing). Refused (exit 4) before anything is cloned or written, since init
    does not switch a workspace's mode: a grip.toml that declares another mode, and an existing store (its own
    `.git` and a grip.toml) in another mode, where no mode line means compat. A grip.toml alone with no mode line
    declares nothing, so it takes the mode asked for.
    """
    # A grip.toml the owner wrote before init and left unreadable is refused here, before the clones and `git init`:
    # the writer below would otherwise replace it with one that has lost its mode, sets and tables.
    _existing_document(root)
    current = _init_current_mode(root) if mode is not None else None
    if current is not None and current != mode:
        raise NativeStoreRefusal(
            f"{root} is in mode {current!r}; --mode {mode} sets the mode of a new store only, so init does not "
            f"switch it", 4)
    if clones:
        clones = [(name, _clone_url(url)) for name, url in clones]
        todo = _plan_clones(root, clones)
        # The --member paths are checked BEFORE anything is cloned, like every other refusal decidable up front:
        # `--clone a=<url> --member nope` used to clone a and only then refuse nope, leaving a stray a/. A path
        # --clone itself creates is skipped here; it cannot be a checkout until it is cloned.
        cloned_names = {keys.member_path_key(name.strip()) for name, _ in clones}
        named = [p for p in (member_paths or []) if keys.member_path_key(p.strip()) not in cloned_names]
        if named:  # mut:earlymember
            _discover_members(root, declared=named)
        if not (root / ".git").exists():
            _refuse_enclosing_repo(root)
        root.mkdir(parents=True, exist_ok=True)
        _make_clones(root, todo)
        member_paths = [*(member_paths or []), *(name for name, _ in clones)]
    # A compat store adopts the checkouts already beside it, so its root must already be a directory: refused by
    # name (exit 2, the root option's words) rather than a raw FileNotFoundError. --clone made it just above.
    if not root.is_dir():
        raise NativeStoreRefusal(
            f"{str(root)!r} is not a directory, so it cannot be the workspace root; pass the workspace root first, "
            f"or name it with -C <root>", 2)
    if (root / ".git").exists() and (root / "grip.toml").exists():
        _refuse_init_disagreement(root)
        _regenerate_workspace_gitignore(root)
        return store_hooks.install_store_hooks(root)
    # ⚠ A STORE ROOT MUST BE ITS OWN REPO. Measured 2026-09-28: before this check, `store
    # init` inside another repo's worktree returned 0 and created a NESTED repo, so the
    # root's commits lived inside a parent that would track them as ordinary files. Design
    # section 5 names this refusal (exit 4). `rev-parse --show-toplevel` succeeding on a root
    # that has no `.git` of its own is the measurement: the answer comes back as the
    # enclosing repo, which is never the root.
    _refuse_enclosing_repo(root)
    members = _discover_members(root, declared=member_paths)
    if not members:
        raise NativeStoreRefusal("no sibling git repositories found to store", 4)
    # New roots record .gitinclude. Adopted roots without that declaration
    # retain their owner's ignore file and historical index.
    created_repo = not (root / ".git").exists()
    # ⚠ PIN THE ROOT BRANCH. A bare `git init` takes its initial branch from the ambient
    # git configuration, so the same workspace produced `main` on a host whose system
    # config sets init.defaultBranch and `master` on one that does not. That is not only a
    # test-environment artifact: `store push` publishes "the ROOT branch", and `store
    # commit` commits on "the root's current branch", so two machines would publish and
    # record under different branch names for identical input. Found by break_10
    # (test_store_break_attempts.py), which could never run: the root came out on `master`
    # and its own `git checkout -q main` died in SETUP with "pathspec 'main' did not match
    # any file(s) known to git", so the row had never once exercised the verb. The suite's
    # `_isolated_git_config` fixture is what exposes it, by setting GIT_CONFIG_NOSYSTEM=1
    # and pointing GIT_CONFIG_GLOBAL at an empty file -- exactly the blank-config host a
    # stranger has. `-b` makes the branch a property of the verb, not of the machine.
    _store_git(root, "init", "-b", "main")
    _write_native_members(root, members, mode=mode)
    if created_repo:
        _write_gitignore(root, members)
    else:
        _regenerate_workspace_gitignore(root)
    # gr2's per-desk state lives under `.grip/` and is never tracked. An adopted root keeps its
    # owner's `.gitignore`, so the root's own `.git/info/exclude` carries the line (local to the clone).
    grip_mod.exclude_grip_state(root)
    # Plain `git commit` and `git push` run the store's checks (see store_hooks). Installed
    # last, so a refusal above never leaves hooks in a root that did not become a store.
    return store_hooks.install_store_hooks(root)


@_refuses_moved_workspace
def _native_store_add(root: Path, name: str, url: str, ref: str | None = None) -> dict[str, str]:
    """Clone one member at `<root>/<name>` into an existing store and record it: its entry and pin in grip.toml, its
    path in `.gitinclude`, its line in `.gitmodules`. A name already recorded, or a path already on disk, refuses at 4
    before anything is cloned. The root commit is left to `store commit`, as after `store init`."""
    if not ((root / ".git").exists() and (root / "grip.toml").exists()):
        raise NativeStoreRefusal(_inside_workspace_message(root) or f"{root} is not a store; run store init first", 4)
    url = _clone_url(url)
    if _url_has_credentials(url):
        raise _credential_refusal(name)
    members = _native_members(root)
    taken = [m["name"] for m in members if keys.member_path_key(name) in
             {keys.member_path_key(str(m["name"])), keys.member_path_key(str(m["path"]))}]
    if taken:
        raise NativeStoreRefusal(f"{name} is already a member of this store ({taken[0]}); store add does not replace it", 4)
    path = root / name
    if path.exists() or path.is_symlink():
        raise NativeStoreRefusal(f"{name}: {path} already exists; store add clones only into a new path", 4)
    branch = ["-b", ref] if ref else []
    # What the record steps below may rewrite, as bytes (None: absent), so a failure after the clone puts it back.
    index = root / _store_git(root, "rev-parse", "--git-path", "index").stdout.strip()
    saved = {p: (p.read_bytes() if p.is_file() else None)
             for p in (root / "grip.toml", root / ".gitinclude", root / ".gitignore", root / ".gitmodules", index)}
    result = gitops.clone(*branch, "--", url, str(path))
    if result.returncode:
        raise NativeStoreRefusal(f"{STORE_INCOMPLETE_PREFIX}{name} could not be cloned ({_git_detail(result)}); "
                                 f"nothing was recorded", 5)
    try:
        member = _member_from_path(root, name, name)
        members.append(member)
        _write_native_members(root, members)
        declaration = root / ".gitinclude"
        if declaration.is_file() and not declaration.is_symlink():
            text = declaration.read_text(encoding="utf-8")
            declaration.write_text(text + ("" if text.endswith("\n") or not text else "\n") + f"{name}\n",
                                   encoding="utf-8")
        _regenerate_workspace_gitignore(root)
        _store_git(root, "add", "grip.toml")
        if _workspace_mode(_grip_document(root)) != "full" and not has_foreign_gitmodules(root):
            (root / ".gitmodules").write_text(render_gitmodules(members), encoding="utf-8")
            _store_git(root, "add", "-f", ".gitmodules")
    except BaseException as exc:
        from .clone_exec import IncompleteRemoval, rmtree_or_refuse
        try:
            rmtree_or_refuse(path)
            removed = "the clone was removed"
        except IncompleteRemoval as left:
            removed = f"the clone was not fully removed ({left})"
        for saved_path, data in saved.items():
            if data is None:
                saved_path.unlink(missing_ok=True)
            else:
                saved_path.write_bytes(data)
        if not isinstance(exc, Exception):
            raise
        raise NativeStoreRefusal(f"{STORE_INCOMPLETE_PREFIX}{name} could not be recorded ({exc}); {removed} "
                                 f"and grip.toml, .gitinclude, .gitignore, .gitmodules and the index "
                                 f"were put back", 5) from exc
    return member


def _git_detail(proc: subprocess.CompletedProcess[str]) -> str:
    """git's own stderr as one line.

    A resolution refusal that DISCARDS its diagnostic leaves the user with a bare "not a root
    commit" and no way to proceed. For an ambiguous short sha git's stderr is exactly what
    names the candidates ("hint: The candidates are:"), which is the half of the refusal a
    user needs. Carried into the message rather than dropped (Atlas's sweep flagged the two
    prefix-resolution rows on these verbs).
    """
    lines = [line.strip() for line in (proc.stderr or "").splitlines() if line.strip()]
    return " | ".join(lines)


def _require_root_commit(root: Path) -> None:
    """Refuse at 5 when the root has no commit yet.

    LIFTED OUT OF `status` because the
    same unborn-HEAD read was in three more verbs: `check` ran `ls-tree HEAD`, `log` ran
    `rev-list HEAD`, and `push` inherits it from check. Each surfaced git's own "fatal: invalid
    object name 'HEAD'" -- or "ambiguous argument" -- across the exit surface, which section
    5's table has no room for. One guard, three callers, so the three cannot drift apart the
    way commit and check did on section 5a.

    It is placed AFTER the document read at every call site, so a root that is not a store at
    all still gets its own message rather than this one.
    """
    if _store_git(root, "rev-parse", "--verify", "HEAD", check=False).returncode:
        raise NativeStoreRefusal("no root commit yet; run store commit", 5)


COVERAGE_REACHABLE, COVERAGE_LANDED, COVERAGE_UNCOVERED = "reachable", "landed_by_patch", "uncovered"


def _patch_ids(path: Path, *rev_args: str) -> list[tuple[str, str]]:
    """[(patch-id, patch-id of the REVERSED change)] for the non-merge commits ``git rev-list`` names with ``rev_args``,
    in the order it lists them. ``--verbatim``, not ``--stable``: the stable id strips whitespace, so an
    indentation-only change and its revert hash the same and a revert could never un-land it. ``--verbatim`` keeps
    whitespace and is order-independent like ``--stable``. A git without it yields no id, which reads uncovered."""
    commits = _store_git(path, "rev-list", "--no-merges", *rev_args, check=False).stdout.split()
    found: list[tuple[str, str]] = []
    for commit in commits:
        pair = []
        # The reversed change is the diff from the commit back to its parent: `show -R` swaps the a/ b/ path prefixes
        # in the header, so its patch-id never matches the one a real revert commit has.
        for args in (("show", "--format=", "--no-ext-diff", commit), ("diff", "--no-ext-diff", commit, f"{commit}^")):
            shown = gitops.run(path, *args)
            ident = gitops.run(path, "patch-id", "--verbatim", input=shown.stdout).stdout.split()
            pair.append(ident[0] if shown.returncode == 0 and ident else "")
        if all(pair):
            found.append((pair[0], pair[1]))
    return found


def _coverage_of(path: Path, pin: str, upstream: str) -> str:
    """Whether ``upstream`` carries the WORK of ``pin``: ``reachable`` (the commit itself is an ancestor),
    ``landed_by_patch`` (the same change is on upstream under other commits: a rebase-merge matches commit by commit, a
    squash-merge matches the combined diff), or ``uncovered``. Containment only opens the question; the patch-id read
    closes it, because a squash or rebase leaves the commit object behind and the work landed. A change counts as
    landed only if the LAST thing upstream did with it was land it: upstream's commits are replayed in order, a commit
    carrying the change's patch-id lands it and one carrying the reversed patch-id (a revert) un-lands it.

    A merge commit in the pin's range can carry content of its own (a conflict resolution, or a file added in the
    merge), and the commit-by-commit read never sees it. So a range holding any merge, or one whose merges cannot be
    listed, is answered from the combined diff alone, which includes that content."""
    if gitops.is_ancestor(path, pin, upstream) is True:
        return COVERAGE_REACHABLE
    base = gitops.real_history_run(path, "merge-base", pin, upstream).stdout.strip()
    if not base:
        return COVERAGE_UNCOVERED
    theirs = _patch_ids(path, "--reverse", f"{base}..{upstream}")
    if not theirs:
        return COVERAGE_UNCOVERED
    merges = _store_git(path, "rev-list", "--merges", f"{base}..{pin}", check=False)
    has_merge = bool(merges.returncode) or bool(merges.stdout.strip())

    def net_landed(want: str, undo: str) -> bool:
        state = False
        for ident, reverse in theirs:
            if ident == want:
                state = True
            elif ident == undo:
                state = False
        return state

    if not has_merge:
        mine = _patch_ids(path, f"{base}..{pin}")
        if not mine:
            return COVERAGE_UNCOVERED
        if all(net_landed(ident, reverse) for ident, reverse in mine):
            return COVERAGE_LANDED
    whole = gitops.run(path, "diff", "--no-ext-diff", base, pin)
    undone = gitops.run(path, "diff", "--no-ext-diff", pin, base)
    combined = gitops.run(path, "patch-id", "--verbatim", input=whole.stdout).stdout.split()
    reverse = gitops.run(path, "patch-id", "--verbatim", input=undone.stdout).stdout.split()
    if whole.returncode or undone.returncode or not combined or not reverse:
        return COVERAGE_UNCOVERED
    return COVERAGE_LANDED if net_landed(combined[0], reverse[0]) else COVERAGE_UNCOVERED


def _remote_branches_holding(path: Path, sha: str) -> list[str]:
    """The remote-tracking branches of a member clone that contain ``sha``, as `origin/feat/x`."""
    held = _store_git(path, "for-each-ref", "--contains", sha, "--format=%(refname:short)", "refs/remotes", check=False)
    return [name for name in gitops.for_each_ref_rows(held.stdout) if held.returncode == 0 and not name.endswith("/HEAD")]


def _unpushed_steps(root: Path, path: Path, sha: str, upstream: str) -> str:
    """The next steps after "push it first", for a pin no remote branch holds (run 4: two operators met the bare
    line and neither learned what to push or that full mode keeps it unpushed). The push names the member's branch
    only when that branch contains the pin; `store check` asks about a recorded pin the HEAD may have left."""
    on = _store_git(path, "branch", "--show-current", check=False).stdout.strip() or None
    if on and gitops.is_ancestor(path, sha, "HEAD") is not True:
        on = None
    compat = _workspace_mode(_grip_document(root)) != "full"
    return next_steps._unpushed_pin(str(path), sha, upstream.partition("/")[0], on, str(root / "grip.toml"), compat)


def _push_or_switch(name: str, again: str) -> str:
    """The two ways out of a pin no remote branch holds: push it, or the member is on the wrong branch."""
    return f"push it first, or switch {name} to the branch it should be recorded on, then {again}"


def _not_on_upstream(root: Path, name: str, path: Path, sha: str, upstream: str) -> str:
    """The refusal for a pin its upstream does not reach. "push it first" is the advice only for a pin no remote
    branch holds, and it names the steps; a pushed pin is named where it is, since pushing again would change
    nothing."""
    elsewhere = _remote_branches_holding(path, sha)
    if not elsewhere:
        return (f"{name} pin {sha} is not on {upstream}; {_push_or_switch(name, 'commit again')}\n"
                f"{_unpushed_steps(root, path, sha, upstream)}")
    return (f"{name} pin {sha} is on {', '.join(elsewhere)} but not on {upstream}; check out that branch in the "
            f"member so its upstream covers the pin, then commit again")


def _resolve_member_pin(
    root: Path, member: dict[str, str], path: Path, sha: str, claimed: set[Path], allow: str | None = None
) -> dict[str, str]:
    """The member to record with pin ``sha``: the one rule `store commit` and the store's pre-commit hook share.

    THE BRANCH THE MEMBER MOVED TO, read before coverage. The record kept the branch from init, so a member moved from
    feat/greet to merged main was checked against origin/feat/greet. Same reader as init, and ONLY when the branch
    CHANGED: a member still on its recorded ref keeps its recorded upstream, which the owner may have declared by hand
    (break 08). A DETACHED member (what materialize leaves) keeps its record too. The moved branch is adopted ONLY
    when its upstream covers the pin: a member that ran `git checkout -b wip` with no new commit is still covered by
    its recorded upstream, and adopting origin/wip (which does not exist) would refuse a pin the record already covers.
    When ``allow`` is given (how the caller records an older pin anyway), the rewind check runs on the member as it
    will be recorded, against the pin the root commit records: HEAD behind it, lacking it, or on an adopted branch
    that does not contain it is refused (3). None skips it (`--allow-rewind`).
    Raises the coverage refusal (exit 3 when no upstream covers the pin)."""
    on = _store_git(path, "branch", "--show-current", check=False).stdout.strip()
    moved = None
    chosen = member
    if on and on != member.get("ref"):
        ref, upstream = _infer_member_branch(path)
        moved = {**member, "ref": ref, "upstream": upstream}
        if _member_covers(root, moved, sha, claimed):
            chosen = moved
    if allow is not None:
        _refuse_pin_rewind({**chosen, "pin": _committed_pin(root, member)}, path, sha, member.get("ref"), allow=allow, root=root)
    if chosen is moved:
        return moved
    try:
        _member_coverage(root, member, sha, claimed)
    except NativeStoreRefusal as exc:
        if moved is not None and exc.code == 3:
            elsewhere = _remote_branches_holding(path, sha)
            where = (f"the pin is on {', '.join(elsewhere)}" if elsewhere else
                     f"{_push_or_switch(member['name'], 'commit again')}\n"
                     f"{_unpushed_steps(root, path, sha, moved['upstream'])}")
            raise NativeStoreRefusal(
                f"{member['name']} pin {sha} is not on {moved['upstream']} (it is on {on}) or on its recorded "
                f"upstream {member['upstream']}; {where}", 3) from None
        raise
    return member


def _member_covers(root: Path, member: dict[str, str], sha: str, claimed: set[Path]) -> bool:
    """`_member_coverage` as a question: True when the member's upstream covers ``sha``, False on
    its exit-3 answers (not on the upstream, or landed under other commits). Every other refusal (an
    invalid upstream, a fetch that fails) is raised, never read as an answer."""
    try:
        _member_coverage(root, member, sha, claimed)
    except NativeStoreRefusal as exc:
        if exc.code != 3:
            raise
        return False
    return True


def _member_coverage(
    root: Path, member: dict[str, str], sha: str, claimed: set[Path]
) -> None:
    """Section 5a, in ONE place, so two verbs cannot answer it with different refs.

    §5a: run `git fetch <upstream-remote>` and fail with exit 5 if it fails, then
    `git merge-base --is-ancestor <sha> <upstream>`; the check is against `upstream`, never
    against the literal name `origin`.

    THIS HELPER EXISTS BECAUSE OF A MEASURED DIVERGENCE (measured
    against base acb74890): `store commit` compared against the literal `origin/main` and
    never fetched, while `store check` fetched and compared against `member["upstream"]`.
    The two disagree only when a member sets `upstream` to anything else --
    `_write_native_members` writes `upstream = member.get("upstream", "origin/main")`, so the
    DEFAULT EQUALS THE HARDCODE and every member on today's data agreed with itself. The
    fault was invisible by construction and would appear exactly when the field starts
    being meaningful. Fathom's handoff (57f24fb) closed the ref half; this closes the fetch
    half and makes the two verbs share the implementation rather than the behaviour.

    The comparison takes the sha it is asked about, because the callers ask different
    questions and §5a's input follows the verb: `store commit` asks whether the HEAD it is
    about to record is covered; `store check` asks whether the PIN ALREADY RECORDED is
    covered (the recorded pin, not the member's current HEAD -- a member whose HEAD moved is
    `unpinned`, a status observation, and its pin may still be perfectly covered).
    """
    # THE WORKING ROOT, not the declared path: §5a asks about the member that is HERE, and a
    # root placed by name one directory over keeps its checkout at the name. The gitlink KEY
    # stays the declared path at every call site that writes one -- that key belongs to the
    # root snapshot, not to wherever the working copy happens to be.
    path = _native_member_working_root(root, member, claimed)
    upstream = member["upstream"]
    remote, separator, branch = upstream.partition("/")
    if not separator or not remote or not branch:
        raise NativeStoreRefusal(f"{member['name']} has invalid upstream {upstream!r}", 4)
    # A member that is not checked out (a plain clone before materialize) leaves its dir empty or absent, and git
    # walks up from an empty dir to the SUPERPROJECT: the fetch and the coverage read below would answer about the
    # root's origin and tell the author to push a pin its own upstream may already hold. Not here means not asked: 5.
    top = _store_git(path, "rev-parse", "--show-toplevel", check=False)
    if top.returncode or Path(top.stdout.strip()).resolve() != path.resolve():
        raise NativeStoreRefusal(
            f"{member['name']} is not checked out in this workspace ({path} is missing or empty), so its pin {sha} "
            f"cannot be checked; run gr2 store materialize, then check again", 5)
    if _store_git(path, "fetch", "--", remote, check=False).returncode:
        raise NativeStoreRefusal(f"{member['name']} cannot fetch {remote}", 5)
    answer = _coverage_of(path, sha, upstream)
    if answer == COVERAGE_LANDED:
        raise NativeStoreRefusal(
            f"{member['name']} pin {sha} landed on {upstream} under a different commit (squash or rebase); "
            f"re-pin to the tip of {upstream}, do not push it", 3)
    if answer != COVERAGE_REACHABLE:
        raise NativeStoreRefusal(_not_on_upstream(root, member["name"], path, sha, upstream), 3)


def _layer_for(root: Path, member: dict[str, str], path: Path, head: str) -> list[bytes]:
    """The layers that carry ``head``, a pin no remote holds: one bundle of the commits ``head`` has that the member's
    upstream lacks. The same pin and upstream give the same bundle bytes (measured on this git), which is what lets an
    unchanged member keep its field-commit."""
    from . import member_field_tree as mft

    upstream = member["upstream"]
    if upstream.startswith("-"):
        raise NativeStoreRefusal(f"{member['name']} upstream {upstream!r} is shaped like an option", 4)
    made = gitops.run(path, "bundle", "create", "-", "HEAD", "--not", upstream, binary=True)
    if made.returncode or not made.stdout.startswith(mft.BUNDLE_HEADERS):
        raise NativeStoreRefusal(
            f"full_mode_layer_failed: {member['name']} pin {head} is not on {upstream} and a layer cannot be made from "
            f"it: {made.stderr.decode(errors='replace').strip()[:160]}", 5)
    if len(made.stdout) > mft.MAX_LAYER_BYTES:
        # Refused here, at the write, so the store is never left holding a record its own check and push refuse.
        raise NativeStoreRefusal(
            f"full_mode_layer_too_large: {member['name']} pin {head} needs a layer of {len(made.stdout)} bytes, over the "
            f"{mft.MAX_LAYER_BYTES} a layer may carry; push those commits to {upstream} first", 3)
    return [made.stdout]


REVIEW_REF_ROOT = "refs/dev.synapt.grip/__reviews__/"
APPROVAL_REF_ROOT = "refs/dev.synapt.grip/__approvals__/v1/"


def _member_records(root: Path, member: dict[str, str]) -> list[str]:
    """The record trees the member's field-commit carries, each in the format
    its own reader already validates, so no new format is invented here:

    - a REVIEW bound in this root that names this member's path at this member's pin: the review commit's tree;
    - each APPROVAL link of a carried review (``__approvals__/v1/<review>`` in the root): the link's tree, which holds
      only ``approval.json``. Links chain by content digest (``prev``), not by commit id, so the trees alone keep the
      chain. An approval is about a review, so one whose review is not carried is not carried either;
    - the CHECK observations for the pin, from the member checkout's ``__checks__/v1``: a checks tree holding only the
      pin's ``<hh>/<rest>`` entry, the shape ``check_records`` reads. A check is about a head, so it needs no review.

    A commit cannot sit in a tree except as a gitlink, which no clone transfers, so every occurrence is a tree. Sorted,
    so the same records give the same field-commit and an unchanged member keeps its id."""
    from . import grip as grip_mod
    from . import check_records

    listed = _store_git(root, "for-each-ref", "--format=%(objectname)", REVIEW_REF_ROOT, check=False).stdout.split()
    trees: set[str] = set()
    for commit in listed:
        try:
            view = grip_mod.show_review_commit(root, commit)
        except (grip_mod.GripCorruptError, grip_mod.ReviewStoreAbsent):
            # a ref under the review root that does not name a bind (or names one it does not point at) is not a review
            # record; any other failure (no store, a git read that fails) is raised, never read as "no records"
            continue
        wanted = keys.member_path_key(member["path"])
        if not any(keys.member_path_key(m["path"]) == wanted and m["head"] == member["pin"] for m in view["members"]):
            continue
        trees.add(_store_git(root, "rev-parse", f"{commit}^{{tree}}").stdout.strip())
        approval_ref = f"{APPROVAL_REF_ROOT}{commit}"
        tip = _store_git(root, "rev-parse", "--verify", "-q", approval_ref, check=False).stdout.strip()
        if tip:
            for link in _store_git(root, "rev-list", "--first-parent", tip, f"^{commit}").stdout.split():
                trees.add(_store_git(root, "rev-parse", f"{link}^{{tree}}").stdout.strip())
    checkout = root / member["path"]
    if (checkout / ".git").exists():
        key = member["pin"][:2] + "/" + member["pin"][2:]
        found = _store_git(checkout, "rev-parse", "--verify", "-q", f"{check_records.CHECK_REF}:{key}",
                           check=False).stdout.strip()
        if found:
            # The blob lives in the member's objects; the field-commit is written in the root's, so copy it across.
            rows = _store_git(checkout, "cat-file", "blob", found).stdout
            blob = _store_git_input(root, rows, "hash-object", "-w", "--stdin")
            leaf = _store_git_input(root, f"100644 blob {blob}\t{member['pin'][2:]}\n", "mktree")
            fan = _store_git_input(root, f"040000 tree {leaf}\t{member['pin'][:2]}\n", "mktree")
            trees.add(fan)
    return sorted(trees)


#: The sparse-checkout pattern that keeps the field sidecar out of the work tree. Readers read it from the object store.
FIELDS_SPARSE_PATTERN = f"!/{FIELDS_DIR}/"


def _stage_field_sidecar(root: Path, member: dict[str, str], layers: list[bytes] | None = None) -> list[str]:
    """Stage a full-mode member's sidecar at `.grip/fields/<name>/`: the schema, the kind, the layer for the pin when no
    remote holds it (`layers/<pin>`), and the records about the pin (`records/<pin>/<n>/`). The pin itself is the
    gitlink and is not written here. Whatever the member's sidecar held for another pin is dropped. Returns the paths
    staged."""
    from . import member_field_tree as mft

    base = f"{FIELDS_DIR}/{member['name']}"
    prior: set[str] = set()
    if _store_git(root, "rev-parse", "--verify", "-q", "HEAD", check=False).returncode == 0:
        if _has_field_sidecar(root, "HEAD"):
            record = _field_record(root, member, "HEAD")
            prior = set(record["records"]) if record and record["pin"] == member["pin"] else set()
        else:
            link = _store_git(root, "ls-tree", "HEAD", "--", member["path"], check=False).stdout.split()
            prior = _prior_records(root, link[2] if len(link) >= 3 and link[0] == "160000" else None, member["pin"])
    # A clone holds neither the root's review refs nor the member's check ref, so the records found HERE can be fewer
    # than the ones the root already carries for this very pin. Those are kept: records about a pin are only added.
    records = sorted(set(_member_records(root, member)) | prior)
    # --sparse: the sidecar's entries are skip-worktree, and without it git rm matches none of them and says nothing
    _store_git(root, "rm", "-r", "-q", "--cached", "--sparse", "--ignore-unmatch", "--", base)
    entries = [("schema", mft.PACKAGE.encode()), ("kind", bytes([mft.KIND_REPO]))]
    if layers:
        entries.append((f"layers/{member['pin']}", layers[-1]))
    staged = []
    for name, payload in entries:
        blob = gitops.run(root, "hash-object", "-w", "--stdin", input=payload, binary=True).stdout.decode().strip()
        staged.append((f"{base}/{name}", "100644", blob))
    for number, tree in enumerate(records, 1):
        listed = _store_git(root, "ls-tree", "-r", "-z", tree).stdout.split("\0")
        for line in filter(None, listed):
            head, path = line.split("\t", 1)
            mode, _kind, oid = head.split()
            staged.append((f"{base}/records/{member['pin']}/{number:07d}/{path}", mode, oid))
    for path, mode, oid in staged:
        _store_git(root, "update-index", "--add", "--cacheinfo", f"{mode},{oid},{path}")
    return [path for path, _mode, _oid in staged]


def _keep_fields_sparse(root: Path, staged: list[str]) -> None:
    """Keep `.grip/fields/` out of the work tree. The pattern is ADDED to the sparse-checkout the root already has and
    never replaces it; a root with none gets `/*` (every path) plus the pattern. A cone-mode sparse-checkout already
    leaves `.grip/fields/` out unless its owner named `.grip`, and is left as it is. The paths just staged carry no
    skip-worktree bit yet (a fresh index entry), so they are given one. `git sparse-checkout disable` brings the files
    back to disk and changes no answer: every reader reads the object store."""
    enabled = _store_git(root, "config", "--bool", "core.sparseCheckout", check=False).stdout.strip() == "true"
    cone = _store_git(root, "config", "--bool", "core.sparseCheckoutCone", check=False).stdout.strip() == "true"
    if not (enabled and cone):
        _add_sparse_patterns(root, [FIELDS_SPARSE_PATTERN])
    if staged:
        _store_git(root, "update-index", "--skip-worktree", "--", *staged)


def _add_sparse_patterns(root: Path, patterns: list[str]) -> bool:
    """ADD non-cone ``patterns`` to the root's sparse-checkout, after the ones its owner set, never replacing them; a
    root with none gets `/*` (every path) first. True when the file changed. A cone-mode file is turned non-cone, which
    keeps its lines as they are."""
    enabled = _store_git(root, "config", "--bool", "core.sparseCheckout", check=False).stdout.strip() == "true"
    target = Path(_store_git(root, "rev-parse", "--git-path", "info/sparse-checkout").stdout.strip())
    target = target if target.is_absolute() else root / target
    lines = target.read_text(encoding="utf-8").splitlines() if enabled and target.exists() else ["/*"]
    added = [pattern for pattern in patterns if pattern not in lines]
    if added or not enabled:
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text("\n".join([*lines, *added]) + "\n", encoding="utf-8")
    _store_git(root, "config", "core.sparseCheckoutCone", "false")
    _store_git(root, "config", "core.sparseCheckout", "true")
    return bool(added) or not enabled


def _has_field_sidecar(root: Path, revision: str) -> bool:
    """True when the root at ``revision`` holds the field sidecar; a revision without it records fields the old way."""
    return _store_git(root, "cat-file", "-e", f"{revision}:{FIELDS_DIR}", check=False).returncode == 0


def _gitlink_disagreement(root: Path, member: dict, gitlink: str | None, full: bool) -> str:
    """The line for a member whose committed gitlink is not its grip.toml pin. In full mode with the sidecar, a
    gitlink that moved while grip.toml did not is a plain `git commit` at the root (gr2 writes both together), so the
    line names that state and the one command that records it; anything else keeps the plain disagreement."""
    if full and gitlink and member.get("pin") and _has_field_sidecar(root, "HEAD"):
        from . import review_field_tree as rft
        # the layer's presence in the tree, read locally: the blob itself is not needed, so a partial clone never fetches
        layer = _store_git(root, "rev-parse", "--verify", "-q", f"HEAD:{FIELDS_DIR}/{member['name']}/layers/{gitlink}",
                           check=False, env=rft._local()).returncode == 0
        return (f"{member['name']}: the root commit moved its gitlink to {gitlink[:7]} outside gr2 (a plain git commit), "
                f"so grip.toml still pins {member['pin'][:7]} and the sidecar has "
                f"{'a layer' if layer else 'no layer'} for {gitlink[:7]}; run {_store_advice(root, 'commit')} to record it")
    return f"{member['name']} gitlink {gitlink or '<missing>'} disagrees with pin {member['pin']}"


def _prior_records(root: Path, previous: str | None, pin: str) -> set[str]:
    """The records the root's current entry for a member carries, when that entry is a field-commit for ``pin``.
    Anything else (no entry, a compat gitlink to the member's own commit, which this root does not hold, a record for
    another pin) contributes nothing: those are not this pin's records."""
    from . import member_field_tree as mft

    if not previous:
        return set()
    if _store_git(root, "cat-file", "-t", previous, check=False).stdout.strip() != "commit":
        # A compat gitlink names the member's own commit, which no root holds, so absence is normal there. In a SHALLOW
        # clone it can be the field-commit itself that is missing, and committing would drop its records unseen.
        if _store_git(root, "rev-parse", "--is-shallow-repository", check=False).stdout.strip() == "true":
            raise NativeStoreRefusal(f"the record this clone last committed for pin {pin[:12]} is not in the clone; "
                                     f"a shallow clone does not carry it, so run `git fetch --unshallow`", 4)
        return set()
    tree = _store_git(root, "rev-parse", "--verify", "-q", f"{previous}^{{tree}}", check=False).stdout.strip()
    if not tree:
        return set()
    try:
        prior = mft.read(root, tree)
    except mft.MissingLocally as exc:
        # the entry IS a field-commit whose record a partial clone does not hold; carrying on would drop its records
        raise NativeStoreRefusal(f"the record this clone last committed for pin {pin[:12]} cannot be read: {exc}",
                                 4) from exc
    except mft.FieldTreeError:
        return set()   # not a field record (a compat gitlink's own commit tree)
    return set(prior["records"]) if prior["pin"] == pin else set()


_EMPTY_TREE = "4b825dc642cb6eb9a060e54bf8d69288fbee4904"


def _field_record(root: Path, member: dict[str, str], revision: str = "HEAD") -> dict | None:
    """The field record the root at ``revision`` holds for this member, or None when it holds no gitlink there.

    The record is a commit the grip commit carries as a PARENT, so a shallow clone does not have it: that is a named
    refusal with the remedy, never a raw git failure."""
    from . import legacy_field_commit
    from . import member_field_tree as mft

    link = _store_git(root, "ls-tree", revision, "--", member["path"], check=False).stdout.split()
    if len(link) < 3 or link[0] != "160000":
        return None
    if _has_field_sidecar(root, revision):
        return _sidecar_record(root, member, revision, link[2])
    try:
        return legacy_field_commit.read(root, link[2])
    except (legacy_field_commit.LegacyRecordError, mft.FieldTreeError, RuntimeError, subprocess.SubprocessError,
            OSError) as exc:
        # legacy_field_commit keeps the reader's own error as the cause, so the hint is read from that error.
        # The unshallow advice is for a record this clone does not hold (a git failure), not for one it holds and refuses,
        # nor for one a partial clone left out: that refusal already names the fetch that brings it in.
        cause = exc.__cause__ if isinstance(exc, legacy_field_commit.LegacyRecordError) and exc.__cause__ else exc
        shallow = str(cause).startswith("git ") and not isinstance(cause, mft.MissingLocally)
        hint = "; a shallow clone does not carry it, so run `git fetch --unshallow`" if shallow else ""
        raise NativeStoreRefusal(f"{member['name']} field record cannot be read: {exc}{hint}", 4) from exc


def _sidecar_git(root: Path, verb: str, obj: str, read) -> subprocess.CompletedProcess:
    """``read(env)``, a sidecar read run under the record readers' local environment, so a partial clone never
    fetches; when it fails for an object the clone does not hold, mft._local's own check raises mft.MissingLocally.
    Any other failure (the path is not in the tree) is returned for the caller to read as absent."""
    from . import member_field_tree as mft
    from . import review_field_tree as rft

    result = read(rft._local())
    if result.returncode:
        def failed():
            raise rft.ReviewRecordError(f"git {verb} failed")
        try:
            mft._local(root, verb, obj, failed)
        except mft._AbsentObject as exc:
            raise mft._field_error(exc) from None
        except rft.ReviewRecordError:
            pass
    return result


def _sidecar_record(root: Path, member: dict[str, str], revision: str, pin: str) -> dict:
    """The member's record from the sidecar at ``revision``: the pin is the gitlink, the url and ref are grip.toml's,
    the remote ref that covers the pin is derived from the upstream, and the layer and records are the ones keyed by
    the pin. Entries keyed by another commit are ignored. Every read is local: an object a partial clone does not
    hold is a refusal that names the fetch, never a lazy fetch."""
    from . import member_field_tree as mft

    try:
        return _sidecar_read(root, member, revision, pin)
    except mft.MissingLocally as exc:
        raise NativeStoreRefusal(f"{member['name']} field record cannot be read: {exc}", 4) from exc


def _sidecar_read(root: Path, member: dict[str, str], revision: str, pin: str) -> dict:
    from . import member_field_tree as mft

    base = f"{revision}:{FIELDS_DIR}/{member['name']}"
    schema = _sidecar_git(root, "cat-file blob", f"{base}/schema",
                          lambda env: _store_git(root, "cat-file", "blob", f"{base}/schema", check=False, env=env))
    if schema.returncode or schema.stdout != mft.PACKAGE:
        raise NativeStoreRefusal(f"{member['name']} has no {mft.PACKAGE} record under {FIELDS_DIR}/{member['name']}", 4)
    layers: list[bytes] = []
    layer = f"{base}/layers/{pin}"
    size = _sidecar_git(root, "cat-file -s", layer,
                        lambda env: _store_git(root, "cat-file", "-s", layer, check=False, env=env))
    if size.returncode == 0:
        if int(size.stdout) > mft.MAX_LAYER_BYTES:
            raise NativeStoreRefusal(f"{member['name']} layer is {size.stdout.strip()} bytes, over the "
                                     f"{mft.MAX_LAYER_BYTES} a layer may carry", 4)
        layers = [_sidecar_git(root, "cat-file blob", layer,
                               lambda env: gitops.run(root, "cat-file", "blob", layer, binary=True, env=env)).stdout]
        if not layers[0].startswith(mft.BUNDLE_HEADERS):
            raise NativeStoreRefusal(f"{member['name']} layer for {pin[:12]} is not a git bundle", 4)
    records_tree = f"{base}/records/{pin}"
    listed = _sidecar_git(root, "ls-tree", records_tree,
                          lambda env: _store_git(root, "ls-tree", "-z", records_tree, check=False, env=env)).stdout
    records = [oid for _mode, kind, oid, _name in gitops.ls_tree_rows(listed) if kind == "tree"]
    branch = member["upstream"].partition("/")[2]
    record = dict(schema=mft.PACKAGE, kind=mft.KIND_REPO, pin=pin, url="", ref=member.get("ref", ""),
                  covered_by="" if layers else f"refs/heads/{branch}", layers=layers, records=records,
                  ref_defaulted=False, covered_test=0 if layers else mft.COVER_REACHABLE)
    # the derived covered_by, ref and pin reach git fetch and checkout: the same read-time check the field-commit had
    try:
        mft._validate(root, record)
    except mft.FieldTreeError as exc:
        raise NativeStoreRefusal(f"{member['name']} field record cannot be read: {exc}", 4) from exc
    return record


def _recorded_pin(root: Path, member: dict[str, str], full: bool, revision: str = "HEAD") -> str | None:
    """The pin the root at ``revision`` records for this member: the record's pin in full mode, the gitlink otherwise."""
    if full:
        record = _field_record(root, member, revision)
        return record["pin"] if record else None
    tree = _store_git(root, "ls-tree", revision, "--", member["path"]).stdout.strip().split()
    return tree[2] if len(tree) >= 3 else None


def _full_member_record(root: Path, member: dict[str, str]) -> tuple[dict[str, str], str, list[bytes]]:
    """The member as the field-commit at HEAD records it (its pin and url), the remote ref that covers the pin, and
    the layers that carry it when no remote does."""
    record = _field_record(root, member)
    if record is None:
        raise NativeStoreRefusal(f"{member['name']} has no field-commit at {member['path']} in the root commit", 5)
    return {**member, "pin": record["pin"], "remote": record["url"] or member["remote"]}, record["covered_by"], record["layers"]


def _commit_with_carried(root: Path, message: str, carried: list[str]) -> None:
    """Make the root commit from the index with every member's field-commit as an extra parent, so a plain clone or
    pull carries each record. `git commit` cannot add parents, so this is `commit-tree` and a ref update."""
    tree = _store_git(root, "write-tree").stdout.strip()
    args = [*_commit_identity_args(root), "commit-tree", tree]
    head = _store_git(root, "rev-parse", "--verify", "HEAD", check=False)
    from . import member_field_tree as mft

    # No previous grip commit: hold the first-parent place with an empty root commit, or the first carried field-commit
    # becomes the first parent and `--first-parent` walks into a record.
    first = head.stdout.strip() if head.returncode == 0 else mft.root_commit(root)
    parents = [first] + list(dict.fromkeys(carried))
    for parent in parents:
        args += ["-p", parent]
    made = _store_git(root, *args, "-m", message).stdout.strip()
    _store_git(root, "update-ref", "-m", f"commit: {message}", "HEAD", made)


def _committed_pin(root: Path, member: dict) -> str | None:
    """The member's pin as the root commit records it (HEAD:grip.toml). grip.toml in the work tree is editable, so a pin
    line set back to an older sha is not the record; the working pin is used only when HEAD records none (a first
    commit, or the empty root commit of a full-mode workspace). The record is found by the member's PATH, not its name:
    a name is a label the working file can change, while the path is where the member's commits live. Compat: HEAD's
    gitlink at the path is the record, and the line is not read."""
    if _workspace_mode(_head_grip_toml(root)) != "full":
        return _member_pin(root, "HEAD", member) or member.get("pin")
    return _head_member_pin(root, str(member["path"])) or member.get("pin")


def _head_grip_toml(root: Path) -> dict:
    """HEAD:grip.toml parsed, or {} when HEAD holds none (no commit yet, or no grip.toml in it)."""
    try:
        return tomllib.loads(_store_git(root, "show", "HEAD:grip.toml").stdout)
    except (RuntimeError, tomllib.TOMLDecodeError):
        return {}


def _head_member_entry(document: dict, path: str, name: str | None = None) -> dict | None:
    """The committed entry (from HEAD:grip.toml, parsed) with a pin for the member at ``path``, matched by PATH because a
    name is a label the working file can change. With ``name``, a member no committed entry holds at ``path`` is then
    matched by its committed name, which no working edit can change."""
    members = document.get("members", [])
    entries = [m for m in members if isinstance(m, dict) and m.get("pin")] if isinstance(members, list) else []
    want = keys.member_path_key(path)
    found = next((m for m in entries if keys.member_path_key(m.get("path", "")) == want), None)
    if found is None and name:
        found = next((m for m in entries if m.get("name") == name), None)
    return found


def _head_member_pin(root: Path, path: str, name: str | None = None) -> str | None:
    """The pin HEAD:grip.toml records for the member at ``path`` (then by ``name``), or None when HEAD records none.
    `_committed_pin` and `recorded_member_pin` both read the committed entry through `_head_member_entry`."""
    entry = _head_member_entry(_head_grip_toml(root), path, name)
    return str(entry["pin"]) if entry else None


def _member_record(root: Path, path: str, committed: str | None, full: bool) -> tuple[str | None, str]:
    """The one reader of a member's record in the root commit, for the member whose committed entry is at ``path``:
    ``committed`` (HEAD:grip.toml's pin there) when it is a full lowercase commit; otherwise the root's committed
    gitlink at ``path``, read through the field record when ``full`` (the gitlink is then a field-commit, not the
    member's commit). Returns ``(pin, source)``, or ``(None, "")`` when the commit gives no pin."""
    if committed is not None and _FULL_SHA.match(committed):
        return committed, "committed grip.toml"
    link = _store_git(root, "ls-tree", "HEAD", "--", path, check=False).stdout.split()
    entry = link[2] if len(link) >= 3 and link[0] == "160000" else None
    if entry is not None and full and not _has_field_sidecar(root, "HEAD"):
        from . import member_field_tree as mft
        try:
            entry = mft.read(root, f"{entry}^{{tree}}")["pin"]
        except mft.MissingLocally as exc:
            # a partial clone left the record out: say so, rather than report that the commit gives no pin
            raise NativeStoreRefusal(f"the field record for {path} cannot be read: {exc}", 4) from exc
        except (mft.FieldTreeError, RuntimeError, subprocess.SubprocessError, OSError, KeyError):
            entry = None
    if isinstance(entry, str) and _FULL_SHA.match(entry):
        return entry, "gitlink"
    return None, ""


_FULL_SHA = re.compile(r"^[0-9a-f]{40}$")


def recorded_member_pin(root: Path, name: str, path: str | None = None) -> tuple[bool, str | None, str]:
    """The store's own record of one member's pin on a native root, for the verbs that read the workspace spec.

    Returns ``(listed, pin, source)``. ``listed`` is False when neither the working grip.toml (matched by path, then by
    name) nor the root commit's grip.toml (by path, then by name) lists the member, which includes a root that has never
    committed a grip.toml, and the caller keeps its own value. A deleted working grip.toml does not make a root
    non-native: the root commit's record still answers. A listed member's pin is the one the root COMMIT records,
    read by `_member_record` whichever file listed it: HEAD:grip.toml's pin for the member's path when it is a full
    lowercase commit; otherwise the root's committed gitlink at that path, read through the field record in a
    full-mode store, where the entry is a field-commit and not the member's commit. The working grip.toml's pin is
    used only when HEAD records none (a store not committed yet): the working file is editable, so a pin set back to
    an older commit there is not the record. ``pin`` is None when nothing gives one. The spec is never consulted
    here: its copy goes stale at the first advance.

    What still comes from the WORKING grip.toml, and nothing else does: (1) which entry lists the member (by path,
    then by name), and so the path at which the committed record is read; (2) the member's pin, only when HEAD records
    none (before the first store commit); (3) the store mode, only when HEAD holds no grip.toml. The committed pin,
    the gitlink and, whenever HEAD has a grip.toml, the store mode that says how to read that gitlink are HEAD's."""
    grip_toml = root / "grip.toml"
    if not grip_toml.is_file():
        # The working file is gone, but a root whose commit holds grip.toml is still native by its record.
        return _committed_record(root, str(path or name), name)
    try:
        document = tomllib.loads(grip_toml.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, tomllib.TOMLDecodeError):
        return False, None, ""
    members = [m for m in document.get("members", []) if isinstance(m, dict)] if isinstance(
        document.get("members"), list) else []
    member = None
    if path:
        want = keys.member_path_key(path)
        member = next((m for m in members if keys.member_path_key(m.get("path", "")) == want), None)
    if member is None:
        member = next((m for m in members if m.get("name") == name), None)
    if member is None:
        # Dropped from the working file but still in the root commit: the working file is editable, so the commit's
        # pin is still the record.
        return _committed_record(root, str(path or name), name)
    member_path = keys.member_path_key(member.get("path") or path or name)
    head = _head_grip_toml(root)
    entry = _head_member_entry(head, member_path)
    committed = str(entry["pin"]) if entry else None
    # The gitlink read below is HEAD's, so the mode that says what it is (member commit or field-commit) is HEAD's
    # too; the working file's mode is used only when HEAD holds no grip.toml (no store commit yet).
    recorded, source = _member_record(root, member_path, committed, _workspace_mode(head or document) == "full")
    if recorded is not None:
        return True, recorded, source
    pin = member.get("pin")
    if committed is None and isinstance(pin, str) and _FULL_SHA.match(pin):
        return True, pin, "grip.toml, not committed yet"
    return True, None, ""


def _committed_record(root: Path, path: str, name: str) -> tuple[bool, str | None, str]:
    """``recorded_member_pin``'s answer from the root commit alone, for a member the working grip.toml does not list
    (or when that file is gone). The committed entry is found by ``path``, then by ``name``; its record is read by
    `_member_record` at the ENTRY's path (a name match can sit at another path than the caller's) and in the committed
    store mode, since the working file that would name the mode is gone or no longer speaks for this member. No
    committed entry: not listed."""
    document = _head_grip_toml(root)
    entry = _head_member_entry(document, path, name)
    if entry is None:
        return False, None, ""
    entry_path = keys.member_path_key(entry.get("path") or path)
    recorded, source = _member_record(root, entry_path, str(entry["pin"]), _workspace_mode(document) == "full")
    return True, recorded, source


def _refuse_pin_rewind(
    member: dict, path: Path, head: str, recorded_ref: str | None = None, allow: str = "pass --allow-rewind",
    root: Path | None = None,
) -> None:
    """Refuse (3) a pin that would move BACKWARDS: HEAD is behind the recorded pin, or lacks it entirely.

    Found in review: a stale checkout's HEAD was recorded over a newer pin, rc 0, and the push undid another
    workspace's recorded merge. A checkout ahead of its pin, or on the pin, is not this; one that diverged
    from it is left to the coverage check. A missing pin in a full clone means HEAD cannot descend from it; in a
    shallow clone it may, so there the refusal says it cannot tell and names `git fetch --unshallow`.
    `allow` is how the caller records the older pin anyway: the flag for the verb, the verb for a hook.
    """
    recorded = member.get("pin")
    if not recorded or recorded == head:
        return
    name = member["name"]
    hint = f"run `{_store_advice(root, 'materialize')}` to bring the checkout to the pin, or {allow} to record it anyway"
    if _store_git(path, "cat-file", "-e", f"{recorded}^{{commit}}", check=False).returncode:
        shallow = _store_git(path, "rev-parse", "--is-shallow-repository", check=False).stdout.strip() == "true"
        if shallow:
            # A shallow checkout can descend from a pin older than its depth and still lack it, so a missing pin
            # says nothing about direction there; materialize would be the wrong advice for a checkout ahead.
            raise PinRewindRefusal(
                f"{name}: cannot tell whether HEAD {head[:12]} is behind the recorded pin {recorded[:12]}: this "
                f"checkout is shallow and does not reach it; run `git fetch --unshallow` in {next_steps._shown(member['path'])} and "
                f"commit again, or {allow} to record HEAD anyway",
                3,
            )
        raise PinRewindRefusal(
            f"{name}: the recorded pin {recorded[:12]} is not in this checkout (HEAD {head[:12]}), so recording "
            f"HEAD could undo it; {hint}",
            3,
        )
    behind = gitops.ancestry_proc(path, head, recorded)
    if behind.returncode == 0:
        raise PinRewindRefusal(
            f"{name}: HEAD {head[:12]} is behind the recorded pin {recorded[:12]}; recording it would undo "
            f"commits already in the store; {hint}",
            3,
        )
    if behind.returncode != 1:
        raise RuntimeError(f"cannot compare {name}'s HEAD with its recorded pin: {_git_detail(behind)}")
    if recorded_ref and member.get("ref") != recorded_ref:
        # A member switched to another branch is adopted when that branch's upstream covers HEAD, but the record
        # then forgets the old pin: if HEAD does not contain it, its commits leave the record with exit 0.
        contains = gitops.ancestry_proc(path, recorded, head)
        if contains.returncode == 1:
            raise PinRewindRefusal(
                f"{name}: HEAD {head[:12]} on {member.get('ref')} does not contain the recorded pin {recorded[:12]} "
                f"(on {recorded_ref}); recording the switch would drop that pin's commits from the store; merge or "
                f"rebase onto the pin first, or {allow} to record the switch anyway",
                3,
            )
        if contains.returncode != 0:
            raise RuntimeError(f"cannot compare {name}'s HEAD with its recorded pin: {_git_detail(contains)}")


# SECTION 9 (S1): HEAD is the shadow. Every commit the verb makes gets a second name in the store's own namespace,
# `refs/dev.synapt.grip/__branches__/<branch>/SHADOW`, set to the SAME commit: one commit, two names. A commit on the
# branch that the shadow does not name was not made through the verb (a hand commit), which is what the fence reads.
# The name: a plural keyword names the collection, the bare name under it the one, a moving head ends in SHADOW, and
# no version, under gr2's own store root.
SHADOW_REF_ROOT = f"{GRIP_REF_ROOT}__branches__/"


def _shadow_ref_for(branch: str) -> str:
    return f"{SHADOW_REF_ROOT}{branch}/SHADOW"


def _shadow_ref(root: Path) -> str:
    return _shadow_ref_for(_store_git(root, "symbolic-ref", "--short", "HEAD").stdout.strip())


def _name_shadow(root: Path, was: str) -> None:
    """Point the branch's shadow at the commit the verb just made, compare-and-swap against the value read before the
    commit (`was`, empty when the shadow did not exist), so a second writer is refused rather than overwritten."""
    head = _store_git(root, "rev-parse", "HEAD").stdout.strip()
    _store_git(root, "update-ref", "-m", "store commit: shadow", _shadow_ref(root), head, was or "0" * len(head))


def _shadow_value(root: Path) -> str:
    """The commit the branch's shadow names, empty when the branch has none yet (or HEAD names no branch)."""
    branch = _store_git(root, "symbolic-ref", "--short", "-q", "HEAD", check=False).stdout.strip()
    if not branch:
        return ""
    return _store_git(root, "rev-parse", "--verify", "-q", _shadow_ref_for(branch), check=False).stdout.strip()


def _recorded_pins(text: str, root: Path | None = None) -> dict[str, str]:
    """The pins a grip.toml TEXT records, {name: pin}. A member with no pin line was edited by hand (the verb always
    writes one): it is refused by name here, the one reader the hook and `store push` share, not raised as a KeyError."""
    members = tomllib.loads(text).get("members", [])
    unpinned = sorted(str(member.get("name", "?")) for member in members if "pin" not in member)
    if unpinned:
        raise NativeStoreRefusal(
            f"pin line removed by hand, not recorded by the verb: {', '.join(unpinned)}; record pins through "
            f"`{_store_advice(root, 'commit')}`", 4)
    return {str(member["name"]): str(member["pin"]) for member in members}


def _gitlink_may_be_pin(mode: str) -> bool:
    """THE MODE SPLIT, in one place (a design decision): may a commit's own gitlink count as the pin it
    records? Compat: yes, the gitlink IS the pin, so a pin the hook folded to it is recorded. Full: no, the gitlink is
    the member's field commit and only the verb records a pin. If full mode's gitlink becomes the member's real commit
    (an open design question), this returns True for both and the split is gone."""
    return mode != "full"


def _gitlinks_at(root: Path, revision: str, pins: dict[str, str]) -> dict[str, str]:
    """{name: the gitlink `revision`'s tree holds at the member's path} for the members its grip.toml records."""
    text = _store_git(root, "show", f"{revision}:grip.toml").stdout
    links: dict[str, str] = {}
    for member in tomllib.loads(text).get("members", []):
        if str(member["name"]) in pins:
            entry = _store_git(root, "ls-tree", revision, "--", str(member["path"])).stdout.split()
            links[str(member["name"])] = entry[2] if len(entry) >= 3 and entry[0] == "160000" else ""
    return links


def _refuse_unrecorded_pins(root: Path, pins: dict[str, str], base: str, mode: str,
                            gitlinks: dict[str, str] | None) -> None:
    """THE FENCE (section 9), the one check the pre-commit hook and `store push` both call. `pins` are the
    pins a commit RECORDS (its grip.toml); a pin that differs from the one `base` records (the shadow at the push,
    HEAD at the hook) was edited by hand, so it is refused by the member's name. A commit whose pins equal the base's
    carries nothing unresolved (a hand README commit), and passes.

    `gitlinks` are the commit's OWN gitlinks (the push passes HEAD's; the hook passes None, because a commit's
    gitlinks are not settled until the compat fold has run). Where `_gitlink_may_be_pin(mode)` (compat), a moved pin
    equal to the commit's own gitlink is RECORDED (the hook's fold), and a pin that differs from it is refused naming
    both (a hand bump past the hook, a stale fold). Otherwise the gitlink is never compared: in full mode it is the
    member's field commit, not its pin (#1233 v3 failed 47 full-mode rows on that)."""
    shown = _store_git(root, "show", f"{base}:grip.toml", check=False)
    recorded = _recorded_pins(shown.stdout, root) if not shown.returncode else {}
    dropped = sorted(name for name in recorded if name not in pins)
    if dropped:
        raise NativeStoreRefusal(
            f"member dropped by hand, not recorded by the verb: {', '.join(dropped)}; record pins through "
            f"`{_store_advice(root, 'commit')}`", 4)
    if gitlinks is not None and _gitlink_may_be_pin(mode):
        stale = [f"{name} (gitlink {gitlinks.get(name, '')[:12] or 'none'}, pin {pin[:12]})"
                 for name, pin in sorted(pins.items()) if gitlinks.get(name) != pin]
        if stale:
            raise NativeStoreRefusal(
                f"gitlink is not the pin grip.toml records: {', '.join(stale)}; commit with the hook on so it folds "
                f"the pin, or record pins through `{_store_advice(root, 'commit')}`", 4)
        return
    shown = _store_git(root, "show", f"{base}:grip.toml", check=False)
    if shown.returncode:
        return  # the base records no grip.toml: there is nothing to compare against
    recorded = _recorded_pins(shown.stdout, root)
    moved = [f"{name} ({recorded.get(name, 'none')[:12]} -> {pin[:12]})" for name, pin in sorted(pins.items())
             if recorded.get(name) != pin]
    if moved:
        raise NativeStoreRefusal(
            f"pin edited by hand, not recorded by the verb: {', '.join(moved)}; record pins through "
            f"`{_store_advice(root, 'commit')}`", 4)


@_refuses_moved_workspace
def _native_store_commit(
    root: Path, message: str, layered: list[str] | None = None, allow_rewind: bool = False,
    notes: list[str] | None = None, judged_elsewhere: list[str] | None = None,
) -> bool:
    """Record the pins; True when a root commit was made, False when there was nothing to record.

    `layered`, when given, receives the name of each member whose pin is on no remote and is therefore carried as a
    layer in the record a commit made: STATE, not this commit's delta. A layer an earlier commit wrote and this one
    keeps is named again, because the operator's question is "is my work recorded?" (the verb must say so, or an
    operator reads it as origin-only).

    `notes`, when given, receives the lines of `_public_work_note` once the commit is made: they are about this
    commit's NEW layers only, and the commit is the same with or without them.
    """
    _refuse_beta(root)
    full = _workspace_mode(_grip_document(root)) == "full"
    members = _native_members(root)
    _refuse_symlinked_members(root, members)
    changed: list[dict[str, str]] = []
    layers_by_member: dict[str, list[bytes]] = {}
    for member in members:
        if _url_has_credentials(member["remote"]):
            raise _credential_refusal(member["name"])
        # PER MEMBER, and `exclude=member` is load-bearing: a member's OWN name coordinate must not
        # be in its own claim set, or the fallback would refuse the directory it exists to find.
        claimed = _claimed_member_paths(root, members, exclude=member)
        path = _native_member_working_root(root, member, claimed)
        # A member path that is not a checkout cannot be measured at all. Named here rather
        # than left to the residual RuntimeError backstop: the backstop's code (5) is right
        # but its message is git's, and a refusal a reader meets first should say what to run.
        top = _store_git(path, "rev-parse", "--show-toplevel", check=False)
        if top.returncode or Path(top.stdout.strip()).resolve() != path.resolve():
            raise NativeStoreRefusal(
                f"{member['name']} path {member['path']} is not a checkout; materialize it first",
                5,
            )
        # Section 5's commit row refuses a dirty member at exit 3, and it is checked BEFORE
        # coverage so the refusal names the thing the author has to fix first. Before this,
        # no verb in the group refused a dirty member, though the row names it.
        # Untracked files do not count: the record is the member's HEAD, and an untracked file
        # cannot be in it either way. Counting them refused a desk whose only changes were
        # scratch files, with advice (stash) that does not stash them.
        if _store_git(path, "status", "--porcelain", "--untracked-files=no").stdout.strip():
            raise NativeStoreRefusal(
                f"{member['name']} is dirty; commit or stash changes first", 3
            )
        head = _store_git(path, "rev-parse", "HEAD").stdout.strip()
        # The one rule the store's pre-commit hook shares: adopt a moved branch whose upstream covers the pin, and
        # refuse a pin that would move backwards (unless --allow-rewind).
        try:
            member = _resolve_member_pin(root, member, path, head, claimed, allow=None if allow_rewind else "pass --allow-rewind")
        except NativeStoreRefusal as exc:
            if not full or exc.code != 3 or isinstance(exc, PinRewindRefusal):
                raise exc from None
            # Full mode holds a pin no remote has in a LAYER: a bundle of the commits the member's upstream lacks,
            # stored in the record, so the pin can be rebuilt from the record plus the member's url.
            layers_by_member[member["name"]] = _layer_for(root, member, path, head)
        changed.append({**member, "pin": head})
    has_declaration = _regenerate_workspace_gitignore(root)
    if has_declaration:
        from .gitinclude import path_is_included
        declaration = (root / ".gitinclude").read_text(encoding="utf-8")
        # Ignore rules do not constrain already staged files or cacheinfo writes.
        # Refuse excluded index entries without clearing the author's index.
        indexed = _store_git(root, "ls-files", "-z").stdout.split("\0")
        head = _store_git(root, "rev-parse", "--verify", "HEAD", check=False)
        committed = set(_store_git(root, "ls-tree", "-r", "--name-only", "-z", "HEAD").stdout.split("\0")) if head.returncode == 0 else set()
        for path in dict.fromkeys(["grip.toml", *[m["path"] for m in changed], *filter(None, indexed)]):
            if path in ENGINE_WRITTEN_FILES or path.startswith(f"{FIELDS_DIR}/"):
                continue   # written by this verb from grip.toml; the declaration cannot omit or ignore it
            if not path_is_included(declaration, path):
                raise NativeStoreRefusal(f"{path} is not included by .gitinclude; update the declaration before store commit", 4)
            ignored = _store_git(root, "check-ignore", "--no-index", "--", path, check=False)
            if ignored.returncode == 0 and path not in committed:
                raise NativeStoreRefusal(f"{path} is ignored by Git; resolve its ignore rule before store commit", 4)
            if ignored.returncode not in (0, 1):
                raise NativeStoreRefusal(f"cannot measure .gitinclude coverage for {path}: {_git_detail(ignored)}", 5)
    else:
        # With no declaration nothing judged the index, so a path the author staged by hand rode into the record.
        # Judge the staged diff against HEAD: a file the root already tracks unchanged is not in it, so an adopted
        # root's own files need no special case. The set is what the steps below write. --no-renames: a rename is
        # otherwise named by its destination alone, so a root file moved under an allowed path hid its deletion.
        written = {"grip.toml", ".gitinclude", *ENGINE_WRITTEN_FILES, *(m["path"] for m in changed)}
        staged_paths = _store_git(root, "diff", "--cached", "--no-renames", "--name-only", "-z").stdout.split("\0")
        stray = [p for p in staged_paths if p and p not in written and not p.startswith(f"{FIELDS_DIR}/")]
        if stray:
            raise NativeStoreRefusal(
                f"{stray[0]} is staged but store commit does not record it ({len(stray)} such path(s)); "
                "unstage it before store commit",
                4,
            )
    _write_native_members(root, changed)
    _store_git(root, "add", "grip.toml")
    if not full and not has_foreign_gitmodules(root):   # full mode never projects a .gitmodules
        # from the members AS RECORDED: a member whose moved branch was adopted declares that branch, as its
        # grip.toml entry does, or the record would say feat/x in one file and dev in the other
        (root / ".gitmodules").write_text(render_gitmodules(changed), encoding="utf-8")
        _store_git(root, "add", "-f", ".gitmodules")   # -f: the generated .gitignore ignores everything not declared
    if has_declaration:
        _store_git(root, "add", ".gitinclude")
    sidecar: list[str] = []   # the field sidecar paths staged (full mode)
    for member in changed:
        if full:
            sidecar += _stage_field_sidecar(root, member, layers_by_member.get(member["name"], []))
        _store_git(root, "update-index", "--add", "--cacheinfo", f"160000,{member['pin']},{member['path']}")
    if full and not has_foreign_gitmodules(root) and (
            (root / ".gitmodules").exists() or _store_git(root, "ls-files", "--", ".gitmodules").stdout):
        # A compat store that flips to full carries the .gitmodules gr2 wrote; a recursive clone would try to init
        # submodules at field-commit ids. gr2's own file is dropped; an adopted superproject's is left alone. After
        # the loop above, which can still refuse: a commit that is not made takes nothing away.
        _store_git(root, "rm", "-q", "-f", "--cached", "--ignore-unmatch", ".gitmodules")
        (root / ".gitmodules").unlink(missing_ok=True)
        typer.echo(FULL_DROPS_GITMODULES, err=True)
    if full:
        _keep_fields_sparse(root, sidecar)
    if full and changed:
        _keep_member_paths_owned(root, changed)
    # Registered here, once every member's gitlink is in the index (init matches its paths against the index), and
    # before the no-op return, so a commit with nothing new still registers a store made before this rule.
    if not full and not has_foreign_gitmodules(root):
        _register_submodules(root, [m["path"] for m in members])
    # NOTHING STAGED IS A NO-OP, NOT A FAILURE. When every pin already equals the
    # gitlink the root last committed, `git commit` exits 1 with "nothing to commit" on STDOUT
    # and an empty stderr, which `_store_git` renders as the bare "git command failed" and the
    # handler maps to exit 5. `diff --cached --quiet` is the question that distinguishes the
    # two: 0 means nothing staged, 1 means something is, anything else is a real git failure.
    staged = _store_git(root, "diff", "--cached", "--quiet", check=False)
    if staged.returncode == 0:
        return False
    if staged.returncode != 1:
        raise RuntimeError(staged.stderr.strip() or "git diff --cached failed")
    if layered is not None:
        layered.extend(m["name"] for m in changed if m["name"] in layers_by_member)
    # A NEW layer is one whose blob HEAD does not hold at its path: a layer an earlier commit wrote and this one keeps
    # was judged when it was written, so the note below speaks only of what this commit adds.
    new_layers = {}
    for m in changed:
        if m["name"] in layers_by_member:
            path = f"{FIELDS_DIR}/{m['name']}/layers/{m['pin']}"
            staged_blob = _store_git(root, "rev-parse", f":{path}").stdout.strip()
            if _store_git(root, "rev-parse", "--verify", "-q", f"HEAD:{path}", check=False).stdout.strip() != staged_blob:
                new_layers[m["name"]] = path
    # `--no-verify`: this verb has just run the same checks the pre-commit hook runs (coverage and the
    # pin write above), so the hook would repeat a network fetch per member for no new answer.
    # A detached root (`store checkout <rev>` leaves one) names no branch, so it has no shadow to read or move: the
    # commit is made and both shadow steps are skipped.
    branch = _store_git(root, "symbolic-ref", "--short", "-q", "HEAD", check=False).stdout.strip()
    shadow_was = (_store_git(root, "rev-parse", "--verify", "-q", _shadow_ref_for(branch), check=False).stdout.strip()
                  if branch else "")
    _store_git(root, *_commit_identity_args(root), "commit", "--no-verify", "-m", message)
    if branch:
        _name_shadow(root, shadow_was)
    if notes is not None and new_layers:
        carried = [m for m in changed if m["name"] in layers_by_member]
        notes.extend(_public_work_note(root, new_layers, carried, members,
                                       None if judged_elsewhere is None else set(judged_elsewhere)))
    return True


def _public_work_note(root: Path, new_layers: dict[str, str], carried: list[dict[str, str]],
                      members: list[dict[str, str]], judged_elsewhere: set[str] | None) -> list[str]:
    """The lines store commit prints (stderr, after the commit) when the commit it just made added a member's unpushed
    work (a layer) that a remote of the workspace would receive undeclared: judged by the push's own rule
    (`store_visibility.undeclared_work`), for every remote and every push URL. The commit is never refused for it
    (the design: no default-path step for security). `judged_elsewhere` holds addresses a caller judges itself (store
    push --snapshot refuses at its own target), so the same fault is not told twice; given, the commit is on its way to
    origin, so taking it back is not offered."""
    from .read_review import _redact

    could_not = ["note: this commit carries a member's unpushed work, and whether a remote of this workspace reads "
                 "public could not be checked"]
    listed = _store_git(root, "remote", check=False)
    if listed.returncode:
        return could_not
    flagged: list[tuple[str, str]] = []
    try:
        for remote in listed.stdout.split():
            urls = _store_git(root, "remote", "get-url", "--push", "--all", remote, check=False)
            if urls.returncode:
                return could_not
            for url in urls.stdout.splitlines():
                if url in (judged_elsewhere or ()):
                    continue
                undeclared = store_visibility.undeclared_work(root, ["HEAD"], url, "HEAD")
                if any(path in undeclared for path in new_layers.values()):
                    flagged.append((remote, url))
        taken_back = (_commits_to_take_back(root, [url for _remote, url in flagged])
                      if flagged and judged_elsewhere is None else None)
    except (RuntimeError, grip_mod.GripCorruptError):
        return could_not
    if not flagged:
        return []
    who = " and ".join(new_layers)
    where = ", ".join(f"{remote} ({_redact(url)})" for remote, url in flagged)
    store_push = any(remote == "origin" for remote, _url in flagged)
    lines = [f"note: {who}'s unpushed work now lies in this workspace's history, and the remote {where} reads "
             f"public: no declaration in grip.toml names it. A plain git push would send that work there"
             + (", and gr2 store push will refuse it." if store_push else ".")]
    addresses = {store_visibility.identity(url): url for _remote, url in flagged}
    store_table = _grip_document(root).get("store")
    if len(addresses) > 1:
        lines.append("A declaration names one address, and more than one of these reads public, so declaring cannot "
                     "cover them all.")
    elif isinstance(store_table, dict) and "origin" in store_table:
        lines.append(f"grip.toml already declares {_redact(str(store_table['origin']))}; a declaration names one "
                     f"address, so this one cannot be declared beside it.")
    else:
        url = next(iter(addresses.values()))
        plain = _without_userinfo(url)
        if store_visibility.identity(plain) != store_visibility.identity(url):
            lines.append("This address carries a credential, and a declaration would write it into grip.toml, which "
                         "this workspace commits; take the credential out of the remote's address first.")
        else:
            lines.append(f"If everyone who can read {plain} may read {who}, declare it in grip.toml (gr2 does not "
                         f"check the host; the lines are your claim):")
            if not isinstance(store_table, dict):
                lines.append("  [store]")
            lines += ['  visibility = "private"', f'  origin = "{plain}"']
    pushes = [_member_push_advice(root, member, members) for member in carried]
    pushed = " and ".join(m["name"] for m in carried)
    if judged_elsewhere is not None:
        lines.append(f"If not, keep this branch away from {', '.join(dict.fromkeys(r for r, _u in flagged))}: store push "
                     f"--snapshot sends this commit on to origin, so taking it back is not offered here.")
    elif taken_back:
        what = "this commit is" if taken_back == 1 else f"these {taken_back} commits are"
        lines.append(f"If not, while {what} pushed nowhere: take {'it' if taken_back == 1 else 'them'} back and keep "
                     f"the files (git -C {shlex.quote(str(root))} reset --soft {shlex.quote(f'HEAD~{taken_back}')}); "
                     f"push {pushed} ({'; '.join(pushes)}); then commit again.")
    else:
        lines.append("If not, this commit stays unpushable by gr2 until the workspace is declared.")
    lines.append(f"To keep such work out of the next commit, push {pushed} before you commit.")
    return lines


def _without_userinfo(url: str) -> str:
    scheme, sep, rest = url.partition("://")
    authority, slash, path = rest.partition("/")
    return f"{scheme}{sep}{authority.rpartition('@')[2]}{slash}{path}" if sep and "@" in authority else url


def _member_push_advice(root: Path, member: dict[str, str], members: list[dict[str, str]]) -> str:
    """How to push a member to the upstream its record names, which is what the next store commit checks: the remote
    and branch spelled out, so no git upstream or same-name branch is needed. A record that names no remote and
    branch gets words, not a command."""
    remote, separator, branch = member["upstream"].partition("/")
    if not separator or not remote or not branch:
        return f"{member['name']}'s record names no remote and branch to push to"
    path = _native_member_working_root(root, member, _claimed_member_paths(root, members, exclude=member))
    return f"git -C {shlex.quote(str(path))} push {shlex.quote(remote)} HEAD:{shlex.quote(branch)}"


def _commits_to_take_back(root: Path, addresses: list[str]) -> int | None:
    """How many commits, counted back from HEAD along single-parent commits, must be taken back so that what is left
    holds no undeclared work for any of `addresses`; None when no such commit is reached (a merge or the first
    commit is met first), in which case there is no way on short of a declaration."""
    # The judge is asked once per step it makes, not once per commit: each asking reads the whole history below, so
    # asking at every commit of a long row of layered commits grew with the square of the row.
    revision = "HEAD"
    while True:
        held = {p for url in addresses for p in store_visibility.undeclared_work(root, [revision], url, "HEAD")}
        if not held:
            return int(_store_git(root, "rev-list", "--count", f"{revision}..HEAD").stdout)
        # the oldest commit that wrote any of them, in one walk over their folders: the judge holds every layer of a
        # member or none, so the folder says what the list of files says, and the command line stays one path per
        # member. Literal: read as a pattern, the folder a[b]/layers names a path ab/layers too. A field-commit's
        # (<commit>:<entry>) names no path: the commit it names is itself one that wrote. Below the oldest a member a
        # record names only above it can be held again: ask again.
        folders = sorted({p.rpartition("/")[0] for p in held if p.startswith(f"{FIELDS_DIR}/")})
        fields = sorted({p.partition(":")[0] for p in held if not p.startswith(f"{FIELDS_DIR}/")})
        wrote = _store_git(root, "--literal-pathspecs", "log", "--full-history", "--format=%H", revision, "--",
                           *folders).stdout.split()[-1:] if folders else []
        if fields:
            # on one line the oldest is the common ancestor of them all; off one line a merge joins them, and the check
            # below meets it
            wrote = _store_git(root, "merge-base", "--octopus", *wrote, *fields, check=False).stdout.split()
        if not wrote:
            return None
        below = _store_git(root, "rev-parse", "--verify", "-q", f"{wrote[-1]}^", check=False).stdout.strip()
        if not below or _store_git(root, "rev-list", "--min-parents=2", "-n", "1", f"{below}..HEAD").stdout.strip():
            return None
        revision = below


@_refuses_moved_workspace
def _native_store_check(root: Path, coverage: bool = True) -> list[dict[str, str]]:
    """Verify the committed root pins against each live member upstream. `coverage=False` (push --recurse=none) still
    compares every gitlink with its pin, and names each member whose coverage it did not ask as `unchecked`."""
    _refuse_beta(root)
    issues = validate_grip_toml(root)
    if issues:
        raise NativeStoreRefusal(f"grip.toml schema invalid: {issues[0].message}", 4)
    _require_root_commit(root)
    full = _workspace_mode(_grip_document(root)) == "full"
    members = _native_members(root)
    _refuse_undeclared_gitlinks(root, members)
    checked: list[dict[str, str]] = []
    for member in members:
        claimed = _claimed_member_paths(root, members, exclude=member)
        # ORDER MATTERS AND THE DESIGN STATES IT: §5's check row reads "schema valid, gitlink
        # equals pin for every member, every pin covered against LIVE upstream", so the
        # consistency comparison runs BEFORE coverage. The other order changes which refusal
        # a malformed root meets first: with coverage first, break_07's hand-edited pin (all
        # zeros) fails as UNCOVERED (3) before the verb ever compares it to the gitlink, and
        # the row that exists to pin "every verb that reads the pin exits 4 and names BOTH
        # values" goes red -- measured 2026-09-28 when this helper was introduced.
        gitlink = _recorded_pin(root, member, full) or ""
        if gitlink != member.get("line", member["pin"]):  # check reports the line against the gitlink
            raise NativeStoreRefusal(_gitlink_disagreement(root, {**member, "pin": member.get("line", member["pin"])}, gitlink or None, full), 4)
        # §5a's input is the RECORDED PIN, not the member's current HEAD: this verb asks
        # whether the pin the root publishes is still covered, and a member whose HEAD has
        # moved is `unpinned` (a status observation) whose recorded pin may be fine.
        if not coverage:
            checked.append({"name": member["name"], "pin": member["pin"], "upstream": member["upstream"], "state": "unchecked"})
            continue
        record = _field_record(root, member) if full else None
        if record and record["layers"]:
            # A layered pin is on no remote by design; it is covered when the record's layers carry it.
            _layer_carries(root, member, record["layers"])
            checked.append({"name": member["name"], "pin": member["pin"], "upstream": member["upstream"], "state": "layer"})
            continue
        _member_coverage(root, member, member["pin"], claimed)
        checked.append({"name": member["name"], "pin": member["pin"], "upstream": member["upstream"], "state": "upstream"})
    return checked


def _refuse_undeclared_gitlinks(root: Path, members: list[dict[str, str]]) -> None:
    """Refuse a root index holding a gitlink at a path no member of grip.toml declares.

    A nested repository staged at the root (`git add -f`, or a root without the generated
    .gitignore) is a gitlink the next commit would publish as a pin nobody declared, and the
    member loop below never looks at it. The check is local and runs before any upstream is
    asked, so it answers offline too. The advice carries -f because plain `git rm --cached` refuses a
    freshly staged gitlink ("staged content different from both the file and the HEAD"); with
    --cached it touches only the index, and the nested repository stays on disk."""
    lines = _undeclared_gitlink_lines(root, members)
    if lines:
        raise NativeStoreRefusal("\n".join(lines), 3)


def _undeclared_gitlink_lines(root: Path, members: list[dict[str, str]]) -> list[str]:
    """One refusal line per root-index gitlink that no member declares; `check` raises them, `status` prints them."""
    declared = {keys.member_path_key(member["path"]) for member in members}   # the index spells `./a` and `a/` as `a`
    stray = sorted(path for path in store_hooks._index_gitlinks(root, None) if path not in declared)
    return [f"undeclared gitlink {path!r} in the root index: grip.toml has no member at that path; "
            f"declare it as a member, or remove it from the index with `git rm --cached -f -- {shlex.quote(path)}`"
            for path in stray]


def _layers_carry_pin(root: Path, member: dict[str, str]) -> bool:
    """True when the member's record at HEAD carries its pin in layers: `check`'s `layer` test, as a reading."""
    record = _field_record(root, member)
    if not record or not record["layers"]:
        return False
    try:
        _layer_carries(root, member, record["layers"])
    except NativeStoreRefusal:
        return False
    return True


def _layer_carries(root: Path, member: dict[str, str], layers: list[bytes]) -> None:
    """Refuse a layered record whose last layer does not carry the pin the record names."""
    import tempfile

    with tempfile.TemporaryDirectory(prefix="gr2-layer-") as tmp:
        bundle = Path(tmp) / "layer.bundle"
        bundle.write_bytes(layers[-1])
        heads = gitops.run(root, "bundle", "list-heads", str(bundle), binary=True)
    carried = {line.split()[0] for line in heads.stdout.decode(errors="replace").split("\n") if line.split()}
    if heads.returncode or member["pin"] not in carried:
        raise NativeStoreRefusal(
            f"full_mode_layer_does_not_carry_pin: {member['name']} pin {member['pin']} is not the head of its last layer", 3)


@_refuses_moved_workspace
def _root_origin_for_push(root: Path, to: str | None) -> str | None:
    """The root's origin, recording ``to`` as origin when the root has none. Returns the URL it recorded, else None.

    No gr2 verb set the root's remote, so every operator in the store-phase proof typed `git remote add origin`
    by hand, or bypassed gr2 with a raw `git push`. ``--to`` records it once; a root that already
    has an origin is never repointed, because a push to a different place than the root's record says is a
    surprise nobody asked for."""
    current = _store_git(root, "remote", "get-url", "origin", check=False)
    have = current.stdout.strip() if current.returncode == 0 else ""
    if to is None:
        if not have:
            raise NativeStoreRefusal(
                "the root has no origin remote, so there is nowhere to push; record one and push with "
                f"`{_store_advice(root, 'push --to <url>')}`", 5)
        return None
    if to.startswith("-"):
        raise NativeStoreRefusal("--to must be a URL or path, not an option", 2)
    if _url_has_credentials(to):
        raise _credential_refusal("--to")
    transport = grip_mod.url_transport_refusal(to)
    if transport is not None:
        raise NativeStoreRefusal(
            f"--to uses the {transport[:40]!r} transport, which gr2 does not run; use https, ssh, git or a path", 4)
    if have:
        if have != to:
            raise NativeStoreRefusal(
                f"the root's origin is already {have}; --to names {to}. gr2 does not repoint origin. "
                f"Run `{_store_advice(root, 'push')}` to push to the recorded origin", 4)
        return None
    _store_git(root, "remote", "add", "origin", to)
    return to


# GitHub's wording for a file over its size limit, as given in its own
# documentation: https://docs.github.com/en/repositories/working-with-files/managing-large-files/about-large-files-on-github
# No host was measured; this pattern follows that page only.
_HOST_SIZE_LINE = re.compile(
    r"^remote: error: File (?P<path>.+) is (?P<size>[0-9.]+ MB); "
    r"this exceeds GitHub's file size limit of (?P<limit>[0-9.]+) MB\s*$",
    re.MULTILINE,
)

# The same page gives the limit as 100 MiB, so "MB" in that line is read as
# MiB. Not measured on a host.
_HOST_MB = 1024 * 1024


def host_size_refusal(stderr: str, pushed) -> tuple[str, str, tuple[str, ...], str] | None:
    """Name the file a host refused for size: (path, "<N> MB", members, "<L> MB" the host's limit).

    ``pushed`` is a list of (member name, repo path, commit sha). ``members``
    holds every pushed member, in push order, whose blob at the path is over
    the limit the host named; it is empty when none is, and the member is
    then not determined. Returns None when the stderr has no size line we
    know.
    """
    m = _HOST_SIZE_LINE.search(stderr)
    if m is None:
        return None
    path, size = m.group("path"), m.group("size")
    limit = float(m.group("limit")) * _HOST_MB
    over: list[str] = []
    for member, repo, sha in pushed:
        # The read ignores replace refs and grafts, so the blob is the pushed commit's own.
        out = gitops.real_history_run(repo, "ls-tree", "-r", "-l", "-z", sha, "--", path, binary=True)
        if out.returncode != 0:
            continue
        for row in out.stdout.split(b"\0"):
            meta, _, name = row.partition(b"\t")
            if name != os.fsencode(path):
                continue
            blob_size = meta.split()[-1]
            if blob_size.isdigit() and int(blob_size) > limit:
                over.append(member)
            break
    return (path, size, tuple(over), f"{m.group('limit')} MB")


def host_size_line(path: str, member: str | None, size: str, limit: str) -> str:
    """gr2's one line for a push the host refused for size; ``member`` None keeps "a member not determined"."""
    who = f"member {member}" if member else "a member not determined"
    return f"push refused by the host for size: {path} in {who} is {size} (host limit {limit}); nothing moved"


_LANDED_RETRY_SECONDS = 10.0


def _atomic_push(root: Path, refspecs: list[tuple[str, str]], verify: bool = True,
                 leases: dict[str, str] | None = None, members: list[tuple[str, str]] = ()) -> bool:
    """ONE `git push --atomic` of every (commit, ref), so the remote moves all of them or none. A refusal names
    each rejected ref with git's reason, plus the remote's own lines (a pre-receive hook declines every ref in the
    push, so only its message says which one it refused).

    Returns False when this push moved the refs, True when it was refused but origin already holds EVERY ref at its
    target: another push of the same refs landed first (two `store push` from one workspace at once; the loser's
    receive-pack fails its lock on the shadow). One ref anywhere else is a real loss and refuses as before."""
    # `verify=False` is push --recurse=none: the pre-push hook asks coverage, which that mode skips by name; the
    # verb has run the fence and the gitlink comparison itself.
    # `leases` maps a ref to the value this push last recorded for it on origin (empty: absent); git refuses the
    # whole atomic push when origin's advertised value differs, so a writer landing after the freshness check is
    # turned away and nothing moves.
    leased = [f"--force-with-lease={ref}:{value}" for ref, value in (leases or {}).items()]
    # A push refused on a lock while another push of the same refs holds it (its locks taken, its refs not yet moved)
    # reads origin before that push lands. While every ref is still at its lease or already at its target, the same
    # leased push is tried again, bounded; a ref at any third value, or a refusal that is not a lock, refuses at once.
    deadline = time.monotonic() + _LANDED_RETRY_SECONDS
    while True:
        proc = _store_git(root, "push", "--porcelain", "--atomic", *leased, *([] if verify else ["--no-verify"]),
                          "origin", *[f"{sha}:{ref}" for sha, ref in refspecs], check=False)
        if proc.returncode == 0:
            return False
        listed = _store_git(root, "ls-remote", "origin", *[ref for _, ref in refspecs], check=False)
        try:
            held = {name: sha for sha, name in gitops.ls_remote_rows(listed.stdout)}
        except gitops.LsRemoteMalformed:
            held = {}  # an unreadable answer proves nothing landed: the refusal below names the push's own rejection
        if listed.returncode == 0 and all(held.get(ref) == sha for sha, ref in refspecs):
            return True
        in_flight = "cannot lock ref" in (proc.stderr or "") and listed.returncode == 0 and all(
            held.get(ref, "") in {sha, (leases or {}).get(ref, held.get(ref, ""))} for sha, ref in refspecs)
        if not in_flight or time.monotonic() >= deadline:
            break
        time.sleep(0.25)
    # `members` is (name, pin) for each member riding this push; its pin was fetched into the root, so it is read there.
    found = host_size_refusal(proc.stderr or "", [(name, str(root), pin) for name, pin in members])
    if found is not None:
        raise RuntimeError(host_size_line(found[0], ", ".join(found[2]) or None, found[1], found[3]) + "\n" + proc.stderr)
    rejected = [line.split("\t") for line in gitops.for_each_ref_rows(proc.stdout) if line.startswith("!")]
    named = "; ".join(f"{parts[1].split(':', 1)[1]} {parts[2]}" for parts in rejected if len(parts) >= 3)
    remote = " | ".join(line.strip() for line in proc.stderr.splitlines() if line.startswith("remote:"))
    raise RuntimeError(f"atomic push refused, no ref moved on origin: {named or proc.stderr.strip()[:300]}"
                       + (f" ({remote})" if remote else ""))


def _same_repo_member_refs(root: Path, branch: str) -> list[tuple[str, str, str]]:
    """(name, pin, ref) for each member HEAD records whose origin IS the root's origin (the same url string, compared
    exactly), its pin under `refs/heads/<ref>`. The pin is fetched from the member's checkout into the root first: the
    push sends root objects, and the member's commits live in the member's own clone.

    Inclusion stays exact-string. A member whose origin differs from the root's only as an
    alias (any spelling `keys.may_be_same_repository` folds: a trailing `/`, a `.git`, the host's case, scp vs https,
    user or port, `file://`, relative vs absolute) is REFUSED, exit 4, naming the member and both strings: it is
    very likely the same repository, and leaving it out silently would publish a root record whose pinned ref did not
    move with it. A member in a genuinely different repository is still left out silently."""
    origin = _store_git(root, "remote", "get-url", "origin").stdout.strip()
    members = _native_members(root, "HEAD")
    found: list[tuple[str, str, str]] = []
    for member in members:
        if member["remote"] != origin:
            checkout = root / member.get("path", member["name"])
            if keys.may_be_same_repository(member["remote"], checkout, origin, root):
                from .read_review import _redact
                raise NativeStoreRefusal(
                    f"{member['name']}'s origin {_redact(member['remote'])!r} names the root's origin "
                    f"{_redact(origin)!r} by another string; --atomic includes only an exact match, so record one url "
                    f"for both and push again", 4)
            continue
        ref = f"refs/heads/{member['ref']}"
        if member["ref"] == branch:
            raise NativeStoreRefusal(
                f"{member['name']} lives in the root's repository on the root's own branch {branch}; one push "
                f"cannot move {ref} to both the root commit and the member's pin", 4)
        claimed = _claimed_member_paths(root, members, exclude=member)
        path = _native_member_working_root(root, member, claimed)
        _store_git(root, "fetch", "-q", "--no-tags", "--no-write-fetch-head", str(path), member["pin"])
        found.append((member["name"], member["pin"], ref))
    return found


RECURSE_MODES = ("check", "on-demand", "none")


def _push_uncovered_members(root: Path, same_repo_origin: str) -> list[dict[str, str]]:
    """push --recurse=on-demand: each member whose recorded pin its upstream does not cover is pushed from its own
    clone to its upstream branch, BEFORE the root, so a failed member push stops the root. A member in the root's own
    repository is left to the root's atomic push. Returns one entry per member: pushed, covered or same-repo."""
    members = _native_members(root, "HEAD")
    done: list[dict[str, str]] = []
    for member in members:
        if member["remote"] == same_repo_origin:
            done.append({"name": member["name"], "pin": member["pin"], "action": "same-repo"})
            continue
        claimed = _claimed_member_paths(root, members, exclude=member)
        try:
            path = _native_member_working_root(root, member, claimed)
            top = _store_git(path, "rev-parse", "--show-toplevel", check=False)
            here = not top.returncode and Path(top.stdout.strip()).resolve() == path.resolve()
        except NativeStoreRefusal:
            here = False
        if not here or _store_git(path, "cat-file", "-e", f"{member['pin']}^{{commit}}", check=False).returncode:
            raise NativeStoreRefusal(
                f"{member['name']} has no clone in this workspace that holds its pin {member['pin']}, so "
                f"--recurse=on-demand cannot push it; materialize it, or push it where it lives", 3)
        try:
            _member_coverage(root, member, member["pin"], claimed)
            done.append({"name": member["name"], "pin": member["pin"], "action": "covered"})
            continue
        except NativeStoreRefusal as exc:
            if exc.code != 3:
                raise
        remote, _, branch = member["upstream"].partition("/")
        pushed = _store_git(path, "push", "--porcelain", "--", remote, f"{member['pin']}:refs/heads/{branch}", check=False)
        if pushed.returncode:
            detail = " | ".join(line.strip() for line in pushed.stderr.splitlines() if line.strip())[:300]
            raise NativeStoreRefusal(
                f"{member['name']} push to {member['upstream']} was refused, so the root was not pushed: {detail}", 5)
        done.append({"name": member["name"], "pin": member["pin"], "action": "pushed"})
    return done


def _shadow_fetch_line() -> str:
    return f"+{SHADOW_REF_ROOT}*:refs/remotes/origin/{SHADOW_REF_ROOT[len('refs/'):]}*"


def _tracking_ref(ref: str) -> str:
    """Where this clone records origin's value of `ref`: refs/heads/<b> -> refs/remotes/origin/<b>, a shadow under
    refs/remotes/origin/ by the fetch line `_ensure_shadow_fetch_line` writes."""
    if ref.startswith("refs/heads/"):
        return f"refs/remotes/origin/{ref[len('refs/heads/'):]}"
    return f"refs/remotes/origin/{ref[len('refs/'):]}"


def _ensure_shadow_fetch_line(root: Path) -> str | None:
    """Add the fetch line that tracks origin's shadows, once: only when origin carries no exact copy of it, and never
    rewriting an existing refspec. Returns the line added, or None; the caller says it (stderr in text mode, the
    payload's `notes` under --json, so a JSON reader of stdout and stderr together still reads one document)."""
    line = _shadow_fetch_line()
    have = _store_git(root, "config", "--get-all", "remote.origin.fetch", check=False).stdout.splitlines()
    if line in have:
        return None
    _store_git(root, "config", "--add", "remote.origin.fetch", line)
    return line


def _leases(root: Path, tip: str, refs: list[str]) -> dict[str, str]:
    """Leases 3 and 1 (plan section 5) on the branch and its shadow, before anything is sent.

    Lease 3, freshness: origin's value of each ref must equal this clone's tracking ref for it; a clone that has
    never recorded a ref origin holds must fetch first. Lease 1: origin's value must sit on tip's FIRST-PARENT line,
    so a behind tip, a rewrite and a merge that took origin's commit as a side parent are each refused by name (git's
    own non-fast-forward check accepts the last). Returns the leases for the push: ref -> tracked value."""
    listed = _store_git(root, "ls-remote", "origin", *refs, check=False)
    if listed.returncode:
        detail = " | ".join(line.strip() for line in listed.stderr.splitlines() if line.strip())[:300]
        raise NativeStoreRefusal(f"cannot verify origin's shadow, so nothing was pushed: {detail}", 5)
    try:
        held = {name: sha for sha, name in gitops.ls_remote_rows(listed.stdout)}
    except gitops.LsRemoteMalformed as exc:
        raise NativeStoreRefusal(f"cannot verify origin's shadow, so nothing was pushed: {exc}", 5) from None
    leases: dict[str, str] = {}
    for ref in refs:
        now = held.get(ref, "")
        tracked = _store_git(root, "rev-parse", "--verify", "-q", _tracking_ref(ref), check=False).stdout.strip()
        if now and not tracked:
            raise NativeStoreRefusal(
                f"fetch first: origin holds {ref} at {now} and this clone has no record of it; "
                f"run `git -C {shlex.quote(str(root))} fetch origin`, then push again", 3)
        if now != tracked:
            raise NativeStoreRefusal(
                f"stale tracking: origin's {ref} is {now or 'absent'}, this clone last recorded {tracked or 'absent'}; "
                f"run `git -C {shlex.quote(str(root))} fetch origin`, re-snapshot (store commit) and push again", 3)
        if now and now != tip:
            line = _store_git(root, "rev-list", "--first-parent", tip).stdout.split()
            if now not in line:
                if gitops.is_ancestor(root, tip, now) is True:
                    why = "behind: this push's tip is an ancestor of it"
                elif gitops.is_ancestor(root, now, tip) is not True:
                    why = "rewrite: it is not an ancestor of this push's tip"
                else:
                    why = "not on the first-parent line of this push's tip (a merge took it as a side parent)"
                raise NativeStoreRefusal(f"origin's {ref} is {now}, this push's tip is {tip}; {why}", 3)
        leases[ref] = tracked
    return leases


def _member_rewinds(root: Path, tip: str, recorded: str, allow_rewind: list[str]) -> list[dict[str, str]]:
    """Lease 2 (plan section 5): each member's pin at `tip` must fast-forward from the pin
    origin's shadow `recorded` records. The walk is LOCAL, in the member's own clone, by the org cut's walker
    (shadow._walk): a commit not held is fetched from the member's remote once, and still missing is refused as
    unverifiable (exit 5), offline included. A rewind or a rewrite is refused by member and both shas (exit 3) unless
    `allow_rewind` names the member; each one taken is returned. A member new since `recorded`, or unchanged, is
    never walked. No `recorded` (origin holds no shadow yet) walks nothing."""
    if not recorded:
        return []
    from . import shadow as shadow_mod
    was = _native_members_at(root, recorded)
    members = {member["name"]: member for member in _native_members(root, tip)}
    taken: list[dict[str, str]] = []
    for name, pin in _native_members_at(root, tip).items():
        old = was.get(name)
        if not old or old == pin:
            continue
        member = members[name]
        claimed = _claimed_member_paths(root, list(members.values()), exclude=member)
        path = _native_member_working_root(root, member, claimed)
        remote = member.get("upstream", "origin/main").partition("/")[0] or "origin"
        try:
            kind = shadow_mod._walk(path, name, old, pin, remote)
        except shadow_mod.CannotVerify as exc:
            raise NativeStoreRefusal(f"{exc}; nothing was pushed", 5) from exc
        if kind in ("rewind", "rewrite"):
            if name not in allow_rewind:
                raise NativeStoreRefusal(
                    f"{name}: {kind}: its pin {pin} does not descend from the pin origin's shadow records, {old}; "
                    f"nothing was pushed (--allow-rewind {name} takes it)", 3)
            taken.append({"name": name, "kind": kind, "old": old, "new": pin})
    return taken


def _rewound_record(root: Path, tip: str, rewound: list[dict[str, str]]) -> tuple[str, str] | None:
    """A rewind taken under --allow-rewind is WRITTEN DOWN on origin, not only in the result: a rewind needs
    --allow-rewind, and is written down. The record is one commit at refs/dev.synapt.grip/rewound/<tip>: its
    parent is the tip and its tree the tip's, so it carries no object the tip does not, and its message names each
    member, the kind and both pins. It rides the root's ONE atomic push, so it lands with the tip or not at all; one
    ref per tip needs no lease (a second push of the same tip rewinds nothing). None when nothing was taken."""
    if not rewound:
        return None
    lines = [f"{r['name']}: {r['kind']}: {r['old']} -> {r['new']}" for r in rewound]
    message = f"store push: rewound under --allow-rewind at {tip}\n\n" + "\n".join(lines) + "\n"
    tree = _store_git(root, "rev-parse", f"{tip}^{{tree}}").stdout.strip()
    record = _store_git(root, "commit-tree", tree, "-p", tip, "-m", message).stdout.strip()
    return record, f"refs/dev.synapt.grip/rewound/{tip}"


def _local_bare_path(root: Path, url: str) -> Path | None:
    """The bare repository ``url`` names when git reaches it on this machine: a plain path (relative to the root, as
    git reads it) or a file:// URL with no host or host localhost. None for any other URL, an scp-style address
    (git reads "host:path" as ssh when the colon comes before the first slash), and a path that is not a bare
    repository (a non-bare HEAD is its checked-out branch, which is not ours to move)."""
    from urllib.parse import unquote
    if url.startswith("file://"):
        host, slash, rest = url[len("file://"):].partition("/")
        if not slash or host not in ("", "localhost"):
            return None
        path = Path("/" + unquote(rest))
    elif "://" in url:
        return None
    else:
        colon, first_slash = url.find(":"), url.find("/")
        if colon != -1 and (first_slash == -1 or colon < first_slash):
            return None
        path = Path(url).expanduser()
        if not path.is_absolute():
            path = root / path
    bare = gitops.run_argv(["git", f"--git-dir={path}", "rev-parse", "--is-bare-repository"])
    return path if bare.returncode == 0 and bare.stdout.strip() == "true" else None


def _remote_had_no_refs(root: Path, leases: dict[str, str]) -> bool:
    """True when origin held no ref at all before this push. The leases already read the branch and the shadow, so
    the full listing runs only when both were absent, and a listing that fails counts as not empty (never acted on)."""
    if any(leases.values()):
        return False
    listed = _store_git(root, "ls-remote", "origin", check=False)
    return listed.returncode == 0 and not listed.stdout.strip()


def _empty_root_head(root: Path, branch: str, notes: list[str]) -> str | None:
    """After a first push into an EMPTY root: make a clone of it check out ``branch``.

    git's push protocol never moves a remote's HEAD, and `git init --bare` points HEAD at its own default branch
    (master unless init.defaultBranch says otherwise), so a store that pushed main left a root whose clone checks out
    nothing and whose `store materialize` finds no grip.toml. A bare on this machine
    (a path or file://) is set here, since it held no ref and nothing could depend on its HEAD. Any other URL is only
    read, and a mismatch is named with the line that fixes it. Returns "set", "mismatch" or None; says what it did."""
    url = _store_git(root, "remote", "get-url", "origin").stdout.strip()
    want = f"refs/heads/{branch}"
    local = _local_bare_path(root, url)
    if local is not None:
        current = gitops.run_argv(["git", f"--git-dir={local}", "symbolic-ref", "-q", "HEAD"]).stdout.strip()
        if current == want:
            return None
        moved = gitops.run_argv(["git", f"--git-dir={local}", "symbolic-ref", "HEAD", want])
        if moved.returncode:
            notes.append(f"origin was empty and its HEAD names {current or 'nothing'}, not {want}; setting it failed "
                         f"({moved.stderr.strip()[:200]}), so a clone checks out nothing until "
                         f"`git --git-dir={shlex.quote(str(local))} symbolic-ref HEAD {shlex.quote(want)}` is run")
            return "mismatch"
        notes.append(f"origin was empty, so its HEAD now names {want} (it named {current or 'nothing'}); "
                     f"a clone of it checks out {branch}")
        return "set"
    named = gitops.remote_head_branch(root, url)
    if named == branch:
        return None
    notes.append(f"origin's HEAD names {('refs/heads/' + named) if named else 'no branch'}, not {want}, so a clone "
                 f"of it checks out nothing; gr2 cannot set another host's HEAD. Set the default branch to {branch} "
                 f"on the host (a bare repository you own: `git --git-dir=<its path> symbolic-ref HEAD {shlex.quote(want)}`)")
    return "mismatch"


def _native_store_push(root: Path, to: str | None = None, atomic: bool = False, recurse: str = "check",
                       snapshot: bool = False, allow_rewind: list[str] | None = None,
                       notes: list[str] | None = None, commit_notes: list[str] | None = None) -> dict[str, object]:
    """Push only the checked root record. Member publication is a prior verb, or `recurse="on-demand"`.

    `recurse` names what the push does with a member pin its upstream does not cover: `check` refuses (exit 3),
    `none` skips coverage (the fence and the gitlink comparison still run) and names each member `unchecked`,
    `on-demand` pushes each such member from its clone first. `snapshot` makes the store commit first.
    `allow_rewind` names members whose pin may move backwards against origin's recorded pin (lease 2); each must be
    a member, and each one taken is named in the result's `rewound`. `notes` (the caller's list, so a refusal keeps
    what was already said) collects side effects worth a line, such as a fetch line added; the result carries them.
    `commit_notes` receives the --snapshot commit's note (`_public_work_note`) for every address but the ones this push
    judges itself: its own refusal says the same thing there.

    The branch and its shadow ref (section 9, S1) go in ONE `git push --atomic`, always, both naming the branch tip,
    so origin never holds a branch the shadow does not name. `atomic` adds the same-repo members' refs (members whose
    origin is the root's) to that same push, so the root record and the member refs it pins move together or not."""
    notes = [] if notes is None else notes
    if recurse not in RECURSE_MODES:
        raise NativeStoreRefusal(f"--recurse must be one of {', '.join(RECURSE_MODES)}, not {recurse!r}", 2)
    if allow_rewind:
        known = {member["name"] for member in _native_members(root)}
        unknown = [name for name in allow_rewind if name not in known]
        if unknown:
            raise NativeStoreRefusal(f"--allow-rewind names {', '.join(unknown)}, which is not a member of this "
                                     f"workspace (members: {', '.join(sorted(known))})", 2)
    if snapshot:
        judged = _store_git(root, "remote", "get-url", "--push", "--all", "origin", check=False).stdout.splitlines()
        made = _native_store_commit(root, "store push --snapshot", notes=commit_notes,
                                    judged_elsewhere=[*judged, *([to] if to else [])])
    else:
        made = False
    # HEAD's grip.toml is read here on every road, shadow or none: without a shadow the pre-push hook was its first
    # reader, and the hook's traceback came back inside the push's refusal.
    if not _store_git(root, "cat-file", "-e", "HEAD:grip.toml", check=False).returncode:
        _parsed_grip_toml(_store_git(root, "show", "HEAD:grip.toml").stdout, "grip.toml at HEAD")
    shadow = _shadow_value(root)
    if shadow and shadow != _store_git(root, "rev-parse", "HEAD").stdout.strip():
        # THE FENCE first, so a hand-edited pin gets its own name and not a later reader's: a hand commit whose
        # recorded pins equal the shadow's pushes, and the shadow advances to it in the same atomic push (the implicit
        # --snapshot); one that edits a pin is refused before anything moves.
        # The fence checks the derived copy (HEAD's lines) against the gitlinks, so it reads the lines themselves.
        recorded_text = _recorded_text_at(root, "HEAD")
        pins = _recorded_pins(recorded_text, root)
        mode = _workspace_mode(tomllib.loads(_store_git(root, "show", "HEAD:grip.toml").stdout))
        _refuse_unrecorded_pins(root, pins, shadow, mode, _gitlinks_at(root, "HEAD", pins))
    recursed: list[dict[str, str]] = []
    if recurse == "on-demand":
        _require_root_commit(root)
    else:
        members = _native_store_check(root, coverage=recurse != "none")
    branch = _store_git(root, "symbolic-ref", "--short", "HEAD").stdout.strip()
    recorded = _root_origin_for_push(root, to)
    tip = _store_git(root, "rev-parse", "HEAD").stdout.strip()
    try:
        # THE PRIVATE-RECORD CHECK, first, and inside this try so a refused first push takes the recorded origin back.
        # It does not depend on the pre-push hook (`--recurse none` skips the hook). The rewound record this push may
        # add shares the tip's tree and has the tip as its parent, so walking the tip's history covers it.
        # Every address git sends to: `pushurl` may differ from the fetch address, and there may be several.
        for destination in _store_git(root, "remote", "get-url", "--push", "--all", "origin").stdout.splitlines():
            store_visibility.refuse_private_records(root, [tip], destination, first_push=recorded is not None)
        # A same-repo member under on-demand rides the root's ONE atomic push, as --atomic's members do.
        same_repo = _same_repo_member_refs(root, branch) if atomic or recurse == "on-demand" else []
        added = _ensure_shadow_fetch_line(root)
        if added:
            notes.append(f"added to remote.origin.fetch: {added}")
        # Leases 3, 1 and 2 run BEFORE on-demand publishes any member: a lease refusal says nothing was pushed, so
        # nothing may have been (a member's remote moved, then lease 2 refused the root). The walk reads only the
        # member clones, which hold both pins.
        leases = _leases(root, tip, [f"refs/heads/{branch}", _shadow_ref(root)])
        rewound = _member_rewinds(root, tip, leases[_shadow_ref(root)], list(allow_rewind or []))
        was_empty = _remote_had_no_refs(root, leases)
        rewound_ref = _rewound_record(root, tip, rewound)
        if recurse == "on-demand":
            origin = _store_git(root, "remote", "get-url", "origin", check=False).stdout.strip()
            recursed = _push_uncovered_members(root, origin or to or "")
            members = _native_store_check(root, coverage=True)
        landed_by_another = _atomic_push(root, [(tip, f"refs/heads/{branch}"), (tip, _shadow_ref(root)),
                                                *[(pin, ref) for _, pin, ref in same_repo],
                                                *([rewound_ref] if rewound_ref else [])],
                                         verify=recurse != "none", leases=leases,
                                         members=[(name, pin) for name, pin, _ in same_repo])
        origin_head = _empty_root_head(root, branch, notes) if was_empty else None
        for ref in leases:
            _store_git(root, "update-ref", "-m", "store push: tracking", _tracking_ref(ref), tip)
        if shadow != tip:
            # Compare-and-swap from the shadow this push read; a concurrent push of the same tip may have moved it
            # first, which is the same outcome, so only a shadow left anywhere but `tip` is a failure.
            moved = _store_git(root, "update-ref", "-m", "store push: shadow", _shadow_ref(root), tip,
                               shadow or "0" * len(tip), check=False)
            if moved.returncode and _shadow_value(root) != tip:
                raise RuntimeError(moved.stderr.strip() or "update-ref of the local shadow failed")
    except Exception:
        # The origin this push recorded is taken back when the push fails (a typo in --to), so the corrected
        # `--to` is a first record, not a repoint, and no raw `git remote` step is needed to recover.
        if recorded is not None:
            _store_git(root, "remote", "remove", "origin", check=False)
        raise
    return {
        "status": "pushed",
        "root_branch": branch,
        "root_commit": tip,
        "shadow": _shadow_ref(root),
        "member_refs": [{"name": name, "pin": pin, "ref": ref} for name, pin, ref in same_repo],
        "origin_recorded": recorded is not None,
        "landed_by_another": landed_by_another,
        "origin_head": origin_head,
        "members": members,
        "recurse": recurse,
        "recursed": recursed,
        "unchecked": [member["name"] for member in members if member["state"] == "unchecked"],
        "snapshot": tip if made else None,
        "allow_rewind": list(allow_rewind or []),
        "rewound": rewound,
        "rewound_record": rewound_ref[1] if rewound_ref else None,
        "notes": list(notes),
    }


def _native_members_at(root: Path, revision: str) -> dict[str, str]:
    """{name: pin} that ``revision`` records, for log, diff and the rewind lease. Compat: the gitlink at each member's
    path (the line is a derived copy and is not read); a member with no gitlink there keeps its line. Full: the line."""
    text = _recorded_text_at(root, revision)
    if _workspace_mode(tomllib.loads(text)) == "full":
        return _recorded_pins(text, root)
    members = [m for m in tomllib.loads(text).get("members", []) if isinstance(m, dict)]
    return {str(m["name"]): _member_pin(root, revision, m) or str(m.get("pin", "")) for m in members}


def _recorded_text_at(root: Path, revision: str) -> str:
    """``revision``'s grip.toml text, refusing the empty root commit by name."""
    if _store_git(root, "rev-parse", f"{revision}^{{tree}}").stdout.strip() == _EMPTY_TREE:
        raise NativeStoreRefusal(
            f"{revision} is the empty root commit that holds the first-parent place in a full-mode workspace; "
            f"it records no members, so name a commit that carries grip.toml", 5)
    return _store_git(root, "show", f"{revision}:grip.toml").stdout


@_refuses_moved_workspace
def _native_store_log(root: Path, max_count: int) -> list[dict[str, object]]:
    # THE DOCUMENT IS READ FIRST, so a root that is not a store gets the NAMED refusal rather
    # than git's own "not a git repository" wrapped in an exit code. Found by rewriting the
    # gr1 guidance row after the log port: that row's workspace is not a git repo at all, and
    # `rev-list` was the first thing the verb touched. Same defect class as the
    # raw git message status once returned, one verb over.
    _grip_document(root)
    _require_root_commit(root)
    commits = _store_git(root, "rev-list", "--reverse", f"--max-count={max_count}", "HEAD").stdout.splitlines()
    prior: dict[str, str] = {}
    entries: list[dict[str, object]] = []
    for commit in commits:
        # THE ADOPTION BOUNDARY (2026-09-28). A root that carried its own history
        # BEFORE it became a store -- an ADOPTED root -- has commits that predate grip.toml.
        # Reading the document at one of them is `fatal: path 'grip.toml' exists on disk, but
        # not in '<sha>'`, and it took the WHOLE verb down: exit 5 with no rows, on a root whose
        # store was otherwise working. The walk now STARTS AT THE BOUNDARY: a commit without the
        # document is outside the store's scope and is skipped, and every commit after it is
        # shown. `log` never fails whole on a pre-adoption commit again.
        #
        # ⚠ THIS COMMENT ONCE CLAIMED MORE THAN IT MEASURED. An earlier version said the same
        # fatal also "poisoned the store forward -- the next `commit` exited 5 as well". That
        # causal link is FALSE. Measured on the base arm with this guard disabled and a
        # LEGITIMATE second commit (the member advanced AND pushed to its origin first):
        # commit1 exit 0, commit2 exit 0, and only `log` exits 5. The second exit 5 I had seen
        # was the no-change commit, which fails identically on an UNADOPTED root -- so it was
        # never this boundary's doing, and `commit` was never blocked by it.
        #
        # AND THE SKIP IS NOT A STOP: a document DELETED mid-history and restored later is
        # hidden rather than reported, because every commit without it is skipped. A gap is not
        # a boundary. Named as a follow-on rather than fixed here.
        if _store_git(root, "cat-file", "-e", f"{commit}:grip.toml", check=False).returncode:
            continue
        current = _native_members_at(root, commit)
        changes = [{"name": name, "before": prior.get(name), "after": pin} for name, pin in current.items() if prior.get(name) != pin]
        entries.append({"commit": commit, "message": _store_git(root, "show", "-s", "--format=%s", commit).stdout.strip(), "pins": changes})
        prior = current
    return entries


@_refuses_moved_workspace
def _native_store_diff(root: Path, ref_a: str, ref_b: str) -> list[dict[str, object]]:
    # Both refs are resolved FIRST and by name, so an unresolvable one is a NAMED refusal at
    # 5 rather than a wrapped git message from whichever read happened to run first. Same
    # judgement as checkout's unresolvable ref, and the same code for the same reason: the
    # verb could not MEASURE the thing the caller named.
    _grip_document(root)  # the named refusal for a root that is not a store, first
    for ref in (ref_a, ref_b):
        resolved = _store_git(root, "rev-parse", "--verify", f"{ref}^{{commit}}", check=False)
        if resolved.returncode:
            raise NativeStoreRefusal(
                f"{ref} is not a root commit this store can resolve; git says: {_git_detail(resolved)}", 5
            )
    before = _native_members_at(root, ref_a)
    after = _native_members_at(root, ref_b)
    return [{"name": name, "old_pin": before.get(name), "new_pin": after.get(name), "changed": before.get(name) != after.get(name)} for name in sorted(set(before) | set(after))]


def _member_working_root_or_refuse(
    root: Path, members: list[dict[str, str]], member: dict[str, str]
) -> Path:
    """The member's WORKING ROOT, resolved exactly as `status`/`commit`/`check` resolve it,
    and REFUSED when that root is not a checkout.

    ONE RESOLVER FOR ALL FIVE VERBS. `checkout` and `materialize` used to build
    ``root / member["path"]`` directly, so a member whose checkout sits at its NAME
    coordinate -- the alpha-era placement the fallback exists for -- was acted on at a
    path that holds nothing, while three other verbs in the same group acted on the
    checkout that is really there. Two spellings of the member path in one verb group is
    how `checkout` came to leave a name-placed member silently unrestored, and how
    `materialize` came to clone a SECOND working copy beside the real one.

    THE `.git` CHECK IS THE POINT OF THIS HELPER, and it closes a class neither verb could
    see. When nothing is at the declared path and nothing is at the name, the resolver
    returns the DECLARED path -- correctly, it has nothing better to offer. But a plain
    directory inside a repository has no toplevel of its own, so `git status` and
    `git checkout` run there WALK UP and operate on an ancestor: the store root and its
    other members. A verb that reports one member while git acts on the whole store is the
    same wrong-subject defect as a name that resolves onto a neighbour. Refusing names the
    state; a ceiling on git's search would only change what git reads, not what we say.

    A `.git` FILE counts: a separate git dir, a linked worktree and a submodule all carry
    one, and all three are ordinary member checkouts.

    Exit 5 rather than 3: the group already answers "is not a checkout; materialize it
    first" with 5 at the `store commit` site, and this is that same state reached by a
    different verb. A dirty member is 3, and it is checked AFTER this -- there is no point
    asking whether a directory is dirty before knowing it is the member's directory.
    """
    claimed = _claimed_member_paths(root, members, exclude=member)
    path = _native_member_working_root(root, member, claimed)
    if not (path / ".git").exists():
        raise NativeStoreRefusal(
            f"{member['name']} path {path} is not a checkout (no .git); "
            f"materialize it first, or point grip.toml at where the checkout is",
            5,
        )
    return path


@_refuses_moved_workspace
def _native_store_checkout(root: Path, revision: str) -> tuple[str, list[dict[str, str]]]:
    """Materialize the members at a root commit (section 5: `checkout` is materialize-at-a-commit).

    ⚠ THE REVISION IS RESOLVED TO A SHA ONCE, BEFORE ANYTHING MOVES HEAD (measured
    2026-09-28, found by the new witness row). The first version ran
    `git checkout --detach <revision>` and then resolved the SAME NAME again to read the
    pins -- but detaching makes HEAD BE the revision, so the second use means a different
    commit, or none: with a two-commit history, `HEAD~1` after detaching at `HEAD~1` is the
    commit before that, which does not exist, and the verb died with git's own
    "fatal: invalid object name 'HEAD~1'". A name that means one thing and then another is
    the same class as a control that answers a different question than the one asked.
    """
    _grip_document(root)  # a cwd that is not a store refuses before git resolves the ref in an enclosing repo
    target = _store_git(root, "rev-parse", "--verify", f"{revision}^{{commit}}", check=False)
    if target.returncode:
        raise NativeStoreRefusal(
            f"{revision} is not a root commit this store can resolve; git says: {_git_detail(target)}", 5
        )
    sha = target.stdout.strip()
    members = _native_members(root, sha)
    planned: list[tuple[dict[str, str], Path, bool]] = []
    for member in members:
        if _url_has_credentials(member["remote"]):
            raise _credential_refusal(member["name"])
        # Selected C owns the physical path. Legacy PATH-then-NAME fallback
        # remains for ambient readers, but must not redirect this operation.
        path = root / member["path"]
        exists = (path / ".git").exists()
        if exists:
            top = _store_git(path, "rev-parse", "--show-toplevel", check=False)
            if top.returncode or Path(top.stdout.strip()).resolve() != path.resolve():
                raise NativeStoreRefusal(f"{member['name']} selected path {path} is not its own checkout", 5)
            # Untracked files DO count here, unlike commit: an untracked file at a path the pin
            # tracks makes git's own checkout fail inside the member loop, after the root moved,
            # which is the part-applied state this planning pass exists to prevent. A plain
            # `git stash` leaves untracked files in place, so the advice names `stash -u`.
            if _store_git(path, "status", "--porcelain").stdout.strip():
                raise NativeStoreRefusal(
                    f"{member['name']} is dirty; commit, `git stash -u`, or remove untracked files first", 3
                )
        elif path.exists() and any(path.iterdir()):
            raise NativeStoreRefusal(f"{member['name']} path {path} is not an empty checkout placeholder", 3)
        planned.append((member, path, exists))

    include = _store_git(root, "show", f"{sha}:.gitinclude", check=False)
    generated_ignore = _compile_workspace_gitignore(include.stdout) if include.returncode == 0 else None
    if generated_ignore is not None:
        _validate_workspace_ignore_paths(root)
        declaration_entry = _store_git(root, "ls-tree", sha, "--", ".gitinclude").stdout
        if not declaration_entry.startswith(("100644 blob ", "100755 blob ")):
            raise NativeStoreRefusal("selected .gitinclude must be a regular blob", 4)
        if _store_git(root, "ls-tree", sha, "--", ".gitignore").stdout:
            raise NativeStoreRefusal("selected commit tracks generated .gitignore; resolve the declaration conflict before checkout", 4)
    # Every member to clone has its cache and its pin BEFORE the root moves. A workspace cache narrows to branches,
    # tags and gr2's own refs, so a pin held only by a host pull ref is fetched by sha here; a pin the cache still
    # lacks refuses now, with nothing moved, instead of failing inside the member loop and leaving the workspace
    # part-applied.
    for member, path, exists in planned:
        if exists:
            continue
        cache = grip_dir(root) / "cache" / "repos" / f"{member['name']}.git"
        gitops.ensure_repo_cache(member["remote"], cache)
        if not gitops.ensure_commit_in_cache(member["remote"], cache, member["pin"]):
            raise NativeStoreRefusal(
                f"{member['name']}: pin {member['pin'][:12]} is not in the repo cache {cache}, and its remote did not"
                f" serve it by sha; nothing was moved. Push that commit to the member's remote, or remove {cache}"
                f" so the next run seeds a fresh cache", 5,
            )
    # Member planning precedes root movement. Later materialization failures may
    # leave a partially applied selected C, so preserve every existing directory.
    _store_git(root, "checkout", "--detach", sha)
    if generated_ignore is not None:
        try:
            _publish_workspace_gitignore(root, generated_ignore)
        except Exception as primary:
            primary.gr2_workspace_part_applied = sha
            try:
                primary.add_note(f"THIS WORKSPACE IS PART-APPLIED -- ignore generation failed; root HEAD: {sha}")
            except Exception:
                pass
            raise
    restored: list[dict[str, str]] = []
    moved: list[str] = []
    for member, path, exists in planned:
        name, pin = member["name"], member["pin"]
        stage = "member checkout"
        try:
            if not exists:
                from .clone_exec import materialize_lane_clone

                cache = grip_dir(root) / "cache" / "repos" / f"{name}.git"  # seeded, with the pin, in planning
                # Keep the existing cache and ordinary reference-clone owners.
                stage = "clone materialization"
                if path.exists():
                    path.rmdir()  # planning proved this is an empty placeholder
                materialize_lane_clone(source_repo_root=cache, dest=path,
                    branch=member.get("ref", "main"), seed_commit=pin,
                    workspace_root=root, cache_root=cache)
            stage = "member checkout"
            step = _store_git(path, "checkout", "--detach", pin, check=False)
            if step.returncode:
                raise NativeStoreRefusal(
                    f"{name} could not be checked out at {pin[:12]}; git says: {_git_detail(step)}", 5,
                )
            moved.append(name)
            stage = "member HEAD read"
            restored.append({"name": name, "pin": pin, "head": _store_git(path, "rev-parse", "HEAD").stdout.strip()})
        except Exception as primary:
            primary.gr2_workspace_part_applied = sha
            remaining = [m["name"] for m, _, _ in planned if m["name"] not in moved]
            detail = (
                f"THIS WORKSPACE IS PART-APPLIED -- {name}: {stage} failed; "
                f"moved: {moved or 'nothing'}; did not move: {remaining}; "
                f"root HEAD: {sha}"
            )
            # Reporting is secondary. Preserve the failure and usable partial
            # materialization even if stderr or exception annotation fails.
            try:
                primary.add_note(detail)
            except Exception:
                pass
            try:
                typer.echo(detail, err=True)
            except Exception:
                pass
            raise
    # THE RESOLVED SHA IS RETURNED, not the string the caller typed.
    # `--json` reported `root_commit: "HEAD~1"`, which is not a commit: it names
    # one only relative to a HEAD the call itself just moved, so a caller could not tell
    # which commit it got, and the value is meaningless to any later read.
    return sha, restored


# What each state means, said once beside the word in the human table (two operators
# met `missing` beside pin == head and neither could tell what it referred to). JSON is unchanged.
FULL_DROPS_GITMODULES = (
    '.gitmodules is taken out: grip.toml says mode = "full", so a plain git clone --recurse-submodules of this root no '
    "longer fills its members; after a git clone, gr2 store materialize does")
STORE_STATUS_NOTES = {
    "layer": "  (the record's layers carry the pin; no remote has it, by design in full mode)",
    "missing": "  (the upstream branch does not contain the pin, and no layer carries it)",
    "missing-full": "  (unpushed pin, no layer: no remote has the pin and the record carries no layer for it)",
    "no-pin": "  (grip.toml records no pin for this member; {commit} records one)",
    "stale": "  (the upstream has moved past the pin)",
    "unpinned": "  (the checkout has moved off the pin)",
}


def _member_inspection(path: Path, upstream: str | None) -> dict[str, object]:
    """What an operator otherwise asks each member with plain git: the branch it is on (null when detached), commits
    ahead of and behind ``upstream`` (null when no upstream could be measured; the caller passes the commit it
    stands at, read from the remote before, so this adds no network read), and how many entries its own ``status --porcelain`` lists.

    The porcelain read runs with GIT_OPTIONAL_LOCKS=0: the member's checkout belongs to the operator, and a plain
    status refreshes stale stat data by REWRITING the member's index, so an inspection would otherwise write."""
    branch = _store_git(path, "symbolic-ref", "-q", "--short", "HEAD", check=False)
    ahead = behind = None
    if upstream is not None:
        counts = _store_git(path, "rev-list", "--left-right", "--count", f"HEAD...{upstream}", check=False)
        parts = counts.stdout.split()
        if counts.returncode == 0 and len(parts) == 2:
            ahead, behind = int(parts[0]), int(parts[1])
    porcelain = gitops.run(path, "status", "--porcelain", env={**os.environ, "GIT_OPTIONAL_LOCKS": "0"})
    return {
        "branch": (branch.stdout.strip() or None) if branch.returncode == 0 else None,
        "ahead": ahead,
        "behind": behind,
        "dirty": len(porcelain.stdout.splitlines()) if porcelain.returncode == 0 else None,
    }


_NOT_INSPECTED = {"branch": None, "ahead": None, "behind": None, "dirty": None}


@_refuses_moved_workspace
def _native_store_status(root: Path) -> tuple[list[dict[str, str | None]], dict[str, object]]:
    """Render every member's working state without stopping at the first bad row.

    Each row carries the COMMITTED gitlink beside the pin, and the command exits 4 when any
    row shows the two disagreeing -- both values are in that member's row, so a caller can
    name them without a second read. The disagreement is read from HEAD's tree, not the
    working index: the root snapshot is what a clone materializes from, so an index-only
    edit is not a snapshot defect (measured 2026-09-28).
    """
    full = _workspace_mode(_grip_document(root)) == "full"
    members = _native_members(root)
    # A ROOT WITH NO COMMIT YET IS A NAMED STATE, not a git error (now
    # shared with check and log through _require_root_commit).
    _require_root_commit(root)
    rows: list[dict[str, str | None]] = []
    for member in members:
        claimed = _claimed_member_paths(root, members, exclude=member)
        # THE WORKING ROOT: the declared path unless nothing is there and a checkout sits
        # at the member's NAME. The `ls-tree` below keeps the DECLARED path -- that is the
        # gitlink key in the root snapshot, and it must not move with where the working
        # copy happens to be.
        path = _native_member_working_root(root, member, claimed)
        gitlink = _recorded_pin(root, member, full)
        pin = member.get("line", member.get("pin")) or None  # status reports the line against the gitlink
        top = _store_git(path, "rev-parse", "--show-toplevel", check=False)
        is_checkout = top.returncode == 0 and Path(top.stdout.strip()).resolve() == path.resolve()
        if not is_checkout:
            rows.append({"name": member["name"], "pin": pin, "gitlink": gitlink, "head": None, "state": "cannot-measure",
                         **_NOT_INSPECTED})
            continue
        head = _store_git(path, "rev-parse", "HEAD", check=False)
        if head.returncode:
            rows.append({"name": member["name"], "pin": pin, "gitlink": gitlink, "head": None, "state": "cannot-measure",
                         **_NOT_INSPECTED})
            continue
        head_sha = head.stdout.strip()
        if pin is None:
            # A member whose pin line was removed by hand (an operator can drop pins while moving upstreams)
            # is a named row, not a traceback: there is nothing to compare, so the row says so and the
            # command exits 4 below, as for any other disagreement between the document and the snapshot.
            rows.append({"name": member["name"], "pin": None, "gitlink": gitlink, "head": head_sha, "state": "no-pin",
                         **_member_inspection(path, None)})
            continue
        remote, separator, branch = member["upstream"].partition("/")
        tip = gitops.branch_now(path, remote, branch)[0] if separator and remote and branch else None
        if tip is None:
            state = "cannot-measure"
        elif gitops.is_ancestor(path, member["pin"], tip) is not True:
            # Full mode records a pin no remote has in LAYERS, so "upstream lacks the pin" is the
            # designed state there, not a loss: `check` calls it `layer`, and status must say the same
            # word for the same member (a healthy layered member used to read `missing`).
            state = "layer" if full and _layers_carry_pin(root, member) else "missing"
        elif head_sha != member["pin"]:
            state = "unpinned"
        elif tip != member["pin"]:
            state = "stale"
        else:
            state = "upstream"
        rows.append({"name": member["name"], "pin": pin, "gitlink": gitlink, "head": head_sha, "state": state,
                     **_member_inspection(path, tip)})
    # The root's status recurses into every member gitlink and the child status would refresh that member's index,
    # so the root read carries GIT_OPTIONAL_LOCKS=0 too (git passes it to the child).
    root_read = gitops.run(root, "status", "--porcelain", env={**os.environ, "GIT_OPTIONAL_LOCKS": "0"})
    if root_read.returncode:
        raise RuntimeError(root_read.stderr.strip() or "git command failed")
    porcelain = root_read.stdout.splitlines()
    return rows, {"state": "dirty" if porcelain else "clean", "porcelain": porcelain,
                  "undeclared": _undeclared_gitlink_lines(root, members)}


def _apply_layer(path: Path, member: dict[str, str], number: int, layer: bytes, done: list[dict[str, str]]) -> None:
    """Fetch one layer (a git bundle) into the member's checkout. The bundle is a file git reads, never a ref name or a
    command; what it carries is only objects, and the pin the record names is what is checked out afterwards."""
    import tempfile

    with tempfile.TemporaryDirectory(prefix="gr2-layer-") as tmp:
        bundle = Path(tmp) / "layer.bundle"
        bundle.write_bytes(layer)
        fetched = gitops.run(path, "fetch", "--quiet", str(bundle), "HEAD", binary=True)
    if fetched.returncode:
        names = ", ".join(item["name"] for item in done) or "none"
        raise NativeStoreRefusal(
            f"full_mode_layer_unusable: {member['name']} layer {number} cannot be applied: "
            f"{fetched.stderr.decode(errors='replace').strip()[:160]}; done: {names}", 3)


def _own_member_paths(root: Path, members: list[dict[str, str]]) -> None:
    """In a full-mode root the member's gitlink points at
    its FIELD-COMMIT, so a checkout at the member's path differs from it by construction and the root's `git status`
    would show the member as modified. The root marks each member path skip-worktree through sparse-checkout, with the
    pattern '!/<path>' (no trailing slash: a gitlink is a file entry, and a slash pattern matches directories only),
    and sets sparse.expectFilesOutsideOfPatterns so git does not clear skip-worktree when the member's checkout appears
    there. Both are set BEFORE any member is cloned in. info/exclude does nothing here: the gitlink is tracked. The
    patterns are ADDED to the ones the root's owner set, never replacing them. The `.grip/fields/` pattern goes in with
    them, so a plain clone hides the sidecar at materialize, not only at its first store commit. Measured on git 2.50."""
    _store_git(root, "config", "sparse.expectFilesOutsideOfPatterns", "true")
    patterns = [f"!/{m['path'].strip('/')}" for m in members] + [FIELDS_SPARSE_PATTERN]
    if _add_sparse_patterns(root, patterns):
        _store_git(root, "sparse-checkout", "reapply")



def _keep_member_paths_owned(root: Path, members: list[dict[str, str]]) -> None:
    """`update-index --cacheinfo` writes a fresh index entry, and a fresh entry carries no skip-worktree bit, so a root
    that materialize made the owner of its member paths would show each member as modified again after one commit
    (and sparse.expectFilesOutsideOfPatterns then keeps git from setting the bit back). A root that owns its member
    paths sets them skip-worktree again here; a root materialize never touched is left as it was."""
    owned = _store_git(root, "config", "--get", "sparse.expectFilesOutsideOfPatterns", check=False).stdout.strip()
    if owned != "true":
        return
    _store_git(root, "update-index", "--skip-worktree", "--", *[m["path"] for m in members])

def _land_on_upstream_branch(path: Path, member: dict[str, str]) -> tuple[str | None, str]:
    """Put a member that sits detached at its pin onto its recorded branch (`ref`), tracking its `upstream`.

    `store init` records both facts as the member states them, and they can differ (a local `mine` tracking
    `origin/main`); with no `ref` the upstream's branch name is used. Returns the branch, or None and why the member
    stays detached. The branch moves only when that drops no commit that exists only here: `rev-list <branch> --not
    <pin> --remotes` must be empty. A fresh clone's branch (at the upstream tip, past or behind the pin) passes, and
    so does one whose local commits are all pushed. A branch carrying a commit no remote holds is left exactly where
    it is."""
    remote, separator, tracked = member.get("upstream", "").partition("/")
    if not separator or not remote or not tracked:
        return None, f"no upstream branch is recorded (upstream {member.get('upstream')!r})"
    branch = member.get("ref") or tracked
    existing = _store_git(path, "rev-parse", "--verify", "-q", f"refs/heads/{branch}", check=False)
    if existing.returncode == 0:
        only_here = _store_git(path, "rev-list", existing.stdout.strip(), "--not", member["pin"], "--remotes", check=False)
        if only_here.returncode:
            return None, f"could not read local {branch}"
        count = len(only_here.stdout.split())
        if count:
            return None, f"local {branch} has {count} commit(s) no remote holds, so it was not moved"
    if _store_git(path, "checkout", "-q", "-B", branch, check=False).returncode:
        return None, f"could not put {branch} at the pin"
    _store_git(path, "config", f"branch.{branch}.remote", remote)
    _store_git(path, "config", f"branch.{branch}.merge", f"refs/heads/{tracked}")
    return branch, ""


@_refuses_moved_workspace
def _native_store_materialize(root: Path) -> list[dict[str, str]]:
    materialized: list[dict[str, str]] = []
    full = _workspace_mode(_grip_document(root)) == "full"
    members = _native_members(root)
    if full:
        _own_member_paths(root, members)
    for member in members:
        covered_by = ""
        layers: list[bytes] = []
        if full:   # the record, not grip.toml, says what to fetch: the field-commit the grip tree holds for this member
            member, covered_by, layers = _full_member_record(root, member)
        if _url_has_credentials(member["remote"]):
            raise _credential_refusal(member["name"])
        # THE WORKING ROOT, resolved the way the other four verbs resolve it -- but NOT
        # through `_member_working_root_or_refuse`, which refuses a root with no `.git`.
        # Refusing is right for the four verbs that MOVE or READ an existing checkout; it
        # is exactly wrong here, because "no checkout" is the state this verb exists to
        # fix. So the resolver's answer is used and the existing `is_checkout` test decides
        # between ADOPTING what is there and cloning.
        #
        # WITHOUT THIS, a member placed at its NAME coordinates as `is_checkout` false --
        # the test looked at `root / member["path"]`, which holds nothing -- and the verb
        # CLONED A SECOND WORKING COPY at the declared path while the member's real
        # checkout sat one directory over, untouched. `Materialized N` at rc 0, and nothing
        # in the message to say which of the two copies a later `commit` would pin.
        claimed = _claimed_member_paths(root, members, exclude=member)
        path = _native_member_working_root(root, member, claimed)
        top = _store_git(path, "rev-parse", "--show-toplevel", check=False)
        is_checkout = top.returncode == 0 and Path(top.stdout.strip()).resolve() == path.resolve()
        if not is_checkout:
            if path.exists():
                try:
                    path.rmdir()
                except OSError as exc:
                    raise NativeStoreRefusal(
                        f"{member['name']} path {path} is not an empty checkout placeholder; "
                        f"materialize will not clear it; move what is there aside, then run materialize again",
                        3,
                    ) from exc
            result = gitops.clone("--", member["remote"], str(path))
            if result.returncode:
                done = ", ".join(item["name"] for item in materialized) or "none"
                raise NativeStoreRefusal(
                    f"{member['name']} pin {member['pin']} cannot be served by origin; done: {done}", 3
                )
        if covered_by and _store_git(path, "fetch", "origin", covered_by, check=False).returncode:
            done = ", ".join(item["name"] for item in materialized) or "none"
            # A layered record names no covering ref, so only an unlayered record reaches this line. A clone that
            # already holds the pin needs nothing from the ref; otherwise ask the remote, because a failed fetch also
            # means an unreachable or unauthenticated origin, and only an answered, empty ls-remote says "gone".
            if _store_git(path, "cat-file", "-e", f"{member['pin']}^{{commit}}", check=False).returncode:
                asked = _store_git(path, "ls-remote", "origin", covered_by, check=False)
                try:
                    vanished = asked.returncode == 0 and gitops.ls_remote_oid(asked.stdout, covered_by) is None
                except ValueError:
                    vanished = False
                if vanished:
                    raise NativeStoreRefusal(
                        f"full_mode_covering_ref_vanished: {member['name']} covering ref {covered_by} is gone from origin "
                        f"(a merged branch is usually deleted) and pin {member['pin']} is not in the clone; "
                        f"re-pin the member to a commit on origin and run store commit; done: {done}", 3)
                raise NativeStoreRefusal(
                    f"{member['name']} covering ref {covered_by} cannot be fetched from origin; done: {done}", 3)
        for number, layer in enumerate(layers, 1):
            _apply_layer(path, member, number, layer, materialized)
        if _store_git(path, "cat-file", "-e", f"{member['pin']}^{{commit}}", check=False).returncode:
            # An existing clone holds only what it last fetched, so a pin another workspace recorded since is fetched
            # here. A root pull may fetch it on the side (git's on-demand submodule fetch), but not on the first pull
            # from a root that had no .gitmodules, and never with fetch.recurseSubmodules=false. Every branch of origin
            # is named explicitly, because a clone with a narrowed refspec (a --single-branch clone) never fetches the
            # branch that carries the pin; they land in origin's remote-tracking refs, as a full clone's own fetch puts
            # them (git takes no glob without a destination), and no local branch moves. Never by sha: origin
            # can still hold a commit no branch reaches (an upstream force-pushed over the pin), and that pin is not
            # served. "cannot be served by origin" below is then true, because origin was asked; a fetch that could
            # not reach origin says so here.
            fetched = _store_git(path, "fetch", "-q", "origin", "+refs/heads/*:refs/remotes/origin/*", check=False)
            if fetched.returncode:
                done = ", ".join(item["name"] for item in materialized) or "none"
                reason = (fetched.stderr or "").strip().splitlines()[:1]
                raise NativeStoreRefusal(
                    f"{member['name']} pin {member['pin']} is not in the clone and origin could not be asked"
                    f" ({reason[0] if reason else 'git fetch failed'}); done: {done}", 3)
        checkout = _store_git(path, "checkout", "--detach", member["pin"], check=False)
        if checkout.returncode and layers:
            done = ", ".join(item["name"] for item in materialized) or "none"
            raise NativeStoreRefusal(
                f"full_mode_layer_does_not_carry_pin: {member['name']} pin {member['pin']} is not in its layers or "
                f"on {member['remote']}; done: {done}", 3)
        if checkout.returncode:
            done = ", ".join(item["name"] for item in materialized) or "none"
            raise NativeStoreRefusal(
                f"{member['name']} pin {member['pin']} cannot be served by origin; done: {done}", 3
            )
        branch, why = _land_on_upstream_branch(path, member)
        row = {"name": member["name"], "pin": member["pin"], "head": _store_git(path, "rev-parse", "HEAD").stdout.strip(),
               "branch": branch, "path": str(path)}
        if branch is None:
            row["detached"] = why
        materialized.append(row)
    # The root's own files first: a --no-checkout clone gets its committed index back here, so the registration below
    # sees every member's gitlink there too, the same as a normal clone.
    _restore_root_files(root)
    # Registered only where the root's index holds the member's gitlink: init and every plain `git submodule` verb
    # match paths against the index, and registering a path the index lacks would only fail the verb after its work
    # was done. And only where the root carries a `.gitmodules` at all: init registers each member from that file, so a
    # root whose members are bare gitlinks (none committed) has nothing to register from and git would print "No url
    # found" once per member on a materialize that succeeded. The next `store commit` writes the file and registers.
    if not full and not has_foreign_gitmodules(root) and (root / ".gitmodules").is_file():
        _register_submodules(root, [m["path"] for m in members
                                    if _store_git(root, "ls-files", "-s", "--", m["path"]).stdout.startswith("160000 ")])
    return materialized


def _restore_root_files(root: Path) -> None:
    """Give a root cloned with `--no-checkout` its own committed files (grip.toml, .gitinclude, .gitmodules).

    Materialize reads the spec from HEAD and populates the members, but never wrote the root's own files, so the next
    `store commit` worked from no grip.toml: it renamed the workspace to the clone's directory, dropped `[approvals]`,
    and staged `.gitinclude` as deleted. Only a root with NO index file is filled: a `--no-checkout` clone has none,
    while an index the operator emptied (`git rm -r --cached .`) is still a file, and is their staged work. And only
    the files that are absent are written, so a file already on disk is never replaced and never fails the verb."""
    if _store_git(root, "rev-parse", "-q", "--verify", "HEAD", check=False).returncode:
        return
    index = Path(_store_git(root, "rev-parse", "--git-path", "index").stdout.strip())
    if (index if index.is_absolute() else root / index).exists():
        return
    _store_git(root, "read-tree", "HEAD")
    absent = []
    for line in _store_git(root, "ls-files", "-s", "-z").stdout.split("\0"):
        if not line:
            continue
        meta, path = line.split("\t", 1)
        if not meta.startswith("160000 ") and not os.path.lexists(root / path):
            absent.append(path)
    if absent:
        _store_git(root, "checkout-index", "--", *absent)


@_refuses_moved_workspace
def _native_store_migrate(root: Path, *, dry_run: bool = False) -> dict[str, object]:
    """Move the alpha ``.grip/.git`` HEAD into one native root commit.

    The alpha history is deliberately retained, not replayed: a migration is a
    boundary between two store formats, and a copied history would claim that
    its old tree objects were native workspace commits.  Read the alpha HEAD
    before creating the root repository, then rename that store only after the
    native commit is durable.
    """
    legacy = root / ".grip" / ".git"
    if not legacy.is_dir():
        raise NativeStoreRefusal("no alpha .grip/.git store to migrate", 4)
    if (root / ".git").exists() or (root / "grip.toml").exists():
        raise NativeStoreRefusal("native store already exists; refusing to overwrite it", 4)

    alpha_head = _store_git(legacy.parent, "rev-parse", "HEAD", check=False)
    if alpha_head.returncode:
        raise NativeStoreRefusal("alpha store has no HEAD snapshot", 4)
    alpha_sha = alpha_head.stdout.strip()
    states = grip_mod._read_repo_state(root, alpha_sha)
    if not states:
        raise NativeStoreRefusal("alpha HEAD has no member pins", 4)

    planned: dict[str, str] = {}
    for name, state in sorted(states.items()):
        pin = state.get("commit", "")
        path = root / name
        if not isinstance(pin, str) or len(pin) != 40:
            raise NativeStoreRefusal(f"{name} alpha snapshot has no valid pin", 4)
        # Tracked changes only, as at store commit: migration records each member's HEAD, and
        # an untracked file cannot be in a pin.
        if _store_git(path, "status", "--porcelain", "--untracked-files=no").stdout.strip():
            raise NativeStoreRefusal(f"{name} is dirty; commit or stash changes first", 3)
        remote = _store_git(path, "remote", "get-url", "origin", check=False)
        if remote.returncode:
            raise NativeStoreRefusal(f"{name} has no origin remote", 4)
        if _url_has_credentials(remote.stdout.strip()):
            raise _credential_refusal(name)
        fetched = _store_git(path, "fetch", "origin", check=False)
        if fetched.returncode:
            raise NativeStoreRefusal(f"{name} cannot fetch origin", 5)
        # The branch the member is ON, read by the same helper init records it with, so the pin
        # is checked against the upstream init would write (`origin/core/main`, not a literal).
        _ref, upstream = _infer_member_branch(path)
        if gitops.is_ancestor(path, pin, upstream) is not True:
            raise NativeStoreRefusal(
                f"{name} pin {pin} is not on {upstream}; {_push_or_switch(name, 'migrate')}", 3)
        planned[name] = pin

    if dry_run:
        return {"status": "dry-run", "alpha_head": alpha_sha, "members": planned}

    _native_store_init(root)
    members = _native_members(root)
    by_name = {member["name"]: member for member in members}
    missing = sorted(set(planned) - set(by_name))
    if missing:
        raise NativeStoreRefusal(f"alpha member(s) not found at root: {', '.join(missing)}", 4)
    migrated = [{**member, "pin": planned[member["name"]]} for member in members if member["name"] in planned]
    _write_native_members(root, migrated)
    _store_git(root, "add", "grip.toml")
    for member in migrated:
        _store_git(root, "update-index", "--add", "--cacheinfo", f"160000,{member['pin']},{member['path']}")
    _store_git(root, "-c", "user.name=gr2", "-c", "user.email=gr2@example.invalid", "commit", "-m", f"grip: migrated from alpha store {alpha_sha}")
    shutil.move(str(legacy), str(root / ".grip" / "legacy-store.git"))
    return {
        "status": "migrated",
        "alpha_head": alpha_sha,
        "root_commit": _store_git(root, "rev-parse", "HEAD").stdout.strip(),
        "members": planned,
    }


# THE JSON SHAPES TABLE -- design section 7: "JSON keys come from a
# ``JSON_SHAPES`` table beside each command's renderer". These are the keys the
# store renderers below actually emit, read off each `json.dumps` site.
#
# ONE ENTRY PER KEY PATH, in payload order. A path is dotted from the payload
# root, and `[]` marks an array whose elements share the path's tail --
# `.members[].state` is the `state` key of every element of `members`.
#
# AN ANNOTATION AFTER TWO SPACES CLOSES THE VALUE DOMAIN where this module
# closes it: `enum(...)` for a set of literals chosen here, `map<str,str>` for
# an object keyed by member name. A path with NO annotation is a value whose
# domain is open (a sha, a path, a commit message); no annotation is an honest
# "not a closed set", never an oversight -- so a reader can tell "open" from
# "nobody looked".
#
# THE MARKER IS NOT DUPLICATED HERE. A json item's marker is its VERB's marker
# (dump_api._json_marker), because a promise about a verb's keys cannot be
# stronger than the promise about the verb: while `store status` is may-change,
# so are the keys it emits. An ALIAS MOUNT resolves to its canonical twin for
# that lookup (dump_api._canonical_verb), so the same key path cannot publish two
# different markers depending on which mount a caller reads it through.
#
# ⚠ `store migrate`'s `.members` IS AN OBJECT (name -> pin), not the list the
# other members are -- hence its `map<str,str>` annotation. That is the product's
# own inconsistency, reported rather than smoothed over; the dump says what the
# payload is.
#
# KEYED BY THE VERB UNDER THE GROUP, because a payload does not depend on the
# mount: `app.add_typer(grip_app, name="store")` and
# `app.add_typer(grip_app, name="grip", hidden=True)` are the same callbacks.
# `JSON_SHAPES` below expands this table to every mount, so the hidden alias
# family carries the same shapes instead of a gap a reader has to explain.
_STORE_JSON_SHAPES: dict[str, tuple[str, ...]] = {
    "init": (
        ".status  enum(initialized)",
        ".path",
        ".store  enum(native)",
    ),
    "commit": (
        ".status  enum(committed,unchanged)",
        ".root_commit",
        ".layered[]",
    ),
    # The hidden alias of `store commit` (section 5), so it emits commit's shape.
    "snapshot": (
        ".status  enum(committed,unchanged)",
        ".root_commit",
        ".layered[]",
    ),
    "check": (
        ".status  enum(checked)",
        ".members[].name",
        ".members[].pin",
        ".members[].upstream",
        ".members[].state  enum(upstream,layer)",
    ),
    "push": (
        ".status  enum(pushed)",
        ".root_branch",
        ".root_commit",
        ".shadow",
        ".member_refs[].name",
        ".member_refs[].pin",
        ".member_refs[].ref",
        ".origin_recorded  bool",
        ".landed_by_another  bool",
        ".origin_head",
        ".members[].name",
        ".members[].pin",
        ".members[].upstream",
        ".members[].state  enum(upstream,layer,unchecked)",
        ".recurse  enum(check,on-demand,none)",
        ".recursed[].name",
        ".recursed[].pin",
        ".recursed[].action  enum(same-repo,covered,pushed)",
        ".unchecked[]",
        ".snapshot",
        ".allow_rewind[]",
        ".rewound[].name",
        ".rewound[].kind  enum(rewind,rewrite)",
        ".rewound[].old",
        ".rewound[].new",
        ".rewound_record",
        ".notes[]",
    ),
    "status": (
        ".status  enum(status)",
        ".members[].name",
        ".members[].pin",
        ".members[].gitlink",
        ".members[].head",
        ".members[].state  enum(upstream,layer,stale,missing,unpinned,cannot-measure)",
        ".root.state  enum(clean,dirty)",
        ".root.porcelain",
    ),
    "materialize": (
        ".status  enum(materialized)",
        ".members[].name",
        ".members[].pin",
        ".members[].head",
    ),
    "migrate": (
        ".status  enum(dry-run,migrated)",
        ".alpha_head",
        ".root_commit",
        ".members  map<str,str>",
    ),
    "migrate-reviews": (
        ".receipt",
        ".rows[].old_id",
        ".rows[].new_id",
        ".rows[].ref",
        ".rows[].status  enum(created,present,refused)",
        ".rows[].reason",
    ),
    "log": (
        ".entries[].commit",
        ".entries[].message",
        ".entries[].pins[].name",
        ".entries[].pins[].before",
        ".entries[].pins[].after",
    ),
    "diff": (
        ".ref_a",
        ".ref_b",
        ".members[].name",
        ".members[].old_pin",
        ".members[].new_pin",
        ".members[].changed",
    ),
    "checkout": (
        ".status  enum(checked-out)",
        ".root_commit",
        ".members[].name",
        ".members[].pin",
        ".members[].head",
    ),
}

#: THE MOUNTS, NAMED ONCE. The FIRST is canonical; the rest are aliases of the
#: same callbacks (see the note above). Both the expansion below and the dump's
#: marker lookup read this tuple, so a second mount cannot be added to one and
#: missed by the other.
STORE_MOUNTS: tuple[str, ...] = ("store", "grip")

#: verb path -> key paths, for EVERY mount of this group (see the note above).
JSON_SHAPES: dict[str, tuple[str, ...]] = {
    f"{mount} {verb}": paths
    for mount in STORE_MOUNTS
    for verb, paths in _STORE_JSON_SHAPES.items()
}
# Additional groups declare their shapes beside their own readers.
JSON_SHAPES.update(CHECK_JSON_SHAPES)


#: A launcher may read `<root>/.gr2-slot` (one line, a build name) to choose which gr2 runs in this root.
#: `store init` writes it from this variable and nothing else; unset means no file, as before.
SLOT_ENV = "GR2_SLOT"
SLOT_FILE = ".gr2-slot"


#: A slot name is one plain entry: a letter or digit, then letters, digits, '.', '_' or '-'; no
#: trailing '.', no '..', at most 64 characters. Anything else is refused (an allowlist, not a denylist).
_SLOT_NAME = re.compile(r"[A-Za-z0-9](?:[A-Za-z0-9._-]{0,62}[A-Za-z0-9_-])?")


def _slot_name_refused(value: str) -> bool:
    """True when `value` is not one plain directory entry a launcher can join under slots/."""
    return not _SLOT_NAME.fullmatch(value) or ".." in value


def _write_slot_pointer(root: Path) -> str | None:
    """Write `<root>/.gr2-slot` from GR2_SLOT; return a stderr line when the value is refused.

    A pointer file a launcher may read. Never overwrites an existing file and never writes through
    a symlink, even a dangling one, including one that appears while init runs. A value that is not one plain entry is refused with no file, so
    a launcher joining `slots/<name>` can only ever land on one child of slots/."""
    value = os.environ.get(SLOT_ENV)
    if value is None:
        return None
    if _slot_name_refused(value):
        return f"{SLOT_ENV} {value!r} is not a slot name (a letter or digit, then letters, digits, '.', '_' or '-'; no trailing '.' or '..'; at most 64); no {SLOT_FILE} written"
    # One open both checks and creates, so a second init racing on the same root, or a link
    # planted after any check, cannot be written through: O_EXCL fails on any existing entry,
    # a dangling symlink included.
    # The store is already on disk here, so a pointer that cannot be written is one stderr line,
    # never a traceback or exit 1.
    unwritten = f"{SLOT_ENV} {value!r}: could not write {SLOT_FILE} ({{}}); the store is initialized, with no pointer"
    try:
        fd = os.open(root / SLOT_FILE, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o644)
    except FileExistsError:
        return None
    except OSError as exc:  # mut:openerr
        return unwritten.format(exc.strerror or exc)
    try:
        with os.fdopen(fd, "w") as slot:
            slot.write(value + "\n")  # mut:slotwrite
    except OSError as exc:  # mut:writeerr
        # O_EXCL made this entry ours, and an existing pointer is never touched again, so a
        # partial one would stay for good: remove it.
        try:
            os.unlink(root / SLOT_FILE)  # mut:unlink
        except OSError:
            pass
        return unwritten.format(exc.strerror or exc)
    return None


@grip_app.command("init")
def grip_init_cmd(
    workspace_root: Path | None = typer.Argument(None),
    member_paths: list[str] | None = typer.Option(
        None,
        "--member",
        help=(
            "Declare a member checkout by its path relative to the root (repeatable). Named "
            "paths win over the root's own spec and over sibling discovery; a named path that "
            "is not a checkout refuses the verb."
        ),
    ),
    clone_values: list[str] | None = typer.Option(
        None,
        "--clone",
        help=(
            "Declare a member from a url: NAME=URL clones it at <root>/NAME and records it "
            "(repeatable). The root is created when it does not exist."
        ),
    ),
    ref_values: list[str] | None = typer.Option(
        None,
        "--ref",
        help=(
            "With --mode full, the branch a --clone member is brought in on: NAME=BRANCH (repeatable). "
            "Without it, the remote's HEAD branch."
        ),
    ),
    mode: Optional[str] = typer.Option(
        None,
        "--mode",
        help=(
            'The workspace mode of a new store: "compat" (the default) or "full". Full makes the root '
            "a git repository on branch main with no grip.toml. Inside it, each member is checked out under "
            "<member>.griplink, holding the member's own commit as the gitlink, and <member> links to that "
            "checkout. A pin need not be on a remote. "
            "A grip.toml that declares another mode, or an existing store in "
            "another mode (no mode line is compat), is refused."
        ),
    ),
    remote: Optional[str] = typer.Option(
        None, "--remote", metavar="ADDRESS", help="With --mode full: the address of the root's own repository, named origin; "
        "gr2 push sends the root there"
    ),
    root: Optional[Path] = STORE_ROOT_OPTION,
    json_output: bool = typer.Option(False, "--json", help="Emit machine-readable JSON"),
) -> None:
    """Initialize a native store at cwd or the supplied root."""
    root = _store_root(root, workspace_root)
    if mode is not None and mode not in workspace_mode.MODES:
        typer.echo(f'--mode must be "compat" or "full", got {mode!r}', err=True)
        raise typer.Exit(code=2)
    if ref_values and mode != "full":
        typer.echo("--ref NAME=BRANCH goes with --mode full; for another store, gr2 store add NAME=URL --ref BRANCH",
                   err=True)
        raise typer.Exit(code=2)
    from . import root_verbs

    if root_verbs._is_git_root(root) and (root_verbs._has_stook(root) or root_verbs._has_griplink_gitlink(root)):
        # An existing full-mode root: init does not switch a workspace's mode, and a second full init changes nothing.
        if mode != "full" or member_paths or clone_values or ref_values or remote is not None:
            typer.echo(f"{root} is a full-mode workspace root; init does not switch a workspace's mode, and members "
                       "are added with gr2 add <url>", err=True)
            raise typer.Exit(code=4)
        typer.echo(f"{root} is already a full-mode workspace root")
        return
    from .grip import _is_native_workspace

    if mode == "full" and not _is_native_workspace(root):
        # A new full-mode root is a griplink root (section 13); an existing store keeps its own engine below, which
        # refuses a mode switch by name.
        _griplink_init(root, member_paths=member_paths, clone_values=clone_values, ref_values=ref_values,
                       json_output=json_output, remote=remote)
        return
    if remote is not None:
        typer.echo("--remote goes with --mode full on a new root", err=True)
        raise typer.Exit(code=2)
    try:
        clones = _parse_clone_values(clone_values) if clone_values else None
        hook_states = _native_store_init(root, member_paths=member_paths, clones=clones, mode=mode)
        slot_problem = _write_slot_pointer(root)
    except NativeStoreRefusal as exc:
        typer.echo(str(exc), err=True)
        raise typer.Exit(code=exc.code)
    except RuntimeError as exc:
        # Section 5's exit table has no 1: 0 ok, 2 usage, 3 coverage-or-cleanliness,
        # 4 inconsistent-or-beta, 5 cannot measure. A residual RuntimeError is a verb that
        # could not COMPLETE, which is the 5 row, and it is prefixed so a raw git message
        # cannot read as a contract refusal (an unaudited backstop is the one that will
        # fire).
        typer.echo(f"{STORE_INCOMPLETE_PREFIX}{exc}", err=True)
        raise typer.Exit(code=5)
    if json_output:
        typer.echo(json.dumps({"status": "initialized", "path": str(root), "store": "native"}))
    else:
        typer.echo(f"Initialized git-native store at {root}")
    # stderr in both modes, so neither stdout contract moves
    if slot_problem:
        typer.echo(slot_problem, err=True)
    for line in store_hooks.hook_problems(root, hook_states):
        typer.echo(line, err=True)
    for line in store_hooks.gitmodules_problems(root):
        typer.echo(line, err=True)
    return


@grip_app.command("add")
def grip_add_cmd(
    value: str = typer.Argument(..., help="NAME=URL: clone URL at <root>/NAME and record it as a member."),
    ref: Optional[str] = typer.Option(None, "--ref", help="The branch to clone and record (default: the remote's HEAD)."),
    root: Optional[Path] = STORE_ROOT_OPTION,
) -> None:
    """Add one member to an existing store; `store commit` then records it in the root."""
    root = _store_root_upward(root, "add", "git add")
    try:
        if ref is not None:
            name_rules.git_ref(ref, "--ref")
        ((name, url),) = _parse_clone_values([value], label="store add NAME=URL values")
        member = _native_store_add(root, name, url, ref)
    except ValueError as exc:
        typer.echo(str(exc), err=True)
        raise typer.Exit(code=2)
    except NativeStoreRefusal as exc:
        typer.echo(str(exc), err=True)
        raise typer.Exit(code=exc.code)
    typer.echo(f"Added {member['name']} at {member['pin']} ({member['ref']}); run store commit to record it")
    for line in store_hooks.gitmodules_problems(root):
        typer.echo(line, err=True)
    return


@grip_app.command("commit")
def grip_commit_cmd(
    message: str = typer.Option(..., "--message", "-m", help="Message for the root commit that records the member pins"),
    root: Optional[Path] = STORE_ROOT_OPTION,
    json_output: bool = typer.Option(False, "--json", help="Emit machine-readable JSON"),
    allow_rewind: bool = typer.Option(
        False, "--allow-rewind", help="Record a member pin that is behind the one already recorded"
    ),
) -> None:
    """Record member pins in the root git tree.

    A pin some remote has is recorded as a gitlink. In full mode a pin no remote has is also recorded: the
    commits its upstream lacks are carried as a layer in the member's record, so `store push` and a clone
    plus `store materialize` rebuild it on another machine without pushing the member.
    """
    root = _store_root_upward(root, "commit", "git commit")
    layered: list[str] = []
    notes: list[str] = []
    try:
        committed = _native_store_commit(root, message, layered, allow_rewind=allow_rewind, notes=notes)
    except NativeStoreRefusal as exc:
        typer.echo(str(exc), err=True)
        raise typer.Exit(code=exc.code)
    except RuntimeError as exc:
        # Section 5's exit table has no 1: 0 ok, 2 usage, 3 coverage-or-cleanliness,
        # 4 inconsistent-or-beta, 5 cannot measure. A residual RuntimeError is a verb that
        # could not COMPLETE, which is the 5 row, and it is prefixed so a raw git message
        # cannot read as a contract refusal (an unaudited backstop is the one that will
        # fire).
        typer.echo(f"{STORE_INCOMPLETE_PREFIX}{exc}", err=True)
        raise typer.Exit(code=5)
    if json_output:
        root_commit = _store_git(root, "rev-parse", "HEAD").stdout.strip()
        typer.echo(json.dumps({"status": "committed" if committed else "unchanged", "root_commit": root_commit, "layered": layered}))
    elif not committed:
        typer.echo(STORE_COMMIT_UNCHANGED)
    else:
        _echo_layered(root, layered)
    for line in notes:
        typer.echo(line, err=True)


@grip_app.command("check")
def grip_check_cmd(
    root: Optional[Path] = STORE_ROOT_OPTION,
    json_output: bool = typer.Option(False, "--json", help="Emit machine-readable JSON"),
) -> None:
    """Verify root gitlinks and member coverage against live upstreams."""
    root = _store_root(root)
    try:
        members = _native_store_check(root)
    except NativeStoreRefusal as exc:
        typer.echo(str(exc), err=True)
        raise typer.Exit(code=exc.code)
    except RuntimeError as exc:
        # Section 5's exit table has no 1: 0 ok, 2 usage, 3 coverage-or-cleanliness,
        # 4 inconsistent-or-beta, 5 cannot measure. A residual RuntimeError is a verb that
        # could not COMPLETE, which is the 5 row, and it is prefixed so a raw git message
        # cannot read as a contract refusal (an unaudited backstop is the one that will
        # fire).
        typer.echo(f"{STORE_INCOMPLETE_PREFIX}{exc}", err=True)
        raise typer.Exit(code=5)
    if json_output:
        typer.echo(json.dumps({"status": "checked", "members": members}))
    else:
        typer.echo(f"Checked {len(members)} member(s)")


@grip_app.command("push")
def grip_push_cmd(
    to: str | None = typer.Option(
        None, "--to", help="Record this URL or path as the root's origin when it has none, then push"),
    atomic: bool = typer.Option(
        False, "--atomic", help="Also push the same-repo members' refs (members whose origin is the root's) in the same atomic push "
             "as the branch and its shadow: all move, or none"),
    recurse: str = typer.Option(
        "check", "--recurse", help="A member pin its upstream does not cover: check (refuse, exit 3), on-demand (push "
                                   "the member from its clone first) or none (skip coverage; the fence still runs)"),
    snapshot: bool = typer.Option(False, "--snapshot", help="Make the store commit first, then push it"),
    allow_rewind: list[str] = typer.Option(
        [], "--allow-rewind", help="A member whose pin may move backwards (repeatable); must name a member"),
    root: Optional[Path] = STORE_ROOT_OPTION,
    json_output: bool = typer.Option(False, "--json", help="Emit machine-readable JSON"),
) -> None:
    """Check, then push the root branch and its shadow in one atomic push; --atomic adds same-repo member refs."""
    root = _store_root(root)
    notes: list[str] = []
    commit_notes: list[str] = []

    def say_notes(refused: bool = False) -> None:
        # Under --json a success carries its notes in the payload, so stderr stays empty for a reader that takes stdout
        # and stderr together. A refusal prints no payload, and its own text is already on stderr, so its notes go
        # there too: what the push changed before it was refused (a fetch line added) is never silent.
        if not json_output or refused:
            for line in commit_notes:
                typer.echo(line, err=True)
            for note in notes:
                typer.echo(f"gr2: {note}", err=True)

    try:
        payload = _native_store_push(root, to, atomic, recurse, snapshot, allow_rewind, notes, commit_notes)
    except NativeStoreRefusal as exc:
        say_notes(refused=True)
        typer.echo(str(exc), err=True)
        raise typer.Exit(code=exc.code)
    except RuntimeError as exc:
        # Section 5's exit table has no 1: 0 ok, 2 usage, 3 coverage-or-cleanliness,
        # 4 inconsistent-or-beta, 5 cannot measure. A residual RuntimeError is a verb that
        # could not COMPLETE, which is the 5 row, and it is prefixed so a raw git message
        # cannot read as a contract refusal (an unaudited backstop is the one that will
        # fire).
        say_notes(refused=True)
        typer.echo(f"{STORE_INCOMPLETE_PREFIX}{exc}", err=True)
        raise typer.Exit(code=5)
    say_notes()
    if json_output:
        if commit_notes:
            # The --snapshot commit's note is one text, its lines kept, ahead of the push's own notes.
            payload["notes"] = ["\n".join(commit_notes), *payload["notes"]]
        typer.echo(json.dumps(payload))
    else:
        if payload["snapshot"]:
            typer.echo(f"Committed {payload['snapshot']} (--snapshot)")
        for entry in payload["recursed"]:
            if entry["action"] == "pushed":
                typer.echo(f"Pushed member {entry['name']} at {entry['pin']}")
        typer.echo(f"Pushed root {payload['root_branch']} at {payload['root_commit']}")
        if payload["unchecked"]:
            typer.echo(f"Coverage not checked (--recurse=none): {', '.join(payload['unchecked'])}")
        if payload["landed_by_another"]:
            typer.echo("Another push landed the same refs first; origin holds every ref at its target")


def _store_status_line(member: dict) -> str:
    """One member, at a glance, in a fixed order: branch, head, pin (short shas), ahead, behind, dirty. `-` is a
    detached HEAD or an absent sha; `?` is a count that could not be measured."""
    def short(sha: object) -> str:
        return str(sha)[:7] if sha else "-"

    def count(value: object) -> str:
        return "?" if value is None else str(value)

    return (f"{member['name']} {member['state']} branch={member.get('branch') or '-'} head={short(member['head'])} "
            f"pin={short(member['pin'])} ahead={count(member.get('ahead'))} behind={count(member.get('behind'))} "
            f"dirty={count(member.get('dirty'))}")


def _compose_document(root: Path) -> dict:
    """The root's grip.toml for a root compose. A root with no grip.toml and no committed spec composes nothing, so
    a verb that reached this point another way (its members given to it) keeps its own outcome."""
    try:
        return _grip_document(root)
    except NativeStoreRefusal:
        return {}


def _compose_members(root: Path) -> list[dict[str, str]]:
    """Each member's name and the working root a verb reads it at, for a root compose. Unreadable members: none."""
    try:
        members = _native_members(root)
    except NativeStoreRefusal:
        return []
    rows = []
    for member in members:
        claimed = _claimed_member_paths(root, members, exclude=member)
        rows.append({"name": member["name"], "path": str(_native_member_working_root(root, member, claimed))})
    return rows


@grip_app.command("status")
def grip_status_cmd(
    root: Optional[Path] = STORE_ROOT_OPTION,
    json_output: bool = typer.Option(False, "--json", help="Emit machine-readable JSON"),
) -> None:
    """Show each member's branch, head, pin, ahead/behind its upstream, and uncommitted entries."""
    root = _store_root(root)
    try:
        members, root_status = _native_store_status(root)
    except NativeStoreRefusal as exc:
        typer.echo(str(exc), err=True)
        raise typer.Exit(code=exc.code)
    except RuntimeError as exc:
        # Section 5's exit table has no 1: 0 ok, 2 usage, 3 coverage-or-cleanliness,
        # 4 inconsistent-or-beta, 5 cannot measure. A residual RuntimeError is a verb that
        # could not COMPLETE, which is the 5 row, and it is prefixed so a raw git message
        # cannot read as a contract refusal (an unaudited backstop is the one that will
        # fire).
        typer.echo(f"{STORE_INCOMPLETE_PREFIX}{exc}", err=True)
        raise typer.Exit(code=5)
    full = _workspace_mode(_grip_document(root)) == "full"
    if json_output:
        typer.echo(json.dumps({"status": "status", "members": members, "root": root_status}))
    else:
        for member in members:
            key = "missing-full" if full and member["state"] == "missing" else member["state"]
            note = STORE_STATUS_NOTES.get(key, "").format(commit=_store_advice(root, "commit"))
            typer.echo(_store_status_line(member) + note)
    # A hook that will not run is a finding, not a pass: said on stderr in both modes so stdout is unchanged.
    for line in store_hooks.hook_problems(root, store_hooks.hook_states(root)):
        typer.echo(line, err=True)
    for line in store_hooks.gitmodules_problems(root):
        typer.echo(line, err=True)
    # A root compose whose dest is missing or stale is named on stderr; status writes nothing.
    for line in root_compose.drift(root, _compose_document(root), _compose_members(root)):
        typer.echo(line, err=True)
    # THE TABLE PRINTS IN EVERY CASE, and the code follows it. A diagnostic that exits 0 on
    # an inconsistency is the silent-success class: the root snapshot a clone would
    # materialize disagrees with its own pin, and a caller that only reads the exit code
    # would take that snapshot as good. 4 outranks 5, and neither outranks the table.
    disagreed = [member for member in members if member["pin"] is None or member["gitlink"] != member["pin"]]
    if disagreed:
        for member in disagreed:
            if member["pin"] is None:
                typer.echo(f"{member['name']}: grip.toml has no pin; run {_store_advice(root, 'commit')} to record one", err=True)
                continue
            typer.echo(_gitlink_disagreement(root, member, member["gitlink"], full), err=True)
        raise typer.Exit(code=4)
    # An undeclared gitlink in the root index is the refusal `check` gives (exit 3), said after the
    # table. It is a measured local fact, so it outranks 5 (a member that could not be measured).
    if root_status["undeclared"]:
        for line in root_status["undeclared"]:
            typer.echo(line, err=True)
        raise typer.Exit(code=3)
    if any(member["state"] == "cannot-measure" for member in members):
        raise typer.Exit(code=5)


@grip_app.command("materialize")
def grip_materialize_cmd(
    root: Optional[Path] = STORE_ROOT_OPTION,
    json_output: bool = typer.Option(False, "--json", help="Emit machine-readable JSON"),
) -> None:
    """Materialize each canonical pin from its declared origin."""
    root = _store_root(root)
    try:
        members = _native_store_materialize(root)
    except NativeStoreRefusal as exc:
        typer.echo(str(exc), err=True)
        raise typer.Exit(code=exc.code)
    except RuntimeError as exc:
        # Section 5's exit table has no 1: 0 ok, 2 usage, 3 coverage-or-cleanliness,
        # 4 inconsistent-or-beta, 5 cannot measure. A residual RuntimeError is a verb that
        # could not COMPLETE, which is the 5 row, and it is prefixed so a raw git message
        # cannot read as a contract refusal (an unaudited backstop is the one that will
        # fire).
        typer.echo(f"{STORE_INCOMPLETE_PREFIX}{exc}", err=True)
        raise typer.Exit(code=5)
    # The root's own composed files (a root AGENTS.md built from members), after every member is in place.
    try:
        composed = root_compose.apply(root, _compose_document(root), members)
    except root_compose.RootComposeRefusal as exc:
        typer.echo(f"gr2 checkout: {exc}", err=True)
        raise typer.Exit(code=exc.code)
    # A plain `git clone` copies no hooks, so a root cloned and materialized ran plain git with none of the store's
    # checks (an unpushed pin committed with exit 0). The same installer `store init` uses: it never writes over
    # another owner's hook or into a core.hooksPath, and reports both. The members are already in place here, so a
    # hook that cannot be written is reported, never a failed verb.
    try:
        hook_lines = store_hooks.hook_problems(root, store_hooks.install_store_hooks(root))
    except OSError as exc:
        hook_lines = [f"hooks: could not be installed ({exc}); run {_store_advice(root, 'materialize')} again to install them"]
    if json_output:
        typer.echo(json.dumps({"status": "materialized", "members": members}))
    else:
        typer.echo(f"Materialized {len(members)} member(s)")
        for member in members:
            if member["branch"] is None:
                typer.echo(
                    f"{member['name']}: left detached at {member['pin'][:12]}: {member['detached']}; "
                    f"to work on a branch: git -C {next_steps._shown(member['path'])} switch -c <branch>",
                    err=True,
                )
    # stderr in both modes, so neither stdout contract moves
    for line in [*composed, *hook_lines]:
        typer.echo(line, err=True)


@grip_app.command("migrate", hidden=True)
def grip_migrate_cmd(
    dry_run: bool = typer.Option(False, "--dry-run", help="Print the alpha-to-native plan without writing"),
    root: Optional[Path] = STORE_ROOT_OPTION,
    json_output: bool = typer.Option(False, "--json", help="Emit machine-readable JSON"),
) -> None:
    """Convert alpha .grip/.git HEAD into one native root commit."""
    root = _store_root(root)
    try:
        payload = _native_store_migrate(root, dry_run=dry_run)
    except NativeStoreRefusal as exc:
        typer.echo(str(exc), err=True)
        raise typer.Exit(code=exc.code)
    except RuntimeError as exc:
        # Section 5's exit table has no 1: 0 ok, 2 usage, 3 coverage-or-cleanliness,
        # 4 inconsistent-or-beta, 5 cannot measure. A residual RuntimeError is a verb that
        # could not COMPLETE, which is the 5 row, and it is prefixed so a raw git message
        # cannot read as a contract refusal (an unaudited backstop is the one that will
        # fire).
        typer.echo(f"{STORE_INCOMPLETE_PREFIX}{exc}", err=True)
        raise typer.Exit(code=5)
    if json_output:
        typer.echo(json.dumps(payload))
    elif dry_run:
        typer.echo(f"Would migrate alpha {payload['alpha_head']} with {len(payload['members'])} member(s)")
    else:
        typer.echo(f"Migrated alpha {payload['alpha_head']} to root {payload['root_commit']}")


@grip_app.command("migrate-reviews", hidden=True)
def grip_migrate_reviews_cmd(
    root: Optional[Path] = typer.Argument(None, help="The native store root whose pinned reviews to migrate"),
    root_option: Optional[Path] = STORE_ROOT_OPTION,
    json_output: bool = typer.Option(False, "--json", help="Emit machine-readable JSON"),
) -> None:
    """Give every legacy pinned review a field tree twin at the v1 ref; legacy refs stay as they are."""
    # The positional keeps its contract name `root` (cli.api: `arg store migrate-reviews root`); -C binds beside it.
    if root_option is None and root is None:
        typer.echo("Missing argument 'ROOT': name the native store root, or -C <root>", err=True)
        raise typer.Exit(code=2)
    root = _store_root(root_option, root)
    try:
        receipt, rows = grip_mod.migrate_review_binds(root)
    except grip_mod.GripCorruptError as exc:
        typer.echo(f"refused: {exc}", err=True)
        raise typer.Exit(code=4)
    except grip_mod.GripStoreMissing as exc:  # the wrong place, as `store add -C <member>`
        typer.echo(f"refused: {exc}", err=True)
        raise typer.Exit(code=4)
    except grip_mod.GripInitError as exc:
        typer.echo(f"refused: {exc}", err=True)
        raise typer.Exit(code=5)
    if json_output:
        typer.echo(json.dumps({"receipt": str(receipt), "rows": rows}))
    else:
        for row in rows:
            if row["status"] == "refused":
                typer.echo(f"refused: {row['old_id']}: {row['reason']}", err=True)
            else:
                typer.echo(f"{row['status']}: {row['old_id']} -> {row['new_id']}")
        typer.echo(f"receipt: {receipt}")
    if any(row["status"] == "refused" for row in rows):
        raise typer.Exit(code=4)


@grip_app.command("snapshot", hidden=True)
def grip_snapshot_cmd(
    message: str = typer.Option(..., "--message", "-m", help="Snapshot message"),
    root: Optional[Path] = STORE_ROOT_OPTION,
    json_output: bool = typer.Option(False, "--json", help="Emit machine-readable JSON"),
    allow_rewind: bool = typer.Option(
        False, "--allow-rewind", help="Record a member pin that is behind the one already recorded"
    ),
) -> None:
    """Hidden alias of `store commit` (design section 5), removed at beta.

    ⚠ THIS IS A BEHAVIOUR CHANGE, NOT A RENAME (ported 2026-09-28). The verb used to be a
    separate command with four flags commit does not have (--repos, --type, --sprint,
    --overlay-dir), an optional message where commit requires one, and a DIFFERENT
    IMPLEMENTATION: it wrote the alpha `.grip` store through grip_mod.grip_init /
    grip_snapshot, which is the format section 6's `store migrate` exists to convert away
    from. So it was a live writer of the retired format, and an alias that acquires its own
    semantics is how a `may-change` row becomes permanent by accident.

    Section 5 line 100 makes it an alias of `store commit`, so it now makes the native root
    commit and carries only commit's flags. This UNWIRES the verb; it does not delete the
    alpha writer, because `store migrate` (section 6a) reads that store and is a later step.
    """
    root = _store_root(root)
    layered: list[str] = []
    notes: list[str] = []
    try:
        committed = _native_store_commit(root, message, layered, allow_rewind=allow_rewind, notes=notes)
    except NativeStoreRefusal as exc:
        typer.echo(str(exc), err=True)
        raise typer.Exit(code=exc.code)
    except RuntimeError as exc:
        typer.echo(f"{STORE_INCOMPLETE_PREFIX}{exc}", err=True)
        raise typer.Exit(code=5)
    root_commit = _store_git(root, "rev-parse", "HEAD").stdout.strip()
    if json_output:
        typer.echo(json.dumps({"status": "committed" if committed else "unchanged", "root_commit": root_commit, "layered": layered}))
    elif not committed:
        typer.echo(STORE_COMMIT_UNCHANGED)
    else:
        typer.echo(f"grip snapshot {root_commit[:12]}")
        _echo_layered(root, layered)
    for line in notes:
        typer.echo(line, err=True)


@grip_app.command("log", hidden=True)
def grip_log_cmd(
    max_count: int = typer.Option(10, "--max-count", "-n", help="Max entries to show"),
    root: Optional[Path] = STORE_ROOT_OPTION,
    json_output: bool = typer.Option(False, "--json", help="Emit machine-readable JSON"),
) -> None:
    """The root's commit history, with the pins each commit recorded (design section 5).

    Section 5 line 99 puts `log` in the same row as diff and checkout -- "`log` is the root's
    `git log` with pins per commit" -- so it acts on the root (-C, else the cwd) like every other verb in the
    group, and its entries are native: a root `commit`, its `message`, and the `pins` that
    changed.

    ⚠ IT CARRIED A LIVE ALPHA READER UNTIL 2026-09-28.
    A positional `workspace_root` sent the verb to `_read_snapshot_index`
    (`.grip/snapshots/index.json`) and printed rows keyed `id`, the alpha shape, while the
    no-argument branch was already native. `diff` had been ported off that same index in the
    SAME RANGE, so this was the same defect surviving in the one verb the port did not reach: a
    verb with two branches that answer different questions presents as ported whenever a
    caller happens to use the branch that was ported.
    """
    root = _store_root(root)
    try:
        entries = _native_store_log(root, max_count)
    except NativeStoreRefusal as exc:
        typer.echo(str(exc), err=True)
        raise typer.Exit(code=exc.code)
    except RuntimeError as exc:
        typer.echo(f"{STORE_INCOMPLETE_PREFIX}{exc}", err=True)
        raise typer.Exit(code=5)
    if json_output:
        typer.echo(json.dumps({"entries": entries}))
        return
    for entry in entries:
        typer.echo(f"{entry['commit']} {entry['message']}")


@grip_app.command("diff", hidden=True)
def grip_diff_cmd(
    ref_a: str = typer.Argument(None, help="First root commit (default: HEAD~1)"),
    ref_b: str = typer.Argument(None, help="Second root commit (default: HEAD)"),
    root: Optional[Path] = STORE_ROOT_OPTION,
    json_output: bool = typer.Option(False, "--json", help="Emit machine-readable JSON"),
) -> None:
    """Pin changes between two root commits (design section 5).

    Section 5 line 99: "`diff` is pin changes between two root commits", and the row's
    stability is "as `materialize`". It acts on the root (-C, else the cwd), like every other verb in the group:
    the old signature took a positional `workspace_root` and read the alpha snapshot index,
    so calling it the way the row describes failed on a missing argument before reaching any
    of this (measured 2026-09-28: `store diff HEAD~1 HEAD --json` on the base exited 2 with
    "Missing argument 'ref_b'").
    """
    root = _store_root(root)
    a = ref_a or "HEAD~1"
    b = ref_b or "HEAD"
    try:
        members = _native_store_diff(root, a, b)
    except NativeStoreRefusal as exc:
        typer.echo(str(exc), err=True)
        raise typer.Exit(code=exc.code)
    except RuntimeError as exc:
        typer.echo(f"{STORE_INCOMPLETE_PREFIX}{exc}", err=True)
        raise typer.Exit(code=5)
    if json_output:
        typer.echo(json.dumps({"ref_a": a, "ref_b": b, "members": members}))
    else:
        for member in members:
            marker = "*" if member["changed"] else " "
            typer.echo(f"{marker} {member['name']} {member['old_pin']} -> {member['new_pin']}")


@grip_app.command("checkout", hidden=True)
def grip_checkout_cmd(
    ref: str = typer.Argument(..., help="Root commit to materialize the members at"),
    root: Optional[Path] = STORE_ROOT_OPTION,
    json_output: bool = typer.Option(False, "--json", help="Emit machine-readable JSON"),
) -> None:
    """Materialize the members at a root commit (design section 5).

    Section 5 line 99: "`checkout` is `materialize` at a commit", and its stability is "as
    `materialize`" -- so it INHERITS that verb's guarantees (a member whose origin cannot
    serve the pin refuses at 3 naming the member and the pin; earlier members report as done
    rather than leaving a silent partial tree) and defines no second materialization path. It
    delegates to the same helper materialize uses for exactly that reason.
    """
    root = _store_root_upward(root, "checkout", "git checkout")
    try:
        resolved, members = _native_store_checkout(root, ref)
    except NativeStoreRefusal as exc:
        typer.echo(str(exc), err=True)
        raise typer.Exit(code=exc.code)
    except RuntimeError as exc:
        typer.echo(f"{STORE_INCOMPLETE_PREFIX}{exc}", err=True)
        raise typer.Exit(code=5)
    if json_output:
        typer.echo(json.dumps({"status": "checked-out", "root_commit": resolved, "members": members}))
    else:
        for member in members:
            typer.echo(f"{member['name']} -> {member['pin']}")


# ---------------------------------------------------------------------------
# gr config
# ---------------------------------------------------------------------------


@config_cli_app.command("apply")
def config_apply_cmd(
    base_path: Path = typer.Argument(..., help="Path to base TOML config file"),
    overlay_dir: str = typer.Option(
        "",
        "--overlay-dir",
        help="Overlay directory (default: sibling overlay/)",
    ),
    json_output: bool = typer.Option(False, "--json", help="Emit machine-readable JSON"),
) -> None:
    """Materialize TOML base into JSON runtime overlay."""
    base_path = base_path.resolve()
    if not base_path.is_file():
        typer.echo(f"base config file not found: {base_path}", err=True)
        raise typer.Exit(code=1)
    overlay = Path(overlay_dir).resolve() if overlay_dir else base_path.parent / "overlay"
    result = config_mod.config_apply(base_path, overlay)
    if json_output:
        typer.echo(json.dumps(result))
    else:
        typer.echo(f"Applied {base_path.name} -> {overlay / (base_path.stem + '.json')}")


@config_cli_app.command("show")
def config_show_cmd(
    base_path: Path = typer.Argument(..., help="Path to base TOML config file"),
    overlay_dir: str = typer.Option("", "--overlay-dir", help="Overlay directory"),
    key: str = typer.Option("", "--key", "-k", help="Dotted key path (e.g. agents.opus.model)"),
    strict: bool = typer.Option(False, "--strict", help="Fail if overlay is stale"),
    json_output: bool = typer.Option(False, "--json", help="Emit machine-readable JSON"),
) -> None:
    """Show merged config (overlay-first, base-fallback)."""
    base_path = base_path.resolve()
    if not base_path.is_file():
        typer.echo(f"base config file not found: {base_path}", err=True)
        raise typer.Exit(code=1)
    overlay = Path(overlay_dir).resolve() if overlay_dir else base_path.parent / "overlay"
    try:
        result = config_mod.config_show(
            base_path,
            overlay,
            key=key or None,
            strict=strict,
        )
    except config_mod.BaseStaleError as exc:
        typer.echo(str(exc), err=True)
        raise typer.Exit(code=1)
    if json_output:
        if key:
            typer.echo(json.dumps({"key": key, "value": result}))
        else:
            typer.echo(json.dumps(result))
    else:
        typer.echo(json.dumps(result, indent=2))


@config_cli_app.command("restore", cls=RootOptionalCommand)
def config_restore_cmd(
    workspace_root: Path,
    ref: str = typer.Argument(..., help="Grip commit ref to restore config from"),
    overlay_dir: str = typer.Option("", "--overlay-dir", help="Overlay directory to restore into"),
    json_output: bool = typer.Option(False, "--json", help="Emit machine-readable JSON"),
    root: Optional[Path] = ROOT_OPTION,
) -> None:
    """Restore config overlay from a grip commit snapshot."""
    workspace_root = workspace_root.resolve()
    overlay = Path(overlay_dir).resolve() if overlay_dir else workspace_root / "config" / "overlay"
    result = config_mod.config_restore(workspace_root, ref, overlay)
    if json_output:
        typer.echo(json.dumps({"restored": result}))
    else:
        typer.echo(f"Restored {len(result)} file(s) from {ref[:12]}")
