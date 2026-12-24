"""A set of pull requests opens only when it is all public or all private."""
from __future__ import annotations

import json
from pathlib import Path

import pytest

from gr2.python_cli import pr as pr_ops
from tests.test_platform_adapter_plugins import _create_cli, plugin  # noqa: F401  (fixture)
from tests.test_pr_events import FakeAdapter
from tests.test_pr_group_closed_pr import _state
from tests.test_pr_review_subject import KEYS, git, gr2, reviewed  # noqa: F401  (fixture)


def _open(tmp_path, repos, visibility):
    adapter = FakeAdapter()
    kwargs = {} if visibility is None else {"visibility": visibility}
    try:
        return adapter, pr_ops.create_pr_group(
            workspace_root=tmp_path, owner_unit="u", lane_name="l", title="t", base_branch="main", head_branch="h",
            repos=repos, adapter=adapter, actor="agent:u", body="b", **kwargs), ""
    except pr_ops.PRSetVisibilityError as exc:
        return adapter, None, str(exc)


@pytest.mark.parametrize("visibility, said", [
    ({"o/a": "public", "o/b": "private"}, "o/b is private"), ({"o/a": "private", "o/b": "public"}, "o/a is private"),
    ({"o/a": "public"}, "o/b declares no visibility"), ({"o/a": "private"}, "o/b declares no visibility"),
    (None, "o/a, o/b declares no visibility"),
], ids=["private_last", "private_first", "undeclared_beside_public", "undeclared_beside_private", "nothing"])
def test_a_set_that_is_not_of_one_kind_reaches_the_platform_with_no_call(tmp_path, visibility, said):
    adapter, group, refusal = _open(tmp_path, ["o/a", "o/b"], visibility)
    assert group is None and refusal.startswith("visibility_mismatch: ") and said in refusal, refusal
    assert adapter.created == [] and not hasattr(adapter, "edited"), "nothing is opened and nothing is edited"
    assert not (tmp_path / ".grip" / "pr_groups").exists(), "no group is recorded"


@pytest.mark.parametrize("kind", ["public", "private"])
def test_a_set_of_one_kind_opens_and_links_as_before(tmp_path, kind):
    adapter, group, refusal = _open(tmp_path, ["o/a", "o/b"], {"o/a": kind, "o/b": kind})
    assert refusal == "" and [r.repo for r in adapter.created] == ["o/a", "o/b"]
    assert group["sibling_edits"] == {"o/a": "linked", "o/b": "linked"}


def test_one_repo_alone_needs_no_declaration(tmp_path):
    adapter, group, refusal = _open(tmp_path, ["o/a"], None)
    assert refusal == "" and len(adapter.created) == 1 and group["prs"][0]["repo"] == "o/a"


@pytest.mark.parametrize("beta, said", [("private", "mismatch: beta is private"), (None, "mismatch: beta declares no visibility")])
def test_the_review_form_reads_what_the_review_declares(reviewed, monkeypatch, beta, said):
    pinned = gr2(reviewed["author"], monkeypatch, "review", "bind", "--rows-json", _rows(reviewed, beta))
    assert pinned.exit_code == 0, pinned.output
    target = next(w for w in pinned.output.split() if w.startswith("gr:"))
    result = gr2(reviewed["author"], monkeypatch, "pr", "create", "--review", target, "--json")
    out = result.output + str(result.exception)
    assert result.exit_code != 0 and said in out and ("--repo-path" in out) is (beta == "private"), out
    assert reviewed["adapter"].created == [] and not hasattr(reviewed["adapter"], "edited")


def test_a_refused_set_keeps_the_record_of_the_closed_pull_requests(reviewed, monkeypatch):
    """The record of a review's closed pull requests is replaced by the new group, and only then."""
    author, adapter = reviewed["author"], reviewed["adapter"]
    assert gr2(author, monkeypatch, "pr", "create", "--json").exit_code == 0
    record = next((author / ".grip" / "pr_groups").glob("*.json"))
    for made in json.loads(record.read_text())["prs"]:
        _state(adapter, made["repo"], made["pr_number"], "CLOSED")
    pinned = gr2(author, monkeypatch, "review", "bind", "--rows-json", _rows(reviewed, "private"))
    target = next(w for w in pinned.output.split() if w.startswith("gr:"))
    record.write_text(json.dumps({**json.loads(record.read_text()), "review_target": target}))
    kept, opened = record.read_bytes(), len(adapter.created)
    assert [path for path, _ in pr_ops.review_pr_groups(author, target)] == [record], "it is this review's record"
    result = gr2(author, monkeypatch, "pr", "create", "--review", target, "--json")
    assert result.exit_code != 0 and "mismatch: beta is private" in result.output + str(result.exception), result.output
    assert record.read_bytes() == kept and len(adapter.created) == opened


