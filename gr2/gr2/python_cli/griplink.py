"""Full mode on the griplink root: a STOOK and a SHADOW.

Step 1: commit, push and checkout. Step 2: status, record, pin and follow. Step 3: pull. Step 4: promote. Functions over
gitops.run; no verb is wired yet, the top-level names come with the CLI surface. Ported from the prototype that
carried the design, whose rows ran on real git.

The shape, one level:
  refs/heads/main                             the SHADOW: a standard commit
  refs/dev.synapt.grip/SHADOW                 the same commit
  refs/dev.synapt.grip/STOOK                  the same root tree with names in it; its own chain
  refs/dev.synapt.grip/__members__/<m>/STOOK  <m>'s workspace changes, a chain of GripCommits
  .gitmodules  [submodule "<m>"] path = <m>.griplink/001.2_pin  url = <remote>  ignore = dirty
  <m>                       120000 -> <m>.griplink/001.2_pin
  <m>.griplink/001.2_pin    160000 gitlink: always a sha, the member's real commit (the base)
  <m>.griplink/002.2_head   in the STOOK "ref: refs/dev.synapt.grip/__members__/<m>/STOOK" (a branch) or a sha;
                            in the SHADOW the sha the branch pointed at when the shadow was cut; absent while empty
  <m>.griplink/005.2r_records/<id>/002.2_head   the same, for a record: "ref: refs/dev.synapt.grip/__records__/<id>"
                            or a sha; the record's chain lives at that ref

A member's change stays in the workspace (its GripCommit chain) until it is promoted; promote is the one step that
writes into the member's own git. The shadow's parents are the previous shadow, then every sha its heads resolved to, so a plain
clone of main carries every workspace change.
"""
from __future__ import annotations

import errno
import json
import os
import re
import shlex
import shutil
import tempfile
import unicodedata
from pathlib import Path, PurePosixPath

from . import declared_sets, gitops, next_steps
from .clone_exec import IncompleteRemoval, rmtree_or_refuse

NS = "refs/dev.synapt.grip"
STOOK = NS + "/STOOK"
SHADOW = NS + "/SHADOW"
MAIN = "refs/heads/main"
HEADF, RECS = "002.2_head", "005.2r_records"
REFP = "ref: "
PIN = "001.2_pin"
GC_TREE, GC_PARENTS = "001.2_tree.griptree", "002.2r_parents"
GC_AUTHOR, GC_COMMITTER, GC_ADATE, GC_CDATE, GC_MSG = (
    "003.2_author", "004.2_committer", "005.2_author_date", "006.2_commit_date", "007.2_message")
FT_SCHEMA, FT_KIND, FT_REF, FT_OVERLAY, FT_DELETED = (
    "001.2_schema", "002.0_kind", "005.2_ref", "014.2_overlay", "015.2_deleted")
FIELD_SCHEMA = "dev.synapt.grip.field.v1alpha1"
EMPTY_BLOB = "e69de29bb2d1d6434b8b29ae775ad8c2e48c5391"
ONE_BRANCH = "full mode works on the root branch main only for now"
REC_KIND, REC_ID, REC_TEXT, REC_COMMIT = "001.2_kind", "002.2_id", "003.2_record", "005.2_commit"


class GriplinkRefusal(RuntimeError):
    """A refusal with a stable exit status: 1 git's own "nothing to commit", 3 a named refusal, 5 a push git refused."""

    def __init__(self, message: str, code: int) -> None:
        super().__init__(message)
        self.code = code


# ---- git plumbing, through gitops ---------------------------------------------------------------------------------
def _git(repo: Path, *args: str, input: str | bytes | None = None, env: dict | None = None) -> str:
    return gitops.out(repo, *args, input=input, env=env)


def _try(repo: Path, *args: str) -> str | None:
    proc = gitops.run(repo, *args)
    return proc.stdout.strip() if proc.returncode == 0 and proc.stdout.strip() else None


def _blob(repo: Path, data: str | bytes) -> str:
    raw = data.encode() if isinstance(data, str) else data
    return gitops.out_bytes(repo, "hash-object", "-w", "--stdin", input=raw).decode().strip()


def _mktree(repo: Path, entries) -> str:
    """entries: (mode, type, sha, name)"""
    return _git(repo, "mktree", input="".join("%s %s %s\t%s\n" % e for e in entries))


def _ls_tree(repo: Path, tree: str | None, recursive: bool = False) -> dict[str, tuple[str, str, str]]:
    out: dict[str, tuple[str, str, str]] = {}
    if not tree:
        return out
    raw = gitops.out_bytes(repo, "ls-tree", "-z", *(["-r"] if recursive else []), tree)
    for line in raw.decode("utf-8", "surrogateescape").split("\0"):
        if not line:
            continue
        meta, name = line.split("\t", 1)
        mode, typ, sha = meta.split(" ")
        out[name] = (mode, typ, sha)
    return out


def _build_tree(repo: Path, files: dict[str, tuple[str, str, str]]) -> str:
    top, subs = {}, {}
    for p, v in files.items():
        head, _, rest = p.partition("/")
        if rest:
            subs.setdefault(head, {})[rest] = v
        else:
            top[head] = v
    entries = [(m, t, s, n) for n, (m, t, s) in top.items()]
    entries += [("040000", "tree", _build_tree(repo, sub), d) for d, sub in subs.items()]
    return _mktree(repo, entries)


def _has(repo: Path, sha: str) -> bool:
    return gitops.run(repo, "cat-file", "-e", sha).returncode == 0


def _copy_blob(src: Path, dst: Path, sha: str) -> None:
    if not _has(dst, sha):
        got = _blob(dst, gitops.out_bytes(src, "cat-file", "blob", sha))
        if got != sha:
            raise GriplinkRefusal(f"copying blob {sha} gave {got}", 3)


def _cur(repo: Path, ref: str) -> str | None:
    """The sha a ref holds, or None. A full name (refs/...) is read as exactly that ref: rev-parse resolves a name by
    git's dwim rules, so with refs/remotes/origin/main absent, refs/tags/refs/remotes/origin/main (a tag a member
    remote can carry) or a local branch of that name would answer for it."""
    if ref.startswith("refs/"):
        return _try(repo, "show-ref", "--verify", "--hash", ref)
    return _try(repo, "rev-parse", "-q", "--verify", ref)


def _anc(repo: Path, a: str, b: str) -> bool | None:
    """a is an ancestor of (or equal to) b: True, False, or None when git cannot tell (gitops.is_ancestor)."""
    return gitops.is_ancestor(repo, a, b)


def _tree_of(repo: Path, rev: str | None) -> str | None:
    return _try(repo, "rev-parse", "-q", "--verify", rev + "^{tree}") if rev else None


def _git_dir(root: Path) -> Path:
    return (root / _git(root, "rev-parse", "--git-dir")).resolve()


# ---- the names ---------------------------------------------------------------------------------------------------
def member_ref(m: str) -> str:
    return f"{NS}/__members__/{m}/STOOK"


def record_ref(rid: str) -> str:
    return f"{NS}/__records__/{rid}"


def rewound_ref(tip: str) -> str:
    return f"{NS}/rewound/{tip}"


_NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]*")
_MODES = ("100644", "100755", "120000")


def is_member_name(m: str) -> bool:
    """A plain member name: letters, digits, '.', '_' and '-', starting with a letter or digit, no '..'."""
    return bool(_NAME.fullmatch(m)) and ".." not in m


def _check_name(m: str) -> None:
    """A member name reaches paths, config keys and ref names, so it is a plain name or it is refused."""
    if not is_member_name(m):
        raise GriplinkRefusal(f"{m!r}: not a member name gr2 takes (letters, digits, '.', '_' and '-', starting with a "
                              "letter or digit, no '..'); nothing was changed", 3)


def _check_url(m: str, url: str) -> None:
    """A url read from .gitmodules never reaches git as an option."""
    if not url or url.startswith("-") or gitops.unsafe_in_identifier(url):
        from .read_review import _redact
        raise GriplinkRefusal(f"{m}: the url {_redact(url)!r} in .gitmodules is not one gr2 passes to git; "
                              "nothing was changed", 3)


def _check_path(m: str, p: str) -> None:
    """A path from a workspace change (the root's remote wrote it) stays inside the member and out of its .git."""
    parts = p.split("/")
    if p.startswith("/") or any(c in ("", ".", "..") for c in parts) or any(
            c.rstrip(". ").lower() in (".git", "git~1") for c in parts):
        raise GriplinkRefusal(f"{m}: the workspace change names a path gr2 will not write ({p!r}); nothing was "
                              "checked out", 3)


def member_dir(root: Path, m: str) -> Path:
    return root / f"{m}.griplink" / PIN


def member_branch(root: Path, m: str, done: str = "pushed") -> str:
    """The member branch promote lands on and push pushes to (13.1, 13.8 q3): the member's `branch` line in
    .gitmodules, else main. A "." means the root's own branch, as git reads it. A value git would not take as a branch
    name refuses by member, naming the line; nothing was `done`. The line is read from the .gitmodules the root's HEAD
    commit holds, the commit whose pins are pushed, never from an uncommitted edit of the file (a guard judging the
    push reads that commit too)."""
    got = gitops.run(root, "config", "--blob", "HEAD:.gitmodules", f"submodule.{m}.branch")
    b = (got.stdout or "").strip() if got.returncode == 0 else ""
    if not b:
        return "main"
    if b == ".":
        return MAIN[len("refs/heads/"):]
    if b.startswith("-") or gitops.run(root, "check-ref-format", f"refs/heads/{b}").returncode:
        raise GriplinkRefusal(f"{m}: its .gitmodules branch line {b!r} is not a branch name; nothing was {done}. next: "
                              f"fix submodule.{m}.branch in .gitmodules, commit, then run it again", 3)
    return b


def _links(root: Path, tree: str) -> dict[str, str]:
    """{member: its griplink tree}, read from a root tree. The names come from the tree itself, which a commit written
    by hand can fill with any name git takes (a tab, a newline, a leading '-'), so each is checked here, at the one
    place every verb reads members through, and a bad one refuses the WHOLE read before it reaches a path, a config
    key or a ref (spec item 9, applied to the names the tree carries)."""
    out = {}
    for n, (_, _, s) in _ls_tree(root, tree).items():
        if not n.endswith(".griplink"):
            continue
        m = n[: -len(".griplink")]
        if not is_member_name(m):
            raise GriplinkRefusal(
                f"{m!r}: the root holds a member entry {n!r} whose name gr2 does not take (letters, digits, '.', '_' "
                "and '-', starting with a letter or digit, no '..'); nothing was changed. next: take the entry out "
                f"of the root with git (git rm -r --cached -- {shlex.quote(n)}, then git commit), then run gr2 "
                "again", 3)
        out[m] = s
    return out


def _is_field(path: str) -> bool:
    """A griplink's head, or a record's head under it (one level only)."""
    parts = path.split("/")
    return parts[-1] == HEADF and parts[0].endswith(".griplink") and (
        len(parts) == 2 or (len(parts) == 4 and parts[1] == RECS))


def _show(path: str) -> str:
    """How a field is named in a message: its member, and its record under the member."""
    parts = path.split("/")
    return parts[0][: -len(".griplink")] + (f"/{parts[2]}" if len(parts) == 4 else "")


def _fields(root: Path, tree: str | None) -> dict[str, str]:
    out = {}
    for path, (_, _, sha) in _ls_tree(root, tree, recursive=True).items():
        if _is_field(path):
            out[path] = _git(root, "cat-file", "blob", sha)
    return out


def _pending_file(root: Path) -> Path:
    return _git_dir(root) / "grip-pending.json"


def _pending(root: Path) -> dict[str, str]:
    p = _pending_file(root)
    return json.loads(p.read_text()) if p.exists() else {}


def _stook_fields(root: Path) -> dict[str, str]:
    n = _fields(root, _tree_of(root, STOOK))
    n.update(_pending(root))
    return n


def _follow(root: Path, v: str) -> str | None:
    return _cur(root, v[len(REFP):]) if v.startswith(REFP) else v


def _with_fields(root: Path, tree: str, fmap: dict[str, str | None]) -> str:
    """tree with each field set (or removed for None), in a scratch index so the workspace index is untouched"""
    idx = _git_dir(root) / "grip-scratch-index"
    env = dict(os.environ, GIT_INDEX_FILE=str(idx))
    _git(root, "read-tree", tree, env=env)
    for path, v in sorted(fmap.items()):
        if v is None:
            _git(root, "update-index", "--force-remove", path, env=env)
        else:
            _git(root, "update-index", "--add", "--cacheinfo", f"100644,{_blob(root, v + chr(10))},{path}", env=env)
    tree = _git(root, "write-tree", env=env)
    idx.unlink()
    return tree


def _set_field(root: Path, path: str, value: str) -> None:
    _git(root, "update-index", "--add", "--cacheinfo", f"100644,{_blob(root, value + chr(10))},{path}")
    _git(root, "checkout-index", "-f", "--", path)
    p = _pending(root)
    p[path] = value
    _pending_file(root).write_text(json.dumps(p, indent=1, sort_keys=True))


def _one_branch(root: Path, *verb: str) -> None:
    """Full mode carries one root branch for now: any root branch but main is refused by name, with the next step."""
    branch = _try(root, "symbolic-ref", "--short", "-q", "HEAD")
    if branch != "main":
        if branch:
            step = f"git switch main (or git branch -m {shlex.quote(branch)} main)"
        else:
            step = "git switch main"
        raise GriplinkRefusal(f"{branch or 'a detached HEAD'}: {ONE_BRANCH}; next: {step}, then gr2 "
                              f"{shlex.join(verb)} again", 3)


def _names(raw: str | None) -> list[str]:
    return [p for p in (raw or "").split("\0") if p]


def _of_the_root(path: str) -> bool:
    """A file of the root itself, a README say: not one gr2 keeps for a member under <member>.griplink/."""
    return not path.split("/")[0].endswith(".griplink")


def root_changes(root: Path) -> tuple[list[str], list[str]]:
    """The root's own tracked files with a change: (staged, not staged). Members' folders are not looked into, and a
    member's link is not the person's file: see unlinked()."""
    staged, loose = _root_diff(root)
    return staged, [p for p in loose if p not in _links(root, _git(root, "write-tree"))]


def unlinked(root: Path) -> list[str]:
    """Members whose link at the root was removed, or where something else stands now."""
    return [p for p in _root_diff(root)[1] if p in _links(root, _git(root, "write-tree"))]


def _root_diff(root: Path) -> tuple[list[str], list[str]]:
    got = []
    for args in (("diff", "--cached", "--name-only", "-z", "--no-renames", "--ignore-submodules=all", "HEAD"),
                 ("diff", "--name-only", "-z", "--no-renames", "--ignore-submodules=all")):
        r = gitops.run(root, *args)
        if r.returncode:
            raise GriplinkRefusal(f"git cannot tell what changed at the root: {(r.stderr or '').strip()}", 5)
        got.append([p for p in _names(r.stdout) if _of_the_root(p)])
    return got[0], got[1]


def _write_out(root: Path) -> None:
    """Write the root's index to its folder, save the root's own files a person changed or removed and did not stage:
    those are theirs, and no commit takes them unasked."""
    kept = set(_root_diff(root)[1])
    todo = [p for p in _names(_git(root, "ls-files", "-z")) if p not in kept]
    if todo:
        _git(root, "checkout-index", "-f", "-z", "--stdin", input="\0".join(todo) + "\0")


def _cut(root: Path, msg: str, parents: list[str], names: dict[str, str] | None = None,
         extra_stook_parents: tuple[str, ...] = ()) -> tuple[str, str]:
    """Write the STOOK (the names, its own chain) and the SHADOW (every branch followed to its sha, the shas as
    parents) from the index, which is staged against the shadow. A pull's merge passes the merged names and the
    remote STOOK as a second parent of ours."""
    base = _git(root, "write-tree")
    here = _links(root, base)  # a member taken out of the root goes with its names: half of it would stop every verb
    names = {f: v for f, v in (_stook_fields(root) if names is None else names).items() if f.split(".griplink/")[0] in here}
    stook_tree = _with_fields(root, base, names)
    args = ["commit-tree", stook_tree]
    for p in dict.fromkeys(x for x in [_cur(root, STOOK), *extra_stook_parents] if x):
        args += ["-p", p]
    stook = _git(root, *args, input=msg + "\n")
    resolved = {p: _follow(root, v) for p, v in _fields(root, stook_tree).items()}
    shadow_tree = _with_fields(root, stook_tree, resolved)
    got = [resolved[p] for p in sorted(resolved) if resolved[p]]
    args = ["commit-tree", shadow_tree]
    for p in dict.fromkeys(x for x in [*parents, *got] if x):
        args += ["-p", p]
    shadow = _git(root, *args, input=msg + "\n")
    _git(root, "update-ref", STOOK, stook)
    _git(root, "update-ref", MAIN, shadow)
    _git(root, "update-ref", SHADOW, shadow)
    _git(root, "reset", "-q", "--soft", shadow)
    _git(root, "read-tree", shadow)
    _write_out(root)
    for p, v in resolved.items():  # a branch with nothing behind it yet has no field in the shadow
        if v is None and (root / p).exists():
            (root / p).unlink()
    if _pending_file(root).exists():
        _pending_file(root).unlink()
    return stook, shadow


# ---- the store ---------------------------------------------------------------------------------------------------
INIT_AGAIN = "then gr2 store init --mode full again. Nothing was changed"
#: What git leaves in its folder while a merge, a rebase or the like is not finished.
_UNDER_WAY = ("MERGE_HEAD", "CHERRY_PICK_HEAD", "REVERT_HEAD", "BISECT_LOG", "rebase-merge", "rebase-apply",
              "sequencer")


def _step_to_a_branch(root: Path) -> str:
    """The git command that puts HEAD on a branch with commits: main where there is one, then one that is here."""
    seen = [line.split(" ") for line in _git(root, "for-each-ref", "--format=%(refname) %(refname:lstrip=2) %(symref)",
                                             "refs/heads", "refs/remotes").splitlines()]
    here = [short for ref, short, *sym in seen if ref.startswith("refs/heads/") and not any(sym)]
    there = [short for ref, short, *sym in seen if ref.startswith("refs/remotes/") and not any(sym)]
    if "main" in here:
        return "git switch main"
    for short in there:
        if short.partition("/")[2] == "main":
            return f"git switch --track {shlex.quote(short)}"
    if here:
        return f"git switch {shlex.quote(here[0])}"
    if there:
        return f"git switch --track {shlex.quote(there[0])}"
    return "git switch -c main COMMIT, with the tag or commit it should start from"


