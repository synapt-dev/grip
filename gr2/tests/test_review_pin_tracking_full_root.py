"""`review pin` at a full root takes each member's base from its remote-tracking tip, and names a carried member.

Spec 13.5 item 10(c): at a griplink root pin's base for a member is the member's remote-tracking tip
on its branch (13.8 q3, main when `.gitmodules` names none), read with no network, never the root's pin, because promote
moves the pin; and a member whose change is still carried on the root (its STOOK chain, 13.1) is refused by name with
`gr2 promote <m>` as the step, read from the chain and never from "no member commit".

Written by the author of the change (not by an independent reader). Each row names what must make it go red:
  * carried is read from "checkout at the pin" instead of the chain     -> the carried row and the edits-only row
  * the base is the root's pin                                           -> promote-then-pin, two promotes, stale tip
  * a missing tracking ref is read as "nothing to pin"                    -> the no-tracking-ref row
  * a diverged tip is read as "nothing to pin" with no step               -> the diverged row
  * a stale tip's bind refusal prints no step                             -> the stale-tip row
  * a "-" branch line reaches a printed fetch step                        -> the option-shaped row
  * pin reads "." other than as the root's branch                          -> the "." row
  * a lookalike ref answers for a missing tracking ref                     -> the lookalike-tag row
  * the printed fetch step drops the quote on the branch                   -> the shell-text branch row
  * a carried path is read as a pathspec, so another file answers for it -> the pathspec-magic row
  * a change that only deletes a member file is read as not carried       -> the deletion-only row
  * a deleted path's failed or expired ls-tree is read as "gone"         -> the no-answer row
  * the stale-tip step drops the quote on the branch                      -> the stale-tip shell-text row
  * the printed promote-again step does not complete                      -> the two walk rows
"""
from __future__ import annotations

import subprocess
from pathlib import Path

from tests.test_full_root_declared_sets import full  # noqa: F401
from tests.test_griplink_cli import git, gr2
from tests.test_review_pin_full_root import _ahead, _checkout, _out, _reviews

CHAIN = "refs/dev.synapt.grip/__members__/api/STOOK"
TRACK = "refs/remotes/origin/main"
EMPTY_TREE = "4b825dc642cb6eb9a060e54bf8d69288fbee4904"  # git's empty tree, which every repository holds


def _carry(root: Path, monkeypatch, text: str) -> None:
    """A change to api made and committed at the root (`gr2 commit -a`): carried on api's STOOK chain, not promoted."""
    with (_checkout(root, "api") / "api.txt").open("a") as fh:
        fh.write(text)
    r = gr2(root, monkeypatch, "commit", "-a", "-m", f"carry {text.strip()}")
    assert r.exit_code == 0, _out(r)
    assert git(root, "rev-parse", "-q", "--verify", CHAIN), "control: the chain exists after commit -a"


def _promote(root: Path, monkeypatch) -> str:
    r = gr2(root, monkeypatch, "promote", "api")
    assert r.exit_code == 0, _out(r)
    assert subprocess.run(["git", "-C", str(root), "rev-parse", "-q", "--verify", CHAIN],
                          capture_output=True).returncode != 0, "control: promote deletes the chain"
    return git(_checkout(root, "api"), "rev-parse", "HEAD")


def _move_remote(full: dict) -> str:
    """Another desk pushes one commit to api's remote; returns it."""
    other = full["tmp"] / "other-api"
    git(full["tmp"], "clone", "-q", str(full["urls"]["api"]), str(other))
    (other / "elsewhere.txt").write_text("elsewhere\n")
    git(other, "add", "elsewhere.txt")
    git(other, "commit", "-q", "-m", "elsewhere")
    git(other, "push", "-q", "origin", "HEAD:main")
    return git(other, "rev-parse", "HEAD")


def test_carried_member_is_refused_by_name_with_promote_and_nothing_is_bound(full, monkeypatch):
    root = full["root"]
    _carry(root, monkeypatch, "carried\n")
    r = gr2(root, monkeypatch, "review", "pin")
    out = _out(r)
    assert r.exit_code != 0, out
    assert "nothing to pin: api carries a change on the root that is not yet a member commit" in out, out
    assert "Run `gr2 promote api`, then pin again" in out, out
    assert "Commit in a member's checkout" not in out, out
    assert _reviews(root) == []


