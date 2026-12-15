"""The workspace root as ``--root/-C`` on every verb that took it as a leading positional, and, for the
verbs with a FIXED number of positionals, as a word that may be left out.

Four command classes (`gr2/python_cli/root_option.py`):
  * `RootOptionalCommand` (22 verbs): `--root/-C`, and one fewer positional than the verb requires means
    the root is the missing one: it is put in front from `--root/-C` or the nearest workspace above cwd.
  * `RootOptionCommand` (7 verbs, each with an OPTIONAL TRAILING positional): `--root/-C` only. One fewer
    word has two readings there (`pr status unit lane` is "root omitted" and "root = unit"), so the bare
    form is never inferred, and an error that came from reading the first word as the root names `-C`.
  * `ReviewTargetCommand` (4 verbs): readers may omit root and target. Transport verbs may omit only the root. Explicit gr: targets and bare
    hashes retain their target role before directory classification. Selection is checked by the reader.
  * `ReviewOpenCommand` (open): inferred reconstruction context plus unchanged explicit PR-head grammar.

Rows parse each verb's real command (`make_context`) without running it, so they cover every verb in
both lists; a few drive the real CLI. Each row names what must make it go red:
  * the count is off by one                       -> the bare rows
  * `--root/-C` is not inserted                   -> the `-C` rows
  * a root given twice is accepted                -> the twice rows
  * a bare call outside any workspace is accepted -> the outside row
  * the 8 start inferring                         -> the not-inferred rows
  * the `-C` hint is dropped from an error        -> the hint rows
  * a verb loses its class                        -> the partition row
  * the root stays required in the usage line     -> the usage row
"""
from __future__ import annotations

from pathlib import Path
import os
import json
import typing

import pytest
import typer
from gr2.python_cli import root_option
from gr2.python_cli.app import app
from typer.testing import CliRunner

RESOLVED = ["lane/create", "lane/current", "lane/enter", "lane/exit", "lane/push", "lane/remove", "lane/resolve", "lane/show"]  # ContextCommand: fixed arity, and the unit may be left out too
FIXED_ARITY = [  # RootOptionalCommand: the 18, and ContextCommand: the 7 above
    "repo/hook-run", "repo/projection-run",
    "lane/create", "lane/enter", "lane/resolve", "lane/exit", "lane/current", "lane/show", "lane/bind",
    "lane/list", "lane/remove", "lane/push",
    "lane/lease/acquire", "lane/lease/release", "lane/lease/show",
    "review/check", "review/requirements", "review/checkout-pr", "review/create-project", "review/open-project",
    "review/exit-gr", "review/open-gr", "review/list", "review/lanes",
    "hooks/run", "config/restore",
]
OPTIONAL_TRAILING = [  # RootOptionCommand: the two execution verbs
    "exec/status", "exec/run",
]
REVIEW_READER_SUBJECTS = ["pr/checks", "pr/view"]  # reconstruction-aware readers
REVIEW_SUBJECTS = ["pr/create", "pr/status", "pr/merge", *REVIEW_READER_SUBJECTS]
REVIEW_TARGETS = ["review/show", "review/verify"]
REVIEW_HEADS = ["review/approve", "review/blockers", "review/merge", "review/merged", "review/stamp", "review/stamps", "review/update"]
REVIEW_HEAD_TRAILING = ["check/set"]  # a review head that ends in the user's own command; the words after `--` are not positionals  # stamp is approve's new name; both stay
REVIEW_TRANSPORTS = ["review/publish", "review/receive"]
REVIEW_OPENS = ["review/open"]
ALL_ROOT_VERBS = [*FIXED_ARITY, *OPTIONAL_TRAILING, *REVIEW_SUBJECTS, *REVIEW_TARGETS, *REVIEW_HEADS, *REVIEW_TRANSPORTS, *REVIEW_OPENS]
# REVIEW_HEAD_TRAILING stays OUT of ALL_ROOT_VERBS on purpose: the generic rows below give every verb its words with no `--`
# and read a second word beside -C as a second root, which models arguments, not a user's own command. Its forms are
# pinned in tests/test_set_check.py (the -C form, the positional form, and the refusal of a missing review).
UsageError = root_option._usage_error()
runner = CliRunner()


