"""A check sends each remote the records it holds already and the new one. Records the clone keeps besides stay in the
clone. A check whose push failed is run again to be sent.

Written by the author of the change (not by an independent reader).
"""
from __future__ import annotations

import subprocess
import sys

import pytest

from gr2.python_cli import check_records
from tests.test_remote_check_records import receipt, repositories  # noqa: F401  (fixture and helper)

NAME = "another-member"


def git(where, *args) -> bytes:
    return subprocess.run(["git", "-C", str(where), *args], check=True, capture_output=True).stdout


def holds(repo, name=NAME) -> bool:
    """Whether any object of the repository, reachable or not, says the name: trees, history and all."""
    ids = git(repo, "cat-file", "--batch-all-objects", "--batch-check=%(objectname) %(objecttype)").decode().splitlines()
    assert ids, "an empty repository proves nothing"
    return any(name.encode() in git(repo, "cat-file", kind, oid) for oid, kind in map(str.split, ids) if kind != "tree")


def set_row(head):
    return receipt(head, name="set", review="gr:" + "1" * 40, members=[{"key": NAME, "head": "2" * 40}])


def local_names(repo, head):
    blob = check_records._entries(repo, check_records._local_snapshot(repo))[head[:2] + "/" + head[2:]]
    return {r["name"] for r in check_records._records(git(repo, "cat-file", "blob", blob), head)}


@pytest.fixture
def two(repositories, tmp_path):  # noqa: F811
    repo, remote, head, _ = repositories
    other = tmp_path / "other.git"
    git(tmp_path, "clone", "-q", "--bare", remote, str(other))
    return repo, remote, str(other), head


def plain(repo, remote, head):
    return check_records.run_check(repo, remote, head, "plain", [sys.executable, "-c", "pass"])


def test_a_check_sends_its_own_record_when_the_clone_keeps_an_unsent_one(two):
    repo, remote, _, head = two
    hook = check_records.Path(remote) / "hooks" / "pre-receive"
    hook.parent.mkdir(exist_ok=True)
    hook.write_text("#!/bin/sh\nexit 1\n")
    hook.chmod(0o755)
    with pytest.raises(check_records.CheckRefused):
        check_records.publish_observation(repo, remote, set_row(head))
    hook.unlink()
    assert local_names(repo, head) == {"set"} and holds(repo)
    plain(repo, remote, head)
    assert holds(remote, "plain") and not holds(remote)
    assert local_names(repo, head) == {"set", "plain"}, "the clone still keeps both"
    plain(repo, remote, head)
    assert not holds(remote)


def test_each_remote_gets_the_record_made_for_it(two):
    repo, remote, other, head = two
    check_records.publish_observation(repo, other, set_row(head))
    assert holds(other)
    plain(repo, remote, head)
    assert holds(remote, "plain") and not holds(remote)
    assert local_names(repo, head) == {"set", "plain"}


def test_a_clone_going_to_and_fro_between_two_remotes_keeps_them_apart(two):
    repo, remote, other, head = two
    check_records.publish_observation(repo, other, set_row(head))
    for where in (remote, other, remote, other, remote):
        plain(repo, where, head)
        assert holds(where, "plain") and not holds(remote)
    assert holds(other) and local_names(repo, head) == {"set", "plain"}


def test_a_later_check_still_joins_what_its_remote_holds(two):
    repo, remote, _, head = two
    check_records.publish_observation(repo, remote, set_row(head))
    git(repo, "update-ref", "-d", check_records.CHECK_REF)
    plain(repo, remote, head)
    seen = check_records.read_remote_check(remote, {"path": repo, "key": "unit", "remote": remote}, head, ("set", "plain"))
    assert seen["status"] == "pass" and {r["name"] for r in seen["records"]} == {"set", "plain"}


def test_a_check_whose_push_failed_is_sent_when_it_is_run_again(two, monkeypatch):
    repo, remote, _, head = two
    original = check_records._git
    with monkeypatch.context() as down:
        down.setattr(check_records, "_git", lambda path, *args, **kw: (_ for _ in ()).throw(
            check_records.CheckRefused("rejected")) if args[0] == "push" else original(path, *args, **kw))
        with pytest.raises(check_records.CheckRefused, match="conflict_exhausted"):
            plain(repo, remote, head)
    out = plain(repo, remote, head)
    assert out["observation"]["seq"] == 2, "it counts on from the row the clone kept"
    assert holds(remote, "plain")


def test_two_runs_in_one_clone_that_both_send_are_both_on_the_remote(two, monkeypatch):
    repo, remote, _, head = two
    original, other = check_records._git, []

    def race(path, *args, **kwargs):
        if args[:2] == ("update-ref", check_records.CHECK_REF) and not other:
            other.append(True)
            check_records.publish_observation(repo, remote, receipt(head, name="other"))
        return original(path, *args, **kwargs)

    monkeypatch.setattr(check_records, "_git", race)
    check_records.publish_observation(repo, remote, receipt(head, name="ours"))
    assert other == [True] and local_names(repo, head) == {"other", "ours"}
    seen = check_records.read_remote_check(remote, {"path": repo, "key": "unit", "remote": remote}, head, ("other", "ours"))
    assert seen["status"] == "pass" and {r["name"] for r in seen["records"]} == {"other", "ours"}


def test_the_clones_ref_and_the_remotes_stay_one_commit_when_nothing_is_kept_back(two):
    repo, remote, _, head = two
    for _ in range(3):
        plain(repo, remote, head)
        ours, theirs = (git(r, "rev-parse", check_records.CHECK_REF) for r in (repo, remote))
        assert ours == theirs
