"""The root README's Quick Start says a stranger can follow it from a fresh PyPI install. This runs it.

test_readme_walk.py walks gr2/README.md in-process, through the typer test runner, so it can never see which `gr`
is on PATH or what the console script prints. This twin walks the ROOT README's Quick Start the way a stranger
does: each fenced block goes to a real `bash` as written, in a scratch HOME, with the console scripts that
`pip install gitgrip` put on PATH.

Two rows:
  * the walk (GR_ROOT_README_WALK=1, set by the box run after a PyPI install) runs every command in the Quick Start;
  * the fence (always) says the gr1 commands live under a gr1 heading, so a gr1 block cannot drift back above it.

The Quick Start region is the text from its heading to the next heading, or to the first heading that names gr1:
what sits under a gr1 heading is for the Rust gr and is not walked here.
"""

from __future__ import annotations

import os
import re
import shutil
import subprocess
from pathlib import Path

import pytest

README = Path(__file__).resolve().parents[2] / "README.md"
WALK_ON = os.environ.get("GR_ROOT_README_WALK") == "1"


def _headings(text: str) -> list[tuple[int, str]]:
    """(offset, heading line) for every markdown heading outside a fenced block."""
    out, pos, fenced = [], 0, False
    for line in text.splitlines(keepends=True):
        if line.startswith("```"):
            fenced = not fenced
        elif not fenced and re.match(r"#{1,6} ", line):
            out.append((pos, line.strip()))
        pos += len(line)
    return out


def quick_start_region(text: str) -> str:
    heads = _headings(text)
    start = next(i for i, (_, h) in enumerate(heads) if re.fullmatch(r"## Quick Start\s*", h))
    begin = heads[start][0]
    end = len(text)
    for off, h in heads[start + 1:]:
        if h.startswith("## ") or re.search(r"gr1", h, re.I):
            end = off
            break
    return text[begin:end]


def bash_blocks(region: str) -> list[str]:
    return [m.group(1) for m in re.finditer(r"```(?:bash|sh)\n(.*?)```", region, re.S)]


def first_gr1_heading_offset(text: str) -> int | None:
    for off, h in _headings(text):
        if re.search(r"gr1", h, re.I):
            return off
    return None


def test_the_quick_start_region_has_commands():
    """The control for the other two rows: an extractor that finds nothing would make them pass for no reason."""
    blocks = bash_blocks(quick_start_region(README.read_text(encoding="utf-8")))
    assert blocks, "no bash block between '## Quick Start' and the next heading"


def test_gr1_commands_sit_under_a_gr1_heading():
    """`gr init` is gr1's verb; on a PyPI install `gr` answers 'No such command init' (Truss's stranger run).

    So no `gr init` line may come before the first heading that names gr1, and such a heading must exist."""
    text = README.read_text(encoding="utf-8")
    fence = first_gr1_heading_offset(text)
    assert fence is not None, "the README has no heading that names gr1, so gr1's Quick Start has nowhere to live"
    stray = [m.start() for m in re.finditer(r"^\s*gr init\b", text, re.M) if m.start() < fence]
    assert not stray, f"{len(stray)} `gr init` line(s) before the first gr1 heading (offset {fence})"


@pytest.mark.skipif(not WALK_ON, reason="set GR_ROOT_README_WALK=1 on a machine where `pip install gitgrip` put gr on PATH")
def test_every_quick_start_command_runs_on_a_pypi_install(tmp_path):
    """Each block runs as written, `~/ws` and all, in a scratch HOME holding two clones side by side."""
    home = tmp_path / "home"
    ws = home / "ws"
    ws.mkdir(parents=True)
    # a stranger has git configured; gr2's own walk (test_readme_walk.py) gives its HOME the same identity
    (home / ".gitconfig").write_text("[user]\n\tname = You\n\temail = you@example.com\n")
    git =["git", "-c", "user.name=walk", "-c", "user.email=walk@example.invalid"]
    for name in ("repo-a", "repo-b"):
        bare = tmp_path / f"{name}.git"
        subprocess.run(["git", "init", "-q", "--bare", "-b", "main", str(bare)], check=True)
        seed = tmp_path / f"seed-{name}"
        subprocess.run(["git", "init", "-q", "-b", "main", str(seed)], check=True)
        subprocess.run([*git, "-C", str(seed), "commit", "-q", "--allow-empty", "-m", "init"], check=True)
        subprocess.run(["git", "-C", str(seed), "push", "-q", str(bare), "HEAD:refs/heads/main"], check=True)
        subprocess.run(["git", "clone", "-q", str(bare), str(ws / name)], check=True)
    env = {**os.environ, "HOME": str(home)}
    which = subprocess.run(["bash", "-c", "command -v gr gr2; gr --version 2>&1 | head -1"], capture_output=True,
                           text=True, env=env)
    print("WHICH-GR:", which.stdout.strip().replace("\n", " | "))  # the line that tells a stranger which gr they got
    assert shutil.which("gr", path=env["PATH"]), "no gr on PATH: install gitgrip from PyPI first"
    blocks = bash_blocks(quick_start_region(README.read_text(encoding="utf-8")))
    assert blocks
    for i, block in enumerate(blocks, 1):
        run = subprocess.run(["bash", "-e", "-c", block], cwd=home, capture_output=True, text=True, env=env)
        assert run.returncode == 0, f"block {i} exited {run.returncode}\n--- block ---\n{block}\n--- stderr ---\n{run.stderr[-800:]}"
