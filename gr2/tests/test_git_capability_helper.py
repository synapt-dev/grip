"""The capability questions in git_capability_helper: with the thing there a row runs, with it gone the row skips
with its reason, and a question that cannot get an answer goes red instead of skipping.

The gits here are stand-ins: a shell script that answers the one question as a git with or without the thing would,
and hands every other call to the real git."""
from __future__ import annotations

import os
import shutil
import stat
import types
from pathlib import Path

import pytest

from tests import git_capability_helper as cap

pytestmark = pytest.mark.skipif(os.name == "nt", reason="the git stand-ins are POSIX shell scripts")

REAL_GIT = shutil.which("git")


def stand_in(tmp_path: Path, name: str, case: str) -> str:
    """A git that runs `case` (a sh case body over "$*") first and the real git for everything else."""
    path = tmp_path / name
    path.write_text(f'#!/bin/sh\necho "$*" >> "{tmp_path}/{name}.log"\ncase "$*" in\n{case}\nesac\n'
                    f'exec "{REAL_GIT}" "$@"\n')
    path.chmod(path.stat().st_mode | stat.S_IXUSR)
    return str(path)


REF_FORMAT_THERE = '*--ref-format=*) shift 1; exec "%s" init $(echo "$*" | sed "s/--ref-format=[a-z]*//") ;;' % REAL_GIT
REF_FORMAT_GONE = "*--ref-format=*) echo \"error: unknown option \\`ref-format=files'\" >&2; exit 129 ;;"
PARENT_STOPS = "*merge-base\\ --is-ancestor*) echo 'error: Could not read 2222' >&2; exit 128 ;;"
PARENT_NOT_ANCESTOR = "*merge-base\\ --is-ancestor*) echo 'error: Could not read 2222' >&2; exit 1 ;;"


def no_skip(call):
    """A skip where the row must run (or go red) fails here: a skipped row would read as a pass."""
    try:
        return call()
    except pytest.skip.Exception as e:
        pytest.fail(f"skipped where it must not: {e.msg}")


def skipped_with(call) -> str:
    with pytest.raises(pytest.skip.Exception) as e:
        call()
    return e.value.msg


def test_ref_format_there_the_row_runs(tmp_path):
    git = stand_in(tmp_path, "git", REF_FORMAT_THERE)
    no_skip(lambda: cap.skip_unless_ref_format(git))
    no_skip(lambda: cap.init_bare(tmp_path / "r.git", "reftable", git))
    assert "--ref-format=reftable" in (tmp_path / "git.log").read_text()


def test_ref_format_gone_the_row_skips_with_its_reason(tmp_path):
    git = stand_in(tmp_path, "git", REF_FORMAT_GONE)
    assert skipped_with(lambda: cap.skip_unless_ref_format(git)) == cap.NO_REF_FORMAT
    assert skipped_with(lambda: cap.init_bare(tmp_path / "r.git", "reftable", git)) == cap.NO_REF_FORMAT
    assert "--ref-format" in cap.NO_REF_FORMAT and "newer git" in cap.NO_REF_FORMAT


def test_ref_format_gone_a_files_repo_is_still_made_and_the_row_runs(tmp_path):
    git = stand_in(tmp_path, "git", REF_FORMAT_GONE)
    no_skip(lambda: cap.init_bare(tmp_path / "f.git", "files", git))
    assert (tmp_path / "f.git" / "refs" / "heads").is_dir()
    assert not (tmp_path / "f.git" / "reftable").exists()


def test_missing_parent_stop_there_the_row_runs(tmp_path):
    git = stand_in(tmp_path, "git", PARENT_STOPS)
    no_skip(lambda: cap.skip_unless_git_stops_on_missing_parent(git))


def test_missing_parent_stop_gone_the_row_skips_with_its_reason(tmp_path):
    git = stand_in(tmp_path, "git", PARENT_NOT_ANCESTOR)
    assert skipped_with(lambda: cap.skip_unless_git_stops_on_missing_parent(git)) == cap.NO_MISSING_PARENT_STOP
    assert "missing" in cap.NO_MISSING_PARENT_STOP and "newer git" in cap.NO_MISSING_PARENT_STOP


@pytest.mark.parametrize("uid", [1000, None])
def test_not_root_the_row_runs(uid):
    """None: no geteuid at all, as on Windows."""
    fake = types.SimpleNamespace() if uid is None else types.SimpleNamespace(geteuid=lambda: uid)
    no_skip(lambda: cap.skip_as_root(fake))


def test_root_the_row_skips_with_its_reason():
    assert skipped_with(lambda: cap.skip_as_root(types.SimpleNamespace(geteuid=lambda: 0))) == cap.AS_ROOT
    assert "root" in cap.AS_ROOT and "normal user" in cap.AS_ROOT


@pytest.mark.parametrize("question", [cap.skip_unless_ref_format, cap.skip_unless_git_stops_on_missing_parent])
def test_a_question_with_no_git_goes_red_not_skipped(tmp_path, question):
    with pytest.raises(OSError):
        no_skip(lambda: question(str(tmp_path / "no-such-git")))


@pytest.mark.parametrize("question", [cap.skip_unless_ref_format, cap.skip_unless_git_stops_on_missing_parent])
def test_a_question_with_an_answer_it_does_not_know_goes_red_not_skipped(tmp_path, question):
    """rc 2 from the probe is neither answer: a crash, a broken install. It raises."""
    git = stand_in(tmp_path, "git", "*--ref-format=*|*merge-base\\ --is-ancestor*) echo boom >&2; exit 2 ;;")
    with pytest.raises(RuntimeError, match="cannot tell"):
        no_skip(lambda: question(git))


def test_a_root_question_that_fails_goes_red_not_skipped():
    def geteuid():
        raise OSError("no uid")
    with pytest.raises(OSError):
        no_skip(lambda: cap.skip_as_root(types.SimpleNamespace(geteuid=geteuid)))


def test_this_machine_answers_each_question():
    print(f"\n--ref-format: {cap.git_has_ref_format()}; stops on a missing parent: "
          f"{cap.git_stops_on_missing_parent()}; root: {cap.runs_as_root()}")
