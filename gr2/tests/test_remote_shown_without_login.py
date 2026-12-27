"""Every message that names a remote shows it without the login the address carries.

A remote may be written with a user and a password or token in it (`https://user:token@host/path`). Each place below
prints such an address on a refusal or a report line; it shows it through `read_review._redact`, which keeps the host
and the path and puts `***` where the login was. What goes to git keeps the login, and so does what is written down.
git's own words are already safe: git leaves the login out of the addresses it prints, and gitops masks the rest.

Rows:
  S1 each print site (one row per site) shows `***@host`, never the login
  S2 an address with no login prints as before
  S3 git still gets the address with its login: the clone argument, and the seeded checkout's origin
  S4 a refusal over grip.toml leaves grip.toml unchanged, byte for byte
  S5 SWEEP: a store root whose every remote carries a login; the read-only verbs `status`,
     `footprint`, `store status`, `store status --json`, `store log`, `sync status` and `review list` print the
     login nowhere
Each S1 row goes red when `_redact` is taken out of its own site.
"""
from __future__ import annotations

import subprocess
import types
from pathlib import Path

import pytest

from gr2.python_cli import app, clone_exec, gitops, grip, grip_cli, griplink, review, sync_wait
from tests.test_store_git_native_smoke import configure_identity, git, gr2  # noqa: F401
from tests.test_store_push_private_record import gr2_top
from tests.test_store_shadow_s1 import _store

SECRET = "not-a-real-secret"
ADDRESS = f"https://someone:{SECRET}@host.example/x.git"
OTHER = f"https://someone:{SECRET}@host.example/other.git"


def _missing(tmp_path: Path) -> str:
    """An address with a login whose path holds no repository, so the real git call fails."""
    return f"file://someone:{SECRET}@localhost{tmp_path}/missing.git"


def _bare(path: Path, origin: str | None = None) -> Path:
    subprocess.run(["git", "init", "-q", "--bare", str(path)], check=True)
    if origin:
        subprocess.run(["git", "-C", str(path), "remote", "add", "origin", origin], check=True)
    return path


def _with_branch(tmp_path: Path) -> Path:
    """A bare repository with a main branch, for a seed whose cache has the branch."""
    ref = _bare(tmp_path / "ref.git")
    work = tmp_path / "seedwork"
    subprocess.run(["git", "clone", "-q", str(ref), str(work)], check=True, capture_output=True)
    subprocess.run(["git", "-C", str(work), "-c", "user.name=t", "-c", "user.email=t@example.invalid", "commit", "-q",
                    "--allow-empty", "-m", "x"], check=True)
    subprocess.run(["git", "-C", str(work), "push", "-q", "origin", "HEAD:main"], check=True, capture_output=True)
    return ref


def _clone_standing_in(rc: int, calls: list | None = None):
    def clone(*args, **kw):
        if calls is not None:
            calls.append(args)
        return subprocess.CompletedProcess(["git", "clone", *args], rc, "", "fatal: could not read from remote")
    return clone


def _seen(fn, capsys) -> str:
    try:
        fn()
    except (Exception, SystemExit) as exc:  # the refusal is the text under test
        text = str(exc)
    else:
        text = ""
    out = capsys.readouterr()
    return text + out.out + out.err


def _cache_from_another(tmp_path):
    ws = tmp_path / "ws"
    cache = clone_exec.workspace_cache_root(ws) / "c.git"
    cache.parent.mkdir(parents=True)
    _bare(cache, OTHER)
    return lambda: clone_exec.verify_cache_provenance(cache, workspace_root=ws, repo_url=ADDRESS)


def _clone_with_another_origin(tmp_path):
    clone = tmp_path / "clone"
    subprocess.run(["git", "init", "-q", str(clone)], check=True)
    subprocess.run(["git", "-C", str(clone), "remote", "add", "origin", OTHER], check=True)
    return lambda: clone_exec.verify_clone_isolation(clone, workspace_root=tmp_path / "ws", repo_url=ADDRESS,
                                                     reference_base=None)


