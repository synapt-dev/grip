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
  S6 the bare `review publish` receipt on stdout, whole form: no member or remote row holds the login
  S7 the bare `review publish` receipt on stdout, refused form: holds no login
  S8 a bare publish leaves the review's own record (its commit and every blob) byte for byte as it was
  S9 `review publish --remote` and `review receive`: the receipt holds the typed address without its login, and one
     with no login prints to the byte
  S10 the human line of `review show` names each member's remote without its login
  S11 `review show --json` keeps the recorded remote whole: its rows feed `review bind --rows-json`, which reads it back
  S12 a refused publish whose branch moved: the printed pull names the clone's remote whose address is the recorded
      one, and runs; with no such remote it names the address when that carries no login, and runs; with a login
      there is no command, only the check line, and the login is nowhere in the output
Each S1 row goes red when `_redact` is taken out of its own site.
"""
from __future__ import annotations

import json
import re
import shlex
import subprocess
import types
from pathlib import Path

import pytest
from typer.testing import CliRunner

from gr2.python_cli import (app, clone_exec, gitops, grip, grip_cli, griplink, review, review_rebind, root_verbs,
                            spec_apply, sync_wait)
from tests.review_ref_helper import REVIEW_REF_PREFIX
from tests.test_review_publish_all import build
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


def _rebind(tmp_path, monkeypatch, *, listed: str | None):
    """A rebind of a frozen range whose origin carries a login. ls-remote is stood in: `listed` is what it answers."""
    clone, frozen = tmp_path / "clone", tmp_path / "frozen"
    subprocess.run(["git", "init", "-q", "-b", "feat", str(clone)], check=True)
    subprocess.run(["git", "-C", str(clone), "remote", "add", "origin", ADDRESS], check=True)
    monkeypatch.setattr(review_rebind.gitops, "ls_remote_oid", lambda out, ref: listed)
    real = review_rebind._git
    monkeypatch.setattr(review_rebind, "_git", lambda repo, *a, **kw: types.SimpleNamespace(
        stdout="", stderr="", returncode=0) if a[0] == "ls-remote" else real(repo, *a, **kw))
    monkeypatch.setattr(review_rebind, "_frozen_intended_ref", lambda d: "refs/heads/feat" if listed else None)
    monkeypatch.setattr(review_rebind, "_require_frozen_dir", lambda d: None)
    monkeypatch.setattr(review_rebind, "_frozen_base", lambda d: "a" * 40)
    frozen.mkdir()
    return lambda: review_rebind.rebind(frozen, clone, "dev", tmp_path / "out")


def _rebind_listing(tmp_path, monkeypatch, rows: str):
    monkeypatch.setattr(review_rebind, "_git", lambda repo, *a, **kw: types.SimpleNamespace(stdout=rows))
    return lambda: review_rebind._remote_oid(tmp_path, ADDRESS, "refs/heads/dev")


def _staged_on_another_branch(tmp_path, monkeypatch):
    monkeypatch.setattr(clone_exec, "_git_clone", lambda *a, **kw: None)
    monkeypatch.setattr(clone_exec, "verify_clone_isolation", lambda *a, **kw: None)
    monkeypatch.setattr(gitops, "current_branch", lambda repo: "other")
    return lambda: clone_exec._stage_and_publish(tmp_path / "ws" / "x", workspace_root=tmp_path / "ws",
                                                 repo_url=ADDRESS, branch="main", reference_base=None)


def _init_lists_a_checkout(tmp_path):
    subprocess.run(["git", "init", "-q", str(tmp_path / "x")], check=True)
    subprocess.run(["git", "-C", str(tmp_path / "x"), "remote", "add", "origin", ADDRESS], check=True)
    return lambda: print(CliRunner().invoke(app.app, ["workspace", "init", str(tmp_path)]).output)


def _init_lists_a_declared_repo(tmp_path, monkeypatch):
    monkeypatch.setattr(app, "_declared_workspace_topology",
                        lambda root: ("ws", [{"name": "x", "path": "x", "url": ADDRESS}]))
    return lambda: app.workspace_init_from_topology(tmp_path, default_unit="default", json_output=False)


def _root_repo(tmp_path) -> Path:
    subprocess.run(["git", "init", "-q", "-b", "main", str(tmp_path / "root")], check=True)
    return tmp_path / "root"


def _names_fetched_from_an_address(tmp_path):
    root = root_verbs.Root(_root_repo(tmp_path), root_verbs.GRIPLINK, False, None)
    return lambda: root_verbs.fetch_names(root, "pull", ADDRESS)


def _pin_member_cannot_be_cloned(tmp_path, monkeypatch):
    root = _root_repo(tmp_path)
    monkeypatch.setattr(griplink, "_git", lambda root, *a: _missing(tmp_path))
    return lambda: griplink._pins_readable(root, {"x": ("a" * 40, "HEAD")})


def _file_origin_no_path(tmp_path, monkeypatch):
    def refuse(path):  # url2pathname raises for some addresses on some versions; stood in so the row runs on every one
        raise OSError("bad")
    monkeypatch.setattr("urllib.request.url2pathname", refuse)
    return lambda: review.canonical_source_identity(f"file:///someone:{SECRET}@x/x.git", allow_local=True)


def _grip_toml_option_url(tmp_path):
    (tmp_path / "grip.toml").write_text(f'[[members]]\nname = "x"\npath = "x"\n[members.remotes]\norigin = "-u{ADDRESS}"\n')
    return lambda: grip_cli._native_members(tmp_path)


SITES = {
    "rebind of a branch already on the origin": lambda t, m: _rebind(t, m, listed="b" * 40),
    "rebind with no live base": lambda t, m: _rebind(t, m, listed=None),
    "rebind listing malformed": lambda t, m: _rebind_listing(t, m, "not a row\n"),
    "rebind listing names a ref twice":
        lambda t, m: _rebind_listing(t, m, "".join(f"{c * 40}\trefs/heads/dev\n" for c in "ab")),
    "clone lands on another branch": _staged_on_another_branch,
    "workspace init lists a checkout": lambda t, m: _init_lists_a_checkout(t),
    "workspace init lists a declared repo": _init_lists_a_declared_repo,
    "pull or push from a typed address": lambda t, m: lambda: griplink._require_remote(_root_repo(t), ADDRESS, "pulled", "pull"),
    "pull from an address with a control character":
        lambda t, m: lambda: griplink.pull(_root_repo(t), ADDRESS + "\x01"),
    "names fetched from a typed address": lambda t, m: _names_fetched_from_an_address(t),
    "pull cannot clone a member": _pin_member_cannot_be_cloned,
    "grip.toml url read as an option": lambda t, m: _grip_toml_option_url(t),
    "spec url read as an option": lambda t, m: lambda: spec_apply._refuse_option_urls(
        {"repos": [{"name": "x", "url": "-u" + ADDRESS}]}),
    "review file origin that is no path": _file_origin_no_path,
    "review file origin with an extra slash":
        lambda t, m: lambda: review.canonical_source_identity(f"file:////someone:{SECRET}@localhost/x.git", allow_local=True),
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


SSH = "ssh://someone@host.example/x.git"  # the one login a review record may hold (url_has_credentials allows it)


def test_s6_the_whole_publish_receipt_shows_each_remote_without_its_login(tmp_path, monkeypatch):
    receipt = {"id": "gr:" + "a" * 40, "ref": "r", "complete": True, "exit": 0, "refused": None, "next": None,
               "members": [{"key": "x", "remote": SSH, "branch": "b", "head": "a" * 40,
                            "head_state": "pushed", "state": "published", "error": None}],
               "remotes": [{"remote": SSH, "review": "pushed"}]}
    monkeypatch.setattr(grip, "publish_review_all", lambda ws, commit, ref: (0, receipt))
    result = CliRunner().invoke(app.app, ["review", "publish", str(tmp_path), receipt["id"]])
    shown = json.loads(result.stdout)
    assert result.exit_code == 0, result.output
    assert "someone" not in result.output, result.output
    assert [m["remote"] for m in shown["members"]] == [r["remote"] for r in shown["remotes"]] == [
        "ssh://***@host.example/x.git"]
    assert receipt["members"][0]["remote"] == SSH  # the receipt the publisher returned is not changed


def test_s7_the_refused_publish_receipt_holds_no_login(tmp_path, monkeypatch):
    def refuse(ws, commit, ref):
        raise grip.GripReviewRefused("remote_unreadable", "x", "fatal: could not read from remote repository")
    monkeypatch.setattr(grip, "publish_review_all", refuse)
    monkeypatch.setattr(grip, "show_review_commit", lambda *a, **kw: {"members": [{"key": "x", "path": "x", "remote": SSH}]})
    monkeypatch.setattr(app, "_repin_visibility", lambda ws, shown: {})
    result = CliRunner().invoke(app.app, ["review", "publish", str(tmp_path), "gr:" + "a" * 40])
    assert result.exit_code == grip.PUBLISH_EXIT_REFUSED, result.output
    assert json.loads(result.stdout)["refused"].startswith("remote_unreadable")
    assert "someone" not in result.stdout, result.stdout


def _record(root: Path) -> list[str]:
    refs = git(root, "for-each-ref", "--format=%(objectname) %(refname)", REVIEW_REF_PREFIX).stdout.split()
    tree = git(root, "ls-tree", "-r", refs[0]).stdout
    blobs = [git(root, "cat-file", "-p", line.split()[2]).stdout for line in tree.splitlines()]
    return [*refs, git(root, "cat-file", "-p", refs[0]).stdout, tree, *blobs]


def test_s8_a_bare_publish_leaves_the_review_record_as_it_was(tmp_path, monkeypatch):
    w = build(tmp_path, monkeypatch)
    before = _record(w["author"])
    result = CliRunner().invoke(app.app, ["review", "publish", str(w["author"]), w["review"]])
    assert result.exit_code == 0, result.output
    assert _record(w["author"]) == before


TYPED = "https://someone:not-a-real-secret@host.example.invalid/x.git"


@pytest.mark.parametrize("address, shown", [(TYPED, "https://***@host.example.invalid/x.git"),
                                            ("https://host.example.invalid/x.git", "https://host.example.invalid/x.git")])
@pytest.mark.parametrize("verb", ["publish", "receive"])
def test_s9_the_typed_remote_is_shown_without_its_login(verb, address, shown, tmp_path, monkeypatch):
    landed = {"id": "gr:" + "a" * 40, "ref": "r", "remote": address}
    monkeypatch.setattr(grip, "publish_review_commit", lambda ws, commit, remote, ref: dict(landed))
    monkeypatch.setattr(grip, "receive_review_commit", lambda ws, commit, remote, ref, all_members: dict(landed))
    result = CliRunner().invoke(app.app, ["review", verb, str(tmp_path), landed["id"], "--remote", address])
    assert result.exit_code == 0, result.output
    assert json.loads(result.stdout)["remote"] == shown
    assert SECRET not in result.output


def _shown_review(monkeypatch, remote: str) -> list[str]:
    """`review show` over a review whose one member records `remote`, the reads around it stood in."""
    from gr2.python_cli import merge_receipts, review_diff

    record = {"id": "gr:" + "a" * 40, "members": [{"key": "x", "remote": remote, "path": "x", "base": "b" * 40,
                                                   "head": "c" * 40, "title": "", "body": "", "files": []}]}
    monkeypatch.setattr(grip, "project_review_id", lambda *a, **k: None)
    monkeypatch.setattr(grip, "show_review_commit", lambda *a, **k: json.loads(json.dumps(record)))
    monkeypatch.setattr(app, "_bare_publish_visibility", lambda *a, **k: {"ok": True})
    monkeypatch.setattr(review_diff, "change", lambda *a, **k: {"files": []})
    monkeypatch.setattr(merge_receipts, "runs", lambda *a, **k: [])
    return record["members"]


def test_s10_the_review_show_line_names_the_remote_without_its_login(tmp_path, monkeypatch):
    _shown_review(monkeypatch, SSH)
    result = CliRunner().invoke(app.app, ["review", "show", str(tmp_path), "gr:" + "a" * 40])
    assert result.exit_code == 0, result.output
    assert "ssh://***@host.example/x.git" in result.output and "someone" not in result.output, result.output


def test_s11_review_show_json_keeps_the_recorded_remote_whole(tmp_path, monkeypatch):
    members = _shown_review(monkeypatch, SSH)
    result = CliRunner().invoke(app.app, ["review", "show", str(tmp_path), "gr:" + "a" * 40, "--json"])
    assert result.exit_code == 0, result.output
    assert [m["remote"] for m in json.loads(result.stdout)["members"]] == [m["remote"] for m in members] == [SSH]


def _moved(tmp_path, monkeypatch):
    """A review whose member beta's branch moved on its remote after the pin; returns (w, beta, the remote's tip)."""
    w = build(tmp_path, monkeypatch)
    beta = w["members"]["beta"]
    other = tmp_path / "other"
    git(tmp_path, "clone", "-q", "--no-local", "--branch", "feat", str(beta["repo"]), str(other))
    (other / "theirs.txt").write_text("theirs\n")
    git(other, "add", "theirs.txt")
    git(other, "-c", "user.name=t", "-c", "user.email=t@example.invalid", "commit", "-q", "-m", "theirs")
    git(other, "push", "-q", str(beta["remote"]), "feat")
    return w, beta, git(other, "rev-parse", "HEAD").stdout.strip()


def test_s12_the_moved_branch_pull_names_the_remote_by_its_name(tmp_path, monkeypatch):
    w, beta, ahead = _moved(tmp_path, monkeypatch)
    git(beta["repo"], "remote", "rename", "origin", "up")
    result = CliRunner().invoke(app.app, ["review", "publish", str(w["author"]), w["review"]])
    shown = json.loads(result.stdout)
    assert result.exit_code == 2 and shown["refused"].startswith("feature_moved: beta"), result.output
    assert "pull --no-rebase up feat;" in shown["next"] and str(beta["remote"]) not in shown["next"], shown["next"]
    assert shown["check"] is None
    git(beta["repo"], "pull", "-q", "--no-rebase", "up", "feat")
    assert git(beta["repo"], "rev-parse", "HEAD").stdout.strip() == ahead


def test_s12_with_no_remote_of_that_address_the_pull_names_the_address_and_runs(tmp_path, monkeypatch):
    w, beta, ahead = _moved(tmp_path, monkeypatch)
    git(beta["repo"], "remote", "set-url", "origin", str(tmp_path / "elsewhere.git"))
    result = CliRunner().invoke(app.app, ["review", "publish", str(w["author"]), w["review"]])
    shown = json.loads(result.stdout)
    assert result.exit_code == 2 and shown["refused"].startswith("feature_moved: beta"), result.output
    pull = shlex.split(re.search(r"# after (git .*?);", shown["next"] or "").group(1))
    assert pull[3:] == ["pull", "--no-rebase", str(beta["remote"]), "feat"] and shown["check"] is None, shown
    pulled = subprocess.run(pull, capture_output=True, text=True)
    assert pulled.returncode == 0, pulled.stderr
    assert git(beta["repo"], "rev-parse", "HEAD").stdout.strip() == ahead


def test_s12_with_no_remote_of_an_address_with_a_login_there_is_no_command_only_the_check(tmp_path, monkeypatch):
    recorded = "ssh://someone@host.example.invalid/x.git"
    record = {"id": "gr:" + "a" * 40, "members": [{"key": "x", "remote": recorded, "path": "x"}]}

    def refused(*a, **k):
        raise grip.GripReviewRefused("feature_moved", "x", "remote feat at " + "c" * 40)

    monkeypatch.setattr(grip, "publish_review_all", refused)
    monkeypatch.setattr(grip, "show_review_commit", lambda *a, **k: json.loads(json.dumps(record)))
    monkeypatch.setattr(app.commit_ops, "entered_member_roots", lambda ws: {})
    monkeypatch.setattr(app, "_repin_visibility", lambda ws, shown: {})
    result = CliRunner().invoke(app.app, ["review", "publish", str(tmp_path), record["id"]])
    shown = json.loads(result.stdout)
    assert result.exit_code == 2 and shown["refused"].startswith("feature_moved: x"), result.output
    assert shown["next"] is None and shown["check"].startswith("check: the remote's branch has commits"), shown
    assert "next:" not in result.output and "someone" not in result.output, result.output
