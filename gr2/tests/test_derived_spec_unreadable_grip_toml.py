"""A root with no spec file whose grip.toml cannot be read (a quote left open, Latin-1, mode 000) is a workspace with a
broken record, not "no workspace". Before this change the derived spec answered None for it, the same as for a root
with no grip.toml: `workspace status` said "No workspace detected. Run `gr2 workspace init`" at exit 0, `sync status`
asked for the same init, and consent declared no members, so the sibling boundary was empty. Doing as told wrote a
spec file beside grip.toml, and once the quote was closed that copy won over grip.toml from then on.

Each row names what turns it red:
  * U1 workspace status refuses in one line      -> workspace status does not ask the derived spec
  * U2 sync status refuses in one line           -> sync's spec check reads an unreadable grip.toml as absent
  * U3 consent refuses, not "no members"         -> consent's declared repos read an unreadable grip.toml as absent
  * U4 lane create refuses before writing a spec -> lane create's spec check reads an unreadable grip.toml as absent
  * U5 the spec loader refuses                   -> load_workspace_spec_doc reads an unreadable grip.toml as absent
  * U6 a project review names the file as reason -> the refusal's text is its exit code
  * U7 an empty lane commit answers as before    -> commit lets the refusal's line through
  * C1-C3 controls: no grip.toml, a good one, a spec file beside a broken grip.toml (that root as it was, to the byte)
"""
from __future__ import annotations

from pathlib import Path

import pytest

from gr2.python_cli import consent, project_review
from gr2.python_cli.app import _spec_for_lane_create
from gr2.python_cli.spec_apply import derived_spec_doc, load_workspace_spec_doc, workspace_spec_path
from tests.test_store_init_derived_spec import _cli, _store, git  # noqa: F401  (fixture and helper)

KINDS = ["quote", "latin1", "mode000"]
SAID = {"quote": "is not valid TOML", "latin1": "is not UTF-8 text", "mode000": "cannot be read"}


def _spoil(root: Path, kind: str) -> None:
    path = root / "grip.toml"
    if kind == "quote":
        lines = path.read_text().splitlines(keepends=True)
        i = next(i for i, line in enumerate(lines) if line.rstrip().endswith('"') and '= "' in line)
        lines[i] = lines[i].rstrip()[:-1] + "\n"
        path.write_text("".join(lines))
    elif kind == "latin1":
        path.write_bytes(path.read_bytes() + "# caf\xe9\n".encode("latin-1"))
    else:
        path.chmod(0)


def _tree(root: Path) -> list[str]:
    return sorted(str(p.relative_to(root)) for p in root.rglob("*") if ".git" not in p.parts)


def _refused_in_one_line(done, kind: str) -> None:
    assert done.exit_code == 2, done.output
    lines = done.output.strip().splitlines()
    assert len(lines) == 1 and SAID[kind] in lines[0] and "grip.toml" in lines[0], done.output
    assert "workspace init" not in done.output and "No workspace detected" not in done.output


@pytest.mark.parametrize("kind", KINDS)
@pytest.mark.parametrize("verb", ["workspace", "sync"])
def test_u1_u2_status_refuses_in_one_line_and_writes_nothing(tmp_path, monkeypatch, kind, verb):
    root = _store(tmp_path)
    monkeypatch.chdir(root)
    _spoil(root, kind)
    before = _tree(root)
    _refused_in_one_line(_cli(verb, "status", str(root)), kind)
    assert _tree(root) == before


@pytest.mark.parametrize("kind", KINDS)
def test_u3_consent_refuses_rather_than_declaring_no_members(tmp_path, monkeypatch, kind, capsys):
    root = _store(tmp_path)
    monkeypatch.chdir(root)
    assert [p.name for p in consent.declared_member_roots(root)] == ["alpha"]
    _spoil(root, kind)
    with pytest.raises(SystemExit) as exc:
        consent.declared_member_roots(root)
    assert exc.value.code == 2 and SAID[kind] in capsys.readouterr().err