def _tree() -> dict[str, object]:
    leaves: dict[str, object] = {}

    def walk(command, path):
        if hasattr(command, "commands"):
            for name, sub in command.commands.items():
                walk(sub, [*path, name])
        else:
            leaves["/".join(path)] = command

    walk(typer.main.get_command(app), [])
    return leaves


LEAVES = _tree()


def _arguments(command):
    return [p for p in command.params if p.param_type_name == "argument"]


def _kind(param) -> str:
    """The parameter's value kind, "Int", "Path" or the type's own name, on either typer.

    typer up to 0.27 hands click parameters whose `.type` is a click ParamType (IntParamType, Path).
    typer 0.29 hands its own TyperArgument/TyperOption with no `.type`; the declared type is on
    `type_descriptor` (`.annotation` with Optional unwrapped, `.is_path`). Each branch reads only its
    own typer's attribute, and a parameter carrying neither raises, so no row passes on a default."""
    if hasattr(param, "type"):
        name = type(param.type).__name__
        return "Int" if "Int" in name else "Path" if "Path" in name else name
    descriptor = param.type_descriptor
    annotation = descriptor.annotation
    if descriptor.is_list:  # a repeated option or variadic argument: its element type, as click's .type gives
        args = typing.get_args(annotation)
        annotation = args[0] if args else str
    if descriptor.is_path or (isinstance(annotation, type) and issubclass(annotation, Path)):
        return "Path"
    return "Int" if annotation is int else getattr(annotation, "__name__", str(annotation))


def _words(command, tmp_path: Path, *, with_optional: bool) -> list[str]:
    """Plausible words for every positional AFTER the root: required ones, plus the optional ones."""
    words = []
    for index, param in enumerate(_arguments(command)[1:]):
        if not param.required and not with_optional:
            continue
        kind = _kind(param)
        if "Int" in kind:
            words.append("7")
        elif "Path" in kind:
            words.append(str(tmp_path))
        else:
            words.append(f"w{index}")
    return words


def _options(command, tmp_path: Path) -> list[str]:
    """The REQUIRED options of a verb (some need `--actor`, `--repos`, `--lane-dir`), so that a parse is
    only ever refused for the root."""
    out: list[str] = []
    for param in command.params:
        if param.param_type_name == "option" and param.required and param.name != "root":
            out += [param.opts[0], str(tmp_path) if _kind(param) == "Path" else "x"]
    return out


def test_kind_reads_the_element_of_a_list_of_paths():
    """`change --repo-path` is a list of paths. Older typer gives click's element type (a Path) on `.type`;
    typer 0.29 gives `List[Path]` on `type_descriptor` with `is_path` false. Both must read as a Path, or a
    required list-of-paths option gets "x" instead of a directory."""
    param = next(p for p in LEAVES["change"].params if p.name == "repo_path")
    assert _kind(param) == "Path"


def _parse(verb: str, args: list[str], tmp_path: Path | None = None) -> dict:
    extra = _options(LEAVES[verb], tmp_path) if tmp_path is not None else []
    return LEAVES[verb].make_context(verb.split("/")[-1], [*extra, *args]).params


def _root(params: dict) -> Path:
    """The parsed root as a resolved Path (click hands some verbs a string; typer converts it later)."""
    return Path(params["workspace_root"]).resolve()


@pytest.fixture
def ws(tmp_path: Path) -> Path:
    root = tmp_path / "ws"
    (root / ".grip").mkdir(parents=True)
    (root / ".grip" / "workspace_spec.toml").write_text('schema_version = 1\nworkspace_name = "ws"\n')
    (root / "sub" / "deeper").mkdir(parents=True)
    return root


@pytest.fixture
def at(monkeypatch):
    return monkeypatch.chdir


