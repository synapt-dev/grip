"""A review the remote advertises but can no longer serve (its oid pruned) does not hide the others.

The tie reads every review on a sibling's remote in one fetch by id. When one oid is gone that fetch fails whole, so the
tie falls back to one fetch per review: a review that still reads and names the pin ties it, as the review-by-review
read did before. When none does, the refusal names the ref(s) whose oid failed and prints git's first fatal or error
line once. Any other batch failure refuses with it, after that one fetch."""
from __future__ import annotations

import os
import shlex
import subprocess

import pytest

from gr2.python_cli import merge_gate
from tests.test_declared_set_pins import _move_beta, _refusal
from tests.test_declared_sets import merge
from tests.test_review_update import run_printed
from tests.test_declared_sets import PASS, record, untouched, world  # noqa: F401  (fixtures)
from tests.git_capability_helper import skip_as_root

PRUNED = "refs/dev.synapt.grip/__reviews__/zz-pruned"
GONE = "0" * 39 + "1"  # sorts before every real oid, so the per-review read meets it first


def _plant_pruned(world, ref=PRUNED):
    """beta's remote advertises a review whose objects it no longer has (a ref file written by hand)."""
    remote = world["members"]["beta"]["remote"]
    path = remote / ref
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(GONE + "\n")
    shown = subprocess.run(["git", "ls-remote", str(remote), ref], capture_output=True, text=True).stdout
    assert shown.split() == [GONE, ref], shown  # was there: the remote advertises it


def test_a_pruned_review_does_not_block_a_pin_another_review_names(world):
    assert record(world, PASS)["result"] == "pass"
    _plant_pruned(world)  # after the record: a push to a remote with a broken ref fails on its own

    code, receipt = merge(world, "alpha")

    assert code == merge_gate.EXIT_MERGED, receipt


def test_a_pruned_review_with_no_other_match_refuses_naming_the_ref_and_git_once(world):
    moved = _move_beta(world, push=True)
    _plant_pruned(world)  # after the record, as above

    code, why, receipt = _refusal(world)

    assert code == merge_gate.EXIT_REFUSED, receipt
    assert why.startswith(f"declared_set_pin_unmeasured: beta's pin {moved[:12]} "), why
    assert PRUNED in why, why
    assert why.count("not our ref") == 1 and "\n" not in why and "\\n" not in why, why  # git's fatal line, once
    assert untouched(world)


def test_a_pruned_review_ref_with_a_bidi_override_is_printed_escaped(world):
    moved = _move_beta(world, push=True)
    _plant_pruned(world, PRUNED + "\u202e")

    code, why, receipt = _refusal(world)

    assert code == merge_gate.EXIT_REFUSED, receipt
    assert "\u202e" not in why and "zz-pruned\\u202e" in why, why
    assert untouched(world)


def _reviews(remote):
    out = subprocess.run(["git", "-C", str(remote), "for-each-ref", "--format=%(objectname) %(refname)",
                          "refs/dev.synapt.grip/__reviews__/"], capture_output=True, text=True, check=True).stdout
    return [line.split(" ", 1) for line in out.splitlines()]


def _review_fetches(monkeypatch, oids):
    """Every fetch the gate makes that asks for a review oid."""
    calls, real = [], merge_gate._git

    def spy(repo, *args, **kw):
        if args[:1] == ("fetch",) and set(args) & oids:
            calls.append(args)
        return real(repo, *args, **kw)
    monkeypatch.setattr(merge_gate, "_git", spy)
    return calls


NOT_SERVED = "git fetch --no-tags: fatal: remote error: upload-pack: not our ref {oid}"
WARNED = ("git fetch --no-tags: warning: unable to access './objects/info/alternates': Permission denied\n"
          "error: unable to open object pack directory: ./objects/pack: Permission denied")
CORRUPT = ("git fetch --no-tags: fatal: loose object {oid} (stored in ./objects/xx/yy) is corrupt\n"
           "fatal: the remote end hung up unexpectedly")


def _failing_review_fetches(monkeypatch, oids, batch, each):
    """Every fetch that asks for a review oid fails in git's words (the same "<command>: <stderr>" shape _git raises):
    the first (the batch) with `batch`, each later one (one per review) with `each`. Other git calls run for real."""
    calls, real = [], merge_gate._git

    def spy(repo, *args, **kw):
        asked = sorted(set(args) & oids)
        if args[:1] == ("fetch",) and asked:
            calls.append(args)
            raise RuntimeError((batch if len(calls) == 1 else each).format(oid=asked[0]))
        return real(repo, *args, **kw)
    monkeypatch.setattr(merge_gate, "_git", spy)
    return calls


