"""gr2 push with a member whose checkout is gone, never finished, cannot be read, or is not read by git as its own.

A pin promoted here lives only in the member's own git until push sends it to the member's remote. When that checkout
is not there to read, the pin is vouched for only when a remote of this root, as this clone last fetched it, records
it for that member; then the member is skipped as before. Otherwise push refuses at exit 3 by member, after asking the
member's own remote once whether it serves the pin, and nothing is sent: not the root, not another member.

Every refusal row reads the refs of every remote, before and after.
"""
from __future__ import annotations

import os
import re
import secrets
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

try:
    from typer._click.utils import strip_ansi
except ImportError:  # older Typer
    from click.utils import strip_ansi

from gr2.python_cli import griplink
from gr2.python_cli.app import app
from gr2.python_cli.griplink import GriplinkRefusal

from tests.conftest import make_cli_runner
from tests.test_griplink_step1 import git, world  # noqa: F401  (api and web, pushed once)
from tests.test_griplink_step3 import _desk, _write
from tests.test_root_push_members_cli import _promote

WHERE = "api.griplink/001.2_pin"
unreadable_folders = pytest.mark.skipif(os.name == "nt" or os.geteuid() == 0,
                                        reason="chmod 000 does not stop this user reading a folder")


def _remotes(w: dict) -> dict[str, str]:
    """Every ref of every bare remote in the world: the members', the root's, and any added below."""
    out = {}
    for bare in sorted(w["tmp"].glob("*.git")):
        out[bare.name] = git(w["tmp"], "--git-dir", str(bare), "for-each-ref", "--format=%(objectname) %(refname)")
    return out


def _bare(w: dict, name: str) -> Path:
    path = w["tmp"] / f"{name}.git"
    git(w["tmp"], "init", "-q", "--bare", "-b", "main", str(path))
    git(w["ws"], "remote", "add", name, str(path))
    return path


def _pin(ws: Path, m: str = "api") -> str:
    return git(ws, "rev-parse", f"HEAD:{m}.griplink/001.2_pin")


def _gone(ws: Path) -> str:
    """Promote api here, then remove its checkout: the promoted pin's commit was only in it."""
    _promote(ws, "api")
    pin = _pin(ws)
    shutil.rmtree(griplink.member_dir(ws, "api"))
    return pin


def _refused(ws: Path, **kw) -> str:
    with pytest.raises(GriplinkRefusal) as e:
        griplink.push(ws, push_members=True, **kw)
    assert e.value.code == 3, e.value.args[0]
    return _without_words(e.value.args[0])


def _without_words(text: str) -> str:
    """A refusal with git's words for a fetch by id the remote refused taken out (they differ by git version); the
    rows on those words read them whole."""
    return re.sub(r"(remote does not serve [0-9a-f]{12}) \(.*?\)(?=\. next: )", r"\1", text, flags=re.S)


def _absent_text(p: str, asked: str, step: str, gone: str = "no checkout here") -> str:
    return (f"api: {gone}, and no remote of this root records its pin {p[:12]} (as this clone last fetched them); "
            f"{asked}. next: {step}\nnothing was pushed")


def _not_served(p: str, clear: str = "") -> str:
    return (f"if its checkout was moved, {clear}put it back at {WHERE}, then push again; if it was removed, no gr2 step "
            f"makes {p[:12]} again")


def _not_asked() -> str:
    return f"push again once api's remote can be asked; if its checkout was moved, put it back at {WHERE}, then push again"


def _stranger_checks_out(w: dict, name: str = "stranger") -> Path:
    s = _desk(w, name)
    griplink.checkout(s)
    return s


def test_a_promoted_member_with_its_checkout_gone_refuses_and_sends_nothing(world):
    w, ws = world, world["ws"]
    p = _gone(ws)
    before = _remotes(w)
    assert _refused(ws) == _absent_text(p, f"api's remote does not serve {p[:12]}", _not_served(p))
    assert _remotes(w) == before
    _stranger_checks_out(w)  # the root on the remote is still one a stranger can check out


def test_a_member_gone_at_the_pin_the_remote_records_is_skipped_and_another_member_lands(world):
    w, ws = world, world["ws"]
    shutil.rmtree(griplink.member_dir(ws, "api"))
    _write(ws, "web", "src/f3.py", "web change 3\n")
    griplink.commit(ws, "web", stage_all=True)
    griplink.promote(ws, "web")
    griplink.push(ws, push_members=True)
    s = _stranger_checks_out(w)
    assert (griplink.member_dir(s, "web") / "src" / "f3.py").read_text() == "web change 3\n"
    assert git(w["remote"], "rev-parse", "main") == git(ws, "rev-parse", "main")


