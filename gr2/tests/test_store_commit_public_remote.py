"""store commit tells, after the commit, when the commit just added a member's unpushed work (a layer) that a remote
of the workspace would receive undeclared. The commit itself, its exit code, stdout and --json are what they were;
the note is on stderr. The judge is the push's own (`store_visibility.undeclared_work`), so the note and store push's
refusal cannot disagree about which address reads public.

The made-up remotes take a branch by a fetch, never by a push of main; the root works on `work`, and the members'
upstream is `trunk`, so the ways on the note prints can be run as printed.
"""
from __future__ import annotations

import json
import shlex
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

from tests.test_store_git_native_smoke import configure_identity, git, gr2

FIXED_DATE = "2026-01-02T03:04:05Z"


def _seed(bare: Path, work: Path, branch: str) -> None:
    """A made-up bare repo takes `branch` from `work` by a fetch: what a push would leave there."""
    git(bare.parent, "--git-dir", str(bare), "fetch", "-q", str(work), f"HEAD:refs/heads/{branch}")


def _member(tmp_path: Path, name: str) -> Path:
    bare = tmp_path / f"{name}.git"
    git(tmp_path, "init", "-q", "--bare", "-b", "trunk", str(bare))
    seed = tmp_path / f"seed-{name}"
    git(tmp_path, "init", "-q", "-b", "trunk", str(seed))
    configure_identity(seed)
    (seed / "README.md").write_text(f"{name}\n")
    git(seed, "add", "README.md")
    git(seed, "commit", "-q", "-m", "initial")
    _seed(bare, seed, "trunk")
    return bare


def _store(tmp_path: Path, *remotes: tuple[str, str], paths: tuple[str, ...] = ("alpha", "beta"),
           names: dict[str, str] | None = None) -> Path:
    """A full-mode store of members at `paths`, each named as its path unless `names` names it otherwise, on branch
    `work`, one first commit, and the given (name, address) remotes."""
    root = tmp_path / "workspace"
    root.mkdir()
    for path in paths:
        git(root, "clone", "-q", str(_member(tmp_path, path)), path)
        configure_identity(root / path)
    gr2(root, "init")
    configure_identity(root)
    text = (root / "grip.toml").read_text(encoding="utf-8")
    for path, name in (names or {}).items():
        text = text.replace(f'name = "{path}"', f'name = "{name}"', 1)
    (root / "grip.toml").write_text('mode = "full"\n' + text, encoding="utf-8")
    gr2(root, "commit", "-m", "first")
    git(root, "switch", "-q", "-c", "work")
    for name, address in remotes:
        git(root, "remote", "add", name, address)
    return root


def _advance(root: Path, member: str, *, pushed: bool = False) -> str:
    work = root / member
    marker = work / f"{member}-{len(list(work.glob('*.txt')))}.txt"
    marker.write_text("moved\n")
    git(work, "add", marker.name)
    git(work, "commit", "-q", "-m", f"{member} moved")
    if pushed:
        _seed(root.parent / f"{member}.git", work, "trunk")
    return git(work, "rev-parse", "HEAD").stdout.strip()


def _bare(tmp_path: Path, name: str = "root.git") -> Path:
    bare = tmp_path / name
    git(tmp_path, "init", "-q", "--bare", "-b", "work", str(bare))
    return bare


def _public(bare: Path) -> str:
    """Names a host, so it reads public, yet is the bare repo, so a push to it can be observed."""
    return f"file://localhost{bare}"


def _clean(result: subprocess.CompletedProcess[str]) -> None:
    assert "Traceback" not in result.stderr, result.stderr


@pytest.fixture
def fixed_dates(monkeypatch):
    """Same inputs, same commit ids: two stores built at the same path can be compared as bytes."""
    monkeypatch.setenv("GIT_AUTHOR_DATE", FIXED_DATE)
    monkeypatch.setenv("GIT_COMMITTER_DATE", FIXED_DATE)


def _today(tmp_path: Path, *args: str) -> tuple[subprocess.CompletedProcess[str], str]:
    """The verb on a store with alpha unpushed and NO remote, at `tmp_path/run`: what it prints and the commit it makes
    when nothing can be told. The store is then moved aside (a rename, nothing removed) so the next build takes the
    same path."""
    run = tmp_path / "run"
    run.mkdir()
    root = _store(run)
    _advance(root, "alpha")
    result = gr2(root, *args, check=False)
    head = git(root, "rev-parse", "HEAD").stdout.strip()
    run.rename(tmp_path / "today")
    return result, head


