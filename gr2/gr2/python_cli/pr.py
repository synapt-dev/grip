"""gr2 PR group orchestration.

Implements multi-repo PR lifecycle from PR-LIFECYCLE.md:
- create_pr_group: Create linked PRs across repos with pr_group_id
- merge_pr_group: Merge all PRs in a group (stops on first failure)
- check_pr_group_status: Poll status/checks and emit change events
- record_pr_review: Record an externally-submitted review event

The PlatformAdapter is group-unaware. This module assigns pr_group_id,
persists group metadata, and emits events per HOOK-EVENT-CONTRACT.md
section 3.2 (PR Lifecycle).
"""
from __future__ import annotations

import json
import os
import shlex
import sys
from collections.abc import Callable, Mapping
from pathlib import Path
from typing import Any

from .events import EventType, emit, emit_after_outcome
from .review import ReviewError, host_pr_head_oid
from .merge_verification import (
    CompletedMerge,
    MergeVerificationTarget,
    consume_merge_receipt,
)
from .platform import (
    AdapterError,
    CreatePRRequest,
    MergeEvidenceError,
    MergeMethod,
    MergeReceipt,
    PlatformAdapter,
    RemoteTarget,
    adapter_api_version,
    require_adapter_capability,
)

__all__ = [
    "MergeMethod",
    "PRHeadPinError",
    "PRUnpinnedError",
    "PRMergeError",
    "PRMergeGroupError",
    "PRMergeOutcomeUnknownError",
    "PRMergePostconditionError",
    "PRMergeTargetError",
    "UnpermittedMergeMethodError",
    "check_pr_group_status",
    "create_pr_group",
    "merge_pr_group",
    "record_pr_review",
    "resolve_merge_method",
]


class UnpermittedMergeMethodError(RuntimeError):
    """The requested method is known, but workspace policy does not permit it."""

    def __init__(self, requested: MergeMethod, permitted: list[str]) -> None:
        self.requested = requested
        self.permitted = list(permitted)
        allowed = ", ".join(self.permitted) or "none"
        super().__init__(
            f"merge method {requested.value!r} is not permitted here "
            f"(permitted: {allowed}); refusing rather than substituting another method"
        )


def _is_full_sha(value: object) -> bool:
    return isinstance(value, str) and len(value) == 40 and all(c in "0123456789abcdef" for c in value)


def _parse_method(name: str, *, source: str) -> MergeMethod:
    try:
        return MergeMethod(name)
    except ValueError:
        expected = ", ".join(method.value for method in MergeMethod)
        raise ValueError(
            f"unrecognised merge method {name!r} from {source} "
            f"(expected one of: {expected}); refusing rather than falling back"
        ) from None


def resolve_merge_method(
    explicit: str | None = None,
    configured: str | None = None,
    permitted: list[str] | None = None,
) -> MergeMethod:
    """Resolve explicit, then configured, then merge-commit strategy."""

    if explicit is not None:
        chosen = _parse_method(explicit, source="--method")
    elif configured is not None:
        chosen = _parse_method(configured, source="workspace setting")
    else:
        chosen = MergeMethod.MERGE

    if permitted is not None and chosen.value not in permitted:
        raise UnpermittedMergeMethodError(chosen, permitted)
    return chosen


class PRMergeError(RuntimeError):
    """A merge command failed, carrying prior completed host operations."""

    operation_acknowledged = False
    outcome_unknown = False

    def __init__(
        self,
        repo: str,
        pr_number: int,
        reason: str,
        *,
        completed: list[CompletedMerge],
    ) -> None:
        self.repo = repo
        self.pr_number = pr_number
        self.reason = reason
        self.completed = list(completed)
        already = ", ".join(item.receipt.observed.repo for item in self.completed)
        suffix = (
            f" (ALREADY MERGED, do not retry: {already})"
            if self.completed
            else " (nothing had merged yet)"
        )
        super().__init__(f"merge failed for {repo}#{pr_number}: {reason}{suffix}")


class PRPrePassRefusal(PRMergeError):
    """The pre-pass refused before the first merge: nothing happened.

    The CLI prints the refusal, exits with `exit_code` and writes nothing: no
    event, no group_state change, because no merge was attempted.
    """

    status = "refused"
    exit_code = 1

    def __init__(
        self,
        repo: str,
        pr_number: int,
        reason: str,
        *,
        members: list[dict[str, Any]] | None = None,
    ) -> None:
        # Every pinned member the pass read: repo, number, pin, host_head, state.
        self.members = list(members or [])
        super().__init__(repo, pr_number, reason, completed=[])


class ClosedMembersError(PRPrePassRefusal):
    """A recorded PR is closed on the host, so NOTHING merged.

    A recorded number is only a claim about the host; a PR closed since it was
    recorded must not be merged by number. `closed` names every closed member.
    """

    status = "refused_closed"

    def __init__(self, closed: list[tuple[str, int]]) -> None:
        self.closed = list(closed)
        repo, number = self.closed[0]
        super().__init__(repo, number, ", ".join(f"{r}#{n} is closed" for r, n in self.closed))


class ReplacementRefusedError(PRPrePassRefusal):
    """`accept_replacement` found no ONE open PR it may take in a closed member's place, so NOTHING merged:
    none at the reviewed head, several, or one on another base."""

    status = "refused_closed"


class ReplacementUnreadableError(PRPrePassRefusal):
    """The open PRs at a closed member's reviewed head, or a base to compare, could not be read.
    Unknown is never read as none or as a match: refuse, as an unreadable head does."""

    status = "refused_unreadable"
    exit_code = 5