def test_a_promoted_member_gone_beside_a_promoted_member_here_sends_neither(world):
    w, ws = world, world["ws"]
    _write(ws, "web", "src/f3.py", "web change 3\n")
    _promote(ws, "api", "web")
    p = _pin(ws)
    shutil.rmtree(griplink.member_dir(ws, "api"))
    before = _remotes(w)
    assert _refused(ws) == _absent_text(p, f"api's remote does not serve {p[:12]}", _not_served(p))
    assert _remotes(w) == before  # web's remote too: the refusal comes before any member is sent


def test_a_checkout_moved_away_and_put_back_pushes(world):
    w, ws = world, world["ws"]
    _promote(ws, "api")
    away = w["tmp"] / "away"
    shutil.move(str(griplink.member_dir(ws, "api")), str(away))
    before = _remotes(w)
    _refused(ws)
    assert _remotes(w) == before
    shutil.move(str(away), str(griplink.member_dir(ws, "api")))  # the step the refusal names
    griplink.push(ws, push_members=True)
    _stranger_checks_out(w)


def _by_hand(w: dict, ref: str, by_url: bool) -> str:
    """Promote api, push its pin by hand to `ref` on api's remote, then remove the checkout. by_url: the member's url
    becomes file://, where a clone copies only what refs reach (a plain path's clone copies every object)."""
    ws = w["ws"]
    _promote(ws, "api")
    p = _pin(ws)
    git(griplink.member_dir(ws, "api"), "push", "-q", str(w["tmp"] / "remote-api.git"), f"{p}:{ref}")
    if by_url:
        git(ws, "config", "-f", ".gitmodules", "submodule.api.url", (w["tmp"] / "remote-api.git").as_uri())
        git(ws, "commit", "-q", "-m", "file url", ".gitmodules")
    shutil.rmtree(griplink.member_dir(ws, "api"))
    return p


@pytest.mark.parametrize("ref, by_url", [("refs/heads/main", False), ("refs/tags/kept", True)])
def test_a_pin_pushed_by_hand_to_the_member_remote_is_said_served_and_the_named_step_lands(world, ref, by_url):
    w, ws = world, world["ws"]
    p = _by_hand(w, ref, by_url)
    before = _remotes(w)
    assert _refused(ws) == _absent_text(p, f"api's remote serves {p[:12]}", "gr2 checkout, then push again")
    assert _remotes(w) == before
    griplink.checkout(ws)  # the step the refusal names
    griplink.push(ws, push_members=True)
    s = _stranger_checks_out(w)
    assert git(griplink.member_dir(s, "api"), "rev-parse", "HEAD") == p


def test_a_pin_on_a_ref_no_clone_reads_is_said_served_since_gr2_checkout_fetches_it_by_its_id(world):
    """A pull request ref: a clone does not copy it, and gr2 checkout then fetches the pin by its id, so it is served
    and the step named lands."""
    w, ws = world, world["ws"]
    p = _by_hand(w, "refs/pull/1/head", True)
    before = _remotes(w)
    assert _refused(ws) == _absent_text(p, f"api's remote serves {p[:12]}", "gr2 checkout, then push again")
    assert _remotes(w) == before
    griplink.checkout(ws)  # the step the refusal names
    griplink.push(ws, push_members=True)
    s = _stranger_checks_out(w)
    assert git(griplink.member_dir(s, "api"), "rev-parse", "HEAD") == p


def test_a_member_remote_that_cannot_be_reached_is_said_not_asked(world):
    w, ws = world, world["ws"]
    p = _gone(ws)
    remote = w["tmp"] / "remote-api.git"
    hidden = w["tmp"] / "remote-api.hidden"
    remote.rename(hidden)
    try:
        before = _remotes(w)
        said = _refused(ws)
        assert _remotes(w) == before
    finally:
        hidden.rename(remote)
    head, _, rest = said.partition(f"api's remote could not be asked whether it serves {p[:12]} (")
    assert head == (f"api: no checkout here, and no remote of this root records its pin {p[:12]} (as this clone last "
                    "fetched them); ")
    words, _, step = rest.rpartition("). next: ")
    assert str(remote) in words, words
    assert step == f"{_not_asked()}\nnothing was pushed"


