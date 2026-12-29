from __future__ import annotations

import contextlib
import contextvars
import functools
import io
import json
import os
import re
import shlex
import signal
import subprocess
import sys
import tomllib
import urllib.parse
from pathlib import Path
from types import SimpleNamespace
from typing import Annotated, List, Mapping, NoReturn, Optional

import typer
try:
    from typer._click.core import ParameterSource
    from typer._click.exceptions import UsageError
except ImportError:  # Older Typer uses the separately installed Click.
    from click.core import ParameterSource
    from click.exceptions import UsageError
from gr2.prototypes import lane_workspace_prototype as lane_proto
from gr2.prototypes import repo_maintenance_prototype as repo_proto

from . import add as add_ops
from .version import version_line
from ..typer_settings import group_settings
from .keys import member_path_key
from . import branch as branch_ops
from . import change as change_ops
from . import commit as commit_ops
from .workspace_root import _is_workspace_root, _resolve_workspace_root  # noqa: F401  (re-exported)
from . import execops, failures, grip, migration, next_steps, review_diff, spec_apply, syncops
from . import surface
from . import gitinclude
from . import gitops
from . import check_records, set_check
from . import defaults
from . import merge_gate, merge_receipts
from . import names as name_rules
from . import pr as pr_ops
from .platform import AdapterError
from .open_gr_review import OpenGrReviewError
from . import prune as prune_ops
from . import target as target_ops
from . import project_review
from . import push as push_ops
from . import read_review
from .review_stamp import review_approve
from .clone_exec import rmtree_or_refuse
from .events import EventEmitError, EventType, emit, emit_after_outcome
from .layout import GRIP_DIR, grip_dir
from .root_option import ROOT_COMMIT_SUBJECT, ROOT_OPTION, ContextCommand, ReviewTargetCommand, ReviewHeadCommand, ReviewHeadTrailingCommand, ReviewOpenCommand, ReviewSubjectCommand, ReviewReaderSubjectCommand, RootOptionCommand, RootOptionalCommand
from .gitops import (
    branch_exists,
    checkout_branch,
    ensure_lane_checkout,
    fetch_ref,
    git,
    is_bare_git_repo,
    is_git_repo,
    is_git_repository,
    refresh_existing_branch,
    remote_origin_url,
    repo_dirty,
    stash_if_dirty,
)
from .grip_cli import config_cli_app, grip_app
from .consent import (
    consent_state,
    describe_member,
    hooks_sha,
    load_consent,
    member_key as consent_member_key,
    remove_consent,
    trust_refusal_rows,
    write_consent,
)
from .hooks import (
    HookContext,
    HookRuntimeError,
    apply_file_projections,
    load_repo_hooks,
    run_lifecycle_stage,
    run_materialize_hook_block,
    HookResult,
)
from .merge_verification import MergeVerificationTarget
from . import platform as platform_ops
from .platform import PRRef

class _FirstStepsGroup(typer.core.TyperGroup):
    """The root group: `workspace` and `exec` head the command list, since a new workspace starts there."""

    FIRST = ("workspace", "exec")

    def list_commands(self, ctx):
        names = super().list_commands(ctx)
        return [n for n in self.FIRST if n in names] + [n for n in names if n not in self.FIRST]


app = typer.Typer(
    cls=_FirstStepsGroup,
    help=(
        "The workspace layer for multi-repo work: a workspace over your repos, "
        "isolated lanes to work in, and one grouped review per slice.\n\n"
        "To land a reviewed change: gr2 review pin, publish, stamp, gr2 check, then gr2 review merge; "
        "the steps are in gr2 review --help.\n\n"
        "Plumbing commands (for scripts, CI and other gr2 verbs) are hidden here; gr2 help -a lists them."
    ),
    **group_settings(),
)


def _version_callback(value: bool) -> None:
    """`gr2 --version`: print which code is running, and exit.

    The line is built in `version.py`, which answers the question a reader actually has.
    The version number alone does not: it is install-time metadata, so a checkout that is
    months stale reports the number its virtualenv was built with."""
    if value:
        typer.echo(version_line())
        raise typer.Exit()


@app.callback()
def _root(
    version: bool = typer.Option(
        False,
        "--version",
        callback=_version_callback,
        is_eager=True,
        help="Show the gr2 version and exit.",
    ),
) -> None:
    """gr2 workspace CLI."""


# `gr2 help <topic>` prints a page bundled with the package. A topic is never a command name
# (tests/test_agent_guide.py), so `gr2 help <command>` keeps its meaning.
HELP_TOPICS = {"agent": "AGENT_GUIDE.md"}


def _print_help_topic(topic: str) -> None:
    # Beside the package's __init__, where package-data puts it in a wheel.
    try:
        text = (Path(__file__).resolve().parents[1] / HELP_TOPICS[topic]).read_text(encoding="utf-8")
    except OSError as exc:
        typer.echo(f"gr2 help {next_steps._shown(topic)}: the bundled {HELP_TOPICS[topic]} is missing ({exc}); reinstall gr2", err=True)
        _exit(1)
        return
    # Raw, never through the Rich console: Rich eats square brackets and the guide has them.
    sys.stdout.write(text)
    sys.stdout.flush()


@app.command("help", hidden=True)
def help_command(
    ctx: typer.Context,
    path: Optional[List[str]] = typer.Argument(
        None, help="A command path such as `review merge`: print that command's own --help."
    ),
    all_commands: bool = typer.Option(
        False, "-a", "--all", help="Also list the plumbing commands hidden from gr2 --help."
    ),
) -> None:
    """Show gr2's help; with a path, that command's own --help (git's `git help <command>`);
    with -a, also every plumbing command, each of which runs by its full path."""
    root = ctx.find_root()
    if path and len(path) == 1 and path[0] in HELP_TOPICS and not all_commands:
        _print_help_topic(path[0])
        return
    if path:
        if all_commands:
            raise UsageError(
                "-a lists every plumbing path and takes no path; run gr2 help -a alone", ctx
            )
        command = root.command
        for depth, word in enumerate(path):
            command = getattr(command, "commands", {}).get(word)
            if command is None:
                # Escaped, so a path the user typed cannot colour the terminal (click's own refusal does not either).
                asked, missing = (next_steps._escaped(" ".join(p)) for p in (path, path[: depth + 1]))
                raise UsageError(
                    f"no gr2 command '{asked}' ('{missing}' is not one); gr2 --help lists the "
                    "everyday commands and gr2 help -a adds the plumbing",
                    ctx,
                )
        # The same parse `gr2 <path> --help` runs, so the two print the same thing.
        code = root.command.main(
            args=[*path, "--help"], prog_name=root.info_name, standalone_mode=False
        )
        _exit(code or 0)
        return
    typer.echo(root.get_help())
    if all_commands:
        typer.echo("\nPlumbing (hidden from gr2 --help; each runs by its full path):")
        for path, text in surface.plumbing(root.command):
            typer.echo(f"  gr2 {path:<34} {text}")


repo_app = typer.Typer(help="Repo maintenance and inspection", **group_settings())
lane_app = typer.Typer(help="Lane creation and navigation", **group_settings())
lease_app = typer.Typer(help="Lane lease operations", **group_settings())
review_app = typer.Typer(help="Review and reviewer requirement operations.\n\n" + next_steps.REVIEW_ORDER, **group_settings())
check_app = typer.Typer(help="Run and read exact-head checks on a Git remote", **group_settings())
pr_app = typer.Typer(help="Cross-repo PR orchestration", **group_settings())
workspace_app = typer.Typer(help="Start here: set up a workspace over your repos (init, materialize, status)", **group_settings())
spec_app = typer.Typer(help="Declarative workspace spec operations", **group_settings())
exec_app = typer.Typer(help="Run one command in every repo of a lane", **group_settings())
sync_app = typer.Typer(help="Workspace-wide sync inspection and execution", **group_settings())
target_app = typer.Typer(help="Stored PR target (settings.target) that prune and future verbs default to", **group_settings())

app.add_typer(repo_app, name="repo", hidden=True)
app.add_typer(lane_app, name="lane")
lane_app.add_typer(lease_app, name="lease", hidden=True)
app.add_typer(review_app, name="review")
app.add_typer(check_app, name="check")
app.add_typer(pr_app, name="pr")
app.add_typer(workspace_app, name="workspace")
app.add_typer(spec_app, name="spec", hidden=True)
app.add_typer(exec_app, name="exec")
app.add_typer(sync_app, name="sync")
app.add_typer(target_app, name="target", hidden=True)
hooks_app = typer.Typer(help="Bind (trust) or revoke member-hook consent records.", **group_settings())
app.add_typer(hooks_app, name="hooks", hidden=True)
# The snapshot store over .grip/.git. Its verb is `store` (init/snapshot/log/diff/
# checkout); `grip` stays as a hidden alias for one release so existing callers keep
# working. Both names resolve to the same grip_app callbacks.
app.add_typer(grip_app, name="store")
app.add_typer(grip_app, name="grip", hidden=True)
app.add_typer(config_cli_app, name="config", hidden=True)
proto_app = typer.Typer(help="Render stored protobuf records", **group_settings())
app.add_typer(proto_app, name="proto", hidden=True)


@proto_app.command("json")
def proto_json_cmd(
    target: str = typer.Argument(..., help="A file of protobuf bytes (what git hands a textconv), or a blob, field tree, or rev:path"),
    message: Optional[str] = typer.Option(None, "--message", help="Name fields from the bundled review schema, e.g. ReviewBind"),
    repo_path: Path | None = typer.Option(None, "--repo-path", help="Repo that holds an object target (defaults to cwd)"),
    textconv: bool = typer.Option(False, "--textconv", help="For git: print a one-line marker and exit 0 on bytes that are not protobuf, so one bad file never stops a diff"),
) -> None:
    """Print one protobuf record as JSON, keys by field number unless --message names them.

    As a git textconv: `*.pb diff=protoblob` in .gitattributes and
    `git config diff.protoblob.textconv "gr2 proto json --textconv"`; then git diff shows JSON.
    """
    from . import proto_json
    from .review_field_tree import ReviewRecordError
    try:
        buf = proto_json.load(target, repo_path or Path.cwd())
        typer.echo(proto_json.dumps(proto_json.render(buf, message)), nl=False)
    except ReviewRecordError as exc:
        if textconv:
            typer.echo(proto_json.textconv_marker(target, exc), nl=False)
            return
        typer.echo(f"Error: {exc}", err=True)
        raise typer.Exit(code=1) from exc


def _workspace_repo_spec(workspace_root: Path, repo_name: str) -> dict[str, object]:
    spec = lane_proto.load_workspace_spec(workspace_root)
    for repo in spec.get("repos", []):
        if repo.get("name") == repo_name:
            return repo
    raise SystemExit(f"repo not found in workspace spec: {repo_name}")


def _workspace_spec_path(workspace_root: Path) -> Path:
    return workspace_root / ".grip" / "workspace_spec.toml"


def _lane_repo_root(workspace_root: Path, owner_unit: str, lane_name: str, repo_name: str) -> Path:
    return lane_proto.lane_repo_root(workspace_root, owner_unit, lane_name, repo_name)


def _pr_head_review_paths(
    workspace_root: Path, owner_unit: str, lane_name: str, repo_name: str
) -> tuple[Path, Path]:
    """PR-head producers also own ordinary reviews without a lane definition."""
    definition = lane_proto.lane_file(workspace_root, owner_unit, lane_name)
    if not definition.exists() and not definition.is_symlink():
        managed = lane_proto.lane_dir(workspace_root, owner_unit, lane_name)
        return managed, managed / "repos" / repo_name
    doc = lane_proto.load_lane_doc(workspace_root, owner_unit, lane_name)
    if doc.get("lane_kind", "materialized") == "bound":
        raise SystemExit("PR-head reviews require a managed lane, not a bound author checkout")
    return (
        lane_proto.lane_checkout_root(workspace_root, owner_unit, lane_name),
        lane_proto.lane_repo_root(workspace_root, owner_unit, lane_name, repo_name),
    )


def _start_lane_branch(repo_name: str, repo: Path, branch: str, ref: str | None, *, seed_is_work: bool,
                       at_pin: bool = False, say_start: bool = False, keep_seed: bool = False) -> tuple[str, str | None]:
    """Where a freshly materialized lane branch starts, and the fork base a review measures from.

    The clone was just made from the member's remote, so ``refs/remotes/origin/*`` is the remote as of now. A branch
    that already EXISTS there is continued: the lane branch moves to its remote tip and tracks it, the way
    ``git switch <branch>`` would. Before this the branch was made at the workspace commit's pin under the same name,
    with no upstream: a second, unrelated history that a push would collide with.
    The one exception is a seed that is the author's own local branch of that name holding commits the remote
    does not contain: that work is kept where it is and only tracks the remote, so nothing unpushed is dropped.

    The fork base of a continued branch is its merge-base with the integration ref, so a review still covers the
    work already pushed on it. A branch the remote does not have starts at the LIVE tip of the integration ref,
    read by ``ls-remote`` now, so a new lane is not born on a stale pin. ``--at-pin`` (``at_pin``) is the explicit
    form: the branch starts at the declared pin, and when that is behind the integration ref one line says by how much. A seed holding the author's own local branch is kept where it is ("local"), so nothing is dropped.
    ``say_start`` prints that choice as one line; only ``lane create`` asks for it.
    ``keep_seed`` keeps the seed even when the integration ref already contains it: ``review checkout-pr`` seeds
    the lane with the fetched PR head, which a merged PR's target contains, and the review is of that head.
    Returns the fork base and how the start was chosen ("tip", "pin", "local"; None for a continued branch)."""
    head = git(repo, "rev-parse", "HEAD").stdout.strip()
    integration = f"refs/remotes/origin/{ref or 'HEAD'}"
    remote = git(repo, "rev-parse", "--verify", "-q", f"refs/remotes/origin/{branch}^{{commit}}")
    if remote.returncode == 0:
        tip = remote.stdout.strip()
        if head != tip and seed_is_work and gitops.is_ancestor(repo, head, tip, via_cwd=True) is not True:
            print(f"gr2: {repo_name}: {branch} keeps the local work at {head[:12]}, which origin/{branch} "
                  f"({tip[:12]}) does not contain; it tracks origin/{branch}", file=sys.stderr)
        elif head != tip:
            moved = git(repo, "checkout", "-q", "-B", branch, tip)
            if moved.returncode:
                raise SystemExit(f"cannot start {branch} at origin/{branch} in {repo_name}: {moved.stderr.strip()}")
            head = tip
        tracked = git(repo, "branch", f"--set-upstream-to=origin/{branch}", branch)
        if tracked.returncode:
            raise SystemExit(f"cannot set {branch} to track origin/{branch} in {repo_name}: {tracked.stderr.strip()}")
        base = gitops.real_history_run(repo, "merge-base", head, integration, via_cwd=True)
        fork = base.stdout.strip() if base.returncode == 0 and base.stdout.strip() else head
        print(f"gr2: {repo_name}: continues origin/{branch} at {head[:12]}; fork base {fork[:12]}", file=sys.stderr)
        return fork, None
    if seed_is_work and not keep_seed and gitops.is_ancestor(repo, head, integration, via_cwd=True) is True:
        seed_is_work = False  # the local branch holds nothing its target lacks: there is no work to keep
    start = "local" if seed_is_work else "pin" if at_pin else "tip"
    if start == "tip":
        target = f"refs/heads/{ref}" if ref else "HEAD"
        live = git(repo, "ls-remote", "origin", target)
        # ls-remote matches a pattern by its tail, so refs/heads/x/refs/heads/main answers for main: take the exact name.
        try:
            rows, garbled = (gitops.ls_remote_rows(live.stdout) if live.returncode == 0 else ()), False
        except gitops.LsRemoteMalformed:
            rows, garbled = (), True
        tip = next((sha for sha, name in rows if name == target), "")
        if not tip:
            why = "cannot read the live tip of" if live.returncode or garbled else "the remote has no branch"
            print(f"gr2: {repo_name}: {why} origin/{ref or 'HEAD'}; {branch} starts at the pin", file=sys.stderr)
            start = "pin"
        elif tip != head:
            if git(repo, "cat-file", "-e", f"{tip}^{{commit}}").returncode:
                git(repo, "fetch", "-q", "origin", target)
            moved = git(repo, "checkout", "-q", "-B", branch, tip)
            if moved.returncode:
                raise SystemExit(f"cannot start {branch} at the live tip of origin/{ref or 'HEAD'} in {repo_name}: "
                                 f"{moved.stderr.strip()}")
            head = tip
    from .context import quiet_from_env
    if say_start and not quiet_from_env():
        print(f"gr2: {repo_name}: {branch} {start} {head}", file=sys.stderr)
    if start == "tip":
        return head, start
    behind = git(repo, "rev-list", "--count", f"{head}..{integration}")
    if behind.returncode == 0 and behind.stdout.strip() not in ("", "0"):
        date = git(repo, "show", "-s", "--format=%cs", head).stdout.strip()
        count = behind.stdout.strip()
        print(f"gr2: {repo_name}: {branch} starts at {head[:12]} ({date}), {count} commit{'' if count == '1' else 's'} "
              f"behind origin/{ref or 'HEAD'}", file=sys.stderr)
    return head, start


def _lane_source_repo_root(workspace_root: Path, owner_unit: str, repo_name: str) -> Path:
    repo_spec = _workspace_repo_spec(workspace_root, repo_name)
    source_repo_root = (workspace_root / str(repo_spec["path"])).resolve()
    # The state helper decides what the declared path holds, because
    # asking only `.exists()` was the read-through's fifth site: on an
    # adopted superproject the declared path is the EMPTY placeholder,
    # so `materialize_lane_clone` asked the PLACEHOLDER for its origin,
    # git answered for the workspace root, and the provenance check
    # refused the lane ("seeded from <root>, not the declared
    # upstream"). The three answers decide here: a repo root is used
    # as-is; a placeholder is replaced by the unit's materialized copy
    # of that member (the clone materialize placed at its pin); a
    # present path that is neither is refused with the verb that fixes
    # it.
    state = gitops.repo_path_state(source_repo_root)
    if state == "empty_placeholder":
        unit = lane_proto.find_unit_spec(workspace_root, owner_unit)
        # The member's SPEC PATH (section 6c item 3), through the one
        # resolver, so this site cannot disagree with the planner or the
        # store member map. It needs the whole spec to know the path.
        unit_member = spec_apply.unit_member_path(
            workspace_root,
            lane_proto.load_workspace_spec(workspace_root),
            unit,
            repo_name,
        )
        if gitops.repo_path_state(unit_member) != "repo_root":
            raise SystemExit(
                f"run gr2 workspace materialize first: the unit's copy of {repo_name} "
                f"is not a repository at {unit_member}"
            )
        source_repo_root = unit_member
    elif state == "neither":
        raise SystemExit(f"run gr2 workspace materialize first: {source_repo_root} is not a repository")
    return source_repo_root


def _materialize_lane_repos(workspace_root: Path, owner_unit: str, lane_name: str, *, manual_hooks: bool = False, created_checkout_roots: list | None = None, created_lane_file: list | None = None, workspace_commit: str | None = None, at_pin: bool = False, say_start: bool = False, keep_seed: bool = False) -> None:
    lane_doc = lane_proto.load_lane_doc(workspace_root, owner_unit, lane_name)
    branch_map = dict(lane_doc.get("branch_map", {}))
    if workspace_commit is None:
        # A lane clone needs the member's whole history, and a shallow member fails deep in the
        # clone with an internal error; refuse it here, by name, over EVERY member before any
        # lane clone is written, so a shallow second member leaves no first-member clone behind.
        for repo_name in lane_doc.get("repos", []):
            source_repo_root = _lane_source_repo_root(workspace_root, owner_unit, repo_name)
            if git(source_repo_root, "rev-parse", "--is-shallow-repository").stdout.strip() == "true":
                _refuse(f"shallow_member: {repo_name} at {next_steps._shown(str(source_repo_root))} is a shallow "
                        f"clone, and a lane needs its full history; run "
                        f"`git -C {next_steps._shown(str(source_repo_root))} fetch --unshallow`, then "
                        "create the lane again")
    lane_root = lane_proto.lane_checkout_root(workspace_root, owner_unit, lane_name)
    if lane_doc.get("checkout_root") is not None and not lane_root.exists():
        lane_root.mkdir(parents=True, exist_ok=False)
        state = lane_root.stat()
        if created_checkout_roots is not None:
            created_checkout_roots.append((lane_root, state.st_dev, state.st_ino))
    native_members = None
    if workspace_commit is not None:
        from . import grip_cli

        if not (lane_root / ".git").exists():
            cloned = gitops.clone("--no-checkout", str(workspace_root), str(lane_root), cwd=workspace_root)
            if cloned.returncode:
                raise SystemExit(f"cannot create native lane workspace: {cloned.stderr}")
        elif gitops.current_head_sha(lane_root) != workspace_commit:
            raise SystemExit("existing native lane selects a different workspace commit; preserved unchanged")
        grip_cli._native_store_checkout(lane_root, workspace_commit)
        native_members = {m["name"]: m for m in grip_cli._native_members(lane_root, workspace_commit)}
    fork_base: dict[str, dict[str, str]] = {}

    # The fork base of every repo whose checkout exists is persisted in the `finally`
    # below, INDEPENDENT of the hooks' outcome. A projection whose source is missing
    # raises HookRuntimeError (exit 1) from `apply_file_projections`; recording only
    # after the loop meant a blocked hook left a half lane -- lane.toml and the
    # checkout present, but no fork_base -- and `review create-project` then refused
    # with "no recorded fork base", the same symptom as a lane that never recorded one
    # from an unrelated cause. Each repo's base is collected
    # BEFORE its own hooks run, so the finally captures every materialized repo,
    # including the one whose hook just blocked, while the exit 1 and its JSON report
    # still propagate.
    primary_error: BaseException | None = None
    try:
        for repo_name in lane_doc.get("repos", []):
            if native_members is not None:
                member = native_members[repo_name]
                target_repo_root = lane_root / member["path"]
                checkout = git(target_repo_root, "checkout", "-B", branch_map[repo_name], member["pin"])
                if checkout.returncode:
                    raise SystemExit(f"cannot select lane branch: {checkout.stderr}")
                first_materialize = True
                integration_ref, seed_is_work = member.get("ref") or None, False
            else:
                repo_spec = _workspace_repo_spec(workspace_root, repo_name)
                source_repo_root = _lane_source_repo_root(workspace_root, owner_unit, repo_name)
                target_repo_root = _lane_repo_root(workspace_root, owner_unit, lane_name, repo_name)
                # Keyed by the member's spec NAME, the key materialize and sync write; the directory
                # basename differs for a renamed or nested member and collides for two `*/home` members.
                cache_root = spec_apply.repo_cache_path(workspace_root, repo_name)
                gitops.ensure_repo_cache(gitops.remote_origin_url(source_repo_root), cache_root, local_source=source_repo_root)
                # The seed is the author's own work when the source already holds a branch of this name
                # (clone_exec seeds from it); otherwise it is the source's HEAD.
                seed_is_work = git(source_repo_root, "show-ref", "--verify", "-q", f"refs/heads/{branch_map[repo_name]}").returncode == 0
                integration_ref = str(repo_spec["ref"]) if repo_spec.get("ref") else None
                first_materialize = ensure_lane_checkout(
                    source_repo_root=source_repo_root,
                    target_repo_root=target_repo_root,
                    branch=branch_map[repo_name],
                    workspace_root=workspace_root,
                    cache_root=cache_root,
                )
            # Record the fork base = the point the lane forked from its integration branch, so
            # `review create-project` can pin base..head. A fresh clone first continues a branch the
            # remote already has (_start_lane_branch). Collected here, before this repo's hooks run below.
            fork_sha, start = None, None
            if first_materialize:
                fork_sha, start = _start_lane_branch(repo_name, target_repo_root, branch_map[repo_name],
                                                     integration_ref, seed_is_work=seed_is_work, at_pin=at_pin,
                                                     say_start=say_start, keep_seed=keep_seed)
            head = git(target_repo_root, "rev-parse", "HEAD")
            head_sha = fork_sha or (head.stdout.strip() if head.returncode == 0 else "")
            if len(head_sha) == 40:
                fork_base[repo_name] = {"branch": branch_map[repo_name], "sha": head_sha}
                if start:
                    fork_base[repo_name]["start"] = start
            hooks = load_repo_hooks(target_repo_root)
            if not hooks:
                continue
            ctx = HookContext(
                workspace_root=workspace_root,
                unit_root=lane_proto.lane_state_root(workspace_root) / owner_unit,
                lane_root=lane_root,
                repo_root=target_repo_root,
                repo_name=repo_name,
                lane_owner=owner_unit,
                lane_subject=repo_name,
                lane_name=lane_name,
            )
            run_materialize_hook_block(
                hooks,
                ctx,
                repo_dirty=repo_dirty(target_repo_root),
                first_materialize=first_materialize,
                allow_manual=manual_hooks,
            )
    except BaseException as exc:
        primary_error = exc
        raise
    finally:
        # Persist the fork base for every repo materialized above, even if a hook
        # raised on the way out. Without this a materialized lane can have no
        # fork_base and `review create-project` refuses.
        try:
            if fork_base:
                lane_proto.record_fork_base(workspace_root, owner_unit, lane_name, fork_base)
                # This owning write atomically replaces lane.toml. Keep the attempt's
                # cleanup identity current without adopting any preexisting lane.
                if created_lane_file is not None:
                    state = created_lane_file[0].stat()
                    created_lane_file[1:] = [state.st_dev, state.st_ino]
        except BaseException as secondary:
            if primary_error is None:
                raise
            primary_error.add_note(f"lane fork-base recording failed: {secondary!r}")


def _run_lane_stage(
    workspace_root: Path, owner_unit: str, lane_name: str, stage: str, *, manual_hooks: bool = False
) -> list[HookResult]:
    """Run one lifecycle stage across the lane's repos and return every hook
    result, so a caller can record what did not run to completion instead of
    absorbing it into a plain success."""
    lane_doc = lane_proto.load_lane_doc(workspace_root, owner_unit, lane_name)
    lane_root = lane_proto.lane_checkout_root(workspace_root, owner_unit, lane_name)
    results: list[HookResult] = []
    for repo_name in lane_doc.get("repos", []):
        repo_root = _lane_repo_root(workspace_root, owner_unit, lane_name, repo_name)
        if not repo_root.exists():
            continue
        branch = dict(lane_doc.get("branch_map", {})).get(repo_name)
        if branch:
            checkout_branch(repo_root, branch)
        hooks = load_repo_hooks(repo_root)
        if not hooks:
            continue
        ctx = HookContext(
            workspace_root=workspace_root,
            unit_root=lane_proto.lane_state_root(workspace_root) / owner_unit,
            lane_root=lane_root,
            repo_root=repo_root,
            repo_name=repo_name,
            lane_owner=owner_unit,
            lane_subject=repo_name,
            lane_name=lane_name,
        )
        results.extend(
            run_lifecycle_stage(
                hooks,
                stage,
                ctx,
                repo_dirty=repo_dirty(repo_root),
                first_materialize=False,
                allow_manual=manual_hooks,
            )
        )
    return results


def _hook_failures_from(results: list) -> list[dict]:
    """The ruled failure record: one entry per hook that ran and exited
    non-zero, naming the hook and its rc."""
    return [
        {"hook": r.name, "returncode": r.returncode}
        for r in results
        if r.returncode is not None and r.returncode != 0
    ]


def _prepare_review_branch(workspace_root: Path, repo: str, pr_number: int, branch: str | None) -> str:
    repo_spec = _workspace_repo_spec(workspace_root, repo)
    repo_root = (workspace_root / str(repo_spec["path"])).resolve()
    if not repo_root.exists():
        raise SystemExit(f"shared repo missing for review checkout: {repo_root}\nrun `gr2 apply {next_steps._shown(str(workspace_root))} --yes` first")

    target_branch = branch or f"pr/{pr_number}"
    source_ref = f"refs/heads/{branch}" if branch else f"refs/pull/{pr_number}/head"

    if branch_exists(repo_root, target_branch):
        refresh_existing_branch(repo_root, "origin", source_ref, target_branch)
        return target_branch

    if branch:
        fetch_ref(repo_root, "origin", source_ref, target_branch)
        return target_branch

    fetch_ref(repo_root, "origin", source_ref, target_branch)
    return target_branch


def _pr_base_sha(source_repo_root: Path, repo: str, pr_number: int, head_sha: str, platform: str) -> str:
    """The base pin of a PR-head review: merge-base(head, base-branch tip). The base branch comes from the
    PR itself, so the pin is what the PR is actually measured against. One rule for `review open` and
    `review checkout-pr`."""
    repo_slug = _repo_slug_from_url(remote_origin_url(source_repo_root) or "", repo)
    head_adapter = platform_ops.get_platform_adapter(platform)
    head_route: dict[str, object] = {}
    if platform_ops.adapter_api_version(head_adapter) >= 2:
        origin = remote_origin_url(source_repo_root) or ""
        if not origin:
            _refuse(f"{repo}: no origin url, so a v2 platform adapter cannot route its PR")
        head_route = {"target": head_adapter.resolve_target(origin)}  # type: ignore[attr-defined]
    base_branch = head_adapter.pr_status(repo_slug, pr_number, **head_route).ref.base_branch or "main"
    if git(source_repo_root, "check-ref-format", f"refs/heads/{base_branch}").returncode != 0:
        _refuse(f"{repo}: PR #{pr_number} names base branch {base_branch!r}, which git cannot hold as a branch")
    fetched = git(source_repo_root, "fetch", "--quiet", "--refmap=", "--no-tags", "--", "origin", f"refs/heads/{base_branch}")
    if fetched.returncode != 0:
        _refuse(f"{repo}: could not fetch base branch {base_branch!r} of PR #{pr_number}")
    base_tip = git(source_repo_root, "rev-parse", "--verify", "FETCH_HEAD^{commit}").stdout.strip()
    merged = gitops.real_history_run(source_repo_root, "merge-base", head_sha, base_tip, via_cwd=True)
    return merged.stdout.strip() if merged.returncode == 0 else base_tip


def _create_review_lane_metadata(
    workspace_root: Path,
    owner_unit: str,
    repo: str,
    pr_number: int,
    *,
    lane_name: str | None = None,
    branch: str | None = None,
    created_lane_file: list | None = None,
) -> str:
    review_lane = lane_name or f"review-{pr_number}"
    review_branch = branch or f"pr/{pr_number}"
    ns = SimpleNamespace(
        workspace_root=workspace_root,
        owner_unit=owner_unit,
        repo=repo,
        pr_number=pr_number,
        lane_name=review_lane,
        branch=review_branch,
    )
    with contextlib.redirect_stdout(io.StringIO()):
        _exit(lane_proto.create_review_lane(ns))
    # Set only when this call wrote the lane file: the identity a rollback checks before it removes anything.
    if created_lane_file is not None and getattr(ns, "created_lane_file", None):
        created_lane_file[:] = ns.created_lane_file
    return review_lane


def _repo_hook_context(workspace_root: Path, repo_root: Path) -> HookContext:
    return HookContext(
        workspace_root=workspace_root,
        unit_root=workspace_root,
        lane_root=repo_root,
        repo_root=repo_root,
        repo_name=repo_root.name,
        lane_owner="workspace",
        lane_subject=repo_root.name,
        lane_name="workspace",
    )


def _resolve_lane_name(workspace_root: Path, owner_unit: str, lane_name: Optional[str]) -> str:
    if lane_name:
        return lane_name
    current_doc = lane_proto.require_current_lane(workspace_root, owner_unit)
    return str(current_doc["lane_name"])


def _find_pr_group(workspace_root: Path, owner_unit: str, lane_name: str) -> tuple[Path, dict[str, object]]:
    root = workspace_root / ".grip" / "pr_groups"
    if not root.exists():
        raise SystemExit(f"pr group not found for {owner_unit}/{lane_name}: {root}")
    # A LOCATOR LOCATES; IT DOES NOT REFUSE THE DOCUMENT. This loop reads every `*.json`
    # in the directory, so it meets whatever else is there -- and it used to assume each
    # one was an object, which made a file whose top level is a list, a string, a number
    # or null raise `AttributeError: '<type>' object has no attribute 'get'` out of
    # `main()` with NOTHING printed. An unparseable file did the same with
    # JSONDecodeError. A file that is not a JSON object cannot be the group being looked
    # for, so it is SKIPPED and the search continues: the operator gets the existing
    # "pr group not found" sentence, which is true -- no group by that name was found --
    # and never a traceback. Refusing here instead would let one stray file in another
    # lane's directory block a merge for a lane that is fine.
    matches: list[tuple[Path, dict]] = []
    for path in sorted(root.glob("*.json")):
        try:
            doc = json.loads(path.read_text())
        except Exception:
            # NOT `(OSError, ValueError)`, and the difference is not theoretical: a
            # deeply-nested but perfectly VALID document makes `json.loads` raise
            # RecursionError, which is neither -- and `json` accepts the nesting that
            # produces it, so the file is one a group directory can really carry. The
            # named pair was short again, one counter over from the report block that
            # learned the same lesson tonight. The residual is KeyboardInterrupt and
            # SystemExit, which mean the runner is aborting and which it would be a
            # defect to swallow.
            continue
        if not isinstance(doc, dict):
            continue
        if doc.get("owner_unit") == owner_unit and doc.get("lane_name") == lane_name:
            matches.append((path, doc))
    if not matches:
        raise SystemExit(f"pr group not found for {owner_unit}/{lane_name}: {root}")

    if len(matches) > 1:
        # TWO FILES CLAIMING ONE LANE IS A STATE THE OPERATOR NEVER EXPRESSED. Silently
        # taking the first-by-name is the same failure the id-less file got refused for:
        # a refusal that names what is wrong beats a silent pick that reads as success.
        raise SystemExit(
            f"{len(matches)} group files match {owner_unit}/{lane_name}: "
            + ", ".join(str(p) for p, _ in matches)
            + "; a lane names one group, so this cannot be resolved by guessing."
        )

    path, doc = matches[0]
    # THE FIELD EVERY CALLER READS, PROVEN WHERE THE GROUP IS CHOSEN -- which is here,
    # because this is the only place one is chosen. The two keys above are the FILTER;
    # `pr_group_id` is what the call sites then SUBSCRIPT to find the group's merge state,
    # and this function never proved it. Three shapes escaped `main()` printing nothing:
    # missing (KeyError), null, and a number -- and the last two are the sharper half,
    # because they do not raise where they are read, they become a PATH and raise two
    # frames later in the loader.
    #
    # REFUSE here rather than skip, unlike the two skips above: those files did not match,
    # so they could not be the group. This one matched on BOTH filter keys, so it IS the
    # group, and "pr group not found" would be false.
    group_id = doc.get("pr_group_id")
    if not isinstance(group_id, str) or not group_id:
        raise SystemExit(
            f"pr group file {path} matches {owner_unit}/{lane_name} but its "
            f"pr_group_id is {group_id!r}, which is not a usable name; every caller "
            "reads that field to find the group's merge state, so the group cannot be used."
        )
    # AND THE ID MUST NAME THE FILE THAT WAS FOUND. The callers do not load `path`; they
    # hand the id to the loader, which REBUILDS the path from it. So a hand-renamed file
    # makes the locator find one file and the loader look for another, and the loader's
    # FileNotFoundError escapes `main()` with nothing printed. Proven here because this is
    # the only place both of them are in hand -- and it is the same axis as the guard just
    # above: the id was proven a usable NAME and never proven to name the RIGHT FILE.
    if path.stem != group_id:
        raise SystemExit(
            f"pr group file {path} is named {path.stem!r} but declares pr_group_id "
            f"{group_id!r}; every caller rebuilds the path from that id, so it would "
            f"look for {path.parent / (group_id + '.json')} and not find it."
        )
    return path, doc


def _group_state_from_statuses(statuses: list[dict[str, object]]) -> str:
    states = [str(item.get("state", "")).upper() for item in statuses]
    if not states:
        return "empty"
    if all(state == "MERGED" for state in states):
        return "merged"
    if any(state == "MERGED" for state in states):
        return "partially_merged"
    if all(state in {"OPEN", "MERGEABLE", "CLEAN"} for state in states):
        return "open"
    return "mixed"


def _refuse(message: str) -> NoReturn:
    if _JSON_REFUSALS.get():
        _refuse_json(*_refusal_from_message(message), 2)
    typer.echo(f"refused: {message}", err=True)
    raise typer.Exit(code=2)


# Set while a json_refusing command runs with --json: _refuse and _review_call then leave the printing to it.
_JSON_REFUSALS: contextvars.ContextVar[bool] = contextvars.ContextVar("_JSON_REFUSALS", default=False)
# A full root's inferred pin rows based on a member's remote-tracking tip, by base: {base: row}. A bind that refuses
# one of these bases as base_not_live_head names the member's step (spec 13.5 item 10(c)).
_TRACKING_BASES: contextvars.ContextVar[dict] = contextvars.ContextVar("_TRACKING_BASES", default={})


def _stale_tracking_step(source: str, branch: str, member: str) -> str:
    """The step a full-root pin prints when the member remote moved past the tracking tip it pinned from: every value
    from the member's checkout or .gitmodules is quoted, so pasting the step through sh runs only the fetch."""
    return (f"next: the member remote moved past {member}'s remote-tracking tip; git -C {shlex.quote(source)} fetch "
            f"origin {shlex.quote(branch)}, then gr2 promote {shlex.quote(member)} again onto the moved tip (for commits "
            f"of your own on a branch: git -C {shlex.quote(source)} rebase {shlex.quote('origin/' + branch)}), then pin "
            "again")


def _refusal_from_message(message: str) -> tuple[str, str]:
    """`code: sentence` names its code; any other message is a plain `refused`."""
    head, sep, rest = message.partition(": ")
    if sep and re.fullmatch(r"[a-z][a-z0-9_]*", head):
        return head, rest
    return "refused", message


@functools.cache
def json_refusing(base: type) -> type:
    """A command class whose every refusal under --json is one `_refuse_json` object on stdout, with the
    exit code the text form gives: usage errors while reading the arguments, BadParameter and the
    sole-pinned-review selection, engine refusals, `_refuse`, and `SystemExit("message")`. The text form
    is untouched. Every review verb with --json uses it, so a new refusal path cannot print text there."""

    class JsonRefusing(base):
        def parse_args(self, ctx, args):
            # Read before parsing: click's parser consumes `args` in place.
            wants_json = "--json" in (args[:args.index("--")] if "--" in args else args)
            try:
                return super().parse_args(ctx, args)
            except UsageError as exc:
                if not wants_json:
                    raise
                _refuse_json("usage", exc.format_message(), exc.exit_code)

        def invoke(self, ctx):
            if not ctx.params.get("json_output"):
                return super().invoke(ctx)
            token = _JSON_REFUSALS.set(True)
            try:
                return super().invoke(ctx)
            except _ReviewSelectRefused as exc:
                _refuse_json(exc.refusal, exc.message, exc.exit_code)
            except UsageError as exc:
                _refuse_json("usage", exc.format_message(), exc.exit_code)
            except _REVIEW_REFUSALS as exc:
                refusal, message, extra = _review_refusal(exc)
                _refuse_json(refusal, message, 2, extra + list(getattr(exc, "__notes__", [])))
            except SystemExit as exc:
                if not isinstance(exc.code, str):
                    raise
                _refuse_json(*_refusal_from_message(exc.code), 1)
            finally:
                _JSON_REFUSALS.reset(token)

    # Keep the base's name: the root-option partition places a command by its class name.
    JsonRefusing.__name__, JsonRefusing.__qualname__ = base.__name__, base.__qualname__
    return JsonRefusing


def _refuse_review_beside_unit(owner_unit: Optional[str], review: Optional[str]) -> None:
    if owner_unit is not None and review is not None:
        _refuse("--review names a review and OWNER_UNIT names a lane; give one or the other")


def _find_review_pr_group(workspace_root: Path, target: str) -> tuple[Path, dict[str, object]]:
    """The PR group opened for review `target`. None or several is a refusal that names the review."""
    matches = pr_ops.review_pr_groups(workspace_root, target)
    if not matches:
        raise SystemExit(
            f"no PR group for review {target}; open one with `gr2 pr create`, "
            "or read one PR by number with `gr2 pr view --pr <N> --repo <OWNER/REPO>`"
        )
    if len(matches) > 1:
        raise SystemExit(f"{len(matches)} PR groups claim review {target}: " + ", ".join(str(p) for p, _ in matches))
    return matches[0]


_GITHUB_REMOTE_PREFIXES = ("https://github.com/", "git@github.com:", "ssh://git@github.com/")
_GITHUB_SLUG = re.compile(r"[A-Za-z0-9._-]+/[A-Za-z0-9._-]+")


def _github_slug(remote: str) -> Optional[str]:
    """The github.com owner/repo a remote URL names, or None when it names none."""
    remote = remote.strip()
    prefix = next((p for p in _GITHUB_REMOTE_PREFIXES if remote.startswith(p)), None)
    slug = remote[len(prefix):].removesuffix(".git").strip("/") if prefix else ""
    return slug if _GITHUB_SLUG.fullmatch(slug) else None


# The same bound review bind gives its own ls-remote: a peer that accepts and never replies blocks forever.
_REMOTE_TIP_TIMEOUT = 30.0


def _effective_remote(workspace_root: Path, remote: str) -> str:
    """The URL git dials for `remote` from the workspace, after url.<base>.insteadOf rewrites.
    `ls-remote --get-url` expands the rewrite and connects nowhere."""
    got = git(workspace_root, "ls-remote", "--get-url", remote)
    return got.stdout.strip() if got.returncode == 0 else ""


def _member_identity(adapter: object | None, remote: str) -> tuple[str | None, ...] | None:
    """Where a member's remote routes, as a tuple whose POSITIONS carry meaning. With no v2 adapter it
    is ("github", "owner/repo"); a v2 adapter resolves the URL itself and the identity is its
    (host, org, project, repo). Compared as tuples: joining the parts into one string loses which part
    was empty, so (None, "a", "b", "c") and ("a", "b", None, "c") would read as the same target.
    None when the remote names no resolvable target."""
    if adapter is None:
        slug = _github_slug(remote)
        return None if slug is None else ("github", slug)
    try:
        target = adapter.resolve_target(remote)  # type: ignore[attr-defined]
    except AdapterError:
        return None
    if not target.repo:
        return None
    return (target.host, target.org, target.project, target.repo)


def _member_slug(adapter: object | None, remote: str) -> str | None:
    """A member's display name and group key: the identity's non-empty parts joined with `/`. For
    messages and keys only; two remotes are the SAME target only when their `_member_identity`
    tuples are equal."""
    identity = _member_identity(adapter, remote)
    if identity is None:
        return None
    if adapter is None:
        return str(identity[1])
    return "/".join(str(p) for p in identity if p)


def _effective_target_matches(adapter: object | None, workspace_root: Path, remote: str) -> bool:
    """True when git, after any `url.<base>.insteadOf` rewrite, dials the target the member was bound to.
    Compared as identity tuples, never as joined display strings."""
    effective = _member_identity(adapter, _effective_remote(workspace_root, remote))
    return effective is not None and effective == _member_identity(adapter, remote)


def _review_members_on_host(workspace_root: Path, members: list[dict[str, str]],
                            adapter: object | None = None) -> dict[str, tuple[dict[str, str], Path]]:
    """Each review member's host slug and checkout, keyed by slug. Refused by name when either cannot
    be trusted: a remote naming no GitHub owner/repo, two members on one slug (one would silently drop
    out of the group), or a recorded path that leaves the workspace or is missing."""
    on_host: dict[str, tuple[dict[str, str], Path]] = {}
    for m in members:
        slug = _member_slug(adapter, m["remote"])
        if slug is None:
            _refuse(f"{m['key']}'s remote names no {'owner/repo' if adapter else 'GitHub owner/repo'} "
                    "the platform adapter can address, so no PR can be addressed for it")
        if slug in on_host:
            _refuse(f"{m['key']} and {on_host[slug][0]['key']} are both {slug}; one PR group cannot hold two members on one repo")
        checkout = (workspace_root / m["path"]).resolve()
        if not checkout.is_relative_to(workspace_root):
            _refuse(f"{m['key']}'s recorded path {m['path']!r} leaves the workspace")
        if not checkout.is_dir():
            _refuse(f"{m['key']}'s checkout {checkout} is missing")
        on_host[slug] = (m, checkout)
    return on_host


def _pr_create_for_review(workspace_root, review, platform, base_branch, draft, title, body, body_file) -> None:
    """Open one PR per member of the current review, and only for the reviewed bytes: each member's
    checkout must be at its reviewed commit, and the branch the PR opens from must be at that commit ON
    THE REMOTE, since the remote branch, not the checkout, is what the PR carries. The base is --base or
    the member's tracked branch. A second group for one review is refused."""
    target, members = resolve_review_subject(workspace_root, review, verb="create")
    adapter = platform_ops.get_platform_adapter(platform)
    existing = pr_ops.review_pr_groups(workspace_root, target)
    if any(len(pr_ops.closed_members(adapter, group)) < len(group.get("prs", [])) for _, group in existing):
        _refuse(f"a PR group for review {target} already exists; read it with `gr2 pr status`")
    v2 = adapter if platform_ops.adapter_api_version(adapter) >= 2 else None
    on_host = _review_members_on_host(workspace_root, members, v2)
    from . import review_members
    tracked = {m.name: m.ref for m in review_members.workspace_members(workspace_root)}
    heads, bases = {}, {}
    for slug, (m, checkout) in on_host.items():
        at = git(checkout, "rev-parse", "HEAD")
        if at.returncode != 0 or at.stdout.strip() != m["commit"]:
            _refuse(f"{m['key']} is no longer at its reviewed commit {m['commit'][:12]}; pin the review again or restore the checkout")
        branch = git(checkout, "branch", "--show-current").stdout.strip()
        if not branch:
            _refuse(f"{m['key']} has a detached HEAD; check out the branch to open its PR from")
        # Dialled from the workspace root, as review bind dials. The tip read there is evidence about
        # the PR only if git dials the same github.com repo the PR opens on: a url rewrite to any other
        # place (a decoy, a local path) would answer for bytes the platform never sees.
        if not _effective_target_matches(v2, workspace_root, m["remote"]):
            _refuse(f"{m['key']}: a git url rewrite sends its remote somewhere other than {slug}"
                    f"{'' if v2 else ' on github.com'}, "
                    "so the tip read here would not be the tip the PR opens on")
        seen = git(workspace_root, "ls-remote", m["remote"], f"refs/heads/{branch}", timeout=_REMOTE_TIP_TIMEOUT)
        if seen.returncode != 0:
            _refuse(f"cannot read {branch} on {m['key']}'s remote: {seen.stderr.strip()}")
        try:
            tips = [sha for sha, name in gitops.ls_remote_rows(seen.stdout) if name == f"refs/heads/{branch}"]
        except gitops.LsRemoteMalformed as exc:
            _refuse(f"cannot read {branch} on {m['key']}'s remote: {exc}")
        if tips != [m["commit"]]:
            where = tips[0][:12] if tips else "absent"
            _refuse(f"{m['key']}: {branch} on the remote is {where}, not the reviewed commit {m['commit'][:12]}; push the reviewed commit first")
        heads[m["key"]] = branch
        bases[m["key"]] = base_branch or str(tracked.get(m["key"]) or "")
    for name, values in (("head branch", heads), ("base branch", bases)):
        if len(set(values.values())) != 1 or not next(iter(values.values())):
            listing = ", ".join(f"{k}={v or '?'}" for k, v in values.items())
            _refuse(f"members disagree on the {name} ({listing}); " + ("pass --base" if name == "base branch" else "put every member on one branch"))
    if body is not None and body_file is not None:
        typer.echo("pass one of --body or --body-file, not both", err=True)
        raise typer.Exit(code=2)
    group_body = body_file.read_text(encoding="utf-8") if body_file is not None else body
    head, repos = next(iter(heads.values())), list(on_host)
    states = _review_call(grip._read_repo_state, workspace_root, _strip_gr_prefix(target), bind=True)
    seen_as = {slug: states[m["key"]].get("visibility", "") for slug, (m, _) in on_host.items()}
    pr_ops.refuse_mixed_set(repos, seen_as, {slug: m["key"] for slug, (m, _) in on_host.items()})
    for path, _ in existing:  # every recorded PR is closed: the new group replaces the record, once the set may open
        path.unlink()
    try:
        payload = pr_ops.create_pr_group(
            workspace_root=workspace_root, owner_unit="review", lane_name=target, title=title or head,
            base_branch=next(iter(bases.values())), head_branch=head, repos=repos,
            adapter=adapter, actor="agent:review",
            body=group_body or _default_pr_group_body("review", target, repos), draft=draft, review_target=target,
            remotes={slug: m["remote"] for slug, (m, _) in on_host.items()},
            visibility=seen_as,
        )
    except pr_ops.SiblingLinkError as exc:
        typer.echo(json.dumps(exc.group, indent=2))
        typer.echo(str(exc), err=True)
        raise typer.Exit(code=1)
    typer.echo(json.dumps(payload, indent=2))


def _live_remote_tips(workspace_root: Path, remote: str, *refs: str) -> dict[str, str]:
    """The tip of each named ref on `remote`, read by ls-remote from the workspace root at this moment, the way
    `review pin` dials: {full ref name: sha}. A ref the remote does not hold is absent from the answer."""
    seen = git(workspace_root, "ls-remote", "--", remote, *refs, timeout=_REMOTE_TIP_TIMEOUT)
    if seen.returncode != 0:
        _refuse(f"cannot read {' and '.join(refs)} on the remote: {seen.stderr.strip()}")
    tips = {}
    try:
        rows = gitops.ls_remote_rows(seen.stdout)
    except gitops.LsRemoteMalformed as exc:
        _refuse(f"cannot read {' and '.join(refs)} on the remote: {exc}")
    for sha, name in rows:
        if name in refs:  # ls-remote matches a pattern by its tail, so refs/heads/x also lists a/refs/heads/x
            tips[name] = sha
    return tips


def pin_single_member(workspace_root: Path, repo_path: Path, base_branch: str) -> str:
    """Pin the one-branch review `pr create --repo-path` stands on, and return its id (gr:<sha>).

    The member is the workspace member whose checkout is `repo_path`; its checkout's HEAD is the head and the LIVE
    tip of refs/heads/<base_branch> on its remote is the base, so behind-must-be-0 holds by construction. The pin
    is written by the writer `review pin` uses, which reads that tip again and refuses ``base_not_live_head`` if
    the base moved in between. The head must already be the tip of the member's branch on the remote, because the PR
    carries the remote branch; a head pushed as a branch other than the base needs no --ratified, which is only for
    a head found at the base, a tag or a review ref (the pin records the order as Pushed-before-pin).

    Other pinned reviews are never consulted to choose one: a pin that holds EXACTLY this row (one member, the same
    key, path, remote, base, head and target, no title or body) is reused and no ref is made; otherwise a new pin is
    made, whatever else the workspace has pinned. The id comes back explicitly, so the caller never asks which of
    several pins is "the" review."""
    from . import lane_downstream, review_members

    checkout = repo_path.resolve()
    try:
        members = review_members.workspace_members(workspace_root)
    except (lane_downstream.MembersUnreadable, lane_downstream.PinConflict) as exc:
        _refuse(str(exc))
    member = next((m for m in members if (workspace_root / m.path).resolve() == checkout), None)
    if member is None:
        _refuse(f"{checkout} is not a member checkout of the workspace {workspace_root} "
                f"(members: {', '.join(m.name for m in members) or 'none'})")
    key = member.name
    remote = member.url
    if not remote:
        origin = git(checkout, "remote", "get-url", "origin")
        remote = origin.stdout.strip() if origin.returncode == 0 else ""
    if not remote:
        _refuse(f"{key}: the workspace records no remote url for it and its checkout has no origin")
    if grip.url_has_credentials(remote):
        _refuse(f"{key}: its url carries credentials or cannot be parsed; use a url without them")
    at = git(checkout, "rev-parse", "--verify", "HEAD")
    if at.returncode != 0:
        _refuse(f"{key}: cannot read HEAD in {checkout}: {at.stderr.strip()}")
    head = at.stdout.strip()
    branch = git(checkout, "branch", "--show-current").stdout.strip()
    if not branch:
        _refuse(f"{key} has a detached HEAD; check out the branch to open its PR from")
    base = base_branch.removeprefix("refs/heads/")
    if branch == base:
        _refuse(f"{key} is on {base}, the base itself; a PR needs the work on a branch of its own, pushed")
    tips = _live_remote_tips(workspace_root, remote, f"refs/heads/{branch}", f"refs/heads/{base}")
    pushed = tips.get(f"refs/heads/{branch}")
    if pushed != head:
        _refuse(f"{key}: {branch} on the remote is {pushed[:12] if pushed else 'absent'}, not HEAD {head[:12]}; "
                "push it first with `gr2 push`, since the PR carries the remote branch")
    live_base = tips.get(f"refs/heads/{base}")
    if live_base is None:
        _refuse(f"{key}: {base} is not a branch on the remote, so there is no base to open the PR against")
    if live_base == head:
        _refuse(f"{key}: HEAD is already the tip of {base} on the remote; there is nothing to open a PR for")
    row = {"key": key, "remote": remote, "path": member.path, "head": head, "base": live_base,
           "ref": f"refs/heads/{base}", "title": "", "body": ""}
    what = f"{key} {base}@{live_base[:12]}..{branch}@{head[:12]}"
    reused = _pin_holding_exactly(workspace_root, row)
    if reused is not None:
        typer.echo(f"gr2: reusing {reused}: it pins exactly {what}", err=True)
        return reused
    review_id = f"gr:{_pin_rows(workspace_root, [row])}"
    typer.echo(f"gr2: pinned {review_id}: {what} (its HEAD on the remote, over the live tip of the base)", err=True)
    return review_id


def _pin_holding_exactly(workspace_root: Path, row: dict) -> Optional[str]:
    """The id of the newest pinned review that holds exactly `row` and nothing else, or None. Every bind in the
    workspace is a candidate (the lister keeps closed ones too) and one that cannot be read is not a match."""
    try:
        binds = grip.list_review_binds(workspace_root)
    except grip.ReviewStoreAbsent:  # nothing has been pinned here yet
        return None
    except _REVIEW_REFUSALS as exc:
        _refuse_text(exc)
    for commit, _when in reversed(binds):
        try:
            members = grip.show_review_commit(workspace_root, commit)["members"]
        except (grip.GripCorruptError, grip.GripInitError, RuntimeError, OSError, ValueError, KeyError):
            continue
        if len(members) == 1 and all(members[0].get(f) == v for f, v in (
                ("key", row["key"]), ("path", row["path"]), ("remote", row["remote"]), ("base", row["base"]),
                ("head", row["head"]), ("target", row["ref"]), ("title", ""), ("body", ""))):
            return f"gr:{commit}"
    return None


_GH_OWNER_REPO = re.compile(r"[A-Za-z0-9][A-Za-z0-9-]*/[A-Za-z0-9._][A-Za-z0-9._-]*")


def _repo_slug_from_url(url: str, fallback_name: str) -> str:
    """The github.com owner/repo a remote URL names, else the bare repo name.

    A github.com URL that names no owner/repo (no path, only ".git", one segment) falls back
    to the bare name: an empty slug would reach gh as --repo '', which gh reads as no --repo
    and answers for the repository in the current directory. Trailing slashes are dropped before
    ".git", so ".../owner/repo.git/" names owner/repo as ".../owner/repo.git" does."""
    return _github_slug(url.strip().rstrip("/")) or fallback_name


def _merge_verification_targets(
    workspace_root: Path,
) -> dict[str, MergeVerificationTarget]:
    """Bind host slugs to explicit local DAGs and source URLs before merging."""

    workspace_spec = lane_proto.load_workspace_spec(workspace_root)
    targets: dict[str, MergeVerificationTarget] = {}
    for repo_spec_value in workspace_spec.get("repos", []):
        repo_spec = dict(repo_spec_value)
        repo_name = str(repo_spec.get("name", ""))
        remote = str(repo_spec.get("url", "")).strip()
        if not remote:
            raise SystemExit(f"repo has no source URL for merge verification: {repo_name}")
        host_repo = _repo_slug_from_url(remote, repo_name)
        if host_repo in targets:
            raise SystemExit(f"duplicate host repo in merge verification targets: {host_repo}")
        repo_root = (workspace_root / str(repo_spec.get("path", ""))).resolve()
        # The state helper, not is_git_repo: the read-through let a plain
        # directory at a declared repo path pass this guard as a live
        # merge-verification target (and an empty placeholder through with
        # it), and the DAG collection then operated on a directory that is
        # not a repository. Neither shape is a live target: the DAG is
        # unavailable for both, which is this guard's whole contract.
        state = gitops.repo_path_state(repo_root)
        if state != "repo_root":
            # The cure is named by the sync planner's own predicate
            # (syncops: clone when the path is missing or an empty
            # placeholder), so this message and what `gr2 sync run` plans
            # cannot disagree. A missing path reads "neither" from the
            # helper, the same word as a conflict, so exists() decides.
            # Each printed command sits alone on its line, the root quoted
            # inline, so the line can be copied and run as it stands.
            if not repo_root.exists() or state == "empty_placeholder":
                raise SystemExit(
                    f"local merge-verification DAG is unavailable: {repo_root}\n"
                    f"member {repo_name!r} is not made on this desk; "
                    f"a workspace sync makes it, and plans every member of the workspace:\n"
                    f"  see the plan first: gr2 sync status {shlex.quote(str(workspace_root))}\n"
                    f"  then run: gr2 sync run {shlex.quote(str(workspace_root))}"
                )
            raise SystemExit(
                f"local merge-verification DAG is unavailable: {repo_root}\n"
                f"the path holds something that is not a repository; sync will not clone over it:\n"
                f"  see it: gr2 sync status {shlex.quote(str(workspace_root))}"
            )
        targets[host_repo] = MergeVerificationTarget(repo_root=repo_root, remote=remote)
    return targets


def _configured_merge_method(workspace_root: Path) -> str | None:
    settings = lane_proto.load_workspace_spec(workspace_root).get("settings", {})
    if not isinstance(settings, dict):
        raise SystemExit("workspace spec [settings] must be a table")
    value = settings.get("merge_method")
    if value is None:
        return None
    if not isinstance(value, str):
        raise SystemExit("workspace setting merge_method must be a string")
    return value


class _UnpinnedPins(ValueError):
    """A pin set that leaves a member without one usable pin.

    Carries the pins that DID hold, so the merge refuses through the library's
    unpinned refusal (exit 4), naming every member left unpinned.
    """

    def __init__(
        self, pins: dict[str, str], message: str, conflicted: Mapping[str, list[str]] | None = None
    ) -> None:
        self.pins = dict(pins)
        # repo -> every distinct pin it was given, in order, for a repo pinned twice.
        self.conflicted = {repo: list(shas) for repo, shas in (conflicted or {}).items()}
        super().__init__(message)


def _ambiguous_pin_refusal(
    group: Mapping[str, object], exc: _UnpinnedPins, targets: Mapping[str, object]
) -> "pr_ops.PRUnpinnedError | None":
    """The exit-4 refusal for a pin set that pins some repo twice, or None.

    Every repo given disagreeing pins is AMBIGUOUS and carries each pin; every other
    member with no pin is UNPINNED. Built here because the library takes one pin per
    repo, so it never sees the second one.

    The members come from `pr_ops.group_members`, the one place that proves each
    entry's shape (no bare `int()`, which takes `True` and `7.9` in silence). A group
    it refuses, or an empty one, gives None: no refusal is built here, and
    `merge_pr_group` refuses the group itself, as the more basic error. So does a
    member with no verification target: that check is the library's, and it comes first.
    """
    try:
        members = pr_ops.group_members(group)
    except pr_ops.PRMergeError:
        return None
    if not members or any(repo not in targets for repo, _ in members):
        return None
    numbers: dict[str, int] = {}
    for repo, number in members:
        numbers.setdefault(repo, number)
    if any(repo not in numbers for repo in exc.conflicted):
        return None
    ambiguous = [(repo, numbers[repo], shas) for repo, shas in exc.conflicted.items()]
    unpinned = [
        (repo, number) for repo, number in numbers.items()
        if repo not in exc.pins and repo not in exc.conflicted
    ]
    first_repo, first_number, _ = ambiguous[0]
    return pr_ops.PRUnpinnedError(first_repo, first_number, unpinned=unpinned, ambiguous=ambiguous)


def _parse_head_pins(
    entries: list[str] | None,
    group: Mapping[str, object],
) -> dict[str, str]:
    """`REPO=SHA`, or a bare `SHA` when the group has exactly one member.

    A bare sha against a multi-member group is refused rather than applied to
    whichever member happened to be listed first: a pin that lands on the wrong
    member reads as protection and is not.
    """
    # TOLERANT ON PURPOSE, AND NOT THIS FUNCTION'S REFUSAL TO MAKE. Reading `item["repo"]`
    # directly raised a bare KeyError for an entry with no repo, and this runs BEFORE the
    # merge loop's own guard -- so the whole refusal reached the operator as nothing at
    # all, not a sentence and not a rendered traceback. Refusing HERE is wrong too: this
    # call sits under the plain `except ValueError` handler, which prints the sentence
    # alone, while the merge loop's refusal is caught by the `PRMergeError` handler, which
    # prints the offending entry inside a JSON payload. A group this cannot read yields no
    # members, and `merge_pr_group` refuses it -- showing the entry -- before anything merges.
    _raw_prs = group.get("prs") if isinstance(group, Mapping) else None
    members = [
        entry["repo"]
        for entry in (_raw_prs if isinstance(_raw_prs, list) else [])
        if isinstance(entry, dict) and isinstance(entry.get("repo"), str) and entry["repo"]
    ]
    pins: dict[str, str] = {}
    conflicted: dict[str, list[str]] = {}
    for entry in entries or []:
        text = entry.strip()
        if not text:
            continue
        if "=" in text:
            repo, _, sha = text.partition("=")
            repo, sha = repo.strip(), sha.strip()
        elif len(members) == 1:
            repo, sha = members[0], text
        else:
            raise ValueError(
                f"--head {text!r} names no repo, and this group has "
                f"{len(members)} members ({', '.join(members)}); pass REPO=SHA so "
                "the pin cannot land on the wrong member"
            )
        if repo not in members:
            raise ValueError(
                f"--head {repo!r} is not a member of this group "
                f"({', '.join(members) or 'none'}); a pin has to name one of them, so a "
                "typo cannot leave the member it meant unpinned"
            )
        if not sha:
            raise ValueError(f"--head {entry!r} carries no commit sha")
        if not re.fullmatch(r"[0-9a-f]{40}", sha):
            raise ValueError(
                f"--head {entry!r} pins {sha!r}, which is not 40 lowercase "
                "hex characters; pass the full commit as `git rev-parse` prints it"
            )
        # Parse every entry before refusing: raising at the first conflict dropped
        # every pin given after it, so a held pin read as unpinned.
        if repo in pins and pins[repo] != sha:
            shas = conflicted.setdefault(repo, [pins[repo]])
            if sha not in shas:
                shas.append(sha)
            continue
        pins[repo] = sha
    if conflicted:
        raise _UnpinnedPins(
            {name: pin for name, pin in pins.items() if name not in conflicted},
            "--head pins "
            + "; ".join(
                f"{repo} with different commits ({', '.join(s[:8] for s in shas)})"
                for repo, shas in conflicted.items()
            ),
            conflicted,
        )
    # DISTINCT repos, not positions. A group that lists one repo twice otherwise
    # compares 2 pins against 3 positions and refuses a group whose every repo WAS
    # pinned -- and the message it printed named NOBODY, because `unpinned` filtered
    # that same duplicated list. Counting by distinct repo makes both halves right.
    distinct_members = list(dict.fromkeys(members))
    if pins and len(pins) != len(distinct_members):
        unpinned = [member for member in distinct_members if member not in pins]
        raise _UnpinnedPins(
            pins,
            f"--head pins {len(pins)} of {len(distinct_members)} members; "
            f"{', '.join(unpinned)} would merge unpinned. Pin every member or none: a "
            "partial pin reads as protection for the whole group and is not."
        )
    return pins


def _find_workspace_root(start: Path) -> Path | None:
    """Nearest ancestor of `start` (inclusive) holding a gr2 workspace spec, else None.

    prune runs single-repo (cwd/--repo-path) but the stored PR target lives in the
    WORKSPACE spec, so we walk up to find it. No spec found -- a bare repo, or gr2
    used outside a gripspace -- returns None, and the stored-target step is skipped
    so prune keeps working standalone.
    """
    for candidate in (start, *start.parents):
        if (candidate / ".grip" / "workspace_spec.toml").is_file():
            return candidate
    return None


def _configured_target(workspace_root: Path) -> str | None:
    """The gripspace's stored PR target (`[settings].target`), read never written."""
    settings = lane_proto.load_workspace_spec(workspace_root).get("settings", {})
    if not isinstance(settings, dict):
        raise SystemExit("workspace spec [settings] must be a table")
    value = settings.get("target")
    if value is None:
        return None
    if not isinstance(value, str):
        raise SystemExit("workspace setting target must be a string")
    return value


def _toml_basic_string(value: str) -> str:
    """Render one string through the TOML basic-string grammar.

    WorkspaceSpec values are operator-controlled at several call sites. Keeping
    the escaping here makes every value written by ``_write_workspace_spec``
    parseable, rather than relying on each caller to reject a partial set of
    characters.
    """
    if not isinstance(value, str):
        raise TypeError(f"TOML basic string requires str, got {type(value).__name__}")

    escapes = {
        '"': '\\"',
        "\\": "\\\\",
        "\b": "\\b",
        "\t": "\\t",
        "\n": "\\n",
        "\f": "\\f",
        "\r": "\\r",
    }
    rendered: list[str] = ['"']
    for character in value:
        code_point = ord(character)
        if character in escapes:
            rendered.append(escapes[character])
        elif code_point < 0x20 or code_point == 0x7F:
            rendered.append(f"\\u{code_point:04X}")
        elif 0xD800 <= code_point <= 0xDFFF:
            raise ValueError("TOML basic strings cannot contain surrogate code points")
        else:
            rendered.append(character)
    rendered.append('"')
    return "".join(rendered)


def _write_workspace_spec(
    workspace_root: Path,
    repos: list[dict[str, object]],
    default_unit: str,
    *,
    workspace_name: str | None = None,
) -> Path:
    spec_path = _workspace_spec_path(workspace_root)
    emitted_workspace_name = workspace_root.name if workspace_name is None else workspace_name
    lines = [
        f"workspace_name = {_toml_basic_string(emitted_workspace_name)}",
        "",
    ]
    for repo in repos:
        entry = [
            "[[repos]]",
            f"name = {_toml_basic_string(str(repo['name']))}",
            f"path = {_toml_basic_string(str(repo['path']))}",
            f"url = {_toml_basic_string(str(repo['url']))}",
        ]
        # The declaration's extra keys are written only when the repo answered.
        # `detached` is written EXPLICITLY when known, so a reader never has to
        # infer an attached head from a missing key.
        if repo.get("ref"):
            entry.append(f"ref = {_toml_basic_string(str(repo['ref']))}")
        if repo.get("pin"):
            entry.append(f"pin = {_toml_basic_string(str(repo['pin']))}")
        if repo.get("detached") is not None:
            entry.append(f"detached = {'true' if repo['detached'] else 'false'}")
        entry.append("")
        lines.extend(entry)
    lines.extend(
        [
            "[[units]]",
            f"name = {_toml_basic_string(default_unit)}",
            f"path = {_toml_basic_string(f'agents/{default_unit}/home')}",
            "repos = [" + ", ".join(_toml_basic_string(repo["name"]) for repo in repos) + "]",
            "",
        ]
    )
    # ``workspace init`` is the public bootstrap boundary. It writes the spec lane creation reads
    # and makes NO `.grip/.git`: review binds live in the root's own `.git`, and the first bind on a
    # root with no store sets that store up itself, so nothing here is a step the caller must remember.
    spec_path.parent.mkdir(parents=True, exist_ok=True)
    spec_path.write_text("\n".join(lines))
    return spec_path


def _is_scannable_child(child: Path) -> bool:
    """A directory beside the workspace root that could be a member repo.

    ``is_git_repo`` is not the question: when the root is itself a repo, every
    plain directory under it answers ``--is-inside-work-tree`` true on the
    enclosing repo's behalf. Its own toplevel is the question.
    """
    if not child.is_dir():
        return False
    if child.name.startswith(".") or child.name == "agents":
        return False
    return repo_proto.is_own_toplevel(child)


def _root_gitlink_pins(workspace_root: Path) -> dict[str, str]:
    """The root's gitlink pins, for a compat workspace. A full-mode root is refused by name: its entries are
    field-commits, so reading them as pins would report every member as moved."""
    from . import workspace_mode

    try:
        mode = workspace_mode.of_grip_toml(workspace_root, "HEAD")
    except workspace_mode.WorkspaceModeError as exc:
        raise SystemExit(str(exc)) from exc
    if mode == "full":
        raise SystemExit(workspace_mode.full_mode_refusal("the superproject scan", workspace_root))
    return repo_proto.root_gitlink_pins(workspace_root)


def _scan_existing_repos(workspace_root: Path) -> list[dict[str, object]]:
    from collections import Counter

    from . import griplink

    repos: list[dict[str, object]] = []
    adopted: set[str] = set()  # paths whose member took its section name
    # Read once, not per repo: the root's own declarations about its members.
    pins = _root_gitlink_pins(workspace_root)
    declared_refs = repo_proto.root_submodule_branches(workspace_root)
    modules = repo_proto.root_submodule_declarations(workspace_root)
    # The same, as member keys, for the declared-state and declaration lookups: `.gitmodules` may spell a path
    # `./alpha` or `alpha/`.
    pins_by_key = {member_path_key(path): pin for path, pin in pins.items()}
    declared_refs_by_key = {member_path_key(path): ref for path, ref in declared_refs.items()}
    modules_by_key = {member_path_key(path): spec for path, spec in modules.items()}

    if pins:
        # A root that pins members has a KNOWN member set, at ANY depth: the
        # pins ARE the members. A depth-1 directory walk cannot find one at
        # `libs/c`, and the plain directory `libs` beside it answers git
        # truthfully -- from the ENCLOSING repo -- so the walk reported the
        # superproject's own branch, head and pin as though they were a
        # member's, and never reported the member at all.
        candidates = [(path, workspace_root / path) for path in sorted(pins)]
    else:
        candidates = [
            (child.name, child)
            for child in sorted(workspace_root.iterdir())
            if _is_scannable_child(child)
        ]

    for name, child in candidates:
        rel = child.relative_to(workspace_root).as_posix()
        declared = modules_by_key.get(member_path_key(rel), {})
        pinned = pins_by_key.get(member_path_key(rel))
        section = declared.get("name") or ""
        if pinned is not None and griplink.is_member_name(section) and rel == f"{section}.griplink/{griplink.PIN}":
            # A full root's member is its section name (`[submodule "<m>"] path = <m>.griplink/001.2_pin`); the
            # gitlink path is never its name. Only that exact shape, and only a section griplink takes as a member
            # name (the root's remote wrote it, and a name is joined into paths): else the path stays its name.
            name = section
            adopted.add(rel)

        if pinned is not None and not repo_proto.is_own_toplevel(child):
            # A member that is NOT materialized -- the ordinary state after a
            # plain `git clone` without --recurse-submodules, where the member
            # path is an empty directory. Git answers every question asked from
            # inside it about the ENCLOSING superproject, so reading it would
            # record the superproject's own url, branch and head as the
            # member's, and a materialize from that spec would clone the
            # superproject into the member path.
            #
            # The member is still declared by the root, so it is described from
            # `.gitmodules` and the gitlink. Its own state is left UNSAID rather
            # than answered from the enclosing repo: there is no member here to
            # have a state.
            entry: dict[str, object] = {
                "name": name,
                "path": rel,
                "url": repo_proto.resolve_member_url(declared.get("url", ""), workspace_root),
                "pin": pinned,
            }
            if declared.get("branch"):
                entry["ref"] = declared["branch"]
            repos.append(entry)
            continue

        # Bare repositories are DETECTED but NOT ADDED: materialize's validator
        # rejects a bare path as a repo, and a bare upstream beside its clone
        # is a working dev layout that a bare-as-repo scan turns into a refused
        # spec. The init verb names them in its output instead (see
        # workspace_init).
        if not is_git_repo(child):
            continue
        url = remote_origin_url(child)
        repo: dict[str, object] = {
            "name": name,
            "path": rel,
            # A member the root declares but that carries no origin of its own
            # still has a url: the root's declaration. Falling back to it keeps
            # init from advising a `remote add` for a url it already has.
            "url": url or repo_proto.resolve_member_url(
                declared.get("url", ""), workspace_root
            ),
        }
        # What the repo declares: branch of record, pin, detached state. Absent
        # when HEAD is unreadable, so a field the repo cannot answer is left out
        # rather than guessed. The PIN comes from the root's tree when the root
        # pins this path -- the gitlink is the declaration, and a member's own
        # head is where the member is, which is drift and not a declaration.
        repo.update(
            repo_proto.declared_repo_state(
                child,
                pinned=pins_by_key.get(member_path_key(repo["path"])),
                declared_ref=declared_refs_by_key.get(member_path_key(repo["path"])),
            )
        )
        repos.append(repo)

    # A section is not adopted when another member already has that name (`[submodule "other"] path = api` beside
    # `[submodule "api"] path = api.griplink/001.2_pin`): two members named `api` is a spec its own validator refuses.
    # That member keeps its path as its name, as before. Two ADOPTED names cannot collide: an adopted name fixes its
    # path as `<name>.griplink/001.2_pin`, and two members never share a path.
    names = Counter(str(entry["name"]) for entry in repos)
    for entry in repos:
        if entry["path"] in adopted and names[str(entry["name"])] > 1:
            entry["name"] = entry["path"]
    return repos


def _scan_bare_repos(workspace_root: Path) -> list[Path]:
    """Bare repositories directly under the root — named in the init output so
    the stranger knows the dir was seen, but never written into the spec."""
    return [
        child
        for child in sorted(workspace_root.iterdir())
        if child.is_dir()
        and not child.name.startswith(".")
        and child.name != "agents"
        and is_bare_git_repo(child)
    ]


def _bare_note_lines(workspace_root: Path, bare: list[Path]) -> list[str]:
    """One line per bare directory: seen, not added, and what to do instead."""
    if not bare:
        return []
    lines = ["bare repositories detected (not added to the spec):"]
    lines.extend(
        f"- {item.name} is a bare repository; not added. Clone it, or reference it as a url"
        for item in bare
    )
    return lines


def _declared_workspace_topology(
    workspace_root: Path,
) -> tuple[str | None, list[dict[str, str]]]:
    """Lower neutral ``workspace.toml`` repository declarations for gr2.

    This deliberately reads only the fields the existing WorkspaceSpec writer
    accepts. Declarations can carry fields such as ``default_ref`` as well,
    but those do not belong in the WorkspaceSpec emission path.
    """
    topology_path = workspace_root / "workspace.toml"
    if not topology_path.is_file():
        raise SystemExit(f"workspace topology not found: {topology_path}")
    try:
        with topology_path.open("rb") as topology_file:
            document = tomllib.load(topology_file)
    except tomllib.TOMLDecodeError as exc:
        raise SystemExit(f"workspace.toml at {topology_path} is not valid TOML: {exc}") from exc

    workspace_name = document.get("workspace_name")
    if workspace_name is not None and not isinstance(workspace_name, str):
        raise SystemExit("workspace.toml workspace_name must be a string when declared")

    raw_repos = document.get("repos", [])
    if not isinstance(raw_repos, list):
        raise SystemExit("workspace.toml repos must be an array of tables")
    if not raw_repos:
        raise SystemExit("workspace.toml declares no [[repos]] entries")

    repos: list[dict[str, str]] = []
    for index, raw_repo in enumerate(raw_repos):
        if not isinstance(raw_repo, dict):
            raise SystemExit(f"workspace.toml repos[{index}] must be a table")
        key = str(raw_repo.get("key", "<missing key>"))
        for field in ("key", "path", "url"):
            value = raw_repo.get(field)
            if not value:
                raise SystemExit(
                    f"workspace.toml repos[{index}] ({key!r}) is missing {field!r}"
                )
            if not isinstance(value, str):
                raise SystemExit(
                    f"workspace.toml repos[{index}] ({key!r}) must declare {field!r} as a string"
                )
        repos.append(
            {
                "name": str(raw_repo["key"]),
                "path": str(raw_repo["path"]),
                "url": str(raw_repo["url"]),
            }
        )
    return workspace_name, repos


def _exit(code: int) -> None:
    if code != 0:
        raise typer.Exit(code=code)


def _consume_lane_transition(
    outcome: lane_proto.LaneTransitionOutcome | int,
    hook_failures: list[dict] | None = None,
    extra: dict | None = None,
) -> lane_proto.LaneTransitionOutcome | None:
    """Render the state writer's one outcome instead of inferring one in the CLI.

    A failed warn-tier hook is recorded, not absorbed: when hook_failures is
    non-empty the payload's status is "warned" (the string "ok" appears
    nowhere), hook_failures names the hook and its rc, and the same text goes
    to stderr. Exit code stays 0 — warn is the caller's own declaration."""
    if isinstance(outcome, lane_proto.LaneTransitionOutcome):
        payload = {**outcome.as_dict(), **(extra or {})}
        if hook_failures:
            payload["status"] = "warned"
            payload["hook_failures"] = hook_failures
            rendered = json.dumps(payload, indent=2)
            typer.echo(rendered)
            typer.echo(rendered, err=True)
        else:
            payload["hook_failures"] = []
            typer.echo(json.dumps(payload, indent=2))
        _exit(outcome.exit_code)
        return outcome
    _exit(outcome)
    return None


@sync_app.command("status")
def sync_status(
    workspace_root: Optional[Path] = typer.Argument(None),
    dirty_mode: str = typer.Option("block", "--dirty", help="Dirty-state handling: block (stop, the default), stash, or discard"),
    json_output: bool = typer.Option(False, "--json", help="Emit machine-readable JSON"),
) -> None:
    """Inspect workspace-wide sync readiness without mutating any repo state."""
    workspace_root = _resolve_workspace_root(workspace_root)
    plan = syncops.build_sync_plan(workspace_root, dirty_mode=dirty_mode, probe_remotes=True)
    if json_output:
        typer.echo(json.dumps(plan.as_dict(), indent=2))
        return
    typer.echo(syncops.render_sync_plan(plan))


@sync_app.command("run")
def sync_run(
    workspace_root: Optional[Path] = typer.Argument(None),
    dirty_mode: str = typer.Option("block", "--dirty", help="Dirty-state handling: block (stop, the default), stash, or discard"),
    json_output: bool = typer.Option(False, "--json", help="Emit machine-readable JSON"),
) -> None:
    """Execute the current sync plan, stopping on the first blocking runtime failure."""
    workspace_root = _resolve_workspace_root(workspace_root)
    result = syncops.run_sync(workspace_root, dirty_mode=dirty_mode)
    if json_output:
        typer.echo(json.dumps(result.as_dict(), indent=2))
    else:
        typer.echo(syncops.render_sync_result(result))
    if result.status in {"blocked", "failed", "partial_failure"}:
        raise typer.Exit(code=1)


@sync_app.command("wait", hidden=True)
def sync_wait(
    workspace_root: Optional[Path] = typer.Argument(None),
    all_members: bool = typer.Option(False, "--all-members", help="Wait on every member the workspace declares"),
    until: str = typer.Option("any", "--until", help="any: return when one member moves; all: when every member has"),
    timeout: float = typer.Option(1800.0, "--timeout", help="Seconds before giving up (exit 6); names when each unmoved member was last read"),
    interval: float = typer.Option(30.0, "--interval", help="Seconds from the end of one poll to the start of the next (>= 1); a poll starts early enough to end by --timeout"),
) -> None:
    """Wait until any or all members move on their remote: one ls-remote per member per poll. Exit 0 met, 6 timeout, 3 refused, 7 unreadable."""
    from . import sync_wait as sync_wait_ops

    if not all_members:
        typer.echo("refused: name the members to wait on: --all-members", err=True)
        raise typer.Exit(code=sync_wait_ops.EXIT_REFUSED)
    if until not in {"any", "all"}:
        typer.echo(f"refused: --until must be any or all, not {until!r}", err=True)
        raise typer.Exit(code=sync_wait_ops.EXIT_REFUSED)
    workspace_root = _resolve_workspace_root(workspace_root)
    code = sync_wait_ops.wait(workspace_root, until=until, timeout=timeout, interval=interval, echo=typer.echo,
                                 err=lambda line: typer.echo(line, err=True))
    if code:
        raise typer.Exit(code=code)


def _require_superproject(workspace_root: Path) -> None:
    """Refuse ``--from-superproject`` on a root whose tree pins no members.

    The flag's value is that it is the DECLARED entry. The plain verb scans any
    directory of repos and succeeds wherever it finds one, so a user who asked
    for the superproject path and silently got the directory path would have no
    signal that their root is not what they thought it was -- and the two paths
    produce different member SETS, because a declared member that is not
    materialized is still a member while a directory that is not there is not.

    THE GITLINK IS THE DECLARATION, which is git's own rule and therefore ours.
    An earlier version of this function also accepted a ``.gitmodules`` on its
    own, and that was wrong in both directions of the same run: on a root whose
    members are materialized the verb exited 0 and then printed no superproject
    line at all, and on one whose members are not it failed with "no git repos
    found", a message about the wrong problem. ``git submodule status`` and
    ``git submodule init`` both report zero members on such a root -- measured,
    not assumed -- because a ``.gitmodules`` is a lookup table that the tree's
    160000 entries are what actually reference.
    """
    if _root_gitlink_pins(workspace_root):
        return
    if repo_proto.root_submodule_declarations(workspace_root):
        # Name this case when it applies: a user who has a .gitmodules has
        # reason to believe the root declares members, and the sentence has to
        # say why git disagrees rather than leaving them to find out.
        detail = (
            ", though it carries a .gitmodules: a .gitmodules alone declares nothing, "
            "because git resolves members from the tree's 160000 gitlink entries -- "
            "`git submodule status` and `git submodule init` both report none here"
        )
    else:
        detail = " (no gitlink entries in its tree and no .gitmodules)"
    raise SystemExit(
        "workspace init --from-superproject wants a root whose tree pins members, and "
        f"{workspace_root} pins none{detail}. Run `gr2 workspace init` for a plain "
        "directory of repos, or point this verb at the root of a superproject"
    )


def _superproject_report(workspace_root: Path) -> dict[str, int] | None:
    """Superproject facts about a root, or None when it is not one.

    None and ``{"members": 0}`` are deliberately different answers: the first
    says this root is not a superproject, the second would print a claim about
    zero members on every workspace.

    MEMBERSHIP IS THE ROOT'S OWN DECLARATION -- the paths its tree pins with a
    160000 gitlink -- and the STATE is looked up beside it, never the other way
    round. Three earlier versions of this function each lost or invented members
    by deriving membership from something else, and each one is worth naming
    because the shape recurs:

    - from the STATES: a SHA-256 member's detached HEAD read as nothing under a
      40-character test, so the member left the count and the whole line left the
      output; and
    - from a MEMBERSHIP PREDICATE: a DECLARED member that is not MATERIALIZED --
      the ordinary state after `git clone` without ``--recurse-submodules``,
      where the member path is an empty directory -- satisfies no predicate at
      all, because there is no member on disk to satisfy one. The line vanished
      from exactly the root the launch copy leads with; and
    - from the SCAN'S OWN ``pin`` FIELD: ``declared_repo_state`` sets ``pin``
      from the member's HEAD whenever the root pins nothing, so every ordinary
      repo carried a ``pin`` and a plain directory of two repos reported
      ``superproject = true (members: 2 pinned)``. A control caught that one.

    So the declaration is read HERE, from the root, and a declared member that
    is not on disk is counted and named ``not_materialized``: the root declares
    it, which is what makes it a member, and whether its working tree exists yet
    is an observation about the moment.
    """
    pinned = _root_gitlink_pins(workspace_root)
    if not pinned:
        return None

    states: list[str] = []
    for rel in sorted(pinned):
        path = workspace_root / rel
        if repo_proto.is_submodule_member(path):
            states.append(repo_proto.submodule_member_state(path) or "unknown")
        elif repo_proto.is_own_toplevel(path):
            # Materialized, but as its own clone rather than as a submodule:
            # there is no module directory to read a state from, and calling it
            # "not materialized" would be false about a directory plainly there.
            states.append("unknown")
        else:
            states.append("not_materialized")
    return {
        "members": len(states),
        "detached": sum(1 for state in states if state == "detached"),
        "unknown": sum(1 for state in states if state == "unknown"),
        "not_materialized": sum(1 for state in states if state == "not_materialized"),
    }


def _superproject_line(report: dict[str, int]) -> str:
    line = (
        f"superproject = true (members: {report['members']} pinned, "
        f"{report['detached']} detached"
    )
    # Named only when it applies, so the ordinary line is unchanged for every
    # caller that already reads it; a root whose members are not checked out yet
    # is the case the extra clause exists for.
    if report.get("not_materialized"):
        line += f", {report['not_materialized']} not materialized"
    return line + ") -- the root is adopted; its branches and worktree are untouched"


@workspace_app.command("init")
def workspace_init(
    workspace_root: Optional[Path] = typer.Argument(None),
    default_unit: str = typer.Option("default", help="Default owner unit for scanned repos"),
    json_output: bool = typer.Option(False, "--json", help="Emit machine-readable JSON"),
    from_superproject: bool = typer.Option(
        False,
        "--from-superproject",
        help=(
            "Adopt an existing superproject: require that the root declares members, "
            "then read them from .gitmodules and the root's gitlink pins"
        ),
    ),
) -> None:
    """Create a bare workspace_spec.toml by scanning an existing directory of repos."""
    workspace_root = (workspace_root or Path.cwd()).resolve()
    if from_superproject:
        _require_superproject(workspace_root)
    repos = _scan_existing_repos(workspace_root)
    bare = _scan_bare_repos(workspace_root)
    if not repos and not bare:
        raise SystemExit(f"no git repos found to initialize workspace spec under: {workspace_root}")
    if not repos:
        # Bare is all there is: the spec is refused as before, but the output
        # names what the directories are, so "no git repos found" is not a
        # silent non-answer about dirs the stranger can see.
        lines = [f"no git repos found to initialize workspace spec under: {workspace_root}"]
        lines.extend(_bare_note_lines(workspace_root, bare))
        raise SystemExit("\n".join(lines))
    spec_path = _write_workspace_spec(workspace_root, repos, default_unit)
    # A root that is already a superproject is the entry the launch copy leads
    # with ("point gr2 at your existing superproject"), and `repo_count` alone
    # does not say it: the adopted root is the thing, not the member count.
    superproject = _superproject_report(workspace_root)
    payload = {
        "workspace_root": str(workspace_root),
        "spec_path": str(spec_path),
        "repo_count": len(repos),
        "repos": repos,
        "default_unit": default_unit,
        "repos_without_url": [repo["name"] for repo in repos if not repo["url"]],
        "bare_repos_not_added": [item.name for item in bare],
        "superproject": superproject,
    }
    if json_output:
        typer.echo(json.dumps(payload, indent=2))
    else:
        from .read_review import _redact

        lines = [
            "WorkspaceInit",
            f"workspace_root = {workspace_root}",
            f"spec_path = {spec_path}",
            f"default_unit = {default_unit}",
            f"repo_count = {len(repos)}",
        ]
        if superproject is not None:
            lines.append(_superproject_line(superproject))
        lines.append("REPOS")
        lines.extend(f"- {repo['name']}\t{repo['path']}\t{_redact(repo['url'] or '-')}" for repo in repos)
        lines.extend(_bare_note_lines(workspace_root, bare))
        without_url = [repo for repo in repos if not repo["url"]]
        if without_url:
            lines.append("no origin: materialize refuses these repos until a url is set:")
            for repo in without_url:
                lines.append(
                    f"- {repo['name']}: git -C {next_steps._shown(workspace_root / repo['path'])} "
                    "remote add origin <url>"
                )
        typer.echo("\n".join(lines))


@workspace_app.command("init-from-topology", hidden=True)
def workspace_init_from_topology(
    workspace_root: Optional[Path] = typer.Argument(None),
    default_unit: str = typer.Option("default", help="Default owner unit for declared repos"),
    json_output: bool = typer.Option(False, "--json", help="Emit machine-readable JSON"),
) -> None:
    """Create WorkspaceSpec from neutral ``workspace.toml`` repo declarations."""
    workspace_root = (workspace_root or Path.cwd()).resolve()
    workspace_root = workspace_root.resolve()
    workspace_name, repos = _declared_workspace_topology(workspace_root)
    spec_path = _write_workspace_spec(
        workspace_root,
        repos,
        default_unit,
        workspace_name=workspace_name,
    )
    payload = {
        "workspace_root": str(workspace_root),
        "spec_path": str(spec_path),
        "repo_count": len(repos),
        "repos": repos,
        "default_unit": default_unit,
        "source": "workspace.toml",
    }
    if json_output:
        typer.echo(json.dumps(payload, indent=2))
    else:
        from .read_review import _redact

        lines = [
            "WorkspaceInitFromTopology",
            f"workspace_root = {workspace_root}",
            f"spec_path = {spec_path}",
            f"default_unit = {default_unit}",
            f"repo_count = {len(repos)}",
            "source = workspace.toml",
            "REPOS",
        ]
        lines.extend(f"- {repo['name']}\t{repo['path']}\t{_redact(str(repo['url']))}" for repo in repos)
        typer.echo("\n".join(lines))


@workspace_app.command("materialize")
def workspace_materialize(
    workspace_root: Optional[Path] = typer.Argument(None),
    yes: bool = typer.Option(False, "--yes", help="Pre-approve plans with more than 3 operations"),
    manual_hooks: bool = typer.Option(False, "--manual-hooks", help="Also run lifecycle hooks marked when=manual"),
    json_output: bool = typer.Option(False, "--json", help="Emit machine-readable JSON"),
) -> None:
    """Read workspace_spec.toml and apply the current workspace materialization plan."""
    workspace_root = _resolve_workspace_root(workspace_root)
    payload = spec_apply.apply_plan(workspace_root, yes=yes, manual_hooks=manual_hooks,
                                   verb="workspace materialize")
    if json_output:
        typer.echo(json.dumps(payload, indent=2))
    else:
        typer.echo(spec_apply.render_apply_result(payload))


@workspace_app.command("gitinclude", hidden=True)
def workspace_gitinclude(
    workspace_root: Optional[Path] = typer.Argument(None),
    check: bool = typer.Option(False, "--check", help="Report without writing .gitignore"),
    json_output: bool = typer.Option(False, "--json", help="Emit machine-readable JSON"),
) -> None:
    """Compile .gitinclude into the root .gitignore, reporting every refused line.

    Exits non-zero when any line was refused, in both modes. A refused line is
    content the declaration asked to track and that will NOT be tracked, which is
    the silent-drop class this verb exists to make loud, so a run with refusals
    is not a success.
    """
    workspace_root = _resolve_workspace_root(workspace_root)
    declaration_path = workspace_root / ".gitinclude"
    if not declaration_path.is_file():
        typer.echo(f"no .gitinclude at {declaration_path}; nothing to compile")
        raise typer.Exit(code=1)
    text, report = gitinclude.compile_gitignore(
        declaration_path.read_text(encoding="utf-8")
    )
    target = workspace_root / ".gitignore"
    if not check:
        target.write_text(text, encoding="utf-8")
    if json_output:
        typer.echo(json.dumps({
            "written": None if check else str(target),
            "refused": [{"line": r.line, "reason": r.reason} for r in report],
        }, indent=2))
    else:
        typer.echo(f"{'checked' if check else 'wrote'} {target}")
        if report:
            typer.echo("refused (nothing emitted for these):")
            for r in report:
                typer.echo(f"  {r.line}  --  {r.reason}")
    if report:
        raise typer.Exit(code=1)


@workspace_app.command("status")
def workspace_status_cmd(
    workspace_root: Optional[Path] = typer.Argument(None),
    json_output: bool = typer.Option(False, "--json", help="Emit machine-readable JSON"),
) -> None:
    """Show workspace state: gr1-only, gr2-only, coexistence, or none."""
    workspace_root = _resolve_workspace_root(workspace_root)
    payload = migration.workspace_status(workspace_root)
    if json_output:
        typer.echo(json.dumps(payload, indent=2))
    else:
        typer.echo(migration.render_status(payload))


@app.command("footprint")
def footprint_cmd(
    path: Annotated[Path, typer.Argument(help="Workspace root; defaults to the current directory.")] = Path("."),
    json_output: Annotated[bool, typer.Option("--json", help="Emit the rows as one JSON document.")] = False,
) -> None:
    """Lists part of the state gr2 writes for one workspace (not yet all of it). Read-only: writes nothing."""
    from . import grip_cli, inventory

    root = path.resolve()
    if not inventory.is_workspace(root):
        typer.echo(f"gr2 footprint: {root} is not a gr2 workspace", err=True)
        raise typer.Exit(2)
    try:
        rows = inventory.footprint(root)
    except grip_cli.NativeStoreRefusal as exc:
        typer.echo(f"gr2 footprint: {exc}", err=True)
        raise typer.Exit(exc.code)
    typer.echo(json.dumps(inventory.as_json(root, rows)) if json_output else inventory.table(rows))


@app.command("clone")
def clone_cmd(
    address: Annotated[str, typer.Argument(help="Address of the workspace's root repository, as git clone takes it.")],
    folder: Annotated[Optional[Path], typer.Argument(help="Where to put it; defaults to the repository's name.")] = None,
) -> None:
    """Clone a workspace: its root repository, then each member at the commit the root records."""
    from . import grip, root_verbs

    def refuse(text: str, code: int) -> None:
        typer.echo(f"gr2 clone: {text}", err=True)
        raise typer.Exit(code=code)

    if not address or address.startswith("-"):
        refuse("the address must not be empty or start with '-', which git reads as an option", 2)
    if grip.url_has_credentials(address):
        refuse("the address contains credentials or cannot be parsed; take them out and use a credential helper", 4)
    name = _member_name_from_url(address)
    if folder is None and (not name or name.startswith((".", "-"))):
        refuse("the address gives no name for a folder; name one: gr2 clone ADDRESS FOLDER", 2)
    path = (folder or Path(name)).expanduser().resolve()
    if path.exists() and (not path.is_dir() or any(path.iterdir())):
        refuse(f"{path} is already there and is not an empty folder; name another one", 4)
    cloned = gitops.clone("-q", "--", address, str(path))
    if cloned.returncode:
        from .grip_cli import _git_detail

        refuse(f"the root could not be cloned ({_git_detail(cloned)}); nothing else was done", 5)
    root = root_verbs.find(path)
    if root is None and root_verbs._is_store_root(path):
        refuse(f"{path} is cloned, but it is inside the workspace of another root, where its members are not filled; "
               "clone it somewhere outside", 4)
    if root is None or root.path != path:
        refuse(f"{path} is cloned, but it is no gr2 workspace: it has no grip.toml and records no member", 4)
    try:
        _checkout_root(root)
    except typer.Exit as exc:
        if exc.exit_code:
            typer.echo(f"gr2 clone: the root is at {path}, but its members are not all in place; next: "
                       f"cd {shlex.quote(str(path))}, then gr2 checkout", err=True)
        raise
    typer.echo(f"workspace at {path}")


@app.command("status")
def status_cmd() -> None:
    """Show branch, upstream, and working-tree status for this workspace.

    In a workspace root, checking a member's staged change writes a few unreferenced git objects to the root's own
    git; `git gc` prunes them in time."""
    from . import root_verbs

    root = _root_for("status", "git status")
    if root is not None:
        if root.shape == root_verbs.STORE:
            from .grip_cli import grip_status_cmd

            grip_status_cmd(root=root.path, json_output=False)
            return
        found = _griplink_call(root, "status", griplink_mod().status)
        for line in griplink_mod().status_lines(found) + _griplink_call(root, "status", griplink_mod().member_lines):
            typer.echo(line)
        return
    # This is intentionally a route, not a second status implementation: the
    # operational status table already belongs to `repo status`.  `workspace
    # status` answers the different question of which workspace layout exists.
    workspace_root = _resolve_workspace_root()
    try:
        repo_status(workspace_root, spec=None, policy=None, json_output=False)
    except typer.BadParameter as exc:
        # The same refusal and exit code; a directory with no spec that is not a griplink root and not itself a
        # repo (a member checkout) is also told today's step to make it a store.
        is_repo = root_verbs._is_git_root(workspace_root)
        # A griplink root is always itself a repo, so is_repo already withholds the advice there; kept for the wording.
        griplink_root = is_repo and (
            root_verbs._has_stook(workspace_root) or root_verbs._has_griplink_gitlink(workspace_root)
        )
        if griplink_root or is_repo:
            raise
        raise typer.BadParameter(f"{exc.message}. {grip._store_init_advice(workspace_root)}") from exc


@workspace_app.command("convert-clone", hidden=True)
def workspace_convert_clone_cmd(
    path: Path,
    json_output: bool = typer.Option(False, "--json", help="Emit machine-readable JSON"),
) -> None:
    """Convert a linked git worktree at PATH into an own clone, in place.

    Refuses a dirty tree, a symlinked .git, or a path that is not a linked
    worktree at all -- gr does not support worktree-backed repos.
    """
    try:
        receipt = repo_proto.convert_worktree_to_clone(path.resolve())
    except repo_proto.ConvertCloneError as exc:
        typer.echo(f"convert-clone refused: {exc}", err=True)
        raise typer.Exit(code=1) from exc

    if json_output:
        typer.echo(json.dumps(receipt, indent=2))
    else:
        typer.echo(f"Converted {receipt['path']} from a linked worktree to an own clone.")
        typer.echo(f"  branch: {receipt['branch']}")
        typer.echo(f"  head:   {receipt['head_sha']}")
        typer.echo(f"  was linked to: {receipt['old_common_dir']}")


@workspace_app.command("detect-gr1", hidden=True)
def workspace_detect_gr1(
    workspace_root: Optional[Path] = typer.Argument(None),
    json_output: bool = typer.Option(False, "--json", help="Emit machine-readable JSON"),
) -> None:
    """Detect gr1 layout and report repo, reference-repo, and agent counts."""
    workspace_root = _resolve_workspace_root(workspace_root)
    payload = migration.detect_gr1_workspace(workspace_root)
    if json_output:
        typer.echo(json.dumps(payload, indent=2))
    else:
        typer.echo(migration.render_detection(payload))
    if not payload["detected"]:
        raise typer.Exit(code=1)


@workspace_app.command("migrate-gr1", hidden=True)
def workspace_migrate_gr1(
    workspace_root: Optional[Path] = typer.Argument(None),
    force: bool = typer.Option(False, "--force", help="Allow overwrite of an existing .grip/workspace_spec.toml"),
    apply: bool = typer.Option(False, "--apply", help="After migration, validate and apply the spec in one step"),
    json_output: bool = typer.Option(False, "--json", help="Emit machine-readable JSON"),
    unit: Optional[str] = typer.Option(
        None,
        "--unit",
        help="When the gr1 agents manifest puts more than one unit at this root, the one to keep",
    ),
) -> None:
    """Convert an existing gr1 (.gitgrip) workspace into parallel gr2 (.grip) layout.

    Only this root's own unit (and units inside it) are migrated. A unit the gr1 agents manifest
    places beside the root is another desk's root: it is named and not read.
    """
    workspace_root = _resolve_workspace_root(workspace_root)
    payload = migration.migrate_gr1_workspace(workspace_root, force=force, unit=unit)
    if apply:
        issues = spec_apply.validate_spec(workspace_root)
        errors = [i for i in issues if i.level == "error"]
        if errors:
            payload["apply_status"] = "validation_failed"
            payload["validation_errors"] = [i.as_dict() for i in errors]
        else:
            apply_result = spec_apply.apply_plan(workspace_root, yes=True)
            payload["apply_status"] = "applied"
            payload["apply_result"] = apply_result
    if json_output:
        typer.echo(json.dumps(payload, indent=2))
    else:
        typer.echo(migration.render_migration(payload))
        if apply and payload.get("apply_status") == "applied":
            typer.echo("\nWorkspace materialized successfully.")
        elif apply and payload.get("apply_status") == "validation_failed":
            typer.echo(f"\nSpec validation failed: {len(payload.get('validation_errors', []))} error(s).")


@workspace_app.command("retire-gr1", hidden=True)
def workspace_retire_gr1(
    workspace_root: Optional[Path] = typer.Argument(None),
    break_gr1_spawn: bool = typer.Option(
        False,
        "--break-gr1-spawn",
        help="Move .gitgrip even though gr1 spawn state (agents.toml, spawn/) is present",
    ),
    json_output: bool = typer.Option(False, "--json", help="Emit machine-readable JSON"),
) -> None:
    """End coexistence: move .gitgrip aside (never deleted); in this folder, use gr2."""
    workspace_root = _resolve_workspace_root(workspace_root)
    try:
        payload = migration.retire_gr1_workspace(workspace_root, break_gr1_spawn=break_gr1_spawn)
    except migration.RetireGr1Refused as exc:
        typer.echo(f"retire-gr1 refused: {exc}", err=True)
        raise typer.Exit(code=1) from exc
    if json_output:
        typer.echo(json.dumps(payload, indent=2))
    else:
        typer.echo(f"Moved {workspace_root / '.gitgrip'} to {payload['retired_to']}. In this folder, use gr2.")
        typer.echo(f"To undo: {payload['undo']}")


@workspace_app.command("migrate-lane-state", hidden=True)
def workspace_migrate_lane_state(
    workspace_root: Optional[Path] = typer.Argument(None),
    receipt: Path = typer.Option(..., "--receipt", help="New receipt path naming every lane tree the migration moved"),
    json_output: bool = typer.Option(False, "--json", help="Emit machine-readable JSON"),
) -> None:
    """Move legacy agents/<unit>/lanes/<lane>/ trees to .grip/state/lanes/<unit>/<lane>/ once, with a receipt."""
    workspace_root = _resolve_workspace_root(workspace_root)
    payload = migration.migrate_lane_state(workspace_root, receipt_path=receipt)
    if json_output:
        typer.echo(json.dumps(payload, indent=2))
    else:
        count = payload["count"]
        typer.echo(f"Migrated {count} lane tree(s) to .grip/state/lanes/; receipt at {receipt}")
        for row in payload["moved"]:
            typer.echo(f"  {row['source']} -> {row['dest']} ({row['files']} file(s))")


@workspace_app.command("bootstrap-gr1", hidden=True)
def workspace_bootstrap_gr1(
    workspace_root: Optional[Path] = typer.Argument(None),
    json_output: bool = typer.Option(False, "--json", help="Emit machine-readable JSON"),
    regenerate: bool = typer.Option(False, "--regenerate", help="Atomically regenerate an existing generated spec"),
    expected_spec_sha256: Optional[str] = typer.Option(None, "--expected-spec-sha256"),
    receipt: Optional[Path] = typer.Option(None, "--receipt"),
    rollback_receipt: Optional[Path] = typer.Option(None, "--rollback-receipt"),
    expected_current_spec_sha256: Optional[str] = typer.Option(None, "--expected-current-spec-sha256"),
    unit: Optional[str] = typer.Option(
        None,
        "--unit",
        help="When the gr1 agents manifest puts more than one unit at this root, the one to keep",
    ),
) -> None:
    """Compile the canonical gr1 manifest and initialize the gr2 grip store."""
    workspace_root = _resolve_workspace_root(workspace_root)
    if rollback_receipt is not None:
        if regenerate or expected_spec_sha256 is not None:
            raise typer.BadParameter("--rollback-receipt is mutually exclusive with regeneration inputs")
        if expected_current_spec_sha256 is None or receipt is None:
            raise typer.BadParameter("--rollback-receipt requires --expected-current-spec-sha256 and --receipt")
        payload = migration.rollback_gr1_workspace(
            workspace_root,
            rollback_receipt_path=rollback_receipt,
            expected_current_spec_sha256=expected_current_spec_sha256,
            receipt_path=receipt,
        )
    elif regenerate:
        if expected_spec_sha256 is None or receipt is None:
            raise typer.BadParameter("--regenerate requires --expected-spec-sha256 and --receipt")
        payload = migration.regenerate_gr1_workspace(
            workspace_root, expected_spec_sha256=expected_spec_sha256, receipt_path=receipt, unit=unit
        )
    else:
        payload = migration.bootstrap_gr1_workspace(workspace_root, unit=unit)
    if json_output:
        typer.echo(json.dumps(payload, indent=2))
    else:
        # Render each payload by its OWN keys. bootstrap, regenerate and rollback
        # return different schemas (rollback has no manifest_path, regenerate has
        # no repo_count); a fixed key list raised KeyError after a successful
        # mutation, exiting 1 on a completed rollback. Print scalars in order;
        # json-encode nested values so nothing is dropped.
        typer.echo(str(payload.get("schema", "Gr1Bootstrap")))
        for key, value in payload.items():
            if key == "schema":
                continue
            if isinstance(value, (dict, list)):
                value = json.dumps(value)
            typer.echo(f"{key} = {value}")


@spec_app.command("show")
def spec_show(
    workspace_root: Optional[Path] = typer.Argument(None),
    json_output: bool = typer.Option(False, "--json", help="Emit machine-readable JSON"),
) -> None:
    """Show the current workspace spec."""
    workspace_root = _resolve_workspace_root(workspace_root)
    typer.echo(spec_apply.show_spec(workspace_root, json_output=json_output))


@spec_app.command("validate")
def spec_validate(
    workspace_root: Optional[Path] = typer.Argument(None),
    json_output: bool = typer.Option(False, "--json", help="Emit machine-readable JSON"),
) -> None:
    """Validate every spec document this root carries."""
    workspace_root = _resolve_workspace_root(workspace_root)
    # BOTH DOCUMENTS, when both are present. This used to read grip.toml OR the
    # workspace spec, so a root carrying both had exactly one of them checked
    # and a defect in the other validated clean (section 9 step 6's break 17).
    issues = spec_apply.validate_workspace(workspace_root)
    payload = {
        "workspace_root": str(workspace_root),
        "valid": not any(issue.level == "error" for issue in issues),
        "issues": [issue.as_dict() for issue in issues],
    }
    if json_output:
        typer.echo(json.dumps(payload, indent=2))
    else:
        typer.echo(spec_apply.render_validation(issues))
    if not payload["valid"]:
        # 4, not 1: section 5's table has no 1 -- 0 ok, 2 usage, 3 coverage or
        # cleanliness, 4 inconsistent or beta, 5 cannot measure -- and an
        # invalid or beta spec is exactly "refused as inconsistent or beta".
        # The exit code is part of the CLI's surface, so it is asserted.
        raise typer.Exit(code=4)


@app.command("plan", hidden=True)
def workspace_plan(
    workspace_root: Optional[Path] = typer.Argument(None),
    json_output: bool = typer.Option(False, "--json", help="Emit machine-readable JSON"),
) -> None:
    """Build a gr2 execution plan from the workspace spec."""
    workspace_root = _resolve_workspace_root(workspace_root)
    _, operations = spec_apply.build_plan(workspace_root)
    if json_output:
        typer.echo(json.dumps([item.as_dict() for item in operations], indent=2))
    else:
        typer.echo(spec_apply.render_plan(operations))


@app.command("apply", hidden=True)
def workspace_apply(
    workspace_root: Optional[Path] = typer.Argument(None),
    yes: bool = typer.Option(False, "--yes", help="Pre-approve plans with more than 3 operations"),
    manual_hooks: bool = typer.Option(False, "--manual-hooks", help="Also run lifecycle hooks marked when=manual"),
    json_output: bool = typer.Option(False, "--json", help="Emit machine-readable JSON"),
) -> None:
    """Apply the gr2 execution plan."""
    workspace_root = _resolve_workspace_root(workspace_root)
    payload = spec_apply.apply_plan(workspace_root, yes=yes, manual_hooks=manual_hooks)
    if json_output:
        typer.echo(json.dumps(payload, indent=2))
    else:
        typer.echo(spec_apply.render_apply_result(payload))


def _lane_member_branch(target: Path) -> tuple[str, str, str, str, str] | None:
    """(unit, lane, repo key, the lane's branch for it, the ` --repos ...` a new lane for it takes, empty in a native workspace) when `target` is
    inside a repo of a lane of the workspace above it, else None. Every workspace above is asked, not only the nearest: a lane's own checkout
    looks like a workspace root too. Lane docs that cannot be read, or whose fields have the wrong types, are
    skipped: they name no member here. A doc whose load is refused but whose raw repos still hold this repo
    (a `branch_map` the load refuses) is refused outright. `branch_map` is read as the load reads it."""
    top = gitops.run_argv(["git", "rev-parse", "--show-toplevel"], cwd=str(target))
    if top.returncode != 0:
        return None
    repo_top = Path(top.stdout.strip()).resolve()
    for workspace_root in repo_top.parents:
        if _is_workspace_root(workspace_root):
            found = _lane_member_branch_in(workspace_root, repo_top)
            if found is not None:
                return found
    return None


def _lane_member_branch_in(workspace_root: Path, repo_top: Path) -> tuple[str, str, str, str, str] | None:
    for path in lane_proto.iter_lane_files(workspace_root):
        unit, lane_name = path.parent.parent.name, path.parent.name
        try:
            doc = lane_proto.load_lane_doc(workspace_root, unit, lane_name)
            targets = commit_ops._lane_repo_targets(workspace_root, unit, lane_name, doc)
            key = next((str(k) for k, member_root in targets if member_root.resolve() == repo_top), None)
            # As load_lane_doc reads it, so this verb names the branch the load checked.
            branch_map = dict(doc.get("branch_map", {}))
        except (SystemExit, TypeError, AttributeError, ValueError) as exc:
            # The load refused a doc that may still bind this repo: its targets come from the raw doc.
            if _unloadable_lane_doc_holds(workspace_root, unit, lane_name, path, repo_top):
                typer.echo(
                    f"Error: this repo is in lane {unit}/{lane_name}, whose branch_map does not load ({exc}); "
                    f"no branch was created or switched to. Fix that lane doc's branch_map first.",
                    err=True,
                )
                raise typer.Exit(code=2) from None
            continue
        except (commit_ops.CommitError, spec_apply.MaterializationPlanError, OSError, tomllib.TOMLDecodeError):
            continue
        if key is not None:
            # A native workspace lane materializes every member of the selected workspace commit, which can
            # differ from this lane's repos once the store grows: name no --repos there, so lane create takes them all.
            repos = "" if grip._is_native_workspace(workspace_root) else f" --repos {next_steps._shown(key)}"
            return unit, lane_name, key, str(branch_map.get(key) or lane_name), repos
    return None


def _unloadable_lane_doc_holds(workspace_root: Path, unit: str, lane_name: str, path: Path, repo_top: Path) -> bool:
    """Whether a lane doc the load refuses still holds `repo_top`, read from the raw doc's paths alone (every lane
    path helper re-loads the doc, and would refuse it again). A bound lane holds its bound worktree, an absolute path
    only; a materialized lane holds any repo under its checkout_root or under its lane dir. A doc that gives no usable
    path holds nothing."""
    try:
        doc = tomllib.loads(path.read_text())
    except (OSError, tomllib.TOMLDecodeError):
        return False
    roots: list[Path] = []
    if doc.get("lane_kind", "materialized") == "bound":
        worktree = doc.get("bound_worktree")
        if isinstance(worktree, str) and worktree and "\0" not in worktree and Path(worktree).is_absolute():
            return Path(worktree).resolve() == repo_top
        return False
    roots.append(lane_proto.lane_dir(workspace_root, unit, lane_name).resolve())
    checkout_root = doc.get("checkout_root")
    if isinstance(checkout_root, str) and checkout_root:
        try:
            roots.append(spec_apply.canonicalize_workspace_path(workspace_root, checkout_root, field_name="lane.checkout_root"))
        except (spec_apply.MaterializationPlanError, ValueError, OSError):
            pass
    return any(root == repo_top or root in repo_top.parents for root in roots)


def _refuse_branching_a_lane_member(target: Path, name: str) -> None:
    """A lane's branch is lane state (`branch_map`, the recorded fork base): moving one member to another
    branch would leave `lane push` and `pr create` on the old one. Refuse, and name the way out. Switching
    to the lane's own branch is allowed."""
    found = _lane_member_branch(target)
    if found is None:
        return
    unit, lane_name, key, lane_branch, repos = found
    if name == lane_branch:
        return
    typer.echo(
        f"Error: {key} is a repo of lane {next_steps._shown(f'{unit}/{lane_name}')}, whose branch for it is '{lane_branch}'; "
        f"'{name}' was not created or switched to. The lane records its branch and fork base, so work on "
        f"another branch belongs in a new lane: gr2 lane create <workspace> {next_steps._shown(unit)} <lane>{repos} "
        f"--branch {next_steps._shown(name)}",
        err=True,
    )
    raise typer.Exit(code=2)


@app.command("branch")
def branch_cmd(
    name: str,
    base: str | None = typer.Option(
        None,
        "--base",
        "--from",
        "--start-point",
        help="Create (or reset) the branch off this ref instead of current HEAD",
    ),
    repo_path: Path | None = typer.Option(
        None,
        "--repo-path",
        help="Repo to operate on (defaults to cwd; gr2 verbs are single-repo, not gripspace-wide)",
    ),
) -> None:
    """Create or switch to a branch, natively -- no gr1 dependency."""
    target = (repo_path or Path.cwd()).resolve()
    try:
        name_rules.git_ref(name, "branch name")
    except ValueError as exc:
        typer.echo(f"Error: {exc}", err=True)
        raise typer.Exit(code=1) from exc
    try:
        gitops.require_git_repo(target, "branch")
        _refuse_branching_a_lane_member(target, name)
        branch_ops.create_branch(target, name, base=base)
    except (branch_ops.BranchError, gitops.OutsideRepoError, gitops.GitMissingError) as exc:
        typer.echo(f"Error: {exc}", err=True)
        raise typer.Exit(code=1) from exc
    typer.echo(f"Switched to branch '{name}'")


@app.command("change")
def change_cmd(
    branch: str,
    message: str = typer.Option(..., "--message", "-m", help="Commit message for every member"),
    repo_path: List[Path] = typer.Option(
        ...,
        "--repo-path",
        help="A member repo (repeat once per member; written in the order given)",
    ),
) -> None:
    """Branch, stage and commit one change across members; refuses before any write."""
    try:
        name_rules.git_ref(branch, "branch name")
    except ValueError as exc:
        typer.echo(f"Error: {exc}", err=True)
        raise typer.Exit(code=1) from exc
    paths = [p.resolve() for p in repo_path]
    stopped_by = [signal.SIGINT]

    def _on_term(signum, frame):
        stopped_by[0] = signal.SIGTERM
        raise KeyboardInterrupt

    old_term = signal.signal(signal.SIGTERM, _on_term)
    try:
        members = change_ops.change(paths, branch, message)
    except change_ops.ChangeInterrupted as exc:
        typer.echo(f"interrupted: {signal.Signals(stopped_by[0]).name}", err=True)
        typer.echo(f"undone: {', '.join(exc.undone) or 'none'}", err=True)
        if exc.stuck:
            typer.echo(f"NOT undone: {'; '.join(exc.stuck)}", err=True)
        raise typer.Exit(code=128 + stopped_by[0]) from exc
    except change_ops.ChangeUndone as exc:
        typer.echo(f"refused: {exc}", err=True)
        typer.echo(f"undone: {', '.join(exc.undone)}", err=True)
        raise typer.Exit(code=2) from exc
    except change_ops.ChangeRefused as exc:
        typer.echo(f"refused: {exc}", err=True)
        typer.echo("nothing was written", err=True)
        raise typer.Exit(code=2) from exc
    except change_ops.ChangeFailed as exc:
        typer.echo(f"Error: {exc}", err=True)
        raise typer.Exit(code=1) from exc
    finally:
        signal.signal(signal.SIGTERM, old_term)
    for member in members:
        if member.changed:
            typer.echo(f"{member.name}: {branch} {member.head[:7]} ({len(member.entries)} paths)")
        else:
            typer.echo(f"{member.name}: unchanged")


@app.command("update")
def update_cmd(
    into: str = typer.Option(..., "--into", help="The integration branch to merge in, fetched live from --remote"),
    remote: str = typer.Option("origin", "--remote", help="The remote holding both branches"),
    repo_path: Path | None = typer.Option(
        None,
        "--repo-path",
        help="Repo to operate on (defaults to cwd; gr2 verbs are single-repo, not gripspace-wide)",
    ),
) -> None:
    """Bring the pushed branch you are on up to a moved integration branch, with a merge (no review pin needed).

    Fetches --into from --remote and merges its tip into the current branch. Pushes nothing and pins nothing.
    Refuses before anything moves on an --into that is not a plain branch name, such as one with a colon or a
    leading '+' or '-' (bad_into), a --remote that is not a configured remote (bad_remote), a detached head (detached_head), standing on --into itself (same_branch), a
    merge in progress (unresolved_merge), tracked changes (dirty), commits the branch of the same name on --remote
    lacks (unpushed) or has that this one lacks (behind_remote), --into missing on --remote (fetch_failed), and
    untracked files the merge would overwrite (untracked_in_the_way). The configured upstream is not consulted: a
    renamed branch counts as unpushed. Always a merge commit, even under merge.ff=only. A conflict aborts the merge
    and leaves the tree as it was; any other failed merge is aborted too (merge_failed). Prints its JSON receipt on
    stdout.
    Exit 0 done (merged, or already up to date), 2 refused, 3 conflict.
    """
    from . import branch_update

    code, receipt = branch_update.update((repo_path or Path.cwd()), into, remote)
    typer.echo(json.dumps(receipt))
    if receipt["refused"]:
        typer.echo(f"gr2 update: {receipt['refused']}", err=True)
    if code:
        raise typer.Exit(code)


def _workspace_above_cwd():
    """(root Resolved, entered units) for the workspace the current directory is inside, or None when it is inside
    none (a plain repository: `add` behaves as it always did there)."""
    from . import context as ctx_mod

    try:
        root = ctx_mod.resolve_root(None, Path.cwd())
    except ctx_mod.ContextRefused:
        return None
    return root, ctx_mod.entered_units(Path(root.value))


def _refuse_add_at_a_workspace_root_with_a_lane() -> None:
    """`add .` where the repository it would stage is the workspace's OWN root, while a lane is entered: the lane's
    repos are somewhere else, and staging the root's repository there is the mistake this refuses. Standing in a
    lane repo, or any other repository, is untouched."""
    found = _workspace_above_cwd()
    if found is None:
        return
    root, entered = found
    if not entered:
        return
    top = gitops.run_argv(["git", "rev-parse", "--show-toplevel"], cwd=str(Path.cwd()))
    if top.returncode != 0 or Path(top.stdout.strip()).resolve() != Path(root.value).resolve():
        return
    lanes = ", ".join(f"{u}/{n}" for u, n in sorted(entered.items()))
    typer.echo(
        f"Error: {Path.cwd()} is inside the workspace root's own repository, not a lane repo, and a lane is entered ({lanes}). "
        "Nothing was staged. To stage every repo of the entered lane, pass --lane; to stage one repo, "
        "cd into it or pass --repo-path <repo>; to stage the root's own repository on purpose, pass --repo-path .",
        err=True,
    )
    raise typer.Exit(code=2)


def _add_in_lane(paths: list[str], include_bytecode: bool = False) -> None:
    """`add --lane`: stage the paths in EVERY repo of the entered lane. The root, the unit and the lane come from
    the resolver (the workspace above the current directory, the only unit with an entered lane, that unit's
    current lane), each announced on stderr; none of them can be guessed between two candidates."""
    from . import context as ctx_mod

    try:
        root = ctx_mod.resolve_root(None, Path.cwd())
        unit = ctx_mod.resolve_unit(Path(root.value), None)
        lane_item = ctx_mod.resolve_lane(Path(root.value), unit.value)
    except ctx_mod.ContextRefused as exc:
        typer.echo(f"Error: {exc}", err=True)
        raise typer.Exit(code=2) from exc
    ctx_mod.announce({"root": root, "unit": unit, "lane": lane_item}, root=root, quiet=ctx_mod.quiet_from_env())
    workspace_root = Path(root.value).resolve()
    doc = lane_proto.load_lane_doc(workspace_root, unit.value, lane_item.value)
    targets = commit_ops._lane_repo_targets(workspace_root, unit.value, lane_item.value, doc)
    here = Path.cwd().resolve()
    for key, repo_root in targets:
        top = repo_root.resolve()
        if here != top and here.is_relative_to(top):
            # The paths are read at the root of every lane repo; typed from below one, a relative path means a
            # different file (or none) there. Refuse before staging anything rather than stage the wrong one.
            typer.echo(
                f"Error: {here} is a subdirectory of the lane repo {key} ({top}); --lane reads each path from the "
                "root of every lane repo, not from here. Nothing was staged. To stage here, drop --lane (or pass "
                f"--repo-path {next_steps._shown(str(top))}); to stage in every lane repo, run from {top} with paths from that root.",
                err=True,
            )
            raise typer.Exit(code=2)
    failed = False
    for key, repo_root in targets:
        try:
            result = add_ops.stage_files(repo_root, paths, include_bytecode=include_bytecode)
        except (add_ops.AddError, gitops.OutsideRepoError, gitops.GitMissingError) as exc:
            typer.echo(f"{key}: FAILED: {exc}", err=True)
            failed = True
            continue
        typer.echo(
            f"{key}: staged {len(result.staged_files)} path(s): {', '.join(result.staged_files)}"
            if result.staged_files
            else f"{key}: no changes staged for the requested paths"
        )
        if result.skipped_bytecode:
            typer.echo(f"{key}: {add_ops.skip_line(result.skipped_bytecode)}")
    if failed:
        raise typer.Exit(code=1)


# ---- root verbs: the engine is chosen by the shape of the nearest root above (root_verbs) ---------------------------
def _root_for(verb: str, git_word: str):
    """The root a top-level verb acts on, or None outside any root. A refusal (inside a member, a bad
    inside_member value) prints and exits with its code."""
    from . import root_verbs

    try:
        return root_verbs.resolve(verb, git_word)
    except root_verbs.RootVerbRefusal as exc:
        typer.echo(str(exc), err=True)
        raise typer.Exit(code=exc.code) from exc


def _griplink_call(root, verb: str, fn, *args, needs_stook: bool = True, fetch_from: str | None = None,
                  fetch_lenient: bool = False, **kwargs):
    """Run one griplink step on a griplink root; a refusal prints its text and exits with its code. `fetch_from` (the
    verbs that talk to a remote) fetches the gr2 names once from that remote when the root has none."""
    from . import griplink, root_verbs

    try:
        if fetch_from is not None:
            root = root_verbs.fetch_names(root, verb, fetch_from, lenient=fetch_lenient)
        if needs_stook:
            root_verbs.require_stook(root, verb)
        return fn(root.path, *args, **kwargs)
    except (griplink.GriplinkRefusal, root_verbs.RootVerbRefusal) as exc:
        typer.echo(str(exc), err=True)
        raise typer.Exit(code=exc.code) from exc
    except gitops.GitError as exc:
        first = next((ln for ln in str(exc).splitlines() if ln.strip()), "").strip()  # str(exc) masks credentials
        typer.echo(f"gr2 {verb}: git failed: {first}; nothing past that step was written", err=True)
        raise typer.Exit(code=3) from exc


def _griplink_root_or_refuse(verb: str, git_word: str):
    """A verb only a griplink root has: elsewhere it refuses at 4 (a store root) or 2 (no root)."""
    from . import root_verbs

    root = _root_for(verb, git_word)
    if root is None:
        typer.echo(f"gr2 {verb}: no workspace root at or above {Path.cwd()}", err=True)
        raise typer.Exit(code=2)
    if root.shape != root_verbs.GRIPLINK:
        typer.echo(f"gr2 {verb}: this workspace is in an older shape; {verb} needs the full-mode shape; next: "
                   "gr2 migrate, then gr2 " + verb + " again", err=True)
        raise typer.Exit(code=4)
    return root


@app.command("migrate", hidden=True)
def migrate_cmd() -> None:
    """Move this store root to the full-mode (griplink) shape, in place, in one root commit. Refuses, changing
    nothing, when anything is not committed or a member's fact has no home in the new shape. No network, no push."""
    from . import griplink, griplink_migrate, root_verbs

    root = root_verbs.find()
    if root is None:
        typer.echo(f"gr2 migrate: no workspace root at or above {Path.cwd()}", err=True)
        raise typer.Exit(code=2)
    try:
        done = griplink_migrate.migrate(root.path)
    except griplink.GriplinkRefusal as exc:
        typer.echo(str(exc), err=True)
        raise typer.Exit(code=exc.code) from exc
    except gitops.GitError as exc:
        first = next((ln for ln in str(exc).splitlines() if ln.strip()), "").strip()
        typer.echo(f"gr2 migrate: git failed: {first}", err=True)
        raise typer.Exit(code=3) from exc
    if not done["migrated"]:
        typer.echo("gr2 migrate: already in the full-mode shape; nothing to do")
        return
    typer.echo(f"migrated {len(done['members'])} member(s) to the full-mode shape: {done['shadow']} "
               f"(from {done['from']})")


def _member_name_from_url(url: str) -> str:
    base = url.rstrip("/").rsplit("/", 1)[-1].rsplit(":", 1)[-1]
    return base[: -len(".git")] if base.endswith(".git") else base


def _checkout_main_then_members(path: Path) -> dict[str, int]:
    """A plain clone whose remote HEAD named a missing branch has an unborn HEAD: check out main from origin first."""
    from . import root_verbs

    if gitops.run(path, "rev-parse", "-q", "--verify", "HEAD").returncode:
        gitops.out(path, "checkout", "-q", "-b", "main", "--track", root_verbs.ORIGIN_MAIN)
    return griplink_mod().checkout(path)


@app.command("checkout", hidden=True)
def root_checkout_cmd() -> None:
    """Put each member at its pin with its workspace change applied and staged (full mode). On an older-shape store,
    `gr2 store materialize` runs."""
    from . import root_verbs

    root = _root_for("checkout", "git checkout")
    if root is None:
        typer.echo(f"gr2 checkout: no workspace root at or above {Path.cwd()}", err=True)
        raise typer.Exit(code=2)
    _checkout_root(root)


def _checkout_root(root) -> None:
    from . import root_verbs

    if root.shape == root_verbs.STORE:
        from .grip_cli import grip_materialize_cmd

        grip_materialize_cmd(root=root.path, json_output=False)
        return
    applied = _griplink_call(root, "checkout", _checkout_main_then_members, needs_stook=False,
                             fetch_from="origin", fetch_lenient=True)
    for m, n in applied.items():
        typer.echo(f"{m}: at its pin, {n} path(s) of its change applied and staged")


@app.command("promote", hidden=True)
def root_promote_cmd(member: str = typer.Argument(..., help="The member whose workspace change becomes a commit")) -> None:
    """Write a member's workspace change into the member's own git as one commit, and move its pin there."""
    root = _griplink_root_or_refuse("promote", "git commit")
    done = _griplink_call(root, "promote", griplink_mod().promote, member)
    if done["commit"] is None:
        typer.echo(f"{member}: nothing to promote")
    else:
        typer.echo(f"{member}: promoted {done['paths']} path(s) as {done['commit']}; shadow {done['shadow']}")


@app.command("pull", hidden=True)
def root_pull_cmd(remote: str = typer.Option("origin", "--remote", help="The root's remote")) -> None:
    """Fetch the root's remote and merge its shadow (full mode)."""
    root = _griplink_root_or_refuse("pull", "git pull")
    done = _griplink_call(root, "pull", griplink_mod().pull, remote=remote, fetch_from=remote)
    typer.echo(f"pull: {done['how']}; shadow {done['shadow']}")
    for m in done.get("taken_out", ()):
        typer.echo(f"{m}: no longer in the workspace; its folder stays on your disk")
    if done.get("note"):
        typer.echo(done["note"])


@app.command("pin", hidden=True)
def root_pin_cmd(
    member: str = typer.Argument(..., help="The member whose entry is held"),
    record_id: Optional[str] = typer.Option(None, "--record", help="A record of that member instead of the member itself"),
) -> None:
    """Hold an entry at the sha its branch points at now."""
    root = _griplink_root_or_refuse("pin", "git checkout --detach")
    typer.echo(_griplink_call(root, "pin", griplink_mod().pin, member, record_id))


@app.command("follow", hidden=True)
def root_follow_cmd(
    member: str = typer.Argument(..., help="The member whose entry follows its branch again"),
    record_id: Optional[str] = typer.Option(None, "--record", help="A record of that member instead of the member itself"),
) -> None:
    """Make an entry follow its branch again."""
    root = _griplink_root_or_refuse("follow", "git checkout")
    typer.echo(_griplink_call(root, "follow", griplink_mod().follow, member, record_id))


@app.command("record", hidden=True)
def root_record_cmd(
    member: str = typer.Argument(..., help="The member the record names"),
    record_id: str = typer.Argument(..., help="The record's id"),
    text: str = typer.Option("", "--text", "-m", help="The entry's text"),
    kind: str = typer.Option("review", "--kind", help="The entry's kind"),
) -> None:
    """Append to a record's chain under a member, like a commit."""
    root = _griplink_root_or_refuse("record", "git commit")
    typer.echo(_griplink_call(root, "record", griplink_mod().record, member, record_id, text=text, kind=kind))


def griplink_mod():
    from . import griplink

    return griplink


def _refuse_add_of_a_path_inside(root, arg: str) -> None:
    """At a root, `gr2 add <arg>` adds a member by url; an <arg> that is an existing path at or under the root is a
    staging habit (git add), so it refuses at 2 and names where git add belongs. A url, or a path outside the root,
    goes on to add."""
    from . import root_verbs

    try:
        target = (Path.cwd() / arg).resolve()
    except (OSError, RuntimeError, ValueError):
        return
    if not target.exists() or not (target == root.path or root.path in target.parents):
        return
    checkout, shown = root.path, root.path  # where git add belongs: the member checkout holding the path, else the root
    first = target.relative_to(root.path).parts[:1]
    if root.shape == root_verbs.GRIPLINK:
        if first and first[0].endswith(".griplink"):
            shown = root.path / first[0][: -len(".griplink")]
            checkout = root.path / first[0] / griplink_mod().PIN
    else:
        member = root_verbs._member_of(root.path, target if target.is_dir() else target.parent)
        if member:
            checkout = shown = root.path / member
    rel = target.relative_to(checkout).as_posix() if checkout in (target, *target.parents) else "."
    typer.echo(f"gr2 add: {next_steps._shown(arg)} is a path inside this workspace; to stage it: "
               f"git -C {next_steps._shown(str(shown))} add {next_steps._shown(rel)}; gr2 add at a workspace root "
               "takes the url of a new member, and nothing was changed", err=True)
    raise typer.Exit(code=2)


def _root_add(root, args: list[str], ref: str | None = None) -> None:
    """At a root, `gr2 add <url> [<name>]` clones a new member and records it."""
    from . import root_verbs

    if len(args) > 2:
        typer.echo("gr2 add at a workspace root takes <url> [<name>]; to stage paths, use git add inside the member",
                   err=True)
        raise typer.Exit(code=2)
    url = args[0]
    _refuse_add_of_a_path_inside(root, url)
    name = args[1] if len(args) == 2 else _member_name_from_url(url)
    if root.shape == root_verbs.STORE:
        from .grip_cli import grip_add_cmd

        grip_add_cmd(value=f"{name}={url}", ref=ref, root=root.path)
        return
    if ref is not None:
        try:
            name_rules.git_ref(ref, "--ref")
        except ValueError as exc:
            typer.echo(str(exc), err=True)
            raise typer.Exit(code=2) from exc
    shadow = _griplink_call(root, "add", griplink_mod().add, name, url, ref)
    from .read_review import _redact
    typer.echo(f"added {name} at {_redact(url)}; shadow {shadow}")


def _root_commit(root, message: str, *, stage_all: bool, amend: bool) -> None:
    from . import root_verbs

    if amend:
        typer.echo("Error: --amend is a one-repo commit; at a workspace root use git commit --amend inside the member",
                   err=True)
        raise typer.Exit(code=2)
    if root.shape == root_verbs.STORE:
        if stage_all:
            typer.echo("Error: -a/--all is for a full-mode workspace; this store records each member's own commit",
                       err=True)
            raise typer.Exit(code=2)
        from .grip_cli import grip_commit_cmd

        grip_commit_cmd(message=message, root=root.path, json_output=False, allow_rewind=False)
        return
    done = _griplink_call(root, "commit", griplink_mod().commit, message, stage_all=stage_all)
    for m in done["skipped"]:
        typer.echo(f"{m}: no checkout here; skipped")
    for m in done["absent"]:
        typer.echo(griplink_mod().absent_line(m), err=True)
    for m in done["taken_back"]:
        typer.echo(f"{m}: its change is taken back; the workspace holds none for it now")
    moved = ", ".join(done["moved"] + done["root"]) or "names only"
    if set(done["moved"]) - set(done["taken_back"]):
        typer.echo(f"committed {done['shadow']} at the root ({moved}); each member's change stays staged in "
                   "its own git, not committed there")
    else:
        typer.echo(f"committed {done['shadow']} ({moved})")


def _root_push(root, *, root_push: bool, remote: str | None, allow_rewind: bool, private_remote: bool = False,
               to: str | None = None, json_output: bool = False) -> None:
    """gr2 push at a griplink root pushes the root (--root is accepted and changes nothing); an older-shape store
    refuses and keeps gr2 store push. A root found by its gitlink alone refuses in _griplink_call, naming the fetch."""
    from . import root_verbs

    if root.shape == root_verbs.STORE:
        from .grip_cli import _store_advice
        from .read_review import _redact

        elsewhere = "" if remote in (None, "origin") else f" to origin alone, not to {_redact(remote)}"
        typer.echo(f"gr2 push at a workspace root is not available yet; {_store_advice(root.path, 'push')} pushes this "
                   f"store{elsewhere}", err=True)
        raise typer.Exit(code=4)
    if to is not None:
        if remote not in (None, "origin"):
            typer.echo("Error: --to names origin; leave --remote out", err=True)
            raise typer.Exit(code=2)
        _griplink_call(root, "push", griplink_mod().set_remote, to, needs_stook=False, fetch_from="origin", fetch_lenient=True)
    # Spec 13.2 push, amended for 13.8 q2: every root push first sends each member's pin its member remote
    # lacks, so the CLI always asks griplink for the member half.
    done = _griplink_call(root, "push", griplink_mod().push, remote=remote or "origin", allow_rewind=allow_rewind,
                         private_remote=private_remote, push_members=True, fetch_from=remote or "origin", fetch_lenient=True)
    if json_output:
        typer.echo(json.dumps(done))
        return
    name = remote or "origin"
    if not (done["new"] or done["member_remotes"]):
        typer.echo(f"nothing new to push: {name} already holds the root at {done['shadow'][:12]}")
        return
    typer.echo(f"pushed the root to {name}: main at {done['shadow'][:12]}")
    if done["members"]:
        typer.echo(f"{', '.join(done['members'])}: the change travels with the root, not in the member's own repository "
                   "yet (gr2 promote, then gr2 push, puts it there)")
    if done["taken_back"]:
        typer.echo(f"{', '.join(done['taken_back'])}: the change was taken back")
    if done["member_remotes"]:
        typer.echo(f"{', '.join(done['member_remotes'])}: pushed to the member's own repository")
    for m in done["taken_out"]:
        typer.echo(f"{m}: no longer in the workspace")


@app.command("add")
def add_cmd(
    paths: list[str] = typer.Argument(..., help="Paths or pathspecs to stage"),
    repo_path: Path | None = typer.Option(
        None,
        "--repo-path",
        help="Repo to operate on (defaults to cwd; gr2 verbs are single-repo)",
    ),
    lane: bool = typer.Option(
        False,
        "--lane",
        help="Stage in EVERY repo of the entered lane (the workspace, unit and lane are read from where you are)",
    ),
    include_bytecode: bool = typer.Option(
        False,
        "--include-bytecode",
        help="Also stage untracked Python bytecode (__pycache__/, *.pyc, *.pyo), which add skips by default",
    ),
    ref: str | None = typer.Option(
        None,
        "--ref",
        help="At a workspace root, with a url to add: the branch to bring the member in on",
    ),
) -> None:
    """Stage paths in one repository, including tracked deletions.

    Inside a member checkout of a workspace root, use git add there: gr2 add refuses at exit 2 and names the root,
    unless the root's grip.toml sets inside_member = "root". At the root itself, gr2 add <url> [<name>] adds a member.

    Standing inside a lane's repo, `add .` stages that repo. Standing at the workspace root with a lane entered,
    it refuses rather than stage the root's own repository by accident: pass --lane for every repo of the lane,
    or --repo-path for one. Untracked Python bytecode (__pycache__/, *.pyc, *.pyo) is skipped and named in one
    line, on top of git's own ignore rules; tracked bytecode stages as git stages it."""
    if lane and repo_path is not None:
        typer.echo("Error: --lane stages every repo of the lane; do not combine it with --repo-path", err=True)
        raise typer.Exit(code=2)
    root = _root_for("add", "git add") if ref is not None and not lane and repo_path is None else None
    if ref is not None and root is None:
        typer.echo("Error: --ref names the branch of a new member; it goes with gr2 add <url> [<name>] at a workspace "
                   "root", err=True)
        raise typer.Exit(code=2)
    if lane:
        _add_in_lane(paths, include_bytecode)
        return
    if repo_path is None:
        root = root or _root_for("add", "git add")
        if root is not None:
            _root_add(root, paths, ref)
            return
        _refuse_add_at_a_workspace_root_with_a_lane()
    target = (repo_path or Path.cwd()).resolve()
    try:
        gitops.require_git_repo(target, "add")
        read_review.refuse_if_read_only(target, "add")
        result = add_ops.stage_files(target, paths, include_bytecode=include_bytecode)
    except (add_ops.AddError, gitops.OutsideRepoError, gitops.GitMissingError, read_review.ReadReviewError) as exc:
        typer.echo(f"Error: {exc}", err=True)
        raise typer.Exit(code=1) from exc
    if result.staged_files:
        typer.echo(f"Staged {len(result.staged_files)} path(s): {', '.join(result.staged_files)}")
    else:
        typer.echo("No changes staged for the requested paths")
    if result.skipped_bytecode:
        typer.echo(add_ops.skip_line(result.skipped_bytecode))


@app.command("commit")
def commit_cmd(
    message: str = typer.Option(..., "--message", "-m", help="Commit message"),
    amend: bool = typer.Option(False, "--amend", help="Amend the current commit"),
    repo_path: Path | None = typer.Option(
        None,
        "--repo-path",
        help="Repo to operate on (defaults to cwd; single-repo)",
    ),
    workspace_root: Path | None = typer.Option(
        None,
        "--workspace-root",
        help="Lane-aware: commit each repo of a lane in this workspace (requires --owner-unit)",
    ),
    owner_unit: str | None = typer.Option(
        None,
        "--owner-unit",
        help="Lane-aware: the unit whose lane to commit across",
    ),
    lane_name: str | None = typer.Option(
        None,
        "--lane",
        help="Lane-aware: lane name (defaults to the unit's current lane)",
    ),
    stage_all: bool = typer.Option(
        False,
        "-a",
        "--all",
        help="At a full-mode workspace root: stage each member's and the root's own tracked changes first, as git commit -a does",
    ),
) -> None:
    """Create or amend a commit from the staged index.

    Inside a member checkout of a workspace root, use git commit there: gr2 commit refuses at exit 2 and names the
    root, unless the root's grip.toml sets inside_member = "root".

    At a workspace root (outside its members), commits the root: in full mode each member's staged change becomes the next
    commit of its workspace chain; in an older-shape store the member pins are recorded. Elsewhere single-repo
    (cwd or --repo-path). With --workspace-root and --owner-unit, commits each repo of a materialized lane under one
    message (bound lanes stay single-repo).
    """
    lane_mode = workspace_root is not None and owner_unit is not None
    if not lane_mode and repo_path is None and workspace_root is None and owner_unit is None:
        root = _root_for("commit", "git commit")
        if root is not None:
            _root_commit(root, message, stage_all=stage_all, amend=amend)
            return
    if stage_all:
        typer.echo("Error: -a/--all acts on a full-mode workspace root; none is at or above here", err=True)
        raise typer.Exit(code=2)
    if lane_mode and repo_path is not None:
        typer.echo("Error: --repo-path is single-repo; do not combine it with --workspace-root/--owner-unit", err=True)
        raise typer.Exit(code=1)
    if lane_mode:
        try:
            report = commit_ops.commit_lane(
                workspace_root, owner_unit, message, lane_name=lane_name, amend=amend
            )
        except commit_ops.CommitError as exc:
            typer.echo(f"Error: {exc}", err=True)
            raise typer.Exit(code=1) from exc
        for row in report.results:
            if row.status == "committed":
                typer.echo(f"{row.repo}: committed {row.commit_sha}")
            elif row.status == "skipped_empty":
                typer.echo(f"{row.repo}: skipped (empty index)")
            else:
                typer.echo(f"{row.repo}: FAILED — {row.error}")
        if report.any_failed:
            raise typer.Exit(code=1)
        if report.all_skipped:
            # A lane commit that committed NOTHING anywhere must not exit 0:
            # the work is somewhere else, and the sentence says where.
            looked = report.lane_repo_dir or "the lane's repositories"
            message = (
                f"committed nothing: every lane repo was skipped (empty index) in {looked}"
            )
            for repo, paths in sorted(report.staged_elsewhere.items()):
                message += (
                    f"; staged changes found in {' and '.join(paths)}, "
                    "which is not the lane's repo"
                )
            typer.echo(message, err=True)
            raise typer.Exit(code=1)
        return
    target = (repo_path or Path.cwd()).resolve()
    try:
        gitops.require_git_repo(target, "commit")
        read_review.refuse_if_read_only(target, "commit")
        receipt = commit_ops.create_commit(target, message, amend=amend)
    except (commit_ops.CommitError, gitops.OutsideRepoError, gitops.GitMissingError, read_review.ReadReviewError) as exc:
        typer.echo(f"Error: {exc}", err=True)
        raise typer.Exit(code=1) from exc
    action = "Amended" if receipt.amended else "Committed"
    typer.echo(f"{action} {receipt.commit_sha}")


@app.command("push")
def push_cmd(
    remote: str | None = typer.Option(None, "--remote", help="Configured remote to push"),
    set_upstream: bool = typer.Option(False, "--set-upstream", "-u"),
    force_with_lease: bool = typer.Option(
        False,
        "--force-with-lease",
        help="Replace the remote ref only if its observed value still matches",
    ),
    repo_path: Path | None = typer.Option(
        None,
        "--repo-path",
        help="Repo to operate on (defaults to cwd; gr2 verbs are single-repo)",
    ),
    root_push: bool = typer.Option(False, "--root", hidden=True, help="Push the full-mode workspace root (the default)"),
    allow_rewind: bool = typer.Option(
        False, "--allow-rewind", help="At a full-mode workspace root: let a member move back from what the remote "
        "recorded, recorded"
    ),
    private_remote: bool = typer.Option(
        False, "--private-remote", help="At a full-mode workspace root: say that the root's remote is private. The root "
        "holds its members' files, so gr2 push refuses a remote on another host until this clone has said it once"
    ),
    to: str | None = typer.Option(
        None, "--to", metavar="ADDRESS", help="At a full-mode workspace root that has no origin: name it, then push there"
    ),
    json_output: bool = typer.Option(False, "--json", help="At a full-mode workspace root: print the result as JSON"),
) -> None:
    """Push one branch and verify its immutable remote commit.

    At a full-mode workspace root, gr2 push sends each promoted member to its own remote first, then pushes the
    root; if any member is refused, nothing more is pushed and the member is named.

    Inside a member checkout of a workspace root, use git push there: gr2 push refuses at exit 2 and names the
    root, unless the root's grip.toml sets inside_member = "root"."""
    if repo_path is None:
        root = _root_for("push", "git push")
        if root is not None:
            _root_push(root, root_push=root_push, remote=remote, allow_rewind=allow_rewind,
                       private_remote=private_remote, to=to, json_output=json_output)
            return
        from . import root_verbs

        left_behind = root_verbs.shadow_left_behind()
        if left_behind is not None:
            from .grip_cli import _store_advice
            from .read_review import _redact

            advice = f"`{_store_advice(left_behind, 'push')}`"
            way_out = (f"run {advice}, which sends both to origin" if remote in (None, "origin") else
                       f"no gr2 verb sends both to {_redact(remote)}: {advice} sends them to origin alone")
            typer.echo("Error: nothing was pushed: this root keeps its own .grip/workspace_spec.toml and its branch has "
                       f"a shadow, which gr2 push would leave behind; {way_out}", err=True)
            raise typer.Exit(code=4)
    if root_push or allow_rewind or private_remote or to is not None or json_output:
        typer.echo("Error: no full-mode workspace root at or above here", err=True)
        raise typer.Exit(code=2)
    target = (repo_path or Path.cwd()).resolve()
    try:
        read_review.refuse_if_read_only(target, "push")
        receipt = push_ops.push_current_branch(
            target,
            remote=remote,
            set_upstream=set_upstream,
            force_with_lease=force_with_lease,
        )
    except (push_ops.PushError, read_review.ReadReviewError) as exc:
        typer.echo(f"Error: {exc}", err=True)
        raise typer.Exit(code=1) from exc
    typer.echo(
        f"Pushed {receipt.branch} to {receipt.remote} at {receipt.remote_sha} "
        "(remote ref verified)"
    )


@app.command("prune", hidden=True)
def prune_cmd(
    target: str | None = typer.Option(
        None,
        "--target",
        help="Ref to measure merged-ness against (default: the gripspace's stored PR target, then origin/dev, then origin/HEAD, then origin/main)",
    ),
    remote: str = typer.Option(
        "origin",
        "--remote",
        help="Remote whose stored-target/dev/HEAD/main resolve the default --target (ignored when --target is given)",
    ),
    execute: bool = typer.Option(
        False,
        "--execute",
        help="Actually delete the merged branches (default: dry-run, prints what it would delete)",
    ),
    repo_path: Path | None = typer.Option(
        None,
        "--repo-path",
        help="Repo to operate on (defaults to cwd; gr2 verbs are single-repo)",
    ),
) -> None:
    r"""List merged local branches and delete them only with --execute.

    Merged is decided by PATCH-ID (git cherry) then a SQUASH tree check, never by
    containment alone -- so squash- and rebase-merged lane branches, which gr1's
    containment prune leaves behind, are caught. The SQUASH check matches a
    branch's whole diff against a single commit already on the target's
    first-parent line (the shape a squash-merge produces). The per-branch reason
    is labelled in the output: \[patch-id] means the branch's commits are already
    present in the target by patch-id; \[squash] means its combined diff matches
    one target commit.

    Never deletes the current branch, the target, or main/dev, and never touches
    a remote ref. There is no verbose or debug flag -- the default dry-run already
    prints every branch it would delete and why. Cost scales as one `git cherry`
    per local branch, plus (only when a branch is not already patch-id-merged) one
    bounded first-parent scan of the target that is built once and shared across
    branches.

    With no --target, the gripspace's stored \[settings].target (the branch this
    workspace merges into -- an epic branch, say) is preferred over origin/dev.
    prune only READS it; `gr target set` is the only writer. A stale stored target
    (its remote ref absent) is skipped and the report's target line names it.
    """
    target_repo = (repo_path or Path.cwd()).resolve()
    stored_target: str | None = None
    if target is None:
        workspace_root = _find_workspace_root(target_repo)
        if workspace_root is not None:
            stored_target = _configured_target(workspace_root)
    try:
        report = prune_ops.prune(
            target_repo, target=target, remote=remote, stored_target=stored_target, execute=execute
        )
    except prune_ops.PruneError as exc:
        typer.echo(f"Error: {exc}", err=True)
        raise typer.Exit(code=1) from exc
    typer.echo(prune_ops.render_report(report))
    if report.failed:
        raise typer.Exit(code=1)


def _target_workspace_root(repo_path: Path | None) -> tuple[Path, Path]:
    """(start, workspace_root) for a target command, or exit 1 if outside a gripspace."""
    start = (repo_path or Path.cwd()).resolve()
    workspace_root = _find_workspace_root(start)
    if workspace_root is None:
        typer.echo(
            f"Error: no gr2 workspace spec at or above {start}; a stored target needs a "
            f"workspace (run inside a gripspace, or pass --target to prune directly).",
            err=True,
        )
        raise typer.Exit(code=1)
    return start, workspace_root


@target_app.command("set")
def target_set(
    branch: str = typer.Argument(..., help="Branch to store as the PR target, e.g. dev or epic/x"),
    remote: str = typer.Option(
        "origin", "--remote", help="Remote to check <branch> against for the absent-ref warning"
    ),
    repo_path: Path | None = typer.Option(
        None, "--repo-path", help="Repo to check the ref against (defaults to cwd)"
    ),
) -> None:
    """Store <branch> as the gripspace PR target (settings.target).

    Preserves every other spec field (repos, units, an existing merge_method) via
    a full tomllib->tomli_w round-trip; the spec is machine-written, so dropping
    TOML comments in the round-trip is a non-issue. WARNS, never refuses, when
    <remote>/<branch> is absent in the checked clone -- prune tolerates the same
    stale case by skipping the stored step -- so a typo is visible at write time.
    """
    try:
        name_rules.git_ref(branch, "target branch")
    except ValueError as exc:
        typer.echo(f"Error: {exc}", err=True)
        raise typer.Exit(code=1) from exc
    start, workspace_root = _target_workspace_root(repo_path)
    try:
        target_ops.set_target(workspace_root, branch)
    except target_ops.TargetError as exc:
        typer.echo(f"Error: {exc}", err=True)
        raise typer.Exit(code=1) from exc
    typer.echo(f"stored target: {branch}  ({target_ops.spec_path(workspace_root)})")
    # Absent-ref warning (never fatal): check the clone the caller is standing in.
    if is_git_repo(start):
        ref = branch if branch.startswith(f"{remote}/") else f"{remote}/{branch}"
        if not prune_ops._ref_exists(start, ref):
            typer.echo(
                f"warning: {ref} not found in this clone; stored anyway "
                f"(prune skips the stored target until the ref exists)"
            )


@target_app.command("show")
def target_show(
    repo_path: Path | None = typer.Option(
        None, "--repo-path", help="Repo whose workspace spec to read (defaults to cwd)"
    ),
) -> None:
    """Print the stored settings.target, or 'unset'."""
    _start, workspace_root = _target_workspace_root(repo_path)
    try:
        value = target_ops.show_target(workspace_root)
    except target_ops.TargetError as exc:
        typer.echo(f"Error: {exc}", err=True)
        raise typer.Exit(code=1) from exc
    typer.echo(value if value is not None else "unset")


@target_app.command("unset")
def target_unset(
    repo_path: Path | None = typer.Option(
        None, "--repo-path", help="Repo whose workspace spec to edit (defaults to cwd)"
    ),
) -> None:
    """Remove settings.target, preserving every other field."""
    _start, workspace_root = _target_workspace_root(repo_path)
    try:
        removed = target_ops.unset_target(workspace_root)
    except target_ops.TargetError as exc:
        typer.echo(f"Error: {exc}", err=True)
        raise typer.Exit(code=1) from exc
    typer.echo("target unset" if removed else "target was not set")


@exec_app.command("status", hidden=True, cls=RootOptionCommand)
def exec_status(
    workspace_root: Path,
    owner_unit: str,
    lane_name: Optional[str] = typer.Argument(None, help="Lane name. Defaults to the unit's current lane."),
    repos: Optional[str] = typer.Option(None, help="Optional comma-separated repo subset"),
    actor: str = typer.Option("agent:exec-status", help="Actor label for lease conflict evaluation"),
    json_output: bool = typer.Option(False, "--json", help="Emit machine-readable JSON"),
    root: Optional[Path] = ROOT_OPTION,
) -> None:
    """Show lane-aware execution status for a lane."""
    workspace_root = workspace_root.resolve()
    payload = execops.exec_status_payload(workspace_root, owner_unit, lane_name, repos=repos, actor=actor)
    if json_output:
        typer.echo(json.dumps(payload, indent=2))
    else:
        typer.echo(execops.render_exec_status(payload))


_SHELL_OPERATORS = ("&&", "||", "|", ";", ">", "<", "`", "$", "&")


def normalize_single_command_arg(full_command: list[str]) -> list[str]:
    """Normalize `gr2 exec run … <command>`'s command arguments.

    A single QUOTED string ('git rev-parse --show-toplevel') is what people
    type; without a split it reached subprocess as one executable name and
    died in a FileNotFoundError traceback. The single argument is tokenized
    with a punctuation-aware lexer, so a glued operator ('echo a>b') separates
    into tokens the operator check can see, while an operator inside a
    quotation span ("git commit -m 'fix: a|b'") stays inside one token and
    carries no shell intent. The split is KEPT only when the first token
    names something runnable: a relative executable with spaces
    ('./rel tool.sh') lives in each repo's cwd, not the caller's, and a
    Windows-style token's backslashes must reach subprocess intact — when the
    first token is not runnable the argument is returned untouched, which is
    the released behaviour. The multi-argument form is returned untouched.

    Known and fine for alpha: exec runs no shell, so '$HOME' and backticks
    stay literal tokens (the lexer does not expand them); a command that
    wants expansion should be a script, not a one-liner here.

    An unbalanced quote raises ValueError from the lexer; it is caught and
    refused in one sentence (an uncaught ValueError is a traceback). An empty
    or whitespace-only string is a missing command (the raw-argument guard in
    exec_run cannot catch it — the list holds one element).
    """
    if len(full_command) != 1:
        return full_command
    import shlex
    import shutil

    single = full_command[0]
    if not single.strip():
        raise typer.BadParameter("missing command to run")
    try:
        lexer = shlex.shlex(single, posix=(os.name != "nt"), punctuation_chars=True)
        lexer.whitespace_split = True
        tokens = list(lexer)
    except ValueError:
        # An unbalanced quote, or a file name carrying a quote character the
        # lexer reads as a quote (`-- "./it's.sh"`, the file present in each
        # lane repo). The released wheel runs the whole argument as one
        # executable name, so refusing here would break a working spelling.
        # Refuse only when the first whitespace-delimited token names
        # something the caller could actually run: then the quote is
        # genuinely unbalanced and one sentence beats the wheel's
        # FileNotFoundError traceback. Otherwise return untouched.
        if shutil.which(single.split()[0]) is not None:
            raise typer.BadParameter(
                "the command has an unbalanced quote; close the quote, or pass "
                "the tokens after `--`"
            ) from None
        return full_command
    if not tokens:
        raise typer.BadParameter("missing command to run")
    # Keep the split only when the first token names something runnable —
    # resolved by which(), which searches PATH (and, for an absolute or
    # ./-prefixed token, nothing else): a relative path with spaces exists in
    # each REPO's cwd where the command runs, not in the caller's, so
    # existence is checked per-repo by the run itself, not here.
    if shutil.which(tokens[0]) is None:
        return full_command
    if any(token in _SHELL_OPERATORS for token in tokens):
        raise typer.BadParameter(
            "the command arrived as one quoted string containing shell "
            "operators, and gr2 exec runs no shell. Pass the command as "
            "tokens after `--`, e.g. `gr2 exec run <ws> <unit> --actor "
            "<actor> -- git rev-parse --show-toplevel`"
        )
    return tokens


@exec_app.command("run", context_settings={"allow_extra_args": True, "ignore_unknown_options": True}, cls=RootOptionCommand)
def exec_run(
    ctx: typer.Context,
    workspace_root: Path,
    owner_unit: str,
    command: list[str] = typer.Argument(None, help="Command to run inside each selected lane repo"),
    lane_name: Optional[str] = typer.Option(None, "--lane", help="Lane name. Defaults to the unit's current lane."),
    repos: Optional[str] = typer.Option(None, help="Optional comma-separated repo subset"),
    actor: str = typer.Option(..., help="Actor label, e.g. <kind>:<name>"),
    ttl_seconds: int = typer.Option(900, "--ttl-seconds", help="TTL for the temporary exec lease"),
    json_output: bool = typer.Option(False, "--json", help="Emit machine-readable JSON"),
    root: Optional[Path] = ROOT_OPTION,
) -> None:
    """Run a command across the repos in a lane."""
    workspace_root = workspace_root.resolve()
    full_command = list(command or []) + list(ctx.args)
    if not full_command:
        raise typer.BadParameter("missing command to run")
    # A single QUOTED string ('git rev-parse --show-toplevel') is what people
    # type. Without a split it reached subprocess as one executable name and
    # died in a FileNotFoundError traceback (Fathom's lane sounding). The
    # intent of the one-argument form is unambiguous, so split it and let the
    # natural spelling work on the first try. Two measured cases the split must
    # NOT touch: one legitimate token is also exactly one argument (an
    # executable path with spaces runs today), and a Windows-style token whose
    # backslashes POSIX-mode shlex would eat. So the split happens only when
    # the single argument has whitespace AND does not already name something
    # runnable; a no-whitespace token is never touched and gets no operator
    # check. When that string carries shell operators the caller expects shell
    # semantics exec does not provide (it runs no shell), so that case refuses
    # and names the `--` token form. The multi-argument form is untouched.
    full_command = normalize_single_command_arg(full_command)
    payload = execops.run_exec(
        workspace_root,
        owner_unit,
        lane_name,
        actor=actor,
        command=full_command,
        repos=repos,
        ttl_seconds=ttl_seconds,
    )
    if json_output:
        typer.echo(json.dumps(payload, indent=2))
    else:
        typer.echo(execops.render_exec_run(payload))
    if payload.get("status") in {"blocked", "failed"}:
        raise typer.Exit(code=1)


def _repo_status_targets(workspace_root: Path, spec_doc, spec_path: Path, *, spec_given: bool) -> list:
    """The rows `repo status` reads. On a native root with a root commit (and no --spec), the shared rows are the
    members grip.toml names at HEAD, at their paths: the spec a gr1 migration wrote can still name a repository the
    root never took. Unit rows come from the spec as before."""
    from . import grip_cli

    if spec_given:
        return repo_proto.derive_targets(workspace_root, spec_doc)
    return grip_cli.root_targets(workspace_root, spec_doc,
                                 grip_cli.root_shared_repos(workspace_root, "repo status", spec_path))


@repo_app.command("status")
def repo_status(
    workspace_root: Optional[Path] = typer.Argument(None),
    spec: Optional[Path] = typer.Option(None, help="Path to workspace_spec.toml"),
    policy: Optional[Path] = typer.Option(None, help="Optional repo maintenance policy TOML"),
    json_output: bool = typer.Option(False, "--json", help="Emit machine-readable JSON"),
) -> None:
    """Show repo maintenance status without mutating workspace state."""
    workspace_root = _resolve_workspace_root(workspace_root)
    spec_path = (spec or workspace_root / ".grip" / "workspace_spec.toml").resolve()
    if not spec_path.exists():
        # A single-repo path used to traceback FileNotFoundError out of
        # read_workspace_spec; refuse in one sentence instead.
        hint = ""
        try:
            if gitops.is_git_repo(workspace_root) or gitops.is_bare_git_repo(workspace_root):
                hint = " (it is itself a git repository, not a workspace root)"
        except gitops.GitMissingError:
            pass
        raise typer.BadParameter(
            "gr2 repo status wants a workspace root (a directory holding "
            f".grip/workspace_spec.toml), and {workspace_root} has none{hint} "
            "— run it on the workspace, not a repo"
        )
    spec_doc = repo_proto.read_workspace_spec(spec_path)
    policy_doc = repo_proto.read_policy(policy.resolve() if policy else None)
    targets = _repo_status_targets(workspace_root, spec_doc, spec_path, spec_given=spec is not None)

    actions = []
    for target in targets:
        status = repo_proto.inspect_repo(target.path)
        repo_policy = repo_proto.policy_for(target, policy_doc)
        actions.append(repo_proto.classify(target, status, repo_policy))

    # the consent gate: status KEEPS printing the unbound state — unbound
    # and clean never print the same nothing. Members with no hooks table
    # print nothing (nothing is being consented to).
    hook_lines: list[str] = []
    for target in targets:
        if not load_repo_hooks(target.path):
            continue
        key = consent_member_key(workspace_root, target.path, getattr(target, "name", target.path.name))
        state, _record = consent_state(workspace_root, key, target.path)
        if state == "bound":
            continue
        if state == "changed":
            hook_lines.append(
                f"hooks changed since grant {getattr(target, 'name', target.path.name)} "
                f"(sha {hooks_sha(target.path)[:12]}) — re-bind: gr2 hooks trust {next_steps._shown(getattr(target, 'name', target.path.name))}"
            )
        else:
            hook_lines.append(
                f"hooks unbound {getattr(target, 'name', target.path.name)} "
                f"(sha {hooks_sha(target.path)[:12]}) — bind: gr2 hooks trust {next_steps._shown(getattr(target, 'name', target.path.name))}"
            )

    if json_output:
        typer.echo(json.dumps([item.as_dict() for item in actions], indent=2))
    else:
        typer.echo(repo_proto.render_table(actions))
        for line in hook_lines:
            typer.echo(line)


def _contained_member(workspace_root: Path, path: str, member: str) -> str:
    """The member's workspace-relative key, refused unless it is a plain relative path that resolves
    inside the workspace."""
    from .consent import plain_relative_key

    try:
        rel = plain_relative_key(path)
    except ValueError as exc:
        raise SystemExit(f"member '{member}': {exc}") from None
    resolved = (workspace_root / rel).resolve()
    if not resolved.is_relative_to(workspace_root.resolve()):
        raise SystemExit(f"member '{member}' resolves outside the workspace ({resolved}); refused")
    return rel


def _resolve_member_root(workspace_root: Path, member: str) -> tuple[Path, str]:
    """A member argument is a repo NAME from the workspace spec or a
    workspace-relative path. Returns (repo_root, consent_key)."""
    spec_path = workspace_root / ".grip" / "workspace_spec.toml"
    if spec_path.exists():
        try:
            doc = tomllib.loads(spec_path.read_text())
        except (OSError, tomllib.TOMLDecodeError):
            doc = {}
        for repo in doc.get("repos", []):
            if str(repo.get("name", "")) == member and repo.get("path"):
                rel = _contained_member(workspace_root, str(repo["path"]), member)
                root = workspace_root / rel
                if not root.is_dir():
                    raise SystemExit(
                        f"member '{member}' is declared at {rel} but the directory is missing; "
                        "materialize the workspace first"
                    )
                return root, rel
    root = workspace_root / member
    if root.is_dir():
        rel = _contained_member(workspace_root, member, member)
        return workspace_root / rel, rel
    raise SystemExit(
        f"member '{member}' not found: it is neither a workspace spec repo name "
        f"nor a directory under {workspace_root}"
    )


@hooks_app.command("trust")
def hooks_trust(
    member: str = typer.Argument(..., help="Member repo NAME or workspace-relative path"),
    workspace_root: Optional[Path] = typer.Option(None, "--workspace-root", help="Workspace root (default: walk up from cwd)"),
    json_output: bool = typer.Option(False, "--json", help="Emit machine-readable JSON"),
) -> None:
    """BIND member-hook consent: shows everything being consented to first.

    The show block carries the hooks hash, every lifecycle command, every
    projection with its RESOLVED destination and its confinement flags (an
    ESCAPE line names a dest that resolves outside the member tree, under
    any .git, or at an absolute path), and any consent-shaped section the
    table carries (ignored — consent is a local record, never in the table).
    The record is written only when the command completes; a hooks table
    that changes after binding lapses the record by hash.
    """
    ws = _resolve_workspace_root(workspace_root)
    repo_root, key = _resolve_member_root(ws.resolve(), member)
    hooks = load_repo_hooks(repo_root)
    if hooks is None:
        raise SystemExit(f"no .gr2/hooks.toml found in member: {repo_root}")
    state, record = consent_state(ws, key, repo_root)
    lines, escaped_rows = describe_member(ws.resolve(), repo_root, key, hooks)
    # the screen shows every RESOLVED
    # destination; a row that cannot resolve at trust time is refused, not
    # deferred, and the record does not exist (it binds the whole table by
    # hash — there is no partial bind of unseen rows).
    refusals = trust_refusal_rows(hooks, ws.resolve(), repo_root, key)
    for line in lines:
        typer.echo(line)
    if refusals:
        typer.echo("refused at trust time — these rows cannot be resolved for the screen:")
        for row in refusals:
            typer.echo(f"  {row}")
        typer.echo("no consent record written; fix the rows (or make them workspace-deterministic) and re-run")
        raise typer.Exit(code=1)
    if state == "bound" and record is not None:
        typer.echo(f"already bound (granted {record.get('granted_at')}); re-binding refreshes the record")
    consent_rec = write_consent(ws, key, repo_root)
    typer.echo(
        f"bound: {key} sha {consent_rec['hooks_sha'][:12]} "
        f"granted_by {consent_rec['granted_by']} at {consent_rec['granted_at']}"
    )
    # the screen shows, the runtime refuses — a row that carries an ESCAPE
    # flag will be refused when the hook block runs, even though the record
    # binds. Saying so here stops a user consenting to a row that can
    # never apply. The count is per-row (from the screen's flag results),
    # never a string match over lines the member authored.
    if escaped_rows:
        typer.echo(
            f"warning: {len(escaped_rows)} projection row(s) will be refused at run time "
            "(escape flags above); fix or remove the row(s) and re-trust "
            "(the record lapses by hash)"
        )


@hooks_app.command("revoke")
def hooks_revoke(
    member: str = typer.Argument(..., help="Member repo NAME or workspace-relative path"),
    workspace_root: Optional[Path] = typer.Option(None, "--workspace-root", help="Workspace root (default: walk up from cwd)"),
) -> None:
    """Remove the member-hook consent record (the member's hooks stop running)."""
    ws = _resolve_workspace_root(workspace_root)
    repo_root, key = _resolve_member_root(ws.resolve(), member)
    if remove_consent(ws, key):
        typer.echo(f"revoked: {key} (hooks will skip and report until re-bound)")
    else:
        typer.echo(f"no consent record for {key}; nothing to revoke")


@hooks_app.command("status")
def hooks_status(
    workspace_root: Optional[Path] = typer.Option(None, "--workspace-root", help="Workspace root (default: walk up from cwd)"),
    json_output: bool = typer.Option(False, "--json", help="Emit machine-readable JSON"),
) -> None:
    """Per-member hook-consent state: bound / unbound / changed.

    Unbound and clean never print the same nothing: every member whose
    hooks table exists is listed, with its state and hash prefix.
    """
    ws = _resolve_workspace_root(workspace_root)
    spec_path = ws / ".grip" / "workspace_spec.toml"
    doc: dict = {}
    if spec_path.exists():
        try:
            doc = tomllib.loads(spec_path.read_text())
        except (OSError, tomllib.TOMLDecodeError):
            doc = {}
    rows = []
    for repo in doc.get("repos", []):
        name = str(repo.get("name", ""))
        rel = str(repo.get("path", "")).strip("/")
        if not name or not rel:
            continue
        root = ws / rel
        hooks = load_repo_hooks(root) if root.is_dir() else None
        if hooks is None:
            continue
        key = consent_member_key(ws, root, name)
        state, record = consent_state(ws, key, root)
        rows.append(
            {
                "member": name,
                "key": key,
                "state": state,
                "hooks_sha": hooks_sha(root)[:12],
                "granted_at": (record or {}).get("granted_at"),
            }
        )
    if json_output:
        typer.echo(json.dumps(rows, indent=2))
        return
    if not rows:
        typer.echo("no members carry a .gr2/hooks.toml")
        return
    for row in rows:
        if row["state"] == "bound":
            typer.echo(f"hooks bound {row['member']} (sha {row['hooks_sha']}, granted {row['granted_at']})")
        elif row["state"] == "changed":
            typer.echo(f"hooks changed since grant {row['member']} (now sha {row['hooks_sha']}) — re-bind: gr2 hooks trust {next_steps._shown(row['member'])}")
        else:
            typer.echo(f"hooks unbound {row['member']} (sha {row['hooks_sha']}) — bind: gr2 hooks trust {next_steps._shown(row['member'])}")


@hooks_app.command("show")
@repo_app.command("hooks", hidden=True)  # hidden alias, dropped at 2.0 GA
def repo_hooks_show(
    repo_root: Path,
    json_output: bool = typer.Option(False, "--json", help="Emit machine-readable JSON"),
) -> None:
    """Inspect parsed .gr2/hooks.toml for a repo."""
    hooks = load_repo_hooks(repo_root.resolve())
    if hooks is None:
        raise typer.Exit(code=1)
    if json_output:
        typer.echo(json.dumps(hooks.as_dict(), indent=2))
    else:
        typer.echo(json.dumps(hooks.as_dict(), indent=2))


@hooks_app.command("run", cls=RootOptionalCommand)
@repo_app.command("hook-run", hidden=True, cls=RootOptionalCommand)  # hidden alias, dropped at 2.0 GA
def repo_hook_run(
    workspace_root: Path,
    repo_root: Path,
    stage: str = typer.Argument(..., help="Lifecycle stage: on_materialize | on_enter | on_exit"),
    manual: bool = typer.Option(False, "--manual", help="Allow hooks with when=manual to run"),
    first_materialize: bool = typer.Option(False, "--first-materialize", help="Treat this invocation as first materialization"),
    json_output: bool = typer.Option(False, "--json", help="Emit machine-readable JSON"),
    root: Optional[Path] = ROOT_OPTION,
) -> None:
    """Run repo hooks explicitly for one lifecycle stage."""
    workspace_root = workspace_root.resolve()
    repo_root = repo_root.resolve()
    if stage not in {"on_materialize", "on_enter", "on_exit"}:
        raise typer.BadParameter("stage must be one of: on_materialize, on_enter, on_exit")
    hooks = load_repo_hooks(repo_root)
    if hooks is None:
        raise SystemExit(f"no .gr2/hooks.toml found in repo: {repo_root}")
    ctx = _repo_hook_context(workspace_root, repo_root)
    results = run_lifecycle_stage(
        hooks,
        stage,
        ctx,
        repo_dirty=repo_dirty(repo_root),
        first_materialize=first_materialize,
        allow_manual=manual,
    )
    payload = {
        "workspace_root": str(workspace_root),
        "repo_root": str(repo_root),
        "stage": stage,
        "results": [item.as_dict() for item in results],
    }
    if json_output:
        typer.echo(json.dumps(payload, indent=2))
    else:
        typer.echo(json.dumps(payload, indent=2))


@repo_app.command("projection-run", cls=RootOptionalCommand)
def repo_projection_run(
    workspace_root: Path,
    repo_root: Path,
    json_output: bool = typer.Option(False, "--json", help="Emit machine-readable JSON"),
    root: Optional[Path] = ROOT_OPTION,
) -> None:
    """Apply file projections explicitly for one repo."""
    workspace_root = workspace_root.resolve()
    repo_root = repo_root.resolve()
    hooks = load_repo_hooks(repo_root)
    if hooks is None:
        raise SystemExit(f"no .gr2/hooks.toml found in repo: {repo_root}")
    ctx = _repo_hook_context(workspace_root, repo_root)
    results = apply_file_projections(hooks, ctx)
    payload = {
        "workspace_root": str(workspace_root),
        "repo_root": str(repo_root),
        "results": [item.as_dict() for item in results],
    }
    if json_output:
        typer.echo(json.dumps(payload, indent=2))
    else:
        typer.echo(json.dumps(payload, indent=2))


def _lane_carries_a_fork_base(workspace_root: Path, owner_unit: str, lane_name: str) -> bool:
    """True when the lane already carries a recorded fork base.

    The fork base is what separates the two kinds of refusal, and therefore what the
    removal keys on:

    * A refusal that lands BEFORE it is recorded leaves an ORPHAN. Measured on the
      refusal path: a missing source made ``lane create`` exit 1 after writing
      ``lane.toml``, and ``lane enter``, ``lane exit`` and ``exec run`` all accepted the
      leftover; the failure then surfaced at ``exec run`` as "repos missing", two steps
      away from the create that refused, with nothing in between pointing back at it.
    * A refusal that lands AFTER it -- a projection hook that blocks, say -- leaves
      a RECOVERABLE lane, which must survive WITH its fork base so
      ``review create-project`` still succeeds on it.

    The fork base is recorded PER REPO, in the materialization loop, so EXISTENCE is not
    the discriminator: a lane whose later repos never materialized carries a fork base
    for the repos that did, and it is exactly as unusable as one carrying none --
    ``lane enter`` accepts it while ``review create-project`` refuses it as not
    materialized. COVERAGE is the discriminator: every repo the lane document names must
    have a fork base entry.

    Both refuse and both exit non-zero; only the covered lane is something a verb can use.
    """
    try:
        doc = lane_proto.load_lane_doc(workspace_root, owner_unit, lane_name)
    except SystemExit:
        # load_lane_doc refuses a lane that is not on disk; there is nothing to keep,
        # and nothing to remove either.
        return False
    fork_base = doc.get("fork_base") or {}
    repos = doc.get("repos") or []
    return bool(fork_base) and set(repos) <= set(fork_base)


def _remove_lane_artifacts(workspace_root: Path, owner_unit: str, lane_name: str, *, created_lane_file=None, created_checkout_roots=()) -> None:
    """Roll back only the current create's artifacts, never an existing lane."""
    if created_lane_file is None:
        return
    metadata, dev, ino = created_lane_file
    if not metadata.exists() or (metadata.stat().st_dev, metadata.stat().st_ino) != (dev, ino):
        raise RuntimeError("lane metadata changed after create; preserving artifacts")
    for root, root_dev, root_ino in created_checkout_roots:
        if root.exists():
            if (root.stat().st_dev, root.stat().st_ino) != (root_dev, root_ino):
                raise RuntimeError("checkout root changed after create; preserving artifacts")
            rmtree_or_refuse(root)
    rmtree_or_refuse(lane_proto.lane_dir(workspace_root, owner_unit, lane_name))


def _roll_back_refused_checkout(workspace_root: Path, owner_unit: str, lane_name: str, lane_repo_root: Path,
                                materialized_head: str, *, lane_existed: bool, created_lane_file: list,
                                created_checkout_roots: list, source_repo_root: Path, branch: str,
                                branch_existed: bool, head_sha: str) -> list[str]:
    """A refused `review checkout-pr` removes what THIS call made and nothing else: the lane only when the call
    created it and it holds no work (HEAD where materialize left it, nothing in `git status`, no stash), the branch
    only when the call created it and it still names the fetched head (old-value checked). Returns one line each."""
    notes: list[str] = []
    if not lane_existed:
        remove = f"gr2 lane remove {next_steps._shown(str(workspace_root))} {next_steps._shown(owner_unit)} {next_steps._shown(lane_name)}"
        status = git(lane_repo_root, "status", "--porcelain", "--untracked-files=all")
        clean = (git(lane_repo_root, "rev-parse", "HEAD").stdout.strip() == materialized_head
                 and status.returncode == 0 and not status.stdout.strip()
                 and git(lane_repo_root, "rev-parse", "-q", "--verify", "refs/stash").returncode != 0)
        if clean and created_lane_file:
            try:
                _remove_lane_artifacts(workspace_root, owner_unit, lane_name, created_lane_file=created_lane_file,
                                       created_checkout_roots=created_checkout_roots)
                notes.append(f"removed lane {owner_unit}/{lane_name}, which this checkout made")
            except (OSError, RuntimeError, SystemExit) as exc:
                notes.append(f"kept lane {owner_unit}/{lane_name}: {exc}; remove with {remove}")
        else:
            notes.append(f"kept lane {owner_unit}/{lane_name}: it holds work; remove with {remove}")
    if not branch_existed and git(source_repo_root, "update-ref", "-d", f"refs/heads/{branch}", head_sha).returncode == 0:
        notes.append(f"removed branch {next_steps._shown(branch)}, which this checkout made")
    return notes


def _actor_source_payload(items: dict) -> dict[str, str]:
    """`actor_source` for an event whose actor was inferred, so an inferred name cannot read as a typed one;
    a typed `--actor` adds nothing, which keeps the event as it was."""
    actor = items.get("actor")
    return {"actor_source": actor.source} if actor is not None and actor.inferred else {}


def _announce_context(ctx: typer.Context, *, actor: Optional[str] = None, with_actor: bool = False):
    """Announce what the resolver inferred (stderr, one line each) and resolve the actor when the verb
    records one: only from `--actor`, then `GR2_ACTOR`, then `human:<git user.name>` at a terminal, else a
    refusal with exit 4. Returns (the context items, the actor label or None)."""
    from . import context as ctx_mod

    items = dict(ctx.meta.get("gr2.context", {})) if ctx is not None else {}
    actor_value: Optional[str] = None
    if with_actor:
        try:
            item = ctx_mod.resolve_actor(actor)
        except ctx_mod.ActorRefused as exc:
            typer.echo(str(exc), err=True)
            raise typer.Exit(code=4)
        items["actor"] = item
        actor_value = item.value
    ctx_mod.announce(items, root=items.get("root"), quiet=ctx_mod.quiet_from_env())
    return items, actor_value


def _spec_for_lane_create(workspace_root: Path, default_unit: str) -> bool:
    """Lanes are made from the workspace spec. A root made by `store init` holds only grip.toml, whose [[members]]
    already say which repos the workspace is: when the spec derives from them (`spec_apply.derived_spec_doc`) nothing
    is written, so grip.toml stays the one record. Members the derive refuses (one with no origin remote) are still
    written as the spec (one announced stderr line) and the lane is built as usual. With neither a spec nor members there is nothing to build from: refused first, before a
    default is chosen, a remote is asked or a byte is written, in one sentence with the way out."""
    from . import lane_defaults, lane_downstream
    from .spec_apply import derived_spec_doc, workspace_spec_path
    from .workspace_guidance import init_unless_inside_workspace, workspace_init_command

    if workspace_spec_path(workspace_root).is_file():
        return False
    if derived_spec_doc(workspace_root) is not None:
        return False
    members: list[dict[str, object]] = []
    grip_toml = workspace_root / "grip.toml"
    if grip_toml.is_file():
        try:
            raw = lane_downstream._read_toml(grip_toml).get("members", [])
        except lane_downstream.MembersUnreadable as exc:
            raise typer.BadParameter(f"{exc}; fix the file")
        for m in raw:
            if isinstance(m, dict) and isinstance(m.get("name"), str) and m["name"]:
                remotes = m.get("remotes") if isinstance(m.get("remotes"), dict) else {}
                entry: dict[str, object] = {
                    "name": m["name"],
                    "path": m["path"] if isinstance(m.get("path"), str) and m["path"] else m["name"],
                    "url": lane_defaults._text(remotes.get("origin")) or "",
                }
                if lane_defaults._text(m.get("ref")):
                    entry["ref"] = m["ref"]
                members.append(entry)
    if not members:
        typer.echo(
            f"Error: {workspace_root} has no workspace spec ({workspace_spec_path(workspace_root).relative_to(workspace_root)}) "
            "and no grip.toml members, and a lane is made from one of them. "
            + init_unless_inside_workspace(
                workspace_root,
                f"Run {workspace_init_command(workspace_root)} to write the spec from the repos beside it, then create the lane again.")
            + " Nothing was created.",
            err=True,
        )
        raise typer.Exit(code=2)
    _write_workspace_spec(workspace_root, members, default_unit)
    from . import context as ctx_mod

    ctx_mod.announce(
        {"spec": ctx_mod.Resolved("written", f"workspace spec written from the grip.toml members: {', '.join(str(m['name']) for m in members)}")},
        root=workspace_root,
        quiet=ctx_mod.quiet_from_env(),
    )
    return True


def _lane_create_defaults(workspace_root: Path, lane_name: str, repos: Optional[str], branch: Optional[str],
                          bind: Optional[Path], items: dict, *, selected_members: list[dict] | None = None) -> tuple[str, str]:
    """What `lane create` takes from the workspace when it is not told: every repo, and the lane's own name as the
    branch. Each default is announced on stderr like the resolver's (and hushed the same way); a typed value wins
    and prints nothing. The branch default is checked against the remotes before anything is created."""
    from . import context as ctx_mod
    from . import lane_defaults, lane_downstream

    quiet = ctx_mod.quiet_from_env()
    announced: dict[str, ctx_mod.Resolved] = {}
    if repos is None:
        if bind is not None:
            raise typer.BadParameter("--repos is required with --bind (a bound lane is single-repo)")
        try:
            declared = ([lane_defaults.Repo(m["name"], m["remote"], m.get("ref")) for m in selected_members]
                        if selected_members is not None else lane_defaults.workspace_repos(workspace_root, members=False))
        except lane_downstream.MembersUnreadable as exc:
            raise typer.BadParameter(f"{exc}; name the repos with --repos, or fix the file")
        if not declared:
            raise typer.BadParameter(
                f"the workspace spec at {workspace_root} declares no repos, so there is nothing to default to; name them with --repos"
            )
        repos = ",".join(r.name for r in declared)
        authority = "selected workspace commit" if selected_members is not None else "workspace spec"
        announced["repos"] = ctx_mod.Resolved(repos, f"every repo of the {authority}; this makes {len(declared)} clone{'s' if len(declared) != 1 else ''}")
    if bind is None and not branch:
        branch = lane_name
        announced["branch"] = ctx_mod.Resolved(lane_name, "the lane name")
        chosen = {r.strip() for r in repos.split(",") if r.strip()}
        try:
            known = ([lane_defaults.Repo(m["name"], m["remote"], m.get("ref")) for m in selected_members]
                     if selected_members is not None else lane_defaults.workspace_repos(workspace_root))
        except lane_downstream.MembersUnreadable as exc:
            raise typer.BadParameter(f"{exc}; the branch {branch!r} cannot be checked against the remotes, so name the branch with --branch, or fix the file")
        declared = [r for r in known if r.name in chosen]
        result = lane_defaults.check_remote_branch(declared, branch)
        unasked = sorted(chosen - {r.name for r in declared})
        result.not_checked.extend(f"{name} (not declared in the workspace files)" for name in unasked)
        if result.collisions:
            c = result.collisions[0]
            more = f" (and {len(result.collisions) - 1} more repo{'s' if len(result.collisions) > 2 else ''})" if len(result.collisions) > 1 else ""
            raise typer.BadParameter(
                f"the branch {branch!r} already exists on {c.repo}'s remote at {c.remote_tip[:12]}{more}, which is not the tip of {c.base_ref} "
                f"({c.base_tip[:12]}), so it is work that is already pushed. Two readings: to continue that work, "
                f"pass --branch {next_steps._shown(branch)} to use the existing branch (the lane starts at its remote tip and tracks it); "
                f"to start something new, pick another lane name."
            )
        if result.not_checked:  # a skipped SAFETY check is not information to hush
            print(f"gr2: branch {branch!r} was not checked against the remote for: {'; '.join(result.not_checked)}", file=sys.stderr)
    if announced:
        ctx_mod.announce(announced, root=items.get("root"), quiet=quiet)
    return repos, branch or ""


def _refuse_unusable_lane_names(lane_name: str, branch: Optional[str]) -> None:
    """Refuse a lane name or --branch value git cannot hold as a ref, before the lane lock, the spec or a clone is
    written. --branch is one name for every repo, or repo=branch pairs separated by commas; each branch is checked
    as the mapping parser will read it (an item's surrounding space is layout, not part of the name)."""
    try:
        name_rules.git_ref(lane_name, "lane name")
        if branch is not None:   # a typed empty --branch is refused, not read as "omitted"
            if "=" in branch:
                for item in branch.split(","):
                    if "=" in item:   # an item without one is the mapping parser's own refusal
                        name_rules.git_ref(item.split("=", 1)[1].strip(), "branch name")
            else:
                name_rules.git_ref(branch, "branch name")
    except ValueError as exc:
        raise typer.BadParameter(str(exc)) from exc


@lane_app.command("create", cls=ContextCommand)
def lane_create(
    workspace_root: Path,
    owner_unit: str,
    lane_name: str,
    repos: Optional[str] = typer.Option(None, help="Comma-separated repo names. Omitted: every repo of the workspace (required with --bind)"),
    branch: Optional[str] = typer.Option(None, help="Default branch or repo=branch mappings. Omitted: the lane name (ignored with --bind, where the branch is read from the bound worktree)"),
    lane_type: str = typer.Option("feature", "--type", help="Lane type"),
    source: str = typer.Option("manual", help="Creation source label"),
    command: list[str] = typer.Option(None, "--command", help="Default command for the lane"),
    manual_hooks: bool = typer.Option(False, "--manual-hooks", help="Also run lifecycle hooks marked when=manual during lane materialization"),
    bind: Optional[Path] = typer.Option(None, "--bind", help="Bind the lane to an EXISTING clean, non-detached single-repo worktree instead of materializing a fresh clone. The receipt is stamped lane_kind=bound."),
    workspace_commit: Annotated[Optional[str], typer.Option("--workspace-commit", help="Native workspace commit to materialize. Omitted: current root HEAD.")] = None,
    at_pin: bool = typer.Option(False, "--at-pin", help="A branch new to the remote starts at the live tip of its target, or at the declared pin when that tip cannot be read; with --at-pin it starts at the declared pin instead. A local branch of that name holding unpushed work starts at that work either way."),
    root: Optional[Path] = ROOT_OPTION,
    unit: Optional[str] = typer.Option(None, "--unit", help="The unit. Same as the UNIT argument; give one or the other."),
    ctx: typer.Context = None,  # type: ignore[assignment]
) -> None:
    """Create a lane and materialize its repos.

    A materialized lane clones each repo and records the fork base (the point it
    forked from its integration branch) — the base a review measures from. Once you
    have committed work in the lane, `review create-project <workspace> <owner>
    <lane>` pins each repo at that fork base .. head and prints the gr:<sha> for
    `review open-project`. A `--bind` lane owns no clone and is single-repo.
    """
    items, _ = _announce_context(ctx)
    workspace_root = workspace_root.resolve()
    _refuse_unusable_lane_names(lane_name, branch if bind is None else None)
    from .spec_apply import workspace_spec_path
    from . import grip_cli

    selected_members = None
    selected_commit = None
    native_root = gitops.repo_path_state(workspace_root) == "repo_root" and (workspace_root / "grip.toml").is_file()
    if workspace_commit is not None and (bind is not None or not native_root):
        raise typer.BadParameter("--workspace-commit requires a native materialized workspace lane")
    at_pin = at_pin is True  # a direct Python call gets the typer.Option default, which is truthy
    if at_pin and bind is not None:
        raise typer.BadParameter("--at-pin starts a materialized lane branch; --bind materializes nothing")
    if bind is None and native_root:
        resolved = git(workspace_root, "rev-parse", "--verify", f"{workspace_commit or 'HEAD'}^{{commit}}")
        if resolved.returncode:
            raise typer.BadParameter("cannot resolve selected native workspace commit; record the workspace with gr2 store commit --message MESSAGE, or name an existing --workspace-commit")
        selected_commit = resolved.stdout.strip()
        try:
            selected_members = grip_cli._native_members(workspace_root, selected_commit)
        except grip_cli.NativeStoreRefusal as exc:
            typer.echo(str(exc), err=True)
            raise typer.Exit(code=exc.code)
        selected_names = [m["name"] for m in selected_members]
        if repos is not None and set(r.strip() for r in repos.split(",")) != set(selected_names):
            raise typer.BadParameter("a native workspace lane materializes the complete selected member set")

    spec_path = workspace_spec_path(workspace_root)
    spec_parent_existed = spec_path.parent.exists()
    wrote_spec = _spec_for_lane_create(workspace_root, owner_unit)
    try:
        repos, branch = _lane_create_defaults(workspace_root, lane_name, repos, branch, bind, items, selected_members=selected_members)
        selected_spec = None
        if selected_members is not None:
            selected_spec = dict(lane_proto.load_workspace_spec(workspace_root))
            selected_spec["repos"] = [{"name": m["name"], "path": m["path"], "url": m["remote"], "ref": m.get("ref", "main")} for m in selected_members]
        ns = SimpleNamespace(
            workspace_root=workspace_root,
            owner_unit=owner_unit,
            lane_name=lane_name,
            repos=repos,
            branch=branch or "",
            type=lane_type,
            source=source,
            default_commands=command or [],
            bind=str(bind) if bind is not None else None,
            workspace_spec=selected_spec,
            defer_checkout_paths=selected_commit is not None,
        )
        _exit(lane_proto.create_lane(ns))
        created_checkout_roots: list = []
        # A bound lane owns no clone: skip materialization. The branch_map for the
        # event comes from the lane document create_lane just wrote (derived from the
        # bound worktree), not from the --branch arg, which --bind ignores.
        if bind is None:
            try:
                _materialize_lane_repos(workspace_root, owner_unit, lane_name, manual_hooks=manual_hooks, created_checkout_roots=created_checkout_roots, created_lane_file=getattr(ns, "created_lane_file", None), workspace_commit=selected_commit, at_pin=at_pin, say_start=True)
            except BaseException as primary:
                if getattr(primary, "gr2_workspace_part_applied", None) is not None:
                    # The native owner has already detached the root and may
                    # have materialized children. Do not erase this partial lane
                    # just because fork-base recording has not begun yet.
                    try:
                        primary.add_note(
                            f"partial native lane preserved at {lane_proto.lane_checkout_root(workspace_root, owner_unit, lane_name)}"
                        )
                    except Exception:
                        pass
                    raise
                # BaseException and not Exception, deliberately: the refusal this guards
                # against is a SystemExit, which is not an Exception and would sail past a
                # narrower clause, leaving exactly the orphan this exists to prevent.
                #
                # ...but only when the refusal left nothing usable. A blocked projection hook
                # refuses AFTER the fork base is recorded, and that lane is recoverable by
                # design -- `review create-project` must still succeed on it -- so the fork
                # base, not the position of the raise, decides.
                try:
                    has_fork_base = _lane_carries_a_fork_base(workspace_root, owner_unit, lane_name)
                except BaseException as secondary:
                    primary.add_note(f"lane recovery check failed, artifacts preserved: {secondary!r}")
                    raise primary
                if not has_fork_base:
                    try:
                        _remove_lane_artifacts(workspace_root, owner_unit, lane_name,
                            created_lane_file=getattr(ns, "created_lane_file", None),
                            created_checkout_roots=created_checkout_roots)
                    except BaseException as secondary:
                        primary.add_note(f"lane create cleanup failed, artifacts preserved: {secondary!r}")
                else:
                    # The kept path must be LEGIBLE, not silent. A user who sees "create
                    # failed" and later finds the lane on disk would otherwise read it as the
                    # very orphan this change exists to prevent. So the message says the lane
                    # was KEPT, why it is recoverable, and both ways forward. It names no
                    # removal verb because none exists: `lane` has create/enter/resolve/exit/
                    # current/bind and nothing that removes one, and a message that names a
                    # command a user cannot run is worse than one that names the path.
                    lane_root = lane_proto.lane_dir(workspace_root, owner_unit, lane_name)
                    typer.echo(
                        f"lane create: the lane {next_steps._shown(f'{owner_unit}/{lane_name}')} was KEPT because its fork "
                        f"base is recorded, so it is recoverable.\n"
                        f"  continue with it: gr2 review create-project {next_steps._shown(str(workspace_root))} "
                        f"{next_steps._shown(owner_unit)} {next_steps._shown(lane_name)}\n"
                        f"  metadata:         {lane_root}\n"
                        f"  checkout:         {lane_proto.lane_checkout_root(workspace_root, owner_unit, lane_name)}\n"
                        f"  removal needs both paths (no lane-removal verb exists yet)",
                        err=True,
                    )
                raise
        if selected_commit is not None:
            lane_proto.print_lane_repo_paths(workspace_root, owner_unit, lane_name)
        repo_list = [r.strip() for r in repos.split(",")]
        # The event payload carries lane_kind (and bound_worktree for a bound lane)
        # so an event-stream consumer can tell a bound lane from a materialized one
        # without a second read of lane.toml.
        lane_kind = "materialized"
        bound_worktree_payload: Optional[str] = None
        if bind is not None:
            doc = tomllib.loads(lane_proto.lane_file(workspace_root, owner_unit, lane_name).read_text())
            branch_map = doc.get("branch_map", {})
            lane_kind = doc.get("lane_kind", "bound")
            bound_worktree_payload = doc.get("bound_worktree")
        else:
            branch_map = {}
            for part in (branch or "").split(","):
                if "=" in part:
                    k, v = part.split("=", 1)
                    branch_map[k.strip()] = v.strip()
                else:
                    for r in repo_list:
                        branch_map[r] = part.strip()
        payload: dict[str, object] = {
            "lane_name": lane_name,
            "lane_type": lane_type,
            "lane_kind": lane_kind,
            "repos": repo_list,
            "branch_map": branch_map,
        }
        if bound_worktree_payload is not None:
            payload["bound_worktree"] = bound_worktree_payload
        emit_after_outcome(
            event_type=EventType.LANE_CREATED,
            workspace_root=workspace_root,
            actor=source,
            owner_unit=owner_unit,
            payload=payload,
        )
    finally:
        # Only roll back our bootstrap when no usable lane remains. Existing specs
        # and lanes kept after a recoverable materialization refusal stay intact.
        if wrote_spec and not lane_proto.lane_file(workspace_root, owner_unit, lane_name).is_file():
            spec_path.unlink(missing_ok=True)
            if not spec_parent_existed and not any(spec_path.parent.iterdir()):
                spec_path.parent.rmdir()


@lane_app.command("enter", cls=ContextCommand)
def lane_enter(
    workspace_root: Path,
    owner_unit: str,
    lane_name: str,
    actor: Optional[str] = typer.Option(None, help="Actor label, e.g. <kind>:<name>. Defaults to GR2_ACTOR, then human:<git user.name> at a terminal."),
    notify_channel: bool = typer.Option(False, "--notify-channel"),
    recall: bool = typer.Option(False, "--recall"),
    manual_hooks: bool = typer.Option(False, "--manual-hooks", help="Also run lifecycle hooks marked when=manual"),
    root: Optional[Path] = ROOT_OPTION,
    unit: Optional[str] = typer.Option(None, "--unit", help="The unit. Same as the UNIT argument; give one or the other."),
    ctx: typer.Context = None,  # type: ignore[assignment]
) -> None:
    """Enter a lane and optionally emit channel/recall-compatible events."""
    items, actor = _announce_context(ctx, actor=actor, with_actor=True)
    workspace_root = workspace_root.resolve()
    unresolved = failures.unresolved_lane_failure(workspace_root, owner_unit, lane_name)
    if unresolved:
        typer.echo(
            json.dumps(
                {
                    "status": "blocked",
                    "code": "unresolved_failure_marker",
                    "operation_id": unresolved["operation_id"],
                    "lane_name": lane_name,
                },
                indent=2,
            )
        )
        raise typer.Exit(code=1)
    try:
        enter_results = _run_lane_stage(workspace_root, owner_unit, lane_name, "on_enter", manual_hooks=manual_hooks)
    except HookRuntimeError as exc:
        payload = exc.payload
        repo_name = Path(str(payload.get("cwd", ""))).name or lane_name
        event = failures.write_failure_marker(
            workspace_root,
            operation="lane.enter",
            stage=str(payload.get("stage", "on_enter")),
            hook_name=str(payload.get("hook", payload.get("name", "unknown"))),
            repo=repo_name,
            owner_unit=owner_unit,
            lane_name=lane_name,
            partial_state={},
            event_id=None,
        )
        typer.echo(json.dumps(event, indent=2))
        raise typer.Exit(code=1)
    ns = SimpleNamespace(
        workspace_root=workspace_root,
        owner_unit=owner_unit,
        lane_name=lane_name,
        actor=actor,
        notify_channel=notify_channel,
        recall=recall,
    )
    outcome = _consume_lane_transition(
        lane_proto.enter_lane(ns), _hook_failures_from(enter_results)
    )
    lane_doc = lane_proto.load_lane_doc(workspace_root, owner_unit, lane_name)
    emit_after_outcome(
        event_type=EventType.LANE_ENTERED,
        workspace_root=workspace_root,
        actor=actor,
        owner_unit=owner_unit,
        payload={
            "lane_name": outcome.current_lane if outcome else lane_name,
            "lane_type": lane_doc.get("type", "feature"),
            "repos": lane_doc.get("repos", []),
            **_actor_source_payload(items),
        },
    )


@lane_app.command("resolve", hidden=True, cls=ContextCommand)
def lane_resolve(
    workspace_root: Path,
    owner_unit: str,
    operation_id: str,
    actor: Optional[str] = typer.Option(None, help="Actor label, e.g. <kind>:<name>. Defaults to GR2_ACTOR, then human:<git user.name> at a terminal."),
    resolution: str = typer.Option(..., help="Resolution note: retry | skip | escalate"),
    json_output: bool = typer.Option(False, "--json", help="Emit machine-readable JSON"),
    root: Optional[Path] = ROOT_OPTION,
    unit: Optional[str] = typer.Option(None, "--unit", help="The unit. Same as the UNIT argument; give one or the other."),
    ctx: typer.Context = None,  # type: ignore[assignment]
) -> None:
    """Resolve a blocking failure marker for a lane-scoped operation."""
    _items, actor = _announce_context(ctx, actor=actor, with_actor=True)
    workspace_root = workspace_root.resolve()
    payload = failures.resolve_failure_marker(
        workspace_root,
        operation_id=operation_id,
        resolved_by=actor,
        resolution=resolution,
        owner_unit=owner_unit,
    )
    if json_output:
        typer.echo(json.dumps(payload, indent=2))
    else:
        typer.echo(json.dumps(payload, indent=2))


def _refuse_exit_json(refusal: str, owner_unit: str, lane_name: str, dirty: list, stashed: list) -> NoReturn:
    """A refused lane exit still prints its receipt: the lane stays entered, the repos holding work
    are named, and any stash this call already made is listed with its restore command."""
    typer.echo(json.dumps({
        "status": "refused", "action": "exit", "refusal": refusal, "owner_unit": owner_unit,
        "current_lane": lane_name, "dirty": [{"repo": name, "path": str(path)} for name, path in dirty],
        "stashed": stashed,
    }, indent=2))
    raise typer.Exit(code=2)


@lane_app.command("exit", cls=ContextCommand)
def lane_exit(
    workspace_root: Path,
    owner_unit: str,
    actor: Optional[str] = typer.Option(None, help="Actor label, e.g. <kind>:<name>. Defaults to GR2_ACTOR, then human:<git user.name> at a terminal."),
    notify_channel: bool = typer.Option(False, "--notify-channel"),
    recall: bool = typer.Option(False, "--recall"),
    manual_hooks: bool = typer.Option(False, "--manual-hooks", help="Also run lifecycle hooks marked when=manual"),
    dirty_mode: str = typer.Option("block", "--dirty", help="Uncommitted work in the lane: block (refuse, the default) or stash (stash it and name the stash)"),
    root: Optional[Path] = ROOT_OPTION,
    unit: Optional[str] = typer.Option(None, "--unit", help="The unit. Same as the UNIT argument; give one or the other."),
    ctx: typer.Context = None,  # type: ignore[assignment]
) -> None:
    """Exit the current lane for a unit.

    A lane with uncommitted work (staged, unstaged or untracked) is refused unless --dirty stash
    is given; a stash made here is named in the output with the command that restores it."""
    items, actor = _announce_context(ctx, actor=actor, with_actor=True)
    workspace_root = workspace_root.resolve()
    current_doc = lane_proto.require_current_lane(workspace_root, owner_unit)
    lane_name = current_doc["lane_name"]
    lane_doc = lane_proto.load_lane_doc(workspace_root, owner_unit, lane_name)
    if dirty_mode not in ("block", "stash"):
        typer.echo(f"refused: --dirty must be block or stash, not {dirty_mode!r}", err=True)
        _refuse_exit_json("unknown_dirty_mode", owner_unit, lane_name, [], [])
    lane_repos = [(name, _lane_repo_root(workspace_root, owner_unit, lane_name, name))
                  for name in lane_doc.get("repos", [])]
    dirty = [(name, path) for name, path in lane_repos if path.exists() and repo_dirty(path)]
    if dirty and dirty_mode == "block":
        for name, path in dirty:
            typer.echo(f"refused: lane_has_uncommitted_work: {name} ({path})", err=True)
        typer.echo(f"commit or discard the work first, or stash it in each repo with: "
                   f"gr2 lane exit {shlex.quote(str(workspace_root))} {shlex.quote(owner_unit)} --dirty stash; "
                   f"the lane {owner_unit}/{lane_name} is still entered", err=True)
        _refuse_exit_json("lane_has_uncommitted_work", owner_unit, lane_name, dirty, [])
    stashed_repos: list[str] = []
    stashed: list[dict[str, str]] = []
    try:
        for name, path in dirty:
            stash_if_dirty(path, f"gr2 exit {owner_unit}/{lane_name}")
            stashed_repos.append(name)
            sha = git(path, "rev-parse", "stash@{0}").stdout.strip()
            # Bound to this stash by its sha, and keeping the index: a later stash cannot redirect
            # it, and the stash entry stays until the user drops it.
            restore = f"git -C {shlex.quote(str(path))} stash apply --index {sha}"
            stashed.append({"repo": name, "path": str(path), "stash": sha, "restore": restore})
            typer.echo(f"stashed uncommitted work in {name} as {sha}; restore it with: {restore}", err=True)
        exit_results = _run_lane_stage(workspace_root, owner_unit, lane_name, "on_exit", manual_hooks=manual_hooks)
    except SystemExit as exc:
        # A stash or an on_exit hook refused after earlier work may already have been stashed:
        # the lane stays entered and the receipt still names every stash this call made, and every
        # member that still holds uncommitted work.
        typer.echo(f"refused: {exc}; the lane {owner_unit}/{lane_name} is still entered", err=True)
        still_dirty = [(name, path) for name, path in lane_repos if path.exists() and repo_dirty(path)]
        for name, path in still_dirty:
            typer.echo(f"still holds uncommitted work: {name} ({path})", err=True)
        _refuse_exit_json("exit_step_failed", owner_unit, lane_name, still_dirty, stashed)
    # An on_exit hook runs in the lane and can leave work of its own; exit does not hide that either.
    hook_dirty = [(name, path) for name, path in lane_repos if path.exists() and repo_dirty(path)]
    if hook_dirty:
        for name, path in hook_dirty:
            typer.echo(f"refused: lane_has_uncommitted_work_after_on_exit: {name} ({path})", err=True)
        typer.echo(f"an on_exit hook left uncommitted work; the lane {owner_unit}/{lane_name} is still entered", err=True)
        _refuse_exit_json("lane_has_uncommitted_work_after_on_exit", owner_unit, lane_name, hook_dirty, stashed)
    ns = SimpleNamespace(
        workspace_root=workspace_root,
        owner_unit=owner_unit,
        actor=actor,
        notify_channel=notify_channel,
        recall=recall,
    )
    outcome = _consume_lane_transition(
        lane_proto.exit_lane(ns), _hook_failures_from(exit_results), extra={"stashed": stashed}
    )
    emit_after_outcome(
        event_type=EventType.LANE_EXITED,
        workspace_root=workspace_root,
        actor=actor,
        owner_unit=owner_unit,
        payload={
            "lane_name": outcome.previous_lane if outcome else lane_name,
            "stashed_repos": stashed_repos,
            "stashed": stashed,
            **_actor_source_payload(items),
        },
    )


def _unpushed_commits(repo: Path, *, fetch: bool = True, removing: Path | None = None) -> list[tuple[str, str]]:
    """Commits on HEAD, any local branch or any tag that no remote-tracking ref holds, after a fetch, each as
    (sha, the ref it was found on): a branch if one reaches it, else HEAD, else a tag, so a stray local tag reads
    apart from a desk's own work.

    A fetch that fails is a refusal, never an empty answer: without it the remote refs are a
    claim from the last fetch, and "nothing unpushed" would be read off a stale copy. Only
    `lane list` passes fetch=False, and it says in its output that it did not fetch."""
    held: list[str] = []
    if fetch:
        # `fetch --all` hands each remote's name to a child fetch with no "--", where --upload-pack=<cmd> runs <cmd>.
        if any(name.startswith("-") for name in gitops.run_argv(["git", "remote"], cwd=repo).stdout.split("\n")):
            raise SystemExit(f"cannot fetch in {repo}: a remote's name begins with '-', which git would read as an option")
        fetched = gitops.run_argv(["git", "fetch", "--quiet", "--all"], cwd=repo)
        if fetched.returncode != 0:
            raise SystemExit(f"cannot fetch in {repo}, so cannot show its commits are pushed: {fetched.stderr.strip()}")
        held = _remote_tag_shas(repo, removing=removing)
    # `--remotes` is refs/remotes/* only, and git keeps no remote-tag refs, so a commit reachable only from a tag is held
    # by a remote exactly when the remote advertises that tag: its shas join the --not side (a release tag off every
    # branch kept every lane). Through stdin, as ^sha lines: a remote can hold hundreds of tags.
    not_held = "".join(f"^{sha}\n" for sha in held)
    found: dict[str, str] = {}
    # %S is the short name the walk started from, so each pass puts back its own namespace: a branch and a tag may share one.
    for tips, prefix in ((["--branches"], "refs/heads/"), (["HEAD"], ""), (["--tags"], "refs/tags/")):
        out = gitops.run_argv(["git", "log", "--source", *tips, "--not", "--remotes", "--stdin", "--format=%H %S"],
                              cwd=repo, input=not_held).stdout
        # By "\n" only: str.splitlines also cuts at U+2028, U+2029 and U+0085, which a branch name may hold.
        for line in out.split("\n"):
            if not line:
                continue
            sha, _, ref = line.partition(" ")
            found.setdefault(sha, prefix + ref.removeprefix(prefix))
    if found and not fetch:
        # Without a fetch the remote's tags are unknown. A lane whose only such commits are tag-reachable is not
        # called unpushed: it is unknown, and says why (lane remove asks the remote).
        on_branches = set(git(repo, "log", "HEAD", "--branches", "--not", "--remotes", "--format=%H").stdout.split())
        if not on_branches.intersection(found):
            sha, ref = next(iter(found.items()))
            raise SystemExit(f"{len(found)} commit(s) reachable only from a tag, {sha[:12]} ({ref}) first: a remote "
                             f"may hold the tag, and lane list does not ask; gr2 lane remove does")
    return list(found.items())


def _remote_url_local_path(url: str) -> str | None:
    """The local path a remote URL names, or None when it names another machine.
    A drive path (C:/x, C:\\x) is local, not the scp-like host:path form; file:// with no host or localhost
    names /<path>, or <path> itself on Windows when it starts with a drive; git decodes its percent escapes;
    another host is a UNC share on Windows, while git elsewhere ignores it and reads /<path> here."""
    if url.startswith("file://"):
        host, _, path = url[len("file://"):].partition("/")
        if host not in ("", "localhost") and os.name == "nt":
            return None  # a UNC share on Windows; git elsewhere ignores the host and reads /<path> here
        path = urllib.parse.unquote(path)
        if os.name == "nt" and re.match(r"[A-Za-z]:[/\\]", path):
            return path  # git on Windows reads file:///C:/x as C:/x
        return "/" + path
    if len(url) >= 3 and url[0].isascii() and url[0].isalpha() and url[1] == ":" and url[2] in "/\\":
        return url
    if "://" in url or (":" in url and "/" not in url.split(":", 1)[0]):
        return None  # a network URL, or the scp-like host:path form
    return url


def _remote_is_inside(repo: Path, remote: str, roots: list[Path]) -> bool:
    """Whether the remote's URL is a local path (or a file:// URL) that resolves to one of `roots` or under one.
    A remote there is the directory about to be removed: what it holds is not held anywhere else."""
    got = gitops.run_argv(["git", "remote", "get-url", "--", remote], cwd=repo)
    if got.returncode != 0:
        raise SystemExit(f"cannot read {remote}'s URL in {repo}: {got.stderr.strip()}")
    path = _remote_url_local_path(got.stdout.strip())
    if path is None:
        return False
    # By file identity, not spelling: on a case-insensitive or normalizing filesystem two spellings reach one directory.
    target = (repo / path).resolve()
    held = [r for r in roots if r.exists()]
    for place in (target, *target.parents):
        if place.exists() and any(os.path.samefile(place, r) for r in held):
            return True
    return False


def _remote_tag_shas(repo: Path, *, removing: Path | None = None) -> list[str]:
    """Every sha a remote advertises under refs/tags (tag objects and their peeled commits) that this repo has.

    A remote that cannot be asked is a refusal, as a failed fetch is: an empty answer would make a tag-only commit
    look unpushed or, worse, a failed ask look like 'nothing held'. A sha this repo lacks cannot hide a local commit.
    A remote that resolves to this repo, or into `removing` (the directory the caller is about to delete), is
    skipped: its tags are this lane's own, so they hold nothing elsewhere and a lane-made tagged commit stays listed."""
    shas: list[str] = []
    roots = [repo] + ([removing] if removing is not None else [])
    for remote in git(repo, "remote").stdout.split():
        if _remote_is_inside(repo, remote, roots):
            continue
        listed = gitops.run_argv(["git", "ls-remote", "--tags", "--", remote], cwd=repo)
        if listed.returncode != 0:
            raise SystemExit(f"cannot list {remote}'s tags in {repo}, so cannot show a tagged commit is pushed: "
                             f"{listed.stderr.strip()}")
        try:
            shas += [oid for oid, _ in gitops.ls_remote_rows(listed.stdout)]
        except gitops.LsRemoteMalformed as exc:
            raise SystemExit(f"cannot list {remote}'s tags in {repo}, so cannot show a tagged commit is pushed: "
                             f"{exc}") from None
    if not shas:
        return []
    have = gitops.run_argv(["git", "cat-file", "--batch-check=%(objectname)"], cwd=repo,
                           input="".join(f"{sha}\n" for sha in dict.fromkeys(shas))).stdout
    return [line for line in have.splitlines() if line and not line.endswith(" missing")]


def _unlisted_entries(checkout_root: Path, repo_roots: list[Path]) -> list[Path]:
    """Every entry under the checkout root that is neither a listed repo nor a directory on the way to one.

    `lane remove` deletes the whole checkout root, so whatever the repo checks do not cover is named here:
    another repository, a file written beside the repos, anything gr2 did not put there."""
    repos = {p.resolve() for p in repo_roots}
    ancestors = {a for p in repos for a in p.parents}
    found: list[Path] = []
    pending = [checkout_root.resolve()]
    while pending:
        directory = pending.pop()
        for entry in sorted(directory.iterdir()):
            resolved = entry.resolve() if not entry.is_symlink() else entry
            if resolved in repos:
                continue
            if resolved in ancestors and entry.is_dir() and not entry.is_symlink():
                pending.append(resolved)
                continue
            found.append(entry)
    return found


def _lane_removal_refusals(workspace_root: Path, owner_unit: str, lane_name: str, *, fetch: bool = True) -> list[str]:
    """Every reason this lane may not be removed, one line each; empty means removable.

    `lane remove` and `lane list` both read this, so the list cannot call a lane removable that remove refuses."""
    lane_dir = lane_proto.lane_dir(workspace_root, owner_unit, lane_name)
    state_root = lane_proto.lane_state_root(workspace_root).resolve()
    if not lane_dir.resolve().is_relative_to(state_root) or lane_dir.is_symlink():
        return [f"lane_path_escapes_workspace: {lane_dir} resolves to {lane_dir.resolve()}, outside {state_root}"]
    try:
        # Both refuse a checkout path that passes through a symlink (MaterializationPlan invariant #2).
        lane_doc = lane_proto.load_lane_doc(workspace_root, owner_unit, lane_name)
        # A record that is not this lane's (empty, renamed, hand-edited) is never acted on: removing it would
        # delete the record and leave its clone where nothing can find it.
        if (lane_doc.get("owner_unit"), lane_doc.get("lane_name")) != (owner_unit, lane_name) \
                or not isinstance(lane_doc.get("repos", []), list):
            return [f"lane_record_invalid: {owner_unit}/{lane_name}: lane.toml does not name this lane "
                    f"with a list of repos"]
        bound = lane_doc.get("lane_kind", "materialized") == "bound"
        checkout_root = lane_proto.lane_checkout_root(workspace_root, owner_unit, lane_name)
    except spec_apply.MaterializationPlanError as exc:
        return [f"lane_path_escapes_workspace: {exc}"]
    except (SystemExit, tomllib.TOMLDecodeError, KeyError, TypeError, ValueError) as exc:
        # Unreadable TOML, an empty checkout_root, an unknown lane_kind: name it, so `lane list` reaches every lane after it.
        return [f"lane_record_invalid: {owner_unit}/{lane_name}: {exc}"]
    refusals: list[str] = []
    current_file = lane_proto.current_lane_file(workspace_root, owner_unit)
    if current_file.exists():
        current = json.loads(current_file.read_text()).get("current") or {}
        if current.get("lane_name") == lane_name:
            refusals.append(f"lane_is_entered: exit it first with gr2 lane exit "
                            f"{shlex.quote(str(workspace_root))} {shlex.quote(owner_unit)}")
    for lease in lane_proto.load_lane_leases(workspace_root, owner_unit, lane_name):
        if not lane_proto.is_stale_lease(lease):
            refusals.append(f"lane_has_live_lease: {lease.get('actor')} ({lease.get('mode')}) "
                            f"until {lease.get('expires_at')}")
    if bound:
        # A bound lane labels a worktree it did not create. Removing it drops the record and nothing else, so the
        # worktree's own work is not weighed here; but a worktree inside the record would go with the record.
        if checkout_root.is_relative_to(lane_dir.resolve()):
            refusals.append(f"lane_record_holds_bound_worktree: {checkout_root} is inside {lane_dir}")
        return refusals
    repo_roots = [_lane_repo_root(workspace_root, owner_unit, lane_name, name) for name in lane_doc.get("repos", [])]
    # A lane made on a workspace with a snapshot store has a checkout root that is itself a store checkout. Its store
    # files are not unlisted content: the root gets the checks a repo gets below, since it can hold unpushed store commits.
    store_root = checkout_root if (checkout_root / ".git").is_dir() \
        and checkout_root.resolve() not in {p.resolve() for p in repo_roots} else None
    if checkout_root.is_dir():
        # A lane with no recorded checkout_root keeps its clones in its record directory; the record's own files are not content.
        record = {"lane.toml", "context", "leases.json", "leases.lock"} if checkout_root.resolve() == lane_dir.resolve() else set()
        if store_root is not None:
            # .git and the tracked files are covered by the store checks, .gitignore is generated from .gitinclude, and
            # the cache in GRIP_DIR holds mirrors gr2 refetches; anything else in GRIP_DIR is still named.
            tracked = git(store_root, "ls-files", "-z").stdout.split("\0")
            record |= {".git", ".gitignore", GRIP_DIR} | {name.split("/", 1)[0] for name in tracked if name}
            if grip_dir(store_root).is_dir() and not grip_dir(store_root).is_symlink():
                refusals.extend(f"lane_has_unlisted_content: {entry}" for entry in sorted(grip_dir(store_root).iterdir())
                                if entry.name != "cache" or entry.is_symlink() or not entry.is_dir())
        refusals.extend(f"lane_has_unlisted_content: {entry}" for entry in _unlisted_entries(checkout_root, repo_roots)
                        if not (entry.parent.resolve() == checkout_root.resolve() and entry.name in record))
    if store_root is not None:
        # The members are checked on their own, so a member's new commits do not make the root dirty.
        status = git(store_root, "status", "--porcelain", "--ignore-submodules=all")
        if status.returncode != 0 or status.stdout.strip():
            refusals.append(f"lane_has_uncommitted_work: lane-root ({store_root})")
        for sha in git(store_root, "stash", "list", "--format=%H").stdout.split():
            refusals.append(f"lane_has_stash: lane-root {sha}")
        try:
            refusals.extend(f"lane_has_unpushed_commit: lane-root {sha} (on {ref})" for sha, ref in _unpushed_commits(store_root, fetch=fetch, removing=checkout_root))
        except SystemExit as exc:
            refusals.append(f"lane_unpushed_unknown: lane-root: {exc}")
    for name in lane_doc.get("repos", []):
        path = _lane_repo_root(workspace_root, owner_unit, lane_name, name)
        if not path.exists():
            continue
        if repo_dirty(path):
            refusals.append(f"lane_has_uncommitted_work: {name} ({path})")
        for sha in git(path, "stash", "list", "--format=%H").stdout.split():
            refusals.append(f"lane_has_stash: {name} {sha}")
        try:
            refusals.extend(f"lane_has_unpushed_commit: {name} {sha} (on {ref})" for sha, ref in _unpushed_commits(path, fetch=fetch, removing=checkout_root))
        except SystemExit as exc:
            refusals.append(f"lane_unpushed_unknown: {name}: {exc}")
    return refusals


@lane_app.command("push", cls=ContextCommand)
def lane_push(
    workspace_root: Path,
    owner_unit: str,
    lane_name: str,
    remote: Optional[str] = typer.Option(
        None,
        "--remote",
        help="Remote to push each repo to (defaults to each branch's configured remote)",
    ),
    set_upstream: bool = typer.Option(
        False, "--set-upstream", "-u", help="Record each pushed branch's upstream"
    ),
    force_with_lease: bool = typer.Option(
        False,
        "--force-with-lease",
        help="Rewrite each repo's remote branch only if it still matches that repo's "
        "last-fetched remote head",
    ),
    json_output: bool = typer.Option(False, "--json", help="Emit machine-readable JSON"),
    root: Optional[Path] = ROOT_OPTION,
    unit: Optional[str] = typer.Option(None, "--unit", help="The unit. Same as the UNIT argument; give one or the other."),
    ctx: typer.Context = None,  # type: ignore[assignment]
) -> None:
    """Push every repo of a lane, each verified on its remote.

    Each repo goes through the same path as `gr2 push` (its remote, a refusal of a detached HEAD,
    and an `ls-remote` check that the remote ref equals the head), one line per repo: pushed, up to
    date, or FAILED. Under a FAILED line, indented, git's hint lines, then the rest of git's output
    (its bare Done line dropped). Exit 1 when any push failed; the repos that landed are not rolled
    back. Exit 3 when every push landed but a head is not on the lane's branch at its remote (the
    store's root push would refuse that pin), or that could not be read."""
    _announce_context(ctx)
    workspace_root = workspace_root.resolve()
    try:
        rows = push_ops.push_lane(
            workspace_root,
            owner_unit,
            lane_name,
            remote=remote,
            set_upstream=set_upstream,
            force_with_lease=force_with_lease,
        )
    except push_ops.PushError as exc:
        typer.echo(f"Error: {exc}", err=True)
        raise typer.Exit(code=1) from exc
    if json_output:
        repos = [dict(vars(row)) for row in rows]
        typer.echo(json.dumps({"lane": f"{owner_unit}/{lane_name}", "repos": repos}, indent=2))
    else:
        for row in rows:
            if row.status == "failed":
                first, *rest = (row.error or "").splitlines() or [""]
                typer.echo(f"{row.repo}: FAILED, {first}")
                for line in rest:
                    typer.echo(f"  {line}")
            elif row.status == "up_to_date":
                typer.echo(f"{row.repo}: up to date at {row.sha}")
            else:
                typer.echo(
                    f"{row.repo}: pushed {row.branch} to {row.remote} at {row.sha} "
                    "(remote ref verified)"
                )
            if row.uncovered:
                typer.echo(row.uncovered)
    if any(row.status == "failed" for row in rows):
        raise typer.Exit(code=1)
    if any(row.uncovered for row in rows):
        raise typer.Exit(code=3)


@lane_app.command("list", cls=RootOptionalCommand)
def lane_list(
    workspace_root: Path,
    unit: Optional[str] = typer.Option(None, "--unit", help="Only this unit's lanes."),
    root: Optional[Path] = ROOT_OPTION,
) -> None:
    """List lanes, each marked removable or keep with every reason.

    Removable is a state (not entered or leased, clean, no stash, nothing unpushed), never an age; a bound lane's
    worktree is not weighed, since removing the lane drops only its record.
    The list reads remote-tracking refs WITHOUT fetching, and says so; `lane remove` fetches and checks again."""
    workspace_root = workspace_root.resolve()
    typer.echo("# remote refs not fetched; gr2 lane remove fetches before it removes anything")
    typer.echo("UNIT\tLANE\tSTATE\tREASONS")
    for path in lane_proto.iter_lane_files(workspace_root, unit):
        # The names come from where the record lives, never from inside it, so a record that cannot be read is still listed.
        owner_unit, lane_name = path.parent.parent.name, path.parent.name
        refusals = _lane_removal_refusals(workspace_root, owner_unit, lane_name, fetch=False)
        state = "keep" if refusals else "removable"
        typer.echo(f"{owner_unit}\t{lane_name}\t{state}\t{'; '.join(refusals) or '-'}")


@lane_app.command("remove", cls=ContextCommand)
def lane_remove(
    workspace_root: Path,
    owner_unit: str,
    lane_name: str,
    root: Optional[Path] = ROOT_OPTION,
    unit: Optional[str] = typer.Option(None, "--unit", help="The unit. Same as the UNIT argument; give one or the other."),
    ctx: typer.Context = None,  # type: ignore[assignment]
) -> None:
    """End a lane: remove its clones and its record.

    A bound lane owns no clone: its record is removed and its worktree is left exactly as it is.
    Refused while the lane is entered or leased, while any of its repos holds uncommitted
    work, a stash, or a commit that no remote has (HEAD, every local branch and every tag, after a fetch),
    or while its checkout holds anything that is not one of its repos. Every refusal is named, and nothing
    is removed. The workspace's own clones are never touched."""
    _announce_context(ctx)
    workspace_root = workspace_root.resolve()
    refusals = _lane_removal_refusals(workspace_root, owner_unit, lane_name)
    if refusals:
        for line in refusals:
            typer.echo(f"refused: {line}", err=True)
        typer.echo(f"nothing was removed; the lane {owner_unit}/{lane_name} is as it was", err=True)
        raise typer.Exit(code=1)
    checkout_root = lane_proto.lane_checkout_root(workspace_root, owner_unit, lane_name)
    bound = lane_proto.load_lane_doc(workspace_root, owner_unit, lane_name).get("lane_kind") == "bound"
    if not bound:
        rmtree_or_refuse(checkout_root)
    lane_dir = lane_proto.lane_dir(workspace_root, owner_unit, lane_name)
    if lane_dir.exists():
        rmtree_or_refuse(lane_dir)
    if bound:
        typer.echo(f"removed lane {owner_unit}/{lane_name} (its record only); the bound worktree {checkout_root} "
                   f"was not created by the lane and is left as it was")
        return
    typer.echo(f"removed lane {owner_unit}/{lane_name}")


@lane_app.command("show", hidden=True, cls=ContextCommand)
@lane_app.command("current", hidden=True, cls=ContextCommand)  # hidden alias, dropped at 2.0 GA
def lane_current(
    ctx: typer.Context,
    workspace_root: Path,
    owner_unit: str,
    json_output: bool = typer.Option(False, "--json", help="Emit machine-readable JSON"),
    root: Optional[Path] = ROOT_OPTION,
    unit: Optional[str] = typer.Option(None, "--unit", help="The unit. Same as the UNIT argument; give one or the other."),
) -> None:
    """Show current lane and recent history for a unit.

    Run inside a workspace with a lane entered, this needs no arguments: the root, the unit and the lane
    come from the workspace and the entered lane's record, and each one that was inferred is named on stderr
    with its source (silence them with GR2_QUIET_CONTEXT=1)."""
    from . import context as ctx_mod

    items = dict(ctx.meta.get("gr2.context", {}))
    root_path = workspace_root.resolve()
    if items.get("unit") is not None and items["unit"].inferred:
        # `lane show` takes no lane: with the unit typed, the lane is the answer, not a choice gr2 made.
        try:
            items["lane"] = ctx_mod.resolve_lane(root_path, owner_unit)
        except ctx_mod.ContextRefused:
            pass
    ctx_mod.announce(items, root=items.get("root"), quiet=ctx_mod.quiet_from_env())
    if json_output:
        doc = dict(lane_proto.load_current_lane_doc(root_path, owner_unit))
        doc["context"] = ctx_mod.context_dict(items)
        typer.echo(json.dumps(doc, indent=2))
        return
    ns = SimpleNamespace(workspace_root=workspace_root, owner_unit=owner_unit, json=False)
    _exit(lane_proto.current_lane(ns))


@lane_app.command("bind", hidden=True, cls=RootOptionalCommand)
def lane_bind(
    workspace_root: Path,
    owner_unit: str,
    lane_name: str,
    base: Optional[str] = typer.Option(None, "--base", help="Base SHA the reviewed range is measured from: a full 40-hex commit that is an ancestor of the worktree head. Omit to read the lane's recorded fork base; an explicit --base wins. A lane with no recorded fork base and no --base refuses."),
    allow_local: bool = typer.Option(False, "--allow-local", help="Allow a non-portable local: identity for a worktree with no GitHub origin (test/local use)"),
    json_output: bool = typer.Option(False, "--json", help="Emit machine-readable JSON"),
    root: Optional[Path] = ROOT_OPTION,
) -> None:
    """Bind a review receipt for a BOUND lane, sourced live from its worktree.

    Re-checks the bound worktree is a clean, non-detached git checkout whose HEAD
    has NOT drifted from the head recorded at create, then writes the
    (repo, base, head, lane_kind=bound) receipt into the worktree's own .git. A
    moved HEAD, a dirty tree, or a base that is not an ancestor commit of head
    refuses. When --base is omitted the base is the lane's recorded fork base (the
    review base is never HEAD^); an explicit --base wins. Only for lanes created
    with ``lane create --bind``.
    """
    base_source = "explicit --base" if base is not None else "lane fork base"
    try:
        record = lane_proto.bind_bound_lane(
            workspace_root.resolve(), owner_unit, lane_name, base=base, allow_local=allow_local
        )
    except SystemExit as exc:
        typer.echo(str(exc), err=True)
        raise typer.Exit(code=2)
    if json_output:
        typer.echo(json.dumps(record.to_dict(), indent=2))
    else:
        typer.echo(
            f"bound review receipt: repo={record.repo} base={record.base} "
            f"head={record.head} (base from {base_source})"
        )


@lease_app.command("acquire", cls=RootOptionalCommand)
def lane_lease_acquire(
    workspace_root: Path,
    owner_unit: str,
    lane_name: str,
    actor: str = typer.Option(...),
    mode: str = typer.Option(..., help="edit | exec | review"),
    ttl_seconds: int = typer.Option(900, "--ttl-seconds"),
    force: bool = typer.Option(False, "--force"),
    root: Optional[Path] = ROOT_OPTION,
) -> None:
    """Acquire a lease for a lane."""
    ns = SimpleNamespace(
        workspace_root=workspace_root,
        owner_unit=owner_unit,
        lane_name=lane_name,
        actor=actor,
        mode=mode,
        ttl_seconds=ttl_seconds,
        force=force,
    )
    _exit(lane_proto.acquire_lane_lease(ns))
    emit_after_outcome(
        event_type=EventType.LEASE_ACQUIRED,
        workspace_root=workspace_root,
        actor=actor,
        owner_unit=owner_unit,
        payload={
            "lane_name": lane_name,
            "mode": mode,
            "ttl_seconds": ttl_seconds,
            "lease_id": f"{owner_unit}:{lane_name}",
        },
    )


@lease_app.command("release", cls=RootOptionalCommand)
def lane_lease_release(
    workspace_root: Path,
    owner_unit: str,
    lane_name: str,
    actor: str = typer.Option(...),
    root: Optional[Path] = ROOT_OPTION,
) -> None:
    """Release a lease for a lane."""
    ns = SimpleNamespace(
        workspace_root=workspace_root,
        owner_unit=owner_unit,
        lane_name=lane_name,
        actor=actor,
    )
    _exit(lane_proto.release_lane_lease(ns))
    emit_after_outcome(
        event_type=EventType.LEASE_RELEASED,
        workspace_root=workspace_root,
        actor=actor,
        owner_unit=owner_unit,
        payload={
            "lane_name": lane_name,
            "lease_id": f"{owner_unit}:{lane_name}",
        },
    )


@lease_app.command("show", cls=RootOptionalCommand)
def lane_lease_show(
    workspace_root: Path,
    owner_unit: str,
    lane_name: str,
    json_output: bool = typer.Option(False, "--json", help="Emit machine-readable JSON"),
    root: Optional[Path] = ROOT_OPTION,
) -> None:
    """Show active leases for a lane."""
    ns = SimpleNamespace(
        workspace_root=workspace_root,
        owner_unit=owner_unit,
        lane_name=lane_name,
        json=json_output,
    )
    _exit(lane_proto.show_lane_leases(ns))


@review_app.command("check", hidden=True, cls=json_refusing(RootOptionalCommand))
@review_app.command("requirements", hidden=True, cls=json_refusing(RootOptionalCommand))
def review_check(
    ctx: typer.Context,
    workspace_root: Path,
    repo: str,
    pr_number: int,
    json_output: bool = typer.Option(False, "--json", help="Emit machine-readable JSON"),
    root: Optional[Path] = ROOT_OPTION,
) -> None:
    """Check whether compiled review requirements are satisfied for a repo and PR.

    Reports the requirement and reviewer counts with `satisfied`; a missing reviewer is a reported status,
    not an execution failure. The old `requirements` spelling is a hidden alias removed at beta.
    """
    if ctx.info_name == "requirements":
        typer.echo("gr2: review requirements is deprecated; use review check (removed at beta)", err=True)
    ns = SimpleNamespace(
        workspace_root=workspace_root,
        repo=repo,
        pr_number=pr_number,
        json=json_output,
    )
    _exit(lane_proto.check_review_requirements(ns))


@review_app.command("checkout-pr", hidden=True, cls=json_refusing(RootOptionalCommand))
def review_checkout_pr(
    workspace_root: Path,
    owner_unit: str,
    repo: str,
    pr_number: int,
    lane_name: Optional[str] = typer.Option(None, "--lane", help="Override the review lane name"),
    branch: Optional[str] = typer.Option(None, "--branch", help="Override the source branch/ref to fetch"),
    enter: bool = typer.Option(False, "--enter", help="Enter the review lane after materialization"),
    actor: Optional[str] = typer.Option(None, "--actor", help="Actor label to use when entering the lane"),
    manual_hooks: bool = typer.Option(False, "--manual-hooks", help="Also run lifecycle hooks marked when=manual during materialization/enter"),
    json_output: bool = typer.Option(False, "--json", help="Emit machine-readable JSON"),
    platform: str = typer.Option("github", "--platform", help="Platform adapter name"),
    root: Optional[Path] = ROOT_OPTION,
) -> None:
    """Create and materialize a review lane for a PR."""
    workspace_root = workspace_root.resolve()
    source_repo_root = (workspace_root / str(_workspace_repo_spec(workspace_root, repo)["path"])).resolve()
    # What was there before this call, so a refusal after the lane is written removes only what the call made.
    branch_existed = source_repo_root.exists() and branch_exists(source_repo_root, branch or f"pr/{pr_number}")
    lane_existed = lane_proto.lane_file(workspace_root, owner_unit, lane_name or f"review-{pr_number}").exists()
    resolved_branch = _prepare_review_branch(workspace_root, repo, pr_number, branch)
    # The record `review close` needs, worked out before any lane state is written, so a refusal leaves
    # nothing behind: the head is the PR head this checkout fetched, the base comes from the rule
    # `review open` uses.
    from . import review as review_mod

    try:
        head_sha = review_mod.fetched_review_head(source_repo_root, resolved_branch)
        record = review_mod.pr_lane_record(
            source_repo_root=source_repo_root,
            head_sha=head_sha,
            base_sha=_pr_base_sha(source_repo_root, repo, pr_number, head_sha, platform),
        )
    except review_mod.ReviewError as exc:
        _refuse(str(exc))
    created_lane_file: list = []
    created_checkout_roots: list = []
    resolved_lane = _create_review_lane_metadata(
        workspace_root,
        owner_unit,
        repo,
        pr_number,
        lane_name=lane_name,
        branch=resolved_branch,
        created_lane_file=created_lane_file,
    )
    _materialize_lane_repos(workspace_root, owner_unit, resolved_lane, manual_hooks=manual_hooks,
                            created_checkout_roots=created_checkout_roots, created_lane_file=created_lane_file or None,
                            keep_seed=True)
    lane_repo_root = _lane_repo_root(workspace_root, owner_unit, resolved_lane, repo)
    materialized_head = git(lane_repo_root, "rev-parse", "HEAD").stdout.strip()
    try:
        review_mod.record_checked_out_pr_lane(
            record,
            lane_repo_root=lane_repo_root,
            workspace_root=workspace_root,
            owner_unit=owner_unit,
            lane_name=resolved_lane,
            member=repo,
            pr_number=pr_number,
        )
    except review_mod.ReviewError as exc:
        for note in _roll_back_refused_checkout(
                workspace_root, owner_unit, resolved_lane, lane_repo_root, materialized_head,
                lane_existed=lane_existed, created_lane_file=created_lane_file,
                created_checkout_roots=created_checkout_roots, source_repo_root=source_repo_root,
                branch=resolved_branch, branch_existed=branch_existed, head_sha=head_sha):
            typer.echo(f"gr2: {note}", err=True)
        _refuse(str(exc))

    entered = False
    if enter:
        if not actor:
            raise typer.BadParameter("--actor is required when using --enter")
        _run_lane_stage(workspace_root, owner_unit, resolved_lane, "on_enter", manual_hooks=manual_hooks)
        ns = SimpleNamespace(
            workspace_root=workspace_root,
            owner_unit=owner_unit,
            lane_name=resolved_lane,
            actor=actor,
            notify_channel=False,
            recall=False,
        )
        with contextlib.redirect_stdout(io.StringIO()):
            _exit(lane_proto.enter_lane(ns))
        entered = True

    payload = {
        "workspace_root": str(workspace_root),
        "owner_unit": owner_unit,
        "repo": repo,
        "pr_number": pr_number,
        "lane_name": resolved_lane,
        "branch": resolved_branch,
        "entered": entered,
        "lane_repo_root": str(_lane_repo_root(workspace_root, owner_unit, resolved_lane, repo)),
    }
    if json_output:
        typer.echo(json.dumps(payload, indent=2))
    else:
        typer.echo(json.dumps(payload, indent=2))


@review_app.command("read-pr", hidden=True)
def review_read_pr(
    owner_repo: str = typer.Argument(..., metavar="OWNER/REPO", help="The repo whose PR to read; it need not be in your workspace"),
    pr_number: int = typer.Argument(..., help="The PR number"),
    dest: Optional[Path] = typer.Option(None, "--dir", help="Where to open it (default ./<repo>-pr<N>); must not exist"),
    url: Optional[str] = typer.Option(None, "--url", help="Fetch from this URL instead of https://github.com/OWNER/REPO.git"),
) -> None:
    """Open a PR of any repo for reading: fetch its head and base into a fresh directory and print the diff summary.

    The directory is read-only to gr2: add, commit and push refuse there. To work on a member of your workspace,
    use `review checkout-pr`."""
    target = dest or Path.cwd() / f"{owner_repo.rsplit('/', 1)[-1]}-pr{pr_number}"
    try:
        opened = read_review.open_read_review(owner_repo, pr_number, target, url=url)
    except read_review.ReadReviewError as exc:
        typer.echo(f"Error: {exc}", err=True)
        raise typer.Exit(code=1) from exc
    typer.echo(f"Opened {owner_repo}#{pr_number} read-only at {opened.path}")
    typer.echo(f"head {opened.head}")
    typer.echo(f"base {opened.base}")
    if opened.stat:
        typer.echo(opened.stat)
    typer.echo(f"Read the full diff: git -C {next_steps._shown(opened.path)} diff {next_steps._shown(f'{opened.base}...{opened.head}')}")


class _ReviewSelectRefused(typer.BadParameter):
    """The sole-pinned-review selection refused; `refusal` names which way, for a --json reader."""

    def __init__(self, message: str, refusal: str) -> None:
        super().__init__(message)
        self.refusal = refusal


def _the_one_review_bind(workspace_root: Path, verb: str = "open", pr_verb: bool = False) -> str:
    """Select the workspace's sole pinned review, announced on stderr. Refuse zero or
    several binds and name the invoking reader in the remedy.

    A `pr` verb (pr_verb=True) also names the route that works from there for that verb. Only `pr merge`
    adopts a PR opened outside gr2 (with gh, or from a bare branch) once a review of its commits is pinned, so
    only merge is told to pin and rerun. `pr status`, `pr checks` and `pr view` need a PR group even after a pin,
    so they name the one read that needs none, `pr view --pr <N> --repo <OWNER/REPO>`. `pr create` opens new
    PRs, so it gets the pin line alone. The remedy is part of the refusal's message, so the text and --json
    paths both carry it."""
    binds = _review_call(grip.list_review_binds, workspace_root)
    if not binds:
        message = f"this workspace has no pinned review to {verb}; make one with `review pin` first, or name the target"
        if pr_verb and verb == "merge":
            message += (f". For a PR opened outside gr2 (with gh, or from a bare branch): fetch its commits into each "
                        f"member, pin a review of them with `gr2 review pin`, then rerun `gr2 pr {shlex.quote(verb)}`; "
                        f"`pr merge` adopts the one open PR whose head is the reviewed commit")
        elif pr_verb and verb in ("status", "checks", "view"):
            message += (". To read one PR that has no gr2 PR group (opened with gh, or from a bare branch): "
                        "`gr2 pr view --pr <N> --repo <OWNER/REPO>`")
        raise _ReviewSelectRefused(message, "no_pinned_review")
    if len(binds) > 1:
        listing = "; ".join(f"gr:{c} ({when})" for c, when in binds)
        raise _ReviewSelectRefused(
            f"{len(binds)} pinned reviews exist and `{verb}` will not choose between them: {listing}. Name one, "
            f"for example `review {verb} <root> gr:<sha>`",
            "several_pinned_reviews",
        )
    commit = binds[0][0]
    typer.echo(f"gr2: target=gr:{commit} (the only pinned review in this workspace)", err=True)
    return f"gr:{commit}"


def _review_lanes_root(workspace_root: Path) -> Path:
    """``<workspace>.review``, beside the workspace: where `review open` reconstructs by default. Pure: no print."""
    return workspace_root.parent / f"{workspace_root.name}.review"


def _default_review_lane_dir(workspace_root: Path, target: str) -> Path:
    """Where `review open` reconstructs when no --lane-dir is given: ``<workspace>.review/<first 8 of the sha>``,
    BESIDE the workspace and not inside it, named in full on stderr. An existing directory is refused, never reused."""
    sha = _strip_gr_prefix(target)
    path = _review_lanes_root(workspace_root) / sha[:8]
    if path.exists():
        raise typer.BadParameter(
            f"{path} already exists, so `open` will not reconstruct into it; pass --lane-dir <new directory>, or "
            "close that review first with `review close`"
        )
    typer.echo(f"gr2: lane-dir={path} (beside the workspace, from the pinned review's id)", err=True)
    return path


@review_app.command("wait", hidden=True)
def review_wait(
    remote: str = typer.Argument(..., help="Remote name or url to read with ls-remote"),
    branch: str = typer.Argument(..., help="Branch whose tip to wait on, e.g. main"),
    since: Optional[str] = typer.Option(None, "--since", help="Full sha to measure from; default the tip at the start"),
    timeout: float = typer.Option(600.0, "--timeout", help="Seconds before giving up (exit 6); finite, >= 0"),
    interval: float = typer.Option(10.0, "--interval", help="Seconds between reads; finite, >= 1"),
) -> None:
    """Wait until a remote branch tip moves: one ls-remote per poll. Same codes as sync wait: 0 moved, 3 refused, 6 timeout, 7 unreadable."""
    from . import remote_wait

    try:
        old, new = remote_wait.wait_for_tip(Path.cwd(), remote, branch, from_sha=since, interval=interval, timeout=timeout)
    except remote_wait.RemoteWaitError as exc:
        typer.echo(str(exc), err=True)
        raise typer.Exit(code=exc.code)
    typer.echo(f"moved: {branch} {old} -> {new}")


@review_app.command("open", cls=json_refusing(ReviewOpenCommand))
def review_open(
    workspace_root: Path,
    target: Optional[str] = typer.Argument(None, help="What to open: a PR number (PR-head lane), a gr:<sha> pinned review id (reconstruction), or a project-review id. Omitted: the workspace's one pinned review"),
    repo: Optional[str] = typer.Argument(None, help="PR-head only: the repository key (with an owner_unit-shaped target)"),
    pr_number: Optional[int] = typer.Argument(None, help="PR-head only: the PR number (legacy positional form)"),
    lane_name: Optional[str] = typer.Option(None, "--lane", help="Override the review lane name"),
    platform: str = typer.Option("github", "--platform", help="Platform adapter name"),
    run: Optional[str] = typer.Option(None, "--run", help="After opening, dispatch this command inside the lane (cwd-contained)"),
    lane_dir: Optional[Path] = typer.Option(None, "--lane-dir", help="gr:<sha> only: directory to reconstruct into. Omitted: <workspace>.review/<first 8 of the sha>, beside the workspace"),
    enter: bool = typer.Option(False, "--enter", help="gr:<sha> only: accepted and implied, reconstruction is the only open mode"),
    repo_key: Optional[str] = typer.Option(None, "--repo", help="gr:<sha> only: repository key to materialize; omit for every pinned row"),
    json_output: bool = typer.Option(False, "--json", help="Emit machine-readable JSON"),
    root: Optional[Path] = ROOT_OPTION,
) -> None:
    """Open a review lane. Reconstruction may omit the root and the sole pinned review.

    Explicit roots and targets retain their roles. Missing or ambiguous context
    refuses instead of choosing another workspace or the latest pinned review. ``open``
    decides on its POSITIONALS first, then its argument:

    - the PR-head form is ``OWNER_UNIT REPO PR_NUMBER`` (three positionals): the
      owner_unit is any word, so when both REPO and PR_NUMBER are present the target
      is taken as the owner_unit and NOT classified;
    - with only a lone target, ``open`` dispatches on its shape: a ``gr:<sha>`` pinned review id
      (or bare sha) reconstructs from a pinned review commit. The lane directory
      defaults beside the workspace and reconstruction is implied. Anything else is a
      project-review id (``open-project``, hidden alias). A lone PR number is refused
      because a PR-head lane needs the OWNER_UNIT and REPO positionals too.

    A wrong head REFUSES (never warns); import resolution is printed so the run
    cannot silently import a machine-wide install. ``gr2 review close`` drops the lane.
    """
    from . import review_dispatch

    if target is None and repo is None and pr_number is None:
        target = _the_one_review_bind(workspace_root.resolve())

    # Positionals decide first. The PR-head form's first positional is an owner_unit
    # (an arbitrary word that classifies as "project"), so classifying the target
    # before reading REPO/PR_NUMBER would refuse every legacy PR-head open.
    pr_head_positional = repo is not None and pr_number is not None
    if not pr_head_positional:
        if target is not None:
            _strip_gr_prefix(target)  # an empty or NUL id is refused as invalid_id before it is classified
        kind = review_dispatch.classify_open_target(target)
        if kind == "gr":
            # dispatch to the reconstruction path (open-gr); target is the bind commit
            if lane_dir is None:
                lane_dir = _default_review_lane_dir(workspace_root.resolve(), target)
            return review_open_gr(
                workspace_root, target, key=repo_key, lane_dir=lane_dir, enter=True, json_output=json_output
            )
        if kind == "project":
            raise typer.BadParameter(
                "project-review open is not yet wired into the collapsed `open` (use the hidden `open-project` alias for now)"
            )
        # kind == "pr": a lone PR number cannot open a PR-head lane by itself.
        raise typer.BadParameter("a PR-head open needs OWNER_UNIT REPO PR_NUMBER (target is the owner_unit)")

    # PR-head path: the collapsed target IS the owner_unit; repo and pr_number follow.
    owner_unit = target

    from . import review as review_mod

    workspace_root = workspace_root.resolve()
    resolved_lane = lane_name or f"review-{pr_number}"
    # Portable-component validation before any path is composed from these values
    # (they build the lane directory that `close` later deletes).
    lane_proto.validate_lane_path_component(owner_unit, "owner_unit")
    lane_proto.validate_lane_path_component(repo, "repo")
    lane_proto.validate_lane_path_component(resolved_lane, "lane_name")

    _, lane_repo_root = _pr_head_review_paths(workspace_root, owner_unit, resolved_lane, repo)
    repo_spec = _workspace_repo_spec(workspace_root, repo)
    source_repo_root = (workspace_root / str(repo_spec["path"])).resolve()
    if not source_repo_root.exists():
        raise SystemExit(
            f"shared repo missing for review open: {source_repo_root}\n"
            f"run `gr2 apply {next_steps._shown(str(workspace_root))} --yes` first"
        )

    # Bind the expected head from the HOST's own advertisement of the PR head,
    # BEFORE fetching — so the fetch that brings the bytes down is compared
    # against an independent authority, not against itself.
    expected_head = review_mod.host_pr_head_oid(source_repo_root, pr_number)

    # Fetch the PR head into the source as pr/<n>; the core compares the fetched
    # ref against expected_head and refuses a wrong/tampered fetch before the seam.
    review_branch = _prepare_review_branch(workspace_root, repo, pr_number, None)

    base_sha = _pr_base_sha(source_repo_root, repo, pr_number, expected_head, platform)

    record = review_mod.open_review_lane(
        source_repo_root=source_repo_root,
        review_branch=review_branch,
        expected_head_sha=expected_head,
        base_sha=base_sha,
        lane_repo_root=lane_repo_root,
        workspace_root=workspace_root,
        owner_unit=owner_unit,
        lane_name=resolved_lane,
        member=repo,
        echo=typer.echo,
    )

    if run:
        import shlex

        review_mod.run_in_review_lane(lane_repo_root, shlex.split(run), echo=typer.echo)

    payload = {
        "workspace_root": str(workspace_root),
        "owner_unit": owner_unit,
        "repo": repo,
        "pr_number": pr_number,
        "lane_name": resolved_lane,
        "lane_repo_root": str(lane_repo_root),
        "review_record": record.to_dict(),
    }
    if json_output:
        typer.echo(json.dumps(payload, indent=2))


@review_app.command("close", cls=json_refusing(typer.core.TyperCommand))
def review_close(
    target: Annotated[Optional[Path], typer.Argument(help="Reconstruction lane directory; omitted inside its marked lane. PR-head form: WORKSPACE_ROOT")] = None,
    owner_unit: Optional[str] = typer.Argument(None, help="PR-head only: owner unit"),
    repo: Optional[str] = typer.Argument(None, help="PR-head only: repository key"),
    pr_number: Optional[int] = typer.Argument(None, help="PR-head only: PR number"),
    lane_name: Optional[str] = typer.Option(None, "--lane", help="Override the review lane name"),
    json_output: bool = typer.Option(False, "--json", help="gr reconstruction only: machine-readable JSON"),
    workspace: Optional[Path] = typer.Option(None, "--workspace", help="Owning workspace for reconstruction cleanup recovery"),
    adopt: bool = typer.Option(False, "--adopt", help="PR-head only: record a lane an older gr2 made without a review record (its origin and HEAD must match the PR head the workspace fetched, and that PR head must already be merged into the member's checkout), then close it; a lane holding local work (uncommitted or untracked changes, a stash, unpushed or reflog-only commits, a file marked assume-unchanged or skip-worktree, a linked worktree) is refused; files git ignores are not kept"),
) -> None:
    """Drop a review lane. ``close`` reads the lane's marker to tell a reconstruction
    lane from a PR lane: a directory carrying a reconstruction
    marker (written by ``open --enter``) is reclaimed; anything
    else is treated as a PR-head lane (target is the WORKSPACE_ROOT, then owner/repo/pr).
    The base workspace is untouched.
    """
    from . import review_dispatch

    if target is None:
        from . import context as c
        try:
            review_context = c.resolve_review_context()
        except c.ContextRefused as exc:
            _refuse(str(exc))
        if review_context is None:
            _refuse("no_review_context: no enclosing review reconstruction; pass TARGET or enter a lane opened by `gr2 review open`")
        target = review_context.lane

    if workspace is not None or review_dispatch.classify_close_lane(target) == "reconstruction":
        if adopt:
            _refuse("--adopt is for a PR-head review lane (WORKSPACE_ROOT OWNER_UNIT REPO PR_NUMBER), not a reconstruction lane")
        return review_close_gr(target, json_output=json_output, workspace=workspace)

    # PR-head path: target is the WORKSPACE_ROOT.
    workspace_root = target
    if owner_unit is None or repo is None or pr_number is None:
        raise typer.BadParameter("a PR-head close needs WORKSPACE_ROOT OWNER_UNIT REPO PR_NUMBER (target is the workspace_root)")

    from . import review as review_mod

    workspace_root = workspace_root.resolve()
    resolved_lane = lane_name or f"review-{pr_number}"
    lane_proto.validate_lane_path_component(owner_unit, "owner_unit")
    lane_proto.validate_lane_path_component(repo, "repo")
    lane_proto.validate_lane_path_component(resolved_lane, "lane_name")
    review_lane_root, lane_repo_root = _pr_head_review_paths(workspace_root, owner_unit, resolved_lane, repo)
    if adopt:
        source_repo_root = (workspace_root / str(_workspace_repo_spec(workspace_root, repo)["path"])).resolve()
        try:
            review_mod.adopt_review_lane(
                lane_repo_root=lane_repo_root,
                review_lane_root=review_lane_root,
                source_repo_root=source_repo_root,
                review_branch=f"pr/{pr_number}",
                workspace_root=workspace_root,
                owner_unit=owner_unit,
                lane_name=resolved_lane,
                member=repo,
                echo=typer.echo,
            )
        except review_mod.ReviewError as exc:
            _refuse(str(exc))
    review_mod.close_review_lane(
        lane_repo_root=lane_repo_root,
        review_lane_root=review_lane_root,
        workspace_root=workspace_root,
        owner_unit=owner_unit,
        lane_name=resolved_lane,
        member=repo,
        echo=typer.echo,
    )


def _default_pr_group_body(owner_unit: str, lane_name: str, repos: list[str]) -> str:
    """The body every PR in a group gets when the caller passes none.

    It names the group AND lists its member repos, so a reviewer who lands on one PR
    can see the set it belongs to. A body naming only the lane is invisible in exactly
    that way: every PR in the set reads identically, and none points at another.
    """
    members = "\n".join(f"- {repo}" for repo in repos)
    return f"gr2 PR group for {owner_unit}/{lane_name}\n\nRepos in this group:\n{members}\n"


@pr_app.command("create", cls=ReviewSubjectCommand)
def pr_create(
    workspace_root: Path,
    owner_unit: Optional[str] = typer.Argument(None, help="Owner unit of a lane. Omit to open PRs for the current review."),
    lane_name: Optional[str] = typer.Argument(None, help="Lane name. Defaults to the unit's current lane."),
    platform: str = typer.Option("github", "--platform", help="Platform adapter name"),
    base_branch: Optional[str] = typer.Option(None, "--base", help="Base branch for created PRs. A lane defaults to main; a review uses each member's tracked branch."),
    review: Optional[str] = typer.Option(None, "--review", help="Review ID (gr:<sha>) to open PRs for; defaults to the workspace's only pinned review"),
    repo_path: Optional[Path] = typer.Option(None, "--repo-path", help="A one-branch PR from this member checkout, whose HEAD must already be pushed. Pins it over the live tip of --base (required), reusing a pin that holds exactly that row, then opens the PR for that review. The workspace's other pinned reviews are not consulted."),
    draft: bool = typer.Option(True, "--draft/--no-draft", help="Create drafts by default. --no-draft explicitly publishes PRs."),
    title: Optional[str] = typer.Option(None, "--title", help="Title for every PR in the group. Defaults to the lane name, which makes every PR in a set read identically; pass one when a reviewer must be able to tell the PRs apart."),
    body: Optional[str] = typer.Option(None, "--body", help="Body for every PR in the group. Defaults to a line naming the group and listing its repos."),
    body_file: Optional[Path] = typer.Option(None, "--body-file", help="Read the group body from a file. Use this for anything long or shell-sensitive: the body is passed to gh through a file, so quoting is not the caller's problem."),
    visibility: Optional[List[str]] = typer.Option(None, "--visibility", help="For a lane, NAME=public|private, repeatable: a lane of several repos must declare each one; a set that is not all public or all private is refused. A review carries its own, from review pin."),
    json_output: bool = typer.Option(False, "--json", help="Emit machine-readable JSON"),
    root: Optional[Path] = ROOT_OPTION,
) -> None:
    """Create a grouped set of per-repo PRs for a lane, or for the current review."""
    workspace_root = workspace_root.resolve()
    _refuse_review_beside_unit(owner_unit, review)
    declared = _parse_visibility_flags(visibility or [])
    if declared and owner_unit is None:
        _refuse("--visibility is for a lane; a review carries each member's visibility: declare it with gr2 review pin --visibility NAME=public|private")
    if repo_path is not None:
        if owner_unit is not None:
            _refuse("--repo-path opens the PR of one branch for the review form; do not combine it with OWNER_UNIT")
        if review is not None:
            _refuse("--repo-path pins its own review and --review names one; give one or the other")
        if base_branch is None:
            _refuse("--repo-path needs --base <branch>: the branch the PR opens against")
    if owner_unit is None:
        if repo_path is not None:
            review = pin_single_member(workspace_root, repo_path, base_branch)
        _pr_create_for_review(workspace_root, review, platform, base_branch, draft, title, body, body_file)
        return
    base_branch = base_branch or "main"
    resolved_lane = _resolve_lane_name(workspace_root, owner_unit, lane_name)
    lane_doc = lane_proto.load_lane_doc(workspace_root, owner_unit, resolved_lane)
    from .push import review_lane_write_refusal

    review_refusal = review_lane_write_refusal(lane_doc, owner_unit, resolved_lane, "opened as a PR")
    if review_refusal is not None:
        _refuse(review_refusal)
    # A bound lane's PR is opened FROM the author's worktree, not a materialized
    # clone, so it routes to the push-from-worktree path (verb #4): push the
    # reviewed head, refusing an empty range. It does not use the group/adapter
    # flow, which assumes materialized per-repo clones.
    if lane_doc.get("lane_kind") == "bound":
        try:
            receipt = lane_proto.pr_create_bound_lane(workspace_root, owner_unit, resolved_lane)
        except SystemExit as exc:
            typer.echo(str(exc), err=True)
            raise typer.Exit(code=2)
        pushed = {
            "lane_kind": "bound", "lane": resolved_lane, "remote": receipt.remote,
            "branch": receipt.branch, "head": receipt.remote_sha,
        }
        typer.echo(json.dumps(pushed, indent=2))
        return
    spec = lane_proto.load_workspace_spec(workspace_root)
    adapter = platform_ops.get_platform_adapter(platform)
    branch_map = dict(lane_doc.get("branch_map", {}))
    repos: list[str] = []
    remotes: dict[str, str] = {}
    seen: dict[str, str] = {}
    names: dict[str, str] = {}
    if unknown := sorted(declared.keys() - set(lane_doc.get("repos", []))):
        _refuse(f"--visibility names {', '.join(unknown)}, which is no repo of lane {resolved_lane}")
    for repo_name in lane_doc.get("repos", []):
        repo_spec = next(repo for repo in spec.get("repos", []) if repo.get("name") == repo_name)
        remote = str(repo_spec.get("url", "")).strip()
        if grip.url_has_credentials(remote):
            _refuse(f"{repo_name}: its url carries credentials or cannot be parsed; use a url without them")
        repo = _repo_slug_from_url(remote, repo_name)
        repos.append(repo)
        seen[repo], names[repo] = declared.get(repo_name, ""), repo_name
        if remote:
            remotes[repo] = remote
    if body is not None and body_file is not None:
        typer.echo("pass one of --body or --body-file, not both", err=True)
        raise typer.Exit(code=2)
    group_body = body
    if body_file is not None:
        try:
            group_body = body_file.read_text(encoding="utf-8")
        except OSError as exc:
            typer.echo(f"cannot read --body-file {body_file}: {exc}", err=True)
            raise typer.Exit(code=2)
    try:
        payload = pr_ops.create_pr_group(
            workspace_root=workspace_root,
            owner_unit=owner_unit,
            lane_name=resolved_lane,
            title=title or resolved_lane,
            base_branch=base_branch,
            head_branch=str(branch_map.get(next(iter(lane_doc.get("repos", [])), resolved_lane), resolved_lane)),
            repos=repos,
            adapter=adapter,
            actor=f"agent:{owner_unit}",
            body=group_body or _default_pr_group_body(owner_unit, resolved_lane, repos),
            draft=draft,
            remotes=remotes,
            visibility=seen,
            names=names,
        )
    except pr_ops.SiblingLinkError as exc:
        # The group is already persisted, so print it and fail: a half-linked set that
        # exits 0 is the failure mode this whole path exists to stop.
        typer.echo(json.dumps(exc.group, indent=2))
        typer.echo(str(exc), err=True)
        raise typer.Exit(code=1)
    if json_output:
        typer.echo(json.dumps(payload, indent=2))
    else:
        typer.echo(json.dumps(payload, indent=2))


@review_app.command("create-project", hidden=True, cls=json_refusing(RootOptionalCommand))
def review_create_project(
    workspace_root: Path,
    owner_unit: str = typer.Argument(..., help="Owner unit whose materialized lane to pin"),
    lane_name: str = typer.Argument(..., help="Materialized lane whose repos to pin at base..head"),
    carry_range: bool = typer.Option(False, "--carry-range", help="Also record each repo's base..head range INSIDE the gr commit, so a pre-push head reconstructs from the commit alone (self-describing). open-project then rebuilds it blobless+sparse without the head on any remote."),
    json_output: bool = typer.Option(False, "--json", help="Emit machine-readable JSON"),
    root: Optional[Path] = ROOT_OPTION,
) -> None:
    """CREATE a project-review-KIND gr commit from a materialized lane and print the
    ``gr:<sha>`` that `review open-project` consumes.

    This is the producer half of "one gr commit opens one exact multi-repo review":
    each repo of the materialized lane (see `lane create`, which records the fork
    base) is pinned at its RECORDED fork base .. current head (the recorded fork
    base, never HEAD^), so the review measures exactly what the lane changed. Then open it:

        gr2 review open-project <workspace> gr:<sha> <owner> <review-lane> --enter

    With ``--carry-range`` the commit ALSO carries each repo's range (format-patch
    base..head, captured from the lane), so a reviewer with neither the pre-push head
    nor the lane can reconstruct it from the commit alone; open-project reconstructs
    the head and asserts its TREE equals the pinned head's tree.

    A lane with no recorded fork base, or a repo not materialized, is refused (never
    silently pinned against a guessed base).
    """
    from . import workspace_snapshot as ws_snap
    ws = workspace_root.resolve()
    try:
        pins = project_review.pins_from_lane(ws, owner_unit, lane_name)
        ranges: Optional[dict[str, str]] = None
        committers: Optional[dict[str, str]] = None
        if carry_range:
            ranges = {}
            committers = {}
            for p in pins:
                lane_repo = _lane_repo_root(ws, owner_unit, lane_name, p.key)
                # Both range reads go through the real history, so a replace ref in the lane cannot change
                # what the review records.
                cap = gitops.real_history_run(lane_repo, "format-patch", f"{p.base}..{p.head}", "--stdout", binary=True)
                if cap.returncode != 0 or not cap.stdout.strip():
                    raise ValueError(f"cannot capture range for {p.key} from {lane_repo}: {grip._range_text(cap.stderr).strip() or 'empty range'}")
                ranges[p.key] = grip._range_text(cap.stdout)
                # Capture each commit's committer identity+date in apply order (oldest
                # first, the order format-patch/mailsplit use) so reconstruction can
                # re-stamp and reproduce the pinned head SHA, not merely its tree. The
                # lane repo holds the pre-push head; the remote does not.
                cm = gitops.real_history_run(lane_repo, "log", "--reverse", "--format=%cn%x09%ce%x09%cI", f"{p.base}..{p.head}")
                if cm.returncode != 0:
                    raise ValueError(f"cannot capture committer metadata for {p.key} from {lane_repo}: {cm.stderr.strip()}")
                committers[p.key] = cm.stdout
        spec = _review_call(project_review.make_spec, ws, pins, ranges=ranges, committers=committers)
    except (ValueError, ws_snap.WorkspaceSnapshotError) as exc:
        if _JSON_REFUSALS.get():
            _refuse_json("create_project_refused", str(exc), 2)
        typer.echo(f"refused: {exc}", err=True)
        raise typer.Exit(code=2)
    if json_output:
        typer.echo(json.dumps({
            "gr_commit": f"gr:{spec.grip_commit}",
            "sha": spec.grip_commit,
            "pins": [
                {"key": p.key, "repo": p.repo, "path": p.path, "base": p.base, "head": p.head}
                for p in spec.pins
            ],
        }, indent=2))
    else:
        typer.echo(f"gr:{spec.grip_commit}")
        for p in spec.pins:
            typer.echo(f"  {p.key}: {p.base[:12]}..{p.head[:12]} {p.repo}")


@review_app.command("open-project", hidden=True, cls=json_refusing(RootOptionalCommand))  # hidden alias for one release, dropped at 2.0 GA
def review_open_project(
    workspace_root: Path,
    commit: str = typer.Argument(..., help="The project-review-KIND gr commit (gr:<sha> or bare sha); create one with `review create-project`"),
    owner_unit: str = typer.Argument(..., help="Owner unit whose lane the review enters"),
    lane_name: str = typer.Argument(..., help="Review lane name to materialize into and enter"),
    enter: bool = typer.Option(False, "--enter", help="Materialize the pinned heads and enter the review lane (the only open mode)"),
    sources_json: Optional[Path] = typer.Option(None, "--sources-json", help="Pre-push key -> {source, branch} JSON; clones NORMALLY (full). Prefer --local-source, which keeps the blobless+sparse path"),
    local_source: list[str] = typer.Option(None, "--local-source", help="key=PATH: a local clone that holds a pre-push head. Tops the shared mirror up from it so the blobless+sparse ephemeral path runs without the head on the remote. Repeatable"),
    prior_cwd: Optional[Path] = typer.Option(None, "--prior-cwd", help="Directory to restore on `review exit-gr` (defaults to the current directory)"),
    allow_local: bool = typer.Option(False, "--allow-local", help="Permit filesystem repository identities (fixtures/tests)"),
    json_output: bool = typer.Option(False, "--json", help="Emit machine-readable JSON"),
    root: Optional[Path] = ROOT_OPTION,
) -> None:
    """MATERIALIZE a project review from a project-review-KIND gr commit and enter it.

    Resolves each pinned head from its RECORDED REMOTE through the shared bare mirror
    and clones the review lane blobless + sparse (the ephemeral path). For a PRE-PUSH
    head — a gated review head is absent on the remote by design — pass `--local-source
    <key>=<path>` naming a local clone that holds it; the mirror is topped up from that
    clone and the SAME blobless+sparse path runs (no full clone). `--sources-json` is
    the older escape hatch that clones normally (full) and is kept for compatibility.
    Writes a receipt so `review exit-gr` restores the prior lane and cwd and removes the
    disposable ephemeral tree. Contrast `review open --enter` on a bind commit, which RECONSTRUCTS a
    review-BIND commit by `git am` over a carried range and asserts tree equality. A
    commit of the wrong kind is refused, naming the kind it found.
    """
    if not enter:
        raise typer.BadParameter("--enter is required (materialization is the only open mode)")
    if sources_json is not None and local_source:
        raise typer.BadParameter("--sources-json (full clone) and --local-source (sparse) are mutually exclusive")
    from . import open_gr_review
    sha = _strip_gr_prefix(commit)
    sources = None
    if sources_json is not None:
        source_rows = json.loads(sources_json.read_text())
        sources = {key: (Path(row["source"]), row["branch"]) for key, row in source_rows.items()}
    local_sources: Optional[dict[str, Path]] = None
    if local_source:
        local_sources = {}
        for item in local_source:
            if "=" not in item:
                raise typer.BadParameter(f"--local-source must be key=PATH, got {item!r}")
            key, _, path = item.partition("=")
            local_sources[key.strip()] = Path(path.strip())
    outcome = _review_call(
        open_gr_review.open_gr_enter,
        workspace_root.resolve(), owner_unit, lane_name, sha, sources,
        prior_cwd=(prior_cwd.resolve() if prior_cwd is not None else Path.cwd()),
        allow_local=allow_local,
        local_sources=local_sources,
    )
    if json_output:
        typer.echo(json.dumps(project_review.outcome_payload(outcome), indent=2))
    else:
        typer.echo(f"status={outcome.status} lane={lane_name} review_root={outcome.review_root}")
        # A refusal a stranger cannot read is the worst exit point: print each
        # failure's reason on the DEFAULT output, not only under --json.
        for failure in outcome.failures:
            typer.echo(f"  refused[{failure.key}]: {failure.reason}")
    if outcome.status != "opened":
        raise typer.Exit(code=1)


@review_app.command("exit-gr", hidden=True, cls=json_refusing(RootOptionalCommand))  # hidden alias for one release, dropped at 2.0 GA
def review_exit_gr(
    workspace_root: Path,
    owner_unit: str = typer.Argument(..., help="Owner unit whose review lane to exit"),
    review_root: Path = typer.Argument(..., help="The review lane root written by `open-project --enter` (holds .grip-open-gr.json)"),
    actor: Optional[str] = typer.Option(None, "--actor", help="Actor recorded for the lane exit. Defaults to GR2_ACTOR, then human:<git user.name> at a terminal; there is no other default."),
    json_output: bool = typer.Option(False, "--json", help="Emit machine-readable JSON"),
    adopt_legacy: bool = typer.Option(False, "--adopt-legacy", help="Explicitly recover allocation from independent managed workspace review state before exit"),
    root: Optional[Path] = ROOT_OPTION,
) -> None:
    """Exit a MATERIALIZED project review opened by `open-project --enter`: pop the
    review lane and restore the prior lane, returning the prior cwd from the receipt.
    This is the project-tier exit; `review close` drops a single-repo `review open` lane.
    """
    from . import context as ctx_mod
    from . import open_gr_review

    try:
        actor_item = ctx_mod.resolve_actor(actor)
    except ctx_mod.ActorRefused as exc:
        if _JSON_REFUSALS.get():
            _refuse_json("actor_refused", str(exc), 4)
        typer.echo(str(exc), err=True)
        raise typer.Exit(code=4)
    ctx_mod.announce({"actor": actor_item}, root=None, quiet=ctx_mod.quiet_from_env())
    result = _review_call(
        open_gr_review.exit_gr_review,
        workspace_root.resolve(), owner_unit, review_root.resolve(), actor=actor_item.value, adopt_legacy=adopt_legacy,
    )
    if json_output:
        typer.echo(json.dumps({
            "restored_lane": result.restored_lane,
            "restored_cwd": result.restored_cwd,
            "gr_commit": result.gr_commit,
        }, indent=2))
    else:
        typer.echo(f"restored_lane={result.restored_lane} restored_cwd={result.restored_cwd}")


def _strip_gr_prefix(commit: str) -> str:
    """A review commit is addressed as ``gr:<sha>``; accept a bare sha too. A NUL byte is refused
    here, before the id reaches git or the filesystem (where it would raise ValueError)."""
    if "\x00" in commit:
        _refuse(f"invalid_id: review id {commit!r} contains a NUL byte; give a gr:<sha> review id")
    sha = commit[3:] if commit.startswith("gr:") else commit
    if not sha.strip():
        # An empty id is most often a refused command's output captured into a shell variable (ID=$(gr2 review
        # bind ...)). Without this it reaches the store as "" and comes back as "No review  is pinned".
        _refuse(f"invalid_id: the review id {commit!r} is empty; give gr:<sha>, or leave the id out when the "
                "workspace has exactly one pinned review")
    return sha


_PR_VERBS = frozenset({"create", "status", "checks", "view", "merge"})


def resolve_review_subject(
    root: Path, explicit_target: Optional[str] = None, verb: str = "show",
) -> tuple[str, list[dict[str, str]]]:
    """Read canonical member facts from an explicit or sole current bind.

    Consumers own their operations and group association. This reader neither
    creates a lane nor derives branch names from commit identity.
    """
    workspace = root.resolve()
    target = explicit_target if explicit_target is not None else _the_one_review_bind(
        workspace, verb, pr_verb=verb in _PR_VERBS)
    record = _review_call(grip.show_review_commit, workspace, _strip_gr_prefix(target))
    members = [
        {
            "key": member["key"],
            "path": member["path"],
            "remote": member["remote"],
            "base": member["base"],
            "commit": member["head"],
        }
        for member in record["members"]
    ]
    return record["id"], members


def _echo_notes(exc: BaseException) -> None:
    """Print what was attached to a propagating error (`add_note`), so a cleanup that could not
    finish is named next to the refusal instead of vanishing with it."""
    for note in getattr(exc, "__notes__", []):
        typer.echo(note, err=True)


_REVIEW_REFUSALS = (grip.GripReviewRefused, grip.GripCorruptError, grip.StoreSetupRefused,
                    grip.AlphaRootRefused, grip.Gr1RootRefused, grip.ReviewStoreAbsent, grip.GripInitError)


def _review_refusal(exc: BaseException) -> tuple[str, str, list[str]]:
    """Name an engine refusal: its code, the sentence after the code, and any remedy lines."""
    if isinstance(exc, grip.GripReviewRefused):
        extra = []
        if exc.refusal == "head_already_on_remote":
            extra = [next_steps.head_already_on_remote()]
        elif exc.refusal == "head_behind_remote_branch":  # observed is "<branch> <remote tip>"
            extra = [next_steps.head_behind_remote_branch(str(exc.observed).split()[-1])]
        elif exc.refusal == "remote_branch_diverged":
            extra = [next_steps.remote_branch_diverged()]
        elif exc.refusal == "at_base_not_ancestor":  # expected is the base, observed the ref's live tip
            extra = [next_steps.at_base_not_ancestor(str(exc.observed))]
        elif exc.refusal == "at_base_unreachable":  # observed is the remote
            extra = [next_steps.at_base_unreachable()]
        elif exc.refusal == "at_base_tip_unfetchable":  # expected is the ref's tip, observed the remote
            extra = [next_steps.at_base_tip_unfetchable()]
        elif exc.refusal == "pushed_branch_ambiguous":  # observed is the branches that hold the head
            extra = next_steps._pushed_branch_ambiguous(str(exc.observed))
        elif exc.refusal == "base_not_live_head" and exc.expected in _TRACKING_BASES.get():
            row = _TRACKING_BASES.get()[exc.expected]  # expected is the base, observed the remote's live tip
            branch = str(row["ref"]).removeprefix("refs/heads/")
            extra = [_stale_tracking_step(str(row["source"]), branch, str(row["key"]))]
        if exc.refusal == "unresolved_merge":  # a member and its unmerged paths, not two values that disagreed
            return exc.refusal, f"{exc.expected}: {exc.observed}", extra
        return exc.refusal, f"expected {exc.expected!r}, observed {exc.observed!r}", extra
    if isinstance(exc, grip.GripCorruptError):
        return "corrupt", str(exc), []
    if isinstance(exc, grip.StoreSetupRefused):
        return "store_init_refused", str(exc), []
    if isinstance(exc, grip.AlphaRootRefused):
        return "alpha_root", str(exc), []
    if isinstance(exc, grip.Gr1RootRefused):
        return "gr1_root", str(exc), []
    if isinstance(exc, grip.FullRootReadRefused):  # its pins are there; the read does not take a full root yet
        return "not_initialized", str(exc), []
    if isinstance(exc, grip.ReviewStoreAbsent):
        # A native root where nothing has been bound. Not a setup error, so no remedy that
        # sends the caller back to the verb they already ran.
        return "not_bound", str(exc), []
    # GripInitError: the engine's own message already names what's missing, where, and the one
    # remedy (`store init`, or the way to the enclosing workspace). A second remedy appended here
    # gave an empty root two that both refused.
    return "not_initialized", str(exc), []


def _review_call(fn, *args, **kwargs):
    """Run an engine review function, converting a refusal or corruption into a
    clean nonzero exit (code 2) with real error text on stderr — never a
    traceback. The thin CLI is glue over the engine, and glue is exactly where a
    caught exception can turn into a silent success; this makes the loud engine
    failure surface loudly, not swallowed and not as a Python stack trace."""
    try:
        return fn(*args, **kwargs)
    except _REVIEW_REFUSALS as exc:
        if _JSON_REFUSALS.get():
            raise  # the --json command class prints it as one object
        _refuse_text(exc)
    except OpenGrReviewError as exc:
        # open-project's engine refuses with its own error (e.g. a pinned head that was
        # never published); left uncaught it exits 1 with nothing printed.
        if _JSON_REFUSALS.get():
            _refuse_json("open_refused", str(exc), 2)
        typer.echo(f"open_refused: {exc}", err=True)
        raise typer.Exit(code=2)


def _refuse_text(exc: BaseException) -> NoReturn:
    refusal, message, extra = _review_refusal(exc)
    prefix = "refused: " if isinstance(exc, grip.GripReviewRefused) else ""
    typer.echo(f"{prefix}{refusal}: {message}", err=True)
    for line in extra:
        typer.echo(line, err=True)
    _echo_notes(exc)
    raise typer.Exit(code=2)


def _refuse_json(refusal: str, message: str, code: int, notes: list[str] = ()) -> NoReturn:
    """A --json reader's refusal: one JSON object on stdout naming it, and the same exit code as the text form."""
    typer.echo(json.dumps({"status": "refused", "refusal": refusal, "message": message, "notes": list(notes)}, indent=2))
    raise typer.Exit(code=code)


_ROW_REQUIRED = ("key", "remote", "base", "head")
# Every field of a rows-json entry is a string; a JSON number/bool/null/object
# in any of them must refuse cleanly, not traceback downstream on a string op.
_ROW_STRING_FIELDS = ("key", "remote", "base", "head", "path", "ref", "title", "body", "source", "range", "visibility")
_ROW_ALLOWED = set(_ROW_STRING_FIELDS)


def _normalize_review_row(raw: object, index: int) -> dict:
    """Fill a rows-json entry to the shape create_review_bind_commit expects:
    key/remote/base/head required; path defaults to key, ref to "" (the remote's HEAD branch, resolved at pin time),
    title/body to empty, source resolved to an absolute path when present."""
    if not isinstance(raw, dict):
        raise typer.BadParameter(f"each rows-json entry must be a JSON object, got {type(raw).__name__}")
    # An entry with no string key is named by its 1-based place in the file.
    label = repr(raw["key"]) if isinstance(raw.get("key"), str) and raw["key"] else f"#{index}"
    # Type BEFORE presence: a number in a string field is a wrong-type error, not
    # a missing one, and must be named before the string ops downstream see it.
    for f in _ROW_STRING_FIELDS:
        if f in raw and not isinstance(raw[f], str):
            raise typer.BadParameter(
                f"rows-json entry {label} field {f!r} must be a string, "
                f"got {type(raw[f]).__name__}"
            )
    missing = [f for f in _ROW_REQUIRED if not raw.get(f)]
    if missing:
        hint = '; the member is named by "key", not "repo"' if "key" in missing and "repo" in raw else ""
        raise typer.BadParameter(f"rows-json entry {label} is missing {', '.join(missing)}{hint}")
    # A key bind does not read (range_patch for range, a typo) would drop silently; one plain line, not a panel.
    unknown = sorted(raw.keys() - _ROW_ALLOWED)
    if unknown:
        typer.echo(f"rows-json entry {label}: unknown field(s) {unknown}; allowed: {sorted(_ROW_ALLOWED)}", err=True)
        raise typer.Exit(2)
    row = {
        "key": raw["key"], "remote": raw["remote"], "base": raw["base"], "head": raw["head"],
        "path": raw.get("path") or raw["key"], "ref": raw.get("ref", ""),
        "title": raw.get("title", ""), "body": raw.get("body", ""),
        # A missing key or "" stays "" (undeclared, which publish reads as public); a given value must be one of the two.
        "visibility": raw.get("visibility") or "",
    }
    if row["visibility"] and row["visibility"] not in ("public", "private"):
        raise typer.BadParameter(
            f"rows-json entry {raw['key']!r} field 'visibility' must be public or private, got {row['visibility']!r}"
        )
    if raw.get("source") and raw.get("range"):
        raise typer.BadParameter(
            f"rows-json entry {raw['key']!r}: 'source' and 'range' are mutually exclusive"
        )
    if raw.get("source"):
        row["source"] = str(Path(raw["source"]).resolve())
    if raw.get("range"):
        range_path = Path(raw["range"])
        try:
            row["range_patch"] = grip._range_text(range_path.read_bytes())
        except OSError as exc:
            raise typer.BadParameter(
                f"rows-json entry {raw['key']!r} range {range_path}: range_unreadable: {exc.strerror or exc}"
            )
    return row


def _pin_rows(workspace_root: Optional[Path], rows: list[dict], ratified: Optional[str] = None) -> str:
    """Pin `rows` as one review gr commit and record `review.bound`; returns the commit. The one writer behind
    `review pin` and `pr create --repo-path`, so both make the same pin from the same rows, under the same refusals."""
    bind_root = _resolve_workspace_root(workspace_root)
    commit = _review_call(grip.create_review_bind_commit, bind_root, rows, ratified=ratified)
    emit_after_outcome(
        event_type=EventType.REVIEW_BOUND,
        workspace_root=Path(bind_root).resolve(),
        actor="system",
        owner_unit="workspace",
        payload={"bind_commit": f"gr:{commit}", "repos": [str(r.get("key", "")) for r in rows]},
    )
    return commit


def _parse_visibility_flags(values: list[str]) -> dict[str, str]:
    """``--visibility NAME=public|private`` values as {name: visibility}; refuses a malformed, repeated or unknown value."""
    declared: dict[str, str] = {}
    for value in values:
        name, sep, vis = value.partition("=")
        name, vis = name.strip(), vis.strip()
        if not sep or not name:
            raise typer.BadParameter(f"--visibility {value!r}: expected NAME=public or NAME=private")
        if vis not in ("public", "private"):
            raise typer.BadParameter(f"--visibility {value!r}: visibility must be public or private, got {vis!r}")
        if name in declared:
            raise typer.BadParameter(f"--visibility names {name!r} more than once")
        declared[name] = vis
    return declared


class _RepinRowsUnread(Exception):
    """review pin's rows could not be read, so a printed repin cannot carry --visibility."""


def _repin_visibility(ws: Path, shown: list[dict]) -> dict[str, str]:
    """Each refused member's declared visibility, keyed the way `review pin <ws>` keys its rows: by the row
    review_members.changed_member_rows builds for the member at the same path, so a printed --visibility never
    names a key pin refuses. A member pin would not pin again is left out."""
    from . import review_members

    try:
        rows = review_members.changed_member_rows(Path(ws).resolve()).rows
    except Exception as exc:  # pin refuses the same workspace; the caller says why the printed repin has no flags
        raise _RepinRowsUnread(str(exc)) from exc
    key_by_path = {r["path"]: r["key"] for r in rows}
    return {key_by_path[m["path"]]: m["visibility"] for m in shown if m.get("visibility") and m["path"] in key_by_path}


def _apply_visibility_flags(rows: list[dict], declared: dict[str, str]) -> None:
    """Set each declared member's visibility on its row, before anything is pinned. Refuses a name that is not a row
    being pinned, and a --rows-json row that already carries its own visibility: two declarations for one member
    would leave one of them silently ignored."""
    keys = {str(r.get("key")) for r in rows}
    unknown = sorted(n for n in declared if n not in keys)
    if unknown:
        raise typer.BadParameter(
            f"--visibility names {', '.join(map(repr, unknown))}, which is not a member being pinned "
            f"(pinning: {', '.join(map(repr, sorted(keys)))}); no review id was minted"
        )
    for row in rows:
        vis = declared.get(str(row.get("key")))
        if vis is None:
            continue
        if row.get("visibility"):
            raise typer.BadParameter(
                f"--visibility {row['key']}={vis} and the row's own \"visibility\" both declare {row['key']!r}; "
                "give it in one place; no review id was minted"
            )
        row["visibility"] = vis


@review_app.command("pin")
def review_bind(
    ctx: typer.Context,
    workspace_root: Optional[Path] = typer.Argument(None),
    key: Optional[str] = typer.Option(None, "--repo", help="Repository key for a single pinned row"),
    remote: Optional[str] = typer.Option(None, "--remote", help="Remote URL or absolute path of the row (relative paths and remote names are not resolved from your shell's directory)"),
    base: Optional[str] = typer.Option(None, "--base", help="Base SHA (must be the live remote head of --ref)"),
    head: Optional[str] = typer.Option(None, "--head", help="Reviewed head SHA (the pre-push head under review)"),
    ref: str = typer.Option("", "--ref", show_default=False, help="Target ref whose live head must equal --base (default: the remote's HEAD branch, as ls-remote --symref reports it)"),
    path: Optional[str] = typer.Option(None, "--path", help="Workspace path for the row (defaults to --repo)"),
    source: Optional[Path] = typer.Option(None, "--source", help="Author clone holding the pre-push head; required to carry the range so `review open` can reconstruct"),
    from_range: Optional[Path] = typer.Option(None, "--from-range", help="A frozen range.patch (freeze-public-range.sh output). Carries the range so `review open` reconstructs, deriving the head-tree by applying it over --base in a throwaway clone — NO author clone that holds the head is needed. Exclusive with --source. It does not read the repo, remote, base or head from the patch: give --repo, --remote, --base and --head too. A head that is a merge has no patch form; pin it with --source and a repository that holds the head and the base (the clone it was made in, or this host's review mirror of the remote)."),
    at_base: bool = typer.Option(False, "--at-base", help="With --from-range: pin at --base, the dev the range was cut on, even when --ref has moved past it; read-only (nothing is rebased) and recorded in the pin as at-base"),
    title: str = typer.Option("", "--title", help="Platform title text (NORM-hashed into the object)"),
    body: str = typer.Option("", "--body", help="Platform body text (NORM-hashed into the object)"),
    rows_json: Optional[Path] = typer.Option(None, "--rows-json", help="A JSON file with a list of row objects (key/remote/base/head, optional path/ref/title/body; source or range is optional on a single row but required on every row when the file holds more than one); pins ALL rows into ONE gr commit. Exclusive with the single-row flags."),
    ratified: Optional[str] = typer.Option(None, "--ratified", help="gr:<id> of an earlier pin of this same head that was stamped: the one way to pin a --head already on the remote; recorded in the review"),
    members: Optional[str] = typer.Option(None, "--members", help="With no rows given: pin only these members (comma-separated names)"),
    visibility: Optional[list[str]] = typer.Option(None, "--visibility", help="NAME=public|private, repeatable: declare a pinned member's visibility (publish refuses a review of several members unless each one declares it); a --rows-json row that carries its own \"visibility\" refuses this flag for that member"),
) -> None:
    """Pin a review gr commit for one or more repository rows; print ``gr:<commit>``.

    With no row given at all, every member whose checkout is ahead of the commit the workspace records for it is
    pinned; a member the workspace records no pin for is pinned when its checkout is ahead of the live head of its ref,
    which is then its base. The set is refused when such a member is on a detached HEAD, when the live head of its ref
    cannot be read, when its checkout is behind that head or does not hold it, or when such members are on different
    branches. The rows chosen are printed BEFORE anything is pinned (a pin is a local ref, so it can be thrown away,
    but a run with no terminal cannot stop in between); --members narrows, and it refuses when no member is ahead. Otherwise one
    row, which needs all four of --repo, --remote, --base and --head (with --source or --from-range to carry the range),
    or many from --rows-json (all in ONE commit). For every row, reads the live remote head of its ref and refuses
    before writing if base is not that head (behind-must-be-0) or if head is
    already on the remote without --ratified. That printed id is the whole artifact.
    """
    single = any(v is not None for v in (key, remote, base, head))
    nothing_given = rows_json is None and not single and source is None and from_range is None
    declared = _parse_visibility_flags(visibility or [])
    if at_base and from_range is None:
        raise typer.BadParameter("--at-base requires --from-range")
    if members is not None and not nothing_given:
        raise typer.BadParameter("--members only narrows the members chosen when no row is given")
    if nothing_given:
        # Presence, not value: explicitly empty text or the default ref still carries intent.
        supplied = [
            f"--{name}" for name in ("title", "body", "path", "ref")
            if ctx.get_parameter_source(name) == ParameterSource.COMMANDLINE
        ]
        if supplied:
            raise typer.BadParameter(
                f"{', '.join(supplied)} requires an explicit row: give --repo/--remote/--base/--head "
                "or --rows-json; these flags do not apply to inferred members"
            )
        from . import declared_sets, lane_downstream, review_members

        bind_root = _resolve_workspace_root(workspace_root)
        try:
            choice = review_members.changed_member_rows(
                Path(bind_root).resolve(), [m.strip() for m in members.split(",") if m.strip()] if members else None
            )
        except (lane_downstream.MembersUnreadable, lane_downstream.PinConflict, declared_sets.DeclaredSetError) as exc:
            raise typer.BadParameter(f"{exc}; fix the file, or name the row with --repo/--remote/--base/--head or --rows-json")
        except commit_ops.LaneAmbiguous as exc:  # one plain line, as _refuse_text prints: a usage panel wraps it
            typer.echo(f"{exc.refusal}: {exc}", err=True)
            raise typer.Exit(code=2)
        if choice.refused:
            raise typer.BadParameter(
                f"cannot pin: {'; '.join(choice.refused)}. A member named here may carry part of this change (or, with no "
                "workspace pin, cannot take the live head as its base), and binding the other members "
                "alone could review part of the change set; "
                "no review id was minted. Make the pin readable in that checkout (gr2 store materialize, or fetch "
                "the pin) and pin again, or name the rows with --repo/--remote/--base/--head or --rows-json. To leave a "
                "member out on purpose, name the others with --members"
            )
        if not choice.rows:
            if not choice.skipped:
                raise typer.BadParameter(
                    "nothing to pin: this workspace declares no members (no workspace spec, no grip.toml, and no member "
                    "in a full root's .gitmodules at HEAD); give the row with --repo/--remote/--base/--head or --rows-json"
                )
            why = "; ".join(choice.skipped)
            if choice.carried:
                steps = " and ".join(f"`gr2 promote {shlex.quote(m)}`" for m in choice.carried)
                others = [s for s in choice.skipped if s.split(" ", 1)[0] not in choice.carried]
                raise typer.BadParameter(
                    f"nothing to pin: {', '.join(choice.carried)} carries a change on the root that is not yet a member "
                    f"commit, and a pin binds member commits. Run {steps}, then pin again"
                    + (f" (also not pinned: {'; '.join(others)})" if others else "")
                )
            raise typer.BadParameter(
                f"nothing to pin: no member's checkout is ahead of the workspace's pin ({why}). Commit in a member's checkout "
                "first, or give the row with --repo/--remote/--base/--head or --rows-json"
            )
        for row in choice.rows:
            ahead = (f"the live head of {row['ref']}" if row['key'] in choice.live else
                     f"its remote-tracking tip origin/{row['ref'].removeprefix('refs/heads/')}" if row['key'] in choice.tracking else "the workspace's pin")
            typer.echo(f"gr2: pin {row['key']} {row['base'][:12]}..{row['head'][:12]} (its checkout is ahead of {ahead})", err=True)
        if choice.skipped:
            typer.echo(f"gr2: not pinned: {'; '.join(choice.skipped)}", err=True)
        rows = choice.rows
    elif rows_json is not None:
        if single or source is not None or from_range is not None:
            raise typer.BadParameter("--rows-json is exclusive with --repo/--remote/--base/--head/--source/--from-range")
        try:
            text = rows_json.read_text()
        except OSError as exc:
            raise typer.BadParameter(f"--rows-json {rows_json}: {exc.strerror or exc}")
        try:
            raw = json.loads(text)
        except json.JSONDecodeError as exc:
            raise typer.BadParameter(f"--rows-json {rows_json}: invalid JSON ({exc})")
        if not isinstance(raw, list) or not raw:
            raise typer.BadParameter("--rows-json must be a non-empty JSON list of row objects")
        rows = [_normalize_review_row(r, i) for i, r in enumerate(raw, 1)]
    else:
        missing = [f"--{n}" for n, v in (("repo", key), ("remote", remote), ("base", base), ("head", head)) if not v]
        if missing:
            raise typer.BadParameter(f"{', '.join(missing)} required without --rows-json")
        if source is not None and from_range is not None:
            raise typer.BadParameter("--source and --from-range are mutually exclusive")
        row = {
            "key": key, "remote": remote, "path": path or key,
            "head": head, "base": base, "ref": ref, "title": title, "body": body,
        }
        if source is not None:
            row["source"] = str(source.resolve())
        if from_range is not None:
            try:
                row["range_patch"] = grip._range_text(from_range.read_bytes())
            except OSError as exc:
                raise typer.BadParameter(f"--from-range {from_range}: range_unreadable: {exc.strerror or exc}")
            if at_base:
                row["at_base"] = True
        rows = [row]
    _apply_visibility_flags(rows, declared)
    if len(rows) > 1:
        # A review over several members merges only on a `set` record, and `check set` needs every member's objects;
        # a row with neither a source nor a range would mint an id that can never be set-checked or merged.
        bare = [str(r.get("key")) for r in rows if not r.get("source") and not r.get("range_patch")]
        if bare:
            raise typer.BadParameter(
                f"cannot pin {len(rows)} members without each one's source: {', '.join(bare)} carries neither a "
                "\"source\" (the author clone that holds its head) nor a \"range\". `check set` needs every member's "
                "objects to test them together at the pinned heads, and a review over several members merges only on "
                "that record. No review id was minted; add the source or range to each row and pin again"
            )
    _TRACKING_BASES.set({row["base"]: row for row in rows if row["key"] in choice.tracking}
                        if nothing_given and choice.tracking else {})
    commit = _pin_rows(workspace_root, rows, ratified)
    typer.echo(f"gr:{commit}")


# `bind` is the earlier name of `review pin`; it stays as an alias with the same options and output.
review_app.command("bind", hidden=True, help="Alias of `review pin`.")(review_bind)


def _review_lane_workspace(lane_dir: Path) -> Path | None:
    """The workspace a review lane was opened from, read from its open-gr marker, or None
    (no marker, one written before the marker named its workspace, or a recorded workspace
    that no longer exists)."""
    from . import open_gr_review

    marker_path = open_gr_review.find_marker(lane_dir)
    if marker_path is None:
        return None
    try:
        recorded = json.loads(marker_path.read_text()).get("workspace_root")
    except (OSError, ValueError, AttributeError):
        return None
    if not isinstance(recorded, str) or not recorded:
        return None
    # Only a workspace that still exists: `emit` creates the outbox's parents, so a recorded
    # path that is gone (the workspace was moved or deleted, or the lane came from another
    # machine) would otherwise be silently recreated as an empty `.grip/events`.
    path = Path(recorded)
    # `.grip/` can be absent on a native root that has bound nothing else yet (a bind writes its
    # record as a ref in the root's `.git`), so "still a workspace" is the root's own test.
    return path if grip_dir(path).is_dir() or _is_workspace_root(path) else None


def _downstream_line(block: dict | None) -> str:
    """The lane verdict's last line: what was tested together, in words that cannot read as more than it was."""
    if not isinstance(block, dict):
        return "downstream: not recorded"
    status = block.get("status")
    if status == "ran":
        parts = [f"changed {', '.join(block['changed']) or '(none)'}"]
        for role in ("downstream", "upstream"):
            if block.get(role):
                parts.append(f"{role} {', '.join(block[role])}")
        sources = block.get("sources") or {}
        taking = set(block.get("upstream") or []) | set(block.get("downstream") or [])
        local = [n for n in sorted(taking) if sources.get(n, {}).get("source") == "local checkout"]
        if local:
            parts.append(f"{', '.join(local)} taken from the local checkout, not checked against its remote")
        return "downstream: ran (" + "; ".join(parts) + ")"
    if status == "selected":
        return "downstream: selected, nothing beyond the lane's own members"
    if status == "skipped":
        return f"downstream: skipped ({block.get('reason', '')})"
    return f"downstream: not examined ({block.get('reason', '')})"


def _emit_review_run(lane_dir: Path, event_type: EventType, payload: dict) -> None:
    """`review.run_completed` / `review.run_refused`, after the receipt is written."""
    workspace = _review_lane_workspace(lane_dir)
    if workspace is None:
        return
    from . import open_gr_review

    marker_path = open_gr_review.find_marker(lane_dir)
    gr_commit = json.loads(marker_path.read_text()).get("gr_commit", "") if marker_path else ""
    emit_after_outcome(
        event_type=event_type,
        workspace_root=workspace,
        actor="system",
        owner_unit="workspace",
        payload={"bind_commit": f"gr:{gr_commit}", "lane_dir": str(lane_dir), **payload},
    )


def _emit_review_opened(workspace_root: Path, sha: str, lane_dir: Path, results: dict) -> None:
    """`review.opened`, after the lane exists and its marker is written: the outcome is real
    whatever the outbox does, so a sink failure is reported, not raised."""
    emit_after_outcome(
        event_type=EventType.REVIEW_OPENED,
        workspace_root=workspace_root,
        actor="system",
        owner_unit="workspace",
        payload={
            "bind_commit": f"gr:{sha}",
            "lane_dir": str(lane_dir),
            "repos": {
                key: {"tree_match": res["bound_head_tree"] == res["reconstructed_tree"]}
                for key, res in results.items()
            },
        },
    )


def _echo_sparse_note(result: dict[str, str]) -> None:
    """A lane cloned sparse by a profile holds only the profile's paths, so a grep inside it that finds no
    callers is not a census. Say so once, and name the search that covers the whole tree: the lane holds
    the head, and its blobless clone fetches the paths left out when a grep needs them. Keyed on files
    actually left out (skip-worktree entries), since a profile of `/*` turns sparse mode on and excludes
    nothing."""
    lane = str(result["lane"])
    listed = gitops.run(Path(lane), "ls-files", "-t")
    if listed.returncode != 0:
        typer.echo(f"sparse: cannot list the lane's files ({listed.stderr.strip()[:120]}); "
                   f"a grep inside it may not cover the tree")
        return
    entries = listed.stdout.splitlines()
    skipped = sum(1 for entry in entries if entry.startswith("S "))
    if not skipped:
        return
    typer.echo(f"sparse: {skipped} of {len(entries)} files not checked out "
               f"(profile {shlex.quote(result['profile'])}); "
               f"search the whole tree with git -C {shlex.quote(lane)} grep <pattern> "
               f"{shlex.quote(result['reconstructed_head'])}")


@review_app.command("open-gr", hidden=True, cls=json_refusing(RootOptionalCommand))  # hidden alias for one release, dropped at 2.0 GA
def review_open_gr(
    workspace_root: Path,
    commit: str = typer.Argument(..., help="The pinned review commit, as gr:<sha> or a bare sha"),
    key: Optional[str] = typer.Option(None, "--repo", help="Repository key to materialize; omit to materialize every pinned row into <lane-dir>/<key>"),
    lane_dir: Path = typer.Option(..., "--lane-dir", help="Directory to materialize into (the row's clone for one --repo, or a parent holding one subdir per row)"),
    enter: bool = typer.Option(False, "--enter", help="Materialize the reconstruction (the only open mode)"),
    json_output: bool = typer.Option(False, "--json", help="Emit machine-readable JSON"),
    root: Optional[Path] = ROOT_OPTION,
) -> None:
    """RECONSTRUCT a review lane from a review-BIND commit: clone the recorded remote,
    check out the bound base, ``git am`` the carried range, and assert the resulting
    tree equals the bound head-tree. A tree mismatch refuses. With no --repo, every
    bound row is reconstructed into its own subdirectory of --lane-dir. Contrast
    `review open-project`, which MATERIALIZES a project-review-KIND commit's pinned
    heads from their recorded remotes and enters the review lane."""
    if not enter:
        raise typer.BadParameter("--enter is required (reconstruction is the only open mode)")
    sha = _strip_gr_prefix(commit)
    root = lane_dir.resolve()
    # close-gr reclaims the WHOLE --lane-dir, so open-gr must OWN it: refuse a
    # pre-existing non-empty dir rather than write a lane into someone's files and
    # let teardown remove them. An absent or empty dir is fine (open-gr fills it).
    if root.exists() and any(root.iterdir()):
        if _JSON_REFUSALS.get():
            _refuse_json("lane_dir_not_empty", f"--lane-dir {root} exists and is not empty; pass a fresh directory", 2)
        typer.echo(
            f"refused: lane_dir_not_empty: --lane-dir {root} exists and is not empty; "
            "pass a fresh directory (`review close` reclaims the whole lane)",
            err=True,
        )
        raise typer.Exit(code=2)
    if key is None:
        keys = _review_call(grip.review_row_keys, workspace_root.resolve(), sha)
        if not keys:
            typer.echo("refused: no_rows: the gr commit pins no repository rows", err=True)
            raise typer.Exit(code=2)
        if len(keys) == 1:
            # review-run door 3: a SINGLE bound row with no --repo materializes into
            # --lane-dir ITSELF (the lane IS the clone), exactly as `--repo <key>` would,
            # so the marker sits AT the tree root and `review run <lane-dir>` works.
            # Laying the one row out under <lane-dir>/<key> put the marker one level
            # ABOVE the only tree, after which neither `review run <lane-dir>` (no git
            # repo there) nor `review run <lane-dir>/<key>` (no marker there) could run.
            key = keys[0]
        else:
            _review_call(grip.require_reconstructable, workspace_root.resolve(), sha, keys)
            results = {
                row_key: _review_call(
                    grip.reconstruct_review_lane, workspace_root.resolve(), sha, row_key, root / row_key, reader=True
                )
                for row_key in keys
            }
            from . import open_gr_review
            from .review_allocation import record_created_allocation
            record_created_allocation(workspace_root.resolve(), root, "workspace", root.name,
                                      [root / row_key for row_key in keys], disposable=True)
            open_gr_review.write_open_gr_marker(root, sha, results, workspace_root.resolve())
            _emit_review_opened(workspace_root.resolve(), sha, root, results)
            if json_output:
                typer.echo(json.dumps(results, indent=2))
            else:
                for row_key, res in results.items():
                    match = res["bound_head_tree"] == res["reconstructed_tree"]
                    typer.echo(f"{row_key}: lane={res['lane']} tree_match={match} "
                               f"source={res['source']} profile={res['profile']}")
                    _echo_sparse_note(res)
            return
    result = _review_call(
        grip.reconstruct_review_lane, workspace_root.resolve(), sha, key, root, reader=True
    )
    from . import open_gr_review
    from .review_allocation import record_created_allocation
    record_created_allocation(workspace_root.resolve(), root, "workspace", root.name, [root], disposable=True)
    open_gr_review.write_open_gr_marker(root, sha, {key: result}, workspace_root.resolve())
    _emit_review_opened(workspace_root.resolve(), sha, root, {key: result})
    if json_output:
        typer.echo(json.dumps(result, indent=2))
    else:
        typer.echo(f"lane: {result['lane']}")
        typer.echo(f"bound_head: {result['bound_head']}")
        typer.echo(f"reconstructed_head: {result['reconstructed_head']}")
        typer.echo(f"tree_match: {result['bound_head_tree'] == result['reconstructed_tree']}")
        typer.echo(f"source: {result['source']}  profile: {result['profile']}")
        _echo_sparse_note(result)


@review_app.command("close-gr", hidden=True, cls=json_refusing(typer.core.TyperCommand))  # hidden alias for one release, dropped at 2.0 GA
def review_close_gr(
    lane_dir: Path = typer.Argument(..., help="The review reconstruction lane (the --lane-dir from `review open --enter`) to reclaim"),
    json_output: bool = typer.Option(False, "--json", help="Emit machine-readable JSON"),
    workspace: Optional[Path] = typer.Option(None, "--workspace", help="Owning workspace for recovery after target deletion"),
) -> None:
    """Reclaim a `review open --enter` reconstruction lane: verify its marker and
    remove the disposable tree. The teardown counterpart to `review open --enter`; it
    needs no OWNER_UNIT, because a reconstruction pushes no lane and changes no cwd.
    Refuses a directory without a review marker rather than remove an arbitrary path."""
    from . import open_gr_review
    lane_workspace = workspace or _review_lane_workspace(lane_dir.resolve())
    try:
        result = open_gr_review.close_open_gr_lane(lane_dir.resolve(), workspace_root=workspace)
    except open_gr_review.OpenGrReviewError as exc:
        if _JSON_REFUSALS.get():
            _refuse_json("open_refused", str(exc), 2)
        typer.echo(f"refused: {exc}", err=True)
        raise typer.Exit(code=2)
    if lane_workspace is not None:
        emit_after_outcome(
            event_type=EventType.REVIEW_CLOSED,
            workspace_root=lane_workspace,
            actor="system",
            owner_unit="workspace",
            payload={"bind_commit": f"gr:{result['gr_commit']}", "lane_dir": str(result["reclaimed"])},
        )
    if json_output:
        typer.echo(json.dumps(result, indent=2))
    else:
        typer.echo(f"reclaimed {result['reclaimed']} (gr:{result['gr_commit']})")
        preserved = result.get("preserved_runs", [])
        if preserved:
            for item in preserved:
                typer.echo(f"review-run receipt kept at {item['receipt']}")
                if item.get("log"):
                    typer.echo(f"review-run output log kept at {item['log']}")


@review_app.command("run", cls=json_refusing(typer.core.TyperCommand))
def review_run(
    lane_dir: Optional[Path] = typer.Argument(None, help="Review reconstruction lane; defaults to the unique enclosing review marker"),
    package: Optional[str] = typer.Option(None, "--package", help="Importable package name that ties the install to the lane (its __file__ must resolve under the lane). Optional if the lane's .review-install declares `package`."),
    python: Optional[str] = typer.Option(None, "--python", help="Interpreter to build the lane venv from; defaults to the running interpreter. Recorded in the receipt."),
    system_site_packages: bool = typer.Option(False, "--system-site-packages", help="Create the lane venv with --system-site-packages (host tools visible)"),
    install: Optional[str] = typer.Option(None, "--install", help="Install command (shell-split); `{venv}` and `{lane}` are substituted per token, same as the .review-install hint. Defaults to the lane's .review-install hint, else `<venv python> -m pip install -e <lane>`"),
    runner: Optional[str] = typer.Option(None, "--runner", help="Test runner: pytest (default), cargo, jest, or junit-xml. With a non-pytest runner the venv/install/import steps are skipped; counts come from the runner's summary line or fresh JUnit XML reports. Defaults to the lane's .review-install `runner`."),
    test: Optional[str] = typer.Option(None, "--test", help="Test command (shell-split) for a non-pytest runner, e.g. `cargo test` or `npx jest`. Defaults to the lane's .review-install `test` line, so a stranger types nothing."),
    reports: Optional[str] = typer.Option(None, "--reports", help="JUnit XML report glob for `--runner junit-xml`. Defaults to `**/build/test-results/**/*.xml`; only reports written during this run count."),
    order: Optional[str] = typer.Option(None, "--order", help=(
        "A multi-repo lane: the member keys, comma-separated, in the order they install and run "
        "(every member once). Without it the order is derived from each member's declared "
        "dependencies: a member installs after every other member named in its "
        "[project].dependencies, and otherwise keeps the marker's order, sorted by key. A cycle "
        "is refused by name; this flag is the way to choose an order anyway."
    )),
    no_downstream: bool = typer.Option(False, "--no-downstream", help=(
        "A multi-repo lane: test only the lane's own members. By default the workspace's other members are put "
        "in the lane at their pins and the ones that depend on a changed member are tested too; this records "
        "`downstream: skipped` in the receipt and the verdict line, so the narrower claim stays visible."
    )),
    json_output: bool = typer.Option(False, "--json", help="Emit the receipt as JSON"),
    pytest_args: Optional[List[str]] = typer.Argument(None, help="Args passed to pytest after `--` (every -k/-p/path filter is recorded)"),
) -> None:
    """The review-owned in-lane test run. For the default pytest runner: create
    `<lane>/.venv`, install the reconstructed tree, and run pytest — only after the
    lane's tree is proven to equal the pinned head-tree and the import resolves under the
    lane. For a non-pytest runner (`--runner cargo|jest`, or the lane's `.review-install`
    declares one), the language-agnostic tree checks still run, then the declared test
    command runs in the lane. Counts always come from the runner's own summary line,
    never the exit code; a zero-test or unparseable run is a refusal, not a green.

    Install instructions come from the reviewed repo itself, in a tracked
    `.review-install` file at the repo root, read whenever flags are
    omitted. Four `key = value` lines are recognised: `install` (the command that
    installs the lane tree; `{venv}` and `{lane}` are substituted per token after
    shell-splitting, so a lane path containing a space stays one token), `package`
    (the importable module name run must prove resolves inside the lane), and
    `runner`/`test` (a non-pytest test command), and `reports` (the JUnit XML glob
    for `junit-xml`). Comments (`#`) and blank lines are
    skipped; an unrecognised key is a refusal (`bad_hint`), not a silent skip. A
    repo with no `.review-install` must pass `--install` and/or `--package` on the
    command line; with neither, run refuses (`no_package`). The tree must be
    pip-installable (a `pyproject.toml` or `setup.py` declaring an importable
    package); a directory of loose scripts fails at the install step.
    """
    import shlex

    from . import review_run as rr

    # Resolve runner + test command from the flags, else the lane's .review-install hint,
    # so a stranger who cloned a repo that declares itself types nothing.
    try:
        lane_dir = rr.resolve_run_lane(lane_dir)
        hint = rr.read_install_hint(lane_dir.resolve()) or {}
    except rr.ReviewRunRefused as exc:
        typer.echo(f"refused: {exc}", err=True)
        if json_output:
            typer.echo(json.dumps({"kind": "review-run", "result": "refused",
                                   "refusal_code": exc.code, "refusal_detail": exc.detail}, indent=2))
        raise typer.Exit(code=2)
    eff_runner = runner or hint.get("runner") or "pytest"
    eff_test = test or hint.get("test")
    eff_reports = reports or hint.get("reports")

    try:
        if eff_runner == "pytest" and test is not None:
            # Refuse rather than silently ignore: a --test command with the pytest
            # runner means the caller expected that command to run, and dropping it would
            # run pytest instead and call the result a green about the wrong thing.
            raise rr.ReviewRunRefused(
                "test_with_pytest",
                "--test is for a non-pytest runner; the pytest runner builds its own "
                "pytest invocation. Pass --runner cargo|jest with --test, or drop --test.",
            )
        if eff_runner != "pytest":
            if order is not None:
                raise rr.ReviewRunRefused(
                    "order_with_runner",
                    "--order orders the members of a multi-repo lane, which the pytest "
                    "runner runs; a non-pytest runner has no per-member form yet",
                )
            if eff_reports and eff_runner != "junit-xml":
                raise rr.ReviewRunRefused(
                    "reports_for_runner",
                    "--reports is only for the junit-xml runner",
                )
            if not eff_test:
                raise rr.ReviewRunRefused(
                    "no_test_command",
                    f"runner {eff_runner!r} needs a test command; pass --test "
                    "or declare `test = …` in the lane's .review-install",
                )
            receipt = rr.run_test_command_in_lane(
                lane_dir.resolve(),
                runner=eff_runner,
                test_command=shlex.split(eff_test),
                reports=eff_reports,
            )
        else:
            install_cmd = shlex.split(install) if install else None
            receipt = rr.run_review_lane(
                lane_dir.resolve(),
                package=package,
                pytest_args=list(pytest_args or []),
                python=python,
                install=install_cmd,
                system_site_packages=system_site_packages,
                order=[k.strip() for k in order.split(",")] if order is not None else None,
                downstream=not no_downstream,
            )
    except rr.ReviewRunRefused as exc:
        _emit_review_run(lane_dir.resolve(), EventType.REVIEW_RUN_REFUSED, {"refusal_code": exc.code})
        typer.echo(f"refused: {exc}", err=True)
        if exc.order is not None:
            # A multi-member lane stopped: say where, and which members never ran, so the
            # stop cannot be read as a result for the whole lane.
            typer.echo(f"refused at member: {exc.member or '(before any member)'}", err=True)
            typer.echo(f"order: {', '.join(exc.order)}", err=True)
            typer.echo(f"not run: {', '.join(exc.not_run) if exc.not_run else '(none)'}", err=True)
        if json_output:
            # review-run door 2: a refusal is machine-readable too, mirroring the
            # refusal receipt the run wrote into the lane. Exit stays 2.
            refusal = {
                "kind": "review-run",
                "result": "refused",
                "refusal_code": exc.code,
                "refusal_detail": exc.detail,
            }
            if exc.order is not None:
                refusal.update(
                    refusal_member=exc.member,
                    order=exc.order,
                    members=exc.completed,
                    not_run=exc.not_run,
                    downstream=exc.downstream,
                )
            typer.echo(json.dumps(refusal, indent=2))
        raise typer.Exit(code=2)
    _emit_review_run(
        lane_dir.resolve(),
        EventType.REVIEW_RUN_COMPLETED,
        {k: receipt.get(k) for k in ("result", "selected", "passed", "failed", "errors")},
    )
    if json_output:
        typer.echo(json.dumps(receipt, indent=2))
    elif "members" in receipt:  # a multi-member lane: one line per member, then the lane
        for m in receipt["members"]:
            if not m.get("tested", True):
                typer.echo(f"{m['key']}: installed (upstream, not tested)")
                continue
            role = f" ({m['role']})" if m.get("role") not in (None, "changed") else ""
            typer.echo(
                f"{m['key']}: {m['result']}{role}: selected={m['selected']} passed={m['passed']} "
                f"failed={m['failed']} skipped={m['skipped']} errors={m['errors']}"
            )
            for failed_id in m["failed_ids"]:
                typer.echo(f"  failed: {failed_id}")
        typer.echo(
            f"lane {receipt['result']}: members={len(receipt['members'])} "
            f"passed={receipt['passed']} failed={receipt['failed']}"
        )
        typer.echo(f"order: {', '.join(receipt['order'])}")
        typer.echo(_downstream_line(receipt.get("downstream")))
    elif receipt.get("runner"):  # non-pytest runner receipt (no venv/import fields)
        result_line = (
            f"{receipt['result']} ({receipt['runner']}): selected={receipt['selected']} "
            f"passed={receipt['passed']} failed={receipt['failed']} "
            f"skipped={receipt['skipped']} errors={receipt['errors']}"
        )
        stale_reports = receipt.get("stale_reports_ignored", [])
        if stale_reports:
            result_line += f" ({len(stale_reports)} stale report(s) ignored; see receipt)"
        typer.echo(result_line)
        typer.echo(f"bound_head_tree: {receipt['bound_head_tree']}")
        typer.echo(_downstream_line(receipt.get("downstream")))
    else:
        typer.echo(
            f"{receipt['result']}: selected={receipt['selected']} "
            f"passed={receipt['passed']} failed={receipt['failed']} "
            f"skipped={receipt['skipped']} xfailed={receipt['xfailed']} "
            f"errors={receipt['errors']}"
        )
        typer.echo(f"bound_head_tree: {receipt['bound_head_tree']}")
        typer.echo(f"install resolved: {receipt['resolved_install_path']}")
        typer.echo(_downstream_line(receipt.get("downstream")))
    if receipt["result"] != "green":
        raise typer.Exit(code=1)


def _publish_refused(ws: Path, commit: str, ref: str | None, exc: BaseException,
                     destination: str | None = None) -> NoReturn:
    """A refused `review publish`, either form: the receipt on stdout; the refused: line, then the next command or
    the check line, on stderr. With `destination` (the --remote form) a printed publish rerun carries --remote."""
    refused = (f"{exc.refusal}: {exc.expected}: {exc.observed}" if isinstance(exc, grip.GripReviewRefused)
               else str(exc))
    review_id = commit if commit.startswith("gr:") else f"gr:{commit}"
    nxt = check = None
    if isinstance(exc, grip.GripReviewRefused):
        shown = grip.show_review_commit(ws, review_id[3:], visibility=True, full_root_reads=True)["members"]
        hit = [m for m in shown if m["key"] == exc.expected]
        try:
            roots = commit_ops.entered_member_roots(ws)
        except commit_ops.LaneAmbiguous:
            roots = {}
        clone = str(roots.get(exc.expected, f"{str(ws).rstrip('/')}/{hit[0]['path']}" if hit else str(ws)))
        try:
            declared, unread = _repin_visibility(ws, shown), None
        except _RepinRowsUnread as why:
            declared, unread = {}, str(why)
        nxt = next_steps._publish_refused_next(str(ws), review_id, exc.refusal, exc.expected, clone,
                                              _pull_remote(clone, hit[0]["remote"]) if hit else "", exc.observed,
                                              declared, destination)
        if nxt and unread is not None and "review pin" in nxt:
            nxt += f"; carries no --visibility: review pin could not read this workspace's rows ({unread})"
        check = None if nxt else next_steps._publish_refused_check(exc.refusal, clone)
    typer.echo(json.dumps({"id": review_id, "ref": ref,
                           "complete": False, "exit": grip.PUBLISH_EXIT_REFUSED, "members": [], "remotes": [],
                           "refused": refused, "next": nxt, "check": check}))
    typer.echo(f"refused: {refused} (nothing left this host)", err=True)
    if nxt:
        typer.echo(f"next: {nxt}", err=True)
    if check:
        typer.echo(check, err=True)
    _echo_notes(exc)
    raise typer.Exit(grip.PUBLISH_EXIT_REFUSED)


@review_app.command("publish", cls=ReviewTargetCommand)
def review_publish(
    workspace_root: Path,
    commit: str = typer.Argument(..., help="Full gr:<sha> review ID"),
    remote: Optional[str] = typer.Option(None, "--remote", help="HTTPS URL or absolute local remote path: publish the review ref there only; without it, every member's pinned head and the review go to that member's own recorded remote"),
    ref: Optional[str] = typer.Option(None, "--ref", help="Exact native review ref, otherwise derived from ID"),
    root: Optional[Path] = ROOT_OPTION,
) -> None:
    """Publish the existing native review ref and verify its remote ID.

    With --remote, the review ref goes to that one remote and nothing else. Without it, every member's pinned head
    goes to its own recorded remote (on the clone's current branch, never forced), then the review ref, each verified.
    Every member is checked before anything leaves the host. Prints one JSON receipt on stdout either way; the
    bare form's per-member lines go to stderr. Exit (bare form) 0 all published, 2 refused before anything left,
    3 a failure that landed nothing, 4 partial: rerun the same command to resume."""
    ws = workspace_root.resolve()
    if remote is not None:
        try:
            result = grip.publish_review_commit(ws, commit, remote, ref)
        except grip.GripReviewRefused as exc:
            _publish_refused(ws, commit, ref, exc, remote)
        except _REVIEW_REFUSALS as exc:
            _refuse_text(exc)
        typer.echo(json.dumps(_json_shown(result)))
        return
    try:
        code, receipt = grip.publish_review_all(ws, commit, ref)
    except (grip.GripReviewRefused, grip.GripCorruptError, grip.ReviewStoreAbsent, grip.GripInitError) as exc:
        _publish_refused(ws, commit, ref, exc)
    typer.echo(json.dumps(_json_shown(receipt)))
    _publish_lines(receipt)
    if code:
        raise typer.Exit(code)


def _remote_named(clone: str, address: str) -> str:
    """The name of the clone's remote whose configured address is `address`, or "" when none is: a printed pull names
    the remote, so the address, and any login in it, stays out of the line."""
    if not Path(clone).is_dir():
        return ""
    proc = gitops.run(Path(clone), "config", "--get-regexp", r"^remote\..*\.url$")
    for line in proc.stdout.splitlines() if proc.returncode == 0 else []:
        key, _, url = line.partition(" ")
        if url == address:
            return key[len("remote."):-len(".url")]
    return ""


def _pull_remote(clone: str, address: str) -> str:
    """The remote a printed pull names: the clone's own name for `address`; with none, the address itself when it
    carries no login (git pulls from an address as well as from a name); else "", and the check line stands."""
    from .read_review import _redact

    return _remote_named(clone, address) or (address if _redact(address) == address else "")


def _json_shown(value):
    """A publish or receive receipt as printed: every "remote" in it without its login. These receipts go to logs and
    tickets and nothing reads their remote back; the review's own record keeps the address a push needs. Not for
    `review show --json` or pin rows: their rows feed `review bind --rows-json`, so their remote must stay whole."""
    from .read_review import _redact

    if isinstance(value, dict):
        return {k: _redact(v) if k == "remote" and isinstance(v, str) else _json_shown(v) for k, v in value.items()}
    if isinstance(value, list):
        return [_json_shown(v) for v in value]
    return value


def _publish_lines(receipt: dict) -> None:
    """The bare publish form's human lines, on stderr: one per member, then the summary and the next command."""
    from .read_review import _redact

    for m in receipt["members"]:
        head = f"{m['branch']}@{str(m['head'])[:7]} ({m['head_state']})" if m["head_state"] else "-"
        tail = f"  error: {m['error']}" if m["error"] else ""
        typer.echo(f"{m['state']}: {m['key']}  {_redact(m['remote'])}  head={head}{tail}", err=True)
    done = sum(m["state"] in ("published", "already_published") for m in receipt["members"])
    if receipt["complete"]:
        typer.echo(f"published: {done} of {len(receipt['members'])} members, review {receipt['ref']}", err=True)
    else:
        typer.echo(f"{'partial' if done else 'failed'}: {done} of {len(receipt['members'])} published", err=True)
        typer.echo(f"next: {receipt['next']}", err=True)


@review_app.command("receive", cls=ReviewTargetCommand)
def review_receive(
    workspace_root: Path,
    commit: str = typer.Argument(..., help="Independent expected full gr:<sha> review ID"),
    remote: str = typer.Option(..., "--remote", help="HTTPS URL or absolute local remote path"),
    ref: Optional[str] = typer.Option(None, "--ref", help="Exact native review ref, otherwise derived from ID"),
    all_members: bool = typer.Option(False, "--all", help="Also fetch every member's pinned head from that member's own recorded remote: one call for the whole review"),
    root: Optional[Path] = ROOT_OPTION,
) -> None:
    """Receive and validate an exact native review before pinning it locally.

    The review is read from --remote. Without --all, only members whose remote is --remote get their head fetched;
    with --all, every member's head is fetched from its own recorded remote, one row per member on stderr, and the
    exit is 4 when the review is received but any member's head is not (rerun the same command)."""
    result = _review_call(grip.receive_review_commit, workspace_root.resolve(), commit, remote, ref, all_members)
    typer.echo(json.dumps(_json_shown(result)))
    if all_members:
        missed = 0
        for h in result["heads"]:
            ok = h["status"] in ("fetched", "already_present")
            missed += not ok
            typer.echo(f"{h['status']}: {h['key']}  head={str(h['head'])[:7]}"
                       + ("" if ok else f"  {h.get('reason')}  next: {h.get('next')}"), err=True)
        typer.echo(f"received: {result['id']}, heads {len(result['heads']) - missed} of {len(result['heads'])}", err=True)
        if missed:
            raise typer.Exit(code=4)


@review_app.command("show", cls=json_refusing(ReviewTargetCommand))
def review_show(
    workspace_root: Path,
    commit: Optional[str] = typer.Argument(None, help="The pinned review, as gr:<sha> or a bare sha; omitted only when the workspace has exactly one pinned review"),
    json_output: bool = typer.Option(False, "--json", help="Emit machine-readable JSON"),
    diff: bool = typer.Option(False, "--diff", help="Also print each member's diff, git diff <base> <head> in its clone"),
    stat: bool = typer.Option(False, "--stat", help="Also print each member's diff summary (files, +added -removed)"),
    member: Optional[str] = typer.Option(None, "--member", help="Show only this member (its key)"),
    root: Optional[Path] = ROOT_OPTION,
) -> None:
    """Show what a pinned review holds: each member's repository and commit range, the title and body it was pinned
    with, and the files its range changes (`git diff --numstat -z <base> <head>` in its clone, never the pinned
    text). Read-only; with no id, selects the workspace's sole pinned review.
    --diff adds each member's net change, `git diff <base> <head>` read from the objects in its clone (no network);
    a clone lacking either commit refuses as member_objects_missing rather than read the pinned text."""
    if commit is None:
        commit = _the_one_review_bind(workspace_root.resolve(), "show")
    project = _review_call(grip.project_review_id, workspace_root.resolve(), _strip_gr_prefix(commit),
                           full_root_reads=True)
    if project is not None:
        _show_project_review(workspace_root.resolve(), project, json_output=json_output, member=member,
                             with_diff=diff or stat)
        return
    result = _review_call(grip.show_review_commit, workspace_root.resolve(), _strip_gr_prefix(commit), visibility=True,
                          full_root_reads=True)
    for m in result["members"]:  # the declared visibility; a record bound before the field reads undeclared
        m["visibility"] = m.get("visibility") or "undeclared"
    result["publish_visibility"] = _bare_publish_visibility(workspace_root.resolve(), str(result["id"]))
    if member is not None:
        keys = [str(m["key"]) for m in result["members"]]
        if member not in keys:
            typer.echo(f"gr2: no member {next_steps._shown(member)} in {result['id']}; its members: "
                       + ", ".join(next_steps._shown(k) for k in keys), err=True)
            raise typer.Exit(code=2)
        result["members"] = [m for m in result["members"] if m["key"] == member]
    for m in result["members"]:  # files (and any count) come from the objects, never the range.patch text
        if diff or stat:
            m.update(_review_call(review_diff.change, workspace_root.resolve(), m, with_diff=diff))
            continue
        try:  # plain show still lists the members of a review received before its clones are fetched
            m["files"] = review_diff.change(workspace_root.resolve(), m, with_diff=False)["files"]
        except grip.GripReviewRefused as exc:
            if exc.refusal != "member_objects_missing":
                if _JSON_REFUSALS.get():
                    raise  # the --json command class prints it as one object
                _refuse_text(exc)
            m["files"], m["files_unread"] = None, f"{exc.refusal} {exc.expected}"
    runs = _review_call(merge_receipts.runs, workspace_root.resolve(), str(result["id"]))
    result["merge"] = runs[-1] if runs else None  # the latest `review merge` run's receipt, or null when never merged
    result["merge_runs"] = len(runs)
    if json_output:
        typer.echo(json.dumps(result, indent=2, default=str))
        return
    from .read_review import _redact

    merged_rows = {r["key"]: r for r in (result["merge"] or {}).get("members", [])}
    members = result["members"]
    typer.echo(f"{result['id']}  ({len(members)} member{'s' if len(members) != 1 else ''})")
    for m in members:
        typer.echo(f"{m['key']}: {str(m['base'])[:12]}..{str(m['head'])[:12]}  {_redact(str(m['remote']))}")
        typer.echo(f"  visibility: {m['visibility']}")
        if str(m["title"]).strip():
            typer.echo(f"  title: {str(m['title']).strip()}")
        body = str(m["body"]).strip()
        if body:
            typer.echo("  body: " + body.replace("\n", "\n        "))
        if m.get("pushed_before_pin"):
            typer.echo(f"  pushed before pin: {next_steps._shown(str(m['pushed_before_pin']))}")
        files = m["files"]
        typer.echo("  files: " + (", ".join(review_diff.printable(f) for f in files) if files else "(none)" if files == []
                                  else f"(not read: {next_steps._shown(str(m.get('files_unread')))}; fetch the head)"))
        row = merged_rows.get(m["key"])
        if row is not None:
            typer.echo(f"  merge: {row['refusal']['code']} (refused)" if row.get("refusal")
                       else f"  merge: {row.get('final')} {str(row.get('merged') or '')[:12]}".rstrip())
        if "diffstat" in m:
            typer.echo("  " + ("diff: (not recorded)" if m["diffstat"] is None else review_diff.summary(m["diffstat"])))
        for line in str(m.get("diff") or "").splitlines():
            typer.echo(review_diff.printable(line))
    vis = result["publish_visibility"]
    typer.echo("bare publish visibility: " + ("ok" if vis["ok"] else f"refuses {review_diff.printable(str(vis['refusal']))}"))


def _bare_publish_visibility(workspace: Path, review_id: str) -> dict[str, object]:
    """The visibility rule bare `review publish` runs (each member to its own remote), and only that rule: the same
    `grip._refuse_visibility_mismatch` per member remote, in member key order as publish's rows are, reporting the
    first refusal. It claims nothing about publish's other refusals and reads no clone."""
    states = grip._read_repo_state(workspace, review_id.removeprefix("gr:"), bind=True)
    for key in sorted(states):
        try:
            grip._refuse_visibility_mismatch(states, states[key]["remote"])
        except grip.GripReviewRefused as exc:
            return {"ok": False, "refusal": f"{exc.refusal}: {exc.observed}"}
    return {"ok": True, "refusal": None}


def _show_project_review(workspace: Path, project: str, *, json_output: bool, member: Optional[str],
                         with_diff: bool) -> None:
    """`review show` of a project-review-KIND id: what `read_project_review_commit` decodes, per member its
    repository, base and head. The kind carries no texts or range, so --diff/--stat are refused."""
    gr = f"gr:{project}"
    if with_diff:
        typer.echo(f"gr2: {gr} is a project review (kind {grip._PROJECT_REVIEW_SCHEMA}); --diff and --stat read a "
                   f"pinned review's range. {_open_project_line(project)}, and diff in the lane", err=True)
        raise typer.Exit(code=2)
    members = [{"key": r["key"], "remote": r["repo"], "path": r["path"], "base": r["base"], "head": r["head"]}
               for r in _review_call(grip.read_project_review_commit, workspace, project)]
    if member is not None:
        if member not in [m["key"] for m in members]:
            typer.echo(f"gr2: no member {next_steps._shown(member)} in {gr}; its members: "
                       + ", ".join(next_steps._shown(m["key"]) for m in members), err=True)
            raise typer.Exit(code=2)
        members = [m for m in members if m["key"] == member]
    if json_output:
        typer.echo(json.dumps({"id": gr, "kind": grip._PROJECT_REVIEW_SCHEMA, "members": members}, indent=2))
        return
    typer.echo(f"{gr}  project review ({len(members)} member{'s' if len(members) != 1 else ''})")
    for m in members:
        typer.echo(f"{next_steps._shown(m['key'])}: {m['base'][:12]}..{m['head'][:12]}  {next_steps._shown(m['remote'])}")


def _open_project_line(project: str) -> str:
    """The open-project command a project-review refusal points at: the id filled in, every other value a quoted
    placeholder, and the head on its remote first, since open-project reads the head from there."""
    shown = next_steps._shown
    return (f"Open it with: gr2 review open-project {shown('<workspace>')} {shown('gr:' + project)} "
            f"{shown('<owner_unit>')} {shown('<lane>')} --enter (push each member's reviewed head to its own remote "
            "first, or open-project cannot read it)")


def _refuse_project_review_verify(workspace: Path, commit: str) -> None:
    """`review verify` recomputes a pinned review's tree; a project review's record is fields only (its reader
    checks the schema and each member's fields, not the tree), so it is refused by kind, never called corrupt."""
    project = grip.project_review_id(workspace, commit)
    if project is not None:
        raise grip.GripReviewRefused(
            "project_review_not_verified",
            f"a pinned review; verify recomputes a pinned review's tree. {_open_project_line(project)}",
            f"gr:{project}, kind {grip._PROJECT_REVIEW_SCHEMA}")


@review_app.command("list", hidden=True, cls=json_refusing(RootOptionalCommand))
def review_list(
    workspace_root: Path,
    json_output: bool = typer.Option(False, "--json", help="Accepted for symmetry; the output is JSON either way"),
    root: Optional[Path] = ROOT_OPTION,
) -> None:
    """Read-only: every pinned review in this workspace as a JSON list of {id, pinned_at}, oldest first; `[]` when
    there are none. The ids are the ones `review show`, `stamps`, `merged` and `blockers` take."""
    binds = _review_call(grip.list_review_binds, workspace_root.resolve())
    typer.echo(json.dumps([{"id": f"gr:{commit}", "pinned_at": when} for commit, when in binds], indent=2))


def _lane_age(seconds: int) -> str:
    return f"{seconds // 86400}d" if seconds >= 86400 else f"{seconds // 3600}h" if seconds >= 3600 else f"{seconds // 60}m"


def _list_review_lanes(workspace: Path) -> list[dict]:
    """`review lanes`' engine call, refusing where `review list` refuses: no .grip means the wrong path, not
    "no lanes"."""
    from . import review_allocation

    if not grip_dir(workspace).is_dir():
        raise grip.GripStoreMissing(f"No .grip/ directory at {workspace}. {grip._store_init_advice(workspace)}")
    try:
        return review_allocation.list_allocations(workspace)
    except NotADirectoryError as exc:
        raise grip.GripCorruptError(f"review allocation path is not a directory: {exc.filename}") from exc
    except OSError as exc:  # e.g. a .grip/state left by a sudo run, owned by root
        raise grip.GripCorruptError(f"cannot read review allocation directory: {exc}") from exc


@review_app.command("lanes", hidden=True, cls=json_refusing(RootOptionalCommand))
def review_lanes(
    workspace_root: Path,
    json_output: bool = typer.Option(False, "--json", help="The rows as one JSON list"),
    root: Optional[Path] = ROOT_OPTION,
) -> None:
    """Read-only: every review lane this workspace has an allocation record for, oldest record first, so the lanes
    you opened can be found and closed. Status per row: LIVE (the record validates), CHANGED (it does not; the
    reason is named), ABSENT (the lane directory is gone; the record is kept because a moved lane may hold work),
    UNREADABLE (the record cannot be parsed). AGE is the record's age, not the lane's. A directory holding a review
    marker but no record is not listed: a marker is not an allocation. A lane the listing cannot stat or read lists
    with that error as its reason; the other rows still list. Takes no lock, writes nothing; exit 0, or 2 (as
    `review list`) when the path holds no .grip or its allocation directory is not a directory or cannot be read."""
    rows = _review_call(_list_review_lanes, workspace_root.resolve())
    if json_output:
        typer.echo(json.dumps(rows, indent=2))
        return
    for row in rows:
        gr_id = row.get("gr", "-")
        shown = gr_id[:15] if gr_id != "-" else gr_id
        line = (f"{row['status']:<10} {row.get('lane_name', '-')}  age {_lane_age(row['age_seconds'])} (record)  "
                f"{shown}  {row.get('target', row['record'])}")
        if "reason" in row:
            line += f"  ({row['reason']})"
        typer.echo(line)
    counts: dict[str, int] = {}
    for row in rows:
        counts[row["status"]] = counts.get(row["status"], 0) + 1
    summary = ", ".join(f"{status} {counts[status]}" for status in ("LIVE", "CHANGED", "ABSENT", "UNREADABLE")
                        if status in counts)
    typer.echo(f"{len(rows)} lane record(s){': ' + summary if summary else ''}")


@review_app.command("verify", hidden=True, cls=json_refusing(ReviewTargetCommand))
def review_verify(
    workspace_root: Path,
    commit: Optional[str] = typer.Argument(None, help="The pinned review commit, as gr:<sha> or a bare sha; omitted only when the workspace has exactly one pinned review"),
    json_output: bool = typer.Option(False, "--json", help="Emit machine-readable JSON"),
    root: Optional[Path] = ROOT_OPTION,
) -> None:
    """Recompute the review gr commit tree from its own objects; a mismatch is
    corruption, not drift. With no id, selects the workspace's sole pinned review."""
    if commit is None:
        commit = _the_one_review_bind(workspace_root.resolve(), "verify")
    _review_call(_refuse_project_review_verify, workspace_root.resolve(), _strip_gr_prefix(commit))
    result = _review_call(grip.verify_review_commit, workspace_root.resolve(), _strip_gr_prefix(commit))
    if json_output:
        typer.echo(json.dumps(result, indent=2, default=str))
    else:
        typer.echo(f"tree_matches: {result['tree_matches']}")
    # The verdict is printed first: a strict emit that fails (an unwritable outbox) still
    # fails the command, but never hides the answer the caller asked for.
    try:
        emit(
            event_type=EventType.REVIEW_VERIFIED,
            workspace_root=workspace_root.resolve(),
            actor="system",
            owner_unit="workspace",
            payload={"bind_commit": f"gr:{_strip_gr_prefix(commit)}", "tree_matches": bool(result.get("tree_matches"))},
        )
    except EventEmitError as exc:
        typer.echo(f"error: review.verified could not be recorded: {exc}", err=True)
        raise typer.Exit(code=1)
    if not result.get("tree_matches"):
        raise typer.Exit(code=1)


def _resolve_merge_defaults(ws: Path, review_id: Optional[str], into: Optional[str],
                            feature: Optional[str]) -> tuple[str, str, str]:
    """Fill the review id, --from and --into from the workspace when not given; say on stderr what was resolved.
    With a lane entered, each member is read from the lane's clone, the one commit wrote to. The lanes are read only
    when the review id or --from has to be found: with both given, entered lanes do not refuse (LaneAmbiguous)."""
    roots = commit_ops.entered_member_roots(ws) if not review_id or not feature else {}

    def members(bind: str) -> list[tuple[Path, str]]:
        return [(roots.get(m["key"], ws / m["path"]).resolve(), m["head"])
                for m in grip.show_review_commit(ws, bind)["members"]]

    rsrc = "given"
    if not review_id:
        review_id, rsrc = defaults.review([b for b, _ in grip.list_review_binds(ws)], members, defaults.current_head)
    try:
        view = grip.show_review_commit(ws, review_id.removeprefix("gr:"))
    except (grip.GripInitError, grip.GripCorruptError, RuntimeError, OSError, ValueError, KeyError,
            subprocess.SubprocessError):
        if rsrc != "given":
            raise
        # A named bind that cannot be read is the merge gate's to report: its receipt says bind_unreadable.
        return review_id, into or "", feature or ""
    paths = [roots.get(m["key"], ws / m["path"]).resolve() for m in view["members"]]
    feature, fsrc = defaults.branch(paths, feature)
    pinned = None if into else defaults.pinned_target(view["members"])
    into, isrc = pinned or defaults.target_branch(
        [(p, m["remote"], m["base"]) for p, m in zip(paths, view["members"])], into)
    typer.echo(f"resolved: review={view['id']} ({rsrc}), from={feature} ({fsrc}), into={into} ({isrc})", err=True)
    return view["id"], into, feature


def _resolve_merged_defaults(ws: Path, review_id: Optional[str], into: Optional[str]) -> tuple[str, str]:
    """The review id and --into for `review merged`. Not `defaults.target_branch`: that is the merge's precondition
    (the target still at the reviewed base), false by construction once the merge ran and false again once the
    target moves. Without --into: (a) this clone's own merge receipt; else (b) the members' remote default branch
    (HEAD), with no ancestor test: whether the head is merged there is the read's own answer; members that disagree,
    or a default nobody can read, refuse. Say on stderr what was resolved and from where."""
    def members(bind: str) -> list[tuple[Path, str]]:
        return [((ws / m["path"]).resolve(), m["head"]) for m in grip.show_review_commit(ws, bind)["members"]]

    rsrc = "given"
    if not review_id:
        review_id, rsrc = defaults.review([b for b, _ in grip.list_review_binds(ws)], members, defaults.current_head)
    if into:
        return review_id, into
    try:
        view = grip.show_review_commit(ws, review_id.removeprefix("gr:"))
    except (grip.GripInitError, grip.GripCorruptError, RuntimeError, OSError, ValueError, KeyError,
            subprocess.SubprocessError):
        if rsrc != "given":
            raise
        return review_id, ""  # the read reports bind_unreadable
    try:
        receipts = [r for r in merge_receipts.runs(ws, view["id"]) if r.get("into")]
    except (RuntimeError, OSError, ValueError, subprocess.SubprocessError):
        receipts = []
    if receipts:
        into, isrc = receipts[-1]["into"], "receipt"
    else:
        found: set[str] = set()
        for m in view["members"]:
            repo = (ws / m["path"]).resolve()
            try:
                out = merge_gate._git(repo, "ls-remote", "--symref", "--", m["remote"], "HEAD", raw=True)
                rows = gitops.ls_remote_rows(out, symref=True)
            except (RuntimeError, subprocess.SubprocessError, OSError, gitops.LsRemoteMalformed):
                rows = []
            default = next((left.removeprefix("ref: refs/heads/") for left, ref in rows
                            if left.startswith("ref: refs/heads/") and ref == "HEAD"), None)
            if default is None:
                raise defaults.Unresolved(f"into_unresolved: {m['path']}: no remote default branch readable; "
                                          "pass --into <branch>")
            found.add(default)
        if len(found) > 1:
            raise defaults.Unresolved(f"into_unresolved: members' default branches disagree ({', '.join(sorted(found))}); "
                                      "pass --into <branch>")
        into, isrc = found.pop(), "remote default"
    typer.echo(f"resolved: review={view['id']} ({rsrc}), into={into} ({isrc})", err=True)
    return view["id"], into


# The body lives in review_stamp.py so the dispatch table can build `review stamp` without this module.
review_app.command("stamp", cls=ReviewHeadCommand)(review_approve)


# `approve` is the earlier name of `review stamp`; it stays as an alias with the same options and output.
review_app.command("approve", hidden=True, help="Alias of `review stamp`.", cls=ReviewHeadCommand)(review_approve)


@review_app.command(
    "merge",
    cls=ReviewHeadCommand,
    short_help="Land a pinned review into its members' remotes. To merge the grouped GitHub PRs instead, use pr merge.",
)
def review_merge(
    workspace_root: Path,
    review_id: Optional[str] = typer.Argument(None, help="Pinned review id, gr:<sha>; default: the pinned review at the members' current heads"),
    into: Optional[str] = typer.Option(None, "--into", help="Target branch; default: the target the review was pinned against, else (a review pinned before that was recorded) the remote's default branch when it is the one branch at the reviewed base"),
    feature: Optional[str] = typer.Option(None, "--from", help="Feature branch; default: the members' current branch"),
    check: Optional[List[str]] = typer.Option(None, "--check", help="Required exact-head check name (repeatable); default `test`, and `test` plus `set` for a review over several members, where only `test` and `set` are accepted and `set` is always required; a default `test` with no record at a member's head is decided by a passing `set` for this review, a red one refuses"),
    no_set: bool = typer.Option(False, "--no-set", help="Single-member reviews only: a review over several members always requires `set` and refuses this flag"),
    approval_count: Optional[int] = typer.Option(None, "--approvals", help="Required distinct approvers; may raise the grip.toml [approvals] required floor. With neither set the merge refuses approvals_unset; 0 merges without approvals and says so"),
    root: Optional[Path] = ROOT_OPTION,
) -> None:
    """Merge a pinned review into its members' remotes: preflight every member, merge nothing if any member fails it.

    To merge the grouped GitHub PRs of a lane or review instead, use `gr2 pr merge`.

    Requires, per member: the remote feature branch at the reviewed head, the target at the reviewed base,
    and a passing exact-head check. A member whose hosting platform has exactly one open PR at the reviewed head
    lands through that PR (its stack down to the target must be open and not a draft), and its PR head must still
    be the reviewed head after the merge. A member on a GitHub URL whose platform cannot be read (gh absent or not
    authenticated) refuses as platform_unmeasurable; every other member is merged by push. Merges are separate, not atomic
    across repos. Exit 0 all merged, 3 none merged (refused), 4 partial or unknown; computed from the remote state
    after the run.
    """
    ws = workspace_root.resolve()
    from .workspace_guidance import full_mode_not_yet_sentence, is_full_mode_root
    if is_full_mode_root(ws):
        # merge at a griplink root waits on its own build (spec 13.5 item 10); the review reads there now work, so say
        # why here rather than let the default search report the bind as merely unreadable. Nothing is pushed: exit 3.
        typer.echo(json.dumps({"id": review_id if review_id is None or review_id.startswith("gr:") else f"gr:{review_id}",
                               "into": into, "feature": feature, "exit": merge_gate.EXIT_REFUSED, "members": [],
                               "refused": full_mode_not_yet_sentence(ws)}))
        raise typer.Exit(merge_gate.EXIT_REFUSED)
    try:
        review_id, into, feature = _resolve_merge_defaults(ws, review_id, into, feature)
    except (defaults.Unresolved, grip.GripInitError, grip.GripCorruptError) as exc:
        # The same receipt shape the merge gate prints; nothing was pushed, so it is exit 3, none merged.
        code = merge_gate.EXIT_REFUSED
        typer.echo(json.dumps({"id": review_id if review_id is None or review_id.startswith("gr:") else f"gr:{review_id}",
                               "into": into, "feature": feature, "exit": code, "members": [],
                               "refused": str(exc)}))
        raise typer.Exit(code)
    # The out-of-set hints read where each member's change starts from its merge-base with origin/HEAD, so they are
    # computed BEFORE the merge moves that tracking ref onto the merge (which contains the change), and printed after.
    from . import declared_sets, set_hints
    try:
        hints = {s.name: set_hints.out_of_set_hints(ws, "HEAD", s.name) for s in declared_sets.read(ws).sets}
    except Exception as exc:  # a hint never changes what the gate decides, and is never dropped silently
        hints = {}
        hint_error = f"out-of-set hints could not be read: {exc}"
    else:
        hint_error = None
    code, receipt = merge_gate.review_merge(ws, review_id, into=into, feature=feature,
                                            required_checks=tuple(check) if check else None,
                                            required_approvals=approval_count, no_set=no_set)
    typer.echo(json.dumps(receipt))
    partial = next_steps._merge_partial_line(code, receipt)
    if partial:
        typer.echo(partial, err=True)
    approval = receipt.get("approvals") or {}
    if approval.get("skipped"):
        typer.echo(f"approvals: skipped, 0 required by {approval.get('source')}", err=True)
    for stale in receipt.get("tracking_stale", []):
        typer.echo(f"{stale['member']}: merged on its remote, but this clone's tracking ref still names the old tip "
                   f"({stale.get('reason')}), so `store commit` would record the pre-merge pin; run: {stale['command']}",
                   err=True)
    # A member merged with no `test` record of its own at its head was accepted on the set's command alone, which is
    # the author's argv: say so when it lands, so "never record a test" is visible where it is used.
    on_set = [m["key"] for m in receipt.get("members", [])
              if (m.get("check") or {}).get("source", {}).get("test") == "set" and m.get("final") == "merged"]
    if on_set:
        typer.echo(f"accepted on the set alone (no test record of its own at its head): {', '.join(on_set)}; "
                   "the set's command is the only test evidence for them, so it must run their tests", err=True)
    # A moved target refuses every member with the same update line; say it once where an operator reads, not only
    # inside each member's row of the receipt.
    for line in dict.fromkeys(m["next"] for m in receipt.get("members", [])
                              if m.get("next") and (m.get("refused") or "").startswith("base_moved")):
        typer.echo(line, err=True)
    if hint_error:
        typer.echo(hint_error, err=True)
    for set_name in sorted({(m.get("declared_set") or {}).get("set") for m in receipt.get("members", [])} - {None}):
        for line in hints.get(set_name, []):
            typer.echo(line, err=True)
    if code:
        raise typer.Exit(code)


@review_app.command("update", cls=ReviewHeadCommand)
def review_update(
    workspace_root: Path,
    review_id: Optional[str] = typer.Argument(None, help="Pinned review id, gr:<sha>, whose target moved after the pin; default: the pinned review at the members' current heads"),
    into: Optional[str] = typer.Option(None, "--into", help="Target branch; default: the target each member was pinned against (a review pinned before that was recorded needs --into)"),
    root: Optional[Path] = ROOT_OPTION,
) -> None:
    """Bring every member of a pinned review up to its moved target and pin the result again.

    Fetches the target from each member's recorded remote, merges it into the member's feature branch, and when
    every member is clean pins the merged heads as a new review (printed as new_review). Pushes nothing and resolves
    nothing; stamps on the old review do not carry. Refuses before merging anything when a member has uncommitted
    changes. Prints its JSON receipt on stdout; the next steps go on stderr. Exit 0 done, 2 refused (nothing moved),
    3 conflicts (nothing pinned), 4 partial (a member merged, then a later step failed).
    """
    from . import review_update as ru

    ws = workspace_root.resolve()
    code, receipt = ru.update(ws, review_id, into)
    typer.echo(json.dumps(receipt))
    for line in next_steps._update_lines(str(ws), receipt):
        typer.echo(line, err=True)
    if code:
        raise typer.Exit(code)


@review_app.command("blockers", hidden=True, cls=ReviewHeadCommand)
def review_blockers(
    workspace_root: Path,
    review_id: Optional[str] = typer.Argument(None, help="Pinned review id, gr:<sha>; default: the pinned review at the members' current heads"),
    into: Optional[str] = typer.Option(None, "--into", help="Target branch; default as `review merge`"),
    feature: Optional[str] = typer.Option(None, "--from", help="Feature branch; default as `review merge`"),
    check: Optional[List[str]] = typer.Option(None, "--check", help="Required exact-head check name (repeatable); default as `review merge`"),
    no_set: bool = typer.Option(False, "--no-set", help="As `review merge --no-set`"),
    approval_count: Optional[int] = typer.Option(None, "--approvals", help="As `review merge --approvals`"),
    root: Optional[Path] = ROOT_OPTION,
) -> None:
    """Read-only: what would stop `review merge` now. The merge gate's preflight and approval count, then stop:
    no merge build, no push, no receipt. Exit 0 ready (blockers empty), 3 blocked, 5 not measurable."""
    ws = workspace_root.resolve()
    try:
        review_id, into, feature = _resolve_merge_defaults(ws, review_id, into, feature)
    except (defaults.Unresolved, grip.GripInitError, grip.GripCorruptError) as exc:
        typer.echo(json.dumps({"id": review_id, "into": into, "feature": feature, "dry_run": True, "ready": None,
                               "refused": str(exc)}))
        raise typer.Exit(5)
    code, receipt = merge_gate.review_merge(ws, review_id, into=into, feature=feature,
                                            required_checks=tuple(check) if check else None,
                                            required_approvals=approval_count, no_set=no_set, dry_run=True)
    if not receipt.get("dry_run"):  # a bind fault: no member's remote was measured
        receipt.update(dry_run=True, ready=None)
        code = 5
    typer.echo(json.dumps(receipt))
    if code:
        raise typer.Exit(code)


def _stamps_moved(ws: Path, rid: str, rows: list[dict], head_field: str) -> None:
    """A stamp is valid for its pin; say per member whether the remote feature branch has left the pin since."""
    members = grip.show_review_commit(ws, rid)["members"]
    try:
        feature = defaults.branch([(ws / m["path"]).resolve() for m in members], None)[0]
    except defaults.Unresolved:
        feature = None
    moves = merge_gate.feature_moves(ws, members, feature)
    for row in rows:
        move = moves.get(row["key"], {"moved_since_pin": None, "branch_head": None, "feature": feature,
                                      "unmeasured": "not in this pin"})
        row.update(move)
        if move["moved_since_pin"]:
            typer.echo(f"{row['key']} moved since the pin: stamps cover {row[head_field]}, the branch "
                       f"{next_steps._shown(feature)} is at {move['branch_head'] or 'nothing (absent)'}; "
                       "blockers and merge will refuse", err=True)
        elif move["moved_since_pin"] is None:
            typer.echo(f"{row['key']}: unknown whether the branch moved since the pin ({move['unmeasured']}); "
                       f"stamps cover {row[head_field]}", err=True)


@review_app.command("stamps", hidden=True, cls=ReviewHeadCommand)
def review_stamps(
    workspace_root: Path,
    review_id: Optional[str] = typer.Argument(None, help="Review id; default is the pinned review at the current member heads"),
    approval_count: Optional[int] = typer.Option(None, "--approvals", help="As `review merge --approvals`"),
    since_my_stamp: bool = typer.Option(False, "--since-my-stamp", help="Instead: what moved since your own newest stamp (as GIT_AUTHOR_NAME, else the workspace git user.name) on any pin of these members: per member the stamped and current heads, the range, its commits and changed paths"),
    root: Optional[Path] = ROOT_OPTION,
) -> None:
    """Read-only: who stamped this review, when, and at which link commit; the count against the required number,
    and each member's pinned head. Writes nothing. Exit 0 measured, 5 not measurable; with --since-my-stamp,
    3 when you have no stamp on any pin of these members."""
    from . import approvals
    ws = workspace_root.resolve()
    try:
        rid = (review_id or approvals.current_review(ws)).removeprefix("gr:")
        if since_my_stamp:
            result = approvals.since_my_stamp(ws, rid)
            _stamps_moved(ws, rid, result.get("members", []), "current_head")
            typer.echo(json.dumps(result))
            if "refused" in result:
                raise typer.Exit(3)  # a measured no, as `blockers` "not ready"; 5 stays for what cannot be read
            return
        result = approvals.count_approvals(ws, rid)
        # Who stamped is a fact about the chain; a missing merge policy must not hide it. The merge still refuses on
        # approvals_unset; this read reports the policy as unset. Every other policy refusal still refuses here.
        try:
            result["required"], result["required_state"] = approvals.required_approvals(ws, approval_count), "set"
        except approvals.ApprovalRefused as exc:
            if not str(exc).startswith("approvals_unset"):
                raise
            result["required"], result["required_state"] = None, "unset"
        result["members"] = [{"key": m["key"], "head": m["head"]} for m in grip.show_review_commit(ws, rid)["members"]]
        # The chain walk keeps the approver per link; the stamp's own record holds when it was made.
        result["stamps"] = [{"approver": l["approver"], "link": l["commit"],
                             "created_at": approvals._read_link(ws, l["commit"]).get("created_at")}
                            for l in result.pop("links")]
        _stamps_moved(ws, rid, result["members"], "head")
    except (grip.ReviewStoreAbsent, approvals.ApprovalRefused, grip.GripInitError, grip.GripCorruptError,
            OSError, ValueError, KeyError, subprocess.SubprocessError) as exc:
        typer.echo(json.dumps({"review_id": review_id, "refused": f"{type(exc).__name__}: {exc}"}))
        raise typer.Exit(5)
    typer.echo(json.dumps(result))


@review_app.command("merged", hidden=True, cls=ReviewHeadCommand)
def review_merged(
    workspace_root: Path,
    review_id: Optional[str] = typer.Argument(None, help="Pinned review id, gr:<sha>; default: the pinned review at the members' current heads"),
    into: Optional[str] = typer.Option(None, "--into", help="Target branch; default: this clone's merge receipt, else the members' remote default branch"),
    root: Optional[Path] = ROOT_OPTION,
) -> None:
    """Read-only: was each member's reviewed head merged on its REMOTE target, by which commit, and when (the merge's
    committer date). Works from a clone that never ran the merge. Exit 0 all merged, 3 none, 4 some or unmeasured."""
    ws = workspace_root.resolve()
    try:
        review_id, into = _resolve_merged_defaults(ws, review_id, into)
    except (defaults.Unresolved, grip.GripInitError, grip.GripCorruptError) as exc:
        typer.echo(json.dumps({"id": review_id, "into": into, "members": [], "refused": str(exc)}))
        raise typer.Exit(merge_gate.EXIT_PARTIAL)
    code, receipt = merge_gate.review_merged(ws, review_id, into=into)
    typer.echo(json.dumps(receipt))
    if code:
        raise typer.Exit(code)


@review_app.command("repin", hidden=True, cls=json_refusing(typer.core.TyperCommand))
def review_rebind_cmd(
    frozen_dir: Path = typer.Argument(..., help="A frozen gate directory (freeze-public-range.sh output) to rebase onto the moved base"),
    repo: Path = typer.Option(..., "--repo", help="A clone whose origin remote hosts the target branch (used to read the live base head)"),
    out_dir: Path = typer.Option(..., "--out-dir", help="The NEW frozen directory to write when a refreeze is needed (must not already exist)"),
    target_ref: str = typer.Option("", "--ref", show_default=False, help="Target ref whose live head the frozen range is rebound onto (default: the HEAD branch of --repo's origin)"),
    allow_public_ref: bool = typer.Option(False, "--allow-public-ref", help="Proceed even though the intended ref is already on the remote — the sanctioned fix-forward on a branch already ratified and pushed"),
    json_output: bool = typer.Option(False, "--json", help="Emit machine-readable JSON"),
) -> None:
    """Repin: rebase a FROZEN range onto the live tip of its target ref when the base has moved.

    Reads the frozen base from ``<frozen_dir>/REQUEST.md`` and the live base by
    ls-remote. If the base is unchanged, prints ``base_unchanged`` and writes
    nothing. If it moved, applies the range on the new base in a throwaway clone
    and — only when the patch-ids are identical — writes a fresh frozen dir at
    ``--out-dir``. Already-landed work prints ``already_applied``. REFUSES (exit 2)
    on a conflict, a patch-id divergence, or an intended ref already public (a
    force-push question; ``--allow-public-ref`` is the fix-forward)."""
    from . import review_rebind
    try:
        result = review_rebind.rebind(
            frozen_dir.resolve(), repo.resolve(), target_ref,
            out_dir.resolve(), allow_public_ref=allow_public_ref,
        )
    except review_rebind.RebindRefused as exc:
        _refuse(str(exc))
    if json_output:
        typer.echo(json.dumps({
            "outcome": result.outcome,
            "patch_id_held": result.patch_id_held,
            "landing_sha": result.landing_sha,
            "out_dir": str(result.out_dir) if result.out_dir else None,
        }, indent=2))
        return
    if result.outcome == "base_unchanged":
        typer.echo("base_unchanged: target ref still at the frozen base; no refreeze needed")
    elif result.outcome == "already_applied":
        typer.echo("already_applied: the frozen range is already contained in the moved base")
    else:
        typer.echo(f"rebased: patch-ids held; new frozen dir at {result.out_dir}")


# `rebind` is the earlier name of `review repin`; it stays as an alias with the same options and output.
review_app.command("rebind", hidden=True, help="Alias of `review repin`.", cls=json_refusing(typer.core.TyperCommand))(review_rebind_cmd)


@pr_app.command("status", cls=ReviewSubjectCommand)
def pr_status(
    workspace_root: Path,
    owner_unit: Optional[str] = typer.Argument(None, help="Owner unit of a lane. Omit for the current review's PRs."),
    lane_name: Optional[str] = typer.Argument(None, help="Lane name. Defaults to the unit's current lane."),
    review: Optional[str] = typer.Option(None, "--review", help="Review ID (gr:<sha>); defaults to the workspace's only pinned review"),
    json_output: bool = typer.Option(False, "--json", help="Emit machine-readable JSON"),
    root: Optional[Path] = ROOT_OPTION,
) -> None:
    """Show grouped PR status for a lane, or for the current review."""
    workspace_root = workspace_root.resolve()
    _refuse_review_beside_unit(owner_unit, review)
    if owner_unit is None:
        target, _ = resolve_review_subject(workspace_root, review, verb="status")
        group_path, group = _find_review_pr_group(workspace_root, target)
        owner_unit, resolved_lane = str(group.get("owner_unit")), str(group.get("lane_name"))
    else:
        resolved_lane = _resolve_lane_name(workspace_root, owner_unit, lane_name)
        group_path, group = _find_pr_group(workspace_root, owner_unit, resolved_lane)
    adapter = platform_ops.get_platform_adapter(str(group.get("platform", "github")))
    group = pr_ops.check_pr_group_status(
        workspace_root=workspace_root,
        pr_group_id=str(group["pr_group_id"]),
        adapter=adapter,
        actor=f"agent:{owner_unit}",
    )
    statuses = []
    routing = pr_ops.group_routing(adapter, group)
    for pr_info in group.get("prs", []):
        repo = str(pr_info["repo"])
        number = int(pr_info["pr_number"])
        statuses.append(adapter.pr_status(repo, number, **routing[repo]).as_dict())
    payload = {
        "pr_group_id": group["pr_group_id"],
        "owner_unit": owner_unit,
        "lane_name": resolved_lane,
        "group_state": _group_state_from_statuses(statuses),
        "statuses": statuses,
        "state_path": str(group_path),
    }
    if json_output:
        typer.echo(json.dumps(payload, indent=2))
    else:
        typer.echo(json.dumps(payload, indent=2))


@pr_app.command("checks", hidden=True, cls=ReviewReaderSubjectCommand)
def pr_checks(
    workspace_root: Path,
    owner_unit: Optional[str] = typer.Argument(None, help="Owner unit of a lane. Omit for the current review's PRs."),
    lane_name: Optional[str] = typer.Argument(None, help="Lane name. Defaults to the unit's current lane."),
    review: Optional[str] = typer.Option(None, "--review", help="Review ID (gr:<sha>); defaults to the workspace's only pinned review"),
    json_output: bool = typer.Option(False, "--json", help="Emit machine-readable JSON"),
    root: Optional[Path] = ROOT_OPTION,
) -> None:
    """Show grouped PR checks for a lane, or for the current review."""
    workspace_root = workspace_root.resolve()
    _refuse_review_beside_unit(owner_unit, review)
    if owner_unit is None:
        target, _ = resolve_review_subject(workspace_root, review, verb="checks")
        group_path, group = _find_review_pr_group(workspace_root, target)
        owner_unit, resolved_lane = str(group.get("owner_unit")), str(group.get("lane_name"))
    else:
        resolved_lane = _resolve_lane_name(workspace_root, owner_unit, lane_name)
        group_path, group = _find_pr_group(workspace_root, owner_unit, resolved_lane)
    adapter = platform_ops.get_platform_adapter(str(group.get("platform", "github")))
    routing = pr_ops.group_routing(adapter, group)
    rows = []
    for pr_info in group.get("prs", []):
        ref = PRRef(repo=str(pr_info["repo"]), number=int(pr_info["pr_number"]), url=pr_info.get("url"))
        rows.append(
            {
                "repo": ref.repo,
                "number": ref.number,
                "checks": [
                    item.as_dict() for item in adapter.pr_checks(ref.repo, int(ref.number), **routing[ref.repo])
                ],
            }
        )
    payload = {
        "pr_group_id": group["pr_group_id"],
        "owner_unit": owner_unit,
        "lane_name": resolved_lane,
        "checks": rows,
        "state_path": str(group_path),
    }
    if json_output:
        typer.echo(json.dumps(payload, indent=2))
    else:
        typer.echo(json.dumps(payload, indent=2))


def _pr_view_source(workspace_root: Path, owner_unit: str, lane_name: str) -> dict[str, object]:
    """The change's members, and where that list came from.

    A change is the lane, and the lane's PR group record is the authoritative
    member->number map -- but a change EXISTS before ``pr create`` writes that record.
    So an absent group store is not "a change with no members"; it is a change whose PRs
    have to be found by branch. Reading the empty store as the answer would under-report
    the change, and an under-reported change reads as a smaller thing than the one that
    was actually reviewed.
    """
    group_root = workspace_root / ".grip" / "pr_groups"
    if group_root.exists():
        for path in sorted(group_root.glob("*.json")):
            doc = json.loads(path.read_text())
            if doc.get("owner_unit") != owner_unit or doc.get("lane_name") != lane_name:
                continue
            # A record that EXISTS with no PRs is not an answer. Returning it would give an
            # empty member list and never reach the lane record below -- the same
            # under-report this function's fallback exists to prevent, one level in: the
            # store is present, its content is empty, and it would be read as the answer.
            if not doc.get("prs"):
                continue
            return {
                "source": "pr_group",
                    "pr_group_id": doc.get("pr_group_id"),
                    "platform": str(doc.get("platform", "github")),
                    "members": [
                        {
                            "repo": str(item["repo"]),
                            "number": int(item["pr_number"]),
                            "branch": None,
                            "remote": item.get("remote"),
                            "target": item.get("target"),
                        }
                        for item in doc.get("prs", [])
                    ],
                }
    lane_doc = lane_proto.load_lane_doc(workspace_root, owner_unit, lane_name)
    branch_map = lane_doc.get("branch_map") or {}
    # The lane names its members by workspace name; the host knows them as OWNER/REPO. Each name is
    # read through its spec url when the PR is looked up, the way `pr create` names them, so a lane
    # recorded before this rule reads the same as one recorded after it.
    try:
        spec_repos = lane_proto.load_workspace_spec(workspace_root).get("repos")
    except (lane_proto.WorkspaceSpecMissing, tomllib.TOMLDecodeError, UnicodeDecodeError, OSError):
        # A spec that cannot be read names nothing; the lane still shows, by its workspace names.
        spec_repos = []
    # A spec that reads but does not hold repo tables names nothing either.
    spec_urls = {
        str(item.get("name")): str(item.get("url", "")).strip()
        for item in (spec_repos if isinstance(spec_repos, list) else [])
        if isinstance(item, dict)
    }

    def _member_slug(name: str) -> str:
        # gh reads `--repo ""` as no --repo (the cwd's repo), a third segment as a HOST, and a leading
        # "-" is option-shaped: only an exact OWNER/REPO is handed over, else the name, which gh refuses.
        slug = _repo_slug_from_url(spec_urls.get(name, ""), name).removesuffix("/").removesuffix(".git")
        return slug if _GH_OWNER_REPO.fullmatch(slug) else name

    return {
        "source": "lane_record",
        "pr_group_id": None,
        "platform": "github",
        "members": [
            {
                "repo": _member_slug(str(repo)),
                "name": str(repo),
                "number": None,
                "branch": branch_map.get(str(repo)),
            }
            for repo in lane_doc.get("repos", [])
        ],
    }


def _render_pr_detail(row: dict[str, object]) -> list[str]:
    checks = row.get("checks") or []
    passing = [c for c in checks if str(c.get("conclusion")).upper() in {"SUCCESS", "NEUTRAL", "SKIPPED"}]
    reviews = row.get("reviews") or []
    lines = [
        f"=== {row['repo']} #{row['number']} ===",
        f"Title:     {row.get('title') or '(no title)'}",
        f"State:     {row.get('state')}{' (draft)' if row.get('is_draft') else ''}",
        f"Branch:    {row.get('head_branch')} -> {row.get('base_branch')}",
        f"Head:      {row.get('head_oid')}",
        f"Author:    {row.get('author') or '(unknown)'}",
        f"Mergeable: {row.get('mergeable')}",
        f"Checks:    {len(checks)} total, {len(passing)} passing",
    ]
    if reviews:
        who = ", ".join(f"{r.get('user')} {r.get('state')}" for r in reviews)
        lines.append(f"Reviews:   {who}")
    elif row.get("review_decision"):
        lines.append(f"Review:    {row['review_decision']}")
    if row.get("labels"):
        lines.append(f"Labels:    {', '.join(str(x) for x in row['labels'])}")
    lines.append(f"URL:       {row.get('url')}")
    return lines


@pr_app.command("view", cls=ReviewReaderSubjectCommand)
def pr_view(
    workspace_root: Path,
    owner_unit: Optional[str] = typer.Argument(None, help="Owner unit of a lane. Omit for the current review's PRs."),
    lane_name: Optional[str] = typer.Argument(None, help="Lane name. Defaults to the unit's current lane."),
    review: Optional[str] = typer.Option(None, "--review", help="Review ID (gr:<sha>); defaults to the workspace's only pinned review"),
    json_output: bool = typer.Option(False, "--json", help="Emit machine-readable JSON"),
    repo_filter: Optional[str] = typer.Option(None, "--repo", help="Restrict the view to one member"),
    pr_number: Optional[int] = typer.Option(
        None, "--pr", min=1, help="Read one PR by number; needs --repo OWNER/REPO. For a change with no PR group"
    ),
    root: Optional[Path] = ROOT_OPTION,
) -> None:
    """Show the member PRs of one change, or one PR by number."""
    workspace_root = workspace_root.resolve()
    _refuse_review_beside_unit(owner_unit, review)
    if pr_number is not None:
        # A number is a PR only inside one repository, and it names no change: there is no
        # group or lane to read members from, so the repository has to be given, and a unit
        # or review beside it would be a second subject the read ignores.
        if owner_unit is not None or review is not None:
            _refuse("--pr reads one PR by number; give it without OWNER_UNIT or --review")
        # A bare name is a member key, not a repository. Sent to gh it comes back as an unread
        # read; refused here, it names the shape --pr needs before gh is asked anything.
        if not repo_filter or "/" not in repo_filter:
            _refuse("--pr needs --repo OWNER/REPO; a PR number names a PR only inside one repository")
        source = {
            "source": "pr_number",
            "pr_group_id": None,
            "platform": "github",
            "members": [{"repo": repo_filter, "number": pr_number, "branch": None, "remote": repo_filter, "target": None}],
        }
    elif owner_unit is None:
        target, _ = resolve_review_subject(workspace_root, review, verb="view")
        _, group = _find_review_pr_group(workspace_root, target)
        owner_unit, resolved_lane = str(group.get("owner_unit")), str(group.get("lane_name"))
        source = {
            "source": "pr_group",
            "pr_group_id": group["pr_group_id"],
            "platform": str(group.get("platform", "github")),
            "members": [{"repo": str(item["repo"]), "number": int(item["pr_number"]), "branch": None,
                         "remote": item.get("remote"), "target": item.get("target")}
                        for item in group.get("prs", [])],
        }
    else:
        resolved_lane = _resolve_lane_name(workspace_root, owner_unit, lane_name)
        source = _pr_view_source(workspace_root, owner_unit, resolved_lane)
    adapter = platform_ops.get_platform_adapter(str(source["platform"]))

    # A filter that matched nothing must not read the same as a change with no members.
    # The reader cannot tell a typo from an empty change, and the line above has just told
    # them the members came from an authoritative record.
    # A lane member answers to its workspace name as well as the OWNER/REPO it is read by.
    member_names = [str(item["repo"]) for item in source["members"]]
    known_names = set(member_names) | {str(item["name"]) for item in source["members"] if item.get("name")}
    if repo_filter is not None and repo_filter not in known_names:
        typer.echo(
            f"gr2: --repo {repo_filter} is not a member of this change; members are: "
            + (", ".join(member_names) if member_names else "(none named)"),
            err=True,
        )
        raise typer.Exit(code=1)

    rows: list[dict[str, object]] = []
    for member in source["members"]:
        repo = str(member["repo"])
        if repo_filter is not None and repo_filter not in (repo, member.get("name")):
            continue
        number = member["number"]
        try:
            # A v2 adapter routes by the member's own target; a member it cannot route is NAMED as
            # unread, never read through a repo string it would have to guess from.
            route = pr_ops.member_routing(adapter, repo, member)
        except AdapterError as exc:
            rows.append({"repo": repo, "number": None if number is None else int(number), "unread": str(exc)})
            continue
        if number is None:
            branch = member["branch"]
            try:
                refs = adapter.list_prs(repo, head_branch=str(branch), **route) if branch else []
            except AdapterError as exc:
                rows.append({"repo": repo, "number": None, "unread": str(exc)})
                continue
            if not refs or refs[0].number is None:
                rows.append(
                    {
                        "repo": repo,
                        "number": None,
                        "unread": f"no open PR for branch {branch!r}",
                    }
                )
                continue
            number = int(refs[0].number)
        try:
            rows.append(adapter.pr_view(repo, int(number), **route).as_dict())
        except AdapterError as exc:
            # A member whose read FAILED is named. Dropping it would print a smaller
            # change than the one that exists, which is the failure a reader cannot see.
            rows.append({"repo": repo, "number": int(number), "unread": str(exc)})

    # A change with one unread member still has an answer: the members that were read. One PR
    # read by number has no partial answer, so a failed read prints what it has and exits 1.
    failed_read = source["source"] == "pr_number" and bool(rows) and bool(rows[0].get("unread"))

    if json_output:
        # The source is part of the ANSWER, not decoration. The human header prints where
        # the members came from; a bare array would leave a machine consumer unable to
        # tell the authoritative member->number map from the by-branch fallback -- and the
        # two are not interchangeable: a fallback member can come back with no number at
        # all. The two sources answer different questions, so the payload says which one
        # it is.
        typer.echo(
            json.dumps(
                {
                    "source": source["source"],
                    "pr_group_id": source["pr_group_id"],
                    "members": rows,
                },
                indent=2,
            )
        )
        if failed_read:
            raise typer.Exit(code=1)
        return

    # The machine value is a stable slug so a consumer can switch on it; the human form
    # keeps the readable phrase. Same fact, two registers, one spelling each.
    source_label = {
        "pr_group": "the PR group record",
        "lane_record": "the lane record",
        "pr_number": "the number given",
    }.get(str(source["source"]), str(source["source"]))
    if source["source"] == "pr_number":
        header = f"pr {repo_filter}#{pr_number}"
    else:
        header = f"change {owner_unit}/{resolved_lane}"
    if source["pr_group_id"]:
        header += f"  pr group {source['pr_group_id']}"
    typer.echo(header + f"  (members from {source_label})")
    if not rows:
        typer.echo("No pull requests found.")
        return
    for row in rows:
        if row.get("unread"):
            typer.echo(f"=== {row['repo']} ===")
            typer.echo(f"unread: {row['unread']}")
            continue
        typer.echo("\n".join(_render_pr_detail(row)))
        typer.echo("")
    if failed_read:
        raise typer.Exit(code=1)


@pr_app.command(
    "merge",
    cls=ReviewSubjectCommand,
    short_help="Merge the grouped GitHub PRs of a lane or review. To land a pinned review into its members' remotes, use review merge.",
)
def pr_merge(
    workspace_root: Path,
    owner_unit: Optional[str] = typer.Argument(None, help="Owner unit of a lane. Omit to merge the current review's PRs."),
    lane_name: Optional[str] = typer.Argument(None, help="Lane name. Defaults to the unit's current lane."),
    review: Optional[str] = typer.Option(None, "--review", help="Review ID (gr:<sha>); defaults to the workspace's only pinned review"),
    json_output: bool = typer.Option(False, "--json", help="Emit machine-readable JSON"),
    method: Optional[str] = typer.Option(
        None,
        "--method",
        "-m",
        help="merge/squash/rebase. Defaults to a merge commit.",
    ),
    head: list[str] = typer.Option(
        None,
        "--head",
        help=(
            "Pin a member's reviewed head COMMIT: REPO=SHA, or a bare SHA when the "
            "group has one member. Repeatable. The merge refuses before merging ANY "
            "member when a pinned head is not that PR's current head, so a branch "
            "that moved after the reads lands nothing instead of landing unread bytes."
        ),
    ),
    accept_replacement: bool = typer.Option(
        False,
        "--accept-replacement",
        help=(
            "A recorded PR is closed and exactly one other PR is open at its reviewed head, on the same "
            "base: merge that PR in its place and record it. Review merges only; every other case refuses."
        ),
    ),
    root: Optional[Path] = ROOT_OPTION,
) -> None:
    """Merge grouped PRs for a lane, or for the current review. A review's PRs are
    pinned to its reviewed commits unless --head names other pins.

    To land a pinned review into its members' remotes instead, use `gr2 review merge`."""
    workspace_root = workspace_root.resolve()
    _refuse_review_beside_unit(owner_unit, review)
    if review is not None and head:
        _refuse("--review and --head are exclusive; give one or the other")
    if accept_replacement and (owner_unit is not None or head):
        _refuse("--accept-replacement needs a review merge pinned to its reviewed heads (no OWNER_UNIT, no --head): "
                "a replacement PR is matched by the review's reviewed head commit")
    subject_targets = None
    if owner_unit is None:
        target, members = resolve_review_subject(workspace_root, review, verb="merge")
        on_host = _review_members_on_host(workspace_root, members)
        if pr_ops.review_pr_groups(workspace_root, target):
            group_path, group = _find_review_pr_group(workspace_root, target)
        else:  # PRs opened outside gr2: adopt each one by its reviewed head commit
            try:
                group_path, group = pr_ops.adopt_review_pr_group(
                    workspace_root, target, platform_ops.get_platform_adapter("github"),
                    {slug: (m["remote"], m["commit"]) for slug, (m, _) in on_host.items()},
                )
            except platform_ops.AdapterError as exc:
                raise SystemExit(f"no PR group for review {target}, and none could be adopted: {exc}") from exc
        owner_unit, resolved_lane = str(group.get("owner_unit")), str(group.get("lane_name"))
        subject_targets = {slug: MergeVerificationTarget(repo_root=checkout, remote=m["remote"])
                           for slug, (m, checkout) in on_host.items()}
        if not head:
            head = [f"{slug}={m['commit']}" for slug, (m, _) in on_host.items()]
    else:
        resolved_lane = _resolve_lane_name(workspace_root, owner_unit, lane_name)
        group_path, group = _find_pr_group(workspace_root, owner_unit, resolved_lane)
    adapter = platform_ops.get_platform_adapter(str(group.get("platform", "github")))
    pending_conflict: _UnpinnedPins | None = None
    try:
        expected_heads = _parse_head_pins(head, group)
    except _UnpinnedPins as exc:
        # The library refuses what is left unpinned, before any read or write, and its
        # refusal names every unpinned member; a repo pinned twice is refused below,
        # AMBIGUOUS with both pins, since the library takes one pin per repo. No stderr
        # line on either path: the parse's own sentence describes an unpinned mode that
        # does not exist ("would merge unpinned", "or none").
        expected_heads = exc.pins
        if exc.conflicted:
            pending_conflict = exc
    except ValueError as exc:
        typer.echo(f"gr2: {exc}", err=True)
        raise typer.Exit(code=1) from exc
    merged: list[str] = []
    failed: list[dict[str, object]] = []
    if failed:
        group["group_state"] = "partially_merged" if merged else "merge_failed"
        group["merged"] = merged
        group_path.write_text(json.dumps(group, indent=2) + "\n")
        payload = {
            "status": "partial_failure" if merged else "failed",
            "pr_group_id": group["pr_group_id"],
            "owner_unit": owner_unit,
            "lane_name": resolved_lane,
            "merged": merged,
            "failed": failed,
            "state_path": str(group_path),
        }
        if json_output:
            typer.echo(json.dumps(payload, indent=2))
        else:
            typer.echo(json.dumps(payload, indent=2))
        raise typer.Exit(code=1)
    try:
        merge_targets = subject_targets if subject_targets is not None else _merge_verification_targets(
            workspace_root,
        )
        # Built after the targets are known, so the group's own refusals (malformed,
        # empty, a member with no target) come first, as the more basic errors.
        if pending_conflict is not None:
            refusal = _ambiguous_pin_refusal(group, pending_conflict, merge_targets)
            if refusal is not None:
                raise refusal
        result = pr_ops.merge_pr_group(
            workspace_root=workspace_root,
            pr_group_id=str(group["pr_group_id"]),
            adapter=adapter,
            actor=f"agent:{owner_unit}",
            method=pr_ops.resolve_merge_method(
                explicit=method,
                # A native root may hold no lane spec; read its settings when it does, and fall back to
                # the default (a merge commit) when it does not.
                configured=_configured_merge_method(workspace_root)
                if subject_targets is None or spec_apply.workspace_spec_path(workspace_root).exists() else None,
            ),
            verification_targets=merge_targets,
            report=lambda message: typer.echo(message, err=True),
            expected_heads=expected_heads,
            accept_replacement=accept_replacement,
        )
        completed = list(result.get("completed", []))
        merged = [str(item["repo"]) for item in completed]
        payload = {
            "pr_group_id": group["pr_group_id"],
            "owner_unit": owner_unit,
            "lane_name": resolved_lane,
            "merged": merged,
            "merged_receipts": completed,
            "state_path": str(group_path),
        }
    except pr_ops.ClosedMembersError as exc:
        reviewed_heads = {slug: m["commit"] for slug, (m, _) in on_host.items()} if subject_targets is not None else {}
        named, one_each = [], bool(reviewed_heads)
        for repo, number in exc.closed:
            sha = reviewed_heads.get(repo)
            others = [p for p in (adapter.pr_for_head(repo, sha) if sha else [])
                      if str(p.get("state", "")).lower() == "open" and p.get("number") != number]
            alt = f", and #{others[0]['number']} is open at its reviewed head" if others else ""
            named.append(f"{repo}#{number} is closed{alt}")
            one_each = one_each and len(others) == 1
        # Case 3(b): exactly one other open PR at each closed member's reviewed head. Name the one command
        # that lands it; the re-run still checks the base and reads each replacement's host head first.
        rerun = (f" To merge the open PR in its place: gr2 pr merge {shlex.quote(str(workspace_root))} "
                 f"--review {shlex.quote(target)} --accept-replacement" if one_each else "")
        raise SystemExit(f"refusing to merge PR group {group['pr_group_id']}: " + "; ".join(named)
                         + ". next: reopen the recorded PR, or open a new group with `gr2 pr create`." + rerun)
    except pr_ops.PRPrePassRefusal as exc:
        # Refused before the first merge: nothing happened, so nothing is written.
        payload = {
            "status": exc.status,
            "pr_group_id": group["pr_group_id"],
            "owner_unit": owner_unit,
            "lane_name": resolved_lane,
            "merged": [],
            "refused": [{"repo": exc.repo, "number": exc.pr_number, "reason": exc.reason}],
            "members": [
                {
                    **{key: row.get(key) for key in ("repo", "number", "pin", "host_head", "state")},
                    **({"pins": list(row["pins"])} if "pins" in row else {}),
                }
                for row in exc.members
            ],
        }
        if json_output:
            typer.echo(json.dumps(payload, indent=2))
        else:
            typer.echo(f"merge refused for {exc.repo}#{exc.pr_number}: {exc.reason}")
            for row in payload["members"]:
                pin_text = (", ".join(sha[:12] for sha in row["pins"]) if row.get("pins")
                            else str(row["pin"] or "-")[:12])
                typer.echo(
                    f"  {row['repo']}#{row['number']}  pin {pin_text}  "
                    f"host {str(row['host_head'] or '-')[:12]}  {row['state']}"
                )
        raise typer.Exit(code=exc.exit_code)
    except pr_ops.PRMergeError as exc:
        # Read the record back first: a merge that went ahead with --accept-replacement rewrote it with the
        # replacement's number, and this dict was loaded before that, so writing it would name the closed PR again.
        group = json.loads(group_path.read_text())
        completed = [item.as_dict() for item in exc.completed]
        merged = [str(item["repo"]) for item in completed]
        if exc.outcome_unknown:
            group["group_state"] = "merge_outcome_unknown"
        elif exc.operation_acknowledged:
            group["group_state"] = "merge_postcondition_failed"
        else:
            group["group_state"] = "partially_merged" if merged else "merge_failed"
        group["merged"] = merged
        group["completed"] = completed
        group_path.write_text(json.dumps(group, indent=2) + "\n")
        payload = {
            "status": (
                "outcome_unknown"
                if exc.outcome_unknown
                else (
                    "postcondition_failed"
                    if exc.operation_acknowledged
                    else ("partial_failure" if merged else "failed")
                )
            ),
            "pr_group_id": group["pr_group_id"],
            "owner_unit": owner_unit,
            "lane_name": resolved_lane,
            "merged": merged,
            "merged_receipts": completed,
            "failed": [
                {
                    "repo": exc.repo,
                    "number": exc.pr_number,
                    "reason": exc.reason,
                    "operation_acknowledged": exc.operation_acknowledged,
                }
            ],
            "state_path": str(group_path),
        }
        if json_output:
            typer.echo(json.dumps(payload, indent=2))
        else:
            typer.echo(json.dumps(payload, indent=2))
        raise typer.Exit(code=1)
    if json_output:
        typer.echo(json.dumps(payload, indent=2))
    else:
        typer.echo(json.dumps(payload, indent=2))


def _resolve_remote_head(repo: Path, remote: Optional[str], head: Optional[str]) -> tuple[str, str]:
    """Fill --remote and --head from the repo when not given, and say on stderr what was resolved."""
    url, rsrc = defaults.remote(repo, remote)
    sha, hsrc = defaults.head(repo, head)
    typer.echo(f"resolved: remote={defaults.shown(url)} ({rsrc}), head={sha} ({hsrc})", err=True)
    return url, sha


def _require_repo(repo: Path) -> Path:
    """The top of the repository `repo` is in, the way git resolves it, so a directory inside a member runs
    against the member. A path that is not there or not inside a repository is refused by naming the path,
    before any remote is looked for: otherwise the missing remote of a repo that does not exist is the cause."""
    path = repo.resolve()
    if not path.exists():
        raise check_records.CheckRefused(f"repo_not_found: {path} does not exist")
    try:
        proc = gitops.git(path, "rev-parse", "--show-toplevel") if path.is_dir() else None
    except PermissionError:
        proc = None
    if proc is None or proc.returncode != 0 or not proc.stdout.strip():
        raise check_records.CheckRefused(f"not_a_repository: {path} is not inside a git repository")
    return Path(proc.stdout.strip())


@check_app.command("run")
def check_run(
    repo: Path,
    command: List[str] = typer.Argument(..., help="Command arguments after --"),
    remote: Optional[str] = typer.Option(None, "--remote", help="Remote URL, path or name; default: the branch's upstream, else origin"),
    head: Optional[str] = typer.Option(None, "--head", help="Commit to check; default: HEAD"),
    name: str = typer.Option("test", "--name"),
) -> None:
    """Execute at the exact commit and publish its observation."""
    try:
        repo = _require_repo(repo)
        remote, head = _resolve_remote_head(repo, remote, head)
        result = check_records.run_check(repo, remote, head, name, command)
    except (check_records.CheckRefused, defaults.Unresolved, subprocess.SubprocessError, OSError) as exc:
        typer.echo(json.dumps({"status": "fail", "reason": str(exc)}))
        raise typer.Exit(2)
    typer.echo(json.dumps(result))
    if result["observation"]["result"] != "pass":
        raise typer.Exit(1)


@check_app.command("set", cls=ReviewHeadTrailingCommand)
def check_set(
    workspace_root: Path,
    review_id: str = typer.Argument(..., help="The pinned review, gr:<sha>"),
    command: List[str] = typer.Argument(None, help="The command to run, after --"),
    name: str = typer.Option(set_check.SET_CHECK_NAME, "--name", help="Name the set record is stored under"),
    root_commit: Optional[str] = typer.Option(
        None, "--root-commit",
        help="Check a DECLARED set (a [[sets]] table in grip.toml) at this root commit instead of a review"),
    set_name: Optional[str] = typer.Option(None, "--set", help="With --root-commit: the declared set to check"),
    visibility: Optional[List[str]] = typer.Option(
        None, "--visibility",
        help="With --root-commit, NAME=public|private, repeatable: every member of the set must be declared, and the "
             "workspace itself as .=public when a member is public (a review carries its members' visibility from review pin)"),
    at_remote_heads: Optional[str] = typer.Option(
        None, "--at-remote-heads",
        help="Check the review's members at the head this branch names on each member's remote NOW (after a move); "
             "recorded as remote_set, which no merge reads"),
    root: Optional[Path] = ROOT_OPTION,
) -> None:
    """Run ONE command over every member of a pinned review, side by side at the pinned heads, and publish it.

    Each member is reconstructed into <lane>/<key> (its tree proven equal to the pinned head's), the command runs
    once at the lane root with GR2_SET_ROOT, GR2_REVIEW_ID and GR2_SET_MEMBERS set, and the result is published to
    every member's remote as a check named `set` that carries this review and this set of heads. Exit 0 pass,
    1 fail, 2 refused or not published to every member.
    """
    declared = _parse_visibility_flags(visibility or [])
    try:
        if declared and root_commit is None:
            raise check_records.CheckRefused("visibility_applies_to_root_commit: a review carries each member's visibility; "
                                             "declare it when you pin (gr2 review pin --visibility NAME=public|private)")
        if at_remote_heads is not None:
            if root_commit is not None or set_name is not None:
                raise check_records.CheckRefused("at_remote_heads_takes_a_review: gr2 check set <workspace> gr:<id> --at-remote-heads <branch> -- <command>")
            result = set_check.run_set_check_at_remote_heads(workspace_root, review_id, at_remote_heads, command or [])
        elif root_commit is not None:
            if review_id != ROOT_COMMIT_SUBJECT or not set_name:
                raise check_records.CheckRefused("declared_set_check_needs_a_set: gr2 check set <workspace> --root-commit <sha> --set <name> --visibility <member>=public|private --visibility .=public|private -- <command>")
            result = set_check.run_declared_set_check(workspace_root, set_name, root_commit, command or [], declared)
        elif set_name is not None:
            raise check_records.CheckRefused("set_applies_to_root_commit: pass --root-commit with --set")
        else:
            result = set_check.run_set_check(workspace_root, review_id, name, command or [])
    except (check_records.CheckRefused, defaults.Unresolved, subprocess.SubprocessError, OSError) as exc:
        typer.echo(json.dumps({"status": "fail", "reason": str(exc)}))
        raise typer.Exit(2)
    tail = result.pop("output_tail")
    typer.echo(json.dumps(result))
    if at_remote_heads is not None:
        for m in result["members"]:
            typer.echo(f"{m['key']}: {m['head']}" + (f" (moved from {m['pinned_head']})" if m["moved"] else ""), err=True)
    if root_commit is not None:
        from . import set_hints
        for line in set_hints.out_of_set_hints(workspace_root, result["root_commit"], set_name):
            typer.echo(line, err=True)
    if result["result"] != "pass":
        typer.echo(tail, err=True)
        raise typer.Exit(1)


@check_app.command("show")
def check_show(
    repo: Path,
    remote: Optional[str] = typer.Option(None, "--remote", help="Remote URL, path or name; default: the branch's upstream, else origin"),
    head: Optional[str] = typer.Option(None, "--head", help="Commit to read; default: HEAD"),
    member: str = typer.Option("repo", "--member"),
    required: List[str] = typer.Option(["test"], "--require"),
    review: Optional[str] = typer.Option(None, "--review", help="With --require set: count a `set` record only if it belongs to this review"),
    json_output: bool = typer.Option(False, "--json"),
) -> None:
    """Read fresh remote observations for this exact commit.

    A `set` record written by `check set` names the review it was run for. Without --review the answer is about the
    head alone; with it, a `set` record for another review reads as absent (reason required_check_stale)."""
    repo = defaults.toplevel(repo)  # the same repo `check run` recorded, so a subdirectory reads the same snapshot
    try:
        remote, head = _resolve_remote_head(repo, remote, head)
    except defaults.Unresolved as exc:
        typer.echo(json.dumps({"status": "fail", "reason": str(exc)}))
        raise typer.Exit(2)
    if review is not None and set_check.SET_CHECK_NAME not in required:
        typer.echo(json.dumps({"status": "fail", "reason": "review_applies_to_set: pass --require set with --review"}))
        raise typer.Exit(2)
    target = {"path": repo, "key": member, "remote": remote}
    if review is None:
        result = check_records.read_remote_check(remote, target, head, required)
    else:
        result = set_check.read_for_review(remote, target, head, required, review)
    typer.echo(json.dumps(result))
    if result["status"] == "fail":
        raise typer.Exit(2)


def main() -> None:
    """The full command tree inside the one boundary every way in shares (dispatch.run)."""
    from .dispatch import run
    run(app)


if __name__ == "__main__":
    # Same reason as __main__.py: one boundary, and every way in goes through it.
    main()