def _seed_fails(tmp_path, monkeypatch):
    monkeypatch.setattr(gitops, "clone", _clone_standing_in(128))
    ref = _with_branch(tmp_path)
    return lambda: clone_exec._git_clone(ADDRESS, tmp_path / "t", branch="main", reference=ref)


def _seeded_set_url_fails(tmp_path, monkeypatch, lane=False):
    monkeypatch.setattr(gitops, "clone", _clone_standing_in(0))
    ref = _with_branch(tmp_path)
    target = tmp_path / "not-a-checkout"
    target.mkdir()  # the clone stood in made nothing here, so the real set-url fails
    if lane:
        return lambda: clone_exec._lane_clone(ADDRESS, target, reference=ref)
    return lambda: clone_exec._git_clone(ADDRESS, target, branch="main", reference=ref)


def _refresh_fails(tmp_path):
    seeded = tmp_path / "seeded"
    subprocess.run(["git", "init", "-q", str(seeded)], check=True)
    subprocess.run(["git", "-C", str(seeded), "remote", "add", "origin", _missing(tmp_path)], check=True)
    return lambda: clone_exec._refresh_seeded_origin(seeded, _missing(tmp_path), "clone")


def _init_disagrees(tmp_path):
    root = tmp_path / "root"
    root.mkdir()
    (root / "grip.toml").write_text(f'[[members]]\nname = "x"\npath = "x"\n[members.remotes]\norigin = "{ADDRESS}"\n')
    return lambda: grip_cli._refuse_init_disagreement(root, [{"name": "x", "path": "x", "remote": OTHER}])


def _sync_wait_cannot_read(tmp_path, monkeypatch):
    member = types.SimpleNamespace(name="x", url=_missing(tmp_path), ref="main")
    monkeypatch.setattr(sync_wait, "workspace_members", lambda root: [member])
    monkeypatch.setattr(sync_wait, "_seen_oid", lambda root, m: None)
    return lambda: sync_wait.wait(tmp_path, until="change", timeout=5, interval=1)


def _added_at_a_root(tmp_path, monkeypatch):
    monkeypatch.setattr(app, "_refuse_add_of_a_path_inside", lambda root, url: None)
    monkeypatch.setattr(app, "_griplink_call", lambda root, verb, fn, *a: "abc1234")
    return lambda: app._root_add(types.SimpleNamespace(path=tmp_path, shape="griplink"), [ADDRESS, "x"])


def _oid_listed_twice(tmp_path, monkeypatch):
    """ls-remote (stood in) names the PR head twice, so the OID cannot be read."""
    rows = "".join(f"{c * 40}\trefs/pull/1/head\n" for c in "ab")
    monkeypatch.setattr(gitops, "git", lambda *a, **kw: subprocess.CompletedProcess(a, 0, rows, ""))
    return lambda: review.host_pr_head_oid(tmp_path, 1, remote=ADDRESS)


def _publish_line(tmp_path):
    receipt = {"members": [{"branch": "b", "head": "abcdef0", "head_state": "local", "error": "",
                            "state": "published", "key": "x", "remote": ADDRESS}], "complete": False}
    return lambda: app._publish_lines(receipt)


SITES = {
    "cache seeded from another upstream": lambda t, m: _cache_from_another(t),
    "clone with another origin": lambda t, m: _clone_with_another_origin(t),
    "seed from the cache fails": _seed_fails,
    "seeded clone origin cannot be set": lambda t, m: _seeded_set_url_fails(t, m),
    "seeded lane origin cannot be set": lambda t, m: _seeded_set_url_fails(t, m, lane=True),
    "clone fails": lambda t, m: lambda: clone_exec._git_clone(_missing(t), t / "t", branch="main", reference=None),
    "lane clone fails": lambda t, m: lambda: clone_exec._lane_clone(_missing(t), t / "t", reference=None),
    "seeded refresh fails": lambda t, m: _refresh_fails(t),
    "store init disagrees with grip.toml": lambda t, m: _init_disagrees(t),
    "review origin with a control character": lambda t, m: lambda: review.canonical_source_identity(ADDRESS + "\x01"),
    "review file origin names a host":
        lambda t, m: lambda: review.canonical_source_identity(f"file://someone:{SECRET}@host.example/x.git",
                                                              allow_local=True),
    "review origin not on GitHub": lambda t, m: lambda: review.canonical_source_identity(ADDRESS),
    "review host OID unreadable": lambda t, m: lambda: review.host_pr_head_oid(t, 1, remote=_missing(t)),
    "review host OID listed twice": _oid_listed_twice,
    "sync wait cannot read": _sync_wait_cannot_read,
    "add at a root": _added_at_a_root,
    "review publish line": lambda t, m: _publish_line(t),
    "review transport control character": lambda t, m: lambda: grip._review_transport_remote(ADDRESS + "\x01"),
    "link url with a control character": lambda t, m: lambda: griplink._check_url("x", ADDRESS + "\x01"),
    "store push target is a public member's own address": lambda t, m: lambda: print(grip.visibility_target_refusal(
        {"x": {"remote": ADDRESS, "visibility": "public"}, "y": {"remote": OTHER, "visibility": "private"}}, ADDRESS)),
}


