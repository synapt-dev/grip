"""A gr2 checkout that fails for a member with no checkout must leave nothing in the member's place.

A half clone (a .git with no index, or with the files written before git stopped) reads to every later verb as a
person's work: checkout calls it uncommitted, and once it holds the pin, commit records the deletion of every file of
the member and push sends it. Checkout now builds such a member in its scratch inside the root's git dir and moves it
into place only when it is done; a leftover from an older gr2 is named by checkout, status, commit and pull, never
read as work. ae1: a pin on no remote; ae2: the pin checkout stopped for another reason (disk full); ae3: a pin the
member's remote serves only by its id, which a pull already fetches and a fresh checkout must too; ae4: the installed
CLI, nothing patched, a filter that fails.
"""
from __future__ import annotations

import os
import secrets
import shlex
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

from gr2.python_cli import griplink
from gr2.python_cli.griplink import GriplinkRefusal

from tests.test_griplink_step1 import ENV, git, world  # noqa: F401  (api and web, pushed once)
from tests.test_griplink_step3 import _desk, _desk_state, _pin_on_no_remote, _scratches


def _empty_place(d: Path) -> bool:
    """api's place as a clone of the root leaves it: the folder of its gitlink, empty (the link api is in the tree)."""
    p = griplink.member_dir(d, "api")
    return p.is_dir() and not p.is_symlink() and not any(p.iterdir())


def test_ae1_a_checkout_that_cannot_get_the_pin_leaves_nothing_and_a_later_one_works(world):
    pin = _pin_on_no_remote(world)
    d = _desk(world)
    before = _desk_state(d)
    for _ in range(2):  # the second try must say the same, not "uncommitted work"
        with pytest.raises(GriplinkRefusal) as exc:
            griplink.checkout(d)
        assert str(exc.value).startswith(f"api: cannot check out its pin {pin[:12]}: its remote does not serve it ("), \
            str(exc.value)
        assert str(exc.value).endswith(f"; api was not checked out. next: push {pin[:12]} to api's remote from the desk "
                                       "that made it, then gr2 checkout again"), str(exc.value)
        assert _desk_state(d) == before and _scratches(d) == []
    made = griplink.member_dir(world["tmp"] / "promoter", "api")
    git(made, "push", "-q", str(world["tmp"] / "remote-api.git"), f"{pin}:refs/heads/x")
    griplink.checkout(d)
    assert git(griplink.member_dir(d, "api"), "rev-parse", "HEAD") == pin


def test_ae2_a_checkout_cut_short_is_never_committed_as_deletions(world, monkeypatch):
    d = _desk(world)
    real = griplink._git

    def full(repo, *args, **kw):
        if args[:1] == ("checkout",):
            raise griplink.gitops.GitError(args, 128, "fatal: no space left on device")
        return real(repo, *args, **kw)

    with monkeypatch.context() as mp:
        mp.setattr(griplink, "_git", full)
        with pytest.raises(GriplinkRefusal) as exc:
            griplink.checkout(d)
    assert str(exc.value).startswith("api: cannot check out its pin ") and (
        ": git could not write its files: fatal: no space left on device; api was not checked out. "
        "next: fix what git names, then gr2 checkout again") in str(exc.value), str(exc.value)
    assert _empty_place(d) and _scratches(d) == []
    head = git(d, "rev-parse", "HEAD")
    with pytest.raises(GriplinkRefusal) as exc:
        griplink.commit(d, "whatever the last text told me")
    assert exc.value.code == 1 and git(d, "rev-parse", "HEAD") == head


def test_a_pin_checkout_git_stopped_with_no_words_still_says_so(world, monkeypatch):
    d = _desk(world)
    real = griplink._git

    def killed(repo, *args, **kw):
        if args[:1] == ("checkout",):
            raise griplink.gitops.GitError(args, 124, "")  # the time limit, or a signal: git said nothing
        return real(repo, *args, **kw)

    monkeypatch.setattr(griplink, "_git", killed)
    with pytest.raises(GriplinkRefusal) as exc:
        griplink.checkout(d)
    assert ": git could not write its files: no message from git (exit 124); api was not checked out." in str(
        exc.value), str(exc.value)
    assert _empty_place(d) and _scratches(d) == []


@pytest.fixture
def file_world(tmp_path: Path, monkeypatch) -> dict:
    """The world of test_griplink_step1, but each member added by a file:// url: git copies a plain path's whole object
    store on clone, so a pin the remote serves only by its id would arrive unasked and the row below be green today
    for the wrong reason."""
    for k, v in ENV.items():
        monkeypatch.setenv(k, v)
    for x in ("api", "web"):
        git(tmp_path, "init", "-q", "--bare", "-b", "main", str(tmp_path / f"remote-{x}.git"))
        src = tmp_path / f"src-{x}"
        (src / "src").mkdir(parents=True)
        git(src, "init", "-q", "-b", "main")
        for j in (1, 2, 3):
            (src / "src" / f"f{j}.py").write_text(f"line {j} of {x}\n")
        git(src, "add", ".")
        git(src, "commit", "-q", "-m", f"{x}: v1")
        git(src, "push", "-q", str(tmp_path / f"remote-{x}.git"), "HEAD:main")
    ws = tmp_path / "ws"
    griplink.init(ws)
    griplink.add(ws, "api", f"file://{tmp_path / 'remote-api.git'}")
    griplink.add(ws, "web", f"file://{tmp_path / 'remote-web.git'}")
    remote = tmp_path / "root.git"
    git(tmp_path, "init", "-q", "--bare", "-b", "main", str(remote))
    git(ws, "remote", "add", "origin", str(remote))
    griplink.push(ws)
    return {"tmp": tmp_path, "ws": ws, "remote": remote}