class PRHeadUnreadableError(PRPrePassRefusal):
    """The host's current PR head could not be read, so the answer is unknown.

    An unreadable head is not a moved head and not a matching one: refuse.
    """

    status = "refused_unreadable"
    exit_code = 5

    def __init__(
        self,
        repo: str,
        pr_number: int,
        reason: str,
        *,
        members: list[dict[str, Any]] | None = None,
    ) -> None:
        super().__init__(
            repo,
            pr_number,
            f"the host's current head could not be read ({reason}); nothing merged",
            members=members,
        )


class PRUnpinnedError(PRPrePassRefusal):
    """A member carries no reviewed head pin, so NOTHING merged.

    There is no unpinned mode: a merge lands only bytes somebody read, and a
    member with no pin has no read to hold it to.
    """

    status = "refused_unpinned"
    exit_code = 4

    def __init__(
        self,
        repo: str,
        pr_number: int,
        *,
        unpinned: list[tuple[str, int]],
        ambiguous: list[tuple[str, int, list[str]]] = (),
    ) -> None:
        self.unpinned = [name for name, _ in unpinned]
        # A member given two or more disagreeing pins is AMBIGUOUS, and the refusal
        # names every pin it was given, never just the member.
        self.ambiguous = {name: list(shas) for name, _, shas in ambiguous}
        parts = []
        if self.unpinned:
            parts.append(f"no reviewed head bound for {', '.join(self.unpinned)}")
        for name, shas in self.ambiguous.items():
            parts.append(f"{name}: {_count_word(len(shas))} pins, {_and_join([sha[:12] for sha in shas])}")
        reason = "; ".join(parts) + "; pin every member to the head you read. Nothing merged."
        members = [
            {"repo": name, "number": number, "pin": None, "host_head": None, "state": "UNPINNED"}
            for name, number in unpinned
        ] + [
            {"repo": name, "number": number, "pin": None, "pins": list(shas), "host_head": None,
             "state": "AMBIGUOUS"}
            for name, number, shas in ambiguous
        ]
        super().__init__(repo, pr_number, reason, members=members)


def _count_word(count: int) -> str:
    return {2: "two", 3: "three", 4: "four"}.get(count, str(count))


def _and_join(items: list[str]) -> str:
    return items[0] if len(items) == 1 else ", ".join(items[:-1]) + " and " + items[-1]


class PRHeadPinError(PRPrePassRefusal):
    """A pinned member's head moved after the reads, so NOTHING merged.

    `completed` is always empty by construction: the pin pass runs before the
    first merge. That is the difference between this and a per-call check --
    an adapter refusing only the member it has reached has already merged the
    members before it, and a group that lands half of bytes nobody read is the
    defect the pin exists to prevent.
    """

    status = "refused_head_moved"
    exit_code = 3

    def __init__(
        self,
        repo: str,
        pr_number: int,
        *,
        expected: str,
        actual: str | None,
        completed: list[CompletedMerge] | None = None,
        members: list[dict[str, Any]] | None = None,
    ) -> None:
        self.expected = expected
        self.actual = actual
        shown = actual[:8] if actual else "unreadable"
        reason = (
            f"head is {shown} ({actual or 'the adapter could not report it'}) but the "
            f"reviewed head was {expected[:8]} ({expected}): the branch moved after the "
            "reads, so merging would land bytes nobody reviewed, and an unreadable head "
            "is not the same as an unchanged one. Re-bind the review to the current head "
            "and read it again, or pass the head you actually read."
        )
        super().__init__(repo, pr_number, reason, members=members)


class PRMergeTargetError(PRMergeError):
    """A member has no explicit local verification target, so NOTHING merged.

    `completed` is always empty by construction: this is checked before the pin
    pass and before the first merge, so no member has been touched.

    It is a PRMergeError subclass rather than a bare ValueError because the
    merge verb's CLI handler catches PRMergeError and renders it as a sentence.
    As a ValueError this one reached the operator as a traceback -- on the verb
    whose whole point is to be the safe way to merge a group.
    """

    def __init__(
        self,
        repo: str,
        pr_number: int,
        *,
        missing: list[str],
        completed: list[CompletedMerge],
    ) -> None:
        self.missing = list(missing)
        listed = ", ".join(self.missing)
        reason = (
            f"no explicit local verification target for {listed}: merging would record "
            "a completion this run never verified against a local DAG, so nothing "
            "merged. Every member of the group needs a declared workspace repo with a "
            "live clone, and the group's members are the repos its `prs` entries name."
        )
        super().__init__(repo, pr_number, reason, completed=completed)


class PRMergeGroupError(PRMergeError):
    """The group cannot be read as written, so nothing was attempted.

    Raised before any conversion of the group's numbers. Three sites on this path call
    `int(pr_number)` -- the target check, the pin pass and the merge loop -- and an
    unreadable number makes `int()` raise ValueError or TypeError, neither of which the
    merge verb's CLI catches. Driven through the entry point with a member carrying
    "abc", the operator saw NOTHING at all: the exception propagates out of `main()`,
    so it is not a sentence and not even a rendered traceback.

    `pr_number` is carried UNREAD into the sentence, so the refusal can show what was
    actually there rather than a conversion error about it.
    """

    def __init__(
        self,
        repo: str,
        pr_number: object,
        *,
        completed: list[CompletedMerge],
        problem: str = "which is not an integer",
    ) -> None:
        reason = (
            f"the group's entry for {repo!r} carries pr_number {pr_number!r}, {problem}, "
            "so the group cannot be read. Nothing was attempted -- the whole entry is "
            "proven before anything reads it."
        )
        super().__init__(repo, pr_number, reason, completed=completed)  # type: ignore[arg-type]