def test_the_partition_accounts_for_every_leading_root_command() -> None:
    """Every verb whose first positional is the workspace root is in exactly one list, by class. A NEW verb
    with a leading root fails here until it is placed in one of them, on purpose."""
    leading = sorted(
        name for name, c in LEAVES.items()
        if _arguments(c) and _arguments(c)[0].name == "workspace_root"
        and name.split("/")[0] not in {"workspace", "spec", "sync", "store", "grip", "plan", "apply", "repo/status"}
        and type(c).__name__ in {"RootOptionalCommand", "RootOptionCommand", "TyperCommand", "ContextCommand", "ReviewTargetCommand", "ReviewHeadCommand", "ReviewHeadTrailingCommand", "ReviewOpenCommand", "ReviewSubjectCommand", "ReviewReaderSubjectCommand"}
        and (_arguments(c)[0].required or type(c).__name__ in {"RootOptionalCommand", "ContextCommand", "ReviewTargetCommand", "ReviewHeadCommand", "ReviewHeadTrailingCommand", "ReviewOpenCommand", "ReviewSubjectCommand", "ReviewReaderSubjectCommand"})
    )
    by_class = {
        "RootOptionalCommand": sorted(
            n for n, c in LEAVES.items() if type(c).__name__ in {"RootOptionalCommand", "ContextCommand"}
        ),
        "RootOptionCommand": sorted(n for n, c in LEAVES.items() if type(c).__name__ == "RootOptionCommand"),
    }
    assert by_class["RootOptionalCommand"] == sorted(FIXED_ARITY)
    assert sorted(n for n, c in LEAVES.items() if type(c).__name__ == "ContextCommand") == sorted(RESOLVED)
    assert by_class["RootOptionCommand"] == sorted(OPTIONAL_TRAILING)
    assert sorted(n for n, c in LEAVES.items() if type(c).__name__ == "ReviewTargetCommand") == sorted([*REVIEW_TARGETS, *REVIEW_TRANSPORTS])
    assert sorted(n for n, c in LEAVES.items() if type(c).__name__ == "ReviewHeadCommand") == sorted(REVIEW_HEADS)
    assert sorted(n for n, c in LEAVES.items() if type(c).__name__ == "ReviewHeadTrailingCommand") == sorted(REVIEW_HEAD_TRAILING)
    assert sorted(n for n, c in LEAVES.items() if type(c).__name__ == "ReviewOpenCommand") == sorted(REVIEW_OPENS)
    assert sorted(n for n, c in LEAVES.items() if type(c).__name__ == "ReviewSubjectCommand") == sorted(set(REVIEW_SUBJECTS) - set(REVIEW_READER_SUBJECTS))
    assert sorted(n for n, c in LEAVES.items() if type(c).__name__ == "ReviewReaderSubjectCommand") == sorted(REVIEW_READER_SUBJECTS)
    assert [n for n in leading if n not in [*ALL_ROOT_VERBS, *REVIEW_HEAD_TRAILING]] == [], (
        "a verb takes the workspace root as a required leading positional and is in neither class"
    )


def test_fixed_arity_and_explicit_root_groups_retain_their_positional_contract() -> None:
    """Why execution verbs are not inferred: each has an optional positional after the required ones, so one fewer
    word has two readings. The fixed-arity group has none, so counting is exact for it."""
    for verb in FIXED_ARITY:
        assert all(p.required or p is _arguments(LEAVES[verb])[0] for p in _arguments(LEAVES[verb])), verb
    for verb in OPTIONAL_TRAILING:
        assert any(not p.required for p in _arguments(LEAVES[verb])), verb


@pytest.mark.parametrize("verb", FIXED_ARITY)
def test_a_bare_call_takes_the_workspace_above_the_current_directory(verb, ws, at, tmp_path) -> None:
    at(ws / "sub" / "deeper")
    words = _words(LEAVES[verb], tmp_path, with_optional=False)
    explicit = _parse(verb, [str(ws), *words], tmp_path)
    bare = _parse(verb, words, tmp_path)
    assert _root(bare) == ws.resolve() == _root(explicit)
    assert {k: v for k, v in bare.items() if k != "workspace_root"} == {
        k: v for k, v in explicit.items() if k != "workspace_root"
    }


@pytest.mark.parametrize("verb", FIXED_ARITY)
def test_a_bare_call_outside_any_workspace_is_refused_by_name(verb, tmp_path, at) -> None:
    outside = tmp_path / "elsewhere"
    outside.mkdir()
    at(outside)
    with pytest.raises(UsageError) as exc:
        _parse(verb, _words(LEAVES[verb], tmp_path, with_optional=False), tmp_path)
    assert "no workspace at or above" in str(exc.value.format_message()) and "-C <root>" in exc.value.format_message()


@pytest.mark.parametrize("verb", ALL_ROOT_VERBS)
def test_the_explicit_leading_root_is_unchanged(verb, ws, tmp_path, at) -> None:
    at(tmp_path)  # a directory that is not the workspace: the argument wins
    params = _parse(verb, [str(ws), *_words(LEAVES[verb], tmp_path, with_optional=True)], tmp_path)
    assert _root(params) == ws.resolve()