# ---- 1 and 10: the note, from the real verb in a child process with nothing patched; all else byte for byte

def test_1_a_new_layer_with_a_public_origin_prints_the_note_and_changes_nothing_else(tmp_path, fixed_dates):
    today, today_head = _today(tmp_path, "commit", "-m", "save")
    run = tmp_path / "run"
    run.mkdir()
    bare = _bare(run)
    root = _store(run, ("origin", _public(bare)))
    pin = _advance(root, "alpha")
    result = gr2(root, "commit", "-m", "save", check=False)
    _clean(result)
    assert (result.returncode, result.stdout) == (today.returncode, today.stdout) == (0, today.stdout)
    assert git(root, "rev-parse", "HEAD").stdout.strip() == today_head   # the commit itself, as bytes
    assert today.stderr == ""
    lines = result.stderr.splitlines()
    assert lines[0] == (f"note: alpha's unpushed work now lies in this workspace's history, and the remote origin "
                        f"({_public(bare)}) reads public: no declaration in grip.toml names it. A plain git push would "
                        f"send that work there, and gr2 store push will refuse it.")
    assert lines[1:5] == [f"If everyone who can read {_public(bare)} may read alpha, declare it in grip.toml (gr2 does "
                          f"not check the host; the lines are your claim):",
                          "  [store]", '  visibility = "private"', f'  origin = "{_public(bare)}"']
    assert lines[5] == (f"If not, while this commit is pushed nowhere: take it back and keep the files "
                        f"(git -C {shlex.quote(str(root))} reset --soft 'HEAD~1'); push alpha "
                        f"(git -C {shlex.quote(str(root / 'alpha'))} push origin HEAD:trunk); then commit again.")
    assert lines[6:] == ["To keep such work out of the next commit, push alpha before you commit."]
    assert pin[:12] in result.stdout


def test_1b_json_output_is_byte_for_byte_what_it_was(tmp_path, fixed_dates):
    today, _ = _today(tmp_path, "commit", "-m", "save", "--json")
    run = tmp_path / "run"
    run.mkdir()
    root = _store(run, ("origin", _public(_bare(run))))
    _advance(root, "alpha")
    result = gr2(root, "commit", "-m", "save", "--json", check=False)
    assert (result.returncode, result.stdout) == (0, today.stdout)
    assert json.loads(result.stdout)["layered"] == ["alpha"]
    assert result.stderr.startswith("note: alpha's unpushed work")


# ---- 2, 3, 4, 9: no note

def test_2_no_remote_no_note(tmp_path):
    root = _store(tmp_path)
    _advance(root, "alpha")
    result = gr2(root, "commit", "-m", "save", check=False)
    assert (result.returncode, result.stderr) == (0, "")
    assert "carried as a layer" in result.stdout


@pytest.mark.parametrize("shape", ["path", "file-url"])
def test_3_a_host_local_remote_gets_no_note(tmp_path, shape):
    bare = _bare(tmp_path)
    root = _store(tmp_path, ("origin", str(bare) if shape == "path" else f"file://{bare}"))
    _advance(root, "alpha")
    result = gr2(root, "commit", "-m", "save", check=False)
    assert (result.returncode, result.stderr) == (0, "")


def test_4_a_declaration_in_the_working_grip_toml_is_honoured_by_the_commit_that_records_it(tmp_path):
    bare = _bare(tmp_path)
    root = _store(tmp_path, ("origin", _public(bare)))
    path = root / "grip.toml"
    path.write_text(path.read_text() + f'\n[store]\nvisibility = "private"\norigin = "{_public(bare)}"\n')
    _advance(root, "alpha")
    result = gr2(root, "commit", "-m", "save", check=False)
    assert (result.returncode, result.stderr) == (0, "")


def test_9_a_pushed_pin_carries_no_layer_and_gets_no_note(tmp_path):
    root = _store(tmp_path, ("origin", _public(_bare(tmp_path))))
    _advance(root, "alpha", pushed=True)
    result = gr2(root, "commit", "-m", "save", check=False)
    assert (result.returncode, result.stderr) == (0, "")
    assert "carried as a layer" not in result.stdout