def _known_state(root: Path) -> str:
    """Which of the three states that init knows this folder is in: "new" (no repository), "empty" (a repository without
    a single ref) or "main" (on main, which has a commit, with nothing uncommitted). Any other state is refused with
    nothing changed, one that nobody thought of too: init makes a commit and may move HEAD."""
    if not os.path.lexists(root / ".git"):
        if all((root / name).exists() for name in ("HEAD", "objects", "refs")) or \
                _try(root, "rev-parse", "--is-inside-git-dir") == "true":
            raise GriplinkRefusal(f"{root} is a bare repository or lies inside one; make the root in a new directory. "
                                  "Nothing was changed", 3)
        return "new"
    if (root / ".git").is_symlink() or not (root / ".git").is_dir() or \
            _git(root, "rev-parse", "--is-bare-repository") == "true" or \
            not os.path.samefile(_git(root, "rev-parse", "--show-toplevel"), root):
        raise GriplinkRefusal(f"{root} is a linked worktree, a submodule, or a repository whose files or .git folder lie "
                              "elsewhere; make the root in a new directory. Nothing was changed", 3)
    if any((root / ".git" / name).exists() for name in _UNDER_WAY):
        raise GriplinkRefusal(f"{root}: a merge, a rebase or the like is not finished; git status says how to finish or "
                              f"end it, {INIT_AGAIN}", 3)
    # the option, since a user's status.showUntrackedFiles=no would hide a file that init then writes over
    if _git(root, "status", "--porcelain", "--untracked-files=normal"):
        raise GriplinkRefusal(f"{root} has files that are not committed; commit or remove them, {INIT_AGAIN}", 3)
    if _cur(root, "HEAD") is None:
        if not _git(root, "for-each-ref", "--count=1"):
            return "empty"
        raise GriplinkRefusal(f"{root} has commits, but the branch it is on has none; next: {_step_to_a_branch(root)}, "
                              f"{INIT_AGAIN}", 3)
    _one_branch(root, *"store init --mode full".split())
    if any(line[0] != "H" for line in _git(root, "ls-files", "-v").splitlines()):
        raise GriplinkRefusal(f"{root}: git is told to pass over some of its files (a sparse checkout, or files marked "
                              "assume-unchanged or skip-worktree), so an edit in them would not be seen; undo that, "
                              f"{INIT_AGAIN}", 3)
    if any(mode == "160000" for mode, _, _ in _ls_tree(root, "HEAD", recursive=True).values()):
        raise GriplinkRefusal(f"{root} holds submodules, which full mode does not take over; make the root in a new "
                              "directory. Nothing was changed", 4)
    return "main"


def writes_as(root: Path) -> str:
    """The name and address git writes this root's commits under: "Name <address>"."""
    return _git(root, "var", "GIT_AUTHOR_IDENT").rsplit(">", 1)[0] + ">"


def init(root: Path) -> str:
    """A full-mode root: main (the shadow) and an empty STOOK. A repository that is there already becomes the root
    with its history as it is; one without a commit gets the first one, on main."""
    root.mkdir(parents=True, exist_ok=True)
    try:
        state = _known_state(root)
    except gitops.GitError as exc:
        raise GriplinkRefusal(f"{root}: git cannot read the repository there: {exc}. Nothing was changed", 3)
    if state != "main" and os.path.lexists(root / "README.md"):  # an ignored one, too
        raise GriplinkRefusal(f"{root} has a README.md that is not committed, and a new root gets one of its own; commit "
                              "yours first (git init -b main, git add -f README.md, git commit -m readme), then run it "
                              "again. Nothing was changed", 3)
    if state == "new":
        _git(root, "init", "-q", "-b", "main", ".")
    _git(root, "config", "fetch.recurseSubmodules", "false")
    if state != "main":
        _git(root, "symbolic-ref", "HEAD", MAIN)
        (root / "README.md").write_text(f"# {root.name}\n")
        _git(root, "add", "README.md")
        _git(root, "commit", "-q", "--no-verify", "-m", "workspace")
    _git(root, "update-ref", STOOK, _git(root, "commit-tree", _git(root, "rev-parse", "HEAD^{tree}"), input="stook\n"))
    return _git(root, "rev-parse", "HEAD")


def add(root: Path, m: str, url: str, ref: str | None = None) -> str:
    """Add a member at its remote's HEAD, or at the branch `ref` names: the gitlink pin, the symlink, .gitmodules
    (ignore = dirty, and that branch when it is not main), and a head that follows the member's own STOOK. Returns the
    new shadow."""
    _one_branch(root, "add")
    _check_name(m)
    _check_url(m, url)
    mrepo = member_dir(root, m)
    if mrepo.parent.exists():
        raise GriplinkRefusal(f"{m}: {mrepo.parent.name} is already at this root (an existing member, or one left by an "
                              "earlier add); nothing was changed", 3)
    own = f"{m}.griplink/{PIN}"
    if os.path.lexists(root / m) and not ((root / m).is_symlink() and os.readlink(root / m) == own):
        raise GriplinkRefusal(f"{m}: this root has a file, folder or link of that name; give the member another name. "
                              "Nothing was changed", 3)
    mrepo.parent.mkdir(parents=True)
    try:
        gitops.out(root, "clone", "-q", *(["--branch", ref] if ref else []), "--", url, str(mrepo))
    except gitops.GitError:
        import shutil

        shutil.rmtree(mrepo.parent)  # this call made it, and the clone left it unusable
        raise
    own_line = _try(mrepo, "symbolic-ref", "--short", "-q", "HEAD")  # the branch asked for, or the remote's HEAD
    if ref and own_line != ref:  # git clone --branch takes a tag too, and leaves the checkout on no branch
        import shutil

        shutil.rmtree(mrepo.parent)
        raise GriplinkRefusal(f"{m}: {ref} is not a branch of its remote; nothing was added", 3)
    pin = _git(mrepo, "rev-parse", "HEAD")
    gm = str(root / ".gitmodules")
    _git(root, "config", "-f", gm, f"submodule.{m}.path", f"{m}.griplink/{PIN}")
    _git(root, "config", "-f", gm, f"submodule.{m}.url", url)
    _git(root, "config", "-f", gm, f"submodule.{m}.ignore", "dirty")
    if own_line and own_line != "main":  # main is what an absent line means (member_branch)
        _git(root, "config", "-f", gm, f"submodule.{m}.branch", own_line)
    link = root / m
    if not link.is_symlink() and not link.exists():
        link.symlink_to(own)
    _git(root, "add", ".gitmodules", m)
    _git(root, "update-index", "--add", "--cacheinfo", f"160000,{pin},{m}.griplink/{PIN}")
    _set_field(root, f"{m}.griplink/{HEADF}", REFP + member_ref(m))
    return _cut(root, f"add {m} at {pin[:7]}", [_git(root, "rev-parse", "HEAD")])[1]


def _check_set_name(name: str) -> None:
    """A gr2-set name is a config value and later a gate's word, so it is a plain name or it is refused."""
    if not isinstance(name, str) or not declared_sets.SET_NAME.fullmatch(name):
        raise GriplinkRefusal(f"{name!r}: not a set name gr2 takes (letters, digits, '.', '_' and '-'); nothing was "
                              "changed", 4)


def _set_lines(root: Path, m: str, name: str | None) -> None:
    """Write member m's ONE gr2-set line in .gitmodules (spec 14.1: at most one per member), or clear it with None: the
    name checked before any write, then the member's old lines unset and the one line added. Every other key and
    section is kept (git config -f, as add). More than one name is refused, in the reader's words."""
    _check_name(m)
    if isinstance(name, (list, tuple, set)):
        raise GriplinkRefusal(f"member {m!r}: {declared_sets.ONE_SET_PER_MEMBER}, so it takes one set name, got "
                              f"{list(name)!r}; nothing was changed", 4)
    if name is not None:
        _check_set_name(name)
    gm = str(root / ".gitmodules")
    args = ("config", "-f", gm, "--unset-all", f"submodule.{m}.gr2-set")
    proc = gitops.run(root, *args)
    if proc.returncode not in (0, 5):  # 5: there was no line to unset
        raise gitops.GitError(args, proc.returncode, proc.stderr)
    if name is not None:
        _git(root, "config", "-f", gm, "--add", f"submodule.{m}.gr2-set", name)


def _staged_change(root: Path, m: str, pin: str) -> tuple[dict, dict]:
    mrepo = member_dir(root, m)
    return _change_of(root, mrepo, gitops.out_bytes(mrepo, "diff-index", "--cached", "-z", "--no-renames", pin))


def _change_of(root: Path, mrepo: Path, raw_diff: bytes) -> tuple[dict, dict]:
    """(changed, deleted) of a raw -z diff in the member's checkout, each changed blob copied into the root."""
    raw = raw_diff.decode(errors="replace")
    toks, overlay, deleted, i = raw.split("\0"), {}, {}, 0
    while i + 1 < len(toks) and toks[i]:
        f = toks[i][1:].split(" ")
        if f[4][0] == "D":
            deleted[toks[i + 1]] = ("100644", "blob", EMPTY_BLOB)
        else:
            _copy_blob(mrepo, root, f[3])
            overlay[toks[i + 1]] = (f[1], "blob", f[3])
        i += 2
    if deleted:
        _blob(root, b"")
    return overlay, deleted


HELD_NOTE = "gr2-held"  # in the member's own git dir, so it goes when that clone goes


def _note_held(root: Path, mrepo: Path, gc: str | None) -> None:
    """Writes down, in the member's git dir, the workspace change its checkout holds now: the change tree of GripCommit
    `gc`; no change is no note. An empty staged change alone cannot tell a change its person took back from one
    this checkout never got (a member checked out by plain git); this note can."""
    note = _git_dir(mrepo) / HELD_NOTE
    if gc:
        note.write_text(_git(root, "rev-parse", f"{gc}:{GC_TREE}") + "\n", encoding="utf-8", newline="")
    else:
        note.unlink(missing_ok=True)


def _taken_back(root: Path, m: str) -> bool | None:
    """For a member whose staged change is empty: True when its STOOK still holds a change and this checkout held that
    very change (_note_held), so its person took it back; False when the STOOK holds none; None when the STOOK holds
    one this checkout is not known to have held."""
    tree, paths = _stook_change(root, m)
    if not paths:
        return False
    return True if _held(root, m) == tree else None


def _held(root: Path, m: str) -> str:
    """The note _note_held left in member m's git dir: a change tree, or "" for none."""
    try:
        return (_git_dir(member_dir(root, m)) / HELD_NOTE).read_text(encoding="utf-8").strip()
    except (OSError, UnicodeDecodeError):
        return ""


def _stook_change(root: Path, m: str) -> tuple[str | None, set[str]]:
    """The change the STOOK holds for member m: (its change tree, the paths in it), or (None, no paths)."""
    tip = _cur(root, member_ref(m))
    if not tip:
        return None, set()
    tree = _git(root, "rev-parse", f"{tip}:{GC_TREE}")
    ft = _ls_tree(root, tree)
    return tree, {p for f in (FT_OVERLAY, FT_DELETED) if f in ft for p in _ls_tree(root, ft[f][2], recursive=True)}


def _keep_theirs(root: Path, m: str, paths: set[str]) -> None:
    """Refuses a commit of member m's staged `paths` that would drop files of the change its STOOK holds, when this
    checkout is not known to have held that change (_note_held): the person here never saw them. A checkout that did
    hold it may leave any of them out, and one with no note that has every path goes through (made by an older gr2)."""
    tree, theirs = _stook_change(root, m)
    lost = sorted(theirs - paths)
    if not lost or _held(root, m) == tree:
        return
    names = ", ".join(map(next_steps._shown, lost))  # a colleague chose them
    # gr2 checkout refuses over work in any member, so each one with work is stashed, not only this one
    where = " and in ".join(sorted({m, *unstaged(root), *staged(root)[0]}))
    raise GriplinkRefusal(
        f"{m}: the workspace's change to it also has {names}, and this checkout is not known to hold that change, so a "
        f"commit here would drop it; nothing was committed. next: in {where}, git stash; at the root, gr2 checkout; in "
        f"{where}, git stash pop; then gr2 commit -a", 3)


def absent_line(m: str) -> str:
    """What commit says of a member whose STOOK holds a change this checkout is not known to have held."""
    return (f"{m}: this checkout is not known to hold the workspace's change to it, so the change was left in place. "
            "next: gr2 checkout puts it here; to drop it, take it back after that and commit again")


def _field_tree(root: Path, overlay: dict, deleted: dict) -> str:
    ents = [("100644", "blob", _blob(root, FIELD_SCHEMA), FT_SCHEMA), ("100644", "blob", _blob(root, "1"), FT_KIND),
            ("100644", "blob", _blob(root, "main"), FT_REF)]
    if overlay:
        ents.append(("040000", "tree", _build_tree(root, overlay), FT_OVERLAY))
    if deleted:
        ents.append(("040000", "tree", _build_tree(root, deleted), FT_DELETED))
    return _mktree(root, ents)


def _gripcommit_tree(root: Path, pin: str, overlay: dict, deleted: dict, msg: str) -> str:
    return _gripcommit_from_field(root, pin, _field_tree(root, overlay, deleted), msg)


def _gripcommit_from_field(root: Path, pin: str, field_tree: str, msg: str) -> str:
    def split(ident: str) -> tuple[str, str]:
        parts = ident.rsplit(" ", 2)
        return parts[0], " ".join(parts[1:])

    (a_id, a_date), (c_id, c_date) = split(_git(root, "var", "GIT_AUTHOR_IDENT")), split(_git(root, "var", "GIT_COMMITTER_IDENT"))
    return _mktree(root, [
        ("040000", "tree", field_tree, GC_TREE),
        ("040000", "tree", _mktree(root, [("160000", "commit", pin, "0000001")]), GC_PARENTS),
        ("100644", "blob", _blob(root, a_id), GC_AUTHOR), ("100644", "blob", _blob(root, c_id), GC_COMMITTER),
        ("100644", "blob", _blob(root, a_date), GC_ADATE), ("100644", "blob", _blob(root, c_date), GC_CDATE),
        ("100644", "blob", _blob(root, msg + "\n"), GC_MSG)])


def unstaged(root: Path) -> dict[str, list[str]]:
    """{member: tracked paths changed in its work tree but not staged}, as git status names them"""
    out = {}
    for m in _links(root, _git(root, "write-tree")):
        mrepo = member_dir(root, m)
        if (mrepo / ".git").exists():
            paths = [p for p in _git(mrepo, "diff", "--name-only").splitlines() if p]
            if paths:
                out[m] = paths
    return out


def staged(root: Path) -> tuple[list[str], dict[str, str], list[str]]:
    """What `gr2 commit` would take that `unstaged` does not name, checked on EVERY checked-out member (a member that
    also has an unstaged change still gets its staged check). Returns (members with a staged change no GripCommit
    holds yet, {member: first 12 of the pin its checkout lacks}, members git could not be read for). A member with no
    checkout is skipped; one whose checkout lacks its pin is named and not diffed (a diff against a pin it lacks is
    git's raw error); one whose git call fails or times out (rc 124) is named unreadable, never clean."""
    held, pinless, unreadable = [], {}, []
    for m, s in _links(root, _git(root, "write-tree")).items():
        mrepo = member_dir(root, m)
        if not (mrepo / ".git").exists():
            continue
        pin = _ls_tree(root, s)[PIN][2]
        if not _has(mrepo, pin + "^{commit}"):
            pinless[m] = pin[:12]
            continue
        try:
            if _staged_pending(root, m, s):
                held.append(m)
        except gitops.GitError:
            unreadable.append(m)
    return sorted(held), pinless, sorted(unreadable)


UNFINISHED, NOT_ITS_OWN = "unfinished", "not its own"


def _unfinished(mrepo: Path) -> str | None:
    """Why the checkout at `mrepo` (it has a .git) is not one a verb may read as the person's work, or None.
    UNFINISHED: git names a repository of its own there and that repository has no index, as a clone that stopped
    before its files were written leaves; every file of the member would read as staged for deletion. A meant
    `git rm -r .` keeps an index with no entries, so it is finished. NOT_ITS_OWN: git names another top folder, or
    cannot answer: a .git that is damaged or cannot be read is passed over and git answers from the root's repository,
    which has an index. The git dir is git's own answer, so a .git that is a file naming its repository reads as git
    reads it."""
    return _member_state(mrepo)[0]


def _member_state(mrepo: Path) -> tuple[str | None, str]:
    """_unfinished's answer, with git's words (masked) when git failed to answer: often no damage at all, as a member
    another user cloned ("detected dubious ownership"). The top folder is compared as a folder, not as a spelling: git
    answers with the spelling on the disk, and a root reached in another case or another Unicode form (macOS) or
    through a link keeps the spelling it was given."""
    args = ("rev-parse", "--show-toplevel", "--absolute-git-dir")
    got = gitops.run(mrepo, *args)
    if got.returncode:
        return NOT_ITS_OWN, _said(args, got.stderr, got.returncode, mrepo)
    lines = got.stdout.removesuffix("\n").split("\n")  # splitlines() would also cut at U+2028 in a folder's name
    if len(lines) != 2 or not _same_folder(lines[0], mrepo):
        return NOT_ITS_OWN, ""
    return (None if (Path(lines[1]) / "index").exists() else UNFINISHED), ""


def _same_folder(a, b) -> bool:
    """Whether paths a and b name one folder; one that cannot be reached is not the same."""
    try:
        return os.path.samefile(a, b)
    except OSError:
        return False


def _refuse_unfinished(m: str, mrepo: Path, done: str | None, verb: str) -> None:
    """Refuses, rc 3, member m's checkout when _unfinished names it, so no verb reads it as work: `done` names what
    was not done ("committed"); status, which writes nothing, passes None. When git failed to answer, its words are
    in the refusal. No step it names removes the folder: it may hold the only copy of a commit (a pin promoted there
    and not pushed). An index is rebuilt in place, and files that are there are left as they are."""
    state, said = _member_state(mrepo)
    if state is None:
        return
    nothing = f"; nothing was {done}" if done else ""
    if state == UNFINISHED:
        raise GriplinkRefusal(f"{m}: its checkout in {m}.griplink/{PIN} has no index (a clone that stopped, or an index "
                              f"removed by hand){nothing}. next: rebuild it with git -C {next_steps._shown(str(mrepo))} "
                              f"reset -q, then put back any missing file with git -C {next_steps._shown(str(mrepo))} "
                              "checkout-index -a -q (neither changes a file that is there; the second exits 1 when a "
                              f"file there holds a change of yours, which is fine), then gr2 {shlex.quote(verb)} again", 3)
    fix = "fix what git names" if said else "repair its .git"
    why = said or "its .git is damaged or cannot be read"
    raise GriplinkRefusal(f"{m}: {m}.griplink/{PIN} is not read by git as a repository of its own ({why}){nothing}. "
                          f"next: {fix}, then gr2 {shlex.quote(verb)} again; if it cannot be repaired, move "
                          f"{next_steps._shown(str(mrepo))} aside and keep it, since it may hold commits no remote has", 3)


