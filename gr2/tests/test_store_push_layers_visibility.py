"""A full-mode store push carries each member's commits its own upstream lacks (the layer, `layers/<pin>`), so a
private member's unpushed work travels with the root. The push refuses a target that reads public unless the store
declares itself private for that exact address (the declaration of the review-record rule).

First proof, run before any code: a layered pin reaches a public-shaped address, with a host-local push as the control.
"""
from __future__ import annotations

from pathlib import Path

from tests.test_store_full_mode_carrier import _advance
from tests.test_store_git_native_smoke import configure_identity, git, gr2  # noqa: F401  (configure_identity: fixture parity)
from tests.test_store_push_private_record import _declare, _public
from tests.test_store_shadow_s1 import _store


def _layered(tmp_path: Path) -> tuple[Path, Path, str]:
    """A full-mode store whose alpha pin is on no remote (committed, not pushed), and an empty bare root remote."""
    root, origin = _store(tmp_path, "full")
    git(root, "remote", "remove", "origin")  # a first push names its own target with --to
    pin = _advance(root, "alpha", push=False)
    done = gr2(root, "commit", "-m", "alpha only local")
    assert done.returncode == 0, f"{done.stdout}\n{done.stderr}"
    return root, origin, pin


def _layer_paths(bare: Path) -> list[str]:
    """The `layers/<pin>` blobs the bare root's main holds, empty when nothing was pushed."""
    shown = git(bare, "ls-tree", "-r", "--name-only", "refs/heads/main", check=False)
    return [p for p in shown.stdout.splitlines() if "/layers/" in p] if shown.returncode == 0 else []


def test_l0_control_a_host_local_push_carries_the_layer(tmp_path):
    root, origin, pin = _layered(tmp_path)
    result = gr2(root, "push", "--to", str(origin), check=False)
    assert result.returncode == 0, f"{result.stdout}\n{result.stderr}"
    assert any(path.endswith(f"/layers/{pin}") for path in _layer_paths(origin)), _layer_paths(origin)


def test_l1_a_layered_pin_does_not_reach_a_target_that_reads_public(tmp_path):
    root, origin, pin = _layered(tmp_path)
    result = gr2(root, "push", "--to", _public(origin), check=False)
    assert result.returncode == 2, f"{result.returncode}\n{result.stdout}\n{result.stderr}"
    assert "layers" in result.stderr and "visibility" in result.stderr, result.stderr
    assert _layer_paths(origin) == []   # nothing was sent


def test_l2_a_declaration_for_this_exact_address_lets_the_layered_push_go(tmp_path):
    root, origin, pin = _layered(tmp_path)
    _declare(root, _public(origin))
    result = gr2(root, "push", "--to", _public(origin), check=False)
    assert result.returncode == 0, f"{result.stdout}\n{result.stderr}"
    assert any(path.endswith(f"/layers/{pin}") for path in _layer_paths(origin))


def test_l3_recurse_none_does_not_open_the_door(tmp_path):
    root, origin, pin = _layered(tmp_path)
    result = gr2(root, "push", "--to", _public(origin), "--recurse", "none", check=False)
    assert result.returncode == 2, f"{result.returncode}\n{result.stdout}\n{result.stderr}"
    assert "layers" in result.stderr and "visibility" in result.stderr, result.stderr
    assert _layer_paths(origin) == []


def test_l4_a_plain_git_push_is_refused_by_the_hook(tmp_path):
    root, origin, pin = _layered(tmp_path)
    result = git(root, "push", _public(origin), "main", check=False)
    assert result.returncode != 0
    assert "visibility_mismatch" in result.stderr and "layers" in result.stderr, result.stderr  # ours, not a DNS failure
    assert _layer_paths(origin) == []


def test_l5_control_a_store_with_no_layer_still_pushes_to_a_public_shaped_target(tmp_path):
    root, origin = _store(tmp_path, "full")
    git(root, "remote", "remove", "origin")
    result = gr2(root, "push", "--to", _public(origin), check=False)
    assert result.returncode == 0, f"{result.stdout}\n{result.stderr}"
    assert git(origin, "rev-parse", "--verify", "refs/heads/main", check=False).returncode == 0   # it really arrived
    assert _layer_paths(origin) == []