@pytest.mark.parametrize("verb", ALL_ROOT_VERBS)
@pytest.mark.parametrize("form", ["-C", "--root", "--root=", "-Cglued"])
def test_root_option_names_the_root_before_the_words_or_after_them(verb, form, ws, tmp_path, at) -> None:
    """From a directory that is NOT the workspace, `-C ROOT words`, `words -C ROOT`, `--root=ROOT words` and
    the glued `-CROOT words` give the same root. The words include the OPTIONAL trailing ones, so a verb
    that counted them as a surplus would refuse a correct call. The glued form is the one an earlier head
    missed: the scan did not see it, inferred the root from cwd, and the verb acted in the wrong workspace."""
    at(tmp_path)
    words = _words(LEAVES[verb], tmp_path, with_optional=True)
    given = {"--root=": [f"--root={ws}"], "-Cglued": [f"-C{ws}"]}.get(form, [form, str(ws)])
    for args in ([*given, *words], [*words, *given]):
        assert _root(_parse(verb, args, tmp_path)) == ws.resolve()


@pytest.mark.parametrize("verb", ALL_ROOT_VERBS)
def test_a_root_given_twice_is_refused(verb, ws, tmp_path, at) -> None:
    """With every word present. At fewer words a verb that has an optional trailing positional cannot tell
    `verb ROOT unit -C ROOT` from `verb unit lane -C ROOT`, which is why the 8 are not inferred."""
    at(tmp_path)
    words = _words(LEAVES[verb], tmp_path, with_optional=True)
    with pytest.raises(UsageError) as exc:
        _parse(verb, [str(ws), *words, "-C", str(ws)], tmp_path)
    assert "given twice" in exc.value.format_message()


@pytest.mark.parametrize("verb", OPTIONAL_TRAILING)
def test_the_8_never_infer_a_missing_root(verb, ws, at, tmp_path) -> None:
    """Inside a workspace, with the root left out, the bare call is an error and the message names -C.
    This is the row that goes red if the 8 start counting."""
    at(ws)
    required = [p for p in _arguments(LEAVES[verb])[1:] if p.required]
    bare = _words(LEAVES[verb], tmp_path, with_optional=False)
    assert len(bare) == len(required)
    with pytest.raises(UsageError) as exc:
        _parse(verb, bare, tmp_path)
    message = exc.value.format_message()
    assert "-C <root>" in message and "workspace root" in message


@pytest.mark.parametrize("verb", [v for v in OPTIONAL_TRAILING if v != "exec/run"])
def test_the_8_name_c_when_the_first_word_was_read_as_a_root_that_is_not_a_directory(verb, ws, at, tmp_path) -> None:
    """The ambiguous count: one word too many to be 'missing the root'. The first word is taken as the
    root, which it cannot be (not a directory), so the error says so and names -C."""
    at(ws)
    words = _words(LEAVES[verb], tmp_path, with_optional=True)
    assert not Path(words[0]).is_dir()
    with pytest.raises(UsageError) as exc:
        _parse(verb, words, tmp_path)
    message = exc.value.format_message()
    assert "is not a directory" in message and "-C <root>" in message


@pytest.mark.parametrize(
    "verb",
    [v for v in OPTIONAL_TRAILING if any(p.param_type_name == "option" and p.required for p in LEAVES[v].params)],
)
def test_the_8_do_not_blame_the_root_for_a_missing_option(verb, ws, at, tmp_path) -> None:
    """A required OPTION left out is not a sign the root was read as a word, so the -C hint does not
    ride along. Goes red if the hint attaches to every missing-parameter error."""
    at(tmp_path)
    words = _words(LEAVES[verb], tmp_path, with_optional=False)
    with pytest.raises(UsageError) as exc:
        LEAVES[verb].make_context(verb.split("/")[-1], [str(ws), *words])
    message = exc.value.format_message()
    assert message.startswith("Missing option") and "-C <root>" not in message


def test_exec_run_names_c_when_its_first_word_is_not_a_directory(ws, at) -> None:
    at(ws)
    with pytest.raises(UsageError) as exc:
        _parse("exec/run", ["unit", "echo", "hi"], ws.parent)
    assert "is not a directory" in exc.value.format_message() and "-C <root>" in exc.value.format_message()


