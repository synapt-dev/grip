"""gr2 pull when the remote no longer has a change it carried, the root does not say who took it away, and this desk went on
after it: the refusal says only what gr2 can see, and the steps it prints keep the work. Also the names they no longer hold."""
from __future__ import annotations

from pathlib import Path

import pytest

from gr2.python_cli import griplink
from gr2.python_cli.griplink import GriplinkRefusal
from tests.test_griplink_pull_onto_a_published_commit import FIFTH, LAST, _commit, _has, _publish
from tests.test_griplink_step1 import git, world  # noqa: F401  (api and web, pushed once)
from tests.test_griplink_step3 import _state
from tests.test_griplink_two_people_one_file import _nine_lines_in_api


def _refused(ws: Path) -> str:
    """Pull refuses in words that name what is missing and blame nobody, and nothing here moved."""
    before = _state(ws)
    with pytest.raises(GriplinkRefusal) as e:
        griplink.pull(ws)
    said = str(e.value)
    assert e.value.code == 3 and "origin no longer has the change of api it had at" in said and "promoted" not in said, said
    assert said.endswith("next: gr2 promote api to keep your work, then pull again"), said
    assert _state(ws) == before
    return said


def _lose_the_change_on_the_server(remote: str) -> None:
    refs = git(Path(remote), "for-each-ref", "--format=%(refname)", f"{griplink.NS}/__members__/").split()
    gone = [r for r in refs if "/api/" in r]
    assert gone, refs
    for r in gone:
        git(Path(remote), "update-ref", "-d", r)


def test_a_change_deleted_on_the_server_is_not_called_promoted_and_the_step_keeps_the_work(world):
    ws, _ = _nine_lines_in_api(world)
    _commit(ws, "sent", LAST)
    griplink.push(ws)
    _lose_the_change_on_the_server(world["remote"])
    _commit(ws, "gone on", FIFTH)
    _refused(ws)
    griplink.promote(ws, "api")
    griplink.pull(ws)
    griplink.push(ws, push_members=True)
    assert _has(ws, FIFTH, LAST)


def test_a_published_change_whose_pin_was_put_back_keeps_the_work_to_the_last_printed_step(world):
    ws, peer = _nine_lines_in_api(world)
    _commit(ws, "sent", LAST)
    griplink.push(ws)
    griplink.pull(peer)
    pin = f"api.griplink/{griplink.PIN}"
    was = git(peer, "rev-parse", f"HEAD:{pin}")
    _publish(peer)
    assert git(peer, "rev-parse", f"HEAD:{pin}") != was
    git(peer, "update-index", "--cacheinfo", f"160000,{was},{pin}")
    git(peer, "commit", "-q", "-m", "the pin put back by hand")
    git(peer, "push", "-q", "origin", "HEAD:refs/heads/main")
    _commit(ws, "gone on", FIFTH)
    _refused(ws)
    griplink.promote(ws, "api")
    griplink.pull(ws)
    with pytest.raises(GriplinkRefusal) as e:
        griplink.push(ws, push_members=True)
    assert "gr2 promote api again, then push" in str(e.value), str(e.value)
    griplink.promote(ws, "api")
    griplink.push(ws, push_members=True)
    assert _has(ws, FIFTH, LAST)
    api = griplink.member_dir(ws, "api")
    assert git(api, "rev-parse", "HEAD") == git(api, "ls-remote", "origin", "refs/heads/main").split()[0]


def test_my_change_goes_on_when_their_names_no_longer_hold_its_name(world):
    ws, peer = _nine_lines_in_api(world)
    _commit(ws, "sent", LAST)
    griplink.push(ws)
    griplink.pull(peer)
    griplink.promote(peer, "api")
    names = git(peer, "rev-parse", griplink.STOOK)
    without = griplink._with_fields(peer, git(peer, "rev-parse", names + "^{tree}"), {f"api.griplink/{griplink.HEADF}": None})
    git(peer, "update-ref", griplink.STOOK, git(peer, "commit-tree", without, "-p", names, "-m", "api has no name here"))
    griplink.push(peer, push_members=True)
    _commit(ws, "gone on", FIFTH)
    griplink.pull(ws)
    assert _has(ws, FIFTH, LAST)
    _publish(ws)
    assert _has(ws, FIFTH, LAST)
