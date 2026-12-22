"""gr2 migrate: a store-shape root becomes a griplink root, in place, in one root commit.

The store shape is a tracked grip.toml beside a root .git, a .gitmodules gr2 generated from it, and each member as a
bare gitlink at its plain path. The griplink shape (spec part 13.1) keeps each pin as a gitlink at
<m>.griplink/001.2_pin, a tracked symlink <m> -> <m>.griplink/001.2_pin for the plain path, a .gitmodules with path,
url and ignore = dirty (and branch when it is not main), and a STOOK whose 002.2_head names the member's own chain.
grip.toml is not in the repo afterwards (part 12.3), and nothing is left under .grip/ (13.5 item 8).

Every refusal is checked before anything is written, so a refused migrate leaves the tree and every ref as they were.
A migrate that stops part way (a git failure, a move that fails) puts the refs, the checkouts, the index, grip.toml,
.gitmodules and the root config back as they were; whatever it cannot put back it names, with the commands that finish
the job.
LIMITS: the put-back runs inside this process, so a migrate killed outright (SIGKILL, power loss) part way is not
rolled back, and nothing names what it left out of place.
No member moves: each pin after is the pin before. No network, no push. The root's history is kept: the first
shadow's first parent is the store-shape HEAD, so every older pin still resolves.
"""
from __future__ import annotations

import os
import shlex
import tomllib
from pathlib import Path

from . import gitops, griplink
from .griplink import HEADF, PIN, REFP, GriplinkRefusal, _git, member_ref
from .layout import grip_dir

MESSAGE = "gr2 migrate: the store shape to the griplink shape"


def _refuse(text: str) -> GriplinkRefusal:
    return GriplinkRefusal(f"gr2 migrate: {text}; nothing was changed", 3)


def _gitlinks(root: Path, rev: str) -> dict[str, str]:
    out = {}
    for line in gitops.run(root, "ls-tree", "-z", rev).stdout.split("\0"):
        meta, _, path = line.partition("\t")
        f = meta.split(" ")
        if len(f) == 3 and f[0] == "160000":
            out[path] = f[2]
    return out


def plan(root: Path) -> list[dict]:
    """The members to move, read from HEAD's grip.toml and checked against HEAD's gitlinks and each checkout. Any
    fact the griplink shape has no home for refuses by member: a fact is refused, never dropped."""
    from .grip import _is_native_workspace

    if not _is_native_workspace(root):
        raise _refuse(f"{root} is not a store root (no grip.toml beside a root .git)")
    griplink._one_branch(root, "migrate")
    dirty = gitops.run(root, "status", "--porcelain", "--untracked-files=no", "--ignore-submodules=all").stdout
    if dirty.strip():
        raise _refuse("the root has changes not committed; next: commit them with gr2 commit, then gr2 migrate again")
    if gitops.run(root, "ls-files", "--error-unmatch", "grip.toml").returncode:
        raise _refuse("grip.toml is not tracked at this root; next: gr2 commit, then gr2 migrate again")
    if grip_dir(root).exists():
        raise _refuse(f"{grip_dir(root)} is in the work tree, and a griplink root keeps gr2's files under its git dir; "
                      "next: move what you need out of .grip/, then gr2 migrate again")
    try:
        doc = tomllib.loads(_git(root, "show", "HEAD:grip.toml"))
    except tomllib.TOMLDecodeError as exc:
        raise _refuse(f"grip.toml at HEAD does not parse ({exc})") from exc
    links = _gitlinks(root, "HEAD")
    members, seen = [], set()
    for d in doc.get("members", []):
        m = str(d.get("name", ""))
        if not griplink.is_member_name(m):
            raise _refuse(f"{m!r}: not a member name a griplink root can carry")
        path, remotes = str(d.get("path", m)), dict(d.get("remotes") or {})
        if path != m:
            raise _refuse(f"{m}: its path is {path!r}, not its name, and a griplink root puts a member at its name")
        if set(remotes) != {"origin"}:
            raise _refuse(f"{m}: its remotes are {sorted(remotes)}, and a griplink root records one url per member")
        url, pin = str(remotes["origin"]), links.get(path)
        if pin is None:
            raise _refuse(f"{m}: HEAD has no gitlink at {path}; next: gr2 commit, then gr2 migrate again")
        if d.get("pin") and d["pin"] != pin:
            raise _refuse(f"{m}: grip.toml pins {d['pin']} and HEAD's gitlink is {pin}; next: gr2 commit, then "
                          "gr2 migrate again")
        mdir = root / path
        if not (mdir / ".git").exists():
            raise _refuse(f"{m}: no checkout at {mdir}; next: gr2 store materialize, then gr2 migrate again")
        head = gitops.run(mdir, "rev-parse", "HEAD").stdout.strip()
        if head != pin:
            raise _refuse(f"{m}: its checkout is at {head or 'no commit'}, not at its pin {pin}; next: gr2 commit at "
                          "the root, or check out the pin in the member, then gr2 migrate again")
        if gitops.run(mdir, "status", "--porcelain", "--untracked-files=no").stdout.strip():
            raise _refuse(f"{m}: its checkout has changes not committed; next: commit them in {m} and gr2 commit at "
                          "the root, then gr2 migrate again")
        if (root / f"{m}.griplink").exists():
            raise _refuse(f"{m}: {m}.griplink is already in the work tree")
        ref = str(d.get("ref") or "main")
        gitdir = None
        if (mdir / ".git").is_file():  # an absorbed checkout: its gitfile and core.worktree move with it
            gitdir = str(Path(gitops.run(mdir, "rev-parse", "--absolute-git-dir").stdout.strip()))
        members.append({"name": m, "url": url, "pin": pin, "branch": None if ref == "main" else ref,
                        "gitdir": gitdir})
        seen.add(path)
    extra = sorted(set(links) - seen)
    if extra:
        raise _refuse(f"HEAD has gitlinks grip.toml does not declare: {', '.join(extra)}")
    if not members:
        raise _refuse("grip.toml declares no members")
    return members