def test_the_second_commit_with_no_new_layer_prints_nothing(tmp_path):
    root = _store(tmp_path, ("origin", _public(_bare(tmp_path))))
    _advance(root, "alpha")
    first = gr2(root, "commit", "-m", "save", check=False)
    assert first.stderr.startswith("note: alpha's"), first.stderr
    _advance(root, "beta", pushed=True)
    second = gr2(root, "commit", "-m", "beta only", check=False)
    assert (second.returncode, second.stderr) == (0, "")
    assert "alpha: pin" in second.stdout   # alpha's layer is still carried, and still said on stdout as today


# ---- 5, 6: every remote and every push URL

def test_5_a_public_mirror_beside_a_host_local_origin_is_told(tmp_path):
    mirror = _bare(tmp_path, "mirror.git")
    root = _store(tmp_path, ("origin", str(_bare(tmp_path))), ("mirror", _public(mirror)))
    _advance(root, "alpha")
    result = gr2(root, "commit", "-m", "save", check=False)
    assert result.returncode == 0
    first = result.stderr.splitlines()[0]
    assert f"the remote mirror ({_public(mirror)}) reads public" in first
    assert first.endswith("A plain git push would send that work there.")   # store push sends to origin only


def test_6_a_public_push_url_behind_a_host_local_fetch_url_is_told(tmp_path):
    bare = _bare(tmp_path)
    root = _store(tmp_path, ("origin", str(bare)))
    git(root, "remote", "set-url", "--push", "origin", _public(bare))
    _advance(root, "alpha")
    result = gr2(root, "commit", "-m", "save", check=False)
    assert result.returncode == 0
    assert f"the remote origin ({_public(bare)}) reads public" in result.stderr


# ---- 7: the other verbs that write the commit

def test_7a_store_snapshot_tells_the_same(tmp_path):
    root = _store(tmp_path, ("origin", _public(_bare(tmp_path))))
    _advance(root, "alpha")
    result = gr2(root, "snapshot", "-m", "save", check=False)
    assert result.returncode == 0 and result.stdout.startswith("grip snapshot ")
    assert result.stderr.startswith("note: alpha's unpushed work"), result.stderr


def test_7b_push_snapshot_to_a_public_origin_says_it_once_by_its_own_refusal(tmp_path):
    bare = _bare(tmp_path)
    root = _store(tmp_path, ("origin", _public(bare)))
    _advance(root, "alpha")
    result = gr2(root, "push", "--snapshot", check=False)
    _clean(result)
    assert result.returncode == 2
    assert "visibility_mismatch: this store carries layers" in result.stderr
    assert "note:" not in result.stderr
    assert git(bare, "for-each-ref").stdout == ""


def test_7c_push_snapshot_tells_a_public_mirror_the_push_does_not_judge(tmp_path):
    origin, mirror = _bare(tmp_path), _bare(tmp_path, "mirror.git")
    root = _store(tmp_path, ("origin", str(origin)), ("mirror", _public(mirror)))
    _advance(root, "alpha")
    result = gr2(root, "push", "--snapshot", check=False)
    _clean(result)
    assert result.returncode == 0, result.stderr
    assert f"the remote mirror ({_public(mirror)}) reads public" in result.stderr
    # the commit went on to origin, so taking it back is no longer a way on and is not offered
    assert ("If not, keep this branch away from mirror: store push --snapshot sends this commit on to origin, so "
            "taking it back is not offered here.") in result.stderr.splitlines()
    assert "reset --soft" not in result.stderr
    assert git(origin, "rev-parse", "refs/heads/work").stdout.strip() == git(root, "rev-parse", "HEAD").stdout.strip()


def test_7d_push_snapshot_json_carries_the_note_in_its_notes_and_leaves_stderr_empty(tmp_path):
    origin, mirror = _bare(tmp_path), _bare(tmp_path, "mirror.git")
    root = _store(tmp_path, ("origin", str(origin)), ("mirror", _public(mirror)))
    _advance(root, "alpha")
    result = gr2(root, "push", "--snapshot", "--json", check=False)
    assert (result.returncode, result.stderr) == (0, "")
    notes = json.loads(result.stdout)["notes"]
    # one text, its lines kept, ahead of the push's own notes
    note = notes[0].splitlines()
    assert note[0].startswith("note: alpha's unpushed work now lies in this workspace's history, and the remote "
                              f"mirror ({_public(mirror)}) reads public")
    assert note[-2] == ("If not, keep this branch away from mirror: store push --snapshot sends this commit on to "
                        "origin, so taking it back is not offered here.")
    assert not any(text.startswith("note:") for text in notes[1:])