def test_a_token_in_the_member_url_is_not_printed_when_the_ask_fails(world, monkeypatch):
    """A made-up address with a name and a token, made at run time; git rewrites it to a path that is not there, and a
    stand-in server echoes the address it was asked at. The row never prints the text it reads."""
    w, ws = world, world["ws"]
    token = "tk" + secrets.token_hex(12)
    url = f"https://made-up-user:{token}@example.invalid/api.git"
    p = _gone(ws)
    git(ws, "config", "-f", ".gitmodules", "submodule.api.url", url)
    git(ws, "commit", "-q", "-m", "url with a token", ".gitmodules")
    pairs = {"protocol.file.allow": "always", f"url.{w['tmp'] / 'no-such-remote.git'}.insteadOf": url}
    monkeypatch.setenv("GIT_CONFIG_COUNT", str(len(pairs)))
    for i, (k, v) in enumerate(pairs.items()):
        monkeypatch.setenv(f"GIT_CONFIG_KEY_{i}", k)
        monkeypatch.setenv(f"GIT_CONFIG_VALUE_{i}", v)
    run = griplink.gitops.run

    def echoing(repo, *args, **kw):
        done = run(repo, *args, **kw)
        if args[:1] == ("clone",) and done.returncode:
            done.stderr = (done.stderr or "") + f"fatal: could not read from {url}\n"
        return done

    monkeypatch.setattr(griplink.gitops, "run", echoing)
    try:
        griplink.push(ws, push_members=True)
        said = ""
    except GriplinkRefusal as e:
        said = str(e)
    asked = f"api's remote could not be asked whether it serves {p[:12]} (" in said
    leaked = token in said
    assert asked, "push did not refuse with the ask's words"
    assert not leaked, "the token is printed"


def test_a_relative_member_url_is_said_not_asked(world):
    w, ws = world, world["ws"]
    p = _gone(ws)
    git(ws, "config", "-f", ".gitmodules", "submodule.api.url", "../remote-api.git")  # it resolves from the root
    git(ws, "commit", "-q", "-m", "relative url", ".gitmodules")
    before = _remotes(w)
    assert _refused(ws) == _absent_text(
        p, f"api's remote could not be asked whether it serves {p[:12]} (its .gitmodules url is '../remote-api.git')",
        _not_asked())
    assert _remotes(w) == before


def test_a_second_push_over_the_clone_a_failed_checkout_left_says_the_same_true_thing(world):
    """A checkout that fails now leaves nothing in the member's place, so the half clone is made by hand, as an older
    gr2 left it: a clone with no files written."""
    w, ws = world, world["ws"]
    p = _gone(ws)
    before = _remotes(w)
    first = _refused(ws)
    with pytest.raises(GriplinkRefusal):
        griplink.checkout(ws)  # the pin is on no remote: the checkout stops
    mrepo = griplink.member_dir(ws, "api")
    assert not os.path.lexists(mrepo / ".git")
    git(w["tmp"], "clone", "-q", "--no-checkout", "--", str(w["tmp"] / "remote-api.git"), str(mrepo))
    assert (mrepo / ".git").is_dir() and not (mrepo / ".git" / "index").exists()  # the folder the row is about
    second = _refused(ws)
    assert _remotes(w) == before
    held = f"no checkout here ({WHERE} holds a checkout that did not finish: it has no index)"
    clear = f"move {WHERE} aside, then "
    assert second == _absent_text(p, f"api's remote does not serve {p[:12]}", _not_served(p, clear), held)
    assert first == _absent_text(p, f"api's remote does not serve {p[:12]}", _not_served(p))
    assert "member remote moved" not in second
    assert "remove it" not in second  # the folder may hold other commits of the person's


def test_a_promoted_checkout_that_lost_only_its_index_pushes_the_pin(world):
    """Removing .git/index is a common hand cure for a damaged index. The folder holds the only copy of the pin."""
    w, ws = world, world["ws"]
    _promote(ws, "api")
    p = _pin(ws)
    os.unlink(griplink.member_dir(ws, "api") / ".git" / "index")
    griplink.push(ws, push_members=True)
    assert git(w["tmp"], "--git-dir", str(w["tmp"] / "remote-api.git"), "rev-parse", "main") == p
    assert git(w["remote"], "rev-parse", "main") == git(ws, "rev-parse", "main")
    s = _stranger_checks_out(w)
    assert git(griplink.member_dir(s, "api"), "rev-parse", "HEAD") == p


def test_a_clone_with_no_index_that_holds_a_served_pin_goes(world):
    w, ws = world, world["ws"]
    _promote(ws, "api")
    p = _pin(ws)
    mrepo = griplink.member_dir(ws, "api")
    git(mrepo, "push", "-q", str(w["tmp"] / "remote-api.git"), f"{p}:refs/heads/main")
    shutil.rmtree(mrepo)
    git(w["tmp"], "clone", "-q", "--no-checkout", "--", str(w["tmp"] / "remote-api.git"), str(mrepo))
    assert not (mrepo / ".git" / "index").exists()
    griplink.push(ws, push_members=True)
    assert git(w["remote"], "rev-parse", "main") == git(ws, "rev-parse", "main")


