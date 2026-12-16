"""A workspace repo cache holds branches, tags and gr2's own refs, never a host's refs/pull/*; a review cache stays a
full mirror; a pin held only by a pull ref is fetched by sha and pinned before any member moves.

Measured before the change (one box, gitgrip 2.0.0a13, django): the full mirror carried 29,666 refs/pull/* and a
778 MiB pack against 281 MiB for a plain clone."""

from __future__ import annotations

import subprocess
from pathlib import Path

import pytest

from gr2.python_cli import gitops, grip_cli

from .test_selected_workspace_commit import selected_workspace  # noqa: F401  (fixture)


def _git(cwd: Path, *args: str) -> str:
    return subprocess.run(["git", "-C", str(cwd), *args], check=True, capture_output=True, text=True).stdout.strip()


def _refs(repo: Path, prefix: str) -> list[str]:
    out = subprocess.run(["git", "-C", str(repo), "for-each-ref", "--format=%(refname)", prefix],
                         check=True, capture_output=True, text=True).stdout
    return [line for line in out.splitlines() if line]


def _url(bare: Path) -> str:
    # file:// makes git use its transport, which sends only what the refspecs reach; a plain path clones locally and
    # hardlinks the WHOLE object store, so an unreferenced PR head would be present without any fetch.
    return f"file://{bare}"


def _commit(repo: Path, msg: str) -> str:
    _git(repo, "-c", "user.name=t", "-c", "user.email=t@example.invalid", "commit", "-q", "--allow-empty", "-m", msg)
    return _git(repo, "rev-parse", "HEAD")


@pytest.fixture
def host(tmp_path: Path):
    """A bare 'host' with main, a tag, a gr2 ref, and a PR head reachable ONLY through refs/pull/1/head."""
    work = tmp_path / "work"
    subprocess.run(["git", "init", "-q", "-b", "main", str(work)], check=True)
    main = _commit(work, "main")
    _git(work, "tag", "v1")
    _git(work, "switch", "-q", "-c", "feature")
    pr_head = _commit(work, "pr head")
    _git(work, "switch", "-q", "main")
    bare = tmp_path / "host.git"
    subprocess.run(["git", "clone", "-q", "--bare", str(work), str(bare)], check=True)
    _git(bare, "update-ref", "refs/pull/1/head", pr_head)
    _git(bare, "update-ref", "refs/dev.synapt.grip/reviews/r1", main)
    _git(bare, "branch", "-D", "feature")
    assert _refs(bare, "refs/heads/") == ["refs/heads/main"]
    return bare, main, pr_head


def test_r1_fresh_workspace_cache_holds_no_pull_refs(host, tmp_path):
    bare, main, _ = host
    cache = tmp_path / "cache" / "host.git"
    assert gitops.ensure_repo_cache(_url(bare), cache) is True
    assert _refs(cache, "refs/pull/") == []
    assert _refs(cache, "refs/heads/") == ["refs/heads/main"]
    assert _refs(cache, "refs/tags/") == ["refs/tags/v1"]


def test_r2_refresh_keeps_the_narrow_set(host, tmp_path):
    bare, _, _ = host
    cache = tmp_path / "cache" / "host.git"
    gitops.ensure_repo_cache(_url(bare), cache)
    _git(bare, "update-ref", "refs/pull/2/head", _git(bare, "rev-parse", "main"))
    assert gitops.ensure_repo_cache(_url(bare), cache) is False
    assert _refs(cache, "refs/pull/") == []


def test_r5_gr2_own_refs_arrive_on_seed_and_refresh(host, tmp_path):
    bare, main, _ = host
    cache = tmp_path / "cache" / "host.git"
    gitops.ensure_repo_cache(_url(bare), cache)
    assert _refs(cache, "refs/dev.synapt.grip/") == ["refs/dev.synapt.grip/reviews/r1"]
    _git(bare, "update-ref", "refs/dev.synapt.grip/reviews/r2", main)
    gitops.ensure_repo_cache(_url(bare), cache)
    assert _refs(cache, "refs/dev.synapt.grip/") == ["refs/dev.synapt.grip/reviews/r1", "refs/dev.synapt.grip/reviews/r2"]


def test_r10_review_cache_is_still_a_full_mirror(host, tmp_path):
    bare, _, _ = host
    cache = tmp_path / "review" / "host.git"
    gitops.ensure_repo_cache(_url(bare), cache, full_mirror=True)
    assert _refs(cache, "refs/pull/") == ["refs/pull/1/head"]
    gitops.ensure_repo_cache(_url(bare), cache, full_mirror=True)
    assert _refs(cache, "refs/pull/") == ["refs/pull/1/head"]


