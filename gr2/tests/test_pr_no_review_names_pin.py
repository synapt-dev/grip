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
import re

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


READ_VERBS = ("status", "checks", "view")


def _refusal(unreviewed, monkeypatch, verb, *extra):
    result = gr2(unreviewed["author"], monkeypatch, "pr", verb, *extra)
    out = result.output + str(result.exception or "")
    assert result.exit_code != 0, out
    # The refusal renders in a rich panel that wraps lines, draws a border and, where the terminal allows it
    # (CI does), colours words; compare on the words alone.
    out = re.sub("\x1b\\[[0-9;]*m", "", out)
    return " ".join(re.sub("[\u2502\u256d\u256e\u256f\u2570\u2500]", " ", out).split())


@pytest.mark.parametrize("verb", VERBS)
@pytest.mark.parametrize("extra", [(), ("--json",)], ids=["text", "json"])
def test_no_pinned_review_names_the_verb_and_the_route_for_it(unreviewed, monkeypatch, verb, extra):
    out = _refusal(unreviewed, monkeypatch, verb, *extra)
    assert f"no pinned review to {verb}" in out and "no pinned review to show" not in out, out
    assert "review pin" in out, out
    # Only merge adopts a PR opened outside gr2, so only merge is told to pin and rerun.
    assert ("rerun" in out) == (verb == "merge"), out
    assert ("gr2 pr view --pr <N> --repo <OWNER/REPO>" in out) == (verb in READ_VERBS), out


@pytest.mark.parametrize("verb", VERBS)
def test_a_printed_rerun_works_when_followed(unreviewed, monkeypatch, verb):
    """Follow whatever rerun the refusal prints, through the real verb, after the pin it asks for: the rerun must
    not end in "no PR group" and must not open a PR. A verb that prints no rerun has nothing to follow here."""
    out = _refusal(unreviewed, monkeypatch, verb)
    printed = [v for v in VERBS if f"rerun `gr2 pr {v}`" in out]
    if not printed:
        return
    author = unreviewed["author"]
    for k in KEYS:  # the PR's branch is on the host, as when it was opened with gh
        git(author / k, "push", unreviewed["bare"][k], "feat/two-member")
    assert gr2(author, monkeypatch, "review", "pin").exit_code == 0
    repos = {k: f"o/{k}" for k in KEYS}
    numbers = {repos[k]: 40 + i for i, k in enumerate(KEYS)}
    heads = {repos[k]: unreviewed["heads"][k] for k in KEYS}
    unreviewed["adapter"].pr_for_head = (
        lambda repo, sha: [{"number": numbers[repo], "state": "open", "head": sha}] if heads.get(repo) == sha else [])
    monkeypatch.setattr(pr_ops, "merge_pr_group",
                        lambda **kw: {"pr_group_id": kw["pr_group_id"], "completed": []})
    rerun = gr2(author, monkeypatch, "pr", *printed)
    rerun_out = rerun.output + str(rerun.exception or "")
    assert "no PR group" not in rerun_out, rerun_out
    assert unreviewed["adapter"].created == [], rerun_out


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
