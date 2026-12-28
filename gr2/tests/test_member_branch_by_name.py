"""A member brought into a workspace on a branch named with --ref, though its remote's HEAD is another branch.

Written by the author of the change (not by an independent reader).
"""
from __future__ import annotations

import pytest

from tests.test_clone_workspace import git, gr2, here  # noqa: F401


def _remote(where, name: str, line: str = "main") -> str:
    """A bare repository whose HEAD is `line`, with one commit there, a second branch one commit further, and a tag."""
    src, other = where / f"{name}-src", "dev" if line == "main" else "main"
    git(where, "init", "-q", "-b", line, str(src))
    (src / "f").write_text(f"{name}\n")
    git(src, "add", "f")
    git(src, "commit", "-q", "-m", "base")
    git(src, "tag", "v1")
    git(src, "checkout", "-q", "-b", other)
    (src / "f").write_text(f"{name} on {other}\n")
    git(src, "commit", "-qam", "further")
    git(src, "checkout", "-q", line)
    git(where, "clone", "-q", "--bare", str(src), str(where / f"{name}.git"))
    return str(where / f"{name}.git")


def _line(root, m: str) -> str:
    said = [ln.split(" ", 1)[1] for ln in
            git(root, "config", "--blob", "HEAD:.gitmodules", "--get-regexp", r"submodule\..*\.branch").splitlines()
            if ln.startswith(f"submodule.{m}.")] if "branch" in git(root, "show", "HEAD:.gitmodules") else []
    return said[0] if said else ""


def _on(root, m: str) -> tuple[str, str]:
    return git(root / m, "rev-parse", "--abbrev-ref", "HEAD"), git(root / m, "rev-parse", "HEAD")


def _tip(url: str, branch: str) -> str:
    from pathlib import Path

    return git(Path(url), "rev-parse", f"refs/heads/{branch}")


def test_init_brings_each_member_in_on_the_branch_named_for_it(here, monkeypatch):  # noqa: F811
    api, web, root = _remote(here, "api"), _remote(here, "web"), here / "W"
    out = gr2("store", "init", "--mode", "full", str(root), "--clone", f"api={api}", "--clone", f"web={web}",
              "--ref", "api=dev")
    assert out.exit_code == 0, out.output + out.stderr
    assert (_on(root, "api"), _line(root, "api")) == (("dev", _tip(api, "dev")), "dev")
    assert (_on(root, "web"), _line(root, "web")) == (("main", _tip(web, "main")), "")
    assert git(root, "status", "--porcelain") == ""
    monkeypatch.chdir(root)
    for m in ("api", "web"):
        (root / m / "f").write_text("edited\n")
    assert gr2("change", "topic", "-m", "both", "--repo-path", "api", "--repo-path", "web").exit_code == 0
    out = gr2("review", "pin")
    said = out.output + out.stderr
    assert out.exit_code == 0, said
    for m, url, line in (("api", api, "dev"), ("web", web, "main")):
        assert f"pin {m} {_tip(url, line)[:12]}..{_on(root, m)[1][:12]}" in said, said


@pytest.mark.parametrize("ref,head,line", [("dev", "main", "dev"), ("main", "dev", ""), (None, "dev", "dev")])
def test_add_brings_the_member_in_on_the_branch_named(here, monkeypatch, ref, head, line):  # noqa: F811
    url, root = _remote(here, "api", head), here / "W"
    assert gr2("store", "init", "--mode", "full", str(root)).exit_code == 0
    monkeypatch.chdir(root)
    out = gr2("add", url, *(["--ref", ref] if ref else []))
    assert out.exit_code == 0, out.output + out.stderr
    want = ref or head
    assert (_on(root, "api"), _line(root, "api")) == ((want, _tip(url, want)), line)


def test_add_at_a_plain_store_takes_the_branch_too(here, monkeypatch):  # noqa: F811
    url, root = _remote(here, "api"), here / "W"
    assert gr2("store", "init", str(root), "--clone", f"web={_remote(here, 'web')}").exit_code == 0
    monkeypatch.chdir(root)
    out = gr2("add", url, "--ref", "dev")
    assert out.exit_code == 0, out.output + out.stderr
    assert _on(root, "api") == ("dev", _tip(url, "dev"))