def test_r6_old_full_cache_keeps_pull_refs_and_a_borrowing_lane_survives_gc(host, tmp_path):
    """An old full-mirror cache is narrowed on refresh WITHOUT deleting its refs/pull/*: a lane cloned with
    --reference-if-able at a PR head borrows that commit's objects from the cache, and deleting the ref then gc in the
    cache corrupts the lane."""
    bare, _, pr_head = host
    cache = tmp_path / "cache" / "host.git"
    gitops.ensure_repo_cache(_url(bare), cache, full_mirror=True)   # today's shape
    lane = tmp_path / "lane"
    subprocess.run(["git", "clone", "-q", "--reference-if-able", str(cache), str(bare), str(lane)], check=True)
    _git(lane, "fetch", "-q", str(cache), f"refs/pull/1/head:refs/heads/prlane")
    gitops.ensure_repo_cache(_url(bare), cache)                     # narrowed refresh
    assert _refs(cache, "refs/pull/") == ["refs/pull/1/head"]
    _git(cache, "gc", "-q", "--prune=now")
    subprocess.run(["git", "-C", str(lane), "fsck", "--no-progress"], check=True, capture_output=True)
    assert _git(lane, "rev-parse", "prlane") == pr_head


def test_r9_a_narrowed_refresh_leaves_other_namespaces_alone(host, tmp_path):
    bare, main, _ = host
    cache = tmp_path / "cache" / "host.git"
    gitops.ensure_repo_cache(_url(bare), cache)
    _git(cache, "update-ref", "refs/localsrc/k/head", main)
    gitops.ensure_repo_cache(_url(bare), cache)
    assert _refs(cache, "refs/localsrc/") == ["refs/localsrc/k/head"]


def test_r11_seed_from_a_local_checkout_keeps_its_remote_tracking_refs(host, tmp_path):
    """A seed from a local checkout stays a mirror of it: a commit only a remote-tracking ref of the checkout holds
    is in the cache before any network refresh."""
    bare, _, _ = host
    checkout = tmp_path / "checkout"
    subprocess.run(["git", "clone", "-q", str(bare), str(checkout)], check=True)
    _git(checkout, "switch", "-q", "-c", "side")
    only_remote = _commit(checkout, "only on a remote-tracking ref")
    _git(checkout, "update-ref", "refs/remotes/origin/side", only_remote)
    _git(checkout, "switch", "-q", "main")
    _git(checkout, "branch", "-D", "side")
    cache = tmp_path / "cache" / "host.git"
    gitops.ensure_repo_cache(_url(bare), cache, local_source=checkout)
    # REACHABLE from a ref, not merely present: a local clone hardlinks every object, so presence alone passes even
    # when no ref holds the commit (and a later gc would drop it), so a narrowed local seed would pass a
    # presence-only check.
    holders = _git(cache, "for-each-ref", "--contains", only_remote, "--format=%(refname)")
    assert holders, "no ref in the cache reaches the commit only a remote-tracking ref of the checkout held"


def test_helper_fetches_a_pull_only_commit_by_sha_and_pins_it_through_refresh_and_gc(host, tmp_path):
    bare, _, pr_head = host
    cache = tmp_path / "cache" / "host.git"
    gitops.ensure_repo_cache(_url(bare), cache)
    assert subprocess.run(["git", "-C", str(cache), "cat-file", "-e", f"{pr_head}^{{commit}}"]).returncode != 0
    assert gitops.ensure_commit_in_cache(_url(bare), cache, pr_head) is True
    assert _refs(cache, gitops.CACHE_PIN_NAMESPACE) == [f"{gitops.CACHE_PIN_NAMESPACE}{pr_head}"]
    gitops.ensure_repo_cache(_url(bare), cache)          # the refresh that would prune a pin under a fetched namespace
    _git(cache, "gc", "-q", "--prune=now")
    assert subprocess.run(["git", "-C", str(cache), "cat-file", "-e", f"{pr_head}^{{commit}}"]).returncode == 0