def test_ae3_a_pin_the_remote_serves_only_by_its_id_is_checked_out_fresh(file_world):
    w = file_world
    api = griplink.member_dir(w["ws"], "api")
    (api / "src" / "f1.py").write_text("on a pull request head, on no branch\n")
    git(api, "commit", "-q", "-am", "review head")
    pin = git(api, "rev-parse", "HEAD")
    git(api, "push", "-q", f"file://{w['tmp'] / 'remote-api.git'}", f"{pin}:refs/pull/1/head")
    git(w["ws"], "update-index", "--cacheinfo", f"160000,{pin},api.griplink/{griplink.PIN}")
    griplink._cut(w["ws"], "pin api", [git(w["ws"], "rev-parse", "HEAD")])
    griplink.push(w["ws"])
    heads = subprocess.run(["git", "ls-remote", "--heads", str(w["tmp"] / "remote-api.git")], check=True,
                           capture_output=True, text=True).stdout
    assert pin not in heads  # served by its id alone
    d = _desk(w)
    griplink.checkout(d)
    assert git(griplink.member_dir(d, "api"), "rev-parse", "HEAD") == pin
    assert (griplink.member_dir(d, "api") / "src" / "f1.py").read_text() == "on a pull request head, on no branch\n"
    assert _scratches(d) == []


def _api_pin_with(w: dict, files: dict[str, str]) -> str:
    """api's pin moves to a commit on api's remote that adds `files`; the root is pushed. Returns the pin."""
    ws = w["ws"]
    api = griplink.member_dir(ws, "api")
    for p, text in files.items():
        (api / p).write_text(text)
    git(api, "add", *files)
    git(api, "commit", "-q", "-m", "attributes")
    pin = git(api, "rev-parse", "HEAD")
    git(api, "push", "-q", str(w["tmp"] / "remote-api.git"), "HEAD:main")
    git(ws, "update-index", "--cacheinfo", f"160000,{pin},api.griplink/{griplink.PIN}")
    griplink._cut(ws, "pin api", [git(ws, "rev-parse", "HEAD")])
    griplink.push(ws)
    return pin


def _cli(cwd: Path, env: dict, *args: str) -> subprocess.CompletedProcess:
    """The installed gr2 as a child process: its own script beside this python, else the entry that script runs."""
    script = Path(sys.executable).parent / "gr2"
    argv = [str(script)] if script.exists() else [
        sys.executable, "-c", "import sys; from gr2.python_cli.app import app; sys.argv[0] = 'gr2'; app()"]
    return subprocess.run([*argv, *args], cwd=cwd, env=env, text=True, capture_output=True, timeout=600)


def test_ae4_the_installed_gr2_with_a_failing_required_filter_leaves_nothing_then_checks_out(world, tmp_path):
    """Nothing patched: gr2's own defaults, the person's git config naming a required filter that fails."""
    pin = _api_pin_with(world, {".gitattributes": "*.py filter=strict\n"})
    d = _desk(world)
    home = tmp_path / "home"
    home.mkdir()
    cfg = home / ".gitconfig"
    cfg.write_text('[filter "strict"]\n\tsmudge = false\n\trequired = true\n')
    env = {**os.environ, "HOME": str(home), "GIT_CONFIG_GLOBAL": str(cfg)}
    r = _cli(d, env, "checkout")
    assert r.returncode == 3, (r.returncode, r.stdout, r.stderr)
    assert r.stderr.startswith(f"api: cannot check out its pin {pin[:12]}: git could not write its files: "), r.stderr
    assert "; api was not checked out. next: fix what git names, then gr2 checkout again" in r.stderr, r.stderr
    assert _empty_place(d)
    assert _scratches(d) == []
    cfg.write_text('[filter "strict"]\n\tsmudge = cat\n\tclean = cat\n\trequired = true\n')  # the person mends the filter
    r = _cli(d, env, "checkout")
    assert r.returncode == 0, (r.returncode, r.stdout, r.stderr)
    api = griplink.member_dir(d, "api")
    assert git(api, "rev-parse", "HEAD") == pin and git(api, "status", "--porcelain") == ""
    assert sorted(p.name for p in (api / "src").iterdir()) == ["f1.py", "f2.py", "f3.py"]
    r = _cli(d, env, "commit", "-m", "nothing changed")
    assert r.returncode == 1 and "nothing to commit" in r.stderr, (r.returncode, r.stdout, r.stderr)


def _leftover(d: Path, url: str) -> Path:
    """What an older gr2 left: a clone with no files written, in the member's place."""
    api = griplink.member_dir(d, "api")
    subprocess.run(["git", "clone", "-q", "--no-checkout", url, str(api)], check=True, capture_output=True)
    return api