def _pins_held(root: Path, done: str, verb: str) -> None:
    """Refuses, rc 3, the first checked-out member whose checkout did not finish or is not its own (_unfinished), or
    does not hold its recorded pin (a diff against a pin it lacks is git's raw error). A member with no checkout is
    skipped."""
    for m, s in _links(root, _git(root, "write-tree")).items():
        pin = _ls_tree(root, s)[PIN][2]
        if (member_dir(root, m) / ".git").exists():
            _refuse_unfinished(m, member_dir(root, m), done, verb)
        if (member_dir(root, m) / ".git").exists() and not _has(member_dir(root, m), pin + "^{commit}"):
            raise GriplinkRefusal(f"{m}: its checkout does not hold its recorded pin {pin[:12]}; nothing was {done}. "
                                  f"next: fetch {pin[:12]} into {m} from where it was made, or move the pin, then "
                                  f"gr2 {shlex.quote(verb)} again", 3)


def commit(root: Path, message: str, stage_all: bool = False) -> dict:
    """Each member's STAGED change becomes the next GripCommit on its STOOK (the member's git untouched); then the
    STOOK and the SHADOW are cut together. `all` first stages each member's tracked changes, as git commit -a does.
    A change its person took back whole is a new GripCommit that holds no change; a member that never held the change
    its STOOK names is left as it is, and named, and one whose staged change would drop files of such a change refuses
    before any name moves (_keep_theirs). Nothing new refuses with git's own words and exit 1. Never pushes."""
    _one_branch(root, "commit")
    _pins_held(root, "committed", "commit")
    if stage_all:
        for m in _links(root, _git(root, "write-tree")):
            if (member_dir(root, m) / ".git").exists():
                _git(member_dir(root, m), "add", "-u")
        own = root_changes(root)[1]  # without members' links: something else standing there does not take the member out
        if own:
            _git(root, "add", "-u", "--pathspec-from-file=-", "--pathspec-file-nul",
                 input="".join(f":(top,literal){p}\0" for p in own))
    own = root_changes(root)[0]
    moved, skipped, absent, taken_back, changes = [], [], [], [], []
    for m, s in _links(root, _git(root, "write-tree")).items():  # every member is read before any name moves
        if not (member_dir(root, m) / ".git").exists():
            skipped.append(m)
            continue
        pin = _ls_tree(root, s)[PIN][2]
        overlay, deleted = _staged_change(root, m, pin)
        if overlay or deleted:
            _keep_theirs(root, m, set(overlay) | set(deleted))
        else:
            back = _taken_back(root, m)
            if back is None:
                absent.append(m)
            if not back:
                continue
            taken_back.append(m)
        changes.append((m, pin, overlay, deleted))
    for m, pin, overlay, deleted in changes:
        gt = _gripcommit_tree(root, pin, overlay, deleted, message)
        old = _cur(root, member_ref(m))
        if old and _git(root, "rev-parse", f"{old}:{GC_TREE}") == _ls_tree(root, gt)[GC_TREE][2]:
            _note_held(root, member_dir(root, m), old)
            continue
        new = _git(root, "commit-tree", gt, *(["-p", old] if old else []), input=message + "\n")
        _git(root, "update-ref", member_ref(m), new)
        _note_held(root, member_dir(root, m), new)
        moved.append(m)
    if not moved and not own and not _pending(root):
        now = {p: _follow(root, v) for p, v in _stook_fields(root).items()}
        then = _fields(root, _tree_of(root, "HEAD"))
        if all(now.get(p) == then.get(p) for p in set(now) | set(then)):
            un = unstaged(root)
            lines = [f"{m}: changes not staged for commit: {' '.join(ps)}" for m, ps in un.items()]
            mine = root_changes(root)[1]
            if mine:
                lines.append(f"the root's own files: changes not staged for commit: {' '.join(mine)}")
            lines.append('no changes added to commit (use "git add" inside a member, or "gr2 commit -a")' if un or mine
                         else "nothing to commit, working tree clean")
            lines += [absent_line(m) for m in absent]
            raise GriplinkRefusal("\n".join(lines), 1)
    stook, shadow = _cut(root, message, [_git(root, "rev-parse", "HEAD")])
    return {"moved": moved, "skipped": skipped, "absent": absent, "taken_back": taken_back, "stook": stook, "shadow": shadow,
            "root": own}


def _holds_change(root: Path, ref: str) -> bool:
    """True when the member chain at `ref` ends in a change; a chain whose change was taken back ends in none."""
    tip = _cur(root, ref)
    return bool(tip and {FT_OVERLAY, FT_DELETED} & set(_ls_tree(root, _git(root, "rev-parse", f"{tip}:{GC_TREE}"))))


def travelling(root: Path) -> list[str]:
    """The members whose committed change is in the workspace and in no repository of their own yet."""
    return [m for m in _links(root, _git(root, "write-tree")) if _holds_change(root, member_ref(m))]


def status(root: Path) -> dict:
    """What a commit would cut, and what it would not take. {"moved": entries whose name now resolves to another sha
    than the shadow holds ("api", or "api/r1" for a record), "unstaged": {member: tracked paths not staged},
    "staged": [members with a staged change no GripCommit holds], "pinless": {member: pin it lacks, 12 chars},
    "unreadable": [members git could not be read for], "branch": the root branch, "upstream": its upstream
    ("origin/main"), or "none" when it has none, "own": {member: (branch, commit)} for a member whose own commits are
    past its pin with nothing else staged, "travelling": as travelling() says, "free": [members `gr2 change` can take: edits, nothing staged, on a branch]}.
    A checkout that did not finish or is not its own refuses (_refuse_unfinished): its staged deletions are no change
    of the person's."""
    for m in _links(root, _git(root, "write-tree")):
        if (member_dir(root, m) / ".git").exists():
            _refuse_unfinished(m, member_dir(root, m), None, "status")
    now = {p: _follow(root, v) for p, v in _stook_fields(root).items()}
    then = _fields(root, _tree_of(root, "HEAD"))
    moved = sorted(_show(p) for p in set(now) | set(then) if now.get(p) != then.get(p))
    branch = _try(root, "symbolic-ref", "--short", "-q", "HEAD") or "a detached HEAD"
    up = _try(root, "rev-parse", "--abbrev-ref", "--symbolic-full-name", "@{u}")
    upstream = up if up else "none"
    held, pinless, unreadable = staged(root)
    edits = unstaged(root)
    own = {m: at for m in held if (at := _own_commits(root, m))}
    free = [m for m in edits if (m not in held or m in own)
            and _try(member_dir(root, m), "symbolic-ref", "--short", "-q", "HEAD")
            and gitops.run(member_dir(root, m), "diff", "--cached", "--quiet").returncode == 0]
    mine = root_changes(root) if _cur(root, "HEAD") else ([], [])
    return {"moved": moved, "unstaged": edits, "staged": [m for m in held if m not in own], "pinless": pinless,
            "unreadable": unreadable, "branch": branch, "upstream": upstream, "own": own, "free": free,
            "root_staged": mine[0], "root_unstaged": mine[1], "unlinked": unlinked(root) if _cur(root, "HEAD") else [],
            "travelling": travelling(root)}


def _own_commits(root: Path, m: str) -> tuple[str, str] | None:
    """(branch, commit) when all that member m holds past its pin is its own commits: HEAD is past the pin and the index
    is HEAD's. The staged check reads the index against the PIN, so such a member would else read as staged work."""
    mrepo = member_dir(root, m)
    pin = _ls_tree(root, _links(root, _git(root, "write-tree"))[m])[PIN][2]
    head = _try(mrepo, "rev-parse", "-q", "--verify", "HEAD^{commit}")
    if (not head or head == pin or gitops.is_ancestor(mrepo, pin, head) is not True
            or gitops.run(mrepo, "diff", "--cached", "--quiet").returncode):
        return None
    return _try(mrepo, "symbolic-ref", "--short", "-q", "HEAD") or "a detached HEAD", head


def status_lines(found: dict) -> list[str]:
    """status as a reader sees it: "on <branch>, upstream <name or none>; nothing to commit" or "...; changes to
    commit: <entries>", then each member's unstaged tracked changes, as git status names them, then each member whose
    staged change `gr2 commit` would take (no paths; a member with both kinds gets both lines), then each member whose
    checkout lacks its pin, then each member git could not be read for."""
    own, free = found.get("own", {}), found.get("free", [])
    lines = [f"status: on {found['branch']}, upstream {found['upstream']}; " + (
        "changes to commit: " + ", ".join(found["moved"]) if found["moved"] else "nothing to commit")]
    if found.get("root_staged"):
        lines.append(f"the root's own files: changes to commit: {' '.join(found['root_staged'])}")
    if found.get("root_unstaged"):
        lines.append(f"the root's own files: changes not staged for commit: {' '.join(found['root_unstaged'])} "
                     '(use "git add" at the root, or "gr2 commit -a")')
    lines += [f"{m}: its link at the root is gone, or something else stands there (move that aside; gr2 checkout puts the "
              "link back)" for m in found.get("unlinked", [])]
    lines += [f'{m}: changes not staged for commit: {" ".join(ps)} (use "git add" inside {m}, or "gr2 commit -a")'
              for m, ps in found["unstaged"].items()]
    if free:
        lines.append("for a branch in each member, which gr2 review pin takes: gr2 change <branch> -m <message> "
                     + " ".join(f"--repo-path {shlex.quote(m)}" for m in free) + ", at the root")
    lines += [f'{m}: changes staged for gr2 commit (use "gr2 commit")' for m in found.get("staged", [])]
    lines += [f"{m}: its own commit {sha[:12]} on {branch} is past the pin (gr2 review pin takes it into a review)"
              for m, (branch, sha) in own.items()]
    if found.get("travelling"):
        lines.append(f"{', '.join(found['travelling'])}: a committed change that is not in the member's own repository yet")
    lines += [f"{m}: its checkout does not hold its recorded pin {pin}" for m, pin in found.get("pinless", {}).items()]
    lines += [f"{m}: git could not be read for its staged change (unreadable, not clean)" for m in found.get("unreadable", [])]
    return lines


def member_lines(root: Path) -> list[str]:
    """One line per member, clean or not, in the words and the order `gr2 status` gives at a store root: its state,
    branch, head, pin, how far it is ahead of and behind its upstream, and how many entries are not committed."""
    from concurrent.futures import ThreadPoolExecutor

    from .grip_cli import _store_status_line

    pins = {m: _ls_tree(root, s)[PIN][2] for m, s in sorted(_links(root, _git(root, "write-tree")).items())}
    with ThreadPoolExecutor(max_workers=8) as pool:  # each row asks its remote, as the store's status does
        rows = list(pool.map(lambda m: _member_row(root, m, pins[m]), pins))
    return [_store_status_line(row) + row["note"] for row in rows]


def _member_row(root: Path, m: str, pin: str) -> dict:
    """A member against its pin and its upstream: the upstream of the branch it is on, or the branch the root
    records for it, or the remote's own HEAD."""
    mrepo = member_dir(root, m)
    from .grip_cli import _NOT_INSPECTED, STORE_STATUS_NOTES, _member_inspection

    head = _try(mrepo, "rev-parse", "-q", "--verify", "HEAD^{commit}") if (mrepo / ".git").exists() else None
    row = {"name": m, "pin": pin, "head": head}
    if head is None:
        return {**row, **_NOT_INSPECTED, "state": "cannot-measure", "note": "  (not checked out here; gr2 checkout brings it)"}
    up = _try(mrepo, "rev-parse", "--abbrev-ref", "--symbolic-full-name", "@{u}")
    if not up and _try(root, "config", "--blob", "HEAD:.gitmodules", f"submodule.{m}.branch"):
        try:  # after a clone a member stands on no branch, so the root's line says which one it was taken from
            up = f"origin/{member_branch(root, m, 'read')}"
        except GriplinkRefusal:
            return {**row, **_NOT_INSPECTED, "state": "cannot-measure",
                    "note": f"  (its .gitmodules branch line is no branch name; fix submodule.{m}.branch and commit)"}
    up = up or _try(mrepo, "rev-parse", "--abbrev-ref", "origin/HEAD") or ""
    remote, _, branch = up.partition("/")
    tip, why = gitops.branch_now(mrepo, remote, branch) if branch else (None, "it has no upstream branch")
    if tip is None:
        return {**row, **_member_inspection(mrepo, None), "state": "cannot-measure", "note": f"  ({why})"}
    if gitops.is_ancestor(mrepo, pin, tip) is not True:
        state, note = "missing", "  (the upstream branch does not contain the pin)"
    else:
        state = "unpinned" if head != pin else "stale" if tip != pin else "upstream"
        note = STORE_STATUS_NOTES.get(state, "")
    return {**row, **_member_inspection(mrepo, tip), "state": state, "note": note}


def record(root: Path, m: str, rid: str, text: str = "", kind: str = "review") -> str:
    """Append to record <rid>'s chain under member <m>, like a commit: the record names the member's pin. A new entry
    follows the record's branch; a pinned one stays pinned (moving a branch never re-attaches a detached head).
    Returns the record's new tip."""
    _check_name(m)
    _check_name(rid)
    links = _links(root, _git(root, "write-tree"))
    if m not in links:
        raise GriplinkRefusal(f"{m}: not a member of this workspace; nothing was recorded", 3)
    for path in _stook_fields(root):  # the chain is __records__/<id>, so one id under two members would share it
        parts = path.split("/")
        if len(parts) == 4 and parts[1] == RECS and parts[2] == rid and parts[0] != f"{m}.griplink":
            raise GriplinkRefusal(f"{rid}: a record of {parts[0][: -len('.griplink')]}; one record id belongs to one "
                                  "member; nothing was recorded", 3)
    pin = _ls_tree(root, links[m])[PIN][2]
    tree = _mktree(root, [("100644", "blob", _blob(root, kind), REC_KIND), ("100644", "blob", _blob(root, rid), REC_ID),
                          ("100644", "blob", _blob(root, text), REC_TEXT), ("100644", "blob", _blob(root, pin), REC_COMMIT)])
    old = _cur(root, record_ref(rid))
    tip = _git(root, "commit-tree", tree, *(["-p", old] if old else []), input="record\n")
    _git(root, "update-ref", record_ref(rid), tip, *([old] if old else []))
    path = f"{m}.griplink/{RECS}/{rid}/{HEADF}"
    if path not in _stook_fields(root):
        _set_field(root, path, REFP + record_ref(rid))
    return tip


def _entry(root: Path, m: str, rid: str | None) -> tuple[str, str]:
    """The field path and the branch an entry follows: member <m>'s head, or record <rid>'s under it."""
    _check_name(m)
    if rid is not None:
        _check_name(rid)
    if m not in _links(root, _git(root, "write-tree")):
        raise GriplinkRefusal(f"{m}: not a member of this workspace; nothing was changed", 3)
    if rid is None:
        return f"{m}.griplink/{HEADF}", member_ref(m)
    path = f"{m}.griplink/{RECS}/{rid}/{HEADF}"
    if path not in _stook_fields(root):
        raise GriplinkRefusal(f"{m}/{rid}: no such record under {m}; nothing was changed", 3)
    return path, record_ref(rid)


def pin(root: Path, m: str, rid: str | None = None) -> str:
    """The entry's head becomes the sha its branch points at now (detached: it stops following). Returns the sha."""
    path, branch = _entry(root, m, rid)
    sha = _cur(root, branch)
    if not sha:
        raise GriplinkRefusal(f"{_show(path)}: its branch holds nothing yet, so there is no sha to pin; nothing was "
                              "changed", 3)
    _set_field(root, path, sha)
    return sha


def follow(root: Path, m: str, rid: str | None = None) -> str:
    """The entry's head follows its branch again. Returns the branch."""
    path, branch = _entry(root, m, rid)
    _set_field(root, path, REFP + branch)
    return branch


def _is_the_change(mrepo: Path, path: str, overlay: list[tuple[str, str, str]], deleted: list[str]) -> bool:
    """True when a member's uncommitted state at `path` is exactly what the workspace change applies there (staged and
    in the work tree), as after gr2 commit, which leaves the member's own git alone: checking out again loses nothing."""
    blobs = {p: b for p, _, b in overlay}
    staged = gitops.run(mrepo, "ls-files", "-s", "-z", "--", f":(literal){path}", binary=True).stdout
    staged = staged.decode("utf-8", "surrogateescape").split("\0")[0]
    if path in blobs:
        on_disk = gitops.run(mrepo, "hash-object", "--no-filters", "--", path)
        return (staged.split(" ")[1:2] == [blobs[path]] and on_disk.returncode == 0
                and on_disk.stdout.strip() == blobs[path])
    if path in deleted:
        return not staged and not os.path.lexists(mrepo / path)
    return False


def _change_in(root: Path, shadow: str | None, m: str) -> tuple[list[tuple[str, str, str]], list[str]]:
    """The workspace change a shadow applies to member m: (overlay as (path, mode, blob), deleted paths)."""
    overlay: list[tuple[str, str, str]] = []
    deleted: list[str] = []
    s = _links(root, _tree_of(root, shadow)).get(m) if shadow else None
    e = _ls_tree(root, s) if s else {}
    head = _git(root, "cat-file", "blob", e[HEADF][2]) if HEADF in e else ""
    if head and not head.startswith(REFP):  # in a shadow the head is always a sha
        ft = _ls_tree(root, _git(root, "rev-parse", f"{head}:{GC_TREE}"))
        if FT_OVERLAY in ft:
            overlay = [(p, mode, b) for p, (mode, _, b) in _ls_tree(root, ft[FT_OVERLAY][2], recursive=True).items()]
        if FT_DELETED in ft:
            deleted = list(_ls_tree(root, ft[FT_DELETED][2], recursive=True))
    return overlay, deleted