def test_7e_push_snapshot_json_with_no_note_is_byte_for_byte_what_it_was(tmp_path, fixed_dates):
    def pushed(mirror: str | None) -> subprocess.CompletedProcess[str]:
        run = tmp_path / "run"
        run.mkdir()
        mirrors = [("mirror", mirror.format(run=run))] if mirror else []
        root = _store(run, ("origin", str(_bare(run))), *mirrors)
        if mirror:
            _bare(run, "mirror.git")
        _advance(root, "alpha")
        result = gr2(root, "push", "--snapshot", "--json", check=False)
        run.rename(tmp_path / ("today" if mirror is None else "mirrored"))
        return result

    today = pushed(None)
    result = pushed("{run}/mirror.git")   # a host-local mirror: nothing to tell
    assert (result.returncode, result.stderr, result.stdout) == (0, "", today.stdout)
    # only the push's own note, as the base prints it: nothing of the commit's, not even an empty text
    assert today.stderr == "" and json.loads(today.stdout)["notes"] == [
        "added to remote.origin.fetch: "
        "+refs/dev.synapt.grip/__branches__/*:refs/remotes/origin/dev.synapt.grip/__branches__/*"]


# ---- two members, a password, a remote that cannot be read

def test_two_members_with_new_layers_are_both_named_and_both_pushes_printed(tmp_path):
    root = _store(tmp_path, ("origin", _public(_bare(tmp_path))))
    _advance(root, "alpha")
    _advance(root, "beta")
    result = gr2(root, "commit", "-m", "save", check=False)
    lines = result.stderr.splitlines()
    assert lines[0].startswith("note: alpha and beta's unpushed work"), lines
    assert (f"push alpha and beta (git -C {shlex.quote(str(root / 'alpha'))} push origin HEAD:trunk; "
            f"git -C {shlex.quote(str(root / 'beta'))} push origin HEAD:trunk)") in lines[-2]
    assert lines[-1] == "To keep such work out of the next commit, push alpha and beta before you commit."


@pytest.mark.parametrize("host", ["git.example.invalid/ws.git", "github.com/example-org/ws.git"])
def test_an_address_with_a_password_never_shows_it(tmp_path, host):
    root = _store(tmp_path, ("origin", f"https://someone:s3cret-pw@{host}"))
    _advance(root, "alpha")
    result = gr2(root, "commit", "-m", "save", check=False)
    _clean(result)
    assert result.returncode == 0
    assert "note:" in result.stderr and "s3cret" not in result.stderr and "s3cret" not in result.stdout
    if host.startswith("github.com"):   # the same repository without the credential: a declaration that matches
        assert f'  origin = "https://{host}"' in result.stderr.splitlines()
    else:
        assert "carries a credential" in result.stderr


@pytest.mark.skipif(sys.platform == "win32", reason="the failing git is a POSIX sh script found on a colon PATH")
def test_remotes_that_cannot_be_read_are_said_so_and_the_commit_stands(tmp_path, monkeypatch):
    root = _store(tmp_path, ("origin", _public(_bare(tmp_path))))
    _advance(root, "alpha")
    real = shutil.which("git")
    shim = tmp_path / "shim"
    shim.mkdir()
    (shim / "git").write_text(f'#!/bin/sh\nfor a; do [ "$a" = get-url ] && exit 128; done\nexec {shlex.quote(real)} "$@"\n')
    (shim / "git").chmod(0o755)
    monkeypatch.setenv("PATH", f"{shim}:{Path(real).parent}")   # only the read of a remote's address fails
    result = gr2(root, "commit", "-m", "save", check=False)
    _clean(result)
    assert result.returncode == 0
    assert result.stderr.splitlines() == ["note: this commit carries a member's unpushed work, and whether a remote of "
                                          "this workspace reads public could not be checked"]