def test_ae5_a_half_clone_left_in_place_is_named_by_every_verb_and_never_committed(world):
    d = _desk(world)
    api = _leftover(d, str(world["tmp"] / "remote-api.git"))
    pin = git(d, "rev-parse", f"HEAD:api.griplink/{griplink.PIN}")
    assert griplink._has(api, pin)  # the precondition: it holds the pin, so commit would take its deletions
    head = git(d, "rev-parse", "HEAD")
    said = ("api: its checkout in api.griplink/001.2_pin has no index (a clone that stopped, or an index removed by "
            "hand)")
    cure = (f". next: rebuild it with git -C {shlex.quote(str(api))} reset -q, then put back any missing file with "
            f"git -C {shlex.quote(str(api))} checkout-index -a -q (neither changes a file that is there; the second "
            "exits 1 when a file there holds a change of yours, which is fine), then gr2 {} again")
    for verb, call, done in (("checkout", lambda: griplink.checkout(d), "checked out"),
                             ("status", lambda: griplink.status(d), None),
                             ("commit", lambda: griplink.commit(d, "m", stage_all=True), "committed"),
                             ("pull", lambda: griplink.pull(d), "pulled")):
        with pytest.raises(GriplinkRefusal) as exc:
            call()
        want = said + (f"; nothing was {done}" if done else "") + cure.replace("{}", verb)
        assert exc.value.code == 3 and str(exc.value) == want, (verb, str(exc.value))
    assert git(d, "rev-parse", "HEAD") == head and not (api / "src").exists()
    git(api, "reset", "-q")  # the steps the text names
    git(api, "checkout-index", "-a", "-q")
    griplink.checkout(d)
    assert git(api, "rev-parse", "HEAD") == pin and git(api, "status", "--porcelain") == ""


def test_ae5b_a_meant_removal_of_every_file_still_commits(world):
    ws = world["ws"]
    api = griplink.member_dir(ws, "api")
    git(api, "rm", "-r", "-q", ".")
    assert git(api, "ls-files") == ""  # an index with no entries, not no index
    assert griplink.commit(ws, "api: remove everything")["moved"] == ["api"]
    assert griplink._change_in(ws, "HEAD", "api")[1] == ["src/f1.py", "src/f2.py", "src/f3.py"]


def _counted_clones(monkeypatch) -> list[str]:
    clones: list[str] = []
    run = griplink.gitops.run

    def counted(repo, *args, **kw):
        if args[:1] == ("clone",):
            clones.append(args[-1])
        return run(repo, *args, **kw)

    monkeypatch.setattr(griplink.gitops, "run", counted)
    return clones


def test_ae6_a_scratch_a_killed_checkout_left_is_cloned_again_not_taken(world, monkeypatch):
    d = _desk(world)
    pin = git(d, "rev-parse", f"HEAD:api.griplink/{griplink.PIN}")
    st = griplink._scratch(d, "api")
    st.parent.mkdir(parents=True)
    subprocess.run(["git", "clone", "-q", "--no-checkout", str(world["tmp"] / "remote-api.git"), str(st)], check=True,
                   capture_output=True)
    (st / ".git" / "index.lock").write_text("")  # git was killed writing the index
    clones = _counted_clones(monkeypatch)
    griplink.checkout(d)
    assert [c for c in clones if c.endswith("/api")] == [str(st)], clones
    assert git(griplink.member_dir(d, "api"), "rev-parse", "HEAD") == pin and _scratches(d) == []


def test_ae7_a_member_place_holding_files_is_refused_before_any_clone(world, monkeypatch):
    d = _desk(world)
    api = griplink.member_dir(d, "api")
    assert _empty_place(d)  # as the root's clone leaves it
    (api / "mine.txt").write_text("my own notes\n")
    clones = _counted_clones(monkeypatch)
    with pytest.raises(GriplinkRefusal) as exc:
        griplink.checkout(d)
    assert exc.value.code == 3 and str(exc.value) == (
        "api: api.griplink/001.2_pin holds files but no checkout; nothing was checked out. next: move them aside, then "
        "gr2 checkout again"), str(exc.value)
    assert clones == [] and (api / "mine.txt").read_text() == "my own notes\n" and _scratches(d) == []


def test_ae8_a_move_into_place_the_system_refuses_leaves_nothing(world, monkeypatch):
    """Windows refuses the move while any process holds a handle in the folder; no Windows run is made here, the error
    is planted."""
    d = _desk(world)
    real = Path.rename

    def busy(self, target):
        if "pull-scratch" in str(self):
            raise PermissionError(13, "the folder is in use by another process", str(self))
        return real(self, target)

    monkeypatch.setattr(griplink.Path, "rename", busy)
    with pytest.raises(GriplinkRefusal) as exc:
        griplink.checkout(d)
    said = str(exc.value)
    assert exc.value.code == 3 and said.startswith("api: could not move its checkout into place: "), said
    assert said.endswith("; api was not checked out. next: gr2 checkout again"), said
    assert _empty_place(d) and _scratches(d) == []


def test_a_member_whose_git_is_a_file_is_not_taken_for_a_half_clone(world):
    ws = world["ws"]
    api = griplink.member_dir(ws, "api")
    moved = world["tmp"] / "api-gitdir"
    (api / ".git").rename(moved)
    (api / ".git").write_text(f"gitdir: {moved}\n")
    (api / "src" / "f1.py").write_text("changed through a gitfile\n")
    assert griplink.status(ws)["unstaged"] == {"api": ["src/f1.py"]}
    assert griplink.commit(ws, "api: through a gitfile", stage_all=True)["moved"] == ["api"]