def _would_overwrite(mrepo: Path, tree: str, extra: list[str] = ()) -> list[str]:
    """The member's untracked and ignored files that checking out `tree` (plus the paths in `extra`) would overwrite:
    one at a path the tree puts a file, or where it needs a directory, or a directory where it puts a file. Plain git
    checkout refuses the untracked ones and overwrites the ignored ones; gr2 refuses both, since an ignored file at a
    path a tree starts tracking is still the user's own (a local .env, say)."""
    def loose(*spec: str) -> list[str]:
        raw = gitops.out_bytes(mrepo, "status", "--porcelain=v1", "-z", "--untracked-files=all", *spec)
        return [e[3:] for e in raw.decode("utf-8", "surrogateescape").split("\0")
                if len(e) > 3 and e[2] == " " and e[:2] in ("??", "!!")]
    found = loose("--ignored=matching")
    if not found:
        return []
    listed = gitops.out_bytes(mrepo, "ls-tree", "-r", "-z", "--name-only", tree)
    # Where the member's filesystem folds case or Unicode normalization (git sets core.ignorecase and
    # core.precomposeunicode at clone), NEW.txt and new.txt, or the NFC and NFD spellings of café.txt, are one
    # file, so the paths are compared folded.
    def flag(k: str) -> bool:
        return gitops.run(mrepo, "config", "--bool", k).stdout.strip() == "true"
    ic, nf = flag("core.ignorecase"), flag("core.precomposeunicode")
    def fold(s: str) -> str:
        if nf or ic:
            s = unicodedata.normalize("NFC", s)
        return s.casefold() if ic else s
    wanted = set(listed.decode("utf-8", "surrogateescape").split("\0")) - {""}
    wanted = {fold(w) for w in wanted | set(extra)}
    # git names an ignored directory once (build/), not its files; one the tree writes into, or writes as a file, is
    # read file by file, so a file the tree only adds beside the ignored ones refuses nothing
    files = []
    for u in found:
        d = fold(u.rstrip("/"))
        if not u.endswith("/"):
            files.append(u)
        elif any(w == d or w.startswith(d + "/") for w in wanted):
            files += loose("--ignored=traditional", "--", ":(literal)" + u)
    return [u for u in files if fold(u) in wanted or any(
        w.startswith(fold(u) + "/") or fold(u).startswith(w + "/") for w in wanted)]


def carried(root: Path, m: str, checkout: Path, head: str) -> bool:
    """True when member m's change is carried on the root and not held by ``head`` in its checkout: m's STOOK chain
    exists (13.1) and some path of the change HEAD's shadow applies to m differs at ``head`` (a blob or mode not there,
    or a deleted path still present). A change already committed in the member, then recorded by a root commit, is
    held, so it is not carried; review pin binds that member commit as before."""
    if _cur(root, member_ref(m)) is None:
        return False
    overlay, deleted = _change_in(root, "HEAD", m)
    # Each path is read literally: as a pathspec, `:/x` (a directory named `:`) is the top-level x, which could answer
    # for an absent path and read a carried change as held.
    for p, mode, blob in overlay:
        got = gitops.git(checkout, "--literal-pathspecs", "ls-tree", head, "--", p)
        row = got.stdout.split("\t", 1)[0].split() if got.returncode == 0 else []
        if len(row) != 3 or row[0] != mode or row[2] != blob:
            return True
    for p in deleted:
        got = gitops.git(checkout, "--literal-pathspecs", "ls-tree", head, "--", p)
        # A read that gave no answer (a failed ls-tree, or the bound's rc 124 with empty stdout) is not "the path is
        # gone": it reads as carried, as the loop above does, so a publish never goes without the change.
        if got.returncode != 0 or got.stdout.strip():
            return True
    return False


def _left_behind(mrepo: Path, pins, kept) -> str | None:
    """The member's commit a move off its HEAD would leave on no branch, or None. Not one: a commit a branch, a remote
    branch or a tag holds, one that a recorded pin of `pins` holds, and one whose files the workspace change already
    holds (`kept`: (overlay, deleted) pairs), since then the work is in the workspace. Plain git warns when a checkout
    leaves commits behind; `submodule update` and a checkout run by a tool do not."""
    head = _try(mrepo, "rev-parse", "-q", "--verify", "HEAD^{commit}")
    held = [p for p in dict.fromkeys(pins) if p and _has(mrepo, f"{p}^{{commit}}")]
    if not head or not _try(mrepo, "rev-list", "-n1", head, "--not", "--branches", "--remotes", "--tags", *held):
        return None
    there = _ls_tree(mrepo, f"{head}^{{tree}}", recursive=True)
    for overlay, deleted in kept:
        want = _ls_tree(mrepo, f"{held[0]}^{{tree}}", recursive=True) if held else {}
        for path in deleted:
            want.pop(path, None)
        want.update({path: (mode, "blob", sha) for path, mode, sha in overlay})
        if want == there:
            return None
    return head


def _plan(root: Path, rev: str, committed_from: str | None = None) -> list[tuple]:
    """Read and check what a checkout of shadow `rev` would write, writing nothing: each name, each url, each path and
    mode of each workspace change (the root's remote wrote them), and each member checkout that already exists, which
    must have finished and be its own (_unfinished), hold no uncommitted work, hold the pin, and have no untracked file
    in the way; a member's place with no checkout must be empty. Returns the checkout's plan,
    [(member, url, pin, overlay, deleted)]. A pull runs it on the remote shadow before it moves any ref."""
    gm = ["-f", str(root / ".gitmodules")] if rev == "HEAD" else ["--blob", f"{rev}:.gitmodules"]
    plan = []
    for m, s in _links(root, _git(root, "rev-parse", f"{rev}^{{tree}}")).items():
        _check_name(m)
        url = _git(root, "config", *gm, f"submodule.{m}.url")
        _check_url(m, url)
        e = _ls_tree(root, s)
        overlay, deleted = _change_in(root, rev, m)
        was_overlay, was_deleted = _change_in(root, committed_from, m) if committed_from else ([], [])
        for p, mode, _ in overlay:
            _check_path(m, p)
            if mode not in _MODES:
                raise GriplinkRefusal(f"{m}: the workspace change gives {p!r} mode {mode}, which gr2 will not write; "
                                      "nothing was checked out", 3)
        for p in deleted:
            _check_path(m, p)
        mrepo = member_dir(root, m)
        if not (mrepo / ".git").exists() and os.path.lexists(mrepo) and (
                mrepo.is_symlink() or not mrepo.is_dir() or any(mrepo.iterdir())):
            # checkout moves a finished clone into this place; whatever is here is the person's, never cloned over,
            # except a git dir a copy into place (_carry_over) held under a hidden name when it was killed: a folder
            # named as _carry_over names it (_HELD) that holds only names git keeps in a git
            # dir is that, never a person's files, so the text says to remove it
            held = sorted(p.name for p in mrepo.iterdir() if _HELD.fullmatch(p.name) and not p.is_symlink()
                          and p.is_dir() and _only_git_names(p)) \
                if mrepo.is_dir() and not mrepo.is_symlink() else []
            where = f"{m}.griplink/{PIN}"
            if held and len(held) == len(os.listdir(mrepo)):
                raise GriplinkRefusal(f"{m}: {where} holds no checkout, only the hidden folder "
                                      f"{', '.join(f'{where}/{h}' for h in held)}, the git dir of a copy into place "
                                      "that was stopped; nothing was checked out. next: remove that folder, then gr2 "
                                      "checkout again", 3)
            hidden = (f", among them the hidden folder {', '.join(f'{where}/{h}' for h in held)}, the git dir of a "
                      "copy into place that was stopped (remove that folder)") if held else ""
            raise GriplinkRefusal(f"{m}: {where} holds files but no checkout; nothing was checked out. "
                                  f"next: move them aside{hidden}, then gr2 checkout again", 3)
        if (mrepo / ".git").exists():
            _refuse_unfinished(m, mrepo, "checked out", "checkout")
            raw = gitops.out_bytes(mrepo, "status", "--porcelain=v1", "-z", "--untracked-files=all")
            entries = [e for e in raw.decode("utf-8", "surrogateescape").split("\0") if len(e) > 3 and e[2] == " "]
            dirty = [e[3:] for e in entries if not e.startswith("??") and not _is_the_change(mrepo, e[3:], overlay, deleted)
                     and not _is_the_change(mrepo, e[3:], was_overlay, was_deleted)]
            if dirty:
                raise GriplinkRefusal(f"{m}: uncommitted work in {', '.join(dirty)}; nothing was checked out. next: "
                                      "commit it into the workspace with gr2 commit, or discard it yourself", 3)
            pins = [e[PIN][2]] + [_pins(root, r).get(m) for r in ("HEAD", committed_from) if r]
            lone = _left_behind(mrepo, pins, [(overlay, deleted), (was_overlay, was_deleted)])
            if lone:
                raise GriplinkRefusal(f"{m}: your own commit {lone[:12]} there is on no branch, and this would leave it "
                                      "behind; nothing was checked out. next: gr2 commit takes its files into the "
                                      f"workspace; to keep the commit itself, git -C {shlex.quote(m)} branch <name>. "
                                      "Then run this again", 3)
            listed = gitops.run(mrepo, "ls-tree", "-r", "-z", "--name-only", e[PIN][2], binary=True)
            if listed.returncode:
                raise GriplinkRefusal(f"{m}: its checkout does not hold the pin {e[PIN][2][:12]}; nothing was checked "
                                      "out. next: fetch in the member, then check out again", 3)
            hit = _would_overwrite(mrepo, e[PIN][2], [p for p, _, _ in overlay])
            if hit:
                raise GriplinkRefusal(f"{m}: checkout would overwrite {', '.join(hit)} in the member's checkout "
                                      "(untracked or ignored there); nothing was checked out. next: move them aside, "
                                      "or add them in the member and commit them into the workspace with gr2 commit",
                                      3)
        plan.append((m, url, e[PIN][2], overlay, deleted))
    return plan


# the hidden name _carry_over's mkdtemp gives the .git it copies, and the names a git dir it copied can hold
_HELD_PREFIX = ".git-gr2-copy-"  # gr2's own, so no folder a person names (.git-template) reads as it
_HELD = re.compile(re.escape(_HELD_PREFIX) + r"[a-z0-9_]{8}")
_GIT_DIR_NAMES = frozenset({"HEAD", "config", "description", "hooks", "info", "objects", "refs", "packed-refs", "logs",
                            "index", "FETCH_HEAD", "ORIG_HEAD", "shallow", "branches", "modules", "worktrees",
                            "COMMIT_EDITMSG", "lfs", HELD_NOTE})


def _only_git_names(p: Path) -> bool:
    """Whether folder p holds only names git keeps in a git dir; one that cannot be listed is not said to."""
    try:
        return set(os.listdir(p)) <= _GIT_DIR_NAMES
    except OSError:
        return False


def checkout(root: Path, committed_from: str | None = None) -> dict[str, int]:
    """Each member at its pin, its workspace change applied and staged, not committed. Returns {member: paths}.

    Everything is read and checked before any member moves (_plan). Then git writes every file: update-index takes the
    path first (git's own path check), then checkout-index writes it; a deletion goes through git rm. Python writes
    no file of a member, only the note of what it holds in its git dir (_note_held).

    `committed_from` (a pull) is the shadow the members were checked out from: its change is committed, so a member
    holding exactly it is not uncommitted work.

    A member with no checkout is built in its scratch (_scratch) and moved into place only when it is done: cloned,
    its pin fetched by its id when the clone lacks it (as pull does), checked out, its change applied. Any failure
    removes the scratch, so a checkout stopped half way (a pin its remote does not serve, a failing filter, a full disk)
    leaves nothing in the member's place for a later verb to read as work; one killed leaves the scratch, which the
    next checkout or pull removes."""
    plan = _plan(root, "HEAD", committed_from)
    heads = _fields(root, _tree_of(root, "HEAD"))
    applied = {}
    for m, url, pin, overlay, deleted in plan:
        mrepo = member_dir(root, m)
        # one member is finished before the next starts, so a refusal here names those already checked out
        left = _not_checked_out(m, list(applied))
        if (mrepo / ".git").exists():
            try:
                _git(mrepo, "checkout", "-q", "--detach", "-f", pin)
            except gitops.GitError as e:
                raise GriplinkRefusal(f"{m}: cannot check out its pin {pin[:12]}: {e}; {left}. next: fetch the pin "
                                      f"into {m}, or push it from the desk that made it, then gr2 checkout again",
                                      3) from e
            _apply_change(root, m, mrepo, overlay, deleted,
                          f"; {m} is at its pin {pin[:12]} without all of its change{_already(list(applied))}")
            _note_held(root, mrepo, heads.get(f"{m}.griplink/{HEADF}"))
        else:
            st = _scratch(root, m)
            try:
                _scratch_at_pin(root, m, url, pin, left)
                _apply_change(root, m, st, overlay, deleted, f"; {left}")
                _note_held(root, st, heads.get(f"{m}.griplink/{HEADF}"))
                mrepo.parent.mkdir(parents=True, exist_ok=True)
                was = mrepo.is_dir()
                if was:
                    mrepo.rmdir()  # empty: _plan refuses any other
                try:
                    st.rename(mrepo)
                except OSError as e:  # Windows: a handle open in the scratch (an indexer); any OS: another disk
                    if was:
                        mrepo.mkdir(exist_ok=True)
                    if not _other_disk(e):
                        raise GriplinkRefusal(f"{m}: could not move its checkout into place: {e}; {left}. next: "
                                              "gr2 checkout again", 3) from e
                    _carry_over(m, st, mrepo, was, left, list(applied))
            except BaseException as exc:
                _drop_scratch(root, [m], exc, "checked out")
                raise
        link = root / m
        if not link.is_symlink() and not link.exists():
            link.symlink_to(f"{m}.griplink/{PIN}")
        applied[m] = len(overlay) + len(deleted)
    return applied


def _already(done: list[str]) -> str:
    """" (already checked out: a, b)" for the members checkout finished before the one it stopped at; "" for none."""
    return f" (already checked out: {', '.join(done)})" if done else ""


def _not_checked_out(m: str, done: list[str]) -> str:
    """What a refusal inside checkout's loop says it leaves: member m not checked out, and the members before it
    checked out (they stand), when there are any."""
    return f"{m} was not checked out{_already(done)}"


def _other_disk(e: OSError) -> bool:
    """Whether a rename failed because its two ends lie on different disks: EXDEV, or on Windows ERROR_NOT_SAME_DEVICE
    (17). Asked by number, never by the message's text."""
    return e.errno == errno.EXDEV or getattr(e, "winerror", None) == 17


def _carry_over(m: str, st: Path, mrepo: Path, was: bool, left: str, done: list[str]) -> None:
    """Member m's finished scratch `st` copied into its place `mrepo`, for a root whose git dir lies on another disk
    than its files (git clone --separate-git-dir), where no rename can move it. Nothing half is ever read as work: the
    files go first (links kept as links, modes kept), then the .git under another name inside the place, then that is
    renamed to .git as the last act. Until then the place holds files and no .git, which _plan refuses and names.

    The index is refreshed before that rename, with the git dir named: the copies have new inodes and times, and a .git
    that appeared holding the old ones would show git's plumbing (git diff-files) every file as changed until something
    refreshed it. After the rename nothing is left to write.

    On any failure, an interrupt too, the place is emptied back to how it was (absent, or an empty folder); a place
    that cannot be emptied is named in the refusal. Then the scratch is removed; one that cannot be is named in a
    refusal, and the member stands at its pin."""
    mrepo.mkdir(exist_ok=True)
    try:
        shutil.copytree(st, mrepo, symlinks=True, dirs_exist_ok=True,
                        ignore=lambda d, names: [".git"] if Path(d) == st else [])
        held = Path(tempfile.mkdtemp(prefix=_HELD_PREFIX, dir=mrepo))
        shutil.copytree(st / ".git", held, symlinks=True, dirs_exist_ok=True)
        gitops.run(mrepo, f"--git-dir={held}", f"--work-tree={mrepo}", "update-index", "-q", "--refresh")
        held.rename(mrepo / ".git")
    except BaseException as exc:
        try:
            rmtree_or_refuse(mrepo)
            if was:
                mrepo.mkdir()
            stays = ""
        except (IncompleteRemoval, OSError) as e:
            stays = f"; and its place could not be emptied: {e}"
        if not isinstance(exc, Exception):
            raise
        # copytree goes on past a file it cannot copy and raises once at the end, every failure in a list
        said = exc.args[0][0][2] if isinstance(exc, shutil.Error) and exc.args and exc.args[0] else exc
        raise GriplinkRefusal(f"{m}: could not copy its checkout into place from the disk of the root's git dir: "
                              f"{said}{stays}; {left}. next: fix what the system names"
                              f"{', remove what is left in its place' if stays else ''}, then gr2 checkout again",
                              3) from exc
    try:  # as the rename would have moved it away
        rmtree_or_refuse(st)
    except IncompleteRemoval as e:  # the member stands; only the copy it was made from is left
        raise GriplinkRefusal(f"{m}: checked out at its pin{_already(done)}, but its scratch could not be removed: "
                              f"{e}. next: remove it, then gr2 checkout again", 3) from e


def _scratch_at_pin(root: Path, m: str, url: str, pin: str, left: str) -> None:
    """Member m's scratch, cloned from `url` with its pin checked out. A pull's scratch is taken as it is only when it
    is a clone with no files written yet (no index, no index.lock, nothing beside its .git) that holds this pin and
    came from this url; anything else is removed and cloned again. git's words in a refusal go through
    gitops.shown_git_text, since a member's url can carry a credential; `left` says what the refusal leaves
    (_not_checked_out). The remote does not serve the pin only when git's words for the fetch by its id say so
    (_refused); any other failed fetch is that the remote could not be asked."""
    st = _scratch(root, m)
    if not (st.is_dir() and os.listdir(st) == [".git"] and _unfinished(st) == UNFINISHED
            and not (st / ".git" / "index.lock").exists() and _has(st, f"{pin}^{{commit}}")
            and _try(st, "config", "--get", "remote.origin.url") == url):
        try:
            rmtree_or_refuse(st)
        except IncompleteRemoval as e:
            raise GriplinkRefusal(f"{m}: its scratch could not be removed: {e}; {left}", 3) from e
        st.parent.mkdir(parents=True, exist_ok=True)
        try:
            gitops.out(root, "clone", "-q", "--no-checkout", "--", url, str(st))
        except gitops.GitError as e:
            raise GriplinkRefusal(f"{m}: cannot clone it from {gitops._shown_arg(url)}: {e}; {left}. next: check the "
                                  "url in .gitmodules, then gr2 checkout again", 3) from e
        if not _has(st, f"{pin}^{{commit}}"):
            args = ("fetch", "-q", "--no-tags", "--no-write-fetch-head", "--", url, pin)
            done = gitops.run(st, *args, env={**os.environ, "LC_ALL": "C"})
            if not _has(st, f"{pin}^{{commit}}"):
                said = _said(args, done.stderr, done.returncode, st)
                if _refused(done.stderr):
                    raise GriplinkRefusal(f"{m}: cannot check out its pin {pin[:12]}: its remote does not serve it "
                                          f"({said}); {left}. next: push {pin[:12]} to {m}'s remote from the desk "
                                          "that made it, then gr2 checkout again", 3)
                raise GriplinkRefusal(f"{m}: cannot check out its pin {pin[:12]}: its remote could not be asked for "
                                      f"it ({said}); {left}. next: fix what git names, then gr2 checkout again", 3)
    try:
        _git(st, "checkout", "-q", "--detach", "-f", pin)
    except gitops.GitError as e:
        raise GriplinkRefusal(f"{m}: cannot check out its pin {pin[:12]}: git could not write its files: "
                              f"{_said(e.git_args, e.stderr, e.returncode, st)}; {left}. next: fix what git names, "
                              "then gr2 checkout again", 3) from e


