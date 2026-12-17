"""Git hooks that make a plain `git commit` and `git push` in a native store run the store's own checks.

THE GAP, measured on gr2 2.0.0a8: in a native store a plain `git add <member> && git commit` at the
root records the member's gitlink, but nothing refuses a pin that is not on the member's origin
(`store commit` does), and nothing keeps the `pin` in `grip.toml` level with the gitlink, so the commit
leaves two records of one fact disagreeing. `store init` installed no hooks.

THE SHAPE: two hooks, written by `store init` and by `store materialize`, that call the SAME engine the verbs call
(`_member_coverage`, `_claimed_member_paths`), so a hook and a verb cannot answer one question
differently. There is no new verb and no second implementation.

  pre-commit   every NEW gitlink in the index must be on its member's upstream (refused with the
               verb's own message, "... push it first") and must not move its pin backwards (the verb's
               rewind refusal, naming `gr2 store commit --allow-rewind`); and the `pin` lines of grip.toml are folded to the
               staged gitlinks and staged, so one commit can never carry two disagreeing records. The commit
               is judged by the grip.toml it will CARRY (the staged blob), only the pin lines are rewritten,
               and a fold is refused when grip.toml has unstaged edits (it never rewrites what the user has
               not staged).
  pre-push     every pin at EVERY pushed root commit must be covered, not only the tip. This is the backstop
               for a commit that skipped pre-commit (`--no-verify`, a named limit: a client hook is cooperative).

THE LIMITS, stated here because a hook that overclaims is worse than none:
  * a hook only runs where Git runs it. `core.hooksPath` hides the installed hooks, and a plain `git
    clone` does not copy hooks at all, so `store materialize` installs them in the clone; until it runs,
    `store status` reports both rather than looking healthy. A client hook is cooperative: git skips it
    under `--no-verify`, or when `core.hooksPath` is given for one command (`git -c` or the GIT_CONFIG_*
    environment), which no configured-hooksPath report can see; the store's own verbs are where the rule
    is enforced.
  * a PARTIAL commit (`git commit <paths>`) runs the hook against a temporary `next-index-<pid>.lock`
    index (measured on this host's git), so a fold there leaves the real index disagreeing with HEAD.
    The hook checks coverage in that case and REFUSES a fold, naming the remedy.
  * a partial commit is recognised by the temporary index's FILE NAME (`next-index-`); a caller who points
    GIT_INDEX_FILE at some other temporary index is treated as if it were the real one.
  * not covered here: a dirty member, a credentialed member URL, and the `.gitinclude` allow-list. Those
    stay with `store commit` and `store check`.

A HOOK NEVER OVERWRITES ANOTHER OWNER'S. A hook file carries MARKER on its second line; anything without
it is somebody else's and is left byte for byte, and `store status` names it.

Premium boundary: OSS (grip). Local workspace orchestration over git; no identity, org, or
entitlement semantics.
"""
from __future__ import annotations

import hashlib
import os
import re
import shlex
import subprocess
import sys
import tempfile
import tomllib
from pathlib import Path

from . import gitops
from .keys import member_path_key

MARKER = "# gr2-store-hook v1"
HOOK_NAMES = ("pre-commit", "pre-push")
_ZERO = "0" * 40

#: Git locates repositories through these (one list, in gitops). A hook inherits them, and the member checkouts the
#: engine measures are DIFFERENT repositories, so they are removed before the shared helpers run.
_LOCATING_ENV = gitops.LOCATING_ENV


# ── installing and reporting ─────────────────────────────────────────────────────────────────────


def _git(root: Path, *args: str, env: dict[str, str] | None = None) -> subprocess.CompletedProcess[str]:
    return gitops.run_argv(["git", "-C", str(root), *args], env=env)


def _hooks_dir(root: Path) -> Path:
    git_dir = _git(root, "rev-parse", "--absolute-git-dir")
    base = Path(git_dir.stdout.strip()) if git_dir.returncode == 0 and git_dir.stdout.strip() else root / ".git"
    return base / "hooks"


def hooks_path_override(root: Path) -> str | None:
    """The `core.hooksPath` Git would use instead of `.git/hooks`, or None."""
    value = _git(root, "config", "--get", "core.hooksPath")
    text = value.stdout.strip()
    return text if value.returncode == 0 and text else None