class PRMergeOutcomeUnknownError(PRMergeError):
    """The host acknowledged the command but no immutable receipt was available."""

    operation_acknowledged = True
    outcome_unknown = True

    def __init__(
        self,
        repo: str,
        pr_number: int,
        reason: str,
        *,
        completed: list[CompletedMerge],
    ) -> None:
        self.repo = repo
        self.pr_number = pr_number
        self.reason = reason
        self.completed = list(completed)
        already = ", ".join(item.receipt.observed.repo for item in self.completed)
        suffix = f"; earlier completed: {already}" if already else ""
        RuntimeError.__init__(
            self,
            f"merge outcome unknown for {repo}#{pr_number}: {reason}; "
            f"the command was acknowledged, so do not retry{suffix}",
        )


class PRMergePostconditionError(PRMergeError):
    """The merge is known to have happened but its evidence was not consumed."""

    operation_acknowledged = True
    outcome_unknown = False

    def __init__(
        self,
        receipt: MergeReceipt,
        reason: str,
        *,
        completed: list[CompletedMerge],
    ) -> None:
        observed = receipt.observed
        self.receipt = receipt
        self.repo = str(observed.repo)
        self.pr_number = int(observed.number)
        self.reason = reason
        self.completed = list(completed)
        already = ", ".join(item.receipt.observed.repo for item in self.completed)
        suffix = f"; earlier completed: {already}" if already else ""
        RuntimeError.__init__(
            self,
            f"merge postcondition failed for {self.repo}#{self.pr_number}: {reason}; "
            f"the host merge is acknowledged, so do not retry{suffix}",
        )


def _pr_groups_dir(workspace_root: Path) -> Path:
    return workspace_root / ".grip" / "pr_groups"


def review_pr_groups(workspace_root: Path, review_target: str) -> list[tuple[Path, dict]]:
    """Every stored group opened for `review_target`. Unreadable or id-less files are skipped:
    they are not a group this review can be resolved to."""
    root = _pr_groups_dir(workspace_root)
    found: list[tuple[Path, dict]] = []
    for path in sorted(root.glob("*.json")) if root.exists() else []:
        try:
            doc = json.loads(path.read_text())
        except (OSError, ValueError):
            continue
        if isinstance(doc, dict) and doc.get("review_target") == review_target and isinstance(doc.get("pr_group_id"), str):
            found.append((path, doc))
    return found


def adopt_review_pr_group(
    workspace_root: Path, review_target: str, adapter: PlatformAdapter, heads: Mapping[str, tuple[str, str]]
) -> tuple[Path, dict]:
    """Record a group for PRs this review did not open (opened with gh, say), so merge can land them.

    `heads` maps each member's repo slug to (remote, reviewed commit). A PR is adopted only when it is
    the ONE open PR whose head is that commit; none or several is a refusal naming the repo, never a
    guess. The merge still pins every member to the reviewed commit, so an adopted PR whose branch
    moves after this lands nothing.
    """
    require_adapter_capability(adapter, "pr_for_head")
    prs: list[dict] = []
    for repo, (remote, commit) in heads.items():
        found = adapter.pr_for_head(repo, commit)  # type: ignore[attr-defined]
        if len(found) != 1:
            raise AdapterError(
                f"{repo}: {len(found)} open PRs have head {commit[:12]}; "
                "open one with `gr2 pr create`, or close all but one"
            )
        prs.append({"repo": repo, "pr_number": found[0]["number"], "remote": remote, "adopted": True})
    group = {
        "pr_group_id": _generate_group_id(),
        "owner_unit": "review",
        "lane_name": review_target,
        "platform": getattr(adapter, "name", "github"),
        "prs": prs,
        "review_target": review_target,
    }
    return _save_group(workspace_root, group), group


def _generate_group_id() -> str:
    return "pg_" + os.urandom(4).hex()


def _load_group(workspace_root: Path, pr_group_id: str) -> dict:
    path = _pr_groups_dir(workspace_root) / f"{pr_group_id}.json"
    return json.loads(path.read_text())


def _save_group(workspace_root: Path, group: dict) -> Path:
    d = _pr_groups_dir(workspace_root)
    d.mkdir(parents=True, exist_ok=True)
    path = d / f"{group['pr_group_id']}.json"
    path.write_text(json.dumps(group, indent=2))
    return path


def _replace_group_record(workspace_root: Path, group: dict) -> Path:
    """Rewrite an existing record in one step (write beside it, then rename), so a reader never sees half of it."""
    path = _pr_groups_dir(workspace_root) / f"{group['pr_group_id']}.json"
    tmp = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    tmp.write_text(json.dumps(group, indent=2))
    os.replace(tmp, path)
    return path


class SiblingLinkError(RuntimeError):
    """One or more PRs in a set could not be linked to their siblings.

    The group is attached because it is already persisted by the time this is raised:
    the record carries per-repo ``sibling_edits`` status, so a caller can print the
    set it created AND fail. Anything less reports success for a set a reader cannot
    navigate.
    """

    def __init__(self, group: dict, unlinked: list[str]) -> None:
        self.group = group
        self.unlinked = list(unlinked)
        super().__init__(
            "unlinked PR(s) after the sibling pass: "
            + ", ".join(self.unlinked)
            + " (each named in sibling_edits with its failure)"
        )