@pytest.mark.parametrize("site", list(SITES))
def test_s1_the_site_shows_the_address_without_its_login(site, tmp_path, monkeypatch, capsys):
    text = _seen(SITES[site](tmp_path, monkeypatch), capsys)
    assert SECRET not in text and "someone" not in text, text
    assert "***@" in text, text


def test_s2_an_address_with_no_login_prints_as_before(tmp_path, capsys):
    plain = "https://host.example/x.git"
    assert repr(plain) in _seen(lambda: review.canonical_source_identity(plain), capsys)
    assert repr(f"{plain}\x01") in _seen(lambda: griplink._check_url("x", plain + "\x01"), capsys)


def test_s3_git_still_gets_the_address_with_its_login(tmp_path, monkeypatch):
    calls: list = []
    monkeypatch.setattr(gitops, "clone", _clone_standing_in(0, calls))
    clone_exec._git_clone(ADDRESS, tmp_path / "t", branch="main", reference=None)
    clone_exec._lane_clone(ADDRESS, tmp_path / "l", reference=None)
    assert [ADDRESS in args for args in calls] == [True, True], calls
    target = tmp_path / "seeded"
    subprocess.run(["git", "init", "-q", str(target)], check=True)
    subprocess.run(["git", "-C", str(target), "remote", "add", "origin", "/the/cache"], check=True)
    ref = _with_branch(tmp_path)
    monkeypatch.setattr(clone_exec, "_refresh_seeded_origin", lambda *a: None)  # its fetch would go out to the host
    clone_exec._lane_clone(ADDRESS, target, reference=ref)
    origin = subprocess.run(["git", "-C", str(target), "remote", "get-url", "origin"], capture_output=True, text=True)
    assert origin.stdout.strip() == ADDRESS


def test_s4_a_refusal_over_grip_toml_leaves_it_unchanged(tmp_path):
    refuse = _init_disagrees(tmp_path)
    before = (tmp_path / "root" / "grip.toml").read_bytes()
    with pytest.raises(grip_cli.NativeStoreRefusal):
        refuse()
    assert (tmp_path / "root" / "grip.toml").read_bytes() == before


SWEEP = [("status",), ("footprint",), ("store", "status"), ("store", "status", "--json"),
         ("store", "log"), ("sync", "status"), ("review", "list")]


def test_s5_sweep_read_only_verbs_over_a_root_whose_every_remote_has_a_login(tmp_path):
    root, origin = _store(tmp_path, "full")
    git(root, "remote", "set-url", "origin", f"file://someone:{SECRET}@localhost{origin}")
    for name in ("alpha", "beta"):
        url = git(root / name, "remote", "get-url", "origin").stdout.strip()
        git(root / name, "remote", "set-url", "origin", f"file://someone:{SECRET}@localhost{url}")
    ran = {}
    for verb in SWEEP:
        result = gr2_top(root, *verb, check=False)
        ran[" ".join(verb)] = result.returncode
        for out in (result.stdout, result.stderr):
            assert SECRET not in out, f"gr2 {' '.join(verb)}:\n{out}"
    print(ran)