# git's words when a remote refuses a fetch by id or does not have it: the server's (protocol 2, or 0 with any
# uploadpack.allow*SHA1InWant), and the client's for protocol 0 when the remote allows only what it advertises.
_REFUSED = ("not our ref", "request for unadvertised object")


def _refused(stderr: str | None) -> bool:
    """Whether git's words for a failed fetch by id (run under LC_ALL=C, since the client's words are translated) say
    the remote refused the id or does not have it. Any other failure (the time limit, a cut connection, a remote gone)
    is not a no."""
    return any(w in (stderr or "") for w in _REFUSED)


def _said(args, stderr: str | None, rc: int, repo: Path) -> str:
    """git's words for a failed call, credentials masked; a git killed or stopped by the time limit says nothing, so
    the exit status stands in for them."""
    return gitops.shown_git_text(args, (stderr or "").strip(), repo) or f"no message from git (exit {rc})"


def _apply_change(root: Path, m: str, mrepo: Path, overlay, deleted, left: str = "") -> None:
    """Member m's workspace change, applied and staged in the checkout at `mrepo` (which is at its pin). `left` ends a
    refusal with what it leaves."""
    for p, mode, b in overlay:
        _copy_blob(root, mrepo, b)
        for args in (("update-index", "--add", "--cacheinfo", f"{mode},{b},{p}"), ("checkout-index", "-f", "--", p)):
            done = gitops.run(mrepo, *args)
            if done.returncode:
                raise GriplinkRefusal(f"{m}: the path {p!r} was refused: {(done.stderr or '').strip()}{left}", 3)
    for p in deleted:
        done = gitops.run(mrepo, "rm", "-q", "-f", "--ignore-unmatch", "--", f":(literal){p}")
        if done.returncode:
            raise GriplinkRefusal(f"{m}: the path {p!r} was refused: {(done.stderr or '').strip()}{left}", 3)


def size_sentence(found: tuple[str, str, tuple[str, ...], str]) -> str:
    from .grip_cli import host_size_line
    return host_size_line(found[0], ", ".join(found[2]) or None, found[1], found[3])


def _require_remote(root: Path, remote: str, done: str, verb: str) -> None:
    """Refuse at exit 5, naming the step that adds it, when the root has no remote of that name."""
    if gitops.run(root, "remote", "get-url", remote).returncode:
        from .read_review import _redact
        step = "gr2 push --to <address>" if (remote, verb) == ("origin", "push") else (
            f"git remote add {shlex.quote(_redact(remote))} <url> at the root, then gr2 {shlex.quote(verb)} again")
        raise GriplinkRefusal(f"{_redact(remote)} is not a remote of this root; nothing was {done}. next: {step}", 5)


def remote_address(address: str) -> str:
    """An address for the root's remote, checked before anything is made: one git takes as an address, with no login in
    it (never printed). A folder that is there is written with its whole path, since git reads a remote's relative
    path from the root and a person types it from where they stand."""
    from .grip import url_has_credentials
    if not address or address.startswith("-") or gitops.unsafe_in_identifier(address):
        raise GriplinkRefusal("that is not an address gr2 passes to git; nothing was changed", 2)
    if url_has_credentials(address):
        raise GriplinkRefusal("the address holds a login or cannot be parsed; nothing was changed. next: give it "
                              "without the login and let git's credential helper sign in", 4)
    there = Path(address).expanduser()
    return str(there.resolve()) if "://" not in address and there.is_dir() else address


def refuse_another_origin(root: Path, address: str) -> bool:
    """True when the root already has this origin, False when it has none; another one is refused, never replaced."""
    # the address as it was given: get-url answers it rewritten by a person's url.<x>.insteadOf
    has = gitops.run(root, "config", "--get", "remote.origin.url") if (root / ".git").exists() else None
    if has is None or has.returncode:
        return False
    if has.stdout.strip() != address:
        from .read_review import _redact
        raise GriplinkRefusal(f"origin of this root is already {_redact(has.stdout.strip())}; nothing was changed. next: "
                              "gr2 push, which goes there", 4)
    return True


def set_remote(root: Path, address: str) -> None:
    """Name the root's origin; the same address again changes nothing."""
    address = remote_address(address)
    if not refuse_another_origin(root, address):
        _git(root, "remote", "add", "--", "origin", address)


def _unread(mrepo: Path) -> str | None:
    """None when the member's place holds a .git for git to read (_member_state says what git reads there). Else ""
    when there is none (no folder, no .git), or the OS's words for why the folder cannot be read. os.lstat, never
    Path.exists: on 3.14 exists() answers False for a folder it may not enter, on 3.13 it raises."""
    try:
        os.lstat(mrepo / ".git")
    except (FileNotFoundError, NotADirectoryError):
        return ""
    except OSError as e:
        return e.strerror or type(e).__name__
    return None


def _served(root: Path, m: str, pin: str) -> tuple[bool | None, str]:
    """Asks member m's own remote once whether it serves `pin`, as gr2 checkout then asks it (_scratch_at_pin): a
    clone, and when the clone lacks the pin, a fetch of the pin by its id with the same words. Then "gr2 checkout" is
    a true next step when it does, and no gr2 step reaches the pin when it does not. A bare clone, so no files are
    written. When that fetch fails, git's words say why: the remote does not serve the pin only when they say it
    refused the id or does not have it (_refused, read under LC_ALL=C, since the client's words are translated); any
    other failure (the time limit, a cut connection, a remote gone since the clone) is that it could not be asked.
    True, False, or None when it could not be asked, with the sentence that says so, git's words in it (masked, as a
    url can carry a credential, and the url as well); nothing is kept."""
    said = f"{m}'s remote could not be asked whether it serves {pin[:12]}"
    url = gitops.run(root, "config", "--blob", "HEAD:.gitmodules", f"submodule.{m}.url").stdout.strip()
    if not url or url.startswith(("-", "./", "../")) or gitops.unsafe_in_identifier(url):
        return None, f"{said} (its .gitmodules url is {gitops._shown_arg(url)!r})"
    with tempfile.TemporaryDirectory(prefix="gr2-ask-", ignore_cleanup_errors=True) as d:
        args = ("clone", "-q", "--bare", "--", url, d)
        done = gitops.run(root, *args)
        if done.returncode:
            return None, f"{said} ({_said(args, done.stderr, done.returncode, root)})"
        if _has(Path(d), f"{pin}^{{commit}}"):
            return True, f"{m}'s remote serves {pin[:12]}"
        args = ("fetch", "-q", "--no-tags", "--no-write-fetch-head", "--", url, pin)
        got = gitops.run(Path(d), *args, env={**os.environ, "LC_ALL": "C"})
        if _has(Path(d), f"{pin}^{{commit}}"):
            return True, f"{m}'s remote serves {pin[:12]}"
        words = f" ({_said(args, got.stderr, got.returncode, Path(d))})" if got.returncode else ""
        if not _refused(got.stderr):
            return None, f"{said}{words}"
        return False, f"{m}'s remote does not serve {pin[:12]}{words}"


def _unvouched(root: Path, m: str, pin: str, unread: str | None, state: str | None = None, said: str = "") -> str | None:
    """For member m with no checkout push may read: `unread` as _unread says it, or, when there is a .git, `state` and
    `said` as _member_state says them (a checkout that did not finish, or one git does not read as its own, where git
    would answer from the root's repository). None when a remote of this root, as this clone last fetched it
    (refs/remotes/<remote>/main), records `pin` for m, so the pin's commit went out with that root and the member is
    skipped. Else the refusal's words, after asking m's remote once (_served); nothing is sent."""
    for r in _git(root, "remote").splitlines():
        rec = _cur(root, f"refs/remotes/{r}/main")
        if rec and _pins(root, rec).get(m) == pin:
            return None
    where = member_dir(root, m).relative_to(root).as_posix()
    served, asked = _served(root, m, pin)
    head = f"no remote of this root records its pin {pin[:12]} (as this clone last fetched them); {asked}"
    if unread:
        return f"{m}: its checkout {where} cannot be read ({unread}), and {head}. next: make {where} readable, then push again"
    if state == NOT_ITS_OWN:
        why, fix = (said, "fix what git names") if said else ("its .git is damaged or cannot be read", "repair its .git")
        return (f"{m}: {where} is not read by git as a repository of its own ({why}), and {head}. next: {fix}, then "
                "push again")
    if state == UNFINISHED:  # the clone an older gr2 left when its checkout stopped
        gone = f"no checkout here ({where} holds a checkout that did not finish: it has no index)"
        clear = f"move {where} aside, then "  # it may hold other commits of theirs
    else:
        gone, clear = "no checkout here", ""
    moved = f"if its checkout was moved, {clear}put it back at {where}, then push again"
    if served:
        step = f"{clear}gr2 checkout, then push again"
    elif served is False:
        step = f"{moved}; if it was removed, no gr2 step makes {pin[:12]} again"
    else:  # the remote may hold the pin, so a removed checkout is not yet lost
        step = f"push again once {m}'s remote can be asked; {moved}"
    return f"{m}: {gone}, and {head}. next: {step}"


def _push_members(root: Path) -> tuple[list[str], dict[str, str]]:
    """13.2 push as amended 2026-10-31 (13.8 q2 and q3): send each member's pin that its own remote's branch lacks,
    fast-forward only, before the root moves. Every member is read first: its branch is fetched from its own remote
    (so the tracking ref promote reads is fresh), and a member whose remote moved past the pin refuses with the step.
    Each member's url and branch come from the .gitmodules in the root's HEAD commit, the commit whose pins are sent; a
    relative url refuses. Then a dry run of every push, so each member clone's own pre-push hook judges its own remote
    before any byte is sent; a member clone with no such hook gets the dry run too, which proves reach and fast-forward
    only. Only then
    the real pushes, member by member. Any refusal raises with every member named and the root not pushed. A member
    with no checkout (or one that cannot be read, did not finish and lacks the pin, or that git does not read as its
    own) may have held
    the only copy of a pin promoted here, so it is skipped
    only when a remote of this root, as this clone last fetched it, records that pin for it (_unvouched). Returns the
    members sent, and for each member the
    preflight read: "pre-push hook" or "no pre-push hook" (reach and fast-forward only, no guard)."""
    plan, refused = [], []
    for m, link in sorted(_links(root, _tree_of(root, "HEAD")).items()):
        mrepo = member_dir(root, m)
        pin = _ls_tree(root, link)[PIN][2]
        unread = _unread(mrepo)
        state, said = _member_state(mrepo) if unread is None else (None, "")
        if state == UNFINISHED and _has(mrepo, f"{pin}^{{commit}}"):
            state = None  # its own repository holds the pin, and a push of a commit reads no index
        if unread is not None or state:
            why = _unvouched(root, m, pin, unread, state, said)
            if why:
                refused.append(why)
            continue
        url = _git(root, "config", "--blob", "HEAD:.gitmodules", f"submodule.{m}.url")  # the pins' own commit
        _check_url(m, url)
        if url.startswith(("./", "../")):
            raise GriplinkRefusal(f"{m}: its .gitmodules url {url!r} is relative, and gr2 pushes a member only to a url "
                                  f"it can name; nothing was pushed. next: set submodule.{m}.url to the member's full "
                                  "url, commit, then push again", 3)
        branch = member_branch(root, m)
        track = f"refs/remotes/origin/{branch}"
        listed = gitops.run(mrepo, "ls-remote", "--", url, f"refs/heads/{branch}")
        if listed.returncode:
            raise GriplinkRefusal(f"{m}: cannot read its remote: {(listed.stderr or '').strip()}; nothing was pushed", 5)
        tip = None
        if listed.stdout.strip():  # absent: the branch's first push
            got = gitops.run(mrepo, "fetch", "-q", "--no-tags", "--no-write-fetch-head", "--", url,
                             f"+refs/heads/{branch}:{track}")
            if got.returncode:
                raise GriplinkRefusal(f"{m}: cannot fetch its remote's {branch}: {(got.stderr or '').strip()}; nothing "
                                      "was pushed", 5)
            tip = _cur(mrepo, track)
        if tip and _anc(mrepo, pin, tip):
            continue  # the remote already holds the pin
        if tip and not _anc(mrepo, tip, pin):
            refused.append(f"{m}: the member remote moved ({branch} is {tip[:12]}, not an ancestor of the pin "
                           f"{pin[:12]}). next: gr2 promote {shlex.quote(m)} again, then push")
            continue
        plan.append((m, mrepo, url, branch, pin))
    if refused:
        raise GriplinkRefusal("\n".join(refused) + "\nnothing was pushed", 3)
    preflight = {}
    for m, mrepo, url, branch, pin in plan:
        hook = mrepo / _git(mrepo, "rev-parse", "--git-path", "hooks/pre-push")  # honours core.hooksPath, as git does
        preflight[m] = "pre-push hook" if hook.is_file() and os.access(hook, os.X_OK) else "no pre-push hook"
        dry = gitops.run(mrepo, "push", "--dry-run", "--porcelain", "--", url, f"{pin}:refs/heads/{branch}")
        if dry.returncode:
            said = (dry.stderr or dry.stdout or "").strip()
            raise GriplinkRefusal(f"{m}: the dry run to its remote refused: {said}\nnothing was pushed", 3)
    sent = []
    for m, mrepo, url, branch, pin in plan:
        proc = gitops.run(mrepo, "push", "--porcelain", "--", url, f"{pin}:refs/heads/{branch}")
        if proc.returncode:
            said = (proc.stderr or proc.stdout or "").strip()
            raise GriplinkRefusal(
                (f"sent to their remotes: {', '.join(sent)}\n" if sent else "") +
                f"{m}: {said}\nthe member remote moved: gr2 promote {shlex.quote(m)} again, then push; the root was not pushed", 3)
        _git(mrepo, "update-ref", f"refs/remotes/origin/{branch}", pin)
        sent.append(m)
    return sent, preflight


def _require_private_remote(root: Path, remote: str, said_private: bool) -> None:
    """The root holds its members' files and addresses, so it goes to a remote on another host only when this clone has
    said that the remote is private. The word is kept in the clone's own git config for each address git pushes to
    (`pushurl` may differ from the fetch address, and there may be several), and never travels: another desk says it for
    itself. gr2 does not ask the host; the word is the caller's. Refuses at exit 2 before anything is fetched or sent."""
    from .read_review import _redact
    from .store_visibility import _host_local

    addresses = [a for a in _git(root, "remote", "get-url", "--push", "--all", remote).splitlines() if not _host_local(a)]
    if said_private:
        for address in addresses:
            _git(root, "config", "--local", f"gr2.{address}.visibility", "private")
    unsaid = [a for a in addresses
              if gitops.run(root, "config", "--local", "--get", f"gr2.{a}.visibility").stdout.strip() != "private"]
    if unsaid:
        flag = "" if remote == "origin" else f" --remote={shlex.quote(remote)}"
        raise GriplinkRefusal(
            f"this workspace root holds its members' files and their addresses, and nothing here says that the remote "
            f"{remote} ({', '.join(_redact(a) for a in unsaid)}) is private; nothing was pushed. next: if everyone who can read that remote may read every "
            f"member, run gr2 push{flag} --private-remote (said once for each address, kept in this clone; gr2 does "
            f"not ask the host)", 2)