def member_routing(adapter: PlatformAdapter, repo: str, member: Mapping[str, object]) -> dict[str, RemoteTarget]:
    """The keyword a v2 adapter's lifecycle call takes: the member's own RemoteTarget.

    A v1 adapter gets nothing, so it is called exactly as before. A v2 adapter cannot route a member
    from a repo string, so a stored member with neither a `target` nor a `remote` is refused by name,
    before any adapter call. The stored target is the one resolved at creation; when the group also
    keeps the raw `remote`, the adapter's reading of it now must still be that target.
    """
    if adapter_api_version(adapter) < 2:
        return {}
    stored = member.get("target")
    remote = member.get("remote")
    if stored is None and remote is None:
        raise AdapterError(
            f"group_lacks_routing_context: {repo} has no remote or target, so a v2 adapter cannot route "
            "it. next: re-create the group with gr2 pr create, which records each member's remote"
        )
    if stored is not None:
        target = RemoteTarget.from_dict(stored)
        if isinstance(remote, str) and remote and adapter.resolve_target(remote) != target:  # type: ignore[attr-defined]
            raise AdapterError(
                f"routing_target_changed: {repo}'s remote now resolves to a different target than the one "
                "this group was created with. next: re-create the group"
            )
        return {"target": target}
    return {"target": adapter.resolve_target(str(remote))}  # type: ignore[attr-defined]


def closed_members(adapter: PlatformAdapter, group: Mapping[str, object]) -> list[tuple[str, int]]:
    """Read each recorded PR's state on the host, once per member, and return the closed ones.
    A recorded number is only a claim about the host; a PR closed since it was recorded must
    not be merged by number, nor block a new group for the same review forever."""
    closed = []
    for member in group.get("prs", []):  # type: ignore[union-attr]
        repo, number = str(member["repo"]), int(member["pr_number"])
        status = adapter.pr_status(repo, number, **member_routing(adapter, repo, member))
        if str(status.state).upper() == "CLOSED":
            closed.append((repo, number))
    return closed


def find_replacements(
    adapter: PlatformAdapter,
    group: Mapping[str, object],
    closed: list[tuple[str, int]],
    reviewed_heads: Mapping[str, str],
) -> dict[str, dict[str, Any]]:
    """For each closed member, the ONE other open PR at its reviewed head and on its base (case 3(b) of the
    closed-PR design note). Reads only; returns {repo: {"old", "number", "url"}} or refuses naming the case.

    The base compared is the group's `base_branch`, or, for an adopted group that records none, the closed
    PR's own base as the host reports it. A host ask that fails is UNREADABLE, never "none open".
    """
    found: dict[str, dict[str, Any]] = {}
    recorded = {(str(m["repo"]), int(m["pr_number"])): m for m in group.get("prs", [])}  # type: ignore[union-attr]
    for repo, number in closed:
        sha = reviewed_heads.get(repo)
        if not sha:
            raise ReplacementRefusedError(repo, number, f"{repo}#{number} is closed and has no reviewed head to match a replacement by")
        try:
            listed = adapter.pr_for_head(repo, sha)  # type: ignore[attr-defined]
        except AdapterError as exc:
            raise ReplacementUnreadableError(
                repo, number, f"the open PRs at {repo}'s reviewed head {sha[:12]} could not be read ({exc}); nothing merged"
            ) from exc
        others = [p for p in listed if str(p.get("state", "")).lower() == "open" and p.get("number") != number]
        if not others:
            raise ReplacementRefusedError(
                repo, number,
                f"{repo}#{number} is closed, and no other PR is open at its reviewed head {sha[:12]}; "
                "--accept-replacement has nothing to take",
            )
        if len(others) > 1:
            names = ", ".join(f"#{p.get('number')}" for p in others)
            raise ReplacementRefusedError(
                repo, number,
                f"{repo}#{number} is closed, and {len(others)} PRs are open at its reviewed head ({names}); "
                "--accept-replacement takes exactly one",
            )
        new = others[0].get("number")
        if not isinstance(new, int) or isinstance(new, bool):
            raise ReplacementUnreadableError(repo, number, f"the host named no usable number for the open PR at {repo}'s reviewed head (got {new!r}); nothing merged")
        want = group.get("base_branch")
        if not want:
            try:
                member = recorded[(repo, number)]
                want = adapter.pr_status(repo, number, **member_routing(adapter, repo, member)).ref.base_branch
            except AdapterError as exc:
                raise ReplacementUnreadableError(repo, number, f"the base of {repo}#{number} could not be read ({exc}); nothing merged") from exc
        base = others[0].get("base")
        if not want or not base:
            missing = f"{repo}#{number}" if not want else f"#{new}"
            raise ReplacementUnreadableError(repo, number, f"the base of {missing} could not be read; nothing merged")
        if base != want:
            raise ReplacementRefusedError(
                repo, number,
                f"{repo}#{number} is closed, and #{new} is open at its reviewed head, but #{new} targets {base} "
                f"where {repo}#{number} targets {want}; nothing merged",
            )
        old_url = str(recorded[(repo, number)].get("url") or "")
        url = others[0].get("url") or (old_url[: -len(str(number))] + str(new) if old_url.endswith(f"/{number}") else None)
        found[repo] = {"old": number, "number": new, "url": url}
    return found


def _with_replacements(group: Mapping[str, object], replacements: Mapping[str, Mapping[str, Any]]) -> dict:
    """A copy of the group with each replaced member's number (and url, where the record keeps one) swapped.
    The record's shape is unchanged: no field is added."""
    copy = json.loads(json.dumps(group))
    for member in copy["prs"]:
        swap = replacements.get(str(member["repo"]))
        if swap and int(member["pr_number"]) == swap["old"]:
            member["pr_number"] = swap["number"]
            if "url" in member:
                member["url"] = swap["url"]
    return copy


