"""A review record carries its members' visibility, and a push of the root's history is a publication of that record.

A bound review lives in the root's own tree under `.grip/fields/<member>/records/<pin>/`, so ANY push of the root's
branch carries it. `store push` refuses a target that reads public when a record in the pushed history names a private
member (the target half of the rule `review publish` already applies), and the root's pre-push hook applies the same
rule to a plain `git push`. Rows are named by the plan: R1 refuse + no trace, R2 control, R3 host-local passes,
R9/R11 the hook, R10 `--recurse none`.

Each row names what must make it go red:
  * the check is not run in `store push`                         -> R1, R10
  * the check runs before the recorded origin is written back    -> R1 (remote list and config unchanged)
  * the hook does not judge the URL git hands it (argv[2])       -> R15 (R9 and R11 push by URL or through a
    one-url remote, where argv[1] names the same address, so they cannot tell the two apart)
  * an approval or checks tree is read as a review                -> R16
  * an empty answer from the record reader is read as "no private member" -> R17
"""
from __future__ import annotations

import os
import re
import subprocess
import sys
from pathlib import Path

import pytest

from tests.test_store_git_native_smoke import configure_identity, git, gr2
from tests.test_store_shadow_s1 import _refs, _store

OTHER = "https://example.invalid/team/other.git"


def _public(origin: Path) -> str:
    """An address that reads public (it names a host) yet is the bare repo, so a push to it can be observed."""
    return f"file://localhost{origin}"


def gr2_top(cwd: Path, *args: str, check: bool = True) -> subprocess.CompletedProcess[str]:
    """`gr2 <args>` (not `gr2 store <args>`), for `review pin`."""
    env = {**os.environ, "PYTHONPATH": str(Path(__file__).parents[1])}
    result = subprocess.run([sys.executable, "-m", "gr2.python_cli.app", *args], cwd=cwd, text=True,
                            capture_output=True, env=env)
    if check and result.returncode:
        raise AssertionError(f"gr2 {' '.join(args)} -> {result.returncode}\n{result.stdout}\n{result.stderr}")
    return result


def _private_record(tmp_path: Path, declare: str = "private") -> tuple[Path, Path]:
    """A full-mode store whose history carries a review record naming both members `declare` ("" = undeclared),
    committed but not pushed. Returns (root, empty bare root remote)."""
    root, origin = _store(tmp_path, "full")
    git(root, "remote", "remove", "origin")  # a first push names its own target with --to
    for name in ("alpha", "beta"):
        work = root / name
        git(work, "switch", "-q", "-c", "change")
        (work / "wip.txt").write_text(f"{name} secret-marker-ZQX\n")
        git(work, "add", "wip.txt")
        git(work, "commit", "-q", "-m", f"{name}: change")
    flags = [x for name in ("alpha", "beta") for x in ("--visibility", f"{name}={declare}")] if declare else []
    gr2_top(root, "review", "pin", str(root), *flags)
    gr2(root, "commit", "-m", "record")
    return root, origin


def _marker_blobs(bare: Path) -> int:
    n = 0
    for line in git(bare, "cat-file", "--batch-all-objects", "--batch-check").stdout.splitlines():
        oid, kind = line.split()[:2]
        if kind == "blob" and b"secret-marker-ZQX" in subprocess.run(["git", "-C", str(bare), "cat-file", "-p", oid],
                                                                capture_output=True, check=True).stdout:
            n += 1
    return n


def _snapshot(root: Path) -> tuple[str, str]:
    return git(root, "remote", "-v").stdout, git(root, "config", "--local", "--list").stdout


def test_r1_a_private_record_is_refused_for_a_public_target_and_leaves_no_trace(tmp_path):
    root, origin = _private_record(tmp_path)
    before = _snapshot(root)
    result = gr2(root, "push", "--to", _public(origin), check=False)
    assert result.returncode == 2, (result.returncode, result.stdout, result.stderr)
    assert "visibility_mismatch" in result.stderr, result.stderr
    assert _refs(origin) == {}, "nothing may reach the target"
    assert _marker_blobs(origin) == 0
    assert _snapshot(root) == before, "a refused first push leaves no recorded origin and no config change"


def test_r2_control_the_same_store_pushes_to_a_host_local_target(tmp_path):
    root, origin = _private_record(tmp_path)
    result = gr2(root, "push", "--to", str(origin), check=False)
    assert result.returncode == 0, (result.stdout, result.stderr)
    assert "refs/heads/main" in _refs(origin)
    assert _marker_blobs(origin) >= 1, "the control must actually carry the record, or R1's empty bare proves nothing"


