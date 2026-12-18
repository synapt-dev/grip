"""The agent guide's recipes run as the page prints them, in order, against local bare remotes.

``gr2 help agent`` (``api/skill.intro.md``) gives whole jobs as one script each and tells an agent to change only
the lines marked EDIT. This row does exactly that: it makes the workspace the page says to make, then runs
Recipe 1, Recipe 2 and Recipe 3 in turn, each with its EDIT lines pointed into a temp dir and nothing else
changed, and after each step asserts what the page says that step does. It stops at the first step that does not.

Recipes 4 and 5 are not run here: each starts from a review ID (`gr2 review pin` output, or a teammate's), and no
recipe on the page makes one, so there is no "as written" input for them yet.
"""
from __future__ import annotations

import os
import re
import subprocess
import sys
from pathlib import Path

from tests.test_skill_member_steps import ENV, INTRO, git, recipe

MEMBERS = ("alpha", "beta")


def edit(script: str, **values: str) -> str:
    """Set each EDIT variable on its own line; fails when the page no longer sets it exactly once."""
    for name, value in values.items():
        script, n = re.subn(rf"^{name}=/path/to/\S+", f"{name}={value}", script, flags=re.M)
        assert n == 1, f"the recipe no longer sets {name} on one EDIT line"
    return script


def run(script: str, env: dict, cwd: Path) -> subprocess.CompletedProcess:
    return subprocess.run(["bash", "-c", script], capture_output=True, text=True, env=env, cwd=cwd)


def test_recipes_1_2_3_run_as_written_in_order(tmp_path: Path):
    gr2_bin = Path(sys.executable).parent / "gr2"
    assert gr2_bin.is_file(), f"no gr2 console script beside {sys.executable}; install gr2 into this venv"
    env = {**os.environ, **ENV, "PATH": f"{gr2_bin.parent}{os.pathsep}{os.environ.get('PATH', '')}"}
    text = INTRO.read_text(encoding="utf-8")
    urls = []
    for name in MEMBERS:
        src = tmp_path / f"seed-{name}"
        src.mkdir()
        git(src, "init", "-q", "-b", "main")
        (src / "README").write_text(f"{name}\n")
        git(src, "add", "README")
        git(src, "commit", "-q", "-m", f"seed {name}")
        url = tmp_path / f"{name}.git"
        git(tmp_path, "clone", "-q", "--bare", str(src), str(url))
        urls.append(url)
    remote_main = {m: git(u, "rev-parse", "main") for m, u in zip(MEMBERS, urls)}

    # Step 0, the workspace Recipe 2 asks for: "Make the workspace with a plain `gr2 store init`, then add
    # `mode = "full"` as the first line of its `grip.toml`."
    ws = tmp_path / "ws"
    init = subprocess.run([str(gr2_bin), "store", "init", str(ws),
                           *(a for m, u in zip(MEMBERS, urls) for a in ("--clone", f"{m}={u}"))],
                          capture_output=True, text=True, env=env)
    assert init.returncode == 0, ("step 0: store init", init.stdout, init.stderr)
    grip_toml = ws / "grip.toml"
    assert grip_toml.is_file(), "step 0: `store init` wrote no grip.toml"
    grip_toml.write_text('mode = "full"\n' + grip_toml.read_text(encoding="utf-8"), encoding="utf-8")
    top = grip_toml.read_text(encoding="utf-8").split("\n[", 1)[0]
    assert re.search(r'^mode *= *"full"', top, re.M), ("step 0: no top-level mode = \"full\"", top)

    # Recipe 1: every member at its remote main, plus one new commit, not pushed.
    r1 = run(edit(recipe(text, "### Recipe 1:"), WS=str(ws)), env, tmp_path)
    assert r1.returncode == 0, ("Recipe 1", r1.stdout, r1.stderr)
    heads = {}
    for m in MEMBERS:
        heads[m] = git(ws / m, "rev-parse", "HEAD")
        assert git(ws / m, "rev-parse", "HEAD~1") == remote_main[m], ("Recipe 1: not one commit on main", m)
        assert git(urls[MEMBERS.index(m)], "rev-parse", "main") == remote_main[m], ("Recipe 1 pushed", m)
        assert f"{m} {heads[m]}" in r1.stdout.splitlines(), ("Recipe 1: last loop does not print the head", m)

    # Recipe 2: record the workspace to ONE address; nothing is pushed to any member remote.
    root = tmp_path / "root.git"                   # Recipe 2 makes it, as the page prints
    r2 = run(edit(recipe(text, "### Recipe 2:"), WS=str(ws), ROOT=str(root)), env, tmp_path)
    assert r2.returncode == 0, ("Recipe 2", r2.stdout, r2.stderr)
    assert git(root, "for-each-ref", "--format=%(refname)"), "Recipe 2: the one address holds no ref"
    for m, u in zip(MEMBERS, urls):
        assert git(u, "rev-parse", "main") == remote_main[m], ("Recipe 2 pushed to a member remote", m)
        assert subprocess.run(["git", "-C", str(u), "cat-file", "-e", heads[m]], env={**os.environ, **ENV},
                              capture_output=True).returncode != 0, ("Recipe 2 sent the member commit", m)

    # Recipe 3: a fresh rebuild from that one address has every member at the exact unpushed commit.
    dest = tmp_path / "rebuilt"
    r3 = run(edit(recipe(text, "### Recipe 3:"), ROOT=str(root), DEST=str(dest)), env, tmp_path)
    assert r3.returncode == 0, ("Recipe 3", r3.stdout, r3.stderr)
    for m in MEMBERS:
        assert git(dest / m, "rev-parse", "HEAD") == heads[m], ("Recipe 3: member not at its recorded commit", m)
        assert f"{m} {heads[m]}" in r3.stdout.splitlines(), ("Recipe 3: last loop does not print the head", m)
