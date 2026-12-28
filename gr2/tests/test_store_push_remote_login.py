"""A store push that refuses a target names it without the login the address carries.

A remote may be written with a user and a password or token in it (`https://user:token@host/path`). The refusals of
`store push` (a private record, an undeclared layer, a member that names the root's origin by another string) print the
target and, as the way out, a `grip.toml` line to copy; each shows the address through `read_review._redact`, which
keeps the host and the path and puts `***` where the login was. An address with no login prints as it always did.

Each row names what must make it go red:
  * `_redact` is not called in the record refusal                  -> L1, L2, L4, L5
    (a `--to` with a login is turned away before any refusal prints it; L1 keeps that so)
  * `_redact` is not called in the layers refusal                  -> L3
  * the advice line prints the address whole                       -> L2, L3
  * the member/origin refusal prints either address whole          -> L7
  * `_redact` itself leaves the login in                           -> L1-L5, L7, L8
  * `_redact` echoes a login a raw `/` pushed out of the authority -> L9
"""
from __future__ import annotations

import subprocess
from pathlib import Path

import pytest

from gr2.python_cli import grip_cli
from gr2.python_cli.read_review import _redact
from tests.test_store_git_native_smoke import configure_identity, git, gr2  # noqa: F401
from tests.test_store_push_field_commits import _layered
from tests.test_store_push_private_record import _private_record, _public

SECRET = "not-a-real-secret"
LOGIN = f"someone:{SECRET}"


def _with_login(origin: Path) -> str:
    """The public address of `_public`, with a made-up login in it."""
    return f"file://{LOGIN}@localhost{origin}"


def _shown(origin: Path) -> str:
    return f"file://***@localhost{origin}"


def _clean(result) -> None:
    assert result.returncode == 2, f"{result.returncode}\n{result.stdout}\n{result.stderr}"
    assert "visibility_mismatch" in result.stderr, result.stderr
    for out in (result.stdout, result.stderr):
        assert SECRET not in out and "someone" not in out, out


def _repointed(root: Path, origin: Path, url: str) -> None:
    """After one host-local push, origin is set to `url`, so the next push prints the grip.toml advice line."""
    gr2(root, "push", "--to", str(origin))
    git(root, "remote", "set-url", "origin", url)
    git(root, "commit", "-q", "--allow-empty", "--no-verify", "-m", "touch")


def test_l1_a_first_push_to_an_address_with_a_login_is_turned_away_before_it_is_printed(tmp_path):
    root, origin = _private_record(tmp_path)
    result = gr2(root, "push", "--to", _with_login(origin), check=False)
    assert result.returncode == 4, f"{result.returncode}\n{result.stderr}"
    assert SECRET not in result.stdout + result.stderr, result.stderr


def test_l1_a_target_with_a_login_is_named_without_it(tmp_path):
    root, origin = _private_record(tmp_path)
    _repointed(root, origin, _with_login(origin))
    result = gr2(root, "push", "--recurse", "none", check=False)
    _clean(result)
    assert f"the target {_shown(origin)!r} matches no member" in result.stderr, result.stderr


def test_l2_the_advice_line_leaves_the_login_out_and_says_so(tmp_path):
    root, origin = _private_record(tmp_path)
    _repointed(root, origin, _with_login(origin))
    result = gr2(root, "push", "--recurse", "none", check=False)
    _clean(result)
    assert f'origin = "{_shown(origin)}" (its login left out as ***)' in result.stderr, result.stderr


def test_l3_the_layers_refusal_hides_the_login_in_both_places(tmp_path):
    root, origin = _layered(tmp_path)
    git(root, "remote", "add", "origin", _with_login(origin))
    again = gr2(root, "push", "--recurse", "none", check=False)
    _clean(again)
    assert f"the target {_shown(origin)!r} is not host-local" in again.stderr, again.stderr
    assert f'origin = "{_shown(origin)}" (its login left out' in again.stderr, again.stderr