def test_a_carried_change_that_only_deletes_a_file_is_refused_with_promote(full, monkeypatch):
    """carried()'s deleted-path branch: a change carried on the root that only deletes api.txt has an empty overlay,
    so only the deleted-path read can name it carried. Without it pin still binds nothing, but loses the promote step."""
    root = full["root"]
    (_checkout(root, "api") / "api.txt").unlink()
    r = gr2(root, monkeypatch, "commit", "-a", "-m", "carry a deletion")
    assert r.exit_code == 0, _out(r)
    assert git(root, "rev-parse", "-q", "--verify", CHAIN), "control: the chain exists after commit -a"
    r = gr2(root, monkeypatch, "review", "pin")
    out = _out(r)
    assert r.exit_code != 0, out
    assert "nothing to pin: api carries a change on the root that is not yet a member commit" in out, out
    assert "Run `gr2 promote api`, then pin again" in out, out
    assert _reviews(root) == []


def test_a_deleted_path_whose_ls_tree_gives_no_answer_reads_as_carried(full, monkeypatch):
    """carried()'s deleted-path arm answers "carried" when git gives no answer, as its changed-path arm does. The
    head here holds no api.txt, so where git answers the deletion is held; a bounded read that expired (rc 124, empty
    stdout) or failed is not "the path is gone", and reading it so would let a publish go without the change."""
    from gr2.python_cli import gitops, griplink

    root = full["root"]
    checkout = _checkout(root, "api")
    (checkout / "api.txt").unlink()
    r = gr2(root, monkeypatch, "commit", "-a", "-m", "carry a deletion")
    assert r.exit_code == 0, _out(r)
    assert git(root, "rev-parse", "-q", "--verify", CHAIN), "control: the chain exists after commit -a"
    gone = git(checkout, "-c", "user.email=f@example.com", "-c", "user.name=F", "commit-tree", EMPTY_TREE, "-m", "no api.txt")
    assert git(checkout, "ls-tree", gone, "--", "api.txt") == "", "control: the head holds no api.txt"
    assert griplink.carried(root, "api", checkout, gone) is False, "control: git answers and the path is absent"

    real = gitops.git

    def no_answer(cwd, *args, **kw):
        if args[:2] == ("--literal-pathspecs", "ls-tree") and gone in args:
            return subprocess.CompletedProcess(args, 124, "", "")
        return real(cwd, *args, **kw)

    monkeypatch.setattr(gitops, "git", no_answer)
    assert griplink.carried(root, "api", checkout, gone) is True


def test_edits_only_with_no_chain_keep_the_commit_in_the_checkout_text(full, monkeypatch):
    """One row each way for carried. An edit in api's checkout, never committed at the root, makes
    no chain, so pin keeps its old step."""
    root = full["root"]
    (_checkout(root, "api") / "api.txt").write_text("edited, not committed\n")
    assert subprocess.run(["git", "-C", str(root), "rev-parse", "-q", "--verify", CHAIN],
                          capture_output=True).returncode != 0, "control: no chain"
    r = gr2(root, monkeypatch, "review", "pin")
    out = _out(r)
    assert r.exit_code != 0, out
    assert "Commit in a member's checkout first" in out, out
    assert "gr2 promote" not in out, out
    assert _reviews(root) == []


def test_promote_then_pin_lands_the_review_on_the_tracking_tip(full, monkeypatch):
    root = full["root"]
    tip = git(_checkout(root, "api"), "rev-parse", TRACK)
    _carry(root, monkeypatch, "carried\n")
    head = _promote(root, monkeypatch)
    pin = git(root, "ls-tree", "HEAD", "--", git(root, "config", "--blob", "HEAD:.gitmodules", "--get",
                                                  "submodule.api.path")).split()[2]
    assert pin == head, "control: promote moved the root's pin to the promoted commit"
    r = gr2(root, monkeypatch, "review", "pin")
    out = _out(r)
    assert r.exit_code == 0, out
    assert f"pin api {tip[:12]}..{head[:12]} (its checkout is ahead of its remote-tracking tip origin/main)" in out, out
    assert len(_reviews(root)) == 1