def _rows(reviewed, beta):
    rows = [
        {"key": k, "path": k, "remote": f"https://github.com/o/{k}.git", "ref": "refs/heads/main", "title": "again",
         "head": reviewed["heads"][k], "base": _base(reviewed, k), "source": str(reviewed["author"] / k),
         **({"visibility": v} if (v := {"alpha": "public", "beta": beta}[k]) else {})} for k in KEYS]
    (reviewed["tmp"] / "rows.json").write_text(json.dumps(rows))
    return str(reviewed["tmp"] / "rows.json")


def _base(reviewed, k):
    return git(reviewed["bare"][k], "rev-parse", "main")


def test_visibility_beside_a_review_is_refused(reviewed, monkeypatch):
    result = gr2(reviewed["author"], monkeypatch, "pr", "create", "--visibility", "alpha=public")
    assert result.exit_code == 2 and "gr2 review pin --visibility" in result.output
    assert reviewed["adapter"].created == []


def _lane_of_two(plugin):
    workspace, _, env, _ = plugin
    (workspace / ".grip/workspace_spec.toml").write_text(
        "".join(f'[[repos]]\nname="{n}"\nurl="https://example.invalid/{n}/_git/{n}"\n' for n in ("sample", "other")))
    (workspace / ".grip/state/lanes/default/proof/lane.toml").write_text(
        'repos=["sample","other"]\nlane_kind="materialized"\n[branch_map]\nsample="feature/proof"\nother="feature/proof"\n')
    return Path(env["FIXTURE_EVENTS"])


@pytest.mark.parametrize("flags, said", [
    ((), "sample, other declares no visibility"),
    (("--visibility", "sample=public", "--visibility", "other=private"), "other is private"),
    (("--visibility", "ghost=public"), "ghost"),
], ids=["nothing", "one_private", "no_such_repo"])
def test_the_lane_form_asks_and_calls_no_platform(plugin, flags, said):
    events = _lane_of_two(plugin)
    result = _create_cli(plugin, "--json", *flags)
    assert result.returncode != 0 and said in result.stderr + result.stdout, (result.stdout, result.stderr)
    assert "Traceback" not in result.stderr
    assert "--repo-path" not in result.stderr, "that one takes no lane folder"
    assert (f"gr2 lane push {plugin[0]} default proof" in result.stderr) is ("is private" in said)
    assert not events.exists() or events.read_text() == "", "the platform got no call"


def test_the_lane_form_opens_a_set_declared_public(plugin):
    events = _lane_of_two(plugin)
    result = _create_cli(plugin, "--json", "--visibility", "sample=public", "--visibility", "other=public")
    assert result.returncode == 0, result.stderr
    assert [json.loads(line)["kind"] for line in events.read_text().splitlines()] == ["create", "create", "edit", "edit"]


def test_a_refusal_prints_the_name_that_the_flag_takes(plugin):
    """On GitHub a repo is opened as owner/name; --visibility takes the lane's own name for it, so that one is printed."""
    _lane_of_two(plugin)
    (plugin[0] / ".grip/workspace_spec.toml").write_text(
        "".join(f'[[repos]]\nname="{n}"\nurl="https://github.com/o/{n}.git"\n' for n in ("sample", "other")))
    refused = _create_cli(plugin, "--json")
    said = (refused.stderr + refused.stdout).split("visibility_mismatch: ", 1)[1].split(" declares no visibility", 1)[0]
    assert refused.returncode != 0 and said == "sample, other"
    typed = [part for name in said.split(", ") for part in ("--visibility", f"{name}=public")]
    opened = _create_cli(plugin, "--json", *typed)
    assert opened.returncode == 0 and [pr["repo"] for pr in json.loads(opened.stdout)["prs"]] == ["o/sample", "o/other"]