@unreadable_folders
def test_an_unreadable_checkout_with_a_promoted_pin_refuses_and_lands_once_readable(world):
    w, ws = world, world["ws"]
    _promote(ws, "api")
    p = _pin(ws)
    mrepo = griplink.member_dir(ws, "api")
    mrepo.chmod(0)
    try:
        before = _remotes(w)
        said = _refused(ws)
        assert _remotes(w) == before
    finally:
        mrepo.chmod(0o755)
    assert said == (f"api: its checkout {WHERE} cannot be read (Permission denied), and no remote of this root records "
                    f"its pin {p[:12]} (as this clone last fetched them); api's remote does not serve {p[:12]}. next: "
                    f"make {WHERE} readable, then push again\nnothing was pushed")
    griplink.push(ws, push_members=True)  # the step the refusal names
    _stranger_checks_out(w)


@unreadable_folders
def test_an_unreadable_checkout_at_the_pin_the_remote_records_is_skipped(world):
    w, ws = world, world["ws"]
    _write(ws, "web", "src/f3.py", "web change 3\n")
    griplink.commit(ws, "web", stage_all=True)
    griplink.promote(ws, "web")
    mrepo = griplink.member_dir(ws, "api")
    mrepo.chmod(0)
    try:
        griplink.push(ws, push_members=True)
    finally:
        mrepo.chmod(0o755)
    assert git(w["remote"], "rev-parse", "main") == git(ws, "rev-parse", "main")


def _damaged(ws: Path) -> Path:
    """With its HEAD gone, git passes the member's .git over and answers from the root's repository."""
    head = griplink.member_dir(ws, "api") / ".git" / "HEAD"
    head.unlink()
    top = subprocess.run(["git", "-C", str(head.parent.parent), "rev-parse", "--show-toplevel"], capture_output=True,
                         text=True)
    assert Path(top.stdout.strip()).resolve() == ws.resolve()  # the precondition: git answers for the root
    return head


def test_a_damaged_checkout_with_a_promoted_pin_is_not_read_as_the_member_and_lands_once_repaired(world):
    w, ws = world, world["ws"]
    _promote(ws, "api")
    p = _pin(ws)
    head = _damaged(ws)
    before = _remotes(w)
    assert _refused(ws) == (
        f"api: {WHERE} is not read by git as a repository of its own (its .git is damaged or cannot be read), and no "
        f"remote of this root records its pin {p[:12]} (as this clone last fetched them); api's remote does not serve "
        f"{p[:12]}. next: repair its .git, then push again\nnothing was pushed")
    assert _remotes(w) == before
    head.write_text(p + "\n")  # the step the refusal names
    griplink.push(ws, push_members=True)
    s = _stranger_checks_out(w)
    assert git(griplink.member_dir(s, "api"), "rev-parse", "HEAD") == p


def test_a_damaged_checkout_at_the_pin_the_remote_records_is_skipped(world):
    w, ws = world, world["ws"]
    _write(ws, "web", "src/f3.py", "web change 3\n")
    griplink.commit(ws, "web", stage_all=True)
    griplink.promote(ws, "web")
    _damaged(ws)  # after: commit and promote refuse a damaged member
    griplink.push(ws, push_members=True)
    assert git(w["remote"], "rev-parse", "main") == git(ws, "rev-parse", "main")


def test_git_words_for_a_checkout_git_will_not_read_are_in_the_push_refusal(world, monkeypatch):
    """A member another user cloned: git refuses it as of dubious ownership and names the cure."""
    w, ws = world, world["ws"]
    _promote(ws, "api")
    p = _pin(ws)
    api = griplink.member_dir(ws, "api")
    words = f"fatal: detected dubious ownership in repository at '{api}'"
    real = griplink.gitops.run

    def owned(repo, *args, **kw):  # a stand-in for git run by a user who does not own the member's folder
        if args[:2] == ("rev-parse", "--show-toplevel") and Path(repo) == api:
            return subprocess.CompletedProcess(["git", *args], 128, "", words + "\n")
        return real(repo, *args, **kw)

    monkeypatch.setattr(griplink.gitops, "run", owned)
    before = _remotes(w)
    assert _refused(ws) == (
        f"api: {WHERE} is not read by git as a repository of its own ({words}), and no remote of this root records its "
        f"pin {p[:12]} (as this clone last fetched them); api's remote does not serve {p[:12]}. next: fix what git "
        "names, then push again\nnothing was pushed")
    assert _remotes(w) == before


