"""`gr2 review lanes <workspace>`: list the review lanes a workspace has allocation records for.

A lane's record (.grip/state/review-allocations/<sha256 of target>.json) is the workspace's own account of a lane
it opened, so the list is read from records, not from a walk for markers: a lane removed by hand keeps its record
(ABSENT), and a directory holding a marker but no record is not a lane this workspace opened. The verb is hidden
plumbing (`gr2 help -a`), read-only, and takes no lock.
"""
from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import textwrap
import time
from pathlib import Path

import pytest
from typer.testing import CliRunner

from gr2.python_cli import app as gr2_app
from gr2.python_cli import review_allocation
from tests.native_root_helper import native_root
from tests.test_review_close_gr import _base_remote_and_range

RUNNER = CliRunner()


def _open_two(tmp_path: Path) -> tuple[Path, str, str, Path, Path]:
    """One bind, two lanes opened through the real `review open --enter`. Returns (ws, gr_sha, head, lane1, lane2)."""
    ws = tmp_path / "ws"
    (ws / ".grip").mkdir(parents=True)
    native_root(ws)
    remote, base, head, range_patch = _base_remote_and_range(tmp_path)
    range_file = tmp_path / "range.patch"
    range_file.write_text(range_patch)
    res = RUNNER.invoke(gr2_app.app, ["review", "bind", str(ws), "--repo", "alpha", "--remote", remote,
                                      "--base", base, "--head", head, "--ref", "refs/heads/main",
                                      "--from-range", str(range_file)])
    assert res.exit_code == 0, res.output
    gr_sha = res.output.strip()[len("gr:"):]
    lanes = []
    for name in ("lane1", "lane2"):
        lane = tmp_path / name
        res = RUNNER.invoke(gr2_app.app, ["review", "open", str(ws), gr_sha, "--repo", "alpha",
                                          "--lane-dir", str(lane), "--enter"])
        assert res.exit_code == 0, res.output
        lanes.append(lane)
    return ws, gr_sha, head, lanes[0], lanes[1]


def _rows(ws: Path) -> list[dict]:
    res = RUNNER.invoke(gr2_app.app, ["review", "lanes", str(ws), "--json"])
    assert res.exit_code == 0, res.output
    return json.loads(res.stdout)


def _by_target(rows: list[dict]) -> dict[str, dict]:
    return {r["target"]: r for r in rows if "target" in r}


def _alloc_dir(ws: Path) -> Path:
    return ws.resolve() / ".grip" / "state" / "review-allocations"


def _snapshot(directory: Path) -> dict[str, tuple[int, int]]:
    return {p.name: (p.lstat().st_size, p.lstat().st_mtime_ns) for p in sorted(directory.iterdir())}


def test_r1_two_opened_lanes_are_listed_live_with_their_review_and_bound_head(tmp_path: Path) -> None:
    ws, gr_sha, head, lane1, lane2 = _open_two(tmp_path)
    rows = _by_target(_rows(ws))
    for lane in (lane1, lane2):
        row = rows[str(lane.resolve())]
        assert row["status"] == "LIVE", row
        assert row["lane_name"] == lane.name and row["state"] == "open", row
        assert row["gr"] == f"gr:{gr_sha}", row
        assert row["bound_heads"] == {"alpha": head}, row
        assert isinstance(row["age_seconds"], int) and row["age_seconds"] >= 0, row


def test_r2_a_lane_closed_through_review_close_is_gone(tmp_path: Path) -> None:
    ws, _, _, lane1, lane2 = _open_two(tmp_path)
    res = RUNNER.invoke(gr2_app.app, ["review", "close", str(lane1)])
    assert res.exit_code == 0, res.output
    rows = _by_target(_rows(ws))
    assert str(lane1.resolve()) not in rows, rows
    assert rows[str(lane2.resolve())]["status"] == "LIVE"


def test_r3_a_lane_removed_by_hand_is_listed_absent_not_dropped(tmp_path: Path) -> None:
    ws, _, _, lane1, lane2 = _open_two(tmp_path)
    target1 = str(lane1.resolve())
    shutil.rmtree(lane1)
    rows = _by_target(_rows(ws))
    assert rows[target1]["status"] == "ABSENT", rows[target1]
    assert rows[target1]["lane_name"] == "lane1"
    assert rows[str(lane2.resolve())]["status"] == "LIVE"
    assert len(rows) == 2


def test_r4_a_directory_with_a_marker_but_no_record_is_not_listed(tmp_path: Path) -> None:
    ws, _, _, lane1, _ = _open_two(tmp_path)
    stray = tmp_path / "stray"
    stray.mkdir()
    shutil.copy2(lane1 / ".grip-review-open.json", stray / ".grip-review-open.json")
    assert not review_allocation.allocation_path(ws, stray).exists()
    rows = _rows(ws)
    assert str(stray.resolve()) not in _by_target(rows), rows
    assert len(rows) == 2, rows