def group_routing(adapter: PlatformAdapter, group: Mapping[str, object]) -> dict[str, dict[str, RemoteTarget]]:
    """Every member's routing, decided for the whole group before the first adapter call."""
    return {str(m["repo"]): member_routing(adapter, str(m["repo"]), m) for m in group["prs"]}  # type: ignore[index]


class PRSetVisibilityError(AdapterError):
    """The set is not declared all public or all private, so it is not opened as one group."""


def refuse_mixed_set(repos: list[str], visibility: Mapping[str, str], names: Mapping[str, str] | None = None,
                     push: str = "") -> None:
    """A set is opened when each repo is declared and all are of one kind, public or private. One repo alone is no set.
    ``names`` gives each repo the member name that --visibility takes; a refusal prints that one. --repo-path takes a
    member checkout of the workspace and no lane folder, so for a lane ``push`` is the command that pushes it."""
    if len(repos) < 2:
        return
    names = names or {}
    if silent := [names.get(repo, repo) for repo in repos if not visibility.get(repo)]:
        raise PRSetVisibilityError(
            f"visibility_mismatch: {', '.join(silent)} declares no visibility and reads public, so nothing was "
            "opened. Declare each one with --visibility NAME=public|private: "
            "on gr2 pr create for a lane, on gr2 review pin for a review")
    if private := [names.get(repo, repo) for repo in repos if visibility[repo] == "private"]:
        if len(private) < len(repos):
            raise PRSetVisibilityError(
                f"visibility_mismatch: {', '.join(private)} is private and the set holds a public repo, so nothing "
                "was opened. " + (
                    f"Push the branches and open each pull request at its host: {push}"
                    if push else
                    "Open each one by itself: gr2 pr create <workspace> --repo-path <checkout> --base <branch>, with the "
                    "member's checkout in the workspace; work in a lane is pushed with gr2 lane push and opened at its host"))


def create_pr_group(
    workspace_root: Path,
    owner_unit: str,
    lane_name: str,
    title: str,
    base_branch: str,
    head_branch: str,
    repos: list[str],
    adapter: PlatformAdapter,
    actor: str,
    *,
    body: str = "",
    draft: bool = True,
    review_target: str | None = None,
    remotes: Mapping[str, str] | None = None,
    visibility: Mapping[str, str] | None = None,
    names: Mapping[str, str] | None = None,
) -> dict:
    """Create linked PRs across repos and emit pr.created. ``visibility`` declares each repo public or private; a
    set of several that is not all of one kind is refused before the platform is called, by its ``names``. A group opened for a review
    records its `review_target` (gr:<sha>); that field, not a unit or lane, is how the pr
    verbs find it again."""
    if len(set(repos)) != len(repos):
        raise AdapterError("duplicate repo identity in PR group; use distinct member targets")
    require_adapter_capability(adapter, "create_pr")
    if len(repos) > 1:
        require_adapter_capability(adapter, "edit_pr_body")
    push = "" if review_target else shlex.join(["gr2", "lane", "push", str(workspace_root), owner_unit, lane_name])
    refuse_mixed_set(repos, visibility or {}, names, push)
    pr_group_id = _generate_group_id()
    prs: list[dict] = []

    v2 = adapter_api_version(adapter) >= 2
    targets: dict[str, RemoteTarget] = {}
    if v2:
        for repo in repos:
            remote = remotes.get(repo) if remotes is not None else None
            if remote is None:
                raise AdapterError(
                    f"group_lacks_routing_context: {repo} has no remote, so a v2 adapter cannot route it"
                )
            targets[repo] = adapter.resolve_target(remote)  # type: ignore[attr-defined]

    for repo in repos:
        remote = remotes.get(repo) if remotes is not None else None
        request = CreatePRRequest(
            repo=repo,
            title=title,
            body=body,
            head_branch=head_branch,
            base_branch=base_branch,
            draft=draft,
            remote=remote,
            target=targets.get(repo),
        )
        ref = adapter.create_pr(request)
        member = {"repo": repo, "pr_number": ref.number, "url": ref.url}
        if remote is not None:
            member["remote"] = remote
        if repo in targets:
            member["target"] = targets[repo].as_dict()
        prs.append(member)

    # THE SIBLING BLOCK. A reviewer who lands on one PR of a set has no way to reach
    # the others from it: measured on a4, both bodies read `gr2 PR group for
    # default/set-lane` and neither named the other. The links can only be added AFTER
    # every PR exists, because a number does not exist until its PR is created, so
    # this is a second pass over the set rather than part of the create call.
    #
    # Every failure is REPORTED and any failure is FATAL to the command: a half-linked
    # set that prints success is worse than no links, because the reader believes the
    # set is navigable.
    sibling_edits: dict[str, str] = {}
    unlinked: list[str] = []
    if len(prs) > 1:
        members = "\n".join(f"- {item['repo']}: {item['url']}" for item in prs)
        block = f"\n\n---\nPart of a set of {len(prs)} PRs for this slice:\n{members}\n"
        for item in prs:
            repo_name = str(item["repo"])
            number = item.get("pr_number")
            try:
                if number is None:
                    raise AdapterError(f"{repo_name} carries no PR number, so it cannot be linked")
                adapter.edit_pr_body(
                    repo_name, int(number), body + block,
                    **({"target": targets[repo_name]} if repo_name in targets else {}),
                )
            except Exception as exc:  # every failure must be reported, none swallowed
                sibling_edits[repo_name] = f"FAILED: {exc}"
                unlinked.append(f"{repo_name}#{number}")
            else:
                sibling_edits[repo_name] = "linked"

    group = {
        "pr_group_id": pr_group_id,
        "owner_unit": owner_unit,
        "lane_name": lane_name,
        "title": title,
        "base_branch": base_branch,
        "head_branch": head_branch,
        "platform": getattr(adapter, "name", "github"),
        "prs": prs,
        "status": {repo: "OPEN" for repo in repos},
        "sibling_edits": sibling_edits,
    }
    if review_target is not None:
        group["review_target"] = review_target
    path = _save_group(workspace_root, group)

    emit_after_outcome(
        event_type=EventType.PR_CREATED,
        workspace_root=workspace_root,
        actor=actor,
        owner_unit=owner_unit,
        payload={"pr_group_id": pr_group_id, "lane_name": lane_name, "repos": prs},
    )

    group["state_path"] = str(path)
    if unlinked:
        raise SiblingLinkError(group, unlinked)
    return group


