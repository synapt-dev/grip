"""Native commit creation for the Python gr2 CLI.

Single-repository by default; lane-aware across a materialized lane's repos
when a workspace + owner unit are supplied (impedance B).
"""

from __future__ import annotations

import contextlib
import io
import sys
from dataclasses import dataclass, field
from pathlib import Path

from gr2.prototypes import lane_workspace_prototype as lane_proto

from .defaults import Unresolved
from .gitops import GitMissingError, git
from .review_records import lane_paths_for_repo, read_review_records_for_guard, review_record_pointer_path
from .spec_apply import MaterializationPlanError, unit_member_path, unit_root


class CommitError(Exception):
    pass


class NothingToCommitError(CommitError):
    pass


@dataclass(frozen=True)
class CommitReceipt:
    commit_sha: str
    message: str
    amended: bool


def _head_sha(repo: Path, *, required: bool) -> str | None:
    try:
        result = git(repo, "rev-parse", "--verify", "HEAD")
    except OSError as exc:
        raise CommitError(f"failed to resolve HEAD in {repo}: {exc}") from exc
    sha = result.stdout.strip() if result.returncode == 0 else ""
    if required and not sha:
        raise CommitError("git commit succeeded but the resulting HEAD could not be verified")
    return sha or None


def _staged_changes_exist(repo: Path) -> bool:
    try:
        probe = git(repo, "diff", "--cached", "--quiet", "--exit-code")
    except OSError as exc:
        raise CommitError(f"failed to inspect the staged index in {repo}: {exc}") from exc
    if probe.returncode == 0:
        return False
    if probe.returncode == 1:
        return True
    detail = (probe.stderr or probe.stdout).strip()
    raise CommitError(detail or f"staged-index probe failed with exit {probe.returncode}")


def _refuse_review_ephemeral_repo(repo: Path) -> None:
    """A review-ephemeral lane repo carries a review record naming its kind. Refuse
    a commit into it directly (the reviewer's cwd is inside the review lane), so a
    review lane never becomes a work lane through the single-repo path."""
    try:
        paths = lane_paths_for_repo(repo)
        records = read_review_records_for_guard(paths) if paths else ()
    except Exception as exc:
        raise CommitError(f"cannot safely resolve review receipt for {repo}: {exc}") from exc
    if review_record_pointer_path(repo).is_file() and not records:
        raise CommitError(f"{repo} has a review pointer but no readable receipt; refusing commit")
    if any(record.get("lane_kind") == "review-ephemeral" for record in records):
        raise CommitError(
            f"{repo} is a review-ephemeral review lane (read-only, disposable): it "
            "cannot be committed to. A review lane never becomes a work lane."
        )


def create_commit(repo: Path, message: str, *, amend: bool = False) -> CommitReceipt:
    """Create a commit and return the immutable commit ID observed afterward.

    A normal commit first asks the index whether a staged diff exists. It never
    classifies "nothing to commit" by localized or version-dependent prose.
    Amend is allowed without a new staged diff because changing only the prior
    commit message is a valid amend operation.
    """
    if not message:
        raise CommitError("commit message must not be empty")
    _refuse_review_ephemeral_repo(repo)
    if not amend and not _staged_changes_exist(repo):
        raise NothingToCommitError("no staged changes to commit")

    head_before = _head_sha(repo, required=False)

    args = ["commit"]
    if amend:
        args.append("--amend")
    args.extend(["-m", message])
    try:
        committed = git(repo, *args)
    except OSError as exc:
        raise CommitError(f"failed to launch git commit in {repo}: {exc}") from exc
    if committed.returncode != 0:
        detail = (committed.stderr or committed.stdout).strip()
        raise CommitError(detail or f"git commit failed with exit {committed.returncode}")

    commit_sha = _head_sha(repo, required=True)
    assert commit_sha is not None
    if commit_sha == head_before:
        raise CommitError(
            f"git commit returned success but HEAD did not advance from {head_before}"
        )
    return CommitReceipt(commit_sha=commit_sha, message=message, amended=amend)


# --- lane-aware commit (impedance B) --------------------------------------


@dataclass(frozen=True)
class LaneRepoCommit:
    repo: str
    status: str  # "committed" | "skipped_empty" | "failed"
    commit_sha: str | None = None
    error: str | None = None


