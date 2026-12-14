"""A `review pin --from-range` carries every byte it needs, so a root that cannot hold a workspace store still pins.

WHY THIS EXISTS (measured on a dev build, 2026-12-12): from an empty scratch root, `review pin
--from-range` refused rc 2 ("Run `gr2 store init .` first ... needs at least one member checkout") and `store init`
refused rc 4 ("no sibling git repositories found to store"), so a reader with only a frozen range had no path to a
review lane. A root whose spec declares a member that is absent refuses `store init` too (rc 4, the member named
ABSENT), so a pin there could not run either. Both refusals ask the root to become a workspace, which a pin from a
range never reads.

The rows pin from each such root and open the pin to tree_match; the control pins from a root that already has a
native store, which works today and must keep working byte for byte.
"""
from __future__ import annotations

from tests.native_root_helper import native_root

import subprocess
from pathlib import Path

from typer.testing import CliRunner

from gr2.python_cli.app import app

runner = CliRunner()


def _git(cwd: Path, *a: str) -> str:
    return subprocess.run(["git", *a], cwd=cwd, capture_output=True, text=True, check=True).stdout


def _range_world(tmp_path: Path) -> dict:
    """A bare origin at BASE, a work clone whose head adds one file, and the range as format-patch wrote it."""
    origin = tmp_path / "alpha.git"
    _git(tmp_path, "init", "-q", "--bare", "-b", "trunk", str(origin))
    work = tmp_path / "work"
    _git(tmp_path, "clone", "-q", str(origin), str(work))
    _git(work, "config", "user.email", "a@e.invalid")
    _git(work, "config", "user.name", "a")
    (work / "f.txt").write_text("base\n")
    _git(work, "add", ".")
    _git(work, "commit", "-q", "-m", "base")
    _git(work, "push", "-q", "origin", "HEAD:trunk")
    base = _git(work, "rev-parse", "HEAD").strip()
    (work / "g.txt").write_text("reviewed\n")
    _git(work, "add", ".")
    _git(work, "commit", "-q", "-m", "add g")
    head = _git(work, "rev-parse", "HEAD").strip()
    rng = tmp_path / "range.patch"
    rng.write_text(_git(work, "format-patch", "--full-index", "--no-signature", "--stdout", f"{base}..{head}"))
    return {"remote": str(origin), "base": base, "head": head, "range": rng}


def _pin(root: Path, w: dict) -> str:
    pinned = runner.invoke(app, ["review", "pin", str(root), "--repo", "alpha", "--remote", w["remote"],
                                 "--base", w["base"], "--head", w["head"], "--ref", "refs/heads/trunk",
                                 "--from-range", str(w["range"])])
    assert pinned.exit_code == 0, pinned.output
    rid = pinned.output.strip().splitlines()[-1]
    assert rid.startswith("gr:"), pinned.output
    return rid


def _open(lane: Path, root: Path, rid: str, w: dict) -> None:
    opened = runner.invoke(app, ["review", "open", str(root), rid, "--repo", "alpha",
                                 "--lane-dir", str(lane), "--enter"])
    assert opened.exit_code == 0, opened.output
    assert f"bound_head: {w['head']}" in opened.output and "tree_match: True" in opened.output, opened.output


def _pin_and_open(tmp_path: Path, root: Path, w: dict) -> str:
    rid = _pin(root, w)
    _open(tmp_path / "lane", root, rid, w)
    return rid


REVIEW_PREFIX = "refs/dev.synapt.grip/__reviews__/"


def test_from_range_pins_from_an_empty_root(tmp_path: Path) -> None:
    w = _range_world(tmp_path)
    root = tmp_path / "empty"
    root.mkdir()
    assert list(root.iterdir()) == []  # the subject: nothing in the root, no member, no store
    _pin_and_open(tmp_path, root, w)


def test_from_range_pins_from_a_root_declaring_an_absent_member(tmp_path: Path) -> None:
    w = _range_world(tmp_path)
    root = tmp_path / "declared"
    (root / ".grip").mkdir(parents=True)
    (root / ".grip" / "workspace_spec.toml").write_text(
        'workspace_name = "team"\n\n[[repos]]\nname = "gone"\npath = "gr2-playground-gone"\n'
        'url = "git@github.com:synapt-dev/gone.git"\ndefault_branch = "main"\n'
    )
    assert not (root / "gr2-playground-gone").exists()  # the subject: the declared member is absent
    _pin_and_open(tmp_path, root, w)