def test_a_member_git_cannot_read_is_refused_never_answered_from_the_root(world):
    """With its HEAD gone, git passes the member's .git over and answers from the root's repository, which has an
    index."""
    ws = world["ws"]
    api = griplink.member_dir(ws, "api")
    (api / ".git" / "HEAD").unlink()
    top = subprocess.run(["git", "-C", str(api), "rev-parse", "--show-toplevel"], capture_output=True, text=True)
    assert Path(top.stdout.strip()).resolve() == ws.resolve()  # the precondition: git answers for the root
    head = git(ws, "rev-parse", "HEAD")
    said = ("api: api.griplink/001.2_pin is not read by git as a repository of its own (its .git is damaged or cannot "
            "be read)")
    nxt = (". next: repair its .git, then gr2 {} again; if it cannot be repaired, move "
           f"{shlex.quote(str(api))} aside and keep it, since it may hold commits no remote has")
    for verb, call, done in (("checkout", lambda: griplink.checkout(ws), "checked out"),
                             ("status", lambda: griplink.status(ws), None),
                             ("commit", lambda: griplink.commit(ws, "m", stage_all=True), "committed"),
                             ("pull", lambda: griplink.pull(ws), "pulled"),
                             ("promote", lambda: griplink.promote(ws, "api"), "promoted")):
        with pytest.raises(GriplinkRefusal) as exc:
            call()
        want = said + (f"; nothing was {done}" if done else "") + nxt.replace("{}", verb)
        assert exc.value.code == 3 and str(exc.value) == want, (verb, str(exc.value))
    assert git(ws, "rev-parse", "HEAD") == head


def _spelled(world) -> Path:
    """The root reached through a link beside it, as a person gives it with -C or --root."""
    link = world["tmp"] / "linked-ws"  # not "WS": on macOS that is the folder "ws" itself
    link.symlink_to(world["ws"], target_is_directory=True)
    return link


def test_a_member_git_names_in_another_spelling_reads_as_its_own(world, monkeypatch):
    """On macOS a folder made "MyWs" can be reached as "myws", or with an accent in the other Unicode form: git answers
    with the spelling on the disk, and resolve() keeps the one it was given. Linux has no such folder, so the root is
    reached through a link, and git's answer is a stand-in that names the member's folder through that link."""
    root = link = _spelled(world)
    api = griplink.member_dir(root, "api")
    (api / "src" / "f1.py").write_text("changed, the root given in another spelling\n")
    real = griplink.gitops.run

    def spelled(repo, *args, **kw):
        got = real(repo, *args, **kw)
        if args[:2] == ("rev-parse", "--show-toplevel") and got.returncode == 0:
            top, gitdir = got.stdout.splitlines()
            got.stdout = f"{link / os.path.relpath(top, world['ws'].resolve())}\n{gitdir}\n"
        return got

    monkeypatch.setattr(griplink.gitops, "run", spelled)
    assert griplink.status(root)["unstaged"] == {"api": ["src/f1.py"]}
    assert griplink.commit(root, "api: the root in another spelling", stage_all=True)["moved"] == ["api"]


def test_a_root_given_in_a_spelling_resolve_keeps_reads_as_its_own(world, monkeypatch):
    """The same, with the file system standing in for macOS's: the root is given through a link that realpath keeps
    as it was given (as macOS keeps "myws" for a folder made "MyWs"), and git, not patched, answers with the folder's
    own spelling."""
    root = link = _spelled(world)
    real = os.path.realpath

    def keeps(p, *args, **kw):  # a spelling under the link is kept, as macOS keeps another case
        return os.fspath(p) if os.fspath(p).startswith(str(link)) else real(p, *args, **kw)

    api = griplink.member_dir(root, "api")
    (api / "src" / "f1.py").write_text("changed, the root given in a spelling resolve keeps\n")
    monkeypatch.setattr(os.path, "realpath", keeps)
    assert griplink.status(root)["unstaged"] == {"api": ["src/f1.py"]}
    assert griplink.commit(root, "api: the root in a kept spelling", stage_all=True)["moved"] == ["api"]


def test_a_member_git_names_a_folder_that_is_not_there_is_not_its_own(world, monkeypatch):
    """A top folder git names that cannot be reached (it went away while git answered) is no folder of the member."""
    ws = world["ws"]
    api = griplink.member_dir(ws, "api")
    real = griplink.gitops.run

    def gone(repo, *args, **kw):
        got = real(repo, *args, **kw)
        if args[:2] == ("rev-parse", "--show-toplevel") and Path(repo) == api and got.returncode == 0:
            got.stdout = f"{world['tmp'] / 'gone'}\n{got.stdout.splitlines()[1]}\n"
        return got

    monkeypatch.setattr(griplink.gitops, "run", gone)
    with pytest.raises(GriplinkRefusal) as exc:
        griplink.status(ws)
    assert exc.value.code == 3 and "is not read by git as a repository of its own (its .git is damaged" in str(
        exc.value), str(exc.value)


