"""A review lane made before a restart of the machine closes after it.

gr2 stores [st_dev, st_ino] of a lane's folders and compares them before it deletes or restores anything. macOS gives its
disks new numbers at a restart, so the same folder then has another st_dev. The inode stays, and only it is compared.
"""
from __future__ import annotations

import json
import shutil
from pathlib import Path

import pytest

from gr2.python_cli import app as gr2_app
from gr2.python_cli import review, review_records
from tests.test_linked_review_receipts import (  # noqa: F401  (world is a fixture)
    assert_publication_recovered,
    ordinary_coordinate_less_close_fixture,
    pending_publication,
    world,
)
from tests.test_review_close_keeps_local_work import _text, reconstruction  # noqa: F401  (fixture)

IDENTITIES = {"identity", "git_identity", "target_identity", "repo_identity", "workspace_identity"}


def _restart(record: Path) -> int:
    """Give every folder in *record* another disk number, as a restart does. How many were changed."""
    changed = 0

    def walk(value):
        nonlocal changed
        if isinstance(value, dict):
            for key, item in value.items():
                pairs = [item] if key in IDENTITIES else list(item.values()) if key == "parents" else []
                for pair in pairs:
                    pair[0] += 19
                    changed += 1
                walk(item)
        elif isinstance(value, list):
            for item in value:
                walk(item)

    doc = json.loads(record.read_text())
    walk(doc)
    record.write_text(json.dumps(doc, indent=2) + "\n")
    return changed


def _replace_by_a_copy(folder: Path) -> None:
    kept = folder.with_name(folder.name + "-kept")
    folder.rename(kept)
    shutil.copytree(kept, folder, symlinks=True)


@pytest.mark.parametrize("verb", ["close", "close-gr"])
def test_a_lane_from_before_a_restart_closes(reconstruction, verb):  # noqa: F811
    runner, lane, allocation, _ = reconstruction
    assert _restart(allocation) == 3  # the lane, its member, the member's .git
    result = runner.invoke(gr2_app.app, ["review", verb, str(lane), "--json"])
    assert result.exit_code == 0, _text(result)
    assert not lane.exists() and not allocation.exists()


@pytest.mark.parametrize("restarted", [False, True])
@pytest.mark.parametrize("replaced", ["lane", "git-dir"])
def test_another_folder_at_the_same_path_is_still_refused(reconstruction, replaced, restarted):  # noqa: F811
    runner, lane, allocation, _ = reconstruction
    if restarted:
        _restart(allocation)
    _replace_by_a_copy(lane if replaced == "lane" else lane / ".git")
    result = runner.invoke(gr2_app.app, ["review", "close", str(lane), "--json"])
    assert result.exit_code != 0
    wanted = "allocated target physical identity changed" if replaced == "lane" else "allocated Git identity unavailable or changed"
    assert wanted in " ".join(_text(result).split()), _text(result)
    assert (lane / "f.txt").is_file() and allocation.is_file()


def _close(world, root, repo):  # noqa: F811
    review.close_review_lane(lane_repo_root=repo, review_lane_root=root, workspace_root=world[0],
                             owner_unit="owner", lane_name="legacy-close", member="member")


@pytest.fixture
def stopped_close(world, monkeypatch):  # noqa: F811
    """A close that stopped after its recovery record was written and before anything was deleted."""
    root, repo, paths, _ = ordinary_coordinate_less_close_fixture(world)

    def stopped(*_args, **_kwargs):
        raise OSError("named stop")

    with monkeypatch.context() as fault:
        fault.setattr(review.shutil, "rmtree", stopped)
        with pytest.raises(review.ReviewError, match="did not complete: named stop"):
            _close(world, root, repo)
    assert repo.is_dir() and paths.closing.is_file()
    return world, root, repo, paths


def test_a_close_stopped_by_a_restart_can_be_finished(stopped_close):
    world, root, repo, paths = stopped_close  # noqa: F811
    assert _restart(paths.closing) == 2
    _close(world, root, repo)
    assert not repo.exists() and not paths.closing.exists()


@pytest.mark.parametrize("replaced, words", [("lane", "close target physical identity changed"),
                                             ("git-dir", "close target Git identity changed")])
def test_a_stopped_close_still_refuses_another_folder(stopped_close, replaced, words):
    world, root, repo, paths = stopped_close  # noqa: F811
    _restart(paths.closing)
    _replace_by_a_copy(repo if replaced == "lane" else repo / ".git")
    with pytest.raises(review.ReviewError, match=words):
        _close(world, root, repo)
    assert repo.is_dir() and paths.closing.is_file()


@pytest.mark.parametrize("evidence", [False, True])
def test_a_publication_stopped_by_a_restart_can_be_recovered(world, monkeypatch, evidence):  # noqa: F811
    state = pending_publication(world, monkeypatch, evidence=evidence)
    assert _restart(state[1].publication_pending) >= 4
    assert_publication_recovered(world, monkeypatch, state)


def test_a_recorded_folder_is_told_by_its_inode_alone(tmp_path):
    here = tmp_path.stat()
    assert review_records.is_recorded_folder([here.st_dev, here.st_ino], tmp_path)
    assert review_records.is_recorded_folder([here.st_dev + 19, here.st_ino], tmp_path)
    assert not review_records.is_recorded_folder([here.st_dev, here.st_ino + 1], tmp_path)
    for broken in (None, [], [here.st_ino], [str(here.st_dev), here.st_ino], {"1": here.st_ino}):
        assert not review_records.is_recorded_folder(broken, tmp_path)
