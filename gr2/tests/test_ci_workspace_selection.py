"""Witness for the gr2 cargo-workspace coverage fix (grip#1175).

The root ``Cargo.toml`` is a NON-VIRTUAL workspace root: ``[package] gitgrip`` and
``[workspace] members = ["gr2"]`` live in one file. For that shape a bare ``cargo``
command selects the ROOT PACKAGE only, so ``.github/workflows/ci.yml``'s
``cargo check``, ``cargo clippy`` (flags live in ``scripts/ci-clippy.sh``) and
``cargo test`` invocations all pass ``--workspace``. Nothing in this repository
noticed if those flags were dropped: ``gr2-cli`` silently stopped being compiled
and tested while every CI job stayed green.

This witness asserts the SELECTION, not the build:

* ``cargo metadata --no-deps --format-version 1`` reports ``gr2-cli`` in
  ``workspace_members`` and NOT in ``workspace_default_members`` -- the manifest
  still has the shape that makes ``--workspace`` load-bearing;
* every ``cargo check|clippy|test`` command that CI actually runs selects
  ``gr2-cli`` under the flags it passes;
* dropping ``--workspace`` from any one of the three gates turns the witness red
  (the mutation controls below), so it cannot silently become a no-op.

It compiles nothing: the metadata call takes milliseconds and the workflow
parsing is plain YAML/text.
"""
from __future__ import annotations

import json
import os
import re
import shlex
import subprocess
from pathlib import Path

import pytest
import yaml

REPO_ROOT = Path(__file__).resolve().parents[2]
CI_PATH = REPO_ROOT / ".github" / "workflows" / "ci.yml"
CLIPPY_SCRIPT_PATH = REPO_ROOT / "scripts" / "ci-clippy.sh"

TARGET = "gr2-cli"
GATE_SUBCOMMANDS = ("check", "clippy", "test")