def test_a_plain_clone_sent_on_to_a_new_empty_remote_goes(world):
    w = world
    d = _desk(w, "plain")  # no member checked out; origin's record vouches for every pin
    fresh = w["tmp"] / "fresh.git"
    git(w["tmp"], "init", "-q", "--bare", "-b", "main", str(fresh))
    git(d, "remote", "add", "fresh", str(fresh))
    griplink.push(d, remote="fresh", push_members=True)
    assert git(fresh, "rev-parse", "main") == git(w["remote"], "rev-parse", "main")


def test_a_promoted_pin_no_remote_records_refuses_a_first_push_to_a_new_empty_remote(world):
    w, ws = world, world["ws"]
    p = _gone(ws)
    _bare(w, "fresh")
    before = _remotes(w)
    assert _refused(ws, remote="fresh") == _absent_text(p, f"api's remote does not serve {p[:12]}", _not_served(p))
    assert _remotes(w) == before


def test_a_second_remote_that_lags_goes_when_another_remote_records_the_pin(world):
    w, ws = world, world["ws"]
    second = _bare(w, "second")
    griplink.push(ws, remote="second", push_members=True)
    _promote(ws, "api")
    griplink.push(ws, push_members=True)  # origin and api's remote get the promoted pin; second lags
    shutil.rmtree(griplink.member_dir(ws, "api"))
    griplink.push(ws, remote="second", push_members=True)
    assert git(second, "rev-parse", "main") == git(ws, "rev-parse", "main")


def test_a_pin_only_a_remote_not_fetched_since_records_refuses_on_the_stale_record(world):
    """The clone's record of `second` is set back to what it held before that remote got the pin: what a clone holds
    when another desk pushed there since this one last fetched it. The stale record does not vouch; the member's
    remote is asked, serves the pin, and the step it names lands."""
    w, ws = world, world["ws"]
    _bare(w, "second")
    griplink.push(ws, remote="second", push_members=True)
    old = git(ws, "rev-parse", "refs/remotes/second/main")
    _promote(ws, "api")
    p = _pin(ws)
    griplink.push(ws, remote="second", push_members=True)  # second and api's remote get the pin
    git(ws, "update-ref", "refs/remotes/second/main", old)
    shutil.rmtree(griplink.member_dir(ws, "api"))
    before = _remotes(w)
    assert _refused(ws) == _absent_text(p, f"api's remote serves {p[:12]}", "gr2 checkout, then push again")
    assert _remotes(w) == before
    griplink.checkout(ws)
    griplink.push(ws, push_members=True)
    _stranger_checks_out(w)


def _cli(cwd: Path, monkeypatch, *args: str):
    monkeypatch.chdir(cwd)
    return make_cli_runner().invoke(app, list(args))


@pytest.mark.parametrize("actions", [None, "true"])
def test_gr2_push_refuses_at_exit_3_with_the_text_and_no_traceback(world, monkeypatch, actions):
    if actions:
        monkeypatch.setenv("GITHUB_ACTIONS", actions)
    else:
        monkeypatch.delenv("GITHUB_ACTIONS", raising=False)
    w, ws = world, world["ws"]
    p = _gone(ws)
    before = _remotes(w)
    r = _cli(ws, monkeypatch, "push")
    assert "Traceback" not in (r.stdout or "") + (r.stderr or "")
    assert r.exception is None or isinstance(r.exception, SystemExit), repr(r.exception)
    assert r.exit_code == 3, (r.stdout, r.stderr)
    assert _absent_text(p, f"api's remote does not serve {p[:12]}", _not_served(p)) in _without_words(" ".join(
        strip_ansi(r.stderr).split()).replace(" nothing was pushed", "\nnothing was pushed"))
    assert _remotes(w) == before