def test_l4_a_login_only_in_the_pushurl_is_not_printed(tmp_path):
    root, origin = _private_record(tmp_path)
    _repointed(root, origin, _public(origin))
    git(root, "remote", "set-url", "--push", "origin", _with_login(origin))
    _clean(gr2(root, "push", "--recurse", "none", check=False))


def _objects(repo: Path) -> bytes:
    listed = git(repo, "cat-file", "--batch-all-objects", "--batch-check=%(objectname)").stdout
    return subprocess.run(["git", "-C", str(repo), "cat-file", "--batch"], input=listed.encode(),
                          capture_output=True, check=True).stdout


def test_l5_the_login_lands_in_no_file_and_no_object_but_the_remote_config(tmp_path):
    root, origin = _private_record(tmp_path)
    _repointed(root, origin, _with_login(origin))
    _clean(gr2(root, "push", "--recurse", "none", check=False))
    holders = [p for p in tmp_path.rglob("*") if p.is_file() and SECRET.encode() in p.read_bytes()]
    assert holders == [root / ".git" / "config"], holders
    for repo in (root, origin):
        assert SECRET.encode() not in _objects(repo)


def test_l6_an_address_without_a_login_prints_as_before(tmp_path):
    root, origin = _private_record(tmp_path)
    first = gr2(root, "push", "--to", _public(origin), check=False)
    assert f"the target {_public(origin)!r}" in first.stderr, first.stderr
    _repointed(root, origin, _public(origin))
    again = gr2(root, "push", "--recurse", "none", check=False)
    assert f'origin = "{_public(origin)}" (gr2 does not check the host' in again.stderr, again.stderr
    assert "left out" not in again.stderr and "***" not in again.stderr


def test_l7_a_member_that_names_the_roots_origin_another_way_is_named_without_either_login(tmp_path, monkeypatch):
    member = f"https://{LOGIN}@example.invalid/a.git"
    origin = f"https://{SECRET}@example.invalid/a"
    monkeypatch.setattr(grip_cli, "_store_git", lambda *a, **k: subprocess.CompletedProcess(a, 0, origin + "\n", ""))
    monkeypatch.setattr(grip_cli, "_native_members", lambda *a: [{"name": "alpha", "remote": member, "ref": "main"}])
    monkeypatch.setattr(grip_cli.keys, "may_be_same_repository", lambda *a: True)
    with pytest.raises(grip_cli.NativeStoreRefusal) as caught:
        grip_cli._same_repo_member_refs(tmp_path, "main")
    said = str(caught.value)
    assert SECRET not in said and "someone" not in said, said
    assert "'https://***@example.invalid/a.git' names the root's origin 'https://***@example.invalid/a'" in said, said


@pytest.mark.parametrize("url, shown", [
    ("https://someone@example.invalid/x", "https://***@example.invalid/x"),
    ("https://ghp_notarealtoken0000@example.invalid/x", "https://***@example.invalid/x"),
    ("https://some%40one:not%3Aa-real-secret@example.invalid/x", "https://***@example.invalid/x"),
    ("https://some@one:not:a-real-secret@example.invalid/x", "https://***@example.invalid/x"),
    ("https://example.invalid/x", "https://example.invalid/x"),
    ("git@example.invalid:x/y.git", "git@example.invalid:x/y.git"),
    ("/srv/x.git", "/srv/x.git"),
])
def test_l8_each_shape_of_login_is_hidden_and_an_address_without_one_is_kept(url, shown):
    assert _redact(url) == shown


@pytest.mark.parametrize("url", [
    "https://someone:not-a-real-secret/x@example.invalid",
    "https://[someone:not-a-real-secret@",
    "https://someone:not-a-real-secret@",
])
def test_l9_an_address_that_cannot_be_read_never_shows_the_login(url):
    assert SECRET not in _redact(url)


@pytest.mark.parametrize("url", ["", "://", "https://", "https://@", "@", ":@/"])
def test_l9_control_odd_input_raises_nothing(url):
    _redact(url)