def test_from_range_still_pins_from_a_native_root(tmp_path: Path) -> None:
    # control: a root that already holds a native store pins and opens today; the change must not move it
    w = _range_world(tmp_path)
    root = tmp_path / "ws"
    (root / ".grip").mkdir(parents=True)
    native_root(root)
    _pin_and_open(tmp_path, root, w)


def test_the_review_only_store_holds_pins_and_nothing_else(tmp_path: Path) -> None:
    # the store's contents: <root>/.grip/review holds pins only; the root itself never becomes a repository
    w = _range_world(tmp_path)
    root = tmp_path / "empty"
    root.mkdir()
    rid = _pin(root, w)
    # what the PIN wrote, read before `review open --enter` adds its own lane records (.grip/state, .grip/events)
    store = root / ".grip" / "review"
    assert store.is_dir(), sorted(p.name for p in root.rglob("*"))
    assert sorted(p.name for p in root.iterdir()) == [".grip"]
    # the pin command's own audit outbox (.grip/events) is not the store; the store is .grip/review, read below
    assert sorted(p.name for p in (root / ".grip").iterdir()) in (["review"], ["events", "review"])
    assert not (root / ".grip" / "state").exists()
    refs = _git(store, "for-each-ref", "--format=%(refname)").split()
    assert refs, "the pin wrote no ref"
    assert all(r.startswith(REVIEW_PREFIX) for r in refs), refs
    _open(tmp_path / "lane", root, rid, w)
    assert not (root / ".git").exists() and not (root / "grip.toml").exists()


def test_a_native_root_never_writes_the_review_only_store(tmp_path: Path) -> None:
    # a root that has its own store pins there, and .grip/review is never made
    w = _range_world(tmp_path)
    root = tmp_path / "ws"
    (root / ".grip").mkdir(parents=True)
    native_root(root)
    _pin_and_open(tmp_path, root, w)
    assert not (root / ".grip" / "review").exists()


def test_a_pin_made_before_store_init_still_opens_after_it(tmp_path: Path) -> None:
    # adoption: an empty root pins, then gains a member and a store; the early pin opens, and a later pin lands in the
    # root's own store (open looks there first)
    w = _range_world(tmp_path)
    root = tmp_path / "grows"
    root.mkdir()
    early = _pin(root, w)
    _git(tmp_path, "clone", "-q", w["remote"], str(root / "alpha"))
    inited = runner.invoke(app, ["store", "init", str(root)])
    assert inited.exit_code == 0, inited.output
    _open(tmp_path / "lane-early", root, early, w)
    late = _pin(root, w)
    _open(tmp_path / "lane-late", root, late, w)
    assert REVIEW_PREFIX in _git(root, "for-each-ref", "--format=%(refname)", REVIEW_PREFIX), "the later pin is not in the root's store"


def test_adoption_never_overwrites_a_pin_the_root_already_holds_with_another_value(tmp_path: Path) -> None:
    # adoption is create-only: a review ref the root's own store already holds with a different value
    # refuses, names both values, and leaves the root's ref as it was
    w = _range_world(tmp_path)
    root = tmp_path / "conflict"
    root.mkdir()
    early = _pin(root, w)
    ref = _git(root / ".grip" / "review", "for-each-ref", "--format=%(refname)", REVIEW_PREFIX).split()[0]
    _git(tmp_path, "clone", "-q", w["remote"], str(root / "alpha"))
    inited = runner.invoke(app, ["store", "init", str(root)])
    assert inited.exit_code == 0, inited.output
    empty_tree = _git(root, "hash-object", "-t", "tree", "-w", "/dev/null").strip()
    planted = subprocess.run(["git", "commit-tree", empty_tree, "-m", "planted"], cwd=root, capture_output=True,
                             text=True, check=True, env={**__import__("os").environ, "GIT_AUTHOR_NAME": "p",
                             "GIT_AUTHOR_EMAIL": "p@e.invalid", "GIT_COMMITTER_NAME": "p",
                             "GIT_COMMITTER_EMAIL": "p@e.invalid"}).stdout.strip()
    _git(root, "update-ref", ref, planted)
    opened = runner.invoke(app, ["review", "open", str(root), early, "--repo", "alpha",
                                 "--lane-dir", str(tmp_path / "lane"), "--enter"])
    assert opened.exit_code != 0, opened.output
    assert "nothing was adopted" in opened.output + str(opened.exception), opened.output
    assert "next:" in opened.output + str(opened.exception), opened.output  # the refusal names a way out
    assert _git(root, "rev-parse", ref).strip() == planted


