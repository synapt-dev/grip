"""`check set` runs on members that are all public or all private. Any other set is refused before the command runs and
before anything is sent."""
from __future__ import annotations

import ast
import json
import shlex
import sys
from pathlib import Path

import pytest
from typer.testing import CliRunner

from gr2.python_cli import check_records, declared_sets, set_check
from gr2.python_cli.app import app
from tests.test_declared_sets import SET, redeclare, store_commit, world  # noqa: F401  (fixture and helpers)
from tests.test_review_merge_gate import _git_identity, git, slice2  # noqa: F401  (fixtures)

runner = CliRunner()


def pin_again(s, tmp_path, visibility):
    """The same two members pinned once more, each with the visibility given (None: declared by nobody)."""
    rows = [{"key": k, "path": k, "remote": str(m["remote"]), "base": m["base"], "head": m["head"], "title": "again",
             "ref": "refs/heads/main", "source": str(m["repo"]), **({"visibility": visibility[k]} if visibility[k] else {})}
            for k, m in s["members"].items()]
    (tmp_path / "again.json").write_text(json.dumps(rows))
    before = set(git(s["author"], "for-each-ref", "--format=%(refname)", "refs/dev.synapt.grip").split())
    made = runner.invoke(app, ["review", "bind", "--rows-json", str(tmp_path / "again.json")])
    assert made.exit_code == 0, made.output
    new = set(git(s["author"], "for-each-ref", "--format=%(refname)", "refs/dev.synapt.grip").split()) - before
    assert len(new) == 1, new
    return new.pop().rsplit("/", 1)[1]


def remote_refs(s):
    return {k: git(m["remote"], "for-each-ref") for k, m in s["members"].items()}


def run(s, how, review, argv):
    if how == "pinned":
        return set_check.run_set_check(s["author"], review, "set", argv)
    return set_check.run_set_check_at_remote_heads(s["author"], review, "feat", argv)


@pytest.mark.parametrize("how", ["pinned", "at_remote_heads"])
@pytest.mark.parametrize("beta, said", [("private", "'beta' is private"), (None, "'beta' declares no visibility")])
def test_a_review_with_a_private_or_undeclared_member_beside_a_public_one_is_refused(slice2, tmp_path, how, beta, said):
    review = pin_again(slice2, tmp_path, {"alpha": "public", "beta": beta})
    before, ran = remote_refs(slice2), tmp_path / "ran"
    with pytest.raises(check_records.CheckRefused, match="visibility_mismatch") as refused:
        run(slice2, how, review, [sys.executable, "-c", f"open({str(ran)!r}, 'w')"])
    assert said in str(refused.value) and "nothing was sent" in str(refused.value)
    assert not ran.exists(), "the command does not run"
    assert remote_refs(slice2) == before, "no member remote is written to"


@pytest.mark.parametrize("how", ["pinned", "at_remote_heads"])
def test_a_private_member_listed_after_or_before_the_public_one_refuses_alike(slice2, tmp_path, how):
    # alpha is private here and comes first
    review = pin_again(slice2, tmp_path, {"alpha": "private", "beta": "public"})
    before = remote_refs(slice2)
    with pytest.raises(check_records.CheckRefused, match="'alpha' is private"):
        run(slice2, how, review, [sys.executable, "-c", "pass"])
    assert remote_refs(slice2) == before


@pytest.mark.parametrize("how", ["pinned", "at_remote_heads"])
def test_members_that_are_all_private_are_checked_and_recorded(slice2, tmp_path, how):
    review = pin_again(slice2, tmp_path, {"alpha": "private", "beta": "private"})
    before = remote_refs(slice2)
    assert run(slice2, how, review, [sys.executable, "-c", "pass"])["result"] == "pass"
    after = remote_refs(slice2)
    assert all(after[k] != before[k] for k in after), "a record reached each private remote"


def test_the_command_line_says_it_in_words_and_exits_not_0(slice2, tmp_path):
    review = pin_again(slice2, tmp_path, {"alpha": "public", "beta": "private"})
    r = runner.invoke(app, ["check", "set", f"gr:{review}", "--", sys.executable, "-c", "pass"])
    out = r.output + (r.stderr if r.stderr_bytes else "")
    assert r.exit_code != 0 and "visibility_mismatch" in out and "Traceback" not in out, out


# ── the check over a DECLARED set (--root-commit): the workspace file has no word for private, so the caller says it ──

