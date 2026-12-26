"""A root cloned with --separate-git-dir keeps its git dir, and so the checkout's scratch, on one disk and its files on
another; no rename can move a finished scratch into the member's place there. Checkout carries it over by copy, and
nothing half is ever read as work: the files go first, then the .git under another name, renamed to .git last. A copy
that fails leaves the place as it was. The rename's EXDEV is planted in most rows; one row runs on two real file
systems when the box has them.
"""
from __future__ import annotations

import errno
import os
import shutil
import stat
import subprocess
import sys
from pathlib import Path

import pytest

from gr2.python_cli import griplink
from gr2.python_cli.griplink import GriplinkRefusal

from tests.test_checkout_half_clone import _empty_place
from tests.test_griplink_step1 import ENV, git, world  # noqa: F401  (api and web, pushed once)
from tests.test_griplink_step3 import _desk, _scratches

# The child's gr2 with only the rename of a scratch failing as it fails across disks; everything else as typed.
_PLANTED_CHILD = (
    "import errno, sys\n"
    "from pathlib import Path\n"
    "real = Path.rename\n"
    "def other_disk(self, target):\n"
    "    if 'pull-scratch' in str(self):\n"
    "        raise OSError(errno.EXDEV, 'Invalid cross-device link', str(self))\n"
    "    return real(self, target)\n"
    "Path.rename = other_disk\n"
    "from gr2.python_cli.app import app\n"
    "sys.argv[0] = 'gr2'\n"
    "app()\n")


def _plant_other_disk(monkeypatch, err: OSError | None = None) -> None:
    real = Path.rename

    def other_disk(self, target):
        if "pull-scratch" in str(self):
            raise err or OSError(errno.EXDEV, "Invalid cross-device link", str(self))
        return real(self, target)

    monkeypatch.setattr(griplink.Path, "rename", other_disk)


def _pin_with_link_tool_and_change(w: dict) -> tuple[str, str]:
    """api's pin moves to a commit adding a symlink and an executable file; then a workspace change to src/f2.py is
    committed into the root (not promoted) and the root pushed. Returns (pin, the change's text)."""
    ws = w["ws"]
    api = griplink.member_dir(ws, "api")
    (api / "tool.sh").write_text("#!/bin/sh\necho tool\n")
    (api / "tool.sh").chmod(0o755)
    os.symlink("src/f1.py", api / "link")
    git(api, "add", "tool.sh", "link")
    git(api, "commit", "-q", "-m", "a link and a tool")
    pin = git(api, "rev-parse", "HEAD")
    git(api, "push", "-q", str(w["tmp"] / "remote-api.git"), "HEAD:main")
    git(ws, "update-index", "--cacheinfo", f"160000,{pin},api.griplink/{griplink.PIN}")
    griplink._cut(ws, "pin api", [git(ws, "rev-parse", "HEAD")])
    text = "a workspace change, not promoted\n"
    (api / "src" / "f2.py").write_text(text)
    git(api, "add", "src/f2.py")
    griplink.commit(ws, "api: a workspace change")
    griplink.push(ws)
    return pin, text


def _stands_carried(d: Path, pin: str, text: str) -> None:
    api = griplink.member_dir(d, "api")
    assert (api / ".git").is_dir() and not (api / ".git").is_symlink()
    assert git(api, "rev-parse", "HEAD") == pin
    # nothing but the staged change, and git's plumbing (which never refreshes the index) sees no false change
    assert git(api, "status", "--porcelain") == "M  src/f2.py", git(api, "status", "--porcelain")
    assert git(api, "diff-files", "--name-only") == ""
    assert (api / "src" / "f2.py").read_text() == text
    assert (api / "link").is_symlink() and os.readlink(api / "link") == "src/f1.py"
    assert stat.S_IMODE((api / "tool.sh").stat().st_mode) & 0o111 and not (api / "src" / "f1.py").stat().st_mode & 0o111
    assert sorted(p.name for p in api.iterdir()) == [".git", "link", "src", "tool.sh"]
    assert _scratches(d) == []


def _child_env() -> dict:
    """The environment as a person has it: none of gr2's own variables set."""
    return {k: v for k, v in os.environ.items() if not k.startswith(("GR2_", "GR_", "SYNAPT_"))}