def hook_script(name: str) -> str:
    """The text of one hook: it records the exact interpreter and package root that wrote it, so the hook
    runs THIS gr2 and never whichever `gr` is first on PATH."""
    package_root = Path(__file__).resolve().parents[2]
    return (
        "#!/bin/sh\n"
        f"{MARKER} ({name}): written by `gr2 store init` or `gr2 store materialize`; delete it and rerun either to restore.\n"
        f"PY={shlex.quote(sys.executable)}\n"
        f"PKG={shlex.quote(str(package_root))}\n"
        'if [ ! -x "$PY" ]; then\n'
        '  echo "gr2 store hook: interpreter $PY is missing; run \'gr2 store init\' to reinstall this hook" >&2\n'
        "  exit 1\n"
        "fi\n"
        f'PYTHONPATH="$PKG${{PYTHONPATH:+:$PYTHONPATH}}" exec "$PY" -m gr2.python_cli.store_hooks {name} "$@"\n'
    )


def _occupied(path: Path) -> bool:
    """Is anything at this name? `exists()` follows a symlink and calls a dangling one free, so a link whose
    target is gone would be written over; `lexists` asks about the name itself."""
    return os.path.lexists(path)


def _is_ours(path: Path) -> bool:
    try:
        return MARKER in path.read_text(encoding="utf-8", errors="replace").splitlines()[1]
    except (OSError, IndexError):
        return False


def _recorded_interpreter(path: Path) -> str | None:
    """The interpreter an installed hook will run, read from its own `PY=` line, or None when it cannot be read."""
    try:
        for line in path.read_text(encoding="utf-8", errors="replace").splitlines():
            if line.startswith("PY="):
                words = shlex.split(line[3:])
                return words[0] if words else None
    except (OSError, ValueError):
        return None
    return None


def _write_atomically(path: Path, text: str) -> None:
    """Write beside the target and rename, so a running git never reads half a hook."""
    path.parent.mkdir(parents=True, exist_ok=True)
    descriptor, temporary = tempfile.mkstemp(dir=path.parent, prefix=".hook.")
    try:
        with os.fdopen(descriptor, "w", encoding="utf-8") as handle:
            handle.write(text)
        os.chmod(temporary, 0o755)
        os.replace(temporary, path)
    except BaseException:
        try:
            os.unlink(temporary)
        except OSError:
            pass
        raise


def hook_states(root: Path) -> dict[str, str]:
    """`installed`, `absent`, `foreign` (another owner's file) or `hidden` (core.hooksPath), per hook."""
    if hooks_path_override(root):
        return {name: "hidden" for name in HOOK_NAMES}
    states: dict[str, str] = {}
    for name in HOOK_NAMES:
        path = _hooks_dir(root) / name
        if not _occupied(path):
            states[name] = "absent"
        elif _is_ours(path):
            states[name] = "installed"
        else:
            states[name] = "foreign"
    return states


def install_store_hooks(root: Path) -> dict[str, str]:
    """Install the two hooks where nobody else owns the slot, and report what happened per hook.

    Idempotent: re-running leaves a current hook untouched. A foreign hook, or a `core.hooksPath` that
    would make the install invisible, is reported and never written over."""
    if hooks_path_override(root):
        return {name: "hidden" for name in HOOK_NAMES}
    result: dict[str, str] = {}
    for name in HOOK_NAMES:
        path = _hooks_dir(root) / name
        text = hook_script(name)
        if _occupied(path) and not _is_ours(path):
            result[name] = "foreign"
        elif path.exists() and path.read_text(encoding="utf-8", errors="replace") == text and os.access(path, os.X_OK):
            result[name] = "installed"
        else:
            _write_atomically(path, text)
            result[name] = "installed"
    return result