def test_two_promotes_never_pushed_are_both_in_the_review(full, monkeypatch):
    """The review holds every commit between the tip and the pin, which is what push will
    send; not a leak."""
    root = full["root"]
    tip = git(_checkout(root, "api"), "rev-parse", TRACK)
    _carry(root, monkeypatch, "one\n")
    _promote(root, monkeypatch)
    _carry(root, monkeypatch, "two\n")
    head = _promote(root, monkeypatch)
    assert git(_checkout(root, "api"), "rev-list", "--count", f"{tip}..{head}") == "2"
    r = gr2(root, monkeypatch, "review", "pin")
    out = _out(r)
    assert r.exit_code == 0, out
    assert f"pin api {tip[:12]}..{head[:12]}" in out, out


def test_no_tracking_ref_refuses_by_name_with_the_fetch_step(full, monkeypatch):
    root = full["root"]
    _carry(root, monkeypatch, "carried\n")
    _promote(root, monkeypatch)
    checkout = _checkout(root, "api")
    git(checkout, "update-ref", "-d", TRACK)
    r = gr2(root, monkeypatch, "review", "pin")
    out = _out(r)
    assert r.exit_code != 0, out
    # The checkout path wraps across lines in the usage panel, so the row reads both ends of the step around it.
    assert f"api (no remote-tracking ref {TRACK} in its checkout; git -C " in out, out
    assert "fetch origin main, then pin again)" in out, out
    assert str(checkout.name) in out, out
    assert _reviews(root) == []


def test_a_stale_tracking_tip_refuses_base_not_live_head_and_names_the_fetch(full, monkeypatch):
    """The bind's live-head check stands, so a tip the remote has left refuses and nothing is
    bound; at a griplink root the refusal names the step: fetch the member, then promote again onto the moved tip,
    then pin again."""
    root = full["root"]
    tip = git(_checkout(root, "api"), "rev-parse", TRACK)
    _carry(root, monkeypatch, "carried\n")
    head = _promote(root, monkeypatch)
    moved = _move_remote(full)
    r = gr2(root, monkeypatch, "review", "pin")
    out = _out(r)
    assert r.exit_code == 2, out
    assert f"pin api {tip[:12]}..{head[:12]}" in out, out
    assert f"refused: base_not_live_head: expected '{tip}', observed '{moved}'" in out, out
    assert "next: the member remote moved past api's remote-tracking tip; git -C " in out, out
    assert "fetch origin main, then gr2 promote api again onto the moved tip (for commits of your own on a branch: " in out
    assert " rebase origin/main), then pin again" in out, out
    assert _reviews(root) == []


def test_a_tip_fetched_after_the_remote_moved_names_promote_again(full, monkeypatch):
    """A tip that is not an ancestor of the checkout is neither behind nor "not ahead";
    the step is the one push prints for the same state."""
    root = full["root"]
    _carry(root, monkeypatch, "carried\n")
    _promote(root, monkeypatch)
    _move_remote(full)
    git(_checkout(root, "api"), "fetch", "-q", "origin")
    r = gr2(root, monkeypatch, "review", "pin")
    out = _out(r)
    assert r.exit_code != 0, out
    assert (f"api (its remote-tracking tip {TRACK} is not an ancestor of its checkout: if the member remote moved after "
            "a promote, gr2 promote api again onto the moved tip, then pin;") in out, out
    assert _reviews(root) == []


def _branch_line(root: Path, value: str) -> None:
    """Commit a `branch` line for api in the root's .gitmodules, as another desk's push would bring it."""
    git(root, "config", "-f", ".gitmodules", "submodule.api.branch", value)
    git(root, "add", ".gitmodules")
    git(root, "commit", "-q", "-m", f"api branch {value!r}")


def test_an_option_shaped_branch_line_refuses_by_name_and_prints_no_command(full, monkeypatch):
    """A .gitmodules branch line is outside input. One that starts with "-" must never reach a printed step, where
    pasting the step would run it as an option of git fetch; it refuses by member and no fetch step is printed."""
    root = full["root"]
    marker = full["tmp"] / "PWNED"
    hostile = f"--upload-pack=touch {marker}; git-upload-pack"
    _branch_line(root, hostile)
    r = gr2(root, monkeypatch, "review", "pin")
    out = _out(r)
    assert r.exit_code != 0, out
    assert "api (its .gitmodules branch line" in out, out
    assert "is not a branch name; nothing was pinned. next: fix submodule.api.branch in .gitmodules" in out, out
    assert "fetch origin" not in out, out
    assert not marker.exists()
    assert _reviews(root) == []