@dataclass(frozen=True)
class LaneCommitReport:
    owner_unit: str
    lane_name: str
    lane_kind: str
    results: list[LaneRepoCommit] = field(default_factory=list)
    # Set only for an all-skipped commit: where the verb looked (the lane's
    # repos directory, or the bound worktree), and any OTHER copies of the
    # skipped repos that hold staged changes (repo → ordered list of paths).
    lane_repo_dir: str | None = None
    staged_elsewhere: dict[str, list[str]] = field(default_factory=dict)

    @property
    def any_committed(self) -> bool:
        return any(r.status == "committed" for r in self.results)

    @property
    def any_failed(self) -> bool:
        return any(r.status == "failed" for r in self.results)

    @property
    def all_skipped(self) -> bool:
        """Every repo in scope was skipped (empty index) — nothing committed
        and nothing failed. A lane commit that commits nothing must not read
        as success: the work is somewhere else (a first-time user's lane-commit
        finding: work staged in the unit home was silently never committed)."""
        return bool(self.results) and not self.any_committed and not self.any_failed


def _lane_repo_targets(
    workspace_root: Path, owner_unit: str, lane_name: str, doc: dict
) -> list[tuple[str, Path]]:
    """(repo_key, repo_root) for each repo the lane commit should touch.

    A bound lane is single-repo: its one repo lives in the author's bound
    worktree, not under the lane state tree. A materialized lane commits each
    of its checkouts at the owning lane resolver's declared paths.
    """
    kind = doc.get("lane_kind", "materialized")
    repos = list(doc.get("repos", []))
    if kind == "bound":
        worktree = doc.get("bound_worktree")
        if not worktree:
            raise CommitError(
                f"bound lane {owner_unit}/{lane_name} records no bound_worktree"
            )
        key = repos[0] if repos else "bound"
        try:
            root = lane_proto.lane_checkout_root(workspace_root, owner_unit, lane_name)
        except SystemExit as exc:
            raise CommitError(str(exc)) from None
        return [(key, root)]
    return [(repo, lane_proto.lane_repo_root(workspace_root, owner_unit, lane_name, repo)) for repo in repos]


class LaneAmbiguous(Unresolved):
    """Several units have a lane entered, so which lane's clones a review reads cannot be chosen; refusal `lane_ambiguous`."""

    refusal = "lane_ambiguous"


def entered_member_roots(workspace_root: Path) -> dict[str, Path]:
    """{repo_key: checkout} for the lane that is entered, so the review verbs read the same clones commit wrote.

    With no unit in a lane this is empty and every caller reads the shared checkout, as before. With exactly one
    unit in a lane it maps that lane's repos (the same targets `commit` uses). With several it raises LaneAmbiguous:
    which lane a review means cannot be guessed, and a wrong guess reads the wrong clone without a word.
    """
    workspace_root = Path(workspace_root).resolve()
    state = lane_proto.current_lane_file(workspace_root, "_").parent
    entered: list[tuple[str, str]] = []
    for path in sorted(state.glob("*.json")) if state.is_dir() else []:
        try:
            lane_name = lane_proto.require_current_lane(workspace_root, path.stem)["lane_name"]
        except SystemExit:
            continue
        entered.append((path.stem, lane_name))
    if not entered:
        return {}
    if len(entered) > 1:
        names = ", ".join(f"{unit}/{lane}" for unit, lane in entered)
        raise LaneAmbiguous(
            f"several units have a lane entered ({names}); a review reads one lane's clones. "
            "Run `gr2 lane exit <workspace> <unit>` for every unit but the one under review, then run this again."
        )
    unit, lane_name = entered[0]
    doc = lane_proto.load_lane_doc(workspace_root, unit, lane_name)
    print(f"gr2: reading lane {unit}/{lane_name} (entered)", file=sys.stderr)
    return dict(_lane_repo_targets(workspace_root, unit, lane_name, doc))


def _asked_quietly(ask, *args) -> dict:
    """What `ask` answers, or {} when it refuses, and then without its line. The lane commit asks for the spec only to
    say where else work is staged; it has already run, so a line that ends "nothing was done" would be false here."""
    with contextlib.redirect_stderr(io.StringIO()):
        try:
            return ask(*args)
        except SystemExit:
            return {}