def test_a_push_address_urlsplit_cannot_read_reads_public_and_the_commit_stands(tmp_path):
    root = _store(tmp_path, ("origin", _public(_bare(tmp_path))))
    git(root, "remote", "set-url", "--push", "origin", "http://[bad")   # urlsplit raises ValueError on it
    before = git(root, "rev-parse", "HEAD").stdout.strip()
    pin = _advance(root, "alpha")
    result = gr2(root, "commit", "-m", "save", check=False)
    _clean(result)
    assert result.returncode == 0
    assert git(root, "rev-parse", "HEAD~1").stdout.strip() == before
    assert pin[:12] in result.stdout
    assert "the remote origin (http://[bad) reads public" in result.stderr.splitlines()[0]
    assert "could not be checked" not in result.stderr


def test_a_public_origin_beside_a_mirror_urlsplit_cannot_read_is_still_named(tmp_path):
    root = _store(tmp_path, ("origin", _public(_bare(tmp_path))), ("mirror", "http://[bad"))
    _advance(root, "alpha")
    result = gr2(root, "commit", "-m", "save", check=False)
    _clean(result)
    assert result.returncode == 0
    first = result.stderr.splitlines()[0]
    assert f"origin ({_public(tmp_path / 'root.git')})" in first and "mirror (http://[bad)" in first


# --to refuses such an address before any of this (it "cannot be parsed"); a remote set by hand does not
def test_store_push_with_no_layer_to_an_address_urlsplit_cannot_read_reaches_git(tmp_path):
    root = _store(tmp_path, ("origin", "http://[bad"))
    result = gr2(root, "push", check=False)
    _clean(result)
    assert result.returncode != 0
    assert "visibility" not in result.stderr
    assert "fatal:" in result.stderr, result.stderr   # the rest is curl's own words, which differ by version


def test_store_push_with_a_layer_to_an_address_urlsplit_cannot_read_refuses_it(tmp_path):
    root = _store(tmp_path, ("origin", "http://[bad"))
    _advance(root, "alpha")
    gr2(root, "commit", "-m", "save")
    result = gr2(root, "push", check=False)
    _clean(result)
    assert result.returncode == 2
    assert "visibility_mismatch: this store carries layers" in result.stderr


@pytest.mark.skipif(sys.platform == "win32", reason="the stand-in for ssh is a POSIX sh script")
def test_the_pre_push_hook_lets_a_push_to_an_address_urlsplit_cannot_read_through(tmp_path, monkeypatch):
    """git takes a bracketed host name that urlsplit cannot read, connects (here to a stand-in for ssh that serves a
    local bare repo) and only then runs the hook, so a real git push hands the hook that very address."""
    root = _store(tmp_path)
    bare = _bare(tmp_path)
    ssh = tmp_path / "ssh"
    ssh.write_text(f"#!/bin/sh\nexec git receive-pack {shlex.quote(str(bare))}\n")
    ssh.chmod(0o755)
    monkeypatch.setenv("GIT_SSH_COMMAND", str(ssh))
    result = git(root, "push", "ssh://git@[myhost]:22/x.git", "HEAD:refs/heads/work", check=False)
    _clean(result)
    assert result.returncode == 0, result.stderr
    assert git(bare, "rev-parse", "refs/heads/work").stdout.strip() == git(root, "rev-parse", "HEAD").stdout.strip()


# ---- the ways on, run as printed

def _printed(stderr: str, start: str) -> list[str]:
    """The commands in the parentheses of the note line that starts with `start`."""
    line = next(line for line in stderr.splitlines() if line.startswith(start))
    commands = [part.split(")")[0] for part in line.split("(")[1:]]
    return [c for chunk in commands for c in chunk.split("; ") if c.startswith("git ")]


def test_way_on_declare_the_lines_as_printed_then_store_push_goes(tmp_path):
    bare = _bare(tmp_path)
    root = _store(tmp_path, ("origin", _public(bare)))
    _advance(root, "alpha")
    note = gr2(root, "commit", "-m", "save", check=False).stderr.splitlines()
    pasted = [line[2:] for line in note if line.startswith("  ")]
    path = root / "grip.toml"
    path.write_text(path.read_text() + "\n" + "\n".join(pasted) + "\n")
    declared = gr2(root, "commit", "-m", "declare", check=False)
    assert (declared.returncode, declared.stderr) == (0, "")
    pushed = gr2(root, "push", check=False)
    assert pushed.returncode == 0, pushed.stderr
    assert git(bare, "rev-parse", "refs/heads/work").stdout.strip() == git(root, "rev-parse", "HEAD").stdout.strip()


