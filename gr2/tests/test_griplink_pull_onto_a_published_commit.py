"""gr2 pull when one person has a change that is not published and the member's own commit has moved: the change is merged
onto the new commit's files. Laid there as it was, its whole files would undo what the other person published."""
from __future__ import annotations

from pathlib import Path

import pytest

from gr2.python_cli import griplink
from gr2.python_cli.griplink import GriplinkRefusal
from tests.test_griplink_step1 import git, world  # noqa: F401  (api and web, pushed once)
from tests.test_griplink_step3 import _peer, _read, _state, _write
from tests.test_griplink_two_people_one_file import _edit, _nine_lines_in_api

N = "src/n.txt"
FIRST, FIFTH, LAST = ("1\n", "one\n"), ("5\n", "five\n"), ("9\n", "nine\n")


def _commit(root: Path, words: str, *edits: tuple[str, str]) -> None:
    for was, now in edits:
        _edit(root, was, now)
    griplink.commit(root, words, stage_all=True)


def _publish(root: Path) -> None:
    griplink.promote(root, "api")
    griplink.push(root, push_members=True)


def _has(root: Path, *edits: tuple[str, str]) -> bool:
    lines = _read(root, "api", N).splitlines(keepends=True)
    return len(lines) == 9 and all(now in lines and was not in lines for was, now in edits)


def _words(root: Path, name: str) -> None:
    """This desk writes as its own person, so a row can tell whose name a commit carries."""
    for at in (root, griplink.member_dir(root, "api")):
        git(at, "config", "user.name", name)
        git(at, "config", "user.email", f"{name}@example.invalid")


def test_a_line_the_other_person_published_stays_under_my_change_and_after_i_publish(world, monkeypatch):
    ws, peer = _nine_lines_in_api(world)
    for k in ("GIT_AUTHOR_NAME", "GIT_AUTHOR_EMAIL", "GIT_COMMITTER_NAME", "GIT_COMMITTER_EMAIL"):
        monkeypatch.delenv(k, raising=False)
    _words(ws, "ada")
    _words(peer, "ben")
    _commit(ws, "my last line", LAST)
    _commit(peer, "their first line", FIRST)
    _publish(peer)
    _words(ws, "cleo")  # whoever pulls, the change stays its author's
    assert griplink.pull(ws)["merged"] == ["api"]
    assert _has(ws, FIRST, LAST), _read(ws, "api", N)
    _publish(ws)
    api = griplink.member_dir(ws, "api")
    assert git(api, "log", "-1", "--format=%an|%s", "HEAD") == "ada|my last line"
    assert git(api, "log", "-1", "--format=%an|%s", "HEAD^") == "ben|their first line"
    griplink.pull(peer)
    assert _has(peer, FIRST, LAST), _read(peer, "api", N)


def test_a_file_the_other_person_published_is_there_beside_my_change(world):
    ws, peer = _nine_lines_in_api(world)
    _commit(ws, "mine", LAST)
    _write(peer, "api", "src/other.txt", "x\n")
    git(griplink.member_dir(peer, "api"), "add", "src/other.txt")
    _commit(peer, "theirs")
    _publish(peer)
    griplink.pull(ws)
    assert _has(ws, LAST) and _read(ws, "api", "src/other.txt") == "x\n"


def test_the_other_person_published_my_change_and_began_another(world):
    ws, peer = _nine_lines_in_api(world)
    _commit(ws, "mine", LAST)
    griplink.push(ws)
    griplink.pull(peer)
    _publish(peer)
    _commit(peer, "their next", FIRST)
    griplink.push(peer)
    griplink.pull(ws)
    assert _has(ws, FIRST, LAST), _read(ws, "api", N)
    assert griplink.status(ws)["moved"] == [] and git(ws, "status", "--porcelain") == ""


def test_i_promoted_here_while_the_other_person_sent_a_change_on_the_old_commit(world):
    ws, peer = _nine_lines_in_api(world)
    _commit(peer, "theirs", FIRST)
    griplink.push(peer)
    _commit(ws, "mine", LAST)
    griplink.promote(ws, "api")
    griplink.pull(ws)
    assert _has(ws, FIRST, LAST), _read(ws, "api", N)
    _publish(ws)
    griplink.pull(peer)
    assert _has(peer, FIRST, LAST), _read(peer, "api", N)