def test_plain_gr2_push_as_typed_refuses_after_promote_and_the_folder_removed(tmp_path):
    """The real defaults: the gr2 entry point in a child process, nothing patched, no flags."""
    env = {**os.environ, "GIT_AUTHOR_NAME": "x", "GIT_AUTHOR_EMAIL": "x@x", "GIT_COMMITTER_NAME": "x",
           "GIT_COMMITTER_EMAIL": "x@x", "GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_NOSYSTEM": "1",
           "GIT_TERMINAL_PROMPT": "0", "COLUMNS": "200"}

    def run(cwd: Path, *args: str) -> subprocess.CompletedProcess:
        return subprocess.run([sys.executable, "-c", "from gr2.python_cli.dispatch import main; main()", *args],
                              cwd=cwd, env=env, capture_output=True, text=True, stdin=subprocess.DEVNULL)

    src = tmp_path / "src-api"
    (src / "src").mkdir(parents=True)
    subprocess.run(["git", "init", "-q", "-b", "main"], cwd=src, env=env, check=True)
    (src / "src" / "f2.py").write_text("v1\n")
    subprocess.run(["git", "add", "."], cwd=src, env=env, check=True)
    subprocess.run(["git", "commit", "-q", "-m", "v1"], cwd=src, env=env, check=True)
    subprocess.run(["git", "clone", "-q", "--bare", str(src), str(tmp_path / "api.git")], env=env, check=True)
    subprocess.run(["git", "init", "-q", "--bare", "-b", "main", str(tmp_path / "root.git")], env=env, check=True)
    root = tmp_path / "R"
    for cwd, args in ((tmp_path, ("store", "init", "--mode", "full", "R")), (root, ("add", str(tmp_path / "api.git"), "api"))):
        done = run(cwd, *args)
        assert done.returncode == 0, (args, done.stdout, done.stderr)
    subprocess.run(["git", "remote", "add", "origin", str(tmp_path / "root.git")], cwd=root, env=env, check=True)
    assert run(root, "push").returncode == 0
    (root / "api" / "src" / "f2.py").write_text("api change\n")
    for args in (("commit", "-a", "-m", "api change"), ("promote", "api")):
        done = run(root, *args)
        assert done.returncode == 0, (args, done.stdout, done.stderr)
    p = git(root, "rev-parse", f"HEAD:{WHERE}")
    shutil.rmtree(root / WHERE)
    before = {b: git(tmp_path, "--git-dir", str(tmp_path / b), "for-each-ref") for b in ("api.git", "root.git")}
    done = run(root, "push")
    assert "Traceback" not in done.stdout + done.stderr
    assert done.returncode == 3, (done.stdout, done.stderr)
    assert f"api: no checkout here, and no remote of this root records its pin {p[:12]}" in " ".join(done.stderr.split())
    assert f"api's remote does not serve {p[:12]}" in " ".join(done.stderr.split())
    assert {b: git(tmp_path, "--git-dir", str(tmp_path / b), "for-each-ref") for b in ("api.git", "root.git")} == before


def test_a_remote_that_answers_and_refuses_the_id_does_not_serve_it_in_git_words(world):
    """The fetch by id fails and the remote still answers: it does not serve the pin, and git says why."""
    w, ws = world, world["ws"]
    p = _gone(ws)
    with pytest.raises(GriplinkRefusal) as e:
        griplink.push(ws, push_members=True)
    said = e.value.args[0]
    head, _, rest = said.partition(f"api's remote does not serve {p[:12]} (")
    assert head == (f"api: no checkout here, and no remote of this root records its pin {p[:12]} (as this clone last "
                    "fetched them); "), said
    words, _, step = rest.rpartition("). next: ")
    assert p in words and "fatal: " in words, words  # git names the id it was asked for
    assert step == f"{_not_served(p)}\nnothing was pushed", step


def test_a_remote_that_goes_away_between_the_clone_and_the_fetch_could_not_be_asked(world, monkeypatch):
    w, ws = world, world["ws"]
    p = _gone(ws)
    remote = w["tmp"] / "remote-api.git"
    hidden = w["tmp"] / "remote-api.hidden"
    run, fetched = griplink.gitops.run, []

    def gone_at_the_fetch(repo, *args, **kw):
        if args[:1] == ("fetch",) and Path(repo).name.startswith("gr2-ask-"):
            fetched.append(args)
            remote.rename(hidden)
        return run(repo, *args, **kw)

    monkeypatch.setattr(griplink.gitops, "run", gone_at_the_fetch)
    try:
        said = _refused(ws)
    finally:
        if hidden.exists():
            hidden.rename(remote)
    assert len(fetched) == 1
    head, _, rest = said.partition(f"api's remote could not be asked whether it serves {p[:12]} (")
    assert head == (f"api: no checkout here, and no remote of this root records its pin {p[:12]} (as this clone last "
                    "fetched them); "), said
    words, _, step = rest.rpartition("). next: ")
    assert "fatal: " in words, words
    assert step == f"{_not_asked()}\nnothing was pushed", step