def hook_problems(root: Path, states: dict[str, str]) -> list[str]:
    """One line per hook that will NOT run the store's checks, for `store init` and `store status`."""
    from . import grip_cli as gc

    lines: list[str] = []
    override = hooks_path_override(root)
    if override:
        lines.append(
            f"hooks: core.hooksPath is set ({override}), so git ignores .git/hooks; the store's checks do "
            "not run on a plain git commit or git push"
        )
        return lines
    entry = f"{shlex.quote(sys.executable)} -m gr2.python_cli.store_hooks"
    for name, state in states.items():
        if state == "foreign":
            lines.append(
                f"hooks: {name} belongs to another owner and was left as it is, so the store's checks do not "
                f"run on it; call `{entry} {name}` from that hook to enable them"
            )
        elif state == "absent":
            lines.append(f"hooks: {name} is not installed; run {gc._store_advice(root, 'materialize')} to install it")
        elif state == "installed":
            interpreter = _recorded_interpreter(_hooks_dir(root) / name)
            if interpreter and not os.access(interpreter, os.X_OK):
                verb = "commit" if name == "pre-commit" else "push"
                lines.append(
                    f"hooks: {name} records interpreter {interpreter}, which is missing, so it refuses every git "
                    f"{verb} until `{gc._store_advice(root, 'materialize')}` (or `{gc._store_advice(root, 'init')}`) rewrites it"
                )
    return lines


def gitmodules_problems(root: Path) -> list[str]:
    """The line that explains why a recursive clone will not fill from grip.toml, for `store init` and `store status`.

    A `.gitmodules` that gr2 did not write is left alone (an adopted superproject's own), and saying nothing would leave
    the recursive-clone gap unexplained."""
    from . import grip_cli as gc

    if not gc.has_foreign_gitmodules(root):
        return []
    return [
        ".gitmodules exists and is not gr2's, so a recursive clone will not fill from grip.toml; "
        "move its entries into grip.toml and remove it, and gr2 will generate it"
    ]


# ── the engine, shared with the verbs ────────────────────────────────────────────────────────────


# The member-path key now lives in keys (one canonical key per kind); the old name stays for its callers.
_git_path = member_path_key


def _refuse_unclaimed_gitlinks(members: list[dict[str, str]], staged: dict[str, str], committed: dict[str, str]) -> None:
    """Refuse (4) a staged gitlink that changed and is not claimed by exactly one member. Pairing goes by `_git_path`,
    which folds `./alpha` and `alpha/` but not every spelling a hand-edited grip.toml can hold (`Alpha` on a
    case-folding filesystem, `./alpha/../alpha`); a changed gitlink no member claims would otherwise skip every check."""
    from . import grip_cli as gc

    paths = [_git_path(member["path"]) for member in members]
    for link, sha in sorted(staged.items()):
        if committed.get(link) == sha:
            continue
        owners = paths.count(link)
        if owners == 0:
            listed = ", ".join(repr(str(member["path"])) for member in members)
            raise gc.NativeStoreRefusal(
                f"the commit changes the gitlink {link!r}, but grip.toml has no member at path {link!r} "
                f"(its member paths are {listed}); fix the member's path in grip.toml, then commit", 4)
        if owners > 1:
            raise gc.NativeStoreRefusal(
                f"the commit changes the gitlink {link!r}, and {owners} members of grip.toml name that path; "
                "give each member its own path, then commit", 4)


def _index_gitlinks(root: Path, index: str | None) -> dict[str, str]:
    env = {**os.environ, "GIT_INDEX_FILE": index} if index else None
    links: dict[str, str] = {}
    for record in _git(root, "ls-files", "-s", "-z", env=env).stdout.split("\0"):
        if "\t" not in record:
            continue
        meta, path = record.split("\t", 1)
        mode, sha, _stage = meta.split()
        if mode == "160000":
            links[path] = sha
    return links


def _head_gitlinks(root: Path) -> dict[str, str]:
    if _git(root, "rev-parse", "--verify", "-q", "HEAD").returncode:
        return {}
    links: dict[str, str] = {}
    for record in _git(root, "ls-tree", "-r", "-z", "HEAD").stdout.split("\0"):
        if "\t" not in record:
            continue
        meta, path = record.split("\t", 1)
        mode, _kind, sha = meta.split()
        if mode == "160000":
            links[path] = sha
    return links


def _scrub_git_env() -> str | None:
    """Remove the variables that aim git at the ROOT, returning the index path (absolute) if one was set."""
    index = os.environ.get("GIT_INDEX_FILE")
    absolute = str(Path(index).resolve()) if index else None
    for key in _LOCATING_ENV:
        os.environ.pop(key, None)
    return absolute


def _offline_hint(code: int) -> str:
    return " (offline? `git commit --no-verify` skips this check and pre-push checks again)" if code == 5 else ""