@pytest.mark.parametrize("verb", OPTIONAL_TRAILING)
def test_the_8_do_not_judge_a_root_that_is_a_directory(verb, tmp_path, at) -> None:
    """Only a first word that is not a directory is refused: a directory that is not a workspace goes on
    to whatever the verb already said about it."""
    plain = tmp_path / "plain"
    plain.mkdir()
    at(tmp_path)
    assert _root(_parse(verb, [str(plain), *_words(LEAVES[verb], tmp_path, with_optional=False)], tmp_path)) == plain.resolve()


def test_root_usage_matches_the_inferred_and_explicit_groups() -> None:
    for verb in [*FIXED_ARITY, *REVIEW_SUBJECTS, *REVIEW_TARGETS, *REVIEW_HEADS, *REVIEW_TRANSPORTS, *REVIEW_OPENS]:
        assert _arguments(LEAVES[verb])[0].required is False, verb
    for verb in OPTIONAL_TRAILING:
        assert _arguments(LEAVES[verb])[0].required is True, verb


@pytest.mark.parametrize("verb", [*REVIEW_TARGETS, *REVIEW_HEADS])
def test_review_reader_root_and_target_grammar(verb, ws, at, tmp_path) -> None:
    at(ws / "sub" / "deeper")
    target = "gr:" + "a" * 40
    for args in ([], [str(ws)], ["-C", str(ws)]):
        params = _parse(verb, args, tmp_path)
        assert _root(params) == ws.resolve() and params["review_id" if verb in REVIEW_HEADS else "commit"] is None
    for args in ([target], [str(ws), target], ["-C", str(ws), target], [target, "-C", str(ws)]):
        params = _parse(verb, args, tmp_path)
        assert _root(params) == ws.resolve() and params["review_id" if verb in REVIEW_HEADS else "commit"] == target
    with pytest.raises(UsageError, match="given twice"):
        _parse(verb, [str(ws), "-C", str(ws)], tmp_path)
    at(tmp_path)
    for args in ([], [target]):
        with pytest.raises(UsageError, match="no workspace at or above"):
            _parse(verb, args, tmp_path)


@pytest.mark.parametrize("verb", [*REVIEW_TARGETS, *REVIEW_HEADS])
def test_review_reader_explicit_id_keeps_its_role_despite_a_directory(verb, ws, at, tmp_path) -> None:
    inside = ws / "sub" / "deeper"
    at(inside)
    for target in ("gr:" + "a" * 40, "a" * 40, "a" * 12, "gr:not-a-bind"):
        if ":" not in target or os.name != "nt":
            (inside / target).mkdir()
        for args in ([target], ["-C", str(ws), target]):
            params = _parse(verb, args, tmp_path)
            assert _root(params) == ws.resolve() and params["review_id" if verb in REVIEW_HEADS else "commit"] == target
    # A hash-named root remains selectable by an explicit root option or path.
    hash_root = inside / ("b" * 40)
    (hash_root / ".grip").mkdir(parents=True)
    (hash_root / ".grip/workspace_spec.toml").write_text("schema_version = 1\n")
    for args in (["-C", str(hash_root)], ["./" + hash_root.name]):
        params = _parse(verb, args, tmp_path)
        assert _root(params) == hash_root.resolve() and params["review_id" if verb in REVIEW_HEADS else "commit"] is None


@pytest.mark.parametrize("verb", REVIEW_TARGETS)
def test_review_reader_marker_context_preserves_explicit_forms(verb, ws, at, tmp_path) -> None:
    lane = tmp_path / "opened-lane"
    member = lane / "alpha"
    member.mkdir(parents=True)
    marked = "a" * 40
    (lane / ".grip-review-open.json").write_text(json.dumps({
        "kind": "review-open", "workspace_root": str(ws.resolve()), "gr_commit": marked,
    }))
    at(member)
    params = _parse(verb, [], tmp_path)
    assert _root(params) == ws.resolve() and params["commit"] == "gr:" + marked
    target = "gr:" + "b" * 40
    for args in ([target], [str(ws), target], ["-C", str(ws), target]):
        params = _parse(verb, args, tmp_path)
        assert _root(params) == ws.resolve() and params["commit"] == target
    for args in ([str(ws)], ["-C", str(ws)]):
        params = _parse(verb, args, tmp_path)
        assert _root(params) == ws.resolve() and params["commit"] is None
    params = _parse(verb, ["gr:not-a-bind"], tmp_path)
    assert params["commit"] == "gr:not-a-bind"


