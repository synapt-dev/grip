"""The members a `review bind` can bind without being told: the ones whose checkout is ahead of its pin.

Reads the workspace spec and the root's ``grip.toml`` through the loader downstream uses (a malformed file refuses
there, by name), takes every member's pin through the one validator, and compares it to the head of the member's own
checkout. Nothing here binds anything; it only chooses rows, and the caller prints them before it binds.
"""
from __future__ import annotations

import shlex
from pathlib import Path
from typing import NamedTuple

from . import gitops, lane_downstream


class Member(NamedTuple):
    name: str
    path: str
    url: str | None
    ref: str | None
    pin: str | None  # a full 40-hex commit, or None when the workspace records none


class Choice(NamedTuple):
    rows: list[dict]
    skipped: list[str]  # "name (reason)" for every member not chosen, so a short list never reads as a complete one
    # "name (reason)" for every member whose checkout moved but could not be measured. The caller refuses the whole
    # set on any of these: binding the others would mint one review for part of a change set.
    refused: tuple[str, ...] = ()
    # names of the members whose base is the live remote head of their ref (the workspace records no pin for them)
    live: frozenset[str] = frozenset()
    # names of the full root's members whose change is still carried on the root (their STOOK chain exists): a pin
    # needs a member commit, so the caller names each with `gr2 promote <m>` as the step (spec 13.5 item 10(c))
    carried: tuple[str, ...] = ()
    # names of the full root's members whose base is their remote-tracking tip (spec 13.5 item 10(c)), not the pin
    tracking: frozenset[str] = frozenset()


def _text(value: object) -> str | None:
    return value if isinstance(value, str) and value else None


def workspace_members(workspace_root: Path) -> list[Member]:
    return [
        Member(m["name"], _text(m.get("path")) or m["name"], _text(m.get("url")),
               _text(m.get("ref")), lane_downstream.pin_of(m))
        for m in (lane_downstream.load_members(workspace_root) or [])
    ]


def _full_root_members(workspace_root: Path) -> tuple[list[Member], dict[str, str]]:
    """A full root's members (no workspace spec, no grip.toml), read from the root commit's .gitmodules by the one set
    reader, each pinned by its gitlink in HEAD; a member HEAD does not pin is named, never pinned from elsewhere. A
    declaration the reader refuses (DeclaredSetError) is raised to the caller, never read as no members."""
    from .declared_sets import DeclaredSet, read, gitlinks

    declaration = read(workspace_root, "HEAD")
    pins, missing = gitlinks(workspace_root, "HEAD", declaration, DeclaredSet("", tuple(sorted(declaration.members))))
    # ref stays None here: the member's branch is read per member in changed_member_rows through griplink.member_branch,
    # the one reader push uses too, so a line it refuses names that member instead of failing the whole read.
    members = [Member(name, declaration.members[name]["path"], _text(declaration.members[name].get("remote")), None,
                      pins[name]) for name in sorted(pins)]
    return members, {name: f"{name} (no gitlink at {declaration.members[name]['path']} in HEAD)" for name in missing}