@pytest.mark.parametrize("kind", KINDS)
def test_u4_lane_create_refuses_before_writing_a_spec(tmp_path, monkeypatch, kind, capsys):
    root = _store(tmp_path)
    monkeypatch.chdir(root)
    _spoil(root, kind)
    with pytest.raises(SystemExit) as exc:
        _spec_for_lane_create(root, "default")
    assert exc.value.code == 2 and SAID[kind] in capsys.readouterr().err
    assert not workspace_spec_path(root).exists()


@pytest.mark.parametrize("kind", KINDS)
def test_u5_the_spec_loader_refuses(tmp_path, monkeypatch, kind, capsys):
    root = _store(tmp_path)
    monkeypatch.chdir(root)
    _spoil(root, kind)
    with pytest.raises(SystemExit) as exc:
        load_workspace_spec_doc(root)
    assert exc.value.code == 2 and SAID[kind] in capsys.readouterr().err


@pytest.mark.parametrize("kind", KINDS)
def test_u6_a_caller_that_keeps_the_text_keeps_the_sentence(tmp_path, monkeypatch, kind):
    root = _store(tmp_path)
    monkeypatch.chdir(root)
    _spoil(root, kind)
    doc, failure = project_review._load_workspace_boundary_doc(root)
    assert doc is None and failure.key == "workspace_spec"
    assert SAID[kind] in failure.reason and "grip.toml" in failure.reason, failure.reason


@pytest.mark.parametrize("kind", KINDS)
def test_u7_a_lane_commit_with_nothing_staged_answers_as_with_a_good_grip_toml(tmp_path, monkeypatch, kind):
    monkeypatch.setenv("GR2_ACTOR", "agent:test")
    root = _store(tmp_path)
    monkeypatch.chdir(root)
    for args in (["store", "commit", "--message", "workspace"],
                 ["lane", "create", str(root), "default", "l1", "--repos", "alpha", "--branch", "feat"],
                 ["lane", "enter", str(root), "default", "l1"]):
        done = _cli(*args)
        assert done.exit_code == 0, done.output
    (root / "alpha" / "f").write_text("staged at the root, not in the lane\n")
    git(root / "alpha", "add", "f")
    ask = ["commit", "-m", "m", "--workspace-root", str(root), "--owner-unit", "default", "--lane", "l1"]
    good = _cli(*ask)
    assert good.exit_code == 1 and "committed nothing" in good.output and "staged changes found in" in good.output
    _spoil(root, kind)
    broken = _cli(*ask)
    assert (broken.exit_code, broken.output) == (good.exit_code, good.output)


def test_c1_no_grip_toml_is_still_no_workspace(tmp_path, monkeypatch):
    root = _store(tmp_path)
    monkeypatch.chdir(root)
    (root / "grip.toml").unlink()
    assert derived_spec_doc(root) is None
    done = _cli("workspace", "status", str(root))
    assert done.exit_code == 0 and "No workspace detected" in done.output
    assert _cli("sync", "status", str(root)).exit_code == 1


def test_c2_a_good_grip_toml_derives_as_before(tmp_path, monkeypatch):
    root = _store(tmp_path)
    monkeypatch.chdir(root)
    assert [r["name"] for r in derived_spec_doc(root)["repos"]] == ["alpha"]
    assert _cli("sync", "status", str(root)).exit_code == 0


@pytest.mark.parametrize("kind", KINDS)
def test_c3_a_spec_file_beside_a_broken_grip_toml_is_read_as_before(tmp_path, monkeypatch, kind):
    root = _store(tmp_path)
    monkeypatch.chdir(root)
    assert _cli("workspace", "init", str(root)).exit_code == 0
    spec = workspace_spec_path(root).read_bytes()
    good = [_cli(verb, "status", str(root)) for verb in ("workspace", "sync")]
    _spoil(root, kind)
    for verb, was in zip(("workspace", "sync"), good):
        done = _cli(verb, "status", str(root))
        assert (done.exit_code, done.output) == (was.exit_code, was.output)
    assert workspace_spec_path(root).read_bytes() == spec