def test_od1_a_scratch_on_another_disk_is_carried_over_by_gr2_checkout_as_typed(world, tmp_path):
    pin, text = _pin_with_link_tool_and_change(world)
    d = _desk(world)
    r = subprocess.run([sys.executable, "-c", _PLANTED_CHILD, "checkout"], cwd=d, env=_child_env(), text=True,
                       capture_output=True, timeout=600)
    assert r.returncode == 0, (r.returncode, r.stdout, r.stderr)
    _stands_carried(d, pin, text)
    assert griplink.status(d)["unstaged"] == {}
    r = subprocess.run([sys.executable, "-c", _PLANTED_CHILD, "checkout"], cwd=d, env=_child_env(), text=True,
                       capture_output=True, timeout=600)
    assert r.returncode == 0, (r.returncode, r.stdout, r.stderr)  # again: the carried checkout is read as finished
    _stands_carried(d, pin, text)


def test_od1b_no_copy_runs_while_the_place_has_a_git(world, monkeypatch):
    """The order the promise rests on: a process killed at any copy leaves files and no .git, and the .git appears
    with its index already refreshed."""
    pin, text = _pin_with_link_tool_and_change(world)
    d = _desk(world)
    places = [griplink.member_dir(d, m) for m in ("api", "web")]
    _plant_other_disk(monkeypatch)
    real, seen = shutil.copyfile, []

    def spy(src, dst, *a, **kw):
        seen.extend((p / ".git").exists() for p in places if Path(dst).is_relative_to(p))
        return real(src, dst, *a, **kw)

    moved, stale = Path.rename, []

    def last_act(self, target):  # the rename to .git: by then git must see no change it would have to refresh
        if Path(target).name == ".git":
            stale.append(subprocess.run(["git", f"--git-dir={self}", f"--work-tree={Path(target).parent}",
                                         "diff-files", "--name-only"], capture_output=True, text=True).stdout)
        return moved(self, target)

    monkeypatch.setattr(shutil, "copyfile", spy)
    monkeypatch.setattr(griplink.Path, "rename", last_act)
    griplink.checkout(d)
    assert len(seen) >= 4 and not any(seen), seen
    assert stale == ["", ""], stale
    _stands_carried(d, pin, text)


def test_od1c_windows_not_the_same_device_is_asked_by_its_number(world, monkeypatch):
    """Windows' ERROR_NOT_SAME_DEVICE (17); no Windows run is made here, the error is planted with no errno at all."""
    pin, text = _pin_with_link_tool_and_change(world)
    d = _desk(world)
    e = OSError("The system cannot move the file to a different disk drive")
    e.winerror = 17
    _plant_other_disk(monkeypatch, e)
    griplink.checkout(d)
    _stands_carried(d, pin, text)


@pytest.mark.parametrize("was", ["empty folder", "absent"])
def test_od2_a_copy_that_fails_half_way_leaves_the_place_as_it_was(world, monkeypatch, was):
    _pin_with_link_tool_and_change(world)
    d = _desk(world)
    api = griplink.member_dir(d, "api")
    if was == "absent":
        api.rmdir()
    _plant_other_disk(monkeypatch)
    real, calls = shutil.copyfile, []

    def full(src, dst, *a, **kw):
        calls.append(dst)
        if len(calls) == 3:
            raise OSError(errno.ENOSPC, "No space left on device", str(dst))
        return real(src, dst, *a, **kw)

    monkeypatch.setattr(shutil, "copyfile", full)
    with pytest.raises(GriplinkRefusal) as exc:
        griplink.checkout(d)
    said = str(exc.value)
    assert exc.value.code == 3 and said.startswith(
        "api: could not copy its checkout into place from the disk of the root's git dir: [Errno 28] No space left on "
        "device: "), said
    assert said.endswith("; api was not checked out. next: fix what the system names, then gr2 checkout again"), said
    assert len(calls) > 3  # it was half way: files were copied before and after the failing one
    assert (_empty_place(d) if was == "empty folder" else not os.path.lexists(api)) and _scratches(d) == []


def test_od3_an_interrupt_half_way_leaves_the_place_as_it_was(world, monkeypatch):
    _pin_with_link_tool_and_change(world)
    d = _desk(world)
    _plant_other_disk(monkeypatch)
    real, calls = shutil.copyfile, []

    def interrupted(src, dst, *a, **kw):
        calls.append(dst)
        if len(calls) == 3:
            raise KeyboardInterrupt
        return real(src, dst, *a, **kw)

    monkeypatch.setattr(shutil, "copyfile", interrupted)
    with pytest.raises(KeyboardInterrupt):
        griplink.checkout(d)
    assert _empty_place(d) and _scratches(d) == []