@pytest.mark.parametrize("in_a_row", [1, 2])
def test_way_on_take_back_push_the_member_commit_again_then_store_push_goes(tmp_path, in_a_row):
    bare = _bare(tmp_path)
    root = _store(tmp_path, ("origin", _public(bare)))
    for _ in range(in_a_row):
        _advance(root, "alpha")
        note = gr2(root, "commit", "-m", "save", check=False).stderr
    commands = _printed(note, "If not, while")
    assert f"reset --soft 'HEAD~{in_a_row}'" in commands[0]
    for command in commands:   # run as printed, by a shell
        done = subprocess.run(["bash", "-c", command], capture_output=True, text=True, stdin=subprocess.DEVNULL)
        assert done.returncode == 0, (command, done.stderr)
    again = gr2(root, "commit", "-m", "save again", check=False)
    assert (again.returncode, again.stderr) == (0, ""), again.stderr
    pushed = gr2(root, "push", check=False)
    assert pushed.returncode == 0, pushed.stderr
    assert "/layers/" not in git(bare, "log", "--name-only", "--format=", "refs/heads/work").stdout


def test_an_older_layer_below_a_clean_commit_with_a_new_one_on_top_is_taken_back_whole(tmp_path):
    root = _store(tmp_path, ("origin", _public(_bare(tmp_path))))
    _advance(root, "alpha")
    gr2(root, "commit", "-m", "alpha layered")
    _seed(tmp_path / "alpha.git", root / "alpha", "trunk")
    _advance(root, "beta", pushed=True)
    assert gr2(root, "commit", "-m", "clean").stderr == ""   # no new layer: nothing said
    _advance(root, "beta")
    note = gr2(root, "commit", "-m", "beta layered", check=False).stderr
    assert "reset --soft 'HEAD~3'" in _printed(note, "If not, while")[0]


def _layered_row(tmp_path: Path, commits: int) -> tuple[Path, str]:
    """A store with a public origin whose last `commits` commits each add a layer of alpha."""
    tmp_path.mkdir()
    url = _public(_bare(tmp_path))
    root = _store(tmp_path, ("origin", url))
    for _ in range(commits):
        _advance(root, "alpha")
        gr2(root, "commit", "-m", "save")
    return root, url


def test_the_take_back_search_asks_the_judge_as_often_for_ten_layered_commits_as_for_three(tmp_path, monkeypatch):
    """Each asking of the judge reads the whole history below, so asking once per commit stepped over grew with the
    square of the row; the search steps below the oldest commit that wrote the held layers in one walk."""
    from gr2.python_cli import grip_cli, store_visibility

    real, calls = store_visibility.undeclared_work, []

    def counted(*args, **kwargs):
        calls.append(args[1])
        return real(*args, **kwargs)
    monkeypatch.setattr(store_visibility, "undeclared_work", counted)
    asked = {}
    for commits in (3, 10):
        root, url = _layered_row(tmp_path / f"row-{commits}", commits)
        calls.clear()
        assert grip_cli._commits_to_take_back(root, [url]) == commits
        asked[commits] = len(calls)
    assert asked[3] == asked[10], asked


def test_a_member_a_record_names_only_above_the_step_is_held_again_below_it_and_taken_back_too(tmp_path):
    """alpha's layer, beta's, a record naming alpha, beta's again: at HEAD only beta is held, and below beta's oldest
    layer alpha's layer has no record over it, so the search asks again and steps below alpha's as well."""
    from tests.test_store_push_private_record import _add_legacy_record

    root = _store(tmp_path, ("origin", _public(_bare(tmp_path))))
    _advance(root, "alpha")
    gr2(root, "commit", "-m", "alpha layered")
    _advance(root, "beta")
    gr2(root, "commit", "-m", "beta layered")
    _add_legacy_record(root, "public")
    _advance(root, "beta")
    note = gr2(root, "commit", "-m", "beta layered again", check=False).stderr
    assert note.startswith("note: beta's unpushed work"), note
    assert "reset --soft 'HEAD~4'" in _printed(note, "If not, while")[0]