def changed_member_rows(workspace_root: Path, only: list[str] | None = None) -> Choice:
    """One bind row per member whose pin is an ancestor of its distinct checkout head. A member with no pin takes the live
    remote head of its ref as base instead, and is refused by name when its HEAD is detached, when that head is not an
    ancestor of its checkout (behind), or when such members sit on different branches. A member with no url, no checkout
    or an unreadable head is not chosen and is named with the reason. A member whose head differs from its pin but
    whose ancestry cannot be read (the pin is not in the checkout, say) is named in ``refused``: it may carry a change
    this function cannot measure, so the caller must not bind the rest without it. ``only`` narrows to the named members and
    names any that the workspace does not declare."""
    from .commit import entered_member_roots

    from .workspace_guidance import is_full_mode_root

    unpinned: dict[str, str] = {}
    full = lane_downstream.load_members(workspace_root) is None and is_full_mode_root(workspace_root)
    if full:
        members, unpinned = _full_root_members(workspace_root)
    else:
        members = workspace_members(workspace_root)
    roots = entered_member_roots(workspace_root)
    declared = {m.name for m in members} | set(unpinned)
    rows: list[dict] = []
    refused: list[str] = []
    carried: list[str] = []
    tracking: set[str] = set()
    branches: dict[str, str] = {}  # member -> branch, for the members whose base came from the live head
    skipped: list[str] = [f"{n} (not a member of this workspace)" for n in (only or []) if n not in declared] + [
        why for n, why in unpinned.items() if only is None or n in only]
    for m in members:
        if only is not None and m.name not in only:
            skipped.append(f"{m.name} (excluded by --members)")
            continue
        checkout = roots.get(m.name, workspace_root / m.path)
        if m.url is None:
            skipped.append(f"{m.name} (no remote url recorded)")
            continue
        head = gitops.git(checkout, "rev-parse", "--verify", "HEAD") if checkout.is_dir() else None
        if head is None or head.returncode != 0:
            skipped.append(f"{m.name} (no checkout at {checkout})")
            continue
        sha = head.stdout.strip()
        if full and _carried(workspace_root, m.name, checkout, sha):
            # Read from the member's STOOK chain on the root (13.1), never from "no member commit": the chain holds a
            # change the checkout's head does not, and only `gr2 promote` turns it into a member commit a pin binds.
            carried.append(m.name)
            skipped.append(f"{m.name} (carries a change on the root, not yet a member commit; "
                           f"`gr2 promote {shlex.quote(m.name)}`)")
            continue
        ref = m.ref if m.ref and m.ref.startswith("refs/") else f"refs/heads/{m.ref or 'main'}"
        if m.pin is None:
            # No pin recorded (no `store init`): the base is the live remote head of the member's ref, the one base
            # the bind accepts, read here so a member that cannot take it is named before any id is minted.
            branch = gitops.git(checkout, "symbolic-ref", "-q", "--short", "HEAD")
            if branch.returncode != 0:
                refused.append(f"{m.name}: detached HEAD and no workspace pin; check out the feature branch or name the row")
                continue
            live, why = _live_head(checkout, m.url, ref)
            if live is None:
                refused.append(f"{m.name} (no workspace pin, and the live head of {ref} could not be read: {why})")
                continue
            if sha == live:
                skipped.append(f"{m.name} (the workspace records no pin and its checkout is at the live head of {ref}; "
                               "`gr2 store init` records one)")
                continue
            ancestry = gitops.ancestry_proc(checkout, live, sha, via_cwd=True)
            if ancestry.returncode != 0:
                refused.append(f"{m.name} is behind {ref}; rebase onto it" if ancestry.returncode == 1 else
                               f"{m.name} (no workspace pin, and the live head of {ref} {live[:12]} is not in its "
                               "checkout; fetch it)")
                continue
            branches[m.name] = branch.stdout.strip()
            rows.append(_row(m, ref, sha, live, checkout))
            continue
        if full:
            # Spec 13.5 item 10(c): at a full root the base is the member's remote-tracking tip on its
            # branch, read with no network, never the root's pin; promote lands on that tip and moves the pin, so the
            # commits between them are what push will send. The branch comes from griplink.member_branch, the reader
            # promote and push use (13.8 q3): "." is the root's own branch, and a line starting with "-" or one git
            # rejects as a branch name refuses by member, so it never reaches a step printed below.
            from . import griplink

            try:
                branch = griplink.member_branch(workspace_root, m.name, done="pinned")
            except griplink.GriplinkRefusal as exc:
                refused.append(f"{m.name} ({str(exc).removeprefix(f'{m.name}: ')})")
                continue
            ref = f"refs/heads/{branch}"
            track = f"refs/remotes/origin/{branch}"
            # The exact ref only: rev-parse resolves a name by git's dwim rules, so with the tracking ref absent a tag or
            # branch spelled refs/remotes/origin/<b> (refs/tags/refs/remotes/...) would answer for it. show-ref
            # --verify takes the full name and nothing else.
            exact = gitops.git(checkout, "show-ref", "--verify", "--hash", track)
            tip = (gitops.git(checkout, "rev-parse", "-q", "--verify", f"{exact.stdout.strip()}^{{commit}}")
                   if exact.returncode == 0 and exact.stdout.strip() else exact)
            if exact.returncode != 0 or tip.returncode != 0:
                refused.append(f"{m.name} (no remote-tracking ref {track} in its checkout; git -C {shlex.quote(str(checkout))} "
                               f"fetch origin {shlex.quote(branch)}, then pin again)")
                continue
            base = tip.stdout.strip()
            if sha == base:
                skipped.append(f"{m.name} (checkout is at its remote-tracking tip {track})")
                continue
            ancestry = gitops.ancestry_proc(checkout, base, sha, via_cwd=True)
            if ancestry.returncode == 1 and gitops.ancestry_proc(checkout, sha, base, via_cwd=True).returncode == 0:
                skipped.append(f"{m.name} (checkout is behind its remote-tracking tip {track} and has no commit of its "
                               "own to pin)")
                continue
            if ancestry.returncode == 1:
                # Neither behind nor "not ahead": the remote moved after promote, and the step is the one push prints
                # for the same state; or it moved under commits made on a branch in the member (gr2 change, or git).
                # The member holds commits of its own, so the others are not pinned without it.
                refused.append(f"{m.name} (its remote-tracking tip {track} is not an ancestor of its checkout: if the "
                               f"member remote moved after a promote, gr2 promote {shlex.quote(m.name)} again onto the "
                               "moved tip, then pin; for commits of your own on a branch, git -C "
                               f"{shlex.quote(m.name)} rebase {track.removeprefix('refs/remotes/')}, then pin)")
                continue
            if ancestry.returncode != 0:
                detail = (ancestry.stderr or ancestry.stdout or "").strip().splitlines()
                refused.append(f"{m.name} (ancestry could not be read): {track} {base[:12]}, checkout {sha[:12]}"
                               + (f", git said: {detail[0]}" if detail else ""))
                continue
            tracking.add(m.name)
            rows.append(_row(m, ref, sha, base, checkout))
            continue
        if sha == m.pin:
            skipped.append(f"{m.name} (checkout is at the workspace's pin)")
            continue
        ancestry = gitops.ancestry_proc(checkout, m.pin, sha, via_cwd=True)
        if ancestry.returncode == 1 and gitops.ancestry_proc(checkout, sha, m.pin, via_cwd=True).returncode == 0:
            skipped.append(f"{m.name} (checkout is behind the workspace's pin and has no commit of its own to pin)")
            continue
        if ancestry.returncode == 1:
            refused.append(f"{m.name} (checkout does not descend from the workspace's pin {m.pin[:12]} and has commits "
                           f"of its own; git -C {shlex.quote(m.path)} rebase {m.pin[:12]}, then pin)")
            continue
        if ancestry.returncode != 0:
            detail = (ancestry.stderr or ancestry.stdout or "").strip().splitlines()
            refused.append(f"{m.name} (ancestry could not be read): pin {m.pin[:12]}, checkout {sha[:12]}"
                           + (f", git said: {detail[0]}" if detail else ""))
            continue
        rows.append(_row(m, ref, sha, m.pin, checkout))
    if rows:
        # A review of the others would say "one change" while these members' part of it stays on the root.
        refused += [why for why in skipped if why.split(" ", 1)[0] in carried]
    if len(set(branches.values())) > 1:
        # One review is one change set; with no pin to say which commits belong to it, the branch is the only claim.
        refused.append("members on different branches and no workspace pin: "
                       + ", ".join(f"{n} on {b}" for n, b in branches.items()))
    return Choice(rows, skipped, tuple(refused), frozenset(branches), tuple(carried), frozenset(tracking))


def _carried(workspace_root: Path, name: str, checkout: Path, head: str) -> bool:
    """True when the full root carries a change for member ``name`` that its checkout's ``head`` does not hold
    (griplink.carried: the STOOK chain of spec 13.1, read path by path)."""
    from . import griplink

    return griplink.carried(workspace_root, name, checkout, head)


def _row(m: Member, ref: str, head: str, base: str, checkout: Path) -> dict:
    return {"key": m.name, "remote": m.url, "path": m.path, "head": head, "base": base,
            "ref": ref, "title": "", "body": "", "source": str(checkout.resolve())}


def _live_head(checkout: Path, url: str, ref: str) -> tuple[str | None, str]:
    """(oid, "") for the remote's row named exactly ``ref``, else (None, why)."""
    proc = gitops.git(checkout, "ls-remote", "--", url, ref)
    if proc.returncode != 0:
        detail = (proc.stderr or "").strip().splitlines()
        return None, detail[0] if detail else f"git ls-remote exited {proc.returncode}"
    try:
        oid = gitops.ls_remote_oid(proc.stdout, ref)
    except ValueError as exc:  # LsRemoteMalformed is a ValueError
        return None, str(exc)
    return (oid, "") if oid else (None, "the remote holds no such ref")