def test_od3b_a_place_that_cannot_be_emptied_is_named(world, monkeypatch):
    _pin_with_link_tool_and_change(world)
    d = _desk(world)
    api = griplink.member_dir(d, "api")
    _plant_other_disk(monkeypatch)
    real_copy, real_rm, calls = shutil.copyfile, griplink.rmtree_or_refuse, []

    def full(src, dst, *a, **kw):
        calls.append(dst)
        if len(calls) == 3:
            raise OSError(errno.ENOSPC, "No space left on device", str(dst))
        return real_copy(src, dst, *a, **kw)

    def stuck(path):
        if Path(path) == api:
            raise griplink.IncompleteRemoval(f"{api} could not be fully removed; 1 entry beneath it remains, including "
                                             f"{api / 'src'}")
        return real_rm(path)

    monkeypatch.setattr(shutil, "copyfile", full)
    monkeypatch.setattr(griplink, "rmtree_or_refuse", stuck)
    with pytest.raises(GriplinkRefusal) as exc:
        griplink.checkout(d)
    said = str(exc.value)
    assert exc.value.code == 3 and f"; and its place could not be emptied: {api} could not be fully removed; 1 entry " \
        f"beneath it remains, including {api / 'src'}; api was not checked out. next: fix what the system names, " \
        "remove what is left in its place, then gr2 checkout again" in said, said
    assert _scratches(d) == []


def test_od3c_a_checkout_killed_mid_copy_is_named_by_the_next_and_nothing_removed(world, tmp_path):
    """A kill no handler sees (os._exit in the child, as SIGKILL): files and no .git in the place."""
    _pin_with_link_tool_and_change(world)
    d = _desk(world)
    api = griplink.member_dir(d, "api")
    killed = _PLANTED_CHILD.replace("Path.rename = other_disk\n", (
        "Path.rename = other_disk\n"
        "import os, shutil\n"
        "real_copy, n = shutil.copyfile, []\n"
        "def kill(src, dst, *a, **kw):\n"
        "    n.append(dst)\n"
        "    if len(n) == 3:\n"
        "        os._exit(9)\n"
        "    return real_copy(src, dst, *a, **kw)\n"
        "shutil.copyfile = kill\n"))
    assert killed.count("os._exit(9)") == 1
    r = subprocess.run([sys.executable, "-c", killed, "checkout"], cwd=d, env=_child_env(), text=True,
                       capture_output=True, timeout=600)
    assert r.returncode == 9, (r.returncode, r.stdout, r.stderr)
    left = sorted(str(p.relative_to(api)) for p in api.rglob("*"))
    assert left and not (api / ".git").exists(), left
    with pytest.raises(GriplinkRefusal) as exc:
        griplink.checkout(d)
    assert exc.value.code == 3 and str(exc.value) == (
        "api: api.griplink/001.2_pin holds files but no checkout; nothing was checked out. next: move them aside, then "
        "gr2 checkout again"), str(exc.value)
    assert sorted(str(p.relative_to(api)) for p in api.rglob("*")) == left


def test_od5_a_pull_of_a_new_member_whose_move_crosses_disks(world, monkeypatch):
    w = world
    ws = w["ws"]
    d = _desk(w)
    griplink.checkout(d)
    git(w["tmp"], "init", "-q", "--bare", "-b", "main", str(w["tmp"] / "remote-lib.git"))
    src = w["tmp"] / "src-lib"
    src.mkdir()
    git(src, "init", "-q", "-b", "main")
    (src / "lib.py").write_text("a new member\n")
    git(src, "add", ".")
    git(src, "commit", "-q", "-m", "lib: v1")
    git(src, "push", "-q", str(w["tmp"] / "remote-lib.git"), "HEAD:main")
    griplink.add(ws, "lib", str(w["tmp"] / "remote-lib.git"))
    griplink.push(ws)
    pin = git(src, "rev-parse", "HEAD")
    _plant_other_disk(monkeypatch)
    real, seen = shutil.copyfile, []

    def spy(s, t, *a, **kw):
        seen.append(t)
        return real(s, t, *a, **kw)

    monkeypatch.setattr(shutil, "copyfile", spy)
    griplink.pull(d)
    lib = griplink.member_dir(d, "lib")
    assert seen and git(lib, "rev-parse", "HEAD") == pin and git(lib, "status", "--porcelain") == ""
    assert git(lib, "diff-files", "--name-only") == "" and (lib / "lib.py").read_text() == "a new member\n"
    assert _scratches(d) == []