@pytest.mark.parametrize("ref", ["nowhere", "v1", "-x", "a b"])
def test_a_name_that_is_no_branch_of_the_remote_adds_nothing(here, monkeypatch, ref):  # noqa: F811
    url, root = _remote(here, "api"), here / "W"
    assert gr2("store", "init", "--mode", "full", str(root)).exit_code == 0
    monkeypatch.chdir(root)
    before = git(root, "rev-parse", "HEAD")
    out = gr2("add", url, f"--ref={ref}")
    assert out.exit_code in (2, 3) and ref in out.output + out.stderr, out.output + out.stderr
    assert git(root, "rev-parse", "HEAD") == before and git(root, "status", "--porcelain") == ""
    assert not (root / "api.griplink").exists() and not (root / "api").is_symlink()
    assert gr2("add", url).exit_code == 0  # nothing left in the way


@pytest.mark.parametrize("args,said", [
    (["--mode", "full", "--ref", "api"], "'api' is not NAME=BRANCH"),
    (["--mode", "full", "--ref", "web=dev"], "'web' is not a member given with --clone"),
    (["--mode", "full", "--ref", "api=dev", "--ref", "api=main"], "'api' is given twice"),
    (["--mode", "full", "--ref", "api=-x"], "'-x'"),
    (["--ref", "api=dev"], "goes with --mode full"),
])
def test_init_refuses_a_ref_it_cannot_use_before_it_makes_anything(here, args, said):  # noqa: F811
    url, root = _remote(here, "api"), here / "W"
    out = gr2("store", "init", str(root), "--clone", f"api={url}", *args)
    assert out.exit_code == 2 and said in out.output + out.stderr, out.output + out.stderr
    assert not root.exists()


def test_ref_away_from_a_workspace_root_stages_nothing(here, monkeypatch):  # noqa: F811
    one = here / "one"
    git(here, "init", "-q", "-b", "main", str(one))
    (one / "f").write_text("x\n")
    monkeypatch.chdir(one)
    for argv in (["f"], ["f", "--repo-path", str(one)], ["f", "--lane"]):
        out = gr2("add", *argv, "--ref", "dev")
        assert out.exit_code == 2 and "at a workspace root" in out.output + out.stderr, out.output + out.stderr
    assert git(one, "status", "--porcelain") == "?? f"


def test_a_second_init_with_a_branch_is_refused_and_changes_nothing(here):  # noqa: F811
    root = here / "W"
    assert gr2("store", "init", "--mode", "full", str(root)).exit_code == 0
    before = git(root, "rev-parse", "HEAD")
    out = gr2("store", "init", "--mode", "full", str(root), "--ref", "api=dev")
    assert out.exit_code == 4 and "members are added with gr2 add" in out.output + out.stderr, out.output + out.stderr
    assert git(root, "rev-parse", "HEAD") == before and git(root, "status", "--porcelain") == ""


def test_status_measures_a_cloned_member_against_the_branch_the_root_names(here, monkeypatch):  # noqa: F811
    api, root, bare = _remote(here, "api"), here / "W", here / "team.git"
    git(here, "init", "-q", "--bare", "-b", "main", str(bare))
    assert gr2("store", "init", "--mode", "full", str(root), "--clone", f"api={api}", "--ref", "api=dev").exit_code == 0
    monkeypatch.chdir(root)
    git(root, "remote", "add", "origin", str(bare))
    out = gr2("push")
    assert out.exit_code == 0, out.output
    monkeypatch.chdir(here)
    out = gr2("clone", str(bare), "mine")
    assert out.exit_code == 0, out.output
    mine = here / "mine"
    monkeypatch.chdir(mine)

    def line() -> str:
        said = gr2("status")
        assert said.exit_code == 0, said.output
        return next(ln for ln in said.stdout.splitlines() if ln.startswith("api "))

    assert line().startswith("api upstream ") and "ahead=0 behind=0 dirty=0" in line(), line()
    git(mine, "config", "-f", ".gitmodules", "submodule.api.branch", "a b")
    git(mine, "commit", "-qm", "a bad line", ".gitmodules")
    assert line().startswith("api cannot-measure ") and "fix submodule.api.branch" in line(), line()