def test_a_warning_before_git_s_error_prints_the_error_line(world, monkeypatch):
    moved = _move_beta(world, push=True)
    oids = {oid for oid, _ in _reviews(world["members"]["beta"]["remote"])}
    _failing_review_fetches(monkeypatch, oids, NOT_SERVED, WARNED)  # every per-review fetch warns first, then errors

    code, why, receipt = _refusal(world)

    assert code == merge_gate.EXIT_REFUSED, receipt
    assert why.startswith(f"declared_set_pin_unmeasured: beta's pin {moved[:12]} is named by no review"), why
    assert why.endswith(": git fetch --no-tags: error: unable to open object pack directory: ./objects/pack: "
                        "Permission denied"), why
    assert "warning:" not in why, why


def test_a_batch_failure_without_an_unserved_oid_refuses_with_it_and_reads_no_review_alone(world, monkeypatch):
    moved = _move_beta(world, push=True)
    oids = {oid for oid, _ in _reviews(world["members"]["beta"]["remote"])}
    calls = _failing_review_fetches(monkeypatch, oids, CORRUPT, WARNED)

    code, why, receipt = _refusal(world)

    assert code == merge_gate.EXIT_REFUSED, receipt
    assert why.startswith(f"declared_set_pin_unmeasured: beta's pin {moved[:12]} could not be read from its remote: "), why
    assert len(calls) == 1, calls  # the batch alone: no per-review fetch


def test_a_pruned_review_reads_the_others_one_by_one(world, monkeypatch):
    assert record(world, PASS)["result"] == "pass"
    remote = world["members"]["beta"]["remote"]
    _plant_pruned(world)
    oids = {oid for oid, _ in _reviews(remote)}
    calls = _review_fetches(monkeypatch, oids)

    code, receipt = merge(world, "alpha")

    assert code == merge_gate.EXIT_MERGED, receipt
    assert len(calls) == 1 + len(oids), calls  # the batch, then one per review


def test_any_other_batch_failure_refuses_with_it_after_one_fetch(world, monkeypatch):
    skip_as_root()
    moved = _move_beta(world, push=True)
    beta = world["members"]["beta"]
    oids = {oid for oid, _ in _reviews(beta["remote"])}
    calls = _review_fetches(monkeypatch, oids)
    store = beta["repo"] / ".git" / "objects"
    dirs = [store, *sorted(p for p in store.rglob("*") if p.is_dir())]
    for d in dirs:  # this clone cannot write what it fetches: not one review's fault
        os.chmod(d, 0o555)
    try:
        code, why, receipt = _refusal(world)
    finally:
        for d in dirs:
            os.chmod(d, 0o755)

    assert code == merge_gate.EXIT_REFUSED, receipt
    assert why.startswith(f"declared_set_pin_unmeasured: beta's pin {moved[:12]} could not be read from its remote: "
                          "git fetch --no-tags: "), why
    assert len(calls) == 1, calls


IMPOSTOR = "refs/foo/refs/dev.synapt.grip/__reviews__/zz"


def test_a_ref_that_only_ends_like_a_review_is_not_taken_for_one(world):
    assert record(world, PASS)["result"] == "pass"
    remote = world["members"]["beta"]["remote"]
    for oid, ref in _reviews(remote):  # the only review naming the pin now lives under another prefix
        subprocess.run(["git", "-C", str(remote), "update-ref", IMPOSTOR, oid], check=True)
        subprocess.run(["git", "-C", str(remote), "update-ref", "-d", ref], check=True)
    assert _reviews(remote) == []

    code, why, receipt = _refusal(world)

    assert code == merge_gate.EXIT_REFUSED, receipt
    assert why.startswith("declared_set_pin_unreviewed: beta is pinned at "), why


def test_a_ref_ending_like_a_real_review_does_not_drop_it(world):
    assert record(world, PASS)["result"] == "pass"
    remote = world["members"]["beta"]["remote"]
    (_, ref), = _reviews(remote)
    _plant_pruned(world, "refs/foo/" + ref)  # same tail as the real review, an oid the remote cannot serve

    code, receipt = merge(world, "alpha")

    assert code == merge_gate.EXIT_MERGED, receipt