def test_r5_a_corrupt_record_reads_unreadable_by_name_and_the_others_still_list(tmp_path: Path) -> None:
    ws, _, _, lane1, lane2 = _open_two(tmp_path)
    bad = _alloc_dir(ws) / ("0" * 64 + ".json")
    bad.write_text("{not json\n")
    rows = _rows(ws)
    unreadable = [r for r in rows if r["status"] == "UNREADABLE"]
    assert [r["record"] for r in unreadable] == [bad.name], rows
    live = _by_target(rows)
    assert {live[str(lane1.resolve())]["status"], live[str(lane2.resolve())]["status"]} == {"LIVE"}
    assert len(rows) == 3


def test_r6_json_carries_the_same_rows_as_the_text(tmp_path: Path) -> None:
    ws, _, _, lane1, _ = _open_two(tmp_path)
    shutil.rmtree(lane1)
    rows = _rows(ws)
    res = RUNNER.invoke(gr2_app.app, ["review", "lanes", str(ws)])
    assert res.exit_code == 0, res.output
    lines = res.stdout.splitlines()
    assert lines[-1] == "2 lane record(s): LIVE 1, ABSENT 1", lines
    text = sorted((ln.split()[0], ln.split()[1]) for ln in lines[:-1])
    assert text == sorted((r["status"], r["lane_name"]) for r in rows), (text, rows)


def test_r7_listing_writes_nothing_in_the_allocation_directory(tmp_path: Path) -> None:
    ws, _, _, lane1, _ = _open_two(tmp_path)
    shutil.rmtree(lane1)
    (_alloc_dir(ws) / ("1" * 64 + ".json")).write_text("{")
    time.sleep(0.01)  # an mtime written by the listing would differ from the snapshot's
    before = _snapshot(_alloc_dir(ws))
    for args in (["review", "lanes", str(ws)], ["review", "lanes", str(ws), "--json"]):
        assert RUNNER.invoke(gr2_app.app, args).exit_code == 0
    assert _snapshot(_alloc_dir(ws)) == before


_HOLDER = textwrap.dedent("""
    import fcntl, os, sys, time
    d = os.open(sys.argv[1], os.O_RDONLY)
    f = os.open(sys.argv[2], os.O_RDONLY)
    fcntl.flock(d, fcntl.LOCK_EX)
    fcntl.flock(f, fcntl.LOCK_EX)
    print("held", flush=True)
    time.sleep(120)
""")


@pytest.mark.skipif(sys.platform == "win32", reason="the holder takes flock on a directory fd, which is POSIX-only")
def test_r8_listing_does_not_wait_on_a_held_lock(tmp_path: Path) -> None:
    ws, _, _, lane1, lane2 = _open_two(tmp_path)
    directory = _alloc_dir(ws)
    record = review_allocation.allocation_path(ws, lane1)
    holder = subprocess.Popen([sys.executable, "-c", _HOLDER, str(directory), str(record)],
                              stdout=subprocess.PIPE, text=True)
    try:
        assert holder.stdout.readline().strip() == "held"
        env = dict(os.environ, PYTHONPATH=str(Path(gr2_app.__file__).resolve().parents[2]))
        where = subprocess.run([sys.executable, "-c", "import gr2.python_cli.app as a; print(a.__file__)"],
                               capture_output=True, text=True, env=env, timeout=60)
        assert Path(where.stdout.strip()).resolve() == Path(gr2_app.__file__).resolve(), where  # the code under test
        # Its own bound: a listing that waits on the lock is a timeout here, not a hung suite.
        done = subprocess.run([sys.executable, "-c", "from gr2.python_cli.app import app; app()",
                               "review", "lanes", str(ws), "--json"],
                              capture_output=True, text=True, env=env, timeout=60)
        assert done.returncode == 0, done.stderr
        rows = _by_target(json.loads(done.stdout))
        assert {rows[str(lane1.resolve())]["status"], rows[str(lane2.resolve())]["status"]} == {"LIVE"}
    finally:
        holder.kill()
        holder.wait()


def _foreign_record(ws: Path, like: Path, target: str) -> Path:
    """A copy of ``like``'s allocation record re-pointed at ``target``, filed under the name the listing expects
    when the target resolves, else under a fixed name."""
    doc = json.loads(review_allocation.allocation_path(ws, like).read_text())
    doc["target"] = target
    try:
        record = review_allocation.allocation_path(ws, Path(target))
    except (ValueError, RuntimeError):  # a NUL; a symlink loop before 3.13
        record = _alloc_dir(ws) / ("f" * 64 + ".json")
    record.write_text(json.dumps(doc))
    return record


@pytest.mark.skipif(sys.platform == "win32" or (hasattr(os, "geteuid") and os.geteuid() == 0),
                    reason="mode 000 does not refuse a stat on Windows or to root")