def _second_disk(tmp_path: Path) -> Path | None:
    """A folder we may write on a file system other than tmp_path's, or None."""
    for base in ("/dev/shm",):
        if base and os.path.isdir(base) and os.access(base, os.W_OK) and os.stat(base).st_dev != tmp_path.stat().st_dev:
            return Path(base)
    return None


def test_od6_two_real_file_systems_a_separate_git_dir_checks_out_as_typed(world, tmp_path):
    """Nothing planted: the root's git dir on another file system (/dev/shm where it is one we may write)."""
    other = _second_disk(tmp_path)
    if other is None:
        pytest.skip("no second file system we may write (none at /dev/shm); the planted rows stand in")
    pin, text = _pin_with_link_tool_and_change(world)
    gd = Path(subprocess.run(["mktemp", "-d", str(other / "gr2-od6-XXXXXXXX")], check=True, capture_output=True,
                             text=True).stdout.strip())
    try:
        d = tmp_path / "split"
        subprocess.run(["git", "clone", "-q", "--no-local", f"--separate-git-dir={gd / 'git'}",
                        f"file://{world['remote']}", str(d)], check=True, capture_output=True)
        git(d, "fetch", "-q", "origin", f"+{griplink.NS}/*:{griplink.NS}/*")
        assert os.stat(griplink._git_dir(d)).st_dev != os.stat(d).st_dev
        for _ in range(2):
            r = subprocess.run([sys.executable, "-c", "import sys; from gr2.python_cli.app import app; "
                                "sys.argv[0] = 'gr2'; app()", "checkout"], cwd=d, env=_child_env(), text=True,
                               capture_output=True, timeout=600)
            assert r.returncode == 0, (r.returncode, r.stdout, r.stderr)
            _stands_carried(d, pin, text)
    finally:
        shutil.rmtree(gd, ignore_errors=True)


def test_a_member_under_a_folder_named_with_a_line_separator_reads_as_its_own(tmp_path):
    """git answers with two lines cut at \\n; U+2028 in a folder's name is one more name, not a line."""
    parent = tmp_path / "a\u2028b"
    try:
        parent.mkdir()
    except OSError as e:
        pytest.skip(f"the file system refuses the name with U+2028: {e}")
    m = parent / "m"
    subprocess.run(["git", "init", "-q", str(m)], check=True, capture_output=True)
    (m / "f").write_text("x\n")
    git(m, "add", "f")
    assert griplink._member_state(m) == (None, "")


def test_od3d_a_scratch_that_cannot_be_removed_after_a_carry_is_named_and_the_member_stands(world, monkeypatch):
    pin, text = _pin_with_link_tool_and_change(world)
    d = _desk(world)
    api = griplink.member_dir(d, "api")
    _plant_other_disk(monkeypatch)
    real, stuck = griplink.rmtree_or_refuse, []

    def held(path):
        if "pull-scratch" in str(path) and Path(path).exists() and (api / ".git").exists():
            stuck.append(path)
            raise griplink.IncompleteRemoval(f"{path} could not be fully removed; 1 entry beneath it remains, "
                                             f"including {Path(path) / '.git'}")
        return real(path)

    monkeypatch.setattr(griplink, "rmtree_or_refuse", held)
    with pytest.raises(GriplinkRefusal) as exc:
        griplink.checkout(d)
    said = str(exc.value)
    assert stuck and exc.value.code == 3 and said.startswith(
        "api: checked out at its pin, but its scratch could not be removed: "), said
    assert "next: remove it, then gr2 checkout again" in said, said
    assert git(api, "rev-parse", "HEAD") == pin and git(api, "diff-files", "--name-only") == ""
    assert (api / "src" / "f2.py").read_text() == text
    monkeypatch.setattr(griplink, "rmtree_or_refuse", real)
    griplink.checkout(d)  # the step it names: the member is read as finished, the other one checked out
    assert git(api, "status", "--porcelain") == "M  src/f2.py"
    assert (griplink.member_dir(d, "web") / ".git").is_dir()