@pytest.mark.parametrize("verb", REVIEW_HEADS)
def test_review_head_writer_uses_marker_only_for_workspace(verb, ws, at, tmp_path) -> None:
    lane = tmp_path / "opened-lane"
    member = lane / "alpha"
    member.mkdir(parents=True)
    marked = "a" * 40
    (lane / ".grip-review-open.json").write_text(json.dumps({
        "kind": "review-open", "workspace_root": str(ws.resolve()), "gr_commit": marked,
    }))
    at(member)
    params = _parse(verb, [], tmp_path)
    assert _root(params) == ws.resolve() and params["review_id"] is None
    target = "gr:" + "b" * 40
    params = _parse(verb, [target], tmp_path)
    assert _root(params) == ws.resolve() and params["review_id"] == target


def test_close_usage_keeps_explicit_legacy_target_and_eager_help(tmp_path, at) -> None:
    at(tmp_path)
    assert _arguments(LEAVES["review/close"])[0].required is False
    params = _parse("review/close", [str(tmp_path), "unit", "alpha", "123"], tmp_path)
    assert Path(params["target"]) == tmp_path
    assert (params["owner_unit"], params["repo"], params["pr_number"]) == ("unit", "alpha", 123)
    assert runner.invoke(app, ["review", "close", "--help"]).exit_code == 0


def test_a_stray_dash_c_inside_a_variadic_command_is_the_commands_not_ours(ws, at) -> None:
    """`exec run ROOT unit -- cmd -C x`: after `--` every token is positional, and a -C there belongs to
    the command being run."""
    at(ws)
    params = _parse("exec/run", [str(ws), "unit", "--", "ls", "-C", "x"], ws.parent)
    assert _root(params) == ws.resolve() and tuple(params["command"]) == ("ls", "-C", "x")


def _workspace_with_a_remote(tmp_path: Path) -> Path:
    import subprocess

    bare = tmp_path / "alpha.git"
    subprocess.run(["git", "init", "-q", "--bare", "-b", "main", str(bare)], check=True)
    root = tmp_path / "ws"
    root.mkdir()
    subprocess.run(["git", "clone", "-q", str(bare), str(root / "alpha")], check=True, capture_output=True)
    for step in (["commit", "-q", "--allow-empty", "-m", "init"], ["push", "-q", "origin", "main"]):
        subprocess.run(["git", "-C", str(root / "alpha"), "-c", "user.name=t", "-c", "user.email=t@example.com", *step],
                       check=True, capture_output=True)
    done = runner.invoke(app, ["workspace", "init", str(root)])
    assert done.exit_code == 0, done.output
    (root / "sub").mkdir()
    return root


def test_lane_create_bare_from_a_subdirectory_makes_the_lane_in_that_workspace(tmp_path, at) -> None:
    """End to end: the verb RUNS, from a subdirectory, with the root left out."""
    root = _workspace_with_a_remote(tmp_path)
    at(root / "sub")
    done = runner.invoke(app, ["lane", "create", "default", "bare-lane", "--repos", "alpha", "--branch", "f/bare"])
    assert done.exit_code == 0, done.output
    assert (root / ".grip" / "state" / "lanes" / "default" / "bare-lane" / "lane.toml").is_file()


def test_lane_create_from_outside_with_dash_c_makes_the_lane_and_a_bare_call_makes_nothing(tmp_path, at) -> None:
    root = _workspace_with_a_remote(tmp_path)
    outside = tmp_path / "outside"
    outside.mkdir()
    at(outside)
    refused = runner.invoke(app, ["lane", "create", "default", "none", "--repos", "alpha", "--branch", "f/none"])
    assert refused.exit_code == 2 and not (root / ".grip" / "state" / "lanes" / "default" / "none").exists()
    done = runner.invoke(app, ["lane", "create", "-C", str(root), "default", "viaC", "--repos", "alpha", "--branch", "f/c"])
    assert done.exit_code == 0, done.output
    assert (root / ".grip" / "state" / "lanes" / "default" / "viaC" / "lane.toml").is_file()


