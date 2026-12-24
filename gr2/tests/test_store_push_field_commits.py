"""A store push looks at the member records a store holds as commits of their own.

A store may hold each member's record as a FIELD-COMMIT: a parent of the root's commit, with the layers in entry 7 and
the review records in entry 9, and no path for either in the root's tree. A push sends those commits with the root, so
they are judged by the rule of `test_store_push_layers_visibility.py` and `test_store_push_private_record.py`.

What must turn a row red:
  * the walk does not look at field-commits                     -> F1, F2, F3, F4, F6
  * entry 9 is not read as review records                       -> F6 (its member's own layer is not in play)
  * the walk stops at the newest root commit                    -> F4
  * a folder that only has such a name is taken for a record    -> F8
  * a member recorded public is refused all the same            -> F7
  * only the fetch address is judged                            -> F9
  * a record of one member speaks for another member's layer    -> F10
  * a layer whose record names no address is let through        -> F11
  * a git setting of the user's turns the look into an empty one -> F12
"""
from __future__ import annotations

from pathlib import Path

import pytest

from gr2.python_cli import grip_cli
from gr2.python_cli import member_field_tree as mft
from tests.test_store_git_native_smoke import configure_identity, git, gr2  # noqa: F401
from tests.test_store_full_mode_carrier import _advance
from tests.test_store_push_private_record import _private_record, _public
from tests.test_store_shadow_s1 import _store


def _as_field_commits(root: Path, *, layers: bool = True) -> list[str]:
    """Rewrite the root to one commit with no `.grip/fields` anywhere in its history: each member's record is a
    field-commit, the gitlink names it and the root commit carries it as a parent. Returns the field-commits."""
    links = []
    for name in ("alpha", "beta"):
        got = grip_cli._field_record(root, {"name": name, "path": name, "upstream": "origin/main"}, "HEAD")
        url = git(root / name, "remote", "get-url", "origin").stdout.strip()
        links.append((name, mft.commit(root, dict(
            kind=mft.KIND_REPO, pin=got["pin"], url=url, ref="main", covered_by="refs/heads/main",
            covered_test=mft.COVER_REACHABLE, records=got["records"], layers=got["layers"] if layers else []), "record")))
    git(root, "rm", "-r", "-q", "--cached", "--sparse", "--ignore-unmatch", ".grip/fields")
    for name, record in links:
        git(root, "update-index", "--add", "--cacheinfo", f"160000,{record},{name}")
    parents = [arg for _, record in links for arg in ("-p", record)]
    made = git(root, "commit-tree", git(root, "write-tree").stdout.strip(), "-p", mft.root_commit(root), *parents,
               "-m", "records as commits").stdout.strip()
    git(root, "update-ref", "HEAD", made)
    assert not git(root, "log", "--full-history", "--format=%H", "HEAD", "--", ".grip/fields").stdout.strip()
    return [record for _, record in links]


def _layered(tmp_path: Path) -> tuple[Path, Path]:
    root, origin = _store(tmp_path, "full")
    git(root, "remote", "remove", "origin")
    _advance(root, "alpha", push=False)
    gr2(root, "commit", "-m", "alpha only local")
    fields = _as_field_commits(root)
    assert "007.2r_layers" in git(root, "ls-tree", "--name-only", fields[0]).stdout   # the row has something to find
    return root, origin


def _refused(result, origin: Path) -> None:
    assert result.returncode == 2, f"{result.returncode}\n{result.stdout}\n{result.stderr}"
    assert "visibility_mismatch" in result.stderr, result.stderr
    assert git(origin, "for-each-ref").stdout == ""   # nothing arrived


def test_f0_control_a_host_local_push_carries_the_field_commits(tmp_path):
    root, origin = _layered(tmp_path)
    result = gr2(root, "push", "--to", str(origin), "--recurse", "none", check=False)
    assert result.returncode == 0, f"{result.stdout}\n{result.stderr}"
    assert "007.2r_layers" in git(origin, "log", "--all", "--name-only", "--format=").stdout


def test_f1_a_layer_in_a_field_commit_is_refused_for_a_public_target(tmp_path):
    root, origin = _layered(tmp_path)
    result = gr2(root, "push", "--to", _public(origin), check=False)
    _refused(result, origin)
    assert "layers" in result.stderr


def test_f2_recurse_none_does_not_open_the_door(tmp_path):
    root, origin = _layered(tmp_path)
    _refused(gr2(root, "push", "--to", _public(origin), "--recurse", "none", check=False), origin)


def test_f3_a_plain_git_push_is_refused_by_the_hook(tmp_path):
    root, origin = _layered(tmp_path)
    result = git(root, "push", _public(origin), "HEAD:refs/heads/main", check=False)
    assert result.returncode != 0 and "visibility_mismatch" in result.stderr, result.stderr
    assert git(origin, "for-each-ref").stdout == ""