def test_r10_recurse_none_does_not_open_the_door(tmp_path):
    root, origin = _private_record(tmp_path)
    result = gr2(root, "push", "--to", _public(origin), "--recurse", "none", check=False)
    assert result.returncode == 2, (result.returncode, result.stderr)
    assert "visibility_mismatch" in result.stderr
    assert _refs(origin) == {}


def test_r9_a_plain_git_push_is_refused_by_the_hook(tmp_path):
    root, origin = _private_record(tmp_path)
    result = git(root, "push", _public(origin), "main", check=False)
    assert result.returncode != 0
    assert "visibility_mismatch" in result.stderr, result.stderr  # our refusal, not a DNS failure


def test_r11_the_hook_judges_the_url_not_a_remote_name(tmp_path):
    root, origin = _private_record(tmp_path)
    # no remote of that name exists: git hands the hook the raw URL as argv[2] and a URL as argv[1] too
    assert re.search(r"^origin\b", git(root, "remote").stdout, re.M) is None
    result = git(root, "push", _public(origin), "HEAD:refs/heads/other", check=False)
    assert "visibility_mismatch" in result.stderr, result.stderr


def test_r4_a_hand_repoint_to_a_public_address_is_refused_even_after_a_local_push(tmp_path):
    root, origin = _private_record(tmp_path)
    assert gr2(root, "push", "--to", str(origin)).returncode == 0  # sent to a host-local target: allowed
    git(root, "remote", "set-url", "origin", _public(origin))  # the tracking refs now claim this address holds everything
    git(root, "commit", "-q", "--allow-empty", "--no-verify", "-m", "touch")
    result = gr2(root, "push", "--recurse", "none", check=False)
    assert result.returncode == 2 and "visibility_mismatch" in result.stderr, (result.returncode, result.stderr)


def test_r5_the_way_out_named_is_true_for_each_case(tmp_path):
    root, origin = _private_record(tmp_path)
    first = gr2(root, "push", "--to", _public(origin), check=False)
    assert "gr2 store push --to <path>" in first.stderr, first.stderr
    assert "[store] visibility" not in first.stderr
    gr2(root, "push", "--to", str(origin))
    git(root, "remote", "set-url", "origin", _public(origin))
    again = gr2(root, "push", "--recurse", "none", check=False)
    assert again.returncode == 2
    assert '[store] visibility = "private"' in again.stderr and "gr2 store push --to <path>" not in again.stderr, again.stderr


def test_r7_an_undeclared_two_member_record_still_pushes_to_a_public_target(tmp_path):
    # the undeclared half of the publish rule refuses a review at publish; a record already written cannot be
    # declared after the fact, so a store push applies the target half only and an undeclared member reads public
    root, origin = _private_record(tmp_path, declare="")
    result = gr2(root, "push", "--to", _public(origin), check=False)
    assert result.returncode == 0, (result.returncode, result.stderr)
    assert "refs/heads/main" in _refs(origin)


def _declare(root: Path, address: str) -> None:
    path = root / "grip.toml"
    path.write_text(path.read_text() + f'\n[store]\nvisibility = "private"\norigin = "{address}"\n')
    gr2(root, "commit", "-m", "declare the store private")


def test_a1_a_declaration_for_this_exact_address_lets_the_push_go(tmp_path):
    root, origin = _private_record(tmp_path)
    _declare(root, _public(origin))
    result = gr2(root, "push", "--to", _public(origin), check=False)
    assert result.returncode == 0, (result.returncode, result.stderr)
    assert "refs/heads/main" in _refs(origin)


def test_a1_a_declaration_names_one_address_and_a_clone_with_another_is_refused(tmp_path):
    root, origin = _private_record(tmp_path)
    _declare(root, OTHER)  # a line that travels with the store to a clone
    result = gr2(root, "push", "--to", _public(origin), check=False)
    assert result.returncode == 2 and "visibility_mismatch" in result.stderr, (result.returncode, result.stderr)
    assert _refs(origin) == {}