def test_git_words_for_a_member_git_will_not_read_are_in_the_refusal(world, monkeypatch):
    """A member another user cloned: git refuses it as of dubious ownership and names the cure. That is no damage, so
    the refusal shows git's words, not "damaged"."""
    ws = world["ws"]
    api = griplink.member_dir(ws, "api")
    words = (f"fatal: detected dubious ownership in repository at '{api}'\nTo add an exception for this directory, "
             f"call:\n\n\tgit config --global --add safe.directory {api}")
    real = griplink.gitops.run

    def owned(repo, *args, **kw):  # a stand-in for git run by a user who does not own the member's folder
        if args[:2] == ("rev-parse", "--show-toplevel") and Path(repo) == api:
            return subprocess.CompletedProcess(["git", *args], 128, "", words + "\n")
        return real(repo, *args, **kw)

    monkeypatch.setattr(griplink.gitops, "run", owned)
    head = git(ws, "rev-parse", "HEAD")
    for verb, call, done in (("status", lambda: griplink.status(ws), None),
                             ("commit", lambda: griplink.commit(ws, "m", stage_all=True), "committed")):
        with pytest.raises(GriplinkRefusal) as exc:
            call()
        said = str(exc.value)
        assert exc.value.code == 3 and said.startswith(
            "api: api.griplink/001.2_pin is not read by git as a repository of its own (fatal: detected dubious "
            "ownership in repository at "), (verb, said)
        assert "safe.directory" in said and "damaged" not in said, (verb, said)
        assert said.endswith((f"; nothing was {done}" if done else "") + f". next: fix what git names, then gr2 {verb} "
                             f"again; if it cannot be repaired, move {shlex.quote(str(api))} aside and keep it, since "
                             "it may hold commits no remote has"), (verb, said)
    assert git(ws, "rev-parse", "HEAD") == head


# A member's url can carry a name and a token. Each road that puts git's words in a refusal must not print the token.
# These rows never print the text they read: a failing row says only that the token was there.
@pytest.fixture
def token_url() -> tuple[str, str]:
    """A made-up address with a name and a token, made at run time so no source line holds it: (url, token)."""
    token = "tk" + secrets.token_hex(12)
    url = f"https://made-up-user:{token}@example.invalid/api.git"
    return url, token


def _point(d: Path, monkeypatch, url: str, local: Path, extra: dict | None = None) -> None:
    """Desk d's api at `url`, which git rewrites (url.<base>.insteadOf) to the local path, so no network is reached."""
    git(d, "config", "-f", str(d / ".gitmodules"), "submodule.api.url", url)
    pairs = {"protocol.file.allow": "always", f"url.{local}.insteadOf": url, **(extra or {})}
    monkeypatch.setenv("GIT_CONFIG_COUNT", str(len(pairs)))
    for i, (k, v) in enumerate(pairs.items()):
        monkeypatch.setenv(f"GIT_CONFIG_KEY_{i}", k)
        monkeypatch.setenv(f"GIT_CONFIG_VALUE_{i}", v)


def _refusal_text(call) -> tuple[bool, str]:
    try:
        call()
    except GriplinkRefusal as e:
        return True, str(e)
    except Exception as e:  # noqa: BLE001  (read, never shown: it may hold the token)
        return False, str(e)
    return False, ""


def test_a_token_in_the_url_is_not_printed_when_the_clone_fails(world, token_url, monkeypatch):
    url, token = token_url
    d = _desk(world)
    _point(d, monkeypatch, url, world["tmp"] / "no-such-remote.git")
    refused, said = _refusal_text(lambda: griplink.checkout(d))
    named = said.startswith("api: cannot clone it from https://example.invalid/api.git: ")
    leaked = token in said
    assert refused, "checkout did not refuse"
    assert not leaked, "the token is printed"
    assert named, "the clone's refusal does not name the address without its credential"


def test_a_token_in_the_url_is_not_printed_when_the_fetch_by_id_fails(world, token_url, monkeypatch):
    url, token = token_url
    _pin_on_no_remote(world)
    d = _desk(world)
    _point(d, monkeypatch, url, world["tmp"] / "remote-api.git")
    run = griplink.gitops.run

    def echoing(repo, *args, **kw):  # a server that echoes the address it was asked at
        done = run(repo, *args, **kw)
        if args[:1] == ("fetch",) and done.returncode:
            done.stderr = (done.stderr or "") + f"fatal: could not read from {url}\n"
        return done

    monkeypatch.setattr(griplink.gitops, "run", echoing)
    refused, said = _refusal_text(lambda: griplink.checkout(d))
    leaked = token in said
    assert refused and said.startswith("api: cannot check out its pin "), "the refusal is not the one expected"
    assert not leaked, "the token is printed"


def test_a_token_in_the_url_is_not_printed_when_the_pin_checkout_fails(world, token_url, monkeypatch):
    url, token = token_url
    _api_pin_with(world, {".gitattributes": "*.py filter=echo\n"})
    d = _desk(world)
    # a required filter that fails, printing the member's address as git keeps it
    _point(d, monkeypatch, url, world["tmp"] / "remote-api.git", {
        "filter.echo.smudge": "sh -c 'git config remote.origin.url >&2; exit 1'", "filter.echo.required": "true"})
    refused, said = _refusal_text(lambda: griplink.checkout(d))
    leaked = token in said
    assert refused and said.startswith("api: cannot check out its pin "), "the refusal is not the one expected"
    assert "example.invalid" in said, "git's words are not in the refusal"
    assert not leaked, "the token is printed"