def test_f4_a_layer_only_an_earlier_commit_needs_is_still_refused(tmp_path):
    root, origin = _layered(tmp_path)
    git(root / "alpha", "push", "-q", "origin", "main")   # the pin is on its upstream now
    tree = git(root, "rev-parse", "HEAD^{tree}").stdout.strip()
    git(root, "update-ref", "HEAD", git(root, "commit-tree", tree, "-p", "HEAD", "-m", "later").stdout.strip())
    _refused(gr2(root, "push", "--to", _public(origin), "--recurse", "none", check=False), origin)


def test_f5_a_declaration_for_this_address_lets_the_push_go(tmp_path):
    from gr2.python_cli import store_visibility

    root, origin = _layered(tmp_path)
    path = root / "grip.toml"
    path.write_text(path.read_text() + f'\n[store]\nvisibility = "private"\norigin = "{_public(origin)}"\n')
    git(root, "commit", "-q", "--no-verify", "-m", "declare", "--", "grip.toml")
    store_visibility.refuse_private_records(root, ["HEAD"], _public(origin), first_push=False)


def test_f6_a_review_record_in_a_field_commit_is_judged_like_any_other(tmp_path):
    root, origin = _private_record(tmp_path)
    fields = _as_field_commits(root, layers=False)
    assert "009.2r_records" in git(root, "ls-tree", "--name-only", fields[0]).stdout
    result = gr2(root, "push", "--to", _public(origin), "--recurse", "none", check=False)
    _refused(result, origin)
    assert "is private" in result.stderr


def test_f7_control_members_recorded_public_do_not_stop_the_push(tmp_path):
    from gr2.python_cli import store_visibility

    root, origin = _private_record(tmp_path, "public")
    _as_field_commits(root)
    store_visibility.refuse_private_records(root, ["HEAD"], _public(origin), first_push=False)


def test_f8_control_a_folder_of_the_users_own_with_such_a_name_is_not_a_record(tmp_path):
    from gr2.python_cli import store_visibility

    root, origin = _store(tmp_path, "full")
    for name in ("001.notes", "007.bond/plot", "009.x/y"):
        (root / name).parent.mkdir(parents=True, exist_ok=True)
        (root / name).write_text("mine\n")
        git(root, "add", "-f", "--sparse", name)
    git(root, "commit", "-q", "--no-verify", "-m", "my own files")
    store_visibility.refuse_private_records(root, ["HEAD"], _public(origin), first_push=False)


def test_f9_every_address_the_push_goes_to_is_judged(tmp_path):
    root, origin = _layered(tmp_path)
    git(root, "remote", "add", "origin", str(origin))
    git(root, "remote", "set-url", "--push", "origin", str(origin))
    git(root, "remote", "set-url", "--push", "--add", "origin", _public(origin))
    _refused(gr2(root, "push", "--recurse", "none", check=False), origin)


def _root_of(root: Path, *fields: str) -> None:
    parents = [arg for field in fields for arg in ("-p", field)]
    made = git(root, "commit-tree", git(root, "rev-parse", "HEAD^{tree}").stdout.strip(), "-p", mft.root_commit(root),
               *parents, "-m", "root").stdout.strip()
    git(root, "update-ref", "HEAD", made)


def test_f10_a_record_of_one_member_does_not_speak_for_the_layer_of_another(tmp_path):
    from gr2.python_cli import store_visibility

    root, origin = _private_record(tmp_path, "public")
    layer = [mft.BUNDLE_HEADERS[0] + b"x"]
    pin = git(root / "alpha", "rev-parse", "HEAD").stdout.strip()
    known = _as_field_commits(root)
    stranger = mft.commit(root, dict(kind=mft.KIND_REPO, pin=pin, url="https://example.invalid/team/gamma.git",
                                     layers=layer), "record")
    _root_of(root, *known)
    store_visibility.refuse_private_records(root, ["HEAD"], _public(origin), first_push=False)   # the control
    _root_of(root, *known, stranger)
    with pytest.raises(grip_cli.NativeStoreRefusal, match="layers"):
        store_visibility.refuse_private_records(root, ["HEAD"], _public(origin), first_push=False)


def test_f11_a_layer_whose_record_names_no_address_is_refused(tmp_path):
    from gr2.python_cli import store_visibility

    root, origin = _store(tmp_path, "full")
    pin = git(root / "alpha", "rev-parse", "HEAD").stdout.strip()
    _root_of(root, mft.commit(root, dict(kind=mft.KIND_REPO, pin=pin, layers=[mft.BUNDLE_HEADERS[0] + b"x"]), "record"))
    with pytest.raises(grip_cli.NativeStoreRefusal, match="layers"):
        store_visibility.refuse_private_records(root, ["HEAD"], _public(origin), first_push=False)


@pytest.mark.parametrize("setting", ["GIT_LITERAL_PATHSPECS", "GIT_NOGLOB_PATHSPECS"])
def test_f12_a_pathspec_setting_does_not_empty_the_look(tmp_path, monkeypatch, setting):
    root, origin = _layered(tmp_path)
    monkeypatch.setenv(setting, "1")
    _refused(gr2(root, "push", "--to", _public(origin), "--recurse", "none", check=False), origin)
