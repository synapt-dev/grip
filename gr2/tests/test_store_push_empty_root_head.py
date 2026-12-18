"""A first `store push` into an EMPTY root leaves a root whose clone checks out the branch it wrote.

git's push never moves a remote's HEAD, and `git init --bare` points HEAD at its own default branch, so a store that
pushed main into a bare whose HEAD named master left a clone with no files, and `store materialize` in it found no
grip.toml. The rule: a bare on this machine (a path, or file://) that held no ref is set to the branch
pushed; any other URL is only read, and a mismatch is named with the line that fixes it; a root that already held a
ref is never touched.

Every bare here is made with `--initial-branch=master`, so the rows do not depend on the host's init.defaultBranch.
"""
from __future__ import annotations

import subprocess
from pathlib import Path

from tests.test_store_git_native_smoke import git, gr2
from tests.test_store_shadow_s1 import _store


def _master_bare(path: Path) -> Path:
    subprocess.run(["git", "init", "-q", "--bare", "--initial-branch=master", str(path)], check=True)
    return path


def _fresh(tmp_path: Path) -> Path:
    """A full-mode store on main with one recorded commit and no origin: the first push names its own target."""
    root, _ = _store(tmp_path, "full")
    git(root, "remote", "remove", "origin")
    return root


def _head(bare: Path) -> str:
    return git(bare, "symbolic-ref", "HEAD").stdout.strip()


def test_h1_an_empty_local_root_gets_head_on_the_pushed_branch_and_its_clone_has_the_store(tmp_path):
    root = _fresh(tmp_path)
    bare = _master_bare(tmp_path / "empty-root.git")
    pushed = gr2(root, "push", "--to", str(bare), check=False)
    assert pushed.returncode == 0, f"{pushed.stdout}\n{pushed.stderr}"
    assert _head(bare) == "refs/heads/main"
    assert "its HEAD now names refs/heads/main (it named refs/heads/master)" in pushed.stderr, pushed.stderr
    clone = tmp_path / "clone"
    cloned = subprocess.run(["git", "clone", "-q", str(bare), str(clone)], capture_output=True, text=True)
    assert cloned.returncode == 0 and "unable to checkout" not in cloned.stderr, cloned.stderr
    assert git(clone, "rev-parse", "HEAD").stdout.strip() == git(root, "rev-parse", "HEAD").stdout.strip()
    assert (clone / "grip.toml").is_file()
    built = gr2(clone, "materialize", check=False)
    assert built.returncode == 0, f"{built.stdout}\n{built.stderr}"


def test_h2_file_url_with_no_host_is_treated_as_the_same_local_bare(tmp_path):
    root = _fresh(tmp_path)
    bare = _master_bare(tmp_path / "empty-root.git")
    pushed = gr2(root, "push", "--to", f"file://{bare}", check=False)
    assert pushed.returncode == 0, f"{pushed.stdout}\n{pushed.stderr}"
    assert _head(bare) == "refs/heads/main"


def test_h3_control_a_root_that_already_held_a_ref_keeps_its_head(tmp_path):
    root = _fresh(tmp_path)
    bare = _master_bare(tmp_path / "used-root.git")
    seed = tmp_path / "seed"
    subprocess.run(["git", "init", "-q", "-b", "other", str(seed)], check=True)
    subprocess.run(["git", "-C", str(seed), "-c", "user.name=t", "-c", "user.email=t@example.invalid",
                    "commit", "-q", "--allow-empty", "-m", "seed"], check=True)
    subprocess.run(["git", "-C", str(seed), "push", "-q", str(bare), "other"], check=True)
    pushed = gr2(root, "push", "--to", str(bare), check=False)
    assert pushed.returncode == 0, f"{pushed.stdout}\n{pushed.stderr}"
    assert _head(bare) == "refs/heads/master"
    assert "HEAD" not in pushed.stderr, pushed.stderr


def test_h4_another_url_is_read_and_named_never_set(tmp_path, monkeypatch):
    """In-process: git reaches the bare, and the URL is taken as not on this machine, so B's branch runs. (An
    insteadOf rewrite cannot stand in for a remote host here: `remote get-url` returns the rewritten path, which is
    a bare on this machine, and A is then the right answer.)"""
    from gr2.python_cli import grip_cli
    root = _fresh(tmp_path)
    bare = _master_bare(tmp_path / "remote-root.git")
    git(root, "remote", "add", "origin", str(bare))
    git(root, "push", "-q", "--no-verify", "origin", "main")
    monkeypatch.setattr(grip_cli, "_local_bare_path", lambda root, url: None)
    notes: list[str] = []
    assert grip_cli._empty_root_head(root, "main", notes) == "mismatch"
    assert _head(bare) == "refs/heads/master"
    assert len(notes) == 1 and "gr2 cannot set another host's HEAD" in notes[0], notes
    # A HEAD naming a branch the root does not hold is listed by `ls-remote --symref` as no HEAD row at all.
    assert "HEAD names no branch, not refs/heads/main" in notes[0], notes
    assert "symbolic-ref HEAD refs/heads/main" in notes[0], notes


def test_h4b_a_url_that_names_a_host_is_not_a_local_bare(tmp_path):
    from gr2.python_cli import grip_cli
    bare = _master_bare(tmp_path / "r.git")
    assert grip_cli._local_bare_path(tmp_path, str(bare)) == bare
    assert grip_cli._local_bare_path(tmp_path, f"file://{bare}") == bare
    assert grip_cli._local_bare_path(tmp_path, f"file://localhost{bare}") == bare
    for url in ("https://example.invalid/r.git", "ssh://example.invalid/r.git", "example.invalid:r.git",
                f"file://otherhost{bare}", str(tmp_path)):   # the last: a directory that is not a bare repo
        assert grip_cli._local_bare_path(tmp_path, url) is None, url


def test_h5_control_an_empty_root_already_on_main_is_left_alone_and_says_nothing(tmp_path):
    root = _fresh(tmp_path)
    bare = tmp_path / "main-root.git"
    subprocess.run(["git", "init", "-q", "--bare", "--initial-branch=main", str(bare)], check=True)
    pushed = gr2(root, "push", "--to", str(bare), check=False)
    assert pushed.returncode == 0, f"{pushed.stdout}\n{pushed.stderr}"
    assert _head(bare) == "refs/heads/main"
    assert "HEAD" not in pushed.stderr, pushed.stderr