@pytest.mark.parametrize("going_on", [("2\n", "two\n"), ("one\n", "uno\n"), ("one\n", "1\n")],
                         ids=["the next line", "the same line again", "taken back"])
def test_i_publish_what_i_read_while_the_other_person_goes_on_from_it(world, going_on):
    """I change nothing of my own, so there is nothing to conflict: only what they added after it is still to come."""
    ws, peer = _nine_lines_in_api(world)
    _commit(peer, "theirs", FIRST)
    griplink.push(peer)
    griplink.pull(ws)
    _commit(peer, "their next", going_on)
    griplink.push(peer)
    griplink.promote(ws, "api")
    griplink.pull(ws)
    assert _read(ws, "api", N) == _read(peer, "api", N) and going_on[1] in _read(ws, "api", N)
    griplink.push(ws, push_members=True)
    api = griplink.member_dir(ws, "api")
    assert "one\n" in git(api, "show", f"HEAD:{N}") + "\n" and git(api, "log", "-1", "--format=%s") == "theirs"
    _publish(ws)
    griplink.pull(peer)
    assert _read(peer, "api", N) == _read(ws, "api", N) and going_on[1] in _read(peer, "api", N)
    said = git(griplink.member_dir(peer, "api"), "log", "--format=%s").splitlines()
    assert said.count("theirs") == 1 and said.count("their next") == 1, said


@pytest.mark.parametrize("fetched", [False, True], ids=["not fetched", "fetched"])
@pytest.mark.parametrize("going_on", [("2\n", "two\n"), ("one\n", "uno\n"), ("one\n", "1\n")],
                         ids=["the next line", "the same line again", "taken back"])
def test_i_publish_what_i_read_and_a_third_person_committed_to_the_member_itself(world, going_on, fetched):
    """As above, and api's own main moved too: a line taken back stays taken back, and the third person's line stays."""
    ws, peer = _nine_lines_in_api(world)
    _commit(peer, "theirs", FIRST)
    griplink.push(peer)
    griplink.pull(ws)
    _commit(peer, "their next", going_on)
    griplink.push(peer)
    third = world["tmp"] / "third"
    git(world["tmp"], "clone", "-q", str(world["tmp"] / "remote-api.git"), str(third))
    (third / N).write_text((third / N).read_text().replace("7\n", "seven\n"))
    git(third, "commit", "-q", "-am", "third")
    git(third, "push", "-q", "origin", "HEAD:main")
    if fetched:
        git(griplink.member_dir(ws, "api"), "fetch", "-q", "origin")
    griplink.promote(ws, "api")
    griplink.pull(ws)
    if not fetched:
        with pytest.raises(GriplinkRefusal, match="gr2 promote"):
            griplink.push(ws, push_members=True)
        griplink.promote(ws, "api")
    griplink.push(ws, push_members=True)
    griplink.pull(peer)
    _publish(peer)
    griplink.pull(ws)
    want = "".join(f"{n}\n" for n in range(1, 10)).replace(*FIRST).replace(*going_on).replace("7\n", "seven\n")
    lib = git(world["tmp"] / "remote-api.git", "show", f"main:{N}") + "\n"
    assert (_read(ws, "api", N), _read(peer, "api", N), lib) == (want, want, want)


def test_both_have_a_change_and_the_other_person_published_one_before(world):
    ws, peer = _nine_lines_in_api(world)
    _commit(ws, "mine", LAST)
    _commit(peer, "theirs", FIRST)
    _publish(peer)
    _commit(peer, "their next", FIFTH)
    griplink.push(peer)
    griplink.pull(ws)
    assert _has(ws, FIRST, FIFTH, LAST), _read(ws, "api", N)