class PRMergeEmptyGroupError(PRMergeError):
    """The group is READABLE and names no members, so there is nothing to merge.

    A record that EXISTS with no PRs is not an answer -- the decision `pr view`'s source
    already carries, and the merge verb did not. Without this the verb exits **0** having
    merged nothing, in the same document shape as a full success and with no `status`
    field to tell them apart, so a caller gating on the exit code records a merge that
    never happened. `status` is failure-only on this payload; the success shape sets none.

    Distinct from `PRMergeGroupError`: that one is for a group that CANNOT BE READ. This
    one reads perfectly and says there is no work in it, which is a different sentence to
    give the operator.
    """

    def __init__(self, group_id: object, *, completed: list[CompletedMerge]) -> None:
        reason = (
            f"the group {group_id!r} names no members, so there was nothing to merge. "
            "Refused rather than reported as a success: an empty merge and a completed "
            "one share the same payload shape, so the exit code alone cannot tell them "
            "apart and a caller would record work that never happened."
        )
        super().__init__(str(group_id), 0, reason, completed=completed)


def group_members(group: Mapping[str, object]) -> list[tuple[str, int]]:
    """Every member as `(repo, pr_number)`, proven before anything reads one.

    THE DOCUMENT, THEN THE ENTRY, NOT ONLY THE VALUE. `_load_group` is a bare `json.loads`
    with no schema validation, so a group file can be a list or a string at its top level,
    carry a `prs` that is not a list, or carry an entry that is not an object or that lacks
    a key -- and every read below assumes all four. Each shape is proven here, outermost
    first, before anything reads any of them.

    The CLI's pin parser runs `_parse_head_pins` BEFORE it calls this function, and used to
    read `item["repo"]` itself -- so the missing-`repo` shape left `main()` as a bare
    `KeyError`, printing nothing. It is tolerant now rather than refusing, and that is
    deliberate: this function's refusal is a `PRMergeError`, and the merge verb's
    `PRMergeError` handler prints the offending entry inside a JSON payload, which the pin
    parser's own `except ValueError` handler does not. Moving the refusal earlier would
    keep the sentence and silently drop the entry from the operator's view.

    A QUANTIFIER over the shape rather than an enumeration of the exceptions a conversion
    raises: `int()` accepts `True` and `7.9` in silence, so "unreadable" was narrower than
    "not an integer", and a list of exception types is short the moment a type is missed.
    """
    # THE DOCUMENT, NOT ONLY THE ENTRY. This is the first act of the function and it
    # assumed a Mapping -- `_load_group` is a bare `json.loads`, so a group file whose TOP
    # LEVEL is a list, a string, a number or null made `group.get` raise AttributeError
    # out of `main()` with nothing printed, which is the same failure this guard exists to
    # remove one level down. The quantifier has to start at the outermost shape or it is
    # only proving the part it happens to read first.
    if not isinstance(group, Mapping):
        raise PRMergeGroupError(
            "<the group file>",
            group,
            completed=[],
            problem="which is not a JSON object at its top level",
        )
    raw_prs = group.get("prs")
    if not isinstance(raw_prs, list):
        raise PRMergeGroupError(
            "<the group>", raw_prs, completed=[], problem="which is not a list of members"
        )
    members: list[tuple[str, int]] = []
    for entry in raw_prs:
        if not isinstance(entry, dict):
            raise PRMergeGroupError(
                "<an entry>", entry, completed=[], problem="which is not an object"
            )
        repo = entry.get("repo")
        number = entry.get("pr_number")
        if not isinstance(repo, str) or not repo:
            raise PRMergeGroupError(
                repr(repo), number, completed=[], problem="which is not a usable repo name"
            )
        if not isinstance(number, int) or isinstance(number, bool):
            raise PRMergeGroupError(repo, number, completed=[])
        members.append((repo, number))
    return members