def _retract_after_scan(monkeypatch, remote, to=None, only=None):
    """Between the gate's scan and its fetch, the review ref (or just `only`) is deleted (objects kept) or moved to
    `to`."""
    real, done = merge_gate._git, []

    def spy(repo, *args, **kw):
        if args[:1] == ("fetch",) and not done and set(args) & {oid for oid, _ in _reviews(remote)}:
            for oid, ref in [(oid, ref) for oid, ref in _reviews(remote) if only in (None, ref)]:
                subprocess.run(["git", "-C", str(remote), "update-ref", *((ref, to) if to else ("-d", ref))], check=True)
                done.append((oid, ref))
        return real(repo, *args, **kw)
    monkeypatch.setattr(merge_gate, "_git", spy)
    return done


def test_a_review_deleted_after_the_scan_with_its_objects_kept_is_not_counted(world, monkeypatch):
    assert record(world, PASS)["result"] == "pass"
    remote = world["members"]["beta"]["remote"]
    done = _retract_after_scan(monkeypatch, remote)

    code, why, receipt = _refusal(world)

    assert len(done) == 1 and _reviews(remote) == [], done
    subprocess.run(["git", "-C", str(remote), "cat-file", "-e", done[0][0]], check=True)  # objects kept
    assert code == merge_gate.EXIT_REFUSED, receipt
    assert why.startswith("declared_set_pin_unreviewed: beta is pinned at "), why
    assert "retracted" in why and done[0][1] in why, why
    assert untouched(world)


def test_a_review_moved_after_the_scan_is_not_counted_for_the_old_oid(world, monkeypatch):
    assert record(world, PASS)["result"] == "pass"
    remote = world["members"]["beta"]["remote"]
    elsewhere = subprocess.run(["git", "-C", str(remote), "rev-parse", "refs/heads/main"],
                               capture_output=True, text=True, check=True).stdout.strip()
    done = _retract_after_scan(monkeypatch, remote, to=elsewhere)

    code, why, receipt = _refusal(world)

    assert [ref for _, ref in done] == [ref for _, ref in _reviews(remote)] and done[0][0] != elsewhere, done
    assert code == merge_gate.EXIT_REFUSED, receipt
    assert why.startswith("declared_set_pin_unreviewed: beta is pinned at ") and done[0][1] in why, why
    assert untouched(world)


def _git_out(repo, *args):
    return subprocess.run(["git", "-C", str(repo), *args], capture_output=True, text=True, check=True).stdout.strip()


def test_one_of_two_reviews_retracted_after_the_scan_still_ties_by_the_other(world, monkeypatch):
    assert record(world, PASS)["result"] == "pass"
    remote = world["members"]["beta"]["remote"]
    (oid, ref), = _reviews(remote)
    second = ref + "-again"  # a second review naming the same pin, sorting after the first
    subprocess.run(["git", "-C", str(remote), "update-ref", second, oid], check=True)
    done = _retract_after_scan(monkeypatch, remote, only=ref)

    code, receipt = merge(world, "alpha")

    assert done == [(oid, ref)] and _reviews(remote) == [[oid, second]], done
    assert code == merge_gate.EXIT_MERGED, receipt


def test_a_review_republished_after_the_scan_with_the_same_content_still_ties(world, monkeypatch):
    assert record(world, PASS)["result"] == "pass"
    remote = world["members"]["beta"]["remote"]
    (oid, ref), = _reviews(remote)
    again = _git_out(remote, "commit-tree", f"{oid}^{{tree}}", "-m", "re-published")  # new oid, same content
    done = _retract_after_scan(monkeypatch, remote, to=again)

    code, receipt = merge(world, "alpha")

    assert done == [(oid, ref)] and _reviews(remote) == [[again, ref]] and again != oid, done
    assert code == merge_gate.EXIT_MERGED, receipt


def _next(receipt):
    return receipt["members"][0].get("next") or ""


def test_a_retracted_pin_prints_the_publish_of_the_sibling_review_and_it_runs_as_printed(world, monkeypatch):
    assert record(world, PASS)["result"] == "pass"
    beta, real = world["members"]["beta"], merge_gate._git
    _retract_after_scan(monkeypatch, beta["remote"])

    code, why, receipt = _refusal(world)

    assert code == merge_gate.EXIT_REFUSED and "retracted" in why, receipt
    line = _next(receipt)
    assert line == f"next: gr2 review publish {world['author']} {beta['review']} --remote {beta['remote']}", line
    monkeypatch.setattr(merge_gate, "_git", real)  # the retraction is over
    assert run_printed(line, world["author"]) == 0, line
    code, receipt = merge(world, "alpha")
    assert code == merge_gate.EXIT_MERGED, receipt  # the publish was the answer