@pytest.mark.parametrize("mine", ["the same line", "the file deleted"])
def test_a_real_conflict_with_a_published_line_names_the_file_and_moves_nothing(world, mine):
    ws, peer = _nine_lines_in_api(world)
    if mine == "the same line":
        _commit(ws, "mine", ("5\n", "mine\n"))
    else:
        git(griplink.member_dir(ws, "api"), "rm", "-q", N)
        _commit(ws, "mine")
    _commit(peer, "theirs", FIFTH)
    _publish(peer)
    before = _state(ws)
    with pytest.raises(GriplinkRefusal) as exc:
        griplink.pull(ws)
    assert exc.value.code == 3 and str(exc.value).startswith(f"api: a real conflict in '{N}'"), str(exc.value)
    assert _state(ws) == before


def test_a_change_i_took_back_is_not_brought_back_by_the_pull(world):
    ws, peer = _nine_lines_in_api(world)
    _commit(ws, "mine", LAST)
    _commit(ws, "not mine after all", (LAST[1], LAST[0]))
    _commit(peer, "theirs", FIRST)
    _publish(peer)
    griplink.pull(ws)
    assert _has(ws, FIRST) and "9\n" in _read(ws, "api", N), _read(ws, "api", N)


def test_a_promote_onto_a_branch_that_moved_keeps_both(world):
    """The branch as push or pull last fetched it stands past the pin: promote lands there with both changes."""
    ws, peer = _nine_lines_in_api(world)
    _commit(peer, "theirs", FIRST)
    _publish(peer)
    _commit(ws, "mine", LAST)
    api = griplink.member_dir(ws, "api")
    git(api, "fetch", "-q", "origin")
    griplink.promote(ws, "api")
    got = git(api, "show", f"HEAD:{N}").splitlines()
    assert "one" in got and "nine" in got, got


@pytest.mark.parametrize("between", [True, False], ids=["i pulled between", "i did not"])
@pytest.mark.parametrize("again", [("nine\n", "NINE\n"), FIFTH], ids=["the line i sent", "another line"])
def test_they_published_what_i_sent_and_i_had_gone_on(world, again, between):
    ws, peer = _nine_lines_in_api(world)
    _commit(ws, "sent", LAST)
    griplink.push(ws)
    if between:
        griplink.pull(ws)
    griplink.pull(peer)
    _commit(peer, "theirs too", FIRST)
    _publish(peer)
    _commit(ws, "gone on", again)
    griplink.pull(ws)
    assert _has(ws, FIRST, again), _read(ws, "api", N)
    assert git(ws, "status", "--porcelain") == "" and griplink.status(ws)["travelling"] == ["api"]
    _publish(ws)
    api = griplink.member_dir(ws, "api")
    assert git(api, "log", "-1", "--format=%s", "HEAD") == "gone on"
    griplink.pull(peer)
    assert _has(peer, FIRST, again), _read(peer, "api", N)


def test_what_i_went_on_with_was_taken_back_so_nothing_is_left(world):
    ws, peer = _nine_lines_in_api(world)
    _commit(ws, "sent", LAST)
    griplink.push(ws)
    griplink.pull(peer)
    _publish(peer)
    _commit(ws, "gone on", FIFTH)
    _commit(ws, "and back", (FIFTH[1], FIFTH[0]))
    assert griplink.pull(ws)["dropped"] == ["api"]
    assert _has(ws, LAST) and griplink.status(ws)["travelling"] == []


def test_a_pinned_change_is_refused_with_a_step_that_works(world):
    ws, peer = _nine_lines_in_api(world)
    _commit(ws, "mine", LAST)
    griplink.pin(ws, "api")
    griplink.commit(ws, "pinned")
    _commit(peer, "theirs", FIRST)
    _publish(peer)
    before = _state(ws)
    with pytest.raises(GriplinkRefusal, match="pinned at .* next: gr2 follow api, gr2 commit, then pull again"):
        griplink.pull(ws)
    assert _state(ws) == before
    griplink.follow(ws, "api")
    griplink.commit(ws, "follow")
    griplink.pull(ws)
    assert _has(ws, FIRST, LAST), _read(ws, "api", N)


