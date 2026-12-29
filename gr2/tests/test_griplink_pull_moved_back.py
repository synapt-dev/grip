"""gr2 pull when one person moved a member back to an older commit and the other had published on the newer one. The
newer commit holds the older, so taking it brought back what the first person took out, and nobody was told."""
from __future__ import annotations

import re
import shlex
import subprocess
from pathlib import Path

import pytest

from gr2.python_cli import griplink
from gr2.python_cli.griplink import GriplinkRefusal
from tests.test_griplink_pull_onto_a_published_commit import FIFTH, FIRST, LAST, N, _commit, _has, _publish
from tests.test_griplink_step1 import git, world  # noqa: F401  (api and web, pushed once)
from tests.test_griplink_step3 import _read, _state
from tests.test_griplink_two_people_one_file import _nine_lines_in_api

PIN = f"api.griplink/{griplink.PIN}"


def _pin(root: Path) -> str:
    return git(root, "rev-parse", f"HEAD:{PIN}")


def _record(root: Path, commit: str) -> None:
    git(griplink.member_dir(root, "api"), "checkout", "-q", "--detach", commit)
    git(root, "add", PIN)
    git(root, "commit", "-q", "-m", f"api at {commit[:12]}")


def _both_on_the_newer(world) -> tuple[Path, Path, str, str]:
    """Both people stand on api's newer commit, which has the line "one"; the older one is without it."""
    ws, peer = _nine_lines_in_api(world)
    old = _pin(ws)
    _commit(ws, "first line", FIRST)
    _publish(ws)
    griplink.pull(peer)
    assert _pin(peer) == _pin(ws) != old and _has(peer, FIRST)
    return ws, peer, old, _pin(ws)


def _follow(root: Path, said: str, part: str) -> None:
    """Run the git steps the refusal prints, as printed, from the root."""
    first = re.search(r"to take theirs, (git .*?), (git add .*?), (git commit), then gr2 pull", said)
    again = re.search(r"the three git steps again with (\w+), then gr2 push", said)
    assert first and again, said
    steps = list(first.groups())
    if part == "mine":
        steps[0] = re.sub(r"\w+$", again[1], steps[0])
    for step in steps:
        args = shlex.split(step) + (["-q", "-m", "choose"] if step == "git commit" else [])
        subprocess.run(args, cwd=root, check=True, capture_output=True)


@pytest.mark.parametrize("ada", ["only went back", "went back and has a change"])
def test_a_member_the_other_person_moved_back_is_not_brought_forward_by_my_pull(world, ada):
    ws, peer, old, newer = _both_on_the_newer(world)
    _commit(peer, "ben's", LAST)
    griplink.promote(peer, "api")
    _record(ws, old)
    if ada != "only went back":
        _commit(ws, "ada's", FIFTH)
    griplink.push(ws)
    before, mine = _state(peer), _pin(peer)
    with pytest.raises(GriplinkRefusal) as exc:
        griplink.pull(peer)
    said = str(exc.value)
    assert exc.value.code == 3 and f"api: the other side moved it back from {newer[:12]} to {old[:12]}" in said, said
    assert f"you went on to {mine[:12]}" in said and "nothing was pulled" in said, said
    assert _state(peer) == before and _has(peer, FIRST, LAST)


def test_a_member_i_moved_back_is_not_brought_forward_by_my_pull(world):
    ws, peer, old, newer = _both_on_the_newer(world)
    _commit(peer, "ben's", LAST)
    _publish(peer)
    _record(ws, old)
    before = _state(ws)
    with pytest.raises(GriplinkRefusal) as exc:
        griplink.pull(ws)
    said = str(exc.value)
    assert exc.value.code == 3 and f"api: you moved it back from {newer[:12]} to {old[:12]}" in said, said
    assert f"the other side went on to {_pin(peer)[:12]}" in said, said
    assert _state(ws) == before


@pytest.mark.parametrize("choice", ["theirs", "mine"])
@pytest.mark.parametrize("more", [False, True], ids=["all of mine promoted", "a change past it"])
@pytest.mark.parametrize("back", ["they went back", "I went back"])
def test_the_way_on_ends_with_the_chosen_commit_for_both(world, back, more, choice):
    ws, peer, old, newer = _both_on_the_newer(world)
    _commit(peer, "ben's", LAST)
    if back == "they went back":
        me, other = peer, ws
        griplink.promote(peer, "api")
        _record(ws, old)
        griplink.push(ws)
    else:
        me, other = ws, peer
        _publish(peer)
        _record(ws, old)
    mine, theirs = _pin(me), _pin(other)
    if more:
        _commit(me, "past it", FIFTH)
    with pytest.raises(GriplinkRefusal) as exc:
        griplink.pull(me)
    first = "next: put back there what your change changed, gr2 commit -a (make the change again at the end); then to take"
    assert (first in str(exc.value)) is more, str(exc.value)
    if more:
        _commit(me, "put back", (FIFTH[1], FIFTH[0]))
    _follow(me, str(exc.value), "theirs")
    griplink.pull(me)
    assert _pin(me) == theirs
    if choice == "mine":
        _follow(me, str(exc.value), "mine")
    if more:
        _commit(me, "past it, again", FIFTH)
    griplink.push(me, push_members=True)
    griplink.pull(other)
    kept = theirs if choice == "theirs" else mine
    assert (_pin(me), _pin(other)) == (kept, kept)
    assert _read(me, "api", N) == _read(other, "api", N)
    assert ("one" in _read(me, "api", N).split()) == (kept != old)
    if more:
        assert "five" in _read(other, "api", N).split(), _read(other, "api", N)