def test_a_source_pin_at_a_root_holding_the_review_store_still_refuses(tmp_path: Path) -> None:
    # the early return for the review-only store is for readers and range-only writers: a bind that reads a
    # source keeps the refusal it had, at a fresh root and again after a range pin has made .grip/review there
    w = _range_world(tmp_path)
    root = tmp_path / "empty"
    root.mkdir()

    def source_pin():
        return runner.invoke(app, ["review", "pin", str(root), "--repo", "alpha", "--remote", w["remote"],
                                   "--base", w["base"], "--head", w["head"], "--ref", "refs/heads/trunk",
                                   "--source", str(tmp_path / "work")])

    fresh = source_pin()
    assert fresh.exit_code != 0 and "not_initialized" in fresh.output, fresh.output
    _pin(root, w)
    store = root / ".grip" / "review"
    refs = _git(store, "for-each-ref", "--format=%(refname)").split()
    after = source_pin()
    assert after.exit_code != 0 and "not_initialized" in after.output, after.output
    assert _git(store, "for-each-ref", "--format=%(refname)").split() == refs, "the refused pin wrote a ref"


def test_a_refused_range_pin_leaves_no_store_behind(tmp_path: Path) -> None:
    # a pin that refuses after the store check (here: its remote cannot be read) takes back the store it made, so a
    # mistyped run in a directory that is not a workspace leaves nothing, and a later correct pin still works
    w = _range_world(tmp_path)
    root = tmp_path / "empty"
    root.mkdir()
    refused = runner.invoke(app, ["review", "pin", str(root), "--repo", "alpha", "--remote", str(tmp_path / "nowhere.git"),
                                  "--base", w["base"], "--head", w["head"], "--ref", "refs/heads/trunk",
                                  "--from-range", str(w["range"])])
    assert refused.exit_code != 0, refused.output
    left = sorted(p.relative_to(root).as_posix() for p in root.rglob("*") if "events" not in p.parts)
    assert left in ([], [".grip"]) and not (root / ".grip" / "review").exists() and not (root / ".git").exists(), left
    _pin(root, w)
    assert (root / ".grip" / "review").is_dir()


def test_a_pin_made_before_a_full_mode_init_is_adopted_by_it(tmp_path: Path) -> None:
    # `store init --mode full` does not look at .grip/review, so an empty root that took a range pin can become a
    # full-mode root; the early pin is adopted into the root's own .git (create-only), as for a native root
    w = _range_world(tmp_path)
    root = tmp_path / "grows-full"
    root.mkdir()
    early = _pin(root, w)
    inited = runner.invoke(app, ["store", "init", "--mode", "full", str(root)])
    assert inited.exit_code == 0, inited.output
    _open(tmp_path / "lane-early", root, early, w)
    assert REVIEW_PREFIX in _git(root, "for-each-ref", "--format=%(refname)", REVIEW_PREFIX), "the early pin was not adopted"


def _range_pin_args(root: Path, w: dict) -> list[str]:
    return ["review", "pin", str(root), "--repo", "alpha", "--remote", w["remote"], "--base", w["base"],
            "--head", w["head"], "--ref", "refs/heads/trunk", "--from-range", str(w["range"])]


def test_a_range_pin_at_a_root_that_does_not_exist_makes_nothing(tmp_path: Path) -> None:
    # a typo in the root argument refuses as it did before; it does not create the whole path and a store in it
    w = _range_world(tmp_path)
    typo = tmp_path / "typo" / "deeper"
    refused = runner.invoke(app, _range_pin_args(typo, w))
    assert refused.exit_code != 0, refused.output
    assert not (tmp_path / "typo").exists(), sorted(p.name for p in tmp_path.iterdir())


def test_a_range_pin_at_a_root_inside_another_repository_makes_no_store(tmp_path: Path) -> None:
    # a review-only store is a repository under the root, so `store init`'s enclosing-repository refusal applies to it
    w = _range_world(tmp_path)
    parent = tmp_path / "parent"
    parent.mkdir()
    _git(parent, "init", "-q")
    root = parent / "child"
    root.mkdir()
    refused = runner.invoke(app, _range_pin_args(root, w))
    assert refused.exit_code != 0 and "another repository" in refused.output + str(refused.exception), refused.output
    assert not (root / ".grip" / "review").exists(), sorted(p.name for p in root.rglob("*"))