def test_r8_a_record_shaped_like_neither_approval_nor_checks_and_unreadable_is_refused(tmp_path):
    root, origin = _private_record(tmp_path, declare="")
    junk = subprocess.run(["git", "-C", str(root), "hash-object", "-w", "--stdin"], input="half written\n",
                          text=True, capture_output=True, check=True).stdout.strip()
    git(root, "update-index", "--add", "--cacheinfo", f"100644,{junk},.grip/fields/alpha/records/{'0' * 40}/0000009/x.txt")
    git(root, "commit", "-q", "--no-verify", "-m", "a half-written record")
    result = gr2(root, "push", "--to", _public(origin), "--recurse", "none", check=False)
    assert result.returncode == 2 and "visibility_unreadable_record" in result.stderr, (result.returncode, result.stderr)
    assert _refs(origin) == {}


def test_r3_the_hook_lets_a_plain_push_to_a_host_local_target_through(tmp_path):
    root, origin = _private_record(tmp_path)
    result = git(root, "push", str(origin), "main", check=False)
    assert result.returncode == 0, result.stderr
    assert "refs/heads/main" in _refs(origin)


def _add_legacy_record(root: Path, visibility: str, member: str = "alpha") -> None:
    """Commit, by hand, a record in the legacy shape (`.grip/schema` and `repos/<key>/<field>` blobs) beside the
    ones gr2 wrote, the way an older store carries it."""
    from gr2.python_cli import grip as grip_mod

    def blob(text: str) -> str:
        return subprocess.run(["git", "-C", str(root), "hash-object", "-w", "--stdin"], input=text, text=True,
                              capture_output=True, check=True).stdout.strip()
    base = f".grip/fields/{member}/records/{'1' * 40}/0000009"
    files = {".grip/schema": grip_mod._REVIEW_BIND_SCHEMA + "\n", f"repos/{member}/remote": "https://example.invalid/a.git",
             f"repos/{member}/path": member, f"repos/{member}/commit": "2" * 40, f"repos/{member}/base": "3" * 40,
             f"repos/{member}/visibility": visibility}
    for name, text in files.items():
        git(root, "update-index", "--add", "--cacheinfo", f"100644,{blob(text)},{base}/{name}")
    git(root, "commit", "-q", "--no-verify", "-m", "a legacy-shaped record")


def test_r12_a_legacy_record_naming_a_private_member_is_judged_like_any_other(tmp_path):
    root, origin = _private_record(tmp_path, declare="")  # alone this pushes (R7)
    _add_legacy_record(root, "private")
    result = gr2(root, "push", "--to", _public(origin), "--recurse", "none", check=False)
    assert result.returncode == 2 and "visibility_mismatch" in result.stderr, (result.returncode, result.stderr)
    assert "visibility_unreadable_record" not in result.stderr, "a legacy record is readable, not refused as unknown"
    assert _refs(origin) == {}


def test_r12_control_a_legacy_record_naming_only_public_members_does_not_stop_the_push(tmp_path):
    root, origin = _private_record(tmp_path, declare="")
    _add_legacy_record(root, "public")
    result = gr2(root, "push", "--to", _public(origin), "--recurse", "none", check=False)
    assert result.returncode == 0, (result.returncode, result.stderr)
    assert "refs/heads/main" in _refs(origin)


def test_r13_a_record_only_on_a_merged_away_side_branch_is_still_sent(tmp_path):
    """The merge below keeps the first parent's tree, so the pushed tip carries no record and default history
    simplification follows only the first parent; the side branch's commits are sent all the same."""
    root, origin = _store(tmp_path, "full")
    git(root, "remote", "remove", "origin")
    git(root, "switch", "-q", "-c", "side")
    for name in ("alpha", "beta"):
        work = root / name
        git(work, "switch", "-q", "-c", "change")
        (work / "wip.txt").write_text(f"{name} secret-marker-ZQX\n")
        git(work, "add", "wip.txt")
        git(work, "commit", "-q", "-m", f"{name}: change")
    gr2_top(root, "review", "pin", str(root), "--visibility", "alpha=private", "--visibility", "beta=private")
    gr2(root, "commit", "-m", "record on the side")
    git(root, "switch", "-q", "main")
    git(root, "commit", "-q", "--allow-empty", "--no-verify", "-m", "main moves")
    git(root, "merge", "-q", "--no-verify", "-s", "ours", "--no-edit", "side")
    assert "secret" not in git(root, "ls-tree", "-r", "--name-only", "HEAD").stdout
    assert ".grip/fields/alpha/records" not in git(root, "ls-tree", "-r", "--name-only", "HEAD").stdout
    result = gr2(root, "push", "--to", _public(origin), "--recurse", "none", check=False)
    assert result.returncode == 2 and "visibility_mismatch" in result.stderr, (result.returncode, result.stderr)
    assert _refs(origin) == {}