@pytest.mark.parametrize("choice", ["theirs", "mine"])
@pytest.mark.parametrize("further", ["they went further back", "I went further back"])
def test_both_went_back_and_one_of_them_further(world, further, choice):
    """Three commits of api: old, middle ("one"), newest ("one" and "five"). Both stand on the newest and both step back.
    The middle one holds the old one, so taking it would bring "one" back for the person who took it out."""
    me, other, old, middle = _both_on_the_newer(world)
    _commit(me, "another line", FIFTH)
    _publish(me)
    griplink.pull(other)
    newest = _pin(me)
    assert _pin(other) == newest and _has(other, FIRST, FIFTH)
    mine, theirs = (middle, old) if further == "they went further back" else (old, middle)
    _record(other, theirs)
    griplink.push(other)
    _record(me, mine)
    before = _state(me)
    with pytest.raises(GriplinkRefusal) as exc:
        griplink.pull(me)
    said = str(exc.value)
    who = (f"api: the other side moved it back from {newest[:12]} to {old[:12]}, and you are at {middle[:12]}; "
           if theirs == old else
           f"api: you moved it back from {newest[:12]} to {old[:12]}, and the other side is at {middle[:12]}; ")
    assert exc.value.code == 3 and who + "nothing was pulled" in said, said
    assert _state(me) == before
    _follow(me, said, "theirs")
    griplink.pull(me)
    if choice == "mine":
        _follow(me, said, "mine")
    griplink.push(me)
    griplink.pull(other)
    kept = theirs if choice == "theirs" else mine
    assert (_pin(me), _pin(other)) == (kept, kept)
    assert ("one" in _read(other, "api", N).split()) == (kept == middle), _read(other, "api", N)


def test_they_went_back_and_i_moved_aside_to_a_squash_of_it(world):
    """api's branch got the newer commit as a squash and I moved to that; the other person went back to the old one."""
    ws, peer, old, newer = _both_on_the_newer(world)
    third = world["tmp"] / "third"
    git(world["tmp"], "clone", "-q", "-b", "main", str(world["tmp"] / "remote-api.git"), str(third))
    git(third, "reset", "-q", "--hard", old)
    (third / N).write_text((third / N).read_text().replace(*FIRST))
    git(third, "commit", "-q", "-am", "squashed")
    git(third, "push", "-q", "-f", "origin", "HEAD:main")
    squash = git(third, "rev-parse", "HEAD")
    assert squash != newer
    git(griplink.member_dir(peer, "api"), "fetch", "-q", "origin")
    _record(ws, old)
    griplink.push(ws)
    _record(peer, squash)
    before = _state(peer)
    with pytest.raises(GriplinkRefusal) as exc:
        griplink.pull(peer)
    said = str(exc.value)
    assert f"moved it back from {newer[:12]} to {old[:12]}, and you are at {squash[:12]}; nothing was pulled" in said, said
    assert _state(peer) == before


def test_both_went_forward_and_the_one_that_holds_the_other_is_taken(world):
    ws, peer, _, _ = _both_on_the_newer(world)
    _commit(ws, "ada's", FIFTH)
    _publish(ws)
    git(griplink.member_dir(peer, "api"), "fetch", "-q", "origin")
    _commit(peer, "ben's", LAST)
    griplink.promote(peer, "api")
    ahead = _pin(peer)
    griplink.pull(peer)
    assert _pin(peer) == ahead and _has(peer, FIRST, FIFTH, LAST), _read(peer, "api", N)


def test_a_commit_that_landed_upstream_as_another_one_is_no_step_back(world):
    """Both stand on a commit of api that its branch then got as a squash: promote moves each of them aside to the
    branch, which does not hold the old commit. One is further on; nothing is undone, so the pull goes through."""
    ws, peer = _nine_lines_in_api(world)
    api = griplink.member_dir(ws, "api")
    _commit(ws, "first line", FIRST)
    griplink.promote(ws, "api")
    was = _pin(ws)
    git(api, "push", "-q", "origin", f"{was}:refs/heads/aside")
    griplink.push(ws)
    griplink.pull(peer)
    assert _pin(peer) == was
    third = world["tmp"] / "third"
    git(world["tmp"], "clone", "-q", "-b", "main", str(world["tmp"] / "remote-api.git"), str(third))
    (third / N).write_text((third / N).read_text().replace(*FIRST))
    git(third, "commit", "-q", "-am", "squashed")
    git(third, "push", "-q", "origin", "HEAD:main")
    git(ws, "commit", "-q", "--allow-empty", "-m", "ada's own")  # else both promotes can be one commit, made in one second
    for root in (ws, peer):
        git(griplink.member_dir(root, "api"), "fetch", "-q", "origin")
        griplink.promote(root, "api")
    aside = _pin(ws)
    assert _pin(peer) == aside != was and griplink._anc(api, was, aside) is False
    griplink.push(ws, push_members=True)
    _commit(peer, "ben's", LAST)
    griplink.promote(peer, "api")
    ahead, before = _pin(peer), git(peer, "rev-parse", "HEAD")
    griplink.pull(peer)
    assert git(peer, "rev-parse", f"{git(peer, 'merge-base', before, git(ws, 'rev-parse', 'HEAD'))}:{PIN}") == was
    assert _pin(peer) == ahead and _has(peer, FIRST, LAST), _read(peer, "api", N)
