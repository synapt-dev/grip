"""`review open` at a full root (`store init --mode full`, members added by `gr2 add`) opens the root's one pinned review:
the bind lives in the root's own git dir (spec 13.5 item 8), so `open` reads it from there and reconstructs every pinned
member into the lane beside the root, as it does at a native root.

Written by the author of the change (not by an independent reader). Each row names what must make it go red:
  * open refuses a full root before it reads the bind (the not_initialized sentence)  -> the pin-then-open row
  * the lane carries a member at its base, not its pinned head                         -> the pin-then-open row
  * open writes grip.toml or .grip/ into the root's work tree                           -> the pin-then-open row
"""
from __future__ import annotations

from pathlib import Path

from tests.test_full_root_declared_sets import MEMBERS, full  # noqa: F401
from tests.test_griplink_cli import git, gr2
from tests.test_review_pin_full_root import _ahead, _bound, _out


def test_full_root_pin_then_open_reconstructs_every_member_at_its_head(full, monkeypatch):
    root = full["root"]
    heads = {m: _ahead(root, m) for m in MEMBERS}
    pinned = gr2(root, monkeypatch, "review", "pin")
    _bound(pinned, _out(pinned), root)

    r = gr2(root, monkeypatch, "review", "open", ".")
    out = _out(r)
    assert r.exit_code == 0, out
    assert "does not read a full-mode root yet" not in out, out
    assert "not_initialized" not in out, out
    lanes = [p for p in (root.parent / f"{root.name}.review").iterdir() if p.is_dir()]
    assert len(lanes) == 1, lanes
    for m in MEMBERS:
        assert f"{m}: lane=" in out and "tree_match=True" in out, out
        lane = lanes[0] / m
        want = git(root / m, "rev-parse", f"{heads[m]}^{{tree}}")
        assert git(lane, "rev-parse", "HEAD^{tree}") == want, (m, out)
    assert not (root / "grip.toml").exists() and not (root / ".grip").exists()