def _index_toml(root: Path, index: str | None) -> bytes | None:
    """The grip.toml the commit WILL carry (the staged blob) as BYTES, or None when none is staged. Bytes, not
    text, so nothing here rewrites a line ending; whether the working file was edited is git's call (`git diff`)."""
    env = {**os.environ, "GIT_INDEX_FILE": index} if index else None
    shown = gitops.run_argv(["git", "-C", str(root), "show", ":grip.toml"], binary=True, env=env)
    return shown.stdout if shown.returncode == 0 else None


def _members_from(text: str) -> list[dict[str, str]]:
    """The members of a grip.toml TEXT, in the shape the engine's helpers read (`remote` from `remotes.origin`)."""
    from . import grip_cli as gc

    members = tomllib.loads(text).get("members", [])
    if not isinstance(members, list) or not members:
        raise gc.NativeStoreRefusal("grip.toml has no members; run store init against a root that has them", 4)
    result: list[dict[str, str]] = []
    for member in members:
        item = dict(member)
        remotes = item.pop("remotes", {})
        if not isinstance(remotes, dict) or not isinstance(remotes.get("origin"), str):
            raise gc.NativeStoreRefusal(f"{item.get('name', 'member')} has no origin remote", 4)
        item["remote"] = remotes["origin"]
        result.append(item)
    return result


def _fold_pins(text: str, moves: dict[str, tuple[str, str]]) -> str:
    """Rewrite ONLY the `pin = "..."` line of each moved member ({name: (old, new)}); every other byte of the
    document, comments and keys the writer does not emit included, is kept. Refuses (None-safe) when a line cannot
    be found exactly once, so a document this cannot fold is never half-folded."""
    from . import grip_cli as gc

    chunks = re.split(r"(?m)^(?=\[\[members\]\])", text)
    for name, (old, new) in moves.items():
        name_line = re.compile(r"(?m)^name\s*=\s*" + re.escape(gc._toml_str(name)) + r"\s*$")
        pin_line = re.compile(r"(?m)^(pin\s*=\s*)" + re.escape(gc._toml_str(old)) + r"(\s*)$")
        owners = [i for i, chunk in enumerate(chunks) if name_line.search(chunk) and len(pin_line.findall(chunk)) == 1]
        if len(owners) != 1:
            raise gc.NativeStoreRefusal(
                f"cannot fold the pin of {name} into grip.toml by line; run `gr2 store commit` for this change", 4
            )
        chunks[owners[0]] = pin_line.sub(lambda m: m.group(1) + gc._toml_str(new) + m.group(2), chunks[owners[0]], count=1)
    return "".join(chunks)


def _fold_field(text: str, name: str, key: str, old: str | None, new: str) -> str:
    """Rewrite ONLY the `<key> = "..."` line of one member, the way `_fold_pins` rewrites its pin; refuses when the
    line cannot be found exactly once. Values are spelled as the engine's writer spells them (`_toml_str`): JSON would
    write a character outside the BMP as a surrogate pair, which TOML refuses."""
    from . import grip_cli as gc

    chunks = re.split(r"(?m)^(?=\[\[members\]\])", text)
    name_line = re.compile(r"(?m)^name\s*=\s*" + re.escape(gc._toml_str(name)) + r"\s*$")
    key_line = re.compile(r"(?m)^(" + re.escape(key) + r"\s*=\s*)" + re.escape(gc._toml_str(old or "")) + r"(\s*)$")
    owners = [i for i, chunk in enumerate(chunks) if name_line.search(chunk) and len(key_line.findall(chunk)) == 1]
    if old is None or len(owners) != 1:
        raise gc.NativeStoreRefusal(
            f"cannot fold the {key} of {name} into grip.toml by line; run `gr2 store commit` for this change", 4
        )
    chunks[owners[0]] = key_line.sub(lambda m: m.group(1) + gc._toml_str(new) + m.group(2), chunks[owners[0]], count=1)
    return "".join(chunks)