def test_a_dot_branch_line_reads_as_the_root_branch(full, monkeypatch):
    """git reads "." as the root's own branch, and so does griplink.member_branch, the one reader pin shares with
    promote and push: the base is the tracking tip of the root's branch (main here)."""
    root = full["root"]
    _branch_line(root, ".")
    tip = git(_checkout(root, "api"), "rev-parse", TRACK)
    head = _ahead(root, "api")
    r = gr2(root, monkeypatch, "review", "pin")
    out = _out(r)
    assert r.exit_code == 0, out
    assert f"pin api {tip[:12]}..{head[:12]} (its checkout is ahead of its remote-tracking tip origin/main)" in out, out
    assert "is not a branch name" not in out, out


def test_a_plain_branch_line_with_no_tracking_ref_still_prints_the_fetch_step(full, monkeypatch):
    """Control for the two rows above: a valid line the checkout has not fetched names the fetch, quoted."""
    root = full["root"]
    _branch_line(root, "feature")
    r = gr2(root, monkeypatch, "review", "pin")
    out = _out(r)
    assert r.exit_code != 0, out
    assert "api (no remote-tracking ref refs/remotes/origin/feature in its checkout; git -C " in out, out
    assert "fetch origin feature, then pin again)" in out, out


def test_a_lookalike_tag_never_answers_for_a_missing_tracking_ref(full, monkeypatch):
    """With the tracking ref gone, a tag named refs/remotes/origin/main (stored as refs/tags/refs/remotes/origin/main,
    which a member remote can carry) must not be read as the tracking tip: pin refuses with the fetch step, as with no
    ref at all. rev-parse would resolve that name by git's dwim rules; the exact ref is read instead."""
    root = full["root"]
    checkout = _checkout(root, "api")
    tip = git(checkout, "rev-parse", TRACK)
    _ahead(root, "api")
    git(checkout, "update-ref", "-d", TRACK)
    git(checkout, "tag", TRACK, tip)
    assert git(checkout, "rev-parse", "-q", "--verify", f"{TRACK}^{{commit}}") == tip  # control: the lookalike resolves
    r = gr2(root, monkeypatch, "review", "pin")
    out = _out(r)
    assert r.exit_code != 0, out
    assert f"api (no remote-tracking ref {TRACK} in its checkout; git -C " in out, out
    assert _reviews(root) == []


def test_the_printed_fetch_step_quotes_a_branch_with_shell_text(full, monkeypatch):
    """check-ref-format accepts a$(touch${IFS}<file>); the printed fetch step quotes it, so pasting the step through sh
    fetches a branch by that literal name and runs nothing."""
    from gr2.python_cli import review_members

    root = full["root"]
    marker = full["tmp"] / "PWNED"
    _branch_line(root, f"a$(touch${{IFS}}{marker})")
    monkeypatch.chdir(root)
    choice = review_members.changed_member_rows(root)
    entry = next(e for e in choice.refused if e.startswith("api (no remote-tracking ref"))
    step = entry.split("; ", 1)[1].rsplit(", then pin again)", 1)[0]
    assert step.startswith("git -C ") and " fetch origin " in step, entry
    subprocess.run(["sh", "-c", step], capture_output=True, text=True, cwd=full["tmp"])
    assert not marker.exists(), step


def test_a_carried_path_spelled_as_pathspec_magic_is_never_answered_by_another_file(full, monkeypatch):
    """A carried new file at `:/api.txt` (a directory named `:`) holding the same bytes as api's own api.txt. Read as a
    pathspec, `:/api.txt` is the top-level api.txt, which would say the change is already held and let pin bind
    without it; read literally, the path is absent at the head and the member is refused as carried."""
    root = full["root"]
    co = _checkout(root, "api")
    (co / ":").mkdir()
    (co / ":" / "api.txt").write_bytes((co / "api.txt").read_bytes())
    git(co, "add", "--", ":(literal):/api.txt")
    c = gr2(root, monkeypatch, "commit", "-a", "-m", "carry colon path")
    assert c.exit_code == 0, _out(c)
    assert git(root, "rev-parse", "-q", "--verify", CHAIN), "control: the chain exists after the root commit"
    r = gr2(root, monkeypatch, "review", "pin")
    out = _out(r)
    assert r.exit_code != 0, out
    assert "nothing to pin: api carries a change on the root that is not yet a member commit" in out, out
    assert _reviews(root) == []