@pytest.mark.parametrize("proto", ["0", "2"])
def test_a_pin_only_an_annotated_tag_reaches_is_said_served_and_the_named_step_lands(world, monkeypatch, proto):
    """A file:// url, so git asks the remote as over a network (a plain path copies every object); protocol 0
    serves a commit an annotated tag points at only to a clone that takes tags, as gr2 checkout's does."""
    w, ws = world, world["ws"]
    monkeypatch.setenv("GIT_CONFIG_COUNT", "2")
    monkeypatch.setenv("GIT_CONFIG_KEY_1", "protocol.version")
    monkeypatch.setenv("GIT_CONFIG_VALUE_1", proto)
    _promote(ws, "api")
    p = _pin(ws)
    api = griplink.member_dir(ws, "api")
    url = f"file://{w['tmp'] / 'remote-api.git'}"
    git(api, "tag", "-a", "-m", "only a tag holds it", "v-review", p)
    git(api, "push", "-q", url, "refs/tags/v-review")
    shutil.rmtree(api)
    git(ws, "config", "-f", ".gitmodules", "submodule.api.url", url)
    git(ws, "commit", "-q", "-m", "a file url", ".gitmodules")
    heads = git(w["tmp"], "--git-dir", str(w["tmp"] / "remote-api.git"), "for-each-ref", "--contains", p, "refs/heads")
    assert heads == ""  # on no branch: only the tag reaches it
    assert _refused(ws) == _absent_text(p, f"api's remote serves {p[:12]}", "gr2 checkout, then push again")
    griplink.checkout(ws)
    griplink.push(ws, push_members=True)
    _stranger_checks_out(w)


@pytest.mark.parametrize("sign", ["\t", "\x1b", "\u202e"])
def test_a_token_in_a_gitmodules_url_with_a_control_sign_is_not_printed(world, sign):
    """The url is not asked at all (a control sign in it), and the sentence that says so shows it masked. The token is
    made up at run time; the row never prints the text it reads."""
    w, ws = world, world["ws"]
    token = "tk" + secrets.token_hex(12)
    url = f"https://made-up-user:{token}@example.invalid/api{sign}x.git"
    p = _gone(ws)
    git(ws, "config", "-f", ".gitmodules", "submodule.api.url", url)
    git(ws, "commit", "-q", "-m", "url with a token and a control sign", ".gitmodules")
    assert git(ws, "config", "--blob", "HEAD:.gitmodules", "submodule.api.url") == url.strip()
    try:
        griplink.push(ws, push_members=True)
        said = ""
    except GriplinkRefusal as e:
        said = str(e)
    asked = f"api's remote could not be asked whether it serves {p[:12]} (its .gitmodules url is '" in said
    leaked = token in said or "made-up-user" in said
    assert asked, "push did not refuse with the ask's words"
    assert not leaked, "the name or the token is printed"


def test_a_token_in_the_member_url_is_not_printed_when_the_fetch_by_id_fails(world, monkeypatch):
    """The clone answers (git rewrites the made-up address to api's real remote), the fetch of the pin by its id is
    refused, and a stand-in server echoes the address in the fetch's words. The row never prints the text it reads."""
    w, ws = world, world["ws"]
    token = "tk" + secrets.token_hex(12)
    url = f"https://made-up-user:{token}@example.invalid/api.git"
    p = _gone(ws)
    git(ws, "config", "-f", ".gitmodules", "submodule.api.url", url)
    git(ws, "commit", "-q", "-m", "url with a token", ".gitmodules")
    pairs = {"protocol.file.allow": "always", f"url.{w['tmp'] / 'remote-api.git'}.insteadOf": url}
    monkeypatch.setenv("GIT_CONFIG_COUNT", str(len(pairs)))
    for i, (k, v) in enumerate(pairs.items()):
        monkeypatch.setenv(f"GIT_CONFIG_KEY_{i}", k)
        monkeypatch.setenv(f"GIT_CONFIG_VALUE_{i}", v)
    run, echoed = griplink.gitops.run, []

    def echoing(repo, *args, **kw):
        done = run(repo, *args, **kw)
        if args[:1] == ("fetch",) and done.returncode:
            echoed.append(args)
            done.stderr = (done.stderr or "") + f"fatal: could not read {p} from {url}\n"
        return done

    monkeypatch.setattr(griplink.gitops, "run", echoing)
    try:
        griplink.push(ws, push_members=True)
        said = ""
    except GriplinkRefusal as e:
        said = str(e)
    answered = f"api's remote does not serve {p[:12]} (" in said and f"fatal: could not read {p} from " in said
    leaked = token in said or "made-up-user" in said
    assert len(echoed) == 1, "the fetch by id did not fail once"
    assert answered, "push did not refuse with the fetch's words"
    assert not leaked, "the name or the token is printed"