def migrate(root: Path) -> dict:
    """Move a store-shape root to the griplink shape, in place. A root already in the griplink shape is a no-op."""
    from . import root_verbs

    root = root.resolve()
    if root_verbs._is_full_mode_shape(root):
        return {"migrated": False, "members": []}
    members = plan(root)
    before = _git(root, "rev-parse", "HEAD")
    moved: list[str] = []
    kept = {"refs": {r: griplink._cur(root, r) for r in (griplink.STOOK, griplink.SHADOW)},
            "recurse": gitops.run(root, "config", "--local", "--get", "fetch.recurseSubmodules").stdout.strip()}
    try:
        return _write(root, members, before, moved)
    except BaseException as exc:
        left = _roll_back(root, members, before, moved, kept)
        if left:
            raise GriplinkRefusal(f"gr2 migrate: stopped part way ({exc}) and could not put back: {'; '.join(left)}. "
                                  f"The store-shape commit is {before}; next: move each <m>.griplink/{PIN} back to "
                                  f"<m>, then git reset --hard {shlex.quote(before)}", 3) from exc
        if isinstance(exc, (GriplinkRefusal, gitops.GitError, OSError)):
            raise GriplinkRefusal(f"gr2 migrate: stopped part way ({exc}); everything was put back as it was, at "
                                  f"{before}", 3) from exc
        raise


def _repoint(work: Path, gitdir: str | None) -> None:
    """Point an absorbed checkout's gitfile at its git dir, and the git dir's core.worktree back at it, from where
    the checkout is now: git writes both as relative paths, which a move one level deeper would break."""
    if not gitdir:
        return
    (work / ".git").write_text(f"gitdir: {os.path.relpath(gitdir, work)}\n")
    if gitops.run(Path(gitdir), "config", "--get", "core.worktree").stdout.strip():
        _git(Path(gitdir), "config", "core.worktree", os.path.relpath(work, gitdir))