def test_a_member_named_a_bracket_b_beside_a_member_ab_takes_back_only_its_own_commits(tmp_path):
    """ab's layer with a record naming it, then a[b]'s layer: only a[b] is held. To git a[b] is a pattern that names ab
    too; a walk over layer files read as patterns would find ab's first commit. The folder walk does not, and the row below
    this one shows what it can still find."""
    from tests.test_store_push_private_record import _add_legacy_record

    # .gitinclude refuses a[b] as a path, so the member at ax is named a[b]
    root = _store(tmp_path, ("origin", _public(_bare(tmp_path))), paths=("ab", "ax"), names={"ax": "a[b]"})
    _advance(root, "ab")
    gr2(root, "commit", "-m", "ab layered")
    _add_legacy_record(root, "public", member="ab")
    _advance(root, "ax")
    note = gr2(root, "commit", "-m", "a[b] layered", check=False).stderr
    assert note.startswith("note: a[b]'s unpushed work"), note
    assert "reset --soft 'HEAD~1'" in _printed(note, "If not, while")[0]


def test_a_blob_where_member_ab_keeps_its_layers_is_not_found_by_member_a_bracket_b(tmp_path):
    """git matches a pattern pathspec against a whole path, so the folder a[b]/layers names only a path that ends where
    that folder does: a blob at ab/layers, which gr2 never writes, put there by hand. Read as a pattern, the walk finds
    that commit too and takes back one commit too many."""
    root = _store(tmp_path, ("origin", _public(_bare(tmp_path))), paths=("ab", "ax"), names={"ax": "a[b]"})
    blob = git(root, "hash-object", "-w", "--", "grip.toml").stdout.strip()
    git(root, "update-index", "--add", "--cacheinfo", f"100644,{blob},.grip/fields/ab/layers")
    git(root, "commit", "-q", "--no-verify", "-m", "a blob in ab's folder")
    _advance(root, "ax")
    note = gr2(root, "commit", "-m", "a[b] layered", check=False).stderr
    assert note.startswith("note: a[b]'s unpushed work"), note
    assert "reset --soft 'HEAD~1'" in _printed(note, "If not, while")[0]


def test_a_field_commit_in_a_straight_row_is_itself_a_commit_that_wrote_and_is_taken_back(tmp_path):
    """A field-commit names its layer by commit, not by path, so no walk over paths finds it. gr2 writes one with no
    parent and carries it as a parent of a merge; a field-commit with a parent of its own in a straight row is made
    here by hand: the field-commit, a clean commit, then beta's layer. All three are taken back."""
    from gr2.python_cli import grip_cli
    from gr2.python_cli import member_field_tree as mft

    root = _store(tmp_path, ("origin", _public(_bare(tmp_path))))
    below = git(root, "rev-parse", "HEAD").stdout.strip()
    _advance(root, "alpha")
    gr2(root, "commit", "-m", "alpha layered")
    got = grip_cli._field_record(root, {"name": "alpha", "path": "alpha", "upstream": "origin/trunk"}, "HEAD")
    assert got["layers"], got   # the field-commit has a layer to hold
    url = git(root / "alpha", "remote", "get-url", "origin").stdout.strip()
    field = mft.commit(root, dict(kind=mft.KIND_REPO, pin=got["pin"], url=url, ref="trunk", covered_by="refs/heads/trunk",
                                  covered_test=mft.COVER_REACHABLE, records=got["records"], layers=got["layers"]),
                       "record")
    field = git(root, "commit-tree", f"{field}^{{tree}}", "-p", below, "-m", "a field-commit in the row").stdout.strip()
    clean = git(root, "commit-tree", f"{below}^{{tree}}", "-p", field, "-m", "clean").stdout.strip()
    git(root, "update-ref", "HEAD", clean)
    git(root, "reset", "-q")
    git(root / "alpha", "reset", "-q", "--hard", "origin/trunk")
    _advance(root, "beta")
    note = gr2(root, "commit", "-m", "beta layered", check=False).stderr
    assert note.startswith("note: beta's unpushed work"), note
    assert "reset --soft 'HEAD~3'" in _printed(note, "If not, while")[0]


def test_with_no_commit_below_to_take_back_to_the_note_says_it_stays_unpushable(tmp_path):
    root = _store(tmp_path, ("origin", _public(_bare(tmp_path))))
    git(root, "checkout", "-q", "--orphan", "fresh")
    _advance(root, "alpha")
    note = gr2(root, "commit", "-m", "save", check=False).stderr.splitlines()
    assert "If not, this commit stays unpushable by gr2 until the workspace is declared." in note