def _refuse_unreadable_fold(
    folded: str, stale: list[dict[str, str]], staged: dict[str, str], adopted: dict[str, dict[str, str]]
) -> None:
    """Refuse (4) a folded grip.toml that does not read back as what was folded: it must parse, and each folded member
    must carry its staged pin and, when its branch was adopted, that branch's ref and upstream. Called before the hook
    writes or stages anything, so a refusal leaves the working and staged grip.toml as they were."""
    from . import grip_cli as gc

    try:
        members = {str(m.get("name")): m for m in _members_from(folded)}
    except ValueError as exc:   # tomllib.TOMLDecodeError is a ValueError
        raise gc.NativeStoreRefusal(f"the folded grip.toml does not parse ({exc}); run `gr2 store commit` for this change", 4) from None
    for m in stale:
        want = {"pin": staged[_git_path(m["path"])], **{k: adopted[m["name"]][k] for k in ("ref", "upstream") if m["name"] in adopted}}
        got = members.get(m["name"], {})
        if any(got.get(k) != v for k, v in want.items()):
            raise gc.NativeStoreRefusal(
                f"the folded grip.toml does not record {m['name']} as staged; run `gr2 store commit` for this change", 4)


def _sync_gitmodules(root: Path, members: list[dict[str, str]], index: str | None, *, env_partial: bool) -> None:
    """Stage the `.gitmodules` that the commit's own grip.toml generates, so the two cannot drift.

    A file gr2 did not write (an adopted superproject's own) is left alone and nothing is generated beside it. A partial
    commit cannot carry the regenerated file."""
    from . import grip_cli as gc

    if gc.has_foreign_gitmodules(root):
        return
    wanted = gc.render_gitmodules(members)
    env = {**os.environ, "GIT_INDEX_FILE": index} if index else None
    shown = _git(root, "show", ":.gitmodules", env=env)
    if shown.returncode == 0 and shown.stdout == wanted:
        return
    if env_partial:
        raise gc.NativeStoreRefusal(
            ".gitmodules differs from what grip.toml generates and a partial commit (git commit <paths>) cannot "
            "carry it; run git commit without paths", 4,
        )
    (root / ".gitmodules").write_text(wanted, encoding="utf-8")
    added = _git(root, "add", "-f", ".gitmodules", env=env)
    if added.returncode:
        raise RuntimeError(added.stderr.strip() or "git add .gitmodules failed")


def _staged_mode(staged_text: str) -> str:
    """The workspace mode the staged grip.toml carries; a bad `mode` value is refused by name (exit 4), and text that
    is not TOML is left to the member reader that refuses it."""
    import tomllib

    from . import grip_cli as gc

    try:
        document = tomllib.loads(staged_text)
    except tomllib.TOMLDecodeError:
        return "compat"
    return gc._workspace_mode(document)


