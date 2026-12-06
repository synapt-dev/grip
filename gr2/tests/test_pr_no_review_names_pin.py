"""With no pinned review, each pr verb names itself and the route that works.

Measured at grip dev dd351c16: in a gr2 workspace with no pinned review, `pr create`, `pr status`, `pr checks`,
`pr view` and `pr merge` each refused "no pinned review to show; make one with `review pin` first": the verb was
`show` whatever was run, and a reader holding a PR opened outside gr2 (with gh, or a bare branch) was not told
that `pr merge` adopts such a PR once a review of its commits is pinned (ca757155). Each verb now names itself,
and the remedy says: pin a review of the commits the PR carries, then rerun; it is built where the refusal is
raised, so the --json path carries it too. Fake adapter, no host, as test_pr_review_subject.py does.
"""
from __future__ import annotations

import json

import pytest

from gr2.python_cli import app as app_mod
from gr2.python_cli import pr as pr_ops

from tests.test_pr_events import FakeAdapter
from tests.test_pr_review_subject import KEYS, URL, git, gr2

VERBS = ("create", "status", "checks", "view", "merge")


@pytest.fixture
def unreviewed(tmp_path, monkeypatch):
    """test_pr_review_subject's `reviewed` workspace, stopped before `review pin`: two members, each with a
    pushed feature branch one commit ahead of main, and NO pinned review."""
    isolated_config = tmp_path / "identity-gitconfig"
    isolated_config.write_text("[user]\n\tname = Fixture\n\temail = fixture@example.invalid\n")
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", str(isolated_config))
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    for name in ("HTTPS_PROXY", "HTTP_PROXY", "ALL_PROXY"):
        monkeypatch.setenv(name, "http://127.0.0.1:9")
    for var in ("GR2_ACTOR", "SYNAPT_AGENT_ID", "SYNAPT_AGENT_NAME"):
        monkeypatch.delenv(var, raising=False)
    author = tmp_path / "author"
    author.mkdir()
    heads = {}
    for k in KEYS:
        seed = tmp_path / (k + "-seed")
        seed.mkdir()
        git(tmp_path, "init", "--bare", "-b", "main", tmp_path / (k + ".git"))
        git(seed, "init", "-b", "main")
        (seed / "p.txt").write_text(k + "\n")
        git(seed, "add", "p.txt")
        git(seed, "commit", "-m", "base")
        git(seed, "push", tmp_path / (k + ".git"), "main")
        git(author, "clone", "--branch", "main", tmp_path / (k + ".git"), k)
        git(author / k, "remote", "set-url", "origin", URL[k])
    init = gr2(author, monkeypatch, "store", "init", author)
    assert init.exit_code == 0, init.output
    for k in KEYS:
        git(author, "config", "--local", f"url.file://{tmp_path / (k + '.git')}.insteadOf", URL[k])
        git(author / k, "switch", "-c", "feat/two-member")
        (author / k / "p.txt").write_text(k + " reviewed\n")
        git(author / k, "commit", "-am", "change")
        heads[k] = git(author / k, "rev-parse", "HEAD")
    adapter = FakeAdapter()
    monkeypatch.setattr(app_mod.platform_ops, "get_platform_adapter", lambda name: adapter)
    monkeypatch.setattr(app_mod, "_effective_remote", lambda ws, remote: remote)
    return dict(author=author, heads=heads, adapter=adapter, tmp=tmp_path,
                bare={k: tmp_path / (k + ".git") for k in KEYS})


@pytest.mark.parametrize("verb", VERBS)
def test_no_pinned_review_names_the_verb_and_the_pin_route(unreviewed, monkeypatch, verb):
    result = gr2(unreviewed["author"], monkeypatch, "pr", verb)
    out = result.output + str(result.exception or "")
    assert result.exit_code != 0, out
    assert f"no pinned review to {verb}" in out, out
    assert "no pinned review to show" not in out, out
    assert "review pin" in out and "rerun" in out, out


@pytest.mark.parametrize("verb", VERBS)
def test_no_pinned_review_json_carries_the_same_remedy(unreviewed, monkeypatch, verb):
    result = gr2(unreviewed["author"], monkeypatch, "pr", verb, "--json")
    out = result.output + str(result.exception or "")
    assert result.exit_code != 0, out
    assert f"no pinned review to {verb}" in out and "review pin" in out and "rerun" in out, out


def test_the_printed_route_ends_in_an_adopted_merge(unreviewed, monkeypatch):
    """Follow the remedy as printed: refused, pin, rerun; the rerun adopts the one open PR at each reviewed head."""
    author = unreviewed["author"]
    refused = gr2(author, monkeypatch, "pr", "merge")
    assert refused.exit_code != 0 and "review pin" in refused.output + str(refused.exception or "")
    for k in KEYS:  # the PR's branch is on the host, as when it was opened with gh
        git(author / k, "push", unreviewed["bare"][k], "feat/two-member")
    pinned = gr2(author, monkeypatch, "review", "pin")
    assert pinned.exit_code == 0, pinned.output
    repos = {k: f"o/{k}" for k in KEYS}
    numbers = {repos[k]: 40 + i for i, k in enumerate(KEYS)}
    heads = {repos[k]: unreviewed["heads"][k] for k in KEYS}
    unreviewed["adapter"].pr_for_head = (
        lambda repo, sha: [{"number": numbers[repo], "state": "open", "head": sha}] if heads.get(repo) == sha else [])
    seen = {}
    monkeypatch.setattr(pr_ops, "merge_pr_group",
                        lambda **kw: seen.update(kw) or {"pr_group_id": kw["pr_group_id"], "completed": []})
    merged = gr2(author, monkeypatch, "pr", "merge", "--json")
    assert merged.exit_code == 0, merged.output
    assert seen["expected_heads"] == heads
    assert unreviewed["adapter"].created == []


def test_outside_a_gr2_workspace_the_refusal_code_is_unchanged(tmp_path, monkeypatch):
    bare_dir = tmp_path / "not-a-workspace"
    bare_dir.mkdir()
    result = gr2(tmp_path, monkeypatch, "pr", "merge", bare_dir)
    out = result.output + str(result.exception or "")
    assert result.exit_code == 2 and "not_initialized" in out, out


def test_review_show_keeps_its_own_verb(unreviewed, monkeypatch):
    result = gr2(unreviewed["author"], monkeypatch, "review", "show")
    out = result.output + str(result.exception or "")
    assert result.exit_code != 0 and "no pinned review to show" in out, out