NONE: dict = {}
MIXED = {**{name: "public" for name in (*SET, ".")}, SET[1]: "private"}
FIRST = {**MIXED, SET[1]: "public", SET[0]: "private"}
ONE_SILENT = {name: "public" for name in (*SET[1:], ".")}
ROOT_SILENT = {name: "public" for name in SET}
ROOT_PRIVATE = {**ROOT_SILENT, ".": "private"}


def _declared(w, visibility, argv, name="core", commit=None):
    return set_check.run_declared_set_check(w["author"], name, commit or w["root"], argv, visibility)


@pytest.mark.parametrize("visibility, said", [
    (NONE, "alpha"), (MIXED, f"'{SET[1]}' is private"), (FIRST, f"'{SET[0]}' is private"), (ONE_SILENT, SET[0]),
    (ROOT_SILENT, "the workspace is not declared"), (ROOT_PRIVATE, "the workspace is private"),
], ids=["nothing", "one_private", "first_private", "one_undeclared", "workspace_undeclared", "workspace_private"])
def test_a_declared_set_that_is_not_all_public_or_all_private_is_refused(world, tmp_path, visibility, said):
    before, ran = remote_refs(world), tmp_path / "ran"
    with pytest.raises(check_records.CheckRefused, match="^visibility_mismatch") as refused:
        _declared(world, visibility, [sys.executable, "-c", f"open({str(ran)!r}, 'w')"])
    assert said in str(refused.value) and "nothing was " in str(refused.value), refused.value
    assert not ran.exists(), "the command does not run"
    assert remote_refs(world) == before, "no member remote is written to"


@pytest.mark.parametrize("visibility", [None, {"alpha": "public"}, {"alpha": "public", ".": "private"}])
def test_a_set_of_one_public_member_needs_the_workspace_declared_public_too(world, visibility):
    redeclare(world["author"], "one", ["alpha"])
    commit, before = store_commit(world["author"], "a set of one"), remote_refs(world)
    with pytest.raises(check_records.CheckRefused, match="visibility_mismatch"):
        _declared(world, visibility, [sys.executable, "-c", "pass"], "one", commit)
    assert remote_refs(world) == before


@pytest.mark.parametrize("visibility", [{name: "private" for name in SET}, {name: "public" for name in (*SET, ".")}],
                         ids=["all_private", "all_public"])
def test_a_declared_set_that_is_all_of_a_kind_is_checked_and_recorded(world, visibility):
    before = remote_refs(world)
    assert _declared(world, visibility, [sys.executable, "-c", "pass"])["result"] == "pass"
    after = remote_refs(world)
    assert all(after[name] != before[name] for name in SET)


def test_a_name_that_is_no_member_of_the_set_is_refused(world):
    with pytest.raises(check_records.CheckRefused, match="visibility_unknown_member: solo"):
        _declared(world, {"solo": "public"}, [sys.executable, "-c", "pass"])


def test_visibility_beside_a_review_is_refused_with_the_place_to_say_it(slice2):
    r = runner.invoke(app, ["check", "set", str(slice2["author"]), slice2["review"], "--visibility", "alpha=private", "--",
                            sys.executable, "-c", "pass"])
    assert r.exit_code == 2 and "gr2 review pin --visibility" in r.output, r.output


def test_every_function_that_writes_a_set_record_reads_the_visibility_first():
    """A new form of `check set` that leaves it out fails here. `run_check` is the check of one member."""
    writers = {}
    for source in sorted(Path(set_check.__file__).parent.rglob("*.py")):
        for fn in ast.walk(ast.parse(source.read_text(encoding="utf-8"))):
            if not isinstance(fn, ast.FunctionDef):
                continue
            called = {getattr(c.func, "attr", getattr(c.func, "id", "")): c.lineno
                      for c in ast.walk(fn) if isinstance(c, ast.Call)}
            if "publish_observation" in called:
                writers[fn.name] = called.get("_refuse_private_names", 10**9) < called["publish_observation"]
    assert writers == {"run_check": False, "run_set_check": True, "run_declared_set_check": True,
                       "run_set_check_at_remote_heads": True}


def test_the_printed_check_step_quotes_the_names_it_holds():
    step = declared_sets._check_step(declared_sets.DeclaredSet("my set", ("a b", "web")))
    words = shlex.split(step)
    assert words[words.index("--set") + 1] == "my set", step
    assert [w.partition("=")[0] for w, before in zip(words[1:], words) if before == "--visibility"] == ["a b", "web", "."], step