def run_pre_commit(root: Path) -> int:
    """0 to let the commit proceed, 1 to refuse it. Prints the refusal in the verbs' own words.

    The commit is judged by the grip.toml it will CARRY (the staged blob), never by the working-tree file."""
    from . import grip_cli as gc

    index = _scrub_git_env()
    try:
        staged_bytes = _index_toml(root, index)
        if staged_bytes is None:
            return 0
        staged_text = staged_bytes.decode("utf-8")
        # THE FENCE (section 9), the same function and the same reader `store push` uses: the pins the commit
        # will RECORD (the staged grip.toml). The hook sees one commit, so it judges that commit's own edit (against
        # HEAD); the push judges the whole range since the shadow, and backstops a commit made past the hook. In full
        # mode it runs first. In compat it runs after the membership and rewind checks below and before the fold, so
        # a rewind or an unclaimed gitlink is refused in its own words and a hand-edited pin line is still refused by
        # name; compat's gitlink-bump fold is left as it was.
        shadow = gc._shadow_value(root)
        if _staged_mode(staged_text) == "full":
            if shadow:
                gc._refuse_unrecorded_pins(root, gc._recorded_pins(staged_text), "HEAD", "full", None)
            # full_mode_hook, NARROWED: a hand commit that leaves every recorded pin unchanged (a root README) passes
            # the fence above and is let through. Never read a staged gitlink here: in full mode it is the member's
            # field commit, not its pin. With no shadow there is nothing to fence against, so it still refuses.
            if shadow:
                return 0
            raise gc.NativeStoreRefusal(
                'full_mode_hook: this workspace\'s grip.toml says mode = "full" and the branch has no shadow to '
                "fence against; commit through `gr2 store commit`, which records each member's field-commit as a "
                "parent", 4)
        members = _members_from(staged_text)
        staged = _index_gitlinks(root, index)
        committed = _head_gitlinks(root)
        partial = bool(index) and Path(index).name.startswith("next-index-")
        _refuse_unclaimed_gitlinks(members, staged, committed)   # BEFORE any write
        if shadow and any(not member.get("pin") for member in members):
            # A pin line removed by hand: the checks below read every member's pin, so the fence names it first.
            gc._refuse_unrecorded_pins(root, gc._recorded_pins(staged_text), "HEAD", _staged_mode(staged_text), None)
        _sync_gitmodules(root, members, index, env_partial=partial)
        stale: list[dict[str, str]] = []
        adopted: dict[str, dict[str, str]] = {}
        for member in members:
            # Git names a gitlink `alpha`; grip.toml may spell it `./alpha` or `alpha/`, so pair on git's spelling.
            sha = staged.get(_git_path(member["path"]))
            if sha is None:
                continue
            if committed.get(_git_path(member["path"])) != sha:
                claimed = gc._claimed_member_paths(root, members, exclude=member)
                # the same rule `store commit` applies: a moved branch whose upstream covers the pin is adopted, and a
                # pin that would move backwards is refused, so a plain `git commit` cannot record a pin the verb refuses
                resolved = gc._resolve_member_pin(
                    root, member, root / member["path"], sha, claimed,
                    allow="commit through `gr2 store commit --allow-rewind`",
                )
                if (resolved.get("ref"), resolved.get("upstream")) != (member.get("ref"), member.get("upstream")):
                    adopted[member["name"]] = resolved
            if sha != member["pin"] or member["name"] in adopted:
                stale.append(member)
        if shadow:
            gc._refuse_unrecorded_pins(root, gc._recorded_pins(staged_text), "HEAD", _staged_mode(staged_text), None)
        if stale:
            names = ", ".join(member["name"] for member in stale)
            if partial:
                raise gc.NativeStoreRefusal(
                    f"grip.toml pins differ from the staged gitlinks ({names}) and a partial commit "
                    "(git commit <paths>) cannot fold them; run git commit without paths", 4,
                )
            working = root / "grip.toml"
            env = {**os.environ, "GIT_INDEX_FILE": index} if index else None
            # Git decides whether the file was edited: `git diff` compares after its own line-ending conversion, so a
            # clean core.autocrlf checkout (CRLF in the tree, LF in the blob) is not an edit, which a byte compare says.
            edited = _git(root, "diff", "--quiet", "--", "grip.toml", env=env)
            if edited.returncode > 1:
                raise RuntimeError(edited.stderr.strip() or "git diff grip.toml failed")
            if edited.returncode == 1 or not working.is_file():
                raise gc.NativeStoreRefusal(
                    f"grip.toml pins differ from the staged gitlinks ({names}) and grip.toml has edits that are "
                    "not staged; stage or stash your grip.toml edits, then commit", 4,
                )
            # Fold the WORKING bytes and let `git add` convert them going in, so a CRLF file stays CRLF in the tree
            # and a plain CRLF blob keeps its endings (no conversion: the working bytes ARE the committed bytes).
            folded = _fold_pins(working.read_bytes().decode("utf-8"), {m["name"]: (m["pin"], staged[_git_path(m["path"])]) for m in stale})
            for m in stale:
                for key in ("ref", "upstream"):
                    if m["name"] in adopted and adopted[m["name"]].get(key) != m.get(key):
                        folded = _fold_field(folded, m["name"], key, m.get(key), adopted[m["name"]][key])
            _refuse_unreadable_fold(folded, stale, staged, adopted)   # BEFORE any write: a refusal leaves the root as it was
            working.write_bytes(folded.encode("utf-8"))
            added = _git(root, "add", "grip.toml", env=env)
            if added.returncode:
                raise RuntimeError(added.stderr.strip() or "git add grip.toml failed")
            if adopted:
                # an adopted branch changes what .gitmodules declares, so regenerate it from the folded record
                _sync_gitmodules(root, _members_from(folded), index, env_partial=partial)
    except gc.NativeStoreRefusal as exc:
        print(f"gr2 store: {exc}{_offline_hint(exc.code)}", file=sys.stderr)
        return 1
    except (RuntimeError, ValueError) as exc:   # ValueError covers a TOML or UTF-8 decode failure
        print(f"gr2 store hook could not complete: {exc}", file=sys.stderr)
        return 1
    return 0