def test_r14_allow_rewind_does_not_walk_past_the_check(tmp_path):
    root, origin = _private_record(tmp_path)
    assert gr2(root, "push", "--to", str(origin)).returncode == 0
    work = root / "alpha"
    (work / "later.txt").write_text("later\n")  # on the branch alpha is already on, so the pin moves FORWARD
    git(work, "add", "later.txt")
    git(work, "commit", "-q", "-m", "later")
    gr2(root, "commit", "-m", "alpha moved")
    assert gr2(root, "push", "--recurse", "none").returncode == 0
    git(work, "reset", "-q", "--hard", "HEAD~1")  # alpha's pin now moves backwards against origin's record
    gr2(root, "commit", "-m", "alpha rewound", "--allow-rewind")
    git(root, "remote", "set-url", "origin", _public(origin))
    result = gr2(root, "push", "--recurse", "none", "--allow-rewind", "alpha", check=False)
    assert result.returncode == 2 and "visibility_mismatch" in result.stderr, (result.returncode, result.stderr)


def test_r15_a_remote_with_two_pushurls_is_judged_on_each_url_git_hands_the_hook(tmp_path):
    """git runs the pre-push hook once per push url and `git remote get-url --push` names only the first, so a hook
    that judged the remote's name, or that first url, would let the second url through. Host-local first, public second."""
    root, origin = _private_record(tmp_path)
    local = tmp_path / "local.git"
    git(tmp_path, "init", "-q", "--bare", str(local))
    git(root, "remote", "add", "both", str(local))
    git(root, "remote", "set-url", "--add", "--push", "both", str(local))
    git(root, "remote", "set-url", "--add", "--push", "both", _public(origin))
    result = git(root, "push", "both", "main", check=False)
    assert result.returncode != 0
    assert "visibility_mismatch" in result.stderr, result.stderr  # our refusal, not a DNS failure
    assert _marker_blobs(origin) == 0, "nothing may reach the public url"


def test_r16_an_approval_and_a_checks_tree_are_skipped_not_read_as_reviews(tmp_path):
    """The records directory also holds an approval link tree (only approval.json) and a checks tree (a fan-out
    directory). Neither is a review and neither names a member, so a store with one of each and no private member
    pushes to a public target; read as reviews they would be refused as unreadable."""
    root, origin = _private_record(tmp_path, declare="public")

    def blob(text: str) -> str:
        return subprocess.run(["git", "-C", str(root), "hash-object", "-w", "--stdin"], input=text, text=True,
                              capture_output=True, check=True).stdout.strip()
    base = ".grip/fields/alpha/records/" + "4" * 40
    approved, check = blob("approved\n"), blob("check\n")  # outside the f-strings: a backslash in an f-string expression is a SyntaxError before Python 3.12
    git(root, "update-index", "--add", "--cacheinfo", f"100644,{approved},{base}/0000011/approval.json")
    git(root, "update-index", "--add", "--cacheinfo", f"100644,{check},{base}/0000012/ab/cdef0123")
    git(root, "commit", "-q", "--no-verify", "-m", "an approval link and a checks tree")
    result = git(root, "push", _public(origin), "main", check=False)
    assert result.returncode == 0, (result.returncode, result.stderr)
    assert "refs/heads/main" in _refs(origin)


def test_r17_a_legacy_record_with_the_schema_and_no_members_is_refused_not_read_as_public(tmp_path):
    """A reader that finds nothing to read has not found "no private member": a legacy-shaped tree that carries the
    review schema and no `repos/` entry reads as an empty answer, and the empty answer is refused by name."""
    from gr2.python_cli import grip as grip_mod

    root, origin = _private_record(tmp_path, declare="")  # alone this pushes (R7)
    schema = subprocess.run(["git", "-C", str(root), "hash-object", "-w", "--stdin"],
                            input=grip_mod._REVIEW_BIND_SCHEMA + "\n", text=True, capture_output=True,
                            check=True).stdout.strip()
    git(root, "update-index", "--add", "--cacheinfo", f"100644,{schema},.grip/fields/alpha/records/{'5' * 40}/0000013/.grip/schema")
    git(root, "commit", "-q", "--no-verify", "-m", "a record with the schema and no members")
    result = gr2(root, "push", "--to", _public(origin), "--recurse", "none", check=False)
    assert result.returncode == 2 and "visibility_unreadable_record" in result.stderr, (result.returncode, result.stderr)
    assert _refs(origin) == {}