def _roll_back(root: Path, members: list[dict], before: str, moved: list[str], kept: dict) -> list[str]:
    """Undo a migrate that stopped part way: refs, then the work tree, then the index. Returns what it could not
    put back (empty when the root is as it was)."""
    left = []

    def step(what: str, fn) -> None:
        try:
            fn()
        except Exception as exc:  # keep going: put back as much as possible, then name the rest
            left.append(f"{what} ({exc})")

    step("main", lambda: _git(root, "update-ref", griplink.MAIN, before))
    for ref, was in kept["refs"].items():
        step(ref, lambda ref=ref, was=was: _git(root, "update-ref", ref, was) if was
             else gitops.run(root, "update-ref", "-d", ref))
    pending = griplink._pending_file(root)
    step("the pending names", lambda: pending.unlink(missing_ok=True))
    by_name = {mm["name"]: mm for mm in members}
    for m in reversed(moved):
        def back(m=m) -> None:
            link = root / m
            if link.is_symlink():
                link.unlink()
            os.rename(griplink.member_dir(root, m), link)
            _repoint(link, by_name[m]["gitdir"])
            for f in sorted((root / f"{m}.griplink").rglob("*"), reverse=True):
                f.unlink() if f.is_file() or f.is_symlink() else f.rmdir()
            (root / f"{m}.griplink").rmdir()
        step(f"member {m}", back)
    for mm in members:  # a griplink dir made before its checkout moved (plan refused any that existed)
        d = root / f"{mm['name']}.griplink"
        if mm["name"] not in moved and d.is_dir():
            step(f"{d.name}", d.rmdir)
    if kept["recurse"]:
        step("fetch.recurseSubmodules", lambda: _git(root, "config", "fetch.recurseSubmodules", kept["recurse"]))
    else:
        step("fetch.recurseSubmodules", lambda: gitops.run(root, "config", "--unset", "fetch.recurseSubmodules"))
    step("the index", lambda: _git(root, "read-tree", before))
    def files_back() -> None:  # only what `before` held: a root with no .gitmodules gets none back
        held = [f for f in ("grip.toml", ".gitmodules")
                if gitops.run(root, "cat-file", "-e", f"{before}:{f}").returncode == 0]
        if ".gitmodules" not in held:
            (root / ".gitmodules").unlink(missing_ok=True)
        if held:
            _git(root, "checkout", before, "--", *held)
    step("grip.toml and .gitmodules", files_back)
    return left


def _write(root: Path, members: list[dict], before: str, moved: list[str]) -> dict:
    # the work tree: each checkout moves under its griplink, the plain path becomes the symlink
    for mm in members:
        m = mm["name"]
        (root / f"{m}.griplink").mkdir()
        os.rename(root / m, griplink.member_dir(root, m))
        moved.append(m)
        _repoint(griplink.member_dir(root, m), mm["gitdir"])
        (root / m).symlink_to(f"{m}.griplink/{PIN}")
    # .gitmodules as `gr2 add` writes it; branch only when it is not main, since main is the default
    gm = root / ".gitmodules"
    gm.write_text("")
    for mm in members:
        m = mm["name"]
        _git(root, "config", "-f", str(gm), f"submodule.{m}.path", f"{m}.griplink/{PIN}")
        _git(root, "config", "-f", str(gm), f"submodule.{m}.url", mm["url"])
        _git(root, "config", "-f", str(gm), f"submodule.{m}.ignore", "dirty")
        if mm["branch"]:
            _git(root, "config", "-f", str(gm), f"submodule.{m}.branch", mm["branch"])
    _git(root, "config", "fetch.recurseSubmodules", "false")
    # the index, by plumbing: porcelain `git rm` refuses a gitlink while .gitmodules is modified (measured on oss,
    # 12-08: "please stage your changes to .gitmodules"), which would stop the migrate half-written
    _git(root, "update-index", "--force-remove", "grip.toml", *[mm["name"] for mm in members])
    (root / "grip.toml").unlink()
    # -f: a store root's generated .gitignore ignores everything it does not declare, and a store with no members
    # keeps .gitmodules out of the index (grip_cli's store writer adds it with -f for the same reason)
    _git(root, "add", "-f", ".gitmodules", *[mm["name"] for mm in members])
    for mm in members:
        m = mm["name"]
        _git(root, "update-index", "--add", "--cacheinfo", f"160000,{mm['pin']},{m}.griplink/{PIN}")
        griplink._set_field(root, f"{m}.griplink/{HEADF}", REFP + member_ref(m))
    stook, shadow = griplink._cut(root, MESSAGE, [before])
    return {"migrated": True, "from": before, "shadow": shadow, "stook": stook,
            "members": [{"name": mm["name"], "pin": mm["pin"]} for mm in members]}