@pytest.mark.parametrize("locked", ["parent", "lane"])
def test_r10_a_lane_the_listing_cannot_stat_lists_its_error_and_the_others_still_list(tmp_path: Path,
                                                                                       locked: str) -> None:
    ws, _, _, lane1, lane2 = _open_two(tmp_path)
    shut = tmp_path / "shut"
    lane = shut / "lane"
    shutil.copytree(lane1, lane, symlinks=True)
    _foreign_record(ws, lane1, str(lane.resolve()))
    closed = shut if locked == "parent" else lane
    os.chmod(closed, 0)
    try:
        rows = _rows(ws)
    finally:
        os.chmod(closed, 0o700)
    by = _by_target(rows)
    row = by[str(lane.resolve())]
    if locked == "parent":  # the target cannot even be stat'ed: the OS error is the reason
        assert row["status"] == "CHANGED" and "[Errno 13]" in row["reason"], row
    else:  # the copy reads CHANGED by identity; the shut directory hides its marker, which is named, not raised
        assert row["status"] == "CHANGED" and "[Errno 13]" in row.get("marker_unreadable", ""), row
    assert {by[str(lane1.resolve())]["status"], by[str(lane2.resolve())]["status"]} == {"LIVE"}
    assert len(rows) == 3


def test_r11_a_record_whose_target_holds_a_nul_reads_unreadable_and_the_others_still_list(tmp_path: Path) -> None:
    ws, _, _, lane1, lane2 = _open_two(tmp_path)
    record = _foreign_record(ws, lane1, "/a\u0000b")
    rows = _rows(ws)
    bad = [r for r in rows if r["record"] == record.name]
    assert len(bad) == 1 and bad[0]["status"] == "UNREADABLE", rows
    assert bad[0]["reason"].startswith("target: ValueError"), bad
    by = _by_target(rows)
    assert {by[str(lane1.resolve())]["status"], by[str(lane2.resolve())]["status"]} == {"LIVE"}
    assert len(rows) == 3


@pytest.mark.parametrize("case", ["missing", "no-grip", "a-file", "allocations-a-file"])
def test_r12_a_path_that_is_not_a_workspace_refuses_rc_2_as_review_list_does(tmp_path: Path, case: str) -> None:
    path = tmp_path / "w"
    refusal = "not_initialized"
    if case == "no-grip":
        path.mkdir()
    elif case == "a-file":
        path.write_text("x")
    elif case == "allocations-a-file":
        (path / ".grip" / "state").mkdir(parents=True)
        (path / ".grip" / "state" / "review-allocations").write_text("x")
        refusal = "review allocation path is not a directory"
    res = RUNNER.invoke(gr2_app.app, ["review", "lanes", str(path)])
    assert res.exit_code == 2, res.output
    assert refusal in res.output, res.output
    if case != "allocations-a-file":
        listed = RUNNER.invoke(gr2_app.app, ["review", "list", str(path)])
        assert listed.exit_code == 2 and refusal in listed.output, listed.output


def test_r13_a_target_under_a_symlink_loop_lists_and_the_others_still_list(tmp_path: Path) -> None:
    """On 3.11 and 3.12 resolve() raises RuntimeError on a loop (3.13 raises nothing); CI runs gr2 on 3.11."""
    ws, _, _, lane1, lane2 = _open_two(tmp_path)
    loop = tmp_path / "loop"
    loop.symlink_to(loop)
    record = _foreign_record(ws, lane1, str(loop / "lane"))
    rows = _rows(ws)
    assert [r["record"] for r in rows].count(record.name) == 1, rows
    by = _by_target(rows)
    assert {by[str(lane1.resolve())]["status"], by[str(lane2.resolve())]["status"]} == {"LIVE"}
    assert len(rows) == 3


@pytest.mark.skipif(sys.platform == "win32" or (hasattr(os, "geteuid") and os.geteuid() == 0),
                    reason="mode 000 does not refuse a read on Windows or to root")
@pytest.mark.parametrize("shut", ["review-allocations", "state", "grip", "review-allocations-readable"])
def test_r14_an_allocation_directory_the_user_cannot_read_refuses_rc_2(tmp_path: Path, shut: str) -> None:
    ws = tmp_path / "w"
    alloc = ws / ".grip" / "state" / "review-allocations"
    alloc.mkdir(parents=True)
    (alloc / ("0" * 64 + ".json")).write_text("{}")
    closed = {"review-allocations": alloc, "state": alloc.parent, "grip": alloc.parent.parent,
              "review-allocations-readable": alloc}[shut]
    # readable but not searchable: the names list, but no record can be stat'ed, so it must not read as no lanes
    os.chmod(closed, 0o400 if shut == "review-allocations-readable" else 0)
    try:
        res = RUNNER.invoke(gr2_app.app, ["review", "lanes", str(ws)])
    finally:
        os.chmod(closed, 0o700)
    assert res.exit_code == 2, res.output
    assert "cannot read review allocation directory" in res.output, res.output


def test_r9_lanes_is_hidden_plumbing(tmp_path: Path) -> None:
    plain = RUNNER.invoke(gr2_app.app, ["review", "--help"])
    assert plain.exit_code == 0
    assert "lanes" not in plain.stdout.split(), plain.stdout
    every = RUNNER.invoke(gr2_app.app, ["help", "-a"])
    assert every.exit_code == 0
    assert "  gr2 review lanes " in every.stdout, every.stdout