def test_helper_pins_a_commit_already_present_so_a_borrowing_lane_survives_the_branch_deletion(host, tmp_path):
    """A commit held in the cache only by a host branch is pinned when reported present: once the host deletes the
    branch, a narrowed refresh prunes the branch ref, and without the pin a lane borrowing the commit fails fsck after
    gc. A full mirror kept it through the host's refs/pull/*."""
    bare, _, _ = host
    work = tmp_path / "work2"
    subprocess.run(["git", "clone", "-q", str(bare), str(work)], check=True)
    _git(work, "switch", "-q", "-c", "feat")
    feat = _commit(work, "feat")
    _git(work, "push", "-q", "origin", "feat")
    _git(bare, "update-ref", "refs/pull/2/head", feat)
    cache = tmp_path / "cache" / "host.git"
    gitops.ensure_repo_cache(_url(bare), cache)
    assert _git(cache, "rev-parse", "refs/heads/feat") == feat
    lane = tmp_path / "lane"
    subprocess.run(["git", "clone", "-q", "--reference-if-able", str(cache), str(bare), str(lane)], check=True)
    _git(lane, "fetch", "-q", str(cache), "refs/heads/feat:refs/heads/featlane")
    assert gitops.ensure_commit_in_cache(_url(bare), cache, feat) is True
    assert _refs(cache, gitops.CACHE_PIN_NAMESPACE) == [f"{gitops.CACHE_PIN_NAMESPACE}{feat}"]
    _git(bare, "branch", "-D", "feat")                   # the PR branch deleted after merge
    gitops.ensure_repo_cache(_url(bare), cache)          # narrowed refresh prunes refs/heads/feat
    assert _refs(cache, "refs/heads/feat") == []
    _git(cache, "gc", "-q", "--prune=now")
    subprocess.run(["git", "-C", str(lane), "fsck", "--no-progress"], check=True, capture_output=True)
    assert _git(lane, "rev-parse", "featlane") == feat


def test_helper_reports_a_commit_present_in_another_repos_cache_without_pinning_it(host, tmp_path):
    bare, main, _ = host
    other = tmp_path / "other.git"
    subprocess.run(["git", "init", "-q", "--bare", str(other)], check=True)
    cache = tmp_path / "cache" / "host.git"
    gitops.ensure_repo_cache(str(other), cache)
    _git(cache, "fetch", "-q", str(bare), "refs/heads/main:refs/localsrc/k/head")   # the commit, in ANOTHER repo's cache
    assert subprocess.run(["git", "-C", str(cache), "cat-file", "-e", f"{main}^{{commit}}"]).returncode == 0
    assert gitops.ensure_commit_in_cache(_url(bare), cache, main) is True
    assert _refs(cache, gitops.CACHE_PIN_NAMESPACE) == []


@pytest.mark.parametrize("sha", ["--upload-pack=touch x", "abc", "A" * 40, "g" * 40, ""])
def test_helper_refuses_a_non_hex_pin_before_any_git_call(host, tmp_path, monkeypatch, sha):
    bare, _, _ = host
    cache = tmp_path / "cache" / "host.git"
    gitops.ensure_repo_cache(_url(bare), cache)
    calls = []
    monkeypatch.setattr(gitops, "git", lambda *a, **k: calls.append(a))
    monkeypatch.setattr(gitops, "_cache_git", lambda *a, **k: calls.append(a))
    with pytest.raises(SystemExit, match="not a full lowercase hex sha"):
        gitops.ensure_commit_in_cache(_url(bare), cache, sha)
    assert calls == []


def test_helper_leaves_another_repos_cache_untouched(host, tmp_path):
    bare, _, pr_head = host
    other = tmp_path / "other.git"
    subprocess.run(["git", "init", "-q", "--bare", str(other)], check=True)
    cache = tmp_path / "cache" / "host.git"
    gitops.ensure_repo_cache(str(other), cache)
    assert gitops.ensure_commit_in_cache(_url(bare), cache, pr_head) is False
    assert _refs(cache, gitops.CACHE_PIN_NAMESPACE) == []


def test_helper_runs_the_refresh_guards(host, tmp_path):
    bare, _, pr_head = host
    cache = tmp_path / "cache" / "host.git"
    gitops.ensure_repo_cache(_url(bare), cache)
    _git(cache, "config", "core.hooksPath", "/tmp/x")
    with pytest.raises(Exception, match="config key core.hookspath"):
        gitops.ensure_commit_in_cache(_url(bare), cache, pr_head)
    assert _refs(cache, gitops.CACHE_PIN_NAMESPACE) == []


def test_helper_reports_false_when_the_host_does_not_serve_the_sha(host, tmp_path):
    bare, _, _ = host
    cache = tmp_path / "cache" / "host.git"
    gitops.ensure_repo_cache(_url(bare), cache)
    assert gitops.ensure_commit_in_cache(_url(bare), cache, "0" * 40) is False


def test_member_checkout_fetches_a_pull_only_pin_before_moving(selected_workspace):  # noqa: F811
    """Through the real member-checkout path: a pin the host holds only under refs/pull opens at the pin."""
    ws, remote, commits, rows = selected_workspace
    pr_only = _commit_on_remote_pull_only(remote, rows[0][0]["pin"])
    _repin(ws, commits, rows, pr_only)
    grip_cli._native_store_checkout(ws, _git(ws, "rev-parse", "HEAD"))
    assert _git(ws / rows[0][0]["path"], "rev-parse", "HEAD") == pr_only
    cache = ws / ".grip" / "cache" / "repos" / "engine.git"
    assert _refs(cache, "refs/pull/") == []