def _pushed_commits(root: Path, local: str, remote_sha: str, remote: str) -> list[str]:
    """Every commit the push would send, oldest first: `remote..local` when the remote tip is known here, else
    everything `local` reaches that no remote-tracking ref already has."""
    if remote_sha != _ZERO and _git(root, "cat-file", "-e", f"{remote_sha}^{{commit}}").returncode == 0:
        walk = _git(root, "rev-list", "--reverse", f"{remote_sha}..{local}")
    else:
        known = _git(root, "remote").stdout.split()
        spec = f"--remotes={remote}" if remote in known else "--remotes"
        walk = _git(root, "rev-list", "--reverse", local, "--not", spec)
    if walk.returncode:
        raise RuntimeError(walk.stderr.strip() or "git rev-list failed")
    return walk.stdout.split()


def run_pre_push(root: Path, lines: list[str], remote: str = "", url: str = "") -> int:
    """0 to let the push proceed. EVERY pushed root commit's pins must be covered by their upstreams (a bypassed
    commit below the tip is checked like the tip), and no record in the pushed history may name a private member when
    the destination reads public. The destination is the URL git hands the hook (`url`, argv[2]); a name alone is
    resolved through `git remote`."""
    from . import grip_cli as gc
    from . import store_visibility

    _scrub_git_env()
    seen: set[tuple[str, str, str, str, str]] = set()
    try:
        for line in lines:
            fields = line.split()
            if len(fields) < 2 or fields[1] == _ZERO:
                continue
            destination = url or _git(root, "remote", "get-url", "--push", remote).stdout.strip() or remote
            store_visibility.refuse_private_records(root, [fields[1]], destination, first_push=False)
            remote_sha = fields[3] if len(fields) > 3 else _ZERO
            for revision in _pushed_commits(root, fields[1], remote_sha, remote):
                if _git(root, "cat-file", "-e", f"{revision}:grip.toml").returncode:
                    continue  # not a store commit: nothing here to check
                members = gc._native_members(root, revision=revision)
                full = gc._workspace_mode(tomllib.loads(_git(root, "show", f"{revision}:grip.toml").stdout)) == "full"
                for member in members:
                    record = gc._field_record(root, member, revision) if full else None
                    # The layers are part of what was measured: two commits with one pin and different layers are two
                    # answers, so a layered record is keyed by one digest PER layer. A digest of the joined bytes
                    # would make the lists [A, B] and [A+B] one key, and the second would be skipped unmeasured.
                    layers = "|".join(hashlib.sha256(layer).hexdigest() for layer in record["layers"]) if record else ""
                    key = (member["path"], member["pin"], member.get("upstream", ""), member["remote"], layers)
                    if key in seen:
                        continue
                    if record and record["layers"]:
                        # A layered pin is on no remote by design: the layers travel in the root, so the push is
                        # allowed when the last layer's header names the pin as its head, and refused by name when it
                        # does not. The header is what is checked here; `materialize` is what applies the pack.
                        gc._layer_carries(root, member, record["layers"])
                        seen.add(key)
                        continue
                    claimed = gc._claimed_member_paths(root, members, exclude=member)
                    gc._member_coverage(root, member, member["pin"], claimed)
                    seen.add(key)
    except gc.NativeStoreRefusal as exc:
        print(f"gr2 store: {exc}{_offline_hint(exc.code)}", file=sys.stderr)
        return 1
    except RuntimeError as exc:
        print(f"gr2 store hook could not complete: {exc}", file=sys.stderr)
        return 1
    return 0


def main(argv: list[str]) -> int:
    if not argv or argv[0] not in HOOK_NAMES:
        print(f"usage: python -m gr2.python_cli.store_hooks {{{'|'.join(HOOK_NAMES)}}}", file=sys.stderr)
        return 2
    root = Path.cwd()
    if argv[0] == "pre-commit":
        return run_pre_commit(root)
    return run_pre_push(root, sys.stdin.read().splitlines(), argv[1] if len(argv) > 1 else "",
                        argv[2] if len(argv) > 2 else "")


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