def merge_pr_group(
    workspace_root: Path,
    pr_group_id: str,
    adapter: PlatformAdapter,
    actor: str,
    *,
    method: MergeMethod,
    verification_targets: Mapping[str, MergeVerificationTarget],
    report: Callable[[str], Any],
    expected_heads: Mapping[str, str] | None = None,
    accept_replacement: bool = False,
) -> dict:
    """Merge all PRs, consuming host evidence before recording completion.

    `accept_replacement`: a closed member is replaced by the ONE other open PR at its pinned head and on its
    base (`find_replacements`). The swap is made in memory, the pin pass reads the replacement's host head,
    and the record is rewritten only when the merge goes ahead, so every refusal leaves it as it was.

    `expected_heads` pins a member's reviewed head COMMIT by repo. Every pinned
    member is checked before the first merge, so a group whose bytes moved under
    the reads lands nothing at all rather than every member whose head happened
    to still match. Every member must be pinned: `expected_heads=None` or `{}` refuses
    the whole group with `PRUnpinnedError` (exit 4), since there is no unpinned mode.
    """
    group = _load_group(workspace_root, pr_group_id)
    merged: list[CompletedMerge] = []
    targets = dict(verification_targets)
    pins = dict(expected_heads or {})

    # Members are proven ONCE, before any of the sites below that used to convert a
    # number, so a malformed group is refused here and nowhere else.
    members = group_members(group)
    if not members:
        # NOTHING TO MERGE IS NOT A SUCCESS. Refused before any pin, target or host call,
        # so `completed` is empty by construction. The alternative is what this verb did
        # until now: exit 0 with an empty payload in the same shape as a completed merge,
        # and no `status` field on either, so a caller gating on the exit code records
        # work that never happened.
        raise PRMergeEmptyGroupError(pr_group_id, completed=[])
    member_repos = [repo for repo, _ in members]
    unknown_pins = sorted(set(pins) - set(member_repos))
    if unknown_pins:
        # A pin that matches no member is a typo that leaves the real member
        # unpinned while reading as protection. Refuse rather than ignore.
        raise ValueError(
            "expected_heads names repo(s) not in this PR group: "
            + ", ".join(unknown_pins)
            + " (group carries: "
            + ", ".join(member_repos)
            + ")"
        )
    # The numbers come from the validated pairs, so no site on this path converts one
    # again: `int()` accepts `True` and `7.9` in silence, and the three reads that used
    # to convert here, in the pin pass and in the merge loop were three chances to
    # accept a number nobody wrote.
    missing_targets = [(repo, number) for repo, number in members if repo not in targets]
    if missing_targets:
        # A PRMergeError subclass, NOT a ValueError: the merge verb's CLI catches
        # PRMergeError and prints a sentence, so a bare ValueError raised here
        # reached the operator as a traceback. Nothing has merged at this point.
        raise PRMergeTargetError(
            missing_targets[0][0],
            missing_targets[0][1],
            missing=[repo for repo, _ in missing_targets],
            completed=[],
        )

    # EVERY member is pinned, or nothing merges. Refused after the missing-target
    # check (the more basic error) and before any host read, so a library caller
    # cannot merge unpinned either.
    # A repo the group lists twice is named once, with its first number.
    first_number: dict[str, int] = {}
    for repo, number in members:
        first_number.setdefault(repo, number)
    unpinned = [(repo, number) for repo, number in first_number.items() if repo not in pins]
    if unpinned:
        raise PRUnpinnedError(unpinned[0][0], unpinned[0][1], unpinned=unpinned)

    # THE PIN PASS. It runs over every member BEFORE the first merge, because a
    # per-call check refuses only the member the adapter has reached -- an
    # earlier member merges first, and half of a group that nobody read lands.
    require_adapter_capability(adapter, "merge_pr")
    routing = group_routing(adapter, group)
    # A closed member is refused after the refusals above and before the pin reads.
    closed = closed_members(adapter, group)
    replacements: dict[str, dict[str, Any]] = {}
    if closed:
        if not accept_replacement:
            raise ClosedMembersError(closed)
        replacements = find_replacements(adapter, group, closed, pins)
        group = _with_replacements(group, replacements)
    # Read EVERY pinned member before refusing, so the refusal names the whole
    # group, not just the first member that differs.
    members: list[dict[str, Any]] = []
    for pr_info in group["prs"]:
        repo = str(pr_info["repo"])
        expected = pins.get(repo)
        if expected is None:
            continue
        number = int(pr_info["pr_number"])
        row: dict[str, Any] = {"repo": repo, "number": number, "pin": expected}
        try:
            # The host's CURRENT head, through ls-remote, so no local fetch can
            # lie about it.
            actual = host_pr_head_oid(targets[repo].repo_root, number, remote=targets[repo].remote)
        except ReviewError as exc:
            # Unreadable is UNKNOWN, never moved.
            row.update(host_head=None, state="UNREADABLE", error=str(exc))
        else:
            if not _is_full_sha(actual):
                # No usable head is UNKNOWN too, never moved.
                row.update(
                    host_head=None,
                    state="UNREADABLE",
                    error=f"the host returned no head for PR #{number} (got {actual!r})",
                )
            else:
                row.update(host_head=actual, state="same" if actual == expected else "MOVED")
        members.append(row)

    # Unreadable wins over moved: an unknown head is the stronger refusal.
    # Either way nothing is recorded, because nothing happened.
    unreadable = [row for row in members if row["state"] == "UNREADABLE"]
    if unreadable:
        first = unreadable[0]
        raise PRHeadUnreadableError(
            first["repo"], first["number"], first["error"], members=members
        )
    moved = [row for row in members if row["state"] == "MOVED"]
    if moved:
        first = moved[0]
        raise PRHeadPinError(
            first["repo"],
            first["number"],
            expected=first["pin"],
            actual=first["host_head"],
            completed=[],
            members=members,
        )

    if replacements:
        # Every refusal is behind us: the merge goes ahead, so the record now names what it lands.
        _replace_group_record(workspace_root, group)
        for repo, swap in replacements.items():
            report(f"replaced #{swap['old']} with #{swap['number']} ({repo})")

    for pr_info in group["prs"]:
        repo = str(pr_info["repo"])
        number = int(pr_info["pr_number"])
        try:
            receipt = adapter.merge_pr(
                repo, number, method=method, expected_head=pins.get(repo), **routing[repo]
            )
        except MergeEvidenceError as exc:
            _record_merge_failure(
                workspace_root=workspace_root,
                group=group,
                actor=actor,
                repo=repo,
                number=number,
                reason=str(exc),
                completed=merged,
                operation_acknowledged=True,
            )
            raise PRMergeOutcomeUnknownError(
                repo,
                number,
                str(exc),
                completed=merged,
            ) from exc
        except AdapterError as exc:
            _record_merge_failure(
                workspace_root=workspace_root,
                group=group,
                actor=actor,
                repo=repo,
                number=number,
                reason=str(exc),
                completed=merged,
                operation_acknowledged=False,
            )
            raise PRMergeError(repo, number, str(exc), completed=merged) from exc

        target = targets[repo]
        try:
            completed = consume_merge_receipt(
                repo_root=target.repo_root,
                receipt=receipt,
                remote=target.remote,
                report=report,
            )
        except Exception as exc:  # noqa: BLE001 - host operation already happened
            reason = f"could not consume merge evidence: {exc}"
            _record_merge_failure(
                workspace_root=workspace_root,
                group=group,
                actor=actor,
                repo=repo,
                number=number,
                reason=reason,
                completed=merged,
                operation_acknowledged=True,
            )
            raise PRMergePostconditionError(
                receipt,
                reason,
                completed=merged,
            ) from exc
        merged.append(completed)

    records = _completed_records(merged)

    group["completed"] = records
    group["group_state"] = "merged"
    _save_group(workspace_root, group)

    emit_after_outcome(
        event_type=EventType.PR_MERGED,
        workspace_root=workspace_root,
        actor=actor,
        owner_unit=group.get("owner_unit", actor),
        payload={"pr_group_id": pr_group_id, "repos": records},
    )

    return group