def test_a_token_in_the_url_is_not_printed_when_git_will_not_read_the_member(world, token_url, monkeypatch):
    url, token = token_url
    ws = world["ws"]
    api = griplink.member_dir(ws, "api")
    git(api, "config", "remote.origin.url", url)
    real = griplink.gitops.run

    def echoing(repo, *args, **kw):  # a stand-in for git that refuses the member and echoes its address
        if args[:2] == ("rev-parse", "--show-toplevel") and Path(repo) == api:
            return subprocess.CompletedProcess(["git", *args], 128, "", f"fatal: cannot read {url}\n")
        return real(repo, *args, **kw)

    monkeypatch.setattr(griplink.gitops, "run", echoing)
    refused, said = _refusal_text(lambda: griplink.status(ws))
    leaked = token in said
    assert refused and "is not read by git as a repository of its own (fatal: cannot read " in said, \
        "the refusal is not the one expected"
    assert not leaked, "the token is printed"


# ---- a checkout that stops at a later member: the members before it are checked out, and the refusal says so ----
# Checkout finishes one member before it starts the next, so when web fails, api already stands at its pin with its
# change staged. Every refusal inside the loop says its member was not checked out and names those already done.

def _pin_of(d: Path, m: str) -> str:
    return git(d, "rev-parse", f"HEAD:{m}.griplink/{griplink.PIN}")


def _web_full(monkeypatch) -> None:
    """git stops writing web's files (a full disk); api's are written as usual."""
    real = griplink._git

    def full(repo, *args, **kw):
        if args[:1] == ("checkout",) and Path(repo).name == "web" and "pull-scratch" in str(repo):
            raise griplink.gitops.GitError(args, 128, "fatal: no space left on device")
        return real(repo, *args, **kw)

    monkeypatch.setattr(griplink, "_git", full)


def _api_done_web_not(d: Path, said: str, web_before: bool) -> None:
    """The three things: api has its .git at its pin with nothing but its change, web's place is as it was, and the
    refusal names web as not checked out and api as done, never that nothing was checked out."""
    api = griplink.member_dir(d, "api")
    assert (api / ".git").is_dir() and git(api, "rev-parse", "HEAD") == _pin_of(d, "api")
    assert git(api, "status", "--porcelain") == "M  src/f2.py", git(api, "status", "--porcelain")
    web = griplink.member_dir(d, "web")
    assert web.is_dir() == web_before and (not web.exists() or not any(web.iterdir())), "web's place moved"
    assert "web was not checked out (already checked out: api)" in said, said
    assert "nothing was checked out" not in said, said
    assert _scratches(d) == []


def test_af1_web_on_no_remote_after_api_the_installed_gr2_names_api_done_then_the_printed_step_finishes(world,
                                                                                                         tmp_path):
    """Rows (1) and (4), as typed: a plain gr2 checkout in a child process, no flag, nothing patched."""
    from tests.test_checkout_other_disk import _child_env, _pin_with_link_tool_and_change
    _pin_with_link_tool_and_change(world)  # api: a new pin and a workspace change, staged at checkout
    pin = _pin_on_no_remote(world, "web")
    d = _desk(world)
    web_before = griplink.member_dir(d, "web").is_dir()
    r = _cli(d, _child_env(), "checkout")
    assert r.returncode == 3, (r.returncode, r.stdout, r.stderr)
    assert r.stderr.startswith(f"web: cannot check out its pin {pin[:12]}: its remote does not serve it ("), r.stderr
    assert (f"; web was not checked out (already checked out: api). next: push {pin[:12]} to web's remote from the "
            "desk that made it, then gr2 checkout again") in r.stderr, r.stderr
    _api_done_web_not(d, r.stderr, web_before)
    # the cause goes: web's pin reaches its remote; then the step as printed, a plain gr2 checkout
    git(griplink.member_dir(world["tmp"] / "promoter", "web"), "push", "-q", str(world["tmp"] / "remote-web.git"),
        f"{pin}:refs/heads/x")
    r = _cli(d, _child_env(), "checkout")
    assert r.returncode == 0, (r.returncode, r.stdout, r.stderr)  # api's staged change is its own, not a person's
    api, web = griplink.member_dir(d, "api"), griplink.member_dir(d, "web")
    assert git(api, "rev-parse", "HEAD") == _pin_of(d, "api") and git(api, "status", "--porcelain") == "M  src/f2.py"
    assert git(web, "rev-parse", "HEAD") == pin and git(web, "status", "--porcelain") == ""
    assert _scratches(d) == []


def test_af2_after_a_pull_web_cut_short_names_api_done_and_the_next_checkout_finishes(world, monkeypatch):
    """Row (2): a pull moves the refs, then its checkout stops at web."""
    from tests.test_checkout_other_disk import _pin_with_link_tool_and_change
    d = _desk(world)
    _pin_with_link_tool_and_change(world)
    theirs = git(world["remote"], "rev-parse", "main")
    web_before = griplink.member_dir(d, "web").is_dir()
    with monkeypatch.context() as mp:
        _web_full(mp)
        with pytest.raises(GriplinkRefusal) as exc:
            griplink.pull(d)
    said = str(exc.value)
    assert said.startswith("web: cannot check out its pin ") and (
        ": git could not write its files: fatal: no space left on device; web was not checked out (already checked "
        "out: api). next: fix what git names, then gr2 checkout again") in said, said
    assert git(d, "rev-parse", "HEAD") == theirs  # the refs moved before the checkout
    _api_done_web_not(d, said, web_before)
    griplink.checkout(d)
    web = griplink.member_dir(d, "web")
    assert git(web, "rev-parse", "HEAD") == _pin_of(d, "web") and git(web, "status", "--porcelain") == ""