def push(root: Path, remote: str = "origin", allow_rewind: bool = False, push_members: bool = False,
         private_remote: bool = False) -> dict:
    """One atomic push of main, SHADOW, STOOK and every member and record ref that is ahead; never forced. Refused, with nothing
    pushed: (1) "fetch first" when the remote's shadow is not an ancestor of ours after a fresh fetch; (2) an entry
    that would move back from what the remote's shadow recorded, by entry (--allow-rewind is the recorded
    exception). A remote whose shadow cannot be read (ls-remote or the fetch fails) refuses at exit 5. When git
    refuses the push, its own words are printed, after the size sentence for a size refusal. Before all of that, a remote
    on another host is refused until this clone has said it is private (`private_remote` says it)."""
    _one_branch(root, "push")
    _require_remote(root, remote, "pushed", "push")
    _require_private_remote(root, remote, private_remote)
    theirs = None
    listed = gitops.run(root, "ls-remote", remote, MAIN)
    if listed.returncode:
        raise GriplinkRefusal(f"cannot read the remote shadow from {remote}: {(listed.stderr or '').strip()}; nothing "
                              "was pushed", 5)
    try:
        listed_main = gitops.ls_remote_oid(listed.stdout, MAIN)
    except gitops.LsRemoteMalformed:
        raise GriplinkRefusal(f"cannot read the remote shadow from {remote}: a row of its listing is malformed; "
                              "nothing was pushed", 5) from None
    except ValueError:
        raise GriplinkRefusal(f"{remote} lists more than one row named {MAIN}; nothing was pushed", 5) from None
    if listed_main is not None:  # absent: the first push
        fetched = gitops.run(root, "fetch", "-q", "--no-recurse-submodules", remote,
                             f"+{MAIN}:refs/remotes/{remote}/main")
        if fetched.returncode:
            raise GriplinkRefusal(f"cannot read the remote shadow from {remote}: {(fetched.stderr or '').strip()}; "
                                  "nothing was pushed", 5)
        theirs = _cur(root, f"refs/remotes/{remote}/main")
    mine = _git(root, "rev-parse", "HEAD")
    if theirs:
        ahead = _anc(root, theirs, mine)
        if ahead is None:
            raise GriplinkRefusal(f"cannot tell whether the remote shadow {theirs[:12]} is an ancestor of "
                                  f"{mine[:12]}; nothing was pushed", 5)
        if not ahead:
            raise GriplinkRefusal(
                f"fetch first: the remote shadow moved (remote main is {theirs[:12]}, not an ancestor of "
                f"{mine[:12]}); nothing was pushed", 3)
    rewound: list[tuple[str, str, str]] = []
    if theirs:
        old, new = _fields(root, _tree_of(root, theirs)), _fields(root, _tree_of(root, "HEAD"))
        for path, sha in sorted(new.items()):
            if path not in old or old[path] == sha:
                continue
            forward = _anc(root, old[path], sha)
            if forward is None:
                raise GriplinkRefusal(f"{_show(path)}: cannot tell whether {sha[:12]} descends from {old[path][:12]}, "
                                      "which the remote shadow recorded; nothing was pushed", 5)
            if not forward and allow_rewind:
                rewound.append((_show(path), old[path], sha))
            elif not forward:
                raise GriplinkRefusal(
                    f"{_show(path)}: {sha[:12]} does not descend from {old[path][:12]}, which the remote shadow "
                    "recorded (a rewind; --allow-rewind records one); nothing was pushed", 3)
    members_sent, preflight = _push_members(root) if push_members else ([], {})
    listed = gitops.run(root, "ls-remote", remote, NS + "/*")
    rem = dict(reversed(line.split("\t")) for line in (listed.stdout or "").splitlines() if "\t" in line)
    subs = [r for prefix in ("/__members__/", "/__records__/") for r in gitops.for_each_ref_rows(
        _git(root, "for-each-ref", "--format=%(refname)", NS + prefix))]
    send = []
    for r in subs:
        here, there = _git(root, "rev-parse", r), rem.get(r)
        if there == here or (there and _anc(root, here, there) is True):
            continue
        send.append(r)
    # 13.8 q4: a member chain the remote still carries, gone here, whose tip this root's history holds, was promoted
    # here: the root push deletes it, by lease on that tip, so a chain another desk moved since is never deleted
    gone = [(r, there) for r, there in sorted(rem.items()) if push_members and r.startswith(NS + "/__members__/")
            and not _cur(root, r) and _anc(root, there, mine) is True]  # behind the same switch as the member push
    own = [r for r in (SHADOW, STOOK) if _cur(root, r)]  # a root without a member yet has cut no shadow
    specs = [f"{r}:{r}" for r in (MAIN, *own)] + \
        [f"{'+' if allow_rewind else ''}{r}:{r}" for r in send] + [f":{r}" for r, _ in gone]
    if rewound:
        # The recorded exception (10-12 design sec 5, today's push lease 2): one commit at rewound/<tip>, parent and
        # tree the tip's, its message naming each member and both shas; it rides the same atomic push.
        lines = "".join(f"{m}: rewind: {o} -> {n}\n" for m, o, n in rewound)
        record = _git(root, "commit-tree", f"{mine}^{{tree}}", "-p", mine,
                      input=f"push: rewound under --allow-rewind at {mine}\n\n{lines}")
        _git(root, "update-ref", rewound_ref(mine), record)
        specs.append(f"{rewound_ref(mine)}:{rewound_ref(mine)}")
    leases = [f"--force-with-lease={r}:{there}" for r, there in gone]
    proc = gitops.run(root, "push", "--atomic", "--porcelain", *leases, remote, *specs)
    if proc.returncode:
        said = (proc.stderr or proc.stdout or "").strip()
        from .grip_cli import host_size_refusal  # the parser lives with today's push; step 1 is its first caller
        # only member refs go to the size parser: a record is not a member, and a wrong member is worse than none
        found = host_size_refusal(proc.stderr or "", [(r.split("/")[-2], root, _git(root, "rev-parse", r))
                                                      for r in send if r.startswith(NS + "/__members__/")])
        sent = f"sent to their remotes: {', '.join(members_sent)}\n" if members_sent else ""  # as _push_members says
        raise GriplinkRefusal(sent + (size_sentence(found) + "\n" if found else "") + said, 5)
    _git(root, "update-ref", f"refs/remotes/{remote}/main", _git(root, "rev-parse", MAIN))
    for r in (*own, *send):  # what the remote carries now, as git push notes it: the next pull reads it
        _git(root, "update-ref", f"refs/remotes/{remote}/grip" + r[len(NS):], _git(root, "rev-parse", r))
    if not _try(root, "config", "--get", "branch.main.remote"):  # the first push: main follows it from here
        _git(root, "config", "branch.main.remote", remote)
        _git(root, "config", "branch.main.merge", MAIN)
    for r, _ in gone:
        gitops.run(root, "update-ref", "-d", f"refs/remotes/{remote}/grip" + r[len(NS):])
    return {"shadow": _git(root, "rev-parse", MAIN),
            "new": theirs != mine or bool(send or gone),
            "chains_deleted": [r.split("/")[-2] for r, _ in gone],
            "member_remotes": members_sent,
            "member_preflight": preflight,
            "members": [r.split("/")[-2] for r in send if r.startswith(NS + "/__members__/") and _holds_change(root, r)],
            "taken_back": [r.split("/")[-2] for r in send if r.startswith(NS + "/__members__/")
                           and not _holds_change(root, r)],
            "records": [r.split("/")[-1] for r in send if r.startswith(NS + "/__records__/")],
            "taken_out": sorted(set(_links(root, _tree_of(root, theirs))) - set(_links(root, _tree_of(root, mine)))) if theirs
            else []}


# ---- pull (step 3) -----------------------------------------------------------------------------------------------
EMPTY_TREE = "4b825dc642cb6eb9a060e54bf8d69288fbee4904"


def _staged_pending(root: Path, m: str, s: str) -> bool:
    """True when member m has a staged change (against its pin) that is neither its STOOK's tip nor what the shadow
    applied, or its person took back the change its STOOK holds, so `gr2 commit` would take it. s is m's link in the
    workspace tree."""
    overlay, deleted = _staged_change(root, m, _ls_tree(root, s)[PIN][2])
    if not overlay and not deleted:
        return _taken_back(root, m) is True
    have = _field_tree(root, overlay, deleted)
    tips = [_cur(root, member_ref(m))]
    e = _ls_tree(root, _links(root, _git(root, "rev-parse", "HEAD^{tree}")).get(m))
    if HEADF in e:
        tips.append(_git(root, "cat-file", "blob", e[HEADF][2]))
    return not any(t and not t.startswith(REFP) and _try(root, "rev-parse", f"{t}:{GC_TREE}") == have for t in tips)


def uncommitted(root: Path) -> list[str]:
    """Members whose work is not in a commit yet: unstaged tracked changes, or a staged change that is neither its
    STOOK's tip nor what the shadow applied."""
    out = sorted(unstaged(root))
    for m, s in _links(root, _git(root, "write-tree")).items():
        if m in out or not (member_dir(root, m) / ".git").exists():
            continue
        if _staged_pending(root, m, s):
            out.append(m)
    return out


def _overlay_of(root: Path, c: str | None, sub: str) -> str:
    return (_try(root, "rev-parse", "-q", "--verify", f"{c}:{GC_TREE}/{sub}") if c else None) or EMPTY_TREE


def _gc_pin(root: Path, c: str) -> str:
    return _ls_tree(root, _git(root, "rev-parse", f"{c}:{GC_PARENTS}"))["0000001"][2]


def _whole_tree(root: Path, m: str, mrepo: Path, pin: str, c: str | None) -> str:
    """The member's whole tree with GripCommit c's change on it (c None: the pin's own tree), written in the member's
    objects. Its index and its files are not touched: a throwaway index is used."""
    if not c:
        return _git(mrepo, "rev-parse", f"{pin}^{{tree}}")
    changed, gone = (_ls_tree(root, _overlay_of(root, c, sub), recursive=True) for sub in (FT_OVERLAY, FT_DELETED))
    rows = [f"0 {'0' * len(pin)}\t{p}" for p in gone]
    for p, (mode, _, sha) in changed.items():
        _copy_blob(root, mrepo, sha)
        rows.append(f"{mode} {sha}\t{p}")
    for p in (*gone, *changed):
        _check_path(m, p)
    with tempfile.TemporaryDirectory(prefix="gr2-merge-") as d:
        env = dict(os.environ, GIT_INDEX_FILE=str(Path(d) / "index"))
        _git(mrepo, "read-tree", pin, env=env)
        gitops.out_bytes(mrepo, "update-index", "-z", "--add", "--index-info",
                         input="".join(r + "\0" for r in rows).encode("utf-8", "surrogateescape"), env=env)
        return _git(mrepo, "write-tree", env=env)


def _merge_member(root: Path, m: str, mine: str, theirs: str) -> str:
    """Both sides moved one member's chain: a 3-way merge of the member's files, the way git merges two branches. The
    base is the chains' merge base, else the pin: the two changes are laid on the pin's own files first, so two people
    on different lines of one file merge. A real conflict is refused by path, never guessed. The result is a
    GripCommit with both tips as parents; the caller moves the ref only once the whole pull is decided."""
    pin, other = _gc_pin(root, mine), _gc_pin(root, theirs)
    mrepo, base = _member_has(root, m, pin, other), _try(root, "merge-base", mine, theirs)
    if pin != other:  # one side stands on a later commit of the member: the other's change is carried there first
        if _anc(mrepo, pin, other) is True:
            pin, mine = other, _carried(root, m, mrepo, mine, other) or mine
        elif _anc(mrepo, other, pin) is True:
            theirs = _carried(root, m, mrepo, theirs, pin) or theirs
        else:
            raise _side_by_side(root, m, mrepo, pin, other)
        try:  # what both sides had already is the base there too, or a line one side changed again reads as a conflict
            base = _carried(root, m, mrepo, base, pin) if base else None
        except GriplinkRefusal:
            base = None
    changed, gone = _merged_change(root, m, mrepo, pin, *(_whole_tree(root, m, mrepo, pin, c) for c in (base, mine, theirs)))
    msg = f"merge {m}: {mine[:12]} and {theirs[:12]}"
    return _git(root, "commit-tree", _gripcommit_tree(root, pin, changed, gone, msg), "-p", mine, "-p", theirs,
                input=msg + "\n")


def _merged_change(root: Path, m: str, mrepo: Path, pin: str, *trees: str) -> tuple[dict, dict]:
    """(changed, deleted) against `pin` of git's 3-way merge of three whole trees of the member: base, ours, theirs."""
    who = dict(os.environ) | {f"GIT_{w}_{k}": v for w in ("AUTHOR", "COMMITTER") for k, v in (("NAME", "gr2"), ("EMAIL", "gr2@localhost"))}
    base, ours, their = (_git(mrepo, "commit-tree", tree, input="side\n", env=who) for tree in trees)
    r = gitops.run(mrepo, "merge-tree", "--write-tree", "-z", "--name-only", "--no-messages", f"--merge-base={base}",
                   ours, their)
    if r.returncode == 1:
        paths = sorted({p for p in (r.stdout or "").split("\0")[1:] if p})
        raise GriplinkRefusal(f"{m}: a real conflict in {', '.join(repr(p) for p in paths)}: both sides changed the "
                              "same lines, or one side deleted what the other changed; nothing was pulled. next: put "
                              "back there what your change changed, gr2 commit -a, gr2 pull; then make your change "
                              "again on theirs", 3)
    if r.returncode:
        raise GriplinkRefusal(f"{m}: git could not merge the two changes: {(r.stderr or '').strip()}; nothing was "
                              "pulled", 5)
    tree = (r.stdout or "").split("\0")[0]
    return _change_of(root, mrepo, gitops.out_bytes(mrepo, "diff-tree", "-r", "-z", "--no-renames", pin, tree))


def _carried(root: Path, m: str, mrepo: Path, tip: str, new: str, sent: str | None = None) -> str | None:
    """A GripCommit after `tip` with its change merged onto the member's commit `new`. Laid there as it was, its whole
    files would undo what `new` holds in them. It keeps the author, the dates and the message, which promote publishes.
    `sent`: the commit of the chain that `new` holds already, so only what came after it is carried. None when nothing is
    left to carry; a real conflict refuses by path."""
    old, was = _gc_pin(root, tip), _gc_pin(root, sent or tip)
    base = _whole_tree(root, m, _member_has(root, m, was), was, sent)
    ours = _whole_tree(root, m, mrepo, old, tip)
    if ours == base:
        return None
    changed, gone = _merged_change(root, m, mrepo, new, base, ours, _whole_tree(root, m, mrepo, new, None))
    kept = _ls_tree(root, _git(root, "rev-parse", f"{tip}^{{tree}}"))
    kept[GC_TREE] = ("040000", "tree", _field_tree(root, changed, gone))
    kept[GC_PARENTS] = ("040000", "tree", _mktree(root, [("160000", "commit", new, "0000001")]))
    return _git(root, "commit-tree", _mktree(root, [(*e, name) for name, e in kept.items()]), "-p", tip,
                input=f"carry {m}'s change from {old[:12]} to {new[:12]}\n")


def _onto_new_pins(root: Path, pins: dict[str, tuple], updates: list, drops: list[str], sent: dict[str, str]) -> list[str]:
    """Each change that stands on a member's old pin while the pull records another is carried there (_carried). `sent`
    names the part of a chain the incoming side published; a chain with nothing past it goes. `updates` takes the new
    tips; the members are returned."""
    tips, carried, heads = dict(updates), [], _stook_fields(root)
    local = gitops.for_each_ref_rows(_git(root, "for-each-ref", "--format=%(refname)", f"{NS}/__members__/"))
    for r in sorted({*local, *(t for t in tips if t.startswith(NS + "/__members__/"))} - set(drops)):
        m, tip = r.split("/")[-2], tips.get(r) or _git(root, "rev-parse", r)
        old, new = _gc_pin(root, tip), pins[m][0] if m in pins else None
        if new in (None, old):
            continue
        head = heads.get(f"{m}.griplink/{HEADF}", REFP)
        if not head.startswith(REFP):
            raise GriplinkRefusal(f"{m}: its change is pinned at {head[:12]}, and the pull moves {m} to {new[:12]}; nothing "
                                  f"was pulled. next: gr2 follow {shlex.quote(m)}, gr2 commit, then pull again", 3)
        moved = _carried(root, m, _member_has(root, m, old, new), tip, new, sent.get(r))
        if moved:
            tips[r] = moved
            carried.append(m)
        elif r in sent:
            drops.append(r)
    updates[:] = tips.items()
    return carried


def _pins(root: Path, rev: str | None) -> dict[str, str]:
    return {m: _ls_tree(root, s)[PIN][2] for m, s in _links(root, _tree_of(root, rev)).items()} if rev else {}


def _unserved(m: str, missing, mine=()) -> GriplinkRefusal:
    """The refusal for pins of member m its remote does not serve, naming the step by who owns each: a pin in `mine`
    was made on this desk; any other was pushed to this root by whoever moved it."""
    def shown(shas):
        return ", ".join(s[:12] for s in shas)
    theirs, ours = [s for s in missing if s not in mine], [s for s in missing if s in mine]
    steps = []
    if theirs:
        steps.append(f"whoever pushed this root's pin for {m} publishes {shown(theirs)} to {m}'s remote")
    if ours:
        steps.append(f"this root's pin {shown(ours)} was made on this desk and is not on {m}'s remote; push it to {m}'s "
                     "remote from where it was made (or move the pin)")
    return GriplinkRefusal(f"{m}: its remote does not serve {shown(missing)}; nothing was pulled. next: "
                           f"{'; then '.join(steps)}, then gr2 pull again", 5)


def _member_has(root: Path, m: str, *shas: str, mine=()) -> Path:
    """The member's checkout, holding every sha (fetched from the member's url when missing); `mine` names the shas
    made on this desk, for the refusal's next step."""
    mrepo = member_dir(root, m)
    if not (mrepo / ".git").exists():
        raise GriplinkRefusal(f"{m}: no checkout to read its pins in; nothing was pulled. next: gr2 checkout, then pull "
                              "again", 3)
    missing = [s for s in shas if not _has(mrepo, f"{s}^{{commit}}")]
    if missing:
        url = _git(root, "config", "-f", str(root / ".gitmodules"), f"submodule.{m}.url")
        _check_url(m, url)
        gitops.run(mrepo, "fetch", "-q", "--no-tags", "--no-write-fetch-head", "--", url, *missing)
        still = [s for s in missing if not _has(mrepo, f"{s}^{{commit}}")]
        if len(missing) > 1 and still:
            # one unserved sha fails git's whole fetch, so the served ones are fetched one at a time
            for s in still:
                gitops.run(mrepo, "fetch", "-q", "--no-tags", "--no-write-fetch-head", "--", url, s)
            still = [s for s in still if not _has(mrepo, f"{s}^{{commit}}")]
        if still:
            raise _unserved(m, still, mine)
    return mrepo


def _scratch(root: Path, m: str) -> Path:
    """The scratch clone a pull or a checkout makes of a member that has no checkout yet, kept until the refs move (a
    pull) or the member is checked out in it (checkout moves it into place): inside the root's git dir, as git keeps
    submodule repositories, out of the member's path, where a clone with no files checked out would read as
    uncommitted work."""
    return _git_dir(root) / "gr2" / "pull-scratch" / m


def _remove_scratch(root: Path, m: str, done: str = "pulled") -> None:
    """Remove member m's scratch, or refuse naming what is left (rmtree_or_refuse): a scratch that is still there
    could be read later as this pull's. `done` is the verb's word for the refusal."""
    try:
        rmtree_or_refuse(_scratch(root, m))
    except IncompleteRemoval as e:
        raise GriplinkRefusal(f"{m}: its scratch could not be removed: {e}; nothing was {done}", 3) from e


def _drop_scratch(root: Path, members, exc: BaseException, done: str = "pulled") -> None:
    """After a refusal before the ref writes: remove each scratch this pull (or checkout) made. One that cannot be
    removed is named in the refusal, never dropped; the caller re-raises `exc` when this returns."""
    left = []
    for m in members:
        try:
            _remove_scratch(root, m, done)
        except GriplinkRefusal as e:
            left.append(str(e.__cause__))
    if left and isinstance(exc, GriplinkRefusal):
        raise GriplinkRefusal(f"{exc}; and a scratch could not be removed: {'; '.join(left)}", exc.code) from exc


def _merged_pins(root: Path, base: str | None, mine: str, theirs: str, decided: dict[str, str]) -> dict[str, tuple]:
    """{member: (pin, shadow whose .gitmodules names its url)}: the pin a merge of `mine` and `theirs` records for each
    member. Both sides moved it: the decided one (_decide_pins). Only my side moved it since the base: mine. A member
    only my side has: mine. Otherwise theirs."""
    b, o, t = _pins(root, base), _pins(root, mine), _pins(root, theirs)
    out = {}
    for m in sorted(set(o) | set(t)):
        if m in decided:
            out[m] = (decided[m], theirs)
        elif m not in t or (m in o and t[m] == b.get(m) and o[m] != t[m]):
            out[m] = (o[m], mine)
        else:
            out[m] = (t[m], theirs)
    return out


