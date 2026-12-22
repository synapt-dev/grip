"""A lane seeded from the workspace cache owns its objects (grip#1731): it is a local clone of the cache, so git
hardlinks the object files and writes no alternates file, and the lane keeps every commit it holds after the cache
drops one (a refresh prunes the ref, then gc)."""

from __future__ import annotations

import subprocess
from pathlib import Path

from gr2.python_cli import clone_exec, gitops


def _git(cwd: Path, *args: str) -> str:
    return subprocess.run(["git", "-C", str(cwd), *args], check=True, capture_output=True, text=True).stdout.strip()


def _host_with_branch(tmp_path: Path) -> tuple[Path, str]:
    work = tmp_path / "work"
    subprocess.run(["git", "init", "-q", "-b", "main", str(work)], check=True)
    _git(work, "-c", "user.name=t", "-c", "user.email=t@example.invalid", "commit", "-q", "--allow-empty", "-m", "main")
    _git(work, "switch", "-q", "-c", "feat")
    _git(work, "-c", "user.name=t", "-c", "user.email=t@example.invalid", "commit", "-q", "--allow-empty", "-m", "feat")
    feat = _git(work, "rev-parse", "HEAD")
    _git(work, "switch", "-q", "main")
    bare = tmp_path / "host.git"
    subprocess.run(["git", "clone", "-q", "--bare", str(work), str(bare)], check=True)
    return bare, feat


def test_a_seeded_lane_keeps_a_commit_the_cache_later_drops(tmp_path):
    bare, feat = _host_with_branch(tmp_path)
    url = f"file://{bare}"
    cache = tmp_path / "cache" / "host.git"
    gitops.ensure_repo_cache(url, cache)
    lane = tmp_path / "lane"
    clone_exec._lane_clone(url, lane, reference=cache)
    assert not (lane / ".git" / "objects" / "info" / "alternates").exists()
    assert _git(lane, "remote", "get-url", "origin") == url
    assert _git(lane, "rev-parse", "refs/remotes/origin/feat") == feat
    # The cache drops the commit: the host deletes the branch, the cache refreshes (pruning the ref), then gc.
    _git(bare, "branch", "-D", "feat")
    gitops.ensure_repo_cache(url, cache)
    _git(cache, "gc", "-q", "--prune=now")
    assert subprocess.run(["git", "-C", str(cache), "cat-file", "-e", f"{feat}^{{commit}}"]).returncode != 0
    subprocess.run(["git", "-C", str(lane), "fsck", "--no-progress"], check=True, capture_output=True)
    assert _git(lane, "cat-file", "-t", feat) == "commit"


def test_a_lane_with_no_cache_clones_from_the_url(tmp_path):
    bare, _ = _host_with_branch(tmp_path)
    url = f"file://{bare}"
    lane = tmp_path / "lane"
    clone_exec._lane_clone(url, lane, reference=None)
    assert not (lane / ".git" / "objects" / "info" / "alternates").exists()
    assert _git(lane, "remote", "get-url", "origin") == url


def test_a_seeded_lane_keeps_its_cache_packs_shared_through_its_own_gc(tmp_path):
    bare, _ = _host_with_branch(tmp_path)
    url = f"file://{bare}"
    cache = tmp_path / "cache" / "host.git"
    gitops.ensure_repo_cache(url, cache)
    _git(cache, "gc", "-q")                                   # one pack in the cache
    lane = tmp_path / "lane"
    clone_exec._lane_clone(url, lane, reference=cache)
    packs = sorted((lane / ".git" / "objects" / "pack").glob("pack-*.pack"))
    assert packs and all(p.with_suffix(".keep").exists() for p in packs)
    cache_inodes = {p.stat().st_ino for p in (cache / "objects" / "pack").glob("pack-*.pack")}
    _git(lane, "gc", "-q")
    assert {p.stat().st_ino for p in (lane / ".git" / "objects" / "pack").glob("pack-*.pack")} & cache_inodes


def test_a_clone_asking_for_a_branch_the_cache_lacks_comes_from_the_url(tmp_path):
    """The cache can be behind the remote: a branch made on the host after the last refresh is not in it. A seed
    from the cache would die 'Remote branch not found'; the clone comes from the URL instead, borrowing nothing."""
    bare, _ = _host_with_branch(tmp_path)
    url = f"file://{bare}"
    cache = tmp_path / "cache" / "host.git"
    gitops.ensure_repo_cache(url, cache)
    work = tmp_path / "work"
    _git(work, "switch", "-q", "-c", "late")
    _git(work, "-c", "user.name=t", "-c", "user.email=t@example.invalid", "commit", "-q", "--allow-empty", "-m", "late")
    late = _git(work, "rev-parse", "HEAD")
    _git(work, "push", "-q", str(bare), "late")
    clone = tmp_path / "clone"
    clone_exec._git_clone(url, clone, branch="late", reference=cache)
    assert _git(clone, "rev-parse", "HEAD") == late
    assert _git(clone, "symbolic-ref", "--short", "HEAD") == "late"
    assert _git(clone, "remote", "get-url", "origin") == url
    assert not (clone / ".git" / "objects" / "info" / "alternates").exists()


def test_a_clone_asking_for_a_branch_the_cache_holds_is_seeded_from_the_cache(tmp_path):
    bare, feat = _host_with_branch(tmp_path)
    url = f"file://{bare}"
    cache = tmp_path / "cache" / "host.git"
    gitops.ensure_repo_cache(url, cache)
    clone = tmp_path / "clone"
    clone_exec._git_clone(url, clone, branch="feat", reference=cache)
    assert _git(clone, "rev-parse", "HEAD") == feat
    cache_inodes = {p.stat().st_ino for p in (cache / "objects").rglob("*") if p.is_file()}
    assert any(p.is_file() and p.stat().st_ino in cache_inodes for p in (clone / ".git" / "objects").rglob("*"))