def _cargo_metadata() -> dict:
    """The workspace shape cargo itself reports, with no dependency resolution."""
    cargo = os.environ.get("CARGO") or "cargo"
    proc = subprocess.run(
        [
            cargo,
            "metadata",
            "--no-deps",
            "--format-version",
            "1",
            "--manifest-path",
            str(REPO_ROOT / "Cargo.toml"),
        ],
        cwd=REPO_ROOT,
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert proc.returncode == 0, f"cargo metadata failed: {proc.stderr[-2000:]}"
    return json.loads(proc.stdout)


def _member_names(meta: dict) -> tuple[set[str], set[str]]:
    """(workspace_members, workspace_default_members) as package names, not ids."""
    by_id = {pkg["id"]: pkg["name"] for pkg in meta["packages"]}
    members = {by_id[i] for i in meta["workspace_members"]}
    defaults = {by_id[i] for i in meta["workspace_default_members"]}
    return members, defaults


def _selected_members(cmd: list[str], members: set[str], defaults: set[str]) -> set[str]:
    """Packages a cargo command selects, per cargo's own package-selection rules.

    ``--workspace``/``--all`` widens to every workspace member; explicit
    ``-p``/``--package`` specs name packages directly; otherwise cargo selects
    ``workspace_default_members`` (which for a non-virtual root is the root
    package only).
    """
    args = cmd[1:]
    workspace = False
    explicit: set[str] = set()
    i = 0
    while i < len(args):
        tok = args[i]
        if tok == "--":
            break
        if tok in ("--workspace", "--all"):
            workspace = True
        elif tok in ("-p", "--package"):
            i += 1
            assert i < len(args), f"{cmd!r}: -p/--package is missing its value"
            explicit.add(args[i].split("@", 1)[0])
        elif tok.startswith("--package="):
            explicit.add(tok.split("=", 1)[1].split("@", 1)[0])
        elif tok.startswith("-p") and tok != "-p":
            explicit.add(tok[2:].lstrip("=").split("@", 1)[0])
        i += 1
    if workspace:
        return set(members)
    if explicit:
        return explicit
    return set(defaults)


def _split_shell(segment: str) -> list[str]:
    try:
        return shlex.split(segment, comments=False)
    except ValueError:
        return segment.split()


def _cargo_commands_in_run(run_text: str) -> list[list[str]]:
    """Every ``cargo ...`` command in a workflow ``run:`` block, tokenized."""
    commands = []
    for line in run_text.splitlines():
        for segment in re.split(r"&&|\|\||[;|]", line):
            toks = _split_shell(segment.strip())
            if toks and (toks[0] == "cargo" or toks[0].endswith("/cargo")):
                commands.append(toks)
    return commands


def _subcommand(cmd: list[str]) -> str | None:
    for tok in cmd[1:]:
        if tok.startswith(("-", "+")):
            continue
        return tok
    return None


def _clippy_script_command(clippy_sh: str) -> list[str]:
    """The cargo command ``scripts/ci-clippy.sh`` runs, parsed from its ``cmd=(...)``."""
    match = re.search(r"^cmd=\((.*?)\)[ \t]*$", clippy_sh, re.MULTILINE | re.DOTALL)
    assert match, (
        "scripts/ci-clippy.sh no longer defines its command as a `cmd=(...)` array; "
        "update this witness so the clippy gate is still checked (grip#1175)"
    )
    toks = _split_shell(match.group(1))
    assert toks[:2] == ["cargo", "clippy"], f"unexpected clippy command in script: {toks!r}"
    return toks


def _gate_commands(ci_yaml: str, clippy_sh: str) -> list[tuple[str, str, list[str]]]:
    """(kind, label, tokens) for every cargo check/clippy/test command CI runs."""
    doc = yaml.safe_load(ci_yaml)
    jobs = doc.get("jobs") or {}
    gates: list[tuple[str, str, list[str]]] = []
    script_cmd: list[str] | None = None
    for job_name, job in jobs.items():
        for step in (job or {}).get("steps") or []:
            run = step.get("run")
            if not isinstance(run, str):
                continue
            step_name = step.get("name", "?")
            label = f"{job_name}/{step_name}"
            for toks in _cargo_commands_in_run(run):
                kind = _subcommand(toks)
                if kind in GATE_SUBCOMMANDS:
                    gates.append((kind, label, toks))
            if "scripts/ci-clippy.sh" in run:
                if script_cmd is None:
                    script_cmd = _clippy_script_command(clippy_sh)
                gates.append(("clippy", f"{label} -> scripts/ci-clippy.sh", script_cmd))
    return gates


def _gaps(
    ci_yaml: str, clippy_sh: str, members: set[str], defaults: set[str]
) -> tuple[list[str], list[tuple[str, str, list[str]]]]:
    """Gate commands whose package selection omits TARGET, plus all gates seen."""
    gates = _gate_commands(ci_yaml, clippy_sh)
    gaps = []
    for _, label, cmd in gates:
        if TARGET not in _selected_members(cmd, members, defaults):
            gaps.append(f"{label}: {' '.join(cmd)}")
    return gaps, gates


def _read_sources() -> tuple[str, str]:
    return CI_PATH.read_text(encoding="utf-8"), CLIPPY_SCRIPT_PATH.read_text(encoding="utf-8")


def test_metadata_keeps_workspace_flag_load_bearing() -> None:
    """gr2-cli must be a workspace member but NOT a default member."""
    meta = _cargo_metadata()
    members, defaults = _member_names(meta)
    assert TARGET in members, f"{TARGET} is no longer a workspace member: {sorted(members)}"
    assert TARGET not in defaults, (
        f"{TARGET} is now in workspace_default_members ({sorted(defaults)}): Cargo.toml "
        "stopped being a non-virtual root (or gained default-members), so --workspace is no "
        "longer load-bearing. Re-derive this witness for the new shape instead of leaving it "
        "vacuous."
    )


def test_every_ci_rust_gate_selects_gr2_cli() -> None:
    meta = _cargo_metadata()
    members, defaults = _member_names(meta)
    ci_yaml, clippy_sh = _read_sources()
    gaps, gates = _gaps(ci_yaml, clippy_sh, members, defaults)
    kinds = {kind for kind, _, _ in gates}
    assert kinds == set(GATE_SUBCOMMANDS), (
        f"expected cargo check, clippy and test gates in ci.yml, found {sorted(kinds)}; "
        "a renamed or removed gate would otherwise narrow this witness silently"
    )
    assert gaps == [], (
        "CI cargo gate(s) do not select gr2-cli, so the crate is silently untested even though "
        "every job is green:\n" + "\n".join(gaps)
    )


def test_selection_model_reads_flags_not_a_hardcoded_workspace_check() -> None:
    """Controls for _selected_members against the real workspace metadata."""
    meta = _cargo_metadata()
    members, defaults = _member_names(meta)
    assert TARGET not in _selected_members(["cargo", "test"], members, defaults)
    for cmd in (
        ["cargo", "test", "--workspace"],
        ["cargo", "test", "--all"],
        ["cargo", "test", "-p", TARGET],
        ["cargo", "test", "--package", TARGET],
        ["cargo", "test", f"--package={TARGET}"],
        ["cargo", "test", f"-p{TARGET}"],
    ):
        assert TARGET in _selected_members(cmd, members, defaults), f"{cmd!r} should select it"


@pytest.mark.parametrize(
    ("kind", "which", "old", "new"),
    [
        (
            "check",
            "ci",
            "cargo check --workspace --all-features",
            "cargo check --all-features",
        ),
        (
            "clippy",
            "clippy",
            "cmd=(cargo clippy --workspace --all-features --",
            "cmd=(cargo clippy --all-features --",
        ),
        (
            "test",
            "ci",
            "cargo test --workspace --all-features",
            "cargo test --all-features",
        ),
    ],
)
def test_dropping_workspace_flag_reddens_the_gate(
    kind: str, which: str, old: str, new: str
) -> None:
    """Mutation control: removing --workspace from each gate must produce a gap."""
    meta = _cargo_metadata()
    members, defaults = _member_names(meta)
    ci_yaml, clippy_sh = _read_sources()

    # Control: the unmutated workflow is green before the mutation proves anything.
    gaps, _ = _gaps(ci_yaml, clippy_sh, members, defaults)
    assert gaps == [], f"control: real ci.yml/clippy script must pass first, got {gaps}"

    if which == "ci":
        assert old in ci_yaml, f"mutation anchor missing from ci.yml: {old!r}"
        mutated_ci, mutated_clippy = ci_yaml.replace(old, new), clippy_sh
    else:
        assert old in clippy_sh, f"mutation anchor missing from scripts/ci-clippy.sh: {old!r}"
        mutated_ci, mutated_clippy = ci_yaml, clippy_sh.replace(old, new)

    mutated_gaps, mutated_gates = _gaps(mutated_ci, mutated_clippy, members, defaults)
    kind_labels = [lbl for k, lbl, _ in mutated_gates if k == kind]
    assert kind_labels, (
        f"mutation removed every {kind} gate from the parse; the control would be vacuous"
    )
    reddened = [
        gap for gap in mutated_gaps if any(gap.startswith(f"{lbl}:") for lbl in kind_labels)
    ]
    assert reddened, (
        f"dropping --workspace from the {kind} gate went unnoticed; gaps={mutated_gaps}"
    )