def test_member_checkout_refuses_before_any_member_moves_when_a_pin_is_unserved(selected_workspace):  # noqa: F811
    """Two members; the SECOND pin is on no ref of the host. The refusal comes before the root or any member moves."""
    ws, remote, commits, rows = selected_workspace
    head_before = _git(ws, "rev-parse", "HEAD")
    members = [dict(rows[1][0]), dict(rows[1][1])]
    members[1]["pin"] = "1" * 40
    target = _workspace_commit(ws, members)
    _git(ws, "checkout", "-q", head_before)
    with pytest.raises(grip_cli.NativeStoreRefusal, match="nothing was moved"):
        grip_cli._native_store_checkout(ws, target)
    assert _git(ws, "rev-parse", "HEAD") == head_before
    assert not (ws / members[0]["path"] / ".git").exists()


# helpers for the member-checkout rows

def _commit_on_remote_pull_only(remote: Path, parent: str) -> str:
    tree = _git(remote, "rev-parse", f"{parent}^{{tree}}")
    sha = subprocess.run(["git", "-C", str(remote), "-c", "user.name=t", "-c", "user.email=t@example.invalid",
                          "commit-tree", tree, "-p", parent, "-m", "pr only"],
                         check=True, capture_output=True, text=True).stdout.strip()
    _git(remote, "update-ref", "refs/pull/7/head", sha)
    return sha


def _workspace_commit(ws: Path, members: list[dict]) -> str:
    grip_cli._write_native_members(ws, members)
    (ws / ".gitinclude").write_text("grip.toml\n" + "".join(m["path"] + "\n" for m in members))
    grip_cli._regenerate_workspace_gitignore(ws)
    _git(ws, "read-tree", "--empty")
    _git(ws, "add", "grip.toml", ".gitinclude")
    for member in members:
        _git(ws, "update-index", "--add", "--cacheinfo", f"160000,{member['pin']},{member['path']}")
    _git(ws, "commit", "-qm", "workspace")
    return _git(ws, "rev-parse", "HEAD")


def _repin(ws: Path, commits, rows, sha: str) -> None:
    members = [dict(rows[0][0])]
    members[0]["pin"] = sha
    members[0]["remote"] = _url(Path(members[0]["remote"]))
    _workspace_commit(ws, members)


# Narrow is the DEFAULT, so a forgotten argument fails toward the small cache. The two review callers must still ask
# for a full mirror (a fork PR head lives only under refs/pull); one row per caller.

def test_review_mirror_caller_open_gr_review_asks_for_a_full_mirror(tmp_path, monkeypatch):
    from gr2.python_cli import open_gr_review, project_review
    seen = []
    def fake(url, mirror, **kwargs):
        seen.append(kwargs)
        raise SystemExit("stop after the call")
    monkeypatch.setattr(open_gr_review.review.gitops, "ensure_repo_cache", fake)
    pin = project_review.ProjectReviewPin(key="member", repo="https://example.invalid/o/member.git", path="member",
                                          base="a" * 40, head="b" * 40)
    with pytest.raises(open_gr_review.OpenGrReviewError):
        open_gr_review.resolve_sources_from_pins([pin], cache_root=tmp_path / "cache")
    assert seen == [{"full_mirror": True}]


def test_review_mirror_caller_reader_clone_asks_for_a_full_mirror(tmp_path, monkeypatch):
    from gr2.python_cli import grip, review_ephemeral
    seen = []
    def fake(url, mirror, **kwargs):
        seen.append(kwargs)
        raise SystemExit("stop after the call")
    monkeypatch.setattr(review_ephemeral, "review_cache_root", lambda: tmp_path / "review-cache")
    monkeypatch.setattr(grip.gitops, "ensure_repo_cache", fake)
    assert grip._reader_clone("https://example.invalid/o/member.git", "a" * 40, "", tmp_path / "lane") is None
    assert seen == [{"full_mirror": True}]


@pytest.mark.parametrize("module_name", ["app", "grip_cli", "syncops", "spec_apply"])
def test_workspace_cache_callers_take_the_narrow_default(module_name):
    """Each workspace caller calls ensure_repo_cache without full_mirror, so it gets the narrow default."""
    import ast
    import importlib
    import inspect
    module = importlib.import_module(f"gr2.python_cli.{module_name}")
    calls = [node for node in ast.walk(ast.parse(inspect.getsource(module)))
             if isinstance(node, ast.Call) and getattr(node.func, "attr", getattr(node.func, "id", None)) == "ensure_repo_cache"]
    assert calls, f"{module_name} no longer calls ensure_repo_cache"
    assert all(kw.arg != "full_mirror" for call in calls for kw in call.keywords)