def _record_merge_failure(
    *,
    workspace_root: Path,
    group: dict[str, object],
    actor: str,
    repo: str,
    number: int,
    reason: str,
    completed: list[CompletedMerge],
    operation_acknowledged: bool,
) -> None:
    """Best-effort durable layer; never replaces the in-process error."""

    try:
        emit(
            event_type=EventType.PR_MERGE_FAILED,
            workspace_root=workspace_root,
            actor=actor,
            owner_unit=str(group.get("owner_unit", actor)),
            payload={
                "pr_group_id": group["pr_group_id"],
                "repo": repo,
                "pr_number": number,
                "reason": reason,
                "completed": _completed_records(completed),
                "operation_acknowledged": operation_acknowledged,
            },
        )
    except Exception as emit_exc:  # noqa: BLE001 - event logging is best effort
        print(
            f"gr2: could not record partial merge ({emit_exc}); "
            "the completed list remains on the raised error",
            file=sys.stderr,
        )


def _completed_records(completed: list[CompletedMerge]) -> list[dict[str, object]]:
    """Flatten earned evidence only at a JSON serialization boundary."""

    return [item.as_dict() for item in completed]


def check_pr_group_status(
    workspace_root: Path,
    pr_group_id: str,
    adapter: PlatformAdapter,
    actor: str,
) -> dict:
    """Poll PR status/checks for all repos in a group. Emit change events."""
    group = _load_group(workspace_root, pr_group_id)
    cached_status = group.get("status", {})
    routing = group_routing(adapter, group)

    for pr_info in group["prs"]:
        repo = pr_info["repo"]
        number = pr_info["pr_number"]
        status = adapter.pr_status(repo, number, **routing[str(repo)])
        old_state = cached_status.get(repo, "OPEN")

        if status.state != old_state:
            emit(
                event_type=EventType.PR_STATUS_CHANGED,
                workspace_root=workspace_root,
                actor=actor,
                owner_unit=group.get("owner_unit", actor),
                payload={
                    "pr_group_id": pr_group_id,
                    "repo": repo,
                    "pr_number": number,
                    "old_status": old_state,
                    "new_status": status.state,
                },
            )
            cached_status[repo] = status.state

        if status.checks:
            completed = [c for c in status.checks if c.status == "COMPLETED"]
            if completed and len(completed) == len(status.checks):
                failed = [c.name for c in completed if c.conclusion != "SUCCESS"]
                if failed:
                    emit(
                        event_type=EventType.PR_CHECKS_FAILED,
                        workspace_root=workspace_root,
                        actor=actor,
                        owner_unit=group.get("owner_unit", actor),
                        payload={
                            "pr_group_id": pr_group_id,
                            "repo": repo,
                            "pr_number": number,
                            "failed_checks": failed,
                        },
                    )
                else:
                    emit(
                        event_type=EventType.PR_CHECKS_PASSED,
                        workspace_root=workspace_root,
                        actor=actor,
                        owner_unit=group.get("owner_unit", actor),
                        payload={
                            "pr_group_id": pr_group_id,
                            "repo": repo,
                            "pr_number": number,
                            "passed_checks": [c.name for c in completed],
                        },
                    )

    group["status"] = cached_status
    _save_group(workspace_root, group)
    return group


def record_pr_review(
    workspace_root: Path,
    pr_group_id: str,
    repo: str,
    pr_number: int,
    reviewer: str,
    state: str,
    actor: str,
) -> None:
    """Record an externally-submitted PR review and emit pr.review_submitted."""
    emit(
        event_type=EventType.PR_REVIEW_SUBMITTED,
        workspace_root=workspace_root,
        actor=actor,
        owner_unit=actor,
        payload={
            "pr_group_id": pr_group_id,
            "repo": repo,
            "pr_number": pr_number,
            "reviewer": reviewer,
            "state": state,
        },
    )