def test_i_changed_my_line_again_while_they_carried_the_first_change(world):
    ws, peer = _nine_lines_in_api(world)
    _commit(ws, "sent", LAST)
    griplink.push(ws)
    _commit(peer, "theirs", FIRST)
    griplink.promote(peer, "api")
    griplink.pull(peer)
    griplink.push(peer, push_members=True)
    _commit(ws, "again", ("nine\n", "Nine again\n"))
    griplink.pull(ws)
    assert _has(ws, FIRST, ("nine\n", "Nine again\n")), _read(ws, "api", N)


@pytest.mark.parametrize("published", [False, True], ids=["sent", "published"])
@pytest.mark.parametrize("shared", [False, True], ids=["first change", "on a shared change"])
def test_the_step_a_real_conflict_prints_ends_with_both_changes(world, published, shared):
    """Put my line back, commit, pull, make it again on theirs: nobody loses the line the other one wrote."""
    ws, peer = _nine_lines_in_api(world)
    was = "nine\n" if shared else "9\n"
    if shared:
        _commit(ws, "sent", LAST)
        griplink.push(ws)
        griplink.pull(peer)
    _commit(peer, "theirs", (was, "THEIRS\n"))
    _publish(peer) if published else griplink.push(peer)
    _commit(ws, "mine", (was, "MINE\n"))
    with pytest.raises(GriplinkRefusal) as exc:
        griplink.pull(ws)
    assert "next: put back there what your change changed, gr2 commit -a, gr2 pull; then make" in str(exc.value)
    _commit(ws, "put back", ("MINE\n", was))
    griplink.pull(ws)
    assert _has(ws, ("9\n", "THEIRS\n")), _read(ws, "api", N)
    _commit(ws, "mine on theirs", ("THEIRS\n", "THEIRS and MINE\n"))
    griplink.push(ws)
    griplink.pull(peer)
    assert _has(peer, ("9\n", "THEIRS and MINE\n")), _read(peer, "api", N)


@pytest.mark.parametrize("they_went_on", [False, True], ids=["they stopped", "they went on"])
@pytest.mark.parametrize("i_went_on", [False, True], ids=["I stopped", "I went on"])
def test_the_step_two_published_commits_print_ends_with_both_changes(world, i_went_on, they_went_on):
    """Each published a commit of api that does not hold the other one: promote puts mine on theirs, no git by hand."""
    ws, peer = _nine_lines_in_api(world)
    _commit(peer, "theirs", LAST)
    _publish(peer)
    _commit(ws, "mine", FIRST)
    griplink.promote(ws, "api")
    more = [LAST, FIRST]
    if they_went_on:
        _commit(peer, "theirs, more", FIFTH)
        griplink.push(peer)
        more.append(FIFTH)
    if i_went_on:
        _commit(ws, "mine, more", ("3\n", "three\n"))
        more.append(("3\n", "three\n"))
    with pytest.raises(GriplinkRefusal) as exc:
        griplink.pull(ws)
    assert "next: gr2 promote api, which puts yours on top of theirs, then pull again" in str(exc.value), str(exc.value)
    griplink.promote(ws, "api")
    griplink.pull(ws)
    assert _has(ws, *more), _read(ws, "api", N)
    griplink.push(ws, push_members=True)
    griplink.pull(peer)
    assert _has(peer, *more), _read(peer, "api", N)


def test_two_published_commits_with_theirs_on_no_branch_name_the_merge_in_the_member(world):
    """Their commit is served and stands on no branch: promote has nothing to land on, so it is not named."""
    ws, peer = _nine_lines_in_api(world)
    api = griplink.member_dir(peer, "api")
    was = git(api, "rev-parse", "origin/main")
    _commit(peer, "theirs", LAST)
    _publish(peer)
    git(api, "push", "-q", "origin", "HEAD:refs/heads/aside", f"+{was}:refs/heads/main")
    _commit(ws, "mine", FIRST)
    griplink.promote(ws, "api")
    with pytest.raises(GriplinkRefusal) as exc:
        griplink.pull(ws)
    assert "next: merge them in the member, gr2 commit -a, promote, then pull again" in str(exc.value), str(exc.value)