def _cut_short(monkeypatch, rc: int, words: str) -> list:
    """A stand-in for a fetch by id that stops before the remote answers (the time limit, a cut connection): the ask's
    fetch is not run and returns `rc` and `words`. The list it returns holds each planted fetch; empty it to lift the
    plant."""
    run, planted = griplink.gitops.run, [True]

    def cut(repo, *args, **kw):
        if planted and args[:1] == ("fetch",) and Path(repo).name.startswith("gr2-ask-"):
            planted.append(args)
            return subprocess.CompletedProcess(["git", *args], rc, stdout="", stderr=words)
        return run(repo, *args, **kw)

    monkeypatch.setattr(griplink.gitops, "run", cut)
    return planted


@pytest.mark.parametrize("rc, words", [(124, "git timed out after 600.0s"),
                                       (128, "fatal: early EOF\nfatal: fetch-pack: invalid index-pack output")])
def test_a_fetch_by_id_cut_short_on_a_remote_that_holds_the_pin_could_not_be_asked(world, monkeypatch, rc, words):
    """The pin is on a pull request ref of the member's remote, so the ask fetches it by id, and that fetch stops before
    the remote answers. The remote still answers a listing, but that says nothing of the pin: push could not ask, and
    says neither that the remote lacks the pin nor that it is lost. The step it names, once the fetch goes through,
    finds the pin served, and that step lands."""
    w, ws = world, world["ws"]
    p = _by_hand(w, "refs/pull/1/head", True)
    planted = _cut_short(monkeypatch, rc, words)
    before = _remotes(w)
    said = _refused(ws)
    assert _remotes(w) == before
    assert len(planted) == 2, "the fetch by id was not asked once"
    assert "does not serve" not in said and "no gr2 step makes" not in said, said
    assert said == _absent_text(p, f"api's remote could not be asked whether it serves {p[:12]} ({words})",
                                _not_asked())
    planted.clear()  # the fetch goes through now: push again, as the step says
    assert _refused(ws) == _absent_text(p, f"api's remote serves {p[:12]}", "gr2 checkout, then push again")
    assert _remotes(w) == before
    griplink.checkout(ws)
    griplink.push(ws, push_members=True)
    s = _stranger_checks_out(w)
    assert git(griplink.member_dir(s, "api"), "rev-parse", "HEAD") == p


@pytest.mark.parametrize("proto, refused", [("0", "request for unadvertised object"), ("2", "not our ref")])
def test_a_file_url_remote_that_lacks_the_pin_does_not_serve_it_under_either_protocol(world, monkeypatch, proto, refused):
    """A file:// url, so git asks the remote as over a network. Protocol 0 refuses an id the remote does not advertise
    in the client's words, protocol 2 one it does not have in the server's; both are the remote's no."""
    w, ws = world, world["ws"]
    monkeypatch.setenv("GIT_CONFIG_COUNT", "1")
    monkeypatch.setenv("GIT_CONFIG_KEY_0", "protocol.version")
    monkeypatch.setenv("GIT_CONFIG_VALUE_0", proto)
    p = _gone(ws)
    git(ws, "config", "-f", ".gitmodules", "submodule.api.url", (w["tmp"] / "remote-api.git").as_uri())
    git(ws, "commit", "-q", "-m", "file url", ".gitmodules")
    before = _remotes(w)
    with pytest.raises(GriplinkRefusal) as e:
        griplink.push(ws, push_members=True)
    assert _remotes(w) == before
    said = e.value.args[0]
    assert f"{refused} {p}" in said, said
    assert _without_words(said) == _absent_text(p, f"api's remote does not serve {p[:12]}", _not_served(p))


def test_the_refusal_is_read_in_git_words_that_do_not_hang_on_the_person_s_language(world, monkeypatch):
    """A stand-in for a git that speaks the person's language (this box has no translations for git): the ask's fetch
    words come back in German unless git was told LC_ALL=C. The remote's no is still read as a no."""
    w, ws = world, world["ws"]
    p = _gone(ws)
    run, asked = griplink.gitops.run, []

    def in_german(repo, *args, env=None, **kw):
        done = run(repo, *args, env=env, **kw)
        if args[:1] == ("fetch",) and Path(repo).name.startswith("gr2-ask-"):
            asked.append(args)
            if (env or os.environ).get("LC_ALL") != "C":
                done.stderr = f"Fehler: der Server lehnt das Objekt {p} ab\n"
        return done

    monkeypatch.setenv("LC_ALL", "de_DE.UTF-8")
    monkeypatch.setattr(griplink.gitops, "run", in_german)
    said = _refused(ws)
    assert len(asked) == 1
    assert said == _absent_text(p, f"api's remote does not serve {p[:12]}", _not_served(p))