def test_af3_web_on_a_full_disk_names_api_done(world, monkeypatch):
    """Row (3): a fresh desk, web's files cannot be written."""
    from tests.test_checkout_other_disk import _pin_with_link_tool_and_change
    _pin_with_link_tool_and_change(world)
    d = _desk(world)
    web_before = griplink.member_dir(d, "web").is_dir()
    _web_full(monkeypatch)
    with pytest.raises(GriplinkRefusal) as exc:
        griplink.checkout(d)
    _api_done_web_not(d, str(exc.value), web_before)


def test_af5_the_first_member_failing_names_no_done_list(world):
    """Row (5): api, first in order, fails; no list of done members and no empty brackets."""
    pin = _pin_on_no_remote(world, "api")
    d = _desk(world)
    with pytest.raises(GriplinkRefusal) as exc:
        griplink.checkout(d)
    said = str(exc.value)
    assert f"; api was not checked out. next: push {pin[:12]} to api's remote" in said, said
    assert "already" not in said and "()" not in said, said
    assert not (griplink.member_dir(d, "web") / ".git").exists()


def test_af6_a_copy_killed_while_holding_the_git_dir_leads_to_the_hidden_folder(world, tmp_path):
    """Row (6): a kill while the .git is copied under its hidden name. The text names that folder; once the files
    beside it are moved aside, it says to remove that folder; then checkout works."""
    from tests.test_checkout_other_disk import _PLANTED_CHILD, _child_env, _pin_with_link_tool_and_change
    _pin_with_link_tool_and_change(world)
    d = _desk(world)
    api = griplink.member_dir(d, "api")
    killed = _PLANTED_CHILD.replace("Path.rename = other_disk\n", (
        "Path.rename = other_disk\n"
        "import os, shutil\n"
        "real_copy = shutil.copyfile\n"
        "def kill(src, dst, *a, **kw):\n"
        "    if any(p.startswith('.git-gr2-copy-') for p in Path(dst).parts):\n"
        "        os._exit(9)\n"
        "    return real_copy(src, dst, *a, **kw)\n"
        "shutil.copyfile = kill\n"))
    assert killed.count("os._exit(9)") == 1
    r = subprocess.run([sys.executable, "-c", killed, "checkout"], cwd=d, env=_child_env(), text=True,
                       capture_output=True, timeout=600)
    assert r.returncode == 9, (r.returncode, r.stdout, r.stderr)
    held = [p.name for p in api.iterdir() if p.name.startswith(".git-gr2-copy-")]
    assert len(held) == 1 and not (api / ".git").exists(), held
    where = f"api.griplink/{griplink.PIN}"
    with pytest.raises(GriplinkRefusal) as exc:
        griplink.checkout(d)
    assert str(exc.value) == (
        f"api: {where} holds files but no checkout; nothing was checked out. next: move them aside, among them the "
        f"hidden folder {where}/{held[0]}, the git dir of a copy into place that was stopped (remove that folder), "
        "then gr2 checkout again"), str(exc.value)
    aside = tmp_path / "aside"
    aside.mkdir()
    for p in list(api.iterdir()):  # the person moves aside what they see
        if p.name != held[0]:
            p.rename(aside / p.name)
    with pytest.raises(GriplinkRefusal) as exc:
        griplink.checkout(d)
    assert str(exc.value) == (
        f"api: {where} holds no checkout, only the hidden folder {where}/{held[0]}, the git dir of a copy into place "
        "that was stopped; nothing was checked out. next: remove that folder, then gr2 checkout again"), str(exc.value)
    shutil.rmtree(api / held[0])
    griplink.checkout(d)
    assert git(api, "rev-parse", "HEAD") == _pin_of(d, "api")


def test_af6b_a_folder_named_like_it_but_no_git_dir_is_the_persons_and_never_called_removable(world):
    d = _desk(world)
    api = griplink.member_dir(d, "api")
    for name in (".git-mine", ".git-gr2-copy-abcd1234"):  # the second named as gr2 names it, but it holds my notes
        (api / name).mkdir(parents=True)
        (api / name / "notes.txt").write_text("mine\n")
    with pytest.raises(GriplinkRefusal) as exc:
        griplink.checkout(d)
    assert str(exc.value) == (f"api: api.griplink/{griplink.PIN} holds files but no checkout; nothing was checked "
                              "out. next: move them aside, then gr2 checkout again"), str(exc.value)


@pytest.mark.parametrize("name", [".git-template", ".git-abcd1234"])
def test_af6c_a_persons_hook_template_is_never_called_removable(world, name):
    """Only names git keeps in a git dir, and a name close to gr2's: still the person's, since gr2 did not name it."""
    d = _desk(world)
    hook = griplink.member_dir(d, "api") / name / "hooks" / "pre-commit"
    hook.parent.mkdir(parents=True)
    hook.write_text("#!/bin/sh\necho mine\n")
    with pytest.raises(GriplinkRefusal) as exc:
        griplink.checkout(d)
    assert str(exc.value) == (f"api: api.griplink/{griplink.PIN} holds files but no checkout; nothing was checked "
                              "out. next: move them aside, then gr2 checkout again"), str(exc.value)
    assert hook.read_text() == "#!/bin/sh\necho mine\n"