def test_a_never_named_pin_prints_the_publish_of_the_sibling_review_and_it_runs_as_printed(world):
    assert record(world, PASS)["result"] == "pass"
    beta = world["members"]["beta"]
    for _, ref in _reviews(beta["remote"]):  # beta's review never reached its remote
        subprocess.run(["git", "-C", str(beta["remote"]), "update-ref", "-d", ref], check=True)

    code, why, receipt = _refusal(world)

    assert code == merge_gate.EXIT_REFUSED and " nor named by a review published on its remote" in why, receipt
    line = _next(receipt)
    assert line == f"next: gr2 review publish {world['author']} {beta['review']} --remote {beta['remote']}", line
    assert run_printed(line, world["author"]) == 0, line
    assert merge(world, "alpha")[0] == merge_gate.EXIT_MERGED


def test_with_no_review_of_the_pin_here_the_line_pins_one_and_runs_as_printed(world):
    _move_beta(world, push=True)
    beta = world["members"]["beta"]

    code, why, receipt = _refusal(world)

    assert code == merge_gate.EXIT_REFUSED and why.startswith("declared_set_pin_unreviewed: beta "), receipt
    line = _next(receipt)
    assert line.startswith("next: gr2 review pin "), line  # an action, not a line that only echoes the gap
    argv = shlex.split(line.removeprefix("next: "))
    assert argv[:3] == ["gr2", "review", "pin"] and "log" not in argv and "<" not in line, line
    assert run_printed(line, world["author"]) == 0, line
    code, why, receipt = _refusal(world)  # the pin is here now: the next line publishes it
    assert _next(receipt).startswith("next: gr2 review publish "), receipt
    assert run_printed(_next(receipt), world["author"]) == 0, receipt
    assert merge(world, "alpha")[0] == merge_gate.EXIT_MERGED

    found = {"beta": {"review": None, "remote": str(beta["remote"]), "path": str(beta["repo"]), "base": None,
                      "ref": "refs/heads/main", "member_path": "beta", "pin": beta["head"]}}
    gap = merge_gate.next_steps.merge_row(why, workspace=str(world["author"]), review="gr:abc", remote="/r.git",
                                          path="/ws/m", head="h", checks=("test",), siblings=found)
    assert gap.startswith("note: ") and "next:" not in gap and "gr2 review pin needs" in gap, gap


@pytest.mark.parametrize("odd", ["it's a remote.git", 'say "hi" remote.git'])
def test_a_remote_with_a_space_or_a_quote_still_runs_as_printed(world, tmp_path, odd):
    beta = world["members"]["beta"]
    remote = tmp_path / odd
    subprocess.run(["git", "clone", "-q", "--bare", str(beta["remote"]), str(remote)], check=True)
    why = (f"declared_set_pin_unreviewed: beta is pinned at {beta['head'][:12]}, which is neither merged into main nor "
           "named by a review published on its remote")
    found = {"beta": {"review": beta["review"], "remote": str(remote), "path": str(beta["repo"])}}
    line = merge_gate.next_steps.merge_row(why, workspace=str(world["author"]), review="gr:abc", remote="/r.git",
                                           path="/ws/m", head="h", checks=("test",), siblings=found)
    assert shlex.split(line.removeprefix("next: "))[-3:] == [beta["review"], "--remote", str(remote)], line
    assert run_printed(line, world["author"]) == 0, line
    assert [ref for _, ref in _reviews(remote)] and beta["review"].removeprefix("gr:") in str(_reviews(remote)), line

    found["beta"].update(review=None, base=beta["base"], ref="refs/heads/main", member_path="beta", pin=beta["head"])
    pin = merge_gate.next_steps.merge_row(why, workspace=str(world["author"]), review="gr:abc", remote="/r.git",
                                          path="/ws/m", head="h", checks=("test",), siblings=found)
    assert shlex.split(pin.removeprefix("next: "))[7] == str(remote), pin  # the pin line with the same remote
    assert run_printed(pin, world["author"]) == 0, pin