def test_a_root_form_the_scan_misses_is_refused_not_placed_in_the_wrong_workspace(ws, tmp_path, at, monkeypatch) -> None:
    """The BACKSTOP on its own. The scan is blinded to `-C...` tokens (as it was for the glued form), so the
    count infers the root from the current directory while click parses `-C<other>` as the root option. The
    two disagree, so the parse is refused. Goes red if the post-parse comparison is removed."""
    other = tmp_path / "other"
    (other / ".grip").mkdir(parents=True)
    (other / ".grip" / "workspace_spec.toml").write_text('schema_version = 1\nworkspace_name = "other"\n')
    real = root_option.RootOptionCommand._scan

    def blind(self, args):
        return real(self, [a for a in args if not a.startswith("-C")])

    monkeypatch.setattr(root_option.RootOptionCommand, "_scan", blind)
    at(ws)
    words = _words(LEAVES["lane/show"], tmp_path, with_optional=False)
    with pytest.raises(UsageError) as exc:
        _parse("lane/show", [*words, f"-C{other}"], tmp_path)
    assert "could not place" in exc.value.format_message() and "-C <root>" in exc.value.format_message()


def test_lane_create_from_inside_one_workspace_with_a_glued_dash_c_names_the_other(tmp_path, at) -> None:
    """End to end, two workspaces. From inside A, `lane create -C<B> ...` makes the lane in B and A gets none.
    This was the wrong-workspace defect: exit 0, the lane in A."""
    (tmp_path / "A").mkdir()
    (tmp_path / "B").mkdir()
    a = _workspace_with_a_remote(tmp_path / "A")
    b = _workspace_with_a_remote(tmp_path / "B")
    at(a / "sub")
    done = runner.invoke(app, ["lane", "create", f"-C{b}", "default", "glued", "--repos", "alpha", "--branch", "f/g"])
    assert done.exit_code == 0, done.output
    assert (b / ".grip" / "state" / "lanes" / "default" / "glued" / "lane.toml").is_file()
    assert not (a / ".grip" / "state" / "lanes" / "default" / "glued").exists(), "the lane was made in the cwd's workspace"


@pytest.mark.parametrize("form", ["bare", "target", "root", "root-target", "root-option", "option-after", "long-equal", "glued"])
def test_review_open_reconstruction_parser_context(form, ws, at, tmp_path):
    at(ws / "sub" / "deeper")
    target = "gr:" + "a" * 40
    args = {"bare": [], "target": [target], "root": [str(ws)],
            "root-target": [str(ws), target], "root-option": ["-C", str(ws), target],
            "option-after": [target, "-C", str(ws)], "long-equal": ["--root=" + str(ws), target],
            "glued": ["-C" + str(ws), target]}[form]
    params = _parse("review/open", args)
    assert _root(params) == ws.resolve()
    assert params["target"] == (None if form in {"bare", "root"} else target)
    assert params["repo"] is None and params["pr_number"] is None


@pytest.mark.parametrize("owner", ["unit", "gr:" + "a" * 40, "existing-directory"])
@pytest.mark.parametrize("form", ["positional", "option-before", "option-after"])
def test_review_open_legacy_pr_fields_preserved(owner, form, ws, at, tmp_path):
    at(tmp_path)
    (tmp_path / "existing-directory").mkdir()
    words = [owner, "repo", "123"]
    args = {"positional": [str(ws), *words], "option-before": ["-C", str(ws), *words],
            "option-after": [*words, "-C", str(ws)]}[form]
    params = _parse("review/open", args)
    assert _root(params) == ws.resolve()
    assert (params["target"], params["repo"], params["pr_number"]) == (owner, "repo", 123)


@pytest.mark.parametrize("target", ["gr:" + "a" * 40, "a" * 40, "gr:not-a-bind"])
def test_review_open_explicit_target_directory_collision(target, ws, at):
    inside = ws / "sub" / "deeper"
    at(inside)
    (inside / target).mkdir()
    for args in ([target], ["-C", str(ws), target]):
        params = _parse("review/open", args)
        assert _root(params) == ws.resolve() and params["target"] == target


def test_review_open_explicit_hash_path_and_invalid_root_never_fallback(ws, at, tmp_path):
    at(ws)
    target = "gr:" + "a" * 40
    hash_root = tmp_path / ("b" * 40)
    hash_root.mkdir()
    missing = tmp_path / "missing-explicit"
    for root in (hash_root, missing):
        for args in ([str(root), target], ["-C", str(root), target]):
            params = _parse("review/open", args)
            assert _root(params) == root.resolve() and params["target"] == target
            assert _root(params) != ws.resolve()
    # Parser preserves caller input. Engine validity is a separate owning check.