def _pins_readable(root: Path, pins: dict[str, tuple], mine: str | None = None, theirs: str | None = None) -> list[str]:
    """Every pin in `pins` ({member: (pin, shadow naming its url)}) readable in its member, before any ref moves. A
    member with a checkout reads it there first and fetches it only when missing (_member_has), so a pin my own
    checkout holds and no remote serves still passes. A member with none (never checked out here, or new on either
    side) is cloned with no checkout into its scratch and must hold its pin there; checkout moves the scratch into
    place. A scratch already there was left by a pull that stopped before its checkout, so it is removed, never read
    as this pull's. A pin is this desk's when only `mine` recorded it, not `theirs`. Returns the members given a
    scratch; on a refusal every scratch made here is removed."""
    o, t = (_pins(root, mine), _pins(root, theirs)) if mine is not None else ({}, {})
    scratched: list[str] = []
    try:
        for m, (pin, rev) in pins.items():
            owned = (pin,) if o.get(m) == pin != t.get(m) else ()
            if (member_dir(root, m) / ".git").exists():
                _member_has(root, m, pin, mine=owned)
                continue
            _check_name(m)
            url = _git(root, "config", "--blob", f"{rev}:.gitmodules", f"submodule.{m}.url")
            _check_url(m, url)
            st = _scratch(root, m)
            _remove_scratch(root, m)
            st.parent.mkdir(parents=True, exist_ok=True)
            scratched.append(m)
            done = gitops.run(root, "clone", "-q", "--no-checkout", "--", url, str(st))
            if done.returncode:
                from .read_review import _redact
                raise GriplinkRefusal(f"{m}: cannot clone it from {_redact(url)}: {(done.stderr or '').strip()}; nothing was "
                                      "pulled", 5)
            if not _has(st, f"{pin}^{{commit}}"):
                gitops.run(st, "fetch", "-q", "--no-tags", "--no-write-fetch-head", "--", url, pin)
                if not _has(st, f"{pin}^{{commit}}"):
                    raise _unserved(m, [pin], owned)
    except BaseException as exc:
        _drop_scratch(root, scratched, exc)
        raise
    return scratched


def _decide_pins(root: Path, base: str | None, mine: str, theirs: str) -> dict[str, str]:
    """{member: pin} where both sides moved the pin to different shas: the one that contains the other, read in the
    member's own git. A plain-git merge of the gitlink never stands in: what it does depends on what the checkout has
    fetched. Neither contains the other: refused by member. So is a side that moved the member back from the pin both
    came from (_moved_back), whether the other went on or went back less far: the newer commit holds the older one, and
    taking it would undo the step back without a word."""
    b, o, t = _pins(root, base), _pins(root, mine), _pins(root, theirs)
    out = {}
    for m in sorted(set(o) & set(t)):
        if o[m] == t[m] or o[m] == b.get(m) or t[m] == b.get(m):
            continue
        mrepo = _member_has(root, m, o[m], t[m], mine=(o[m],))
        if _anc(mrepo, o[m], t[m]) is True:
            out[m], older = t[m], o[m]
        elif _anc(mrepo, t[m], o[m]) is True:
            out[m], older = o[m], t[m]
        else:
            raise _side_by_side(root, m, mrepo, o[m], t[m])
        # older than the pin both came from is a step back. A pin that is no ancestor of it moved aside (a change that
        # landed upstream as a squash), and the commit that holds both undoes nothing.
        if m in b and _anc(mrepo, older, b[m]) is True:
            on = _anc(mrepo, b[m], out[m]) is True
            raise _moved_back(root, m, b[m], o[m], t[m], mine=older == o[m], on=on)
    return out


def _moved_back(root: Path, m: str, was: str, ours: str, theirs: str, mine: bool, on: bool) -> GriplinkRefusal:
    """The refusal of a pull where one side moved member m back from `was` and the other went on from it (`on`), or
    stands on another commit newer than the first one's. Plain git stops at this too. The way on takes the other
    side's commit first, so that the choice between the two is then one person's own step, which the next push carries
    to everybody. git does not switch the member over a file my change has edited, so a change past my commit is put
    back first and made again at the end."""
    who = (f"you moved it back from {was[:12]} to {ours[:12]}, and the other side {'went on to' if on else 'is at'} "
           f"{theirs[:12]}" if mine else
           f"the other side moved it back from {was[:12]} to {theirs[:12]}, and you "
           f"{'went on to' if on else 'are at'} {ours[:12]}")
    q = shlex.quote(m)
    first = ("put back there what your change changed, gr2 commit -a (make the change again at the end); then "
             if _holds_change(root, member_ref(m)) else "")
    return GriplinkRefusal(f"{m}: {who}; nothing was pulled. next: {first}to take theirs, git -C {q} checkout "
                           f"--detach {theirs[:12]}, git add {q}.griplink/{PIN}, git commit, then gr2 pull. to "
                           f"have yours after that, the three git steps again with {ours[:12]}, then gr2 push", 3)


def _side_by_side(root: Path, m: str, mrepo: Path, mine: str, theirs: str) -> GriplinkRefusal:
    """The refusal of a pull where each side published a commit of member m and neither holds the other. The member's
    branch is fetched first, as push does: promote lands on what was last fetched, so without it the step named here
    would do nothing. Theirs may stand on no branch of the member's remote; then only a merge in the member is left."""
    branch, url = member_branch(root, m, "pulled"), _git(root, "config", "--blob", "HEAD:.gitmodules", f"submodule.{m}.url")
    _check_url(m, url)
    track = f"refs/remotes/origin/{branch}"
    gitops.run(mrepo, "fetch", "-q", "--no-tags", "--no-write-fetch-head", "--", url, f"+refs/heads/{branch}:{track}")
    tip = _cur(mrepo, track)
    way = (f"gr2 promote {shlex.quote(m)}, which puts yours on top of theirs, then pull again"
           if tip and _anc(mrepo, theirs, tip) is True else
           "merge them in the member, gr2 commit -a, promote, then pull again")
    return GriplinkRefusal(f"{m}: both sides moved its pin and neither contains the other ({mine[:12]}, {theirs[:12]}); "
                           f"nothing was pulled. next: {way}", 3)


def _merged_names(root: Path, their_stook: str | None) -> dict[str, str]:
    """The STOOK's names after a merge, per field: whichever side changed it from the merge base; then the name edits
    not yet cut. A name both sides changed since the base to different values is refused by member, naming both
    values, as a record is (spec 13.2). The base is the two STOOKs' merge base."""
    ours = _fields(root, _tree_of(root, STOOK))
    if not their_stook:
        names = dict(ours)
    else:
        theirs = _fields(root, _tree_of(root, their_stook))
        mb = _try(root, "merge-base", STOOK, their_stook) if _cur(root, STOOK) else None
        base = _fields(root, _tree_of(root, mb)) if mb else {}
        names = {}
        both = sorted(p for p in set(ours) | set(theirs)
                      if ours.get(p) != base.get(p) and theirs.get(p) != base.get(p) and ours.get(p) != theirs.get(p))
        if both:
            def said(v: str | None) -> str:
                if v is None:
                    return "removed"
                return f"follows {v.strip()[len(REFP):]}" if v.startswith(REFP) else f"pinned {v.strip()[:12]}"
            def who(f: str) -> str:
                m, rest = f.split(".griplink/", 1)
                return f"{m} record {rest.split('/')[1]}" if rest.startswith(RECS + "/") else m
            raise GriplinkRefusal("; ".join(f"{who(f)}: both sides changed its name (ours {said(ours.get(f))}, theirs "
                                            f"{said(theirs.get(f))})" for f in both)
                                  + "; nothing was pulled. next: pin or follow it, then pull again", 3)
        for p in set(ours) | set(theirs):
            v = ours.get(p) if ours.get(p) != base.get(p) else theirs.get(p)
            if v is not None:
                names[p] = v
    names.update(_pending(root))
    return names


def _pull_no_main(root: Path, remote: str) -> dict:
    """The remote root has no main. An empty remote, or a remote shadow already contained in HEAD, is up to date; a
    remote shadow not contained in HEAD, or one whose commit is not here to compare, is refused. Nothing is fetched:
    a pull that says nothing was pulled has moved nothing."""
    mine = _git(root, "rev-parse", "HEAD")
    listed = gitops.run(root, "ls-remote", remote, SHADOW)
    if listed.returncode:
        raise GriplinkRefusal(f"cannot read the remote shadow from {remote}: {(listed.stderr or '').strip()}; nothing "
                              "was pulled", 5)
    try:
        theirs = gitops.ls_remote_oid(listed.stdout, SHADOW)
    except gitops.LsRemoteMalformed:
        raise GriplinkRefusal(f"cannot read the remote shadow from {remote}: a row of its listing is malformed; "
                              "nothing was pulled", 5) from None
    except ValueError:
        raise GriplinkRefusal(f"{remote} lists more than one row named {SHADOW}; nothing was pulled", 5) from None
    if theirs is None:
        return {"how": "up to date", "shadow": mine, "merged": [], "updated": []}
    held = _anc(root, theirs, mine)
    if held is True:
        return {"how": "up to date", "shadow": mine, "merged": [], "updated": [],
                "note": f"{remote} has no main; its shadow {theirs[:12]} is already in this desk's history. next: gr2 "
                        "push from this desk to give it a main"}
    how = "is not in this desk's history" if held is False else "could not be compared: its commit is not on this desk"
    raise GriplinkRefusal(f"{remote} has no main, but its shadow {theirs[:12]} {how} (this desk is at {mine[:12]}); "
                          f"nothing was pulled. next: ask whoever pushed {theirs[:12]} to push main with it, then pull "
                          "again", 5)


def _root_in_the_way(root: Path, base: str, mine: str, theirs: str) -> None:
    """Refuse when the pull would write a file of the remote root over one that git does not hold here: at its path, or
    in place of a folder on the way to it. git's own merge stops for untracked files and overwrites ignored ones; both
    are the person's. `base` is what the two sides share: a file the remote did not touch is not written."""
    def names(*a: str) -> list[str]:
        return _names(_git(root, "diff", "--name-only", "-z", "--no-renames", *a, theirs))
    new = set(names("--diff-filter=A", mine)) & set(names(base))
    held = set(_names(_git(root, "ls-files", "-z")))
    hit = set()
    for p in filter(_of_the_root, new):
        up = next((str(a) for a in reversed(PurePosixPath(p).parents) if str(a) != "." and str(a) not in held
                   and os.path.lexists(root / a) and ((root / a).is_symlink() or not (root / a).is_dir())), None)
        if up:
            hit.add(up)
        elif os.path.lexists(root / p):
            f = root / p
            here = gitops.run(root, "hash-object", "--no-filters", "--", p) if f.is_file() and not f.is_symlink() else None
            if here is None or here.returncode or here.stdout.strip() != _git(root, "rev-parse", f"{theirs}:{p}"):
                hit.add(p)
    if hit:
        raise GriplinkRefusal(f"the pull would overwrite {', '.join(sorted(hit))} at the root (not in the workspace's git "
                              "there); nothing was pulled. next: move them aside, then pull again", 3)


def _change_at(root: Path, rev: str, m: str) -> str | None:
    """The tree of the change member m carries in the shadow `rev`, None when it carries none."""
    tip = _fields(root, _tree_of(root, rev)).get(f"{m}.griplink/{HEADF}")
    return _git(root, "rev-parse", f"{tip.strip()}:{GC_TREE}") if tip and _holds_change(root, tip.strip()) else None


def _open_tip(root: Path, link: str | None) -> str | None:
    """The commit of the change a root's member entry (`link`, from _links) carries, None when it carries none. Closed is
    read here and not from the history: a folder made with plain git clone has an open change in its history too, and no
    name for it yet."""
    head = _ls_tree(root, link).get(HEADF) if link else None
    return _git(root, "cat-file", "blob", head[2]) if head else None


def _taken_out(root: Path, mine: str, theirs: str, their_links: dict) -> list[str]:
    """The members the other side took out of the root since the merge base, which go with the pull. One this desk has work
    in is refused: merged, the root would name a change of a member it no longer has, and every later pull and promote
    would stop on it. A member only this side added is not in the base, so it is not one of these."""
    base = _try(root, "merge-base", mine, theirs)
    if not base:
        return []
    was, ours = _links(root, _tree_of(root, base)), _links(root, _tree_of(root, mine))
    out = sorted(set(was) & set(ours) - set(their_links))
    for m in out if base != mine else ():
        moved = _ls_tree(root, ours[m])[PIN] != _ls_tree(root, was[m])[PIN]
        if not moved and _change_at(root, mine, m) in (None, _change_at(root, base, m)):
            continue  # no change of mine there, or only what they had when they took it out
        here = _git(root, "log", "--format=%h", f"{base}..{mine}", "--", f"{m}.griplink").split()
        go = "" if moved else (f". If {m} should go: save a copy of what you changed there, put the files back as they were, "
                               f"gr2 commit -a, then gr2 pull; the folder {m} stays on your disk")
        raise GriplinkRefusal(f"{m}: the other side took {m} out of this workspace, and your work in it is not in theirs "
                              f"(commits {', '.join(here)}); nothing was pulled. next: if {m} should stay, ask them to put it "
                              "back, then gr2 pull again" + go, 3)
    return out


def pull(root: Path, remote: str = "origin") -> dict:
    """Fetch the remote root, then fast-forward or merge, as git pull does. Refused, with nothing changed: work not in
    a commit (a checkout would overwrite it); a record moved on both sides (a record merge is not built); a member
    chain or pin both sides moved that cannot be merged, by member (and path); any other root conflict, with git's
    words; a remote shadow whose checkout would be refused (a name, url, path or mode gr2 will not write, a pin the
    member cannot hold, an untracked file in the way), by member. Every ref is decided and the remote's content
    checked before any moves. Then each member is checked out at the new shadow."""
    _one_branch(root, "pull")
    if remote.startswith("-") or gitops.unsafe_in_identifier(remote):
        from .read_review import _redact
        raise GriplinkRefusal(f"{_redact(remote)!r}: not a remote gr2 passes to git; nothing was pulled", 3)
    _pins_held(root, "pulled", "pull")
    left = uncommitted(root)
    if left:
        raise GriplinkRefusal(f"your changes in {', '.join(left)} are not committed and the checkout would overwrite "
                              "them; nothing was pulled. next: gr2 commit -a, then pull again", 3)
    mine = sorted(set().union(*root_changes(root)))
    if mine:
        raise GriplinkRefusal(f"your changes in the root's own files {', '.join(mine)} are not committed and the pull "
                              "could overwrite them; nothing was pulled. next: gr2 commit -a, then pull again", 3)
    gone = unlinked(root)
    if gone:
        raise GriplinkRefusal(f"{', '.join(gone)}: the link at the root is gone, or something else stands there, and the pull "
                              "would write over it; nothing was pulled. next: move that aside, gr2 checkout, then pull again", 3)
    rg = f"refs/remotes/{remote}/grip"
    _require_remote(root, remote, "pulled", "pull")
    listed = gitops.run(root, "ls-remote", remote, MAIN)
    if listed.returncode:
        raise GriplinkRefusal(f"cannot read the remote shadow from {remote}: {(listed.stderr or '').strip()}; nothing "
                              "was pulled", 5)
    try:
        listed_main = gitops.ls_remote_oid(listed.stdout, MAIN)
    except gitops.LsRemoteMalformed:
        raise GriplinkRefusal(f"cannot read the remote shadow from {remote}: a row of its listing is malformed; "
                              "nothing was pulled", 5) from None
    except ValueError:
        raise GriplinkRefusal(f"{remote} lists more than one row named {MAIN}; nothing was pulled", 5) from None
    if listed_main is None:
        return _pull_no_main(root, remote)
    carried = {r: _git(root, "rev-parse", r) for r in gitops.for_each_ref_rows(
        _git(root, "for-each-ref", "--format=%(refname)", f"{rg}/__members__/"))}  # what the remote last carried
    fetched = gitops.run(root, "fetch", "-q", "--prune", "--no-recurse-submodules", "--no-tags", remote,
                         f"+{MAIN}:refs/remotes/{remote}/main", f"+{NS}/*:{rg}/*")
    if fetched.returncode:
        raise GriplinkRefusal(f"cannot read the remote shadow from {remote}: {(fetched.stderr or '').strip()}; nothing "
                              "was pulled", 5)
    theirs = _git(root, "rev-parse", f"refs/remotes/{remote}/main")
    mine = _git(root, "rev-parse", "HEAD")
    their_stook = _cur(root, f"{rg}/STOOK")
    # 13.8 q4, the pull half: a chain the remote carried and no longer does was promoted by the incoming side; it is
    # dropped here only if this desk added nothing past what the remote carried, else refused by member
    drops, sent = [], {}
    their_links, my_links = _links(root, _tree_of(root, theirs)), _links(root, _tree_of(root, mine))
    out = _taken_out(root, mine, theirs, their_links)
    for local in gitops.for_each_ref_rows(_git(root, "for-each-ref", "--format=%(refname)", f"{NS}/__members__/")):
        r = rg + local[len(NS):]
        if local.split("/")[-2] in out:  # nothing is left in it here (_taken_out)
            drops.append(local)
            continue
        if _cur(root, r):
            continue
        was, here, m = carried.get(r), _git(root, "rev-parse", local), local.split("/")[-2]
        # the incoming history holds this very tip and its member no longer names a chain: it was promoted there,
        # whether or not this desk ever fetched the chain it sent
        published = m in their_links and HEADF not in _ls_tree(root, their_links[m])
        both = _try(root, "merge-base", here, theirs) if published else None
        if here == was or here == both:
            drops.append(local)
        elif both and _pins(root, theirs).get(m) != _gc_pin(root, both):
            sent[local] = both  # what came after it is carried onto the published commit
        elif was:
            raise GriplinkRefusal(f"{m}: {remote} no longer has the change of {m} it had at {was[:12]}, and yours goes on "
                                  f"after it; nothing was pulled. next: gr2 promote {shlex.quote(m)} to keep your work, then pull "
                                  "again", 3)
    updates, merged = [], []
    for r in gitops.for_each_ref_rows(_git(root, "for-each-ref", "--format=%(refname)", f"{rg}/__members__/",
                                           f"{rg}/__records__/")):
        local, their = NS + r[len(rg):], _git(root, "rev-parse", r)
        parts = local[len(NS) + 1:].split("/")
        name = parts[1]
        _check_name(name)
        if parts[0] == "__members__" and name not in their_links and (name in out or name not in my_links):
            continue  # a change of a member they took out, now or before an earlier pull: the server holds it still
        if (parts[0] == "__members__" and _anc(root, their, mine) is True
                and _open_tip(root, my_links.get(name)) != their):
            continue  # in my history and closed there, as after my promote: the server holds it until my next push
        here = _cur(root, local)
        if not here or _anc(root, here, their) is True:
            if here != their:
                updates.append((local, their))
            if not here and name in my_links and parts[0] == "__members__" and HEADF not in _ls_tree(root, my_links[name]):
                # promoted on this desk, and the other person went on from there: what I published is what both had
                both = _try(root, "merge-base", their, mine)
                if both and _pins(root, mine).get(name) != _gc_pin(root, both):
                    sent[local] = both
            continue
        back = _anc(root, their, here)
        if back is True:
            continue
        if back is None:
            raise GriplinkRefusal(f"{name}: cannot tell how {here[:12]} and {their[:12]} relate; nothing was pulled", 5)
        if parts[0] == "__members__" and _anc(root, here, theirs) is True:
            updates.append((local, their))  # the incoming side published ours and began another: ours is in its history
            continue
        if parts[0] == "__records__":
            raise GriplinkRefusal(f"record {name}: both sides moved it, and a record merge is not built yet; nothing was "
                                  "pulled", 3)
        updates.append((local, _merge_member(root, name, here, their)))
        merged.append(name)
    up = _anc(root, theirs, mine)
    ff = _anc(root, mine, theirs)
    if up is None or ff is None:
        raise GriplinkRefusal(f"cannot tell how the shadows {mine[:12]} and {theirs[:12]} relate; nothing was pulled", 5)
    if up:
        for local, sha in updates:
            _git(root, "update-ref", local, sha)
        for local in drops:
            _git(root, "update-ref", "-d", local)
        if their_stook and mine == theirs and not _cur(root, STOOK):
            # a folder made with plain git clone holds the root and no names: without them its first commit would keep
            # each head at the sha it came with, and that reads as a pin nobody made
            _git(root, "update-ref", STOOK, their_stook)
        return {"how": "up to date", "shadow": mine, "merged": merged, "updated": [u[0] for u in updates],
                "dropped": [d.split("/")[-2] for d in drops]}
    if ff:
        scratched = _pins_readable(root, {m: (p, theirs) for m, p in _pins(root, theirs).items()})
        try:
            _plan(root, theirs, committed_from=mine)  # the remote's content, checked before any ref moves
            _root_in_the_way(root, mine, mine, theirs)
        except BaseException as exc:
            _drop_scratch(root, scratched, exc)
            raise
        for local, sha in updates:
            _git(root, "update-ref", local, sha)
        for local in drops:
            _git(root, "update-ref", "-d", local)
        for ref in (MAIN, SHADOW):
            _git(root, "update-ref", ref, theirs)
        if their_stook:
            _git(root, "update-ref", STOOK, their_stook)
        _git(root, "reset", "-q", "--soft", theirs)
        for p in set(_ls_tree(root, _tree_of(root, mine), recursive=True)) - set(_ls_tree(root, _tree_of(root, theirs), recursive=True)):
            if _is_field(p):  # a field the incoming root no longer has: left behind it would read as a change of ours
                (root / p).unlink(missing_ok=True)
        _git(root, "read-tree", theirs)
        _git(root, "checkout-index", "-a", "-f")
        how = "fast-forward"
    else:
        base = _try(root, "merge-base", mine, theirs)
        pins = _decide_pins(root, base, mine, theirs)
        # the pins the merge records, mine where only my side moved one, each read before any ref moves
        recorded = _merged_pins(root, base, mine, theirs, pins)
        scratched = _pins_readable(root, recorded, mine, theirs)
        try:
            merged += [m for m in _onto_new_pins(root, recorded, updates, drops, sent) if m not in merged]
            _plan(root, theirs, committed_from=mine)  # the remote's content, checked before any ref moves
            _root_in_the_way(root, base or mine, mine, theirs)
            names = _merged_names(root, their_stook)
            for local in set(sent) - set(drops):  # they dropped the head of what they published; this change goes on
                names[f"{local.split('/')[-2]}.griplink/{HEADF}"] = REFP + local
            r = gitops.run(root, "merge", "-q", "--no-commit", "--no-ff", "--no-verify", theirs)
            un = [p for p in (gitops.run(root, "diff", "--name-only", "-z", "--diff-filter=U").stdout or "").split("\0")
                  if p]
            pin_paths = {f"{m}.griplink/{PIN}": pin for m, pin in pins.items()}
            real = [p for p in un if not _is_field(p) and p not in pin_paths]
            if (r.returncode and not un) or real:
                said = ((r.stderr or "") + (r.stdout or "")).strip()
                gitops.run(root, "merge", "--abort")
                raise GriplinkRefusal(f"the root merge stopped: {said}; nothing was pulled", 3)
        except BaseException as exc:
            _drop_scratch(root, scratched, exc)
            raise
        for m in out:  # git keeps a field only my side added, with no conflict, and lists a conflicted one: both go
            for p in set((gitops.run(root, "ls-files", "-z", "--", f":(top,literal){m}.griplink").stdout or "").split("\0")) - {""}:
                _git(root, "update-index", "--force-remove", "--", p)
                if _is_field(p):
                    (root / p).unlink(missing_ok=True)
        for p in un:
            if _is_field(p):  # a head both sides moved, or one side dropped: the cut writes every head again
                _git(root, "update-index", "--force-remove", "--", p)
        for p, pin in pin_paths.items():  # gr2's answer, whatever git did with the gitlink
            _git(root, "update-index", "--add", "--cacheinfo", f"160000,{pin},{p}")
        for local, sha in updates:
            _git(root, "update-ref", local, sha)
        for local in drops:
            _git(root, "update-ref", "-d", local)
        _git(root, "merge", "--quit")  # the cut's soft reset refuses mid-merge; the two parents go to the cut
        _cut(root, f"pull: merge {theirs[:12]}", [mine, theirs], names=names,
             extra_stook_parents=(their_stook,) if their_stook else ())
        how = "merged"
    checkout(root, committed_from=mine)
    return {"how": how, "shadow": _git(root, "rev-parse", "HEAD"), "merged": merged, "updated": [u[0] for u in updates],
            "dropped": [d.split("/")[-2] for d in drops if d.split("/")[-2] not in out], "taken_out": out}


