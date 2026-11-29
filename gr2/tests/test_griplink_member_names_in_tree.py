"""A member name read from the root's TREE is checked where every verb reads members (griplink._links).

init and add refuse a name gr2 does not take, but a root commit written by hand can carry any name git takes in a tree
entry: a tab, a newline, a leading '-', or none at all. Spec item 9 refuses a bad name in the root's .gitmodules in
the set reader, so every verb refuses the same way; these rows hold the same rule for the names the tree carries.
Each verb refuses the WHOLE read at the code its existing refusals use (3, measured against the second-branch
refusal), names the name, moves no ref and deletes nothing; the printed step takes the entry out and gr2 runs again.
"""
from __future__ import annotations

import subprocess
from pathlib import Path

import pytest

from gr2.python_cli import griplink
from gr2.python_cli.griplink import GriplinkRefusal

from tests.test_griplink_step1 import _edits, git, world  # noqa: F401  (api and web, pushed once)

BAD = ["a\tb", "a\nb", "-x", "", "a b", "a..b"]


def _plant(ws: Path, name: str) -> str:
    """A root commit on top of HEAD whose tree also holds `<name>.griplink`, a copy of api's griplink tree, as a hand
    edit would make it; the index is set to that tree too. Returns the entry's name."""
    entry = f"{name}.griplink"
    raw = subprocess.run(["git", "-C", str(ws), "ls-tree", "-z", "HEAD"], check=True, capture_output=True).stdout
    api = git(ws, "rev-parse", "HEAD:api.griplink")
    tree = subprocess.run(["git", "-C", str(ws), "mktree", "-z"], check=True, capture_output=True,
                          input=raw + f"040000 tree {api}\t{entry}\0".encode()).stdout.decode().strip()
    c = git(ws, "commit-tree", tree, "-p", "HEAD", "-m", "a hand-made entry")
    git(ws, "update-ref", "refs/heads/main", c)
    git(ws, "read-tree", c)
    return entry


def _refs(ws: Path) -> str:
    return git(ws, "for-each-ref", "--format=%(refname) %(objectname)")


def _remote_mains(w: dict) -> list[str]:
    return [git(w["tmp"], "--git-dir", str(w["tmp"] / f"remote-{m}.git"), "rev-parse", "refs/heads/main")
            for m in ("api", "web")] + [git(w["remote"], "rev-parse", "main")]


VERBS = {
    "commit": lambda ws: griplink.commit(ws, "change", stage_all=True),
    "push": lambda ws: griplink.push(ws, push_members=True),
    "pull": lambda ws: griplink.pull(ws),
    "status": lambda ws: griplink.status(ws),
}


@pytest.mark.parametrize("verb", sorted(VERBS))
@pytest.mark.parametrize("name", BAD)
def test_a_bad_member_name_in_the_root_tree_refuses_every_verb_and_moves_nothing(world, verb, name):
    ws = world["ws"]
    if verb == "commit":  # commit needs a change to cut; the others meet the name with nothing else to refuse
        _edits(ws)
    entry = _plant(ws, name)
    refs, mains, files = _refs(ws), _remote_mains(world), sorted(p.name for p in ws.iterdir())
    with pytest.raises(GriplinkRefusal) as exc:
        VERBS[verb](ws)
    said = str(exc.value)
    assert exc.value.code == 3, (exc.value.code, said)
    assert said.startswith(f"{name!r}: the root holds a member entry {entry!r} whose name gr2 does not take"), said
    assert _refs(ws) == refs and _remote_mains(world) == mains, "a ref moved"
    assert sorted(p.name for p in ws.iterdir()) == files, "a file was written or deleted"


@pytest.mark.parametrize("verb", ["commit", "push", "pull"])
def test_the_code_is_the_one_each_verbs_existing_refusal_uses(world, verb):
    """Item 9: no new code. The second-branch refusal is each verb's existing root refusal; the name refusal matches."""
    ws = world["ws"]
    git(ws, "checkout", "-q", "-b", "topic")
    with pytest.raises(GriplinkRefusal) as existing:
        VERBS[verb](ws)
    git(ws, "checkout", "-q", "main")
    _plant(ws, "a\tb")
    with pytest.raises(GriplinkRefusal) as named:
        VERBS[verb](ws)
    assert "full mode works on the root branch main only" in str(existing.value), str(existing.value)
    assert named.value.code == existing.value.code == 3


@pytest.mark.parametrize("name", ["a\tb", "-x", ""])
def test_the_printed_step_takes_the_entry_out_and_commit_runs_again(world, name, tmp_path):
    ws = world["ws"]
    _plant(ws, name)
    with pytest.raises(GriplinkRefusal) as exc:
        griplink.status(ws)
    step = str(exc.value).split("next: take the entry out of the root with git (", 1)[1].split(", then git commit)")[0]
    subprocess.run(["sh", "-c", step], cwd=ws, check=True, capture_output=True)
    git(ws, "commit", "-q", "-m", "take the hand-made entry out")
    assert sorted(griplink.status(ws)) == ["branch", "moved", "unstaged", "upstream"]
    _edits(ws)
    griplink.commit(ws, "change", stage_all=True)
    assert git(ws, "rev-parse", "HEAD") != git(ws, "rev-parse", "HEAD~1")


def test_good_names_read_as_before(world):
    """Control: the fixture's own names pass the check, so the read is the old one."""
    assert sorted(griplink._links(world["ws"], git(world["ws"], "rev-parse", "HEAD^{tree}"))) == ["api", "web"]