@pytest.mark.parametrize("case", ["double-reconstruction", "double-pr", "invalid-number", "missing-legacy-root", "outside"])
def test_review_open_named_parser_refusals(case, ws, at, tmp_path):
    at(tmp_path)
    target = "gr:" + "a" * 40
    args, diagnostic = {
        "double-reconstruction": ([str(ws), target, "-C", str(ws)], "given twice"),
        "double-pr": ([str(ws), "unit", "repo", "123", "-C", str(ws)], "given twice"),
        # typer's own words, which changed with typer 0.29 (pydantic's text); the part both keep is pinned
        "invalid-number": ([str(ws), "unit", "repo", "invalid"], "invalid value for 'pr_number'"),
        "missing-legacy-root": (["unit", "repo", "123"], "is not a directory"),
        "outside": ([], "no workspace at or above"),
    }[case]
    with pytest.raises(UsageError) as exc:
        _parse("review/open", args)
    assert diagnostic in exc.value.format_message().lower()
    if case == "invalid-number":  # typer's parse refusal, by class, on every typer this file runs on
        assert type(exc.value).__name__ == "BadParameter"


def test_review_open_incomplete_pr_fields_not_completed(ws, at):
    at(ws)
    params = _parse("review/open", [str(ws), "unit", "repo"])
    assert _root(params) == ws.resolve()
    assert (params["target"], params["repo"], params["pr_number"]) == ("unit", "repo", None)


@pytest.mark.parametrize("styled", [False, True], ids=["plain", "styled"])
def test_review_open_help_marks_inferred_root_and_explicit_intent(monkeypatch, styled):
    from typer import rich_utils
    try:
        from typer._click.utils import strip_ansi
    except ImportError:  # older Typer uses the installed Click
        from click.utils import strip_ansi

    # Inspect displayed help without treating ANSI styling as part of an option name.
    monkeypatch.setattr(rich_utils, "FORCE_TERMINAL", styled)
    monkeypatch.setattr(rich_utils, "MAX_WIDTH", 120)
    monkeypatch.delenv("NO_COLOR", raising=False)
    command = LEAVES["review/open"]
    assert type(command).__name__ == "ReviewOpenCommand"
    arguments = {p.name: p for p in _arguments(command)}
    assert arguments["workspace_root"].required is False
    assert arguments["target"].required is False
    assert arguments["target"].default is None
    root = next(p for p in command.params if p.name == "root")
    assert "--root" in root.opts and "-C" in root.opts
    result = runner.invoke(app, ["review", "open", "--help"], color=True)
    assert result.exit_code == 0, result.output
    display = strip_ansi(result.output)
    assert (display != result.output) is styled
    assert "workspace_root" in display
    assert "target" in display and "--root" in display and "-C" in display


@pytest.mark.parametrize("verb", REVIEW_SUBJECTS)
def test_review_subject_grammar(verb, ws, at, tmp_path) -> None:
    """Only a call with no positional is the review form; every positional form keeps the explicit-root
    grammar, so a lone word that is not a directory is refused as a root, never read as a unit."""
    at(ws / "sub" / "deeper")
    bare = _parse(verb, [], tmp_path)
    assert _root(bare) == ws.resolve() and bare["owner_unit"] is None
    named = _parse(verb, ["-C", str(ws)], tmp_path)
    assert _root(named) == ws.resolve() and named["owner_unit"] is None
    legacy = _parse(verb, [str(ws), "unit", "lane"], tmp_path)
    assert _root(legacy) == ws.resolve() and (legacy["owner_unit"], legacy["lane_name"]) == ("unit", "lane")
    for words in (["nobody"], ["nobody", "lane"]):
        with pytest.raises(UsageError) as exc:
            _parse(verb, words, tmp_path)
        assert "is not a directory" in exc.value.format_message() and "-C <root>" in exc.value.format_message()
    at(tmp_path)
    with pytest.raises(UsageError, match="no workspace at or above"):
        _parse(verb, [], tmp_path)
    assert runner.invoke(app, [*verb.split("/"), "--help"]).exit_code == 0