# ---- promote (step 4) ------------------------------------------------------------------------------------------------
def _move_member(mrepo: Path, pin: str, sha: str) -> None:
    """The member's checkout moves from the pin to the promoted commit. A member on a branch that stands at the pin
    stays on it and the branch moves forward with it, as a commit made there would; a branch that stands elsewhere, or
    that the new commit does not descend from, is left where it is and the checkout is detached."""
    branch = _try(mrepo, "symbolic-ref", "-q", "HEAD")
    follows = branch and _cur(mrepo, branch) == pin and _anc(mrepo, pin, sha) is True
    _git(mrepo, "checkout", "-q", "--detach", "-f", sha)
    if follows:
        _git(mrepo, "update-ref", branch, sha, pin)
        _git(mrepo, "symbolic-ref", "HEAD", branch)


def _reland_promoted(root: Path, m: str, mrepo: Path, pin: str) -> tuple[str, int] | None:
    """13.8 q1 for a change already promoted to a member commit (13.2 promote: "already a member commit the remote
    lacks"): when the member's branch, as push or pull last fetched it (no network here), has moved past the pin and
    does not hold it, the pin's commits land on that tip as ONE commit, 3-way from the merge base. It keeps the pin
    commit's author, committer and both dates; only the parent and the tree change. The messages of the commits the
    remote lacks are joined oldest first, and only when one author made them all: mixed authors refuse with nothing
    moved, since joining would drop an author. A real conflict refuses by member and path with nothing moved.
    When the 3-way tree equals the tip's, the branch already holds the change and the tip itself is returned with 0
    paths, so no empty commit is written. Returns (the commit the pin moves to, the paths it carries), or None when
    there is nothing to re-land."""
    branch = member_branch(root, m, "promoted")
    tip = _cur(mrepo, f"refs/remotes/origin/{branch}")
    if not tip or tip == pin or _anc(mrepo, tip, pin) is not False or _anc(mrepo, pin, tip) is not False:
        return None
    mb = gitops.run(mrepo, "merge-base", pin, tip)
    if mb.returncode:
        raise GriplinkRefusal(f"{m}: the pin {pin[:12]} and {branch} at {tip[:12]} share no history; nothing was "
                              "promoted", 3)
    base = mb.stdout.strip()
    mt =gitops.run(mrepo, "merge-tree", "--write-tree", "--name-only", "--no-messages", "--merge-base", base, tip,
                    pin)
    out = (mt.stdout or "").splitlines()
    if mt.returncode == 1:
        raise GriplinkRefusal(f"{m}: the change and {branch} at {tip[:12]} both changed {', '.join(out[1:])}; "
                              "nothing was promoted. next: in the member's checkout, git merge "
                              f"origin/{shlex.quote(branch)} and resolve, then gr2 commit -a, then gr2 promote "
                              f"{shlex.quote(m)} again", 3)
    if mt.returncode or not out:
        raise GriplinkRefusal(f"{m}: cannot merge the change onto {branch} at {tip[:12]}: "
                              f"{(mt.stderr or '').strip()}; nothing was promoted", 5)
    if out[0] == _git(mrepo, "rev-parse", f"{tip}^{{tree}}"):
        # the branch already holds the change by content (landed upstream as a rebase or squash): no commit is
        # written, the pin moves to the tip itself, and push has nothing of this member to send
        return tip, 0
    # authors are counted only when a commit is to be written: a branch that already holds the change joins nothing
    commits = _git(mrepo, "rev-list", "--reverse", f"{base}..{pin}").split()
    authors = {_git(mrepo, "log", "-1", "--format=%an <%ae>", c) for c in commits}
    if len(authors) > 1:
        raise GriplinkRefusal(f"{m}: the {len(commits)} commits {branch} lacks carry {len(authors)} authors, and gr2 "
                              "joins one author's commits only; nothing was promoted. next: in the member's checkout, "
                              f"git rebase origin/{shlex.quote(branch)}, then gr2 commit -a, then gr2 promote "
                              f"{shlex.quote(m)} again", 3)
    who = _git(mrepo, "log", "-1", "--date=raw", "--format=%an%x00%ae%x00%ad%x00%cn%x00%ce%x00%cd", pin).split("\0")
    env = dict(os.environ, GIT_AUTHOR_NAME=who[0], GIT_AUTHOR_EMAIL=who[1], GIT_AUTHOR_DATE="@" + who[2],
               GIT_COMMITTER_NAME=who[3], GIT_COMMITTER_EMAIL=who[4], GIT_COMMITTER_DATE="@" + who[5])
    msg = "\n\n".join(_git(mrepo, "log", "-1", "--format=%B", c).strip() for c in commits) + "\n"
    sha = _git(mrepo, "commit-tree", out[0], "-p", tip, input=msg, env=env)
    paths = len(_git(mrepo, "diff", "--name-only", tip, sha).splitlines())
    return sha, paths


def _refuse_overwrite(mrepo: Path, m: str, sha: str) -> None:
    hit = _would_overwrite(mrepo, sha)
    if hit:
        raise GriplinkRefusal(f"{m}: promote would overwrite {', '.join(hit)} in the member's checkout (untracked or "
                              "ignored there); nothing was promoted. next: move them aside, or add and commit them in "
                              f"the member, then gr2 promote {shlex.quote(m)} again", 3)


def promote(root: Path, m: str) -> dict:
    """The member's workspace change becomes one commit in the member's own git; the one step that writes there. Its
    tree is the pin's with the change applied, its one parent the pin, its author, committer, both dates and message
    the change's tip GripCommit's; when the member's branch (13.8 q3) has moved past the pin, as the tracking ref
    push or pull last fetched shows (no network here), the commit lands on that tip instead, 3-way from the merge
    base, and a real conflict refuses by member and path with nothing moved (13.8 q1). Then the pin moves to it, the member's STOOK is deleted, its head follows that
    branch again (so a head held by `pin` stops holding the old change), and the STOOK and SHADOW are cut. Records are
    untouched.

    Everything is read and checked before it moves any local ref: a member gr2 does not know, a member that is not
    checked out or does not hold its pin, uncommitted work in it, a change the shadow does not hold yet, and each path
    and mode of the change, all refused by name. The new commit is in the member's local git only; it reaches the
    member's remote with `gr2 push` when push_members is on (13.8 q2), which also deletes the old chain on the root
    remote by lease (13.8 q4), and pull drops a chain the incoming side promoted. Returns {"member", "commit", "paths", "shadow"}; with nothing to
    promote, commit is None and nothing moves."""
    _one_branch(root, "promote")
    _check_name(m)
    links = _links(root, _git(root, "rev-parse", "HEAD^{tree}"))
    if m not in links:
        raise GriplinkRefusal(f"{m}: not a member of this workspace; nothing was promoted", 3)
    mrepo = member_dir(root, m)
    if not (mrepo / ".git").exists():
        raise GriplinkRefusal(f"{m}: not checked out; nothing was promoted. next: gr2 checkout, then promote again", 3)
    if _unfinished(mrepo) == NOT_ITS_OWN:  # else git answers the pin check below from the root's repository
        _refuse_unfinished(m, mrepo, "promoted", "promote")
    e = _ls_tree(root, links[m])
    pin = e[PIN][2]
    if not _has(mrepo, pin + "^{commit}"):  # before uncommitted(), which diffs against the pin
        raise GriplinkRefusal(f"{m}: its checkout does not hold the pin {pin[:12]}; nothing was promoted. next: fetch "
                              "in the member, then promote again", 3)
    _refuse_unfinished(m, mrepo, "promoted", "promote")  # a clone that holds its pin and stopped before its files
    if m in status(root)["moved"] or m in uncommitted(root):
        raise GriplinkRefusal(f"{m}: its change is not all in a commit yet; nothing was promoted. next: gr2 commit -a, "
                              "then promote again", 3)
    shadow = _git(root, "rev-parse", "HEAD")
    chain = _cur(root, member_ref(m))
    if chain and HEADF in e and chain != _git(root, "cat-file", "blob", e[HEADF][2]):  # a head held by `pin`
        raise GriplinkRefusal(f"{m}: it is pinned, and a later commit of its change is not what the workspace holds; "
                              f"promote would drop that commit, so nothing was promoted. next: gr2 follow {shlex.quote(m)}, gr2 "
                              "commit, then promote again", 3)
    overlay, deleted = _change_in(root, "HEAD", m)
    if not overlay and not deleted:
        # 13.2 promote also covers a change that is already a member commit the remote lacks: re-land it on the
        # member's branch when that branch moved past it (13.8 q1), else there is nothing to promote
        relanded = _reland_promoted(root, m, mrepo, pin)
        if relanded is None:
            return {"member": m, "commit": None, "paths": 0, "shadow": shadow}
        sha, paths = relanded
        _refuse_overwrite(mrepo, m, sha)
        _move_member(mrepo, pin, sha)
        _git(root, "update-index", "--cacheinfo", f"160000,{sha},{m}.griplink/{PIN}")
        _set_field(root, f"{m}.griplink/{HEADF}", REFP + member_ref(m))
        shadow = _cut(root, f"promote {m} -> {sha[:12]}", [shadow])[1]
        return {"member": m, "commit": sha, "paths": paths, "shadow": shadow}
    tip = _git(root, "cat-file", "blob", e[HEADF][2])
    for p, mode, _ in overlay:
        _check_path(m, p)
        if mode not in _MODES:
            raise GriplinkRefusal(f"{m}: the workspace change gives {p!r} mode {mode}, which gr2 will not write; "
                                  "nothing was promoted", 3)
    for p in deleted:
        _check_path(m, p)
    gc = _ls_tree(root, _git(root, "rev-parse", f"{tip}^{{tree}}"))
    rd = lambda n: gitops.out_bytes(root, "cat-file", "blob", gc[n][2]).decode("utf-8", "surrogateescape")  # noqa: E731
    env = dict(os.environ)
    for who, ident, date in (("AUTHOR", GC_AUTHOR, GC_ADATE), ("COMMITTER", GC_COMMITTER, GC_CDATE)):
        got = re.fullmatch(r"([^<>\n]*?) <([^<>\n]*)>", rd(ident).strip())
        when = rd(date).strip()
        if not got or not re.fullmatch(r"\d+ [+-]\d{4}", when):
            raise GriplinkRefusal(f"{m}: the change's {who.lower()} is not one gr2 writes into a commit; nothing was "
                                  "promoted", 3)
        env.update({f"GIT_{who}_NAME": got[1], f"GIT_{who}_EMAIL": got[2], f"GIT_{who}_DATE": "@" + when})
    for p, _, b in overlay:
        _copy_blob(root, mrepo, b)
    idx = Path(_git(mrepo, "rev-parse", "--git-dir"))
    idx = (idx if idx.is_absolute() else mrepo / idx) / "grip-promote-index"
    ienv = dict(os.environ, GIT_INDEX_FILE=str(idx))
    _git(mrepo, "read-tree", pin, env=ienv)
    for p, mode, b in overlay:
        _git(mrepo, "update-index", "--add", "--replace", "--cacheinfo", f"{mode},{b},{p}", env=ienv)
    for p in deleted:
        _git(mrepo, "update-index", "--force-remove", "--", p, env=ienv)
    tree = _git(mrepo, "write-tree", env=ienv)
    idx.unlink()
    parent = pin
    branch = member_branch(root, m, "promoted")
    tip = _cur(mrepo, f"refs/remotes/origin/{branch}")
    if tip and tip != pin and _anc(mrepo, tip, pin) is False:
        # 13.8 q1: the member's branch moved past the pin, as push or pull last fetched it (no network here): the
        # change lands on that tip, 3-way from the merge base, both changes in it; a real conflict moves nothing
        mb = gitops.run(mrepo, "merge-base", pin, tip)
        if mb.returncode:
            raise GriplinkRefusal(f"{m}: the pin {pin[:12]} and {branch} at {tip[:12]} share no history; nothing was "
                                  "promoted", 3)
        change = _git(mrepo, "commit-tree", tree, "-p", pin, input=rd(GC_MSG), env=env)
        mt = gitops.run(mrepo, "merge-tree", "--write-tree", "--name-only", "--no-messages",
                        "--merge-base", mb.stdout.strip(), tip, change)
        out = (mt.stdout or "").splitlines()
        if mt.returncode == 1:
            raise GriplinkRefusal(f"{m}: the change and {branch} at {tip[:12]} both changed {', '.join(out[1:])}; "
                                  "nothing was promoted. next: change those paths in the workspace so they no longer "
                                  "collide, gr2 commit -a, then promote again", 3)
        if mt.returncode or not out:
            raise GriplinkRefusal(f"{m}: cannot merge the change onto {branch} at {tip[:12]}: "
                                  f"{(mt.stderr or '').strip()}; nothing was promoted", 5)
        tree, parent = out[0], tip
    _refuse_overwrite(mrepo, m, tree)
    sha = _git(mrepo, "commit-tree", tree, "-p", parent, input=rd(GC_MSG), env=env)
    # every check is behind us: now the refs move, the member's first
    _move_member(mrepo, pin, sha)
    _git(root, "update-ref", "-d", member_ref(m))
    _git(root, "update-index", "--cacheinfo", f"160000,{sha},{m}.griplink/{PIN}")
    _set_field(root, f"{m}.griplink/{HEADF}", REFP + member_ref(m))
    shadow = _cut(root, f"promote {m} -> {sha[:12]}", [shadow])[1]
    return {"member": m, "commit": sha, "paths": len(overlay) + len(deleted), "shadow": shadow}