def test_the_stale_tip_step_quotes_a_branch_with_shell_text(full):
    """The step printed for base_not_live_head carries the .gitmodules branch; pasting it through sh fetches a branch by
    that literal name and runs nothing."""
    from gr2.python_cli import app as app_module

    marker = full["tmp"] / "PWNED-STALE"
    text = app_module._stale_tracking_step(str(_checkout(full["root"], "api")), f"a$(touch${{IFS}}{marker})", "api")
    step = text.split("; ", 1)[1].split(", then gr2 promote ", 1)[0]
    assert step.startswith("git -C ") and " fetch origin " in step, text
    subprocess.run(["sh", "-c", step], capture_output=True, text=True, cwd=full["tmp"])
    assert not marker.exists(), step


def _promote_again_then_pin(root: Path, monkeypatch, moved: str) -> None:
    """`gr2 promote api` lands the promoted commit on the moved tip, and the next pin binds one review on it."""
    p = gr2(root, monkeypatch, "promote", "api")
    assert p.exit_code == 0, _out(p)
    assert git(_checkout(root, "api"), "rev-parse", "HEAD^@") == moved, _out(p)
    r = gr2(root, monkeypatch, "review", "pin")
    assert r.exit_code == 0, _out(r)
    assert len(_reviews(root)) == 1


def test_the_stale_tip_step_followed_as_printed_binds_one_review(full, monkeypatch):
    """The walk of the printed step: pin refuses base_not_live_head, the printed fetch is run through sh as printed,
    then promote again and pin again bind one review on the moved tip."""
    root = full["root"]
    _carry(root, monkeypatch, "carried\n")
    _promote(root, monkeypatch)
    moved = _move_remote(full)
    r = gr2(root, monkeypatch, "review", "pin")
    assert r.exit_code == 2 and "refused: base_not_live_head" in _out(r), _out(r)
    from gr2.python_cli import app as app_module

    text = app_module._stale_tracking_step(str(_checkout(root, "api")), "main", "api")
    assert text in _out(r), _out(r)
    step = text.split("; ", 1)[1].split(", then gr2 promote ", 1)[0]
    f = subprocess.run(["sh", "-c", step], capture_output=True, text=True, cwd=full["tmp"])
    assert f.returncode == 0, f.stderr
    assert git(_checkout(root, "api"), "rev-parse", TRACK) == moved
    _promote_again_then_pin(root, monkeypatch, moved)


def test_a_member_only_behind_its_tip_is_said_to_be_behind(full, monkeypatch):
    """No commit of its own and nothing promoted: the reason is that, with no step that has nothing to do."""
    root = full["root"]
    _move_remote(full)
    git(_checkout(root, "api"), "fetch", "-q", "origin")
    r = gr2(root, monkeypatch, "review", "pin")
    out = _out(r)
    assert r.exit_code != 0, out
    assert f"api (checkout is behind its remote-tracking tip {TRACK} and has no commit of its own to pin)" in out, out
    assert "gr2 promote api" not in out, out
    assert _reviews(root) == []


def test_a_fetched_moved_tip_then_promote_again_and_pin_binds_one_review(full, monkeypatch):
    """The fetched state: pin names promote again (the tip is not an ancestor of the checkout); doing it binds."""
    root = full["root"]
    _carry(root, monkeypatch, "carried\n")
    _promote(root, monkeypatch)
    moved = _move_remote(full)
    git(_checkout(root, "api"), "fetch", "-q", "origin")
    r = gr2(root, monkeypatch, "review", "pin")
    assert r.exit_code != 0 and "gr2 promote api again onto the moved tip, then pin" in _out(r), _out(r)
    _promote_again_then_pin(root, monkeypatch, moved)