def test_af6d_a_hidden_folder_that_cannot_be_listed_is_refused_and_not_called_removable(world, monkeypatch):
    d = _desk(world)
    held = griplink.member_dir(d, "api") / ".git-gr2-copy-abcd1234"
    held.mkdir(parents=True)
    real = griplink.os.listdir

    def listdir(path="."):
        if str(path) == str(held):
            raise PermissionError(13, "Permission denied", str(path))
        return real(path)

    monkeypatch.setattr(griplink.os, "listdir", listdir)
    with pytest.raises(GriplinkRefusal) as exc:
        griplink.checkout(d)
    assert str(exc.value) == (f"api: api.griplink/{griplink.PIN} holds files but no checkout; nothing was checked "
                              "out. next: move them aside, then gr2 checkout again"), str(exc.value)


# ---- the fetch by id: "does not serve" only when git's own words say the remote refused or lacks the pin ----

def _served_by_id_only(w: dict) -> str:
    api = griplink.member_dir(w["ws"], "api")
    (api / "src" / "f1.py").write_text("on a pull request head, on no branch\n")
    git(api, "commit", "-q", "-am", "review head")
    pin = git(api, "rev-parse", "HEAD")
    git(api, "push", "-q", f"file://{w['tmp'] / 'remote-api.git'}", f"{pin}:refs/pull/1/head")
    git(w["ws"], "update-index", "--cacheinfo", f"160000,{pin},api.griplink/{griplink.PIN}")
    griplink._cut(w["ws"], "pin api", [git(w["ws"], "rev-parse", "HEAD")])
    griplink.push(w["ws"])
    return pin


@pytest.mark.parametrize("rc,words", [(128, "fatal: the remote end hung up unexpectedly\n"), (124, "")],
                         ids=["cut-short", "timed-out"])
def test_ag1_a_fetch_that_fails_for_another_reason_is_not_read_as_a_no(file_world, monkeypatch, rc, words):
    pin = _served_by_id_only(file_world)
    d = _desk(file_world)
    real = griplink.gitops.run

    def failing(repo, *args, **kw):
        if args[:1] == ("fetch",) and "pull-scratch" in str(repo):
            return subprocess.CompletedProcess(["git", *args], rc, "", words)
        return real(repo, *args, **kw)

    with monkeypatch.context() as mp:
        mp.setattr(griplink.gitops, "run", failing)
        with pytest.raises(GriplinkRefusal) as exc:
            griplink.checkout(d)
    said = str(exc.value)
    assert "does not serve" not in said, said
    assert said.startswith(f"api: cannot check out its pin {pin[:12]}: its remote could not be asked for it ("), said
    assert said.endswith("; api was not checked out. next: fix what git names, then gr2 checkout again"), said
    griplink.checkout(d)  # the remote does serve it
    assert git(griplink.member_dir(d, "api"), "rev-parse", "HEAD") == pin


@pytest.mark.parametrize("proto", ["0", "2"])
def test_ag2_a_remote_that_lacks_the_pin_does_not_serve_it_in_either_protocol(world, monkeypatch, proto):
    pin = _pin_on_no_remote(world)
    d = _desk(world)
    monkeypatch.setenv("GIT_CONFIG_COUNT", "1")
    monkeypatch.setenv("GIT_CONFIG_KEY_0", "protocol.version")
    monkeypatch.setenv("GIT_CONFIG_VALUE_0", proto)
    monkeypatch.setenv("LC_ALL", "de_DE.UTF-8")  # gr2 asks git in C whatever the person's language
    with pytest.raises(GriplinkRefusal) as exc:
        griplink.checkout(d)
    assert str(exc.value).startswith(f"api: cannot check out its pin {pin[:12]}: its remote does not serve it ("), \
        str(exc.value)


def test_ag3_a_clone_that_fails_after_api_names_api_done(world):
    d = _desk(world)
    git(d, "config", "-f", str(d / ".gitmodules"), "submodule.web.url", str(world["tmp"] / "gone.git"))
    with pytest.raises(GriplinkRefusal) as exc:
        griplink.checkout(d)
    said = str(exc.value)
    assert said.startswith("web: cannot clone it from ") and "; web was not checked out (already checked out: api). " \
        "next: check the url in .gitmodules, then gr2 checkout again" in said, said
    assert (griplink.member_dir(d, "api") / ".git").is_dir() and not (griplink.member_dir(d, "web") / ".git").exists()


def test_ag2b_the_fetch_by_id_is_read_in_git_s_own_words_whatever_the_language(world, monkeypatch):
    """A stand-in for a git that speaks German unless asked in C: the refusal is read only in C."""
    pin = _pin_on_no_remote(world)
    d = _desk(world)
    real = griplink.gitops.run

    def german(repo, *args, **kw):
        if args[:1] == ("fetch",) and "pull-scratch" in str(repo):
            c = (kw.get("env") or {}).get("LC_ALL") == "C"
            words = "fatal: git upload-pack: not our ref" if c else "fatal: git upload-pack: keine unsere Referenz"
            return subprocess.CompletedProcess(["git", *args], 128, "", words + f" {pin}\n")
        return real(repo, *args, **kw)

    monkeypatch.setattr(griplink.gitops, "run", german)
    with pytest.raises(GriplinkRefusal) as exc:
        griplink.checkout(d)
    assert str(exc.value).startswith(f"api: cannot check out its pin {pin[:12]}: its remote does not serve it ("), \
        str(exc.value)