@lane_proto.lane_read_scope()
def commit_lane(
    workspace_root: Path,
    owner_unit: str,
    message: str,
    *,
    lane_name: str | None = None,
    amend: bool = False,
) -> LaneCommitReport:
    """Commit each repo of a lane under one message.

    Repos with an empty staged index are skipped and reported (never an empty
    commit). A repo whose commit fails is recorded as failed and does NOT roll
    back the repos already committed; the report names it so the caller can act.
    Bound lanes stay single-repo (the bound worktree).
    """
    if not message:
        raise CommitError("commit message must not be empty")
    workspace_root = Path(workspace_root).resolve()
    if lane_name is None:
        lane_name = lane_proto.require_current_lane(workspace_root, owner_unit)["lane_name"]
    doc = lane_proto.load_lane_doc(workspace_root, owner_unit, lane_name)
    kind = doc.get("lane_kind", "materialized")
    if kind == "review-ephemeral":
        raise CommitError(
            f"lane {owner_unit}/{lane_name} is a review-ephemeral lane (read-only, "
            "disposable): it cannot be committed to. A review lane never becomes a "
            "work lane; exit the review and open a work lane to make changes."
        )

    results: list[LaneRepoCommit] = []
    for repo_key, repo_root in _lane_repo_targets(workspace_root, owner_unit, lane_name, doc):
        try:
            if not amend and not _staged_changes_exist(repo_root):
                results.append(LaneRepoCommit(repo_key, "skipped_empty"))
                continue
            receipt = create_commit(repo_root, message, amend=amend)
            results.append(LaneRepoCommit(repo_key, "committed", commit_sha=receipt.commit_sha))
        except CommitError as exc:
            results.append(LaneRepoCommit(repo_key, "failed", error=str(exc)))

    lane_repo_dir: str | None = None
    staged_elsewhere: dict[str, str] = {}
    all_skipped = (
        bool(results)
        and not any(r.status == "committed" for r in results)
        and not any(r.status == "failed" for r in results)
    )
    if all_skipped:
        if kind == "bound":
            targets = _lane_repo_targets(workspace_root, owner_unit, lane_name, doc)
            lane_repo_dir = str(targets[0][1]) if targets else None
        else:
            root = lane_proto.lane_checkout_root(workspace_root, owner_unit, lane_name)
            lane_repo_dir = str(root if lane_proto.native_lane_members(workspace_root, doc) is not None else root / "repos")
        # A first-time user's layout: work can be staged in the unit-home
        # copy (wherever the spec places that unit) or the workspace-root copy (the
        # spec repo path), neither of which is the lane's own clone. If a
        # skipped repo has staged changes somewhere the verb did not commit,
        # the one sentence says where (cheaply: the same index probe as the
        # skip check).
        lane_targets = dict(
            _lane_repo_targets(workspace_root, owner_unit, lane_name, doc)
        )
        unit = _asked_quietly(lane_proto.find_unit_spec, workspace_root, owner_unit)
        # Was `Path(str(unit.get("path","")))`, joined to the root only `if not
        # unit_home.is_absolute()` — which ACCEPTED an absolute unit path and
        # used it as given. The same three-form grammar as everywhere else now
        # applies: one resolver, so this site cannot disagree with the others.
        # TWO different absences, and they must not be conflated. `unit == {}`
        # means NO unit spec was found, and keeps the previous meaning (the root
        # itself). A unit spec that IS found but carries no usable `path` is an
        # INVALID spec — `validate_spec` reports `missing_unit_path` as an error —
        # so it is refused with the same sentence the read paths give rather than
        # silently resolving to the root. Before this, the SAME dict meant the
        # root here and a refusal in `unit_member_path`; "one resolver, so no site
        # can disagree" has to hold on this input too.
        if unit:
            try:
                unit_home = unit_root(workspace_root, unit)
            except MaterializationPlanError as exc:
                raise SystemExit(f"the workspace spec is refused: {exc}") from None
        else:
            unit_home = workspace_root
        spec = _asked_quietly(lane_proto.load_workspace_spec, workspace_root)
        spec_repo_paths = {
            str(repo.get("name")): Path(str(repo.get("path", "")))
            for repo in spec.get("repos", [])
        }
        for row in results:
            candidates: list[Path] = []
            # The member's SPEC PATH inside the unit home (section 6c item 3),
            # through the one resolver. Was `unit_home / row.repo`, which is the
            # NAME: on a gr1 desk it names a member that is not there and misses
            # the one that is, so the "staged somewhere the verb did not commit"
            # sentence could not see the agent's own checkout.
            if unit and spec:
                try:
                    home_repo = unit_member_path(workspace_root, spec, unit, row.repo)
                except SystemExit:
                    home_repo = unit_home / row.repo
            else:
                home_repo = unit_home / row.repo
            if home_repo != lane_targets.get(row.repo) and home_repo.is_dir():
                candidates.append(home_repo)
            root_repo = spec_repo_paths.get(row.repo)
            if root_repo is not None:
                if not root_repo.is_absolute():
                    root_repo = workspace_root / root_repo
                if (
                    root_repo != lane_targets.get(row.repo)
                    and root_repo != home_repo
                    and root_repo.is_dir()
                ):
                    candidates.append(root_repo)
            with_staged: list[str] = []
            for cand in candidates:
                try:
                    if _staged_changes_exist(cand):
                        with_staged.append(str(cand))
                except (CommitError, GitMissingError):
                    pass  # an unprobeable copy is not a finding
            if with_staged:
                staged_elsewhere[row.repo] = with_staged

    return LaneCommitReport(
        owner_unit=owner_unit,
        lane_name=lane_name,
        lane_kind=kind,
        results=results,
        lane_repo_dir=lane_repo_dir,
        staged_elsewhere=staged_elsewhere,
    )
