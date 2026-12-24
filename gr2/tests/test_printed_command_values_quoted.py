"""Guard: every f-string that spells a `git ` or `gr2 ` command a person is told to run quotes each value it
interpolates into that command (next_steps._shown, shown or shlex.quote), so a value from a spec, a record or a
PR cannot run shell text when the line is pasted. A new unquoted site in a shape it knows reds here; the shapes under NAMED LIMITS still need a reader. The
allowlist holds the sites whose value the person typed in the same command and the values
that are fixed placeholders or constants, each with its reason.

NAMED LIMITS. The guard is a lexical net over f-string text, not a proof; these shapes
pass it unquoted, and a reader still checks them by hand:
1. a command that starts after '; ' (only the start of the text, a backtick, '(', ': ' or
   then/run/with opens a span);
2. 'failed' or 'returned' anywhere inside the span, which marks the whole string a diagnostic;
3. a command built by '+' concatenation of strings, since only one JoinedStr is walked at a time;
4. a command built with str.format() or %, which is not an f-string;
5. urllib's quote counted as a quoter, since only the called name is matched, not its module;
6. a command that starts after a newline;
7. after then/run/with, `git` opens a span only when the next word is an option or a git command in GIT_COMMANDS,
   so prose such as "reading with git (reason)" is not a command; prose that reads like one ("with git fetch in
   mind") still opens a span, and a git command whose name is itself an interpolated value does not; a git newer than
   2.50.1, or an installed external subcommand such as git lfs, may name a command the literal lacks, so a printed
   "with git <that name>" reads as prose until the list is refreshed."""

from __future__ import annotations

import ast
import re
from pathlib import Path

PKG = Path(__file__).resolve().parents[1] / "gr2"
# A command starts at the start of the text, after a backtick or '(', after ': ', or after then/run/with; a backticked one ends at the next
# backtick, any other at the first newline, '; ', ', ' or ': ' (implicitly joined f-strings are one node).
# 'pass --flag <value>' is a fragment of the command the person reruns, so it is a command too (app.py lane create).
_START = re.compile(r"(?:^|[`(]|: |\b(?:then|run|with) )(git|gr2) |\bpass (--[\w-]+) ")
_ENDS = ("\n", "; ", ", ", ": ")
# After then/run/with, "git" is a command only before an option or one of git's own command names; otherwise it is
# prose ("gr2 reads with git when this is not installed"). The list is a literal so the guard reads the same on every
# host: `git --list-cmds=main | sort` from git 2.50.1 (Apple Git-155), 170 names, taken 2026-11-29.
_WORD_OPENERS = ("then ", "run ", "with ")
GIT_COMMANDS = frozenset((
    "add am annotate apply archive backfill bisect blame branch bugreport bundle cat-file check-attr check-ignore "
    "check-mailmap check-ref-format checkout checkout--worker checkout-index cherry cherry-pick clean clone column "
    "commit commit-graph commit-tree config count-objects credential credential-cache credential-cache--daemon "
    "credential-osxkeychain credential-store daemon describe diagnose diff diff-files diff-index diff-pairs diff-tree "
    "difftool difftool--helper fast-export fast-import fetch fetch-pack filter-branch fmt-merge-msg for-each-ref "
    "for-each-repo format-patch fsck fsck-objects fsmonitor--daemon gc get-tar-commit-id grep gui--askpass "
    "hash-object help hook http-backend http-fetch http-push imap-send index-pack init init-db interpret-trailers log "
    "ls-files ls-remote ls-tree mailinfo mailsplit maintenance merge merge-base merge-file merge-index merge-octopus "
    "merge-one-file merge-ours merge-recursive merge-recursive-ours merge-recursive-theirs merge-resolve "
    "merge-subtree merge-tree mergetool mktag mktree multi-pack-index mv name-rev notes p4 pack-objects "
    "pack-redundant pack-refs patch-id pickaxe prune prune-packed pull push quiltimport range-diff read-tree rebase "
    "receive-pack reflog refs remote remote-ext remote-fd remote-ftp remote-ftps remote-http remote-https repack "
    "replace replay request-pull rerere reset restore rev-list rev-parse revert rm send-email send-pack "
    "sh-i18n--envsubst shell shortlog show show-branch show-index show-ref sparse-checkout stage stash status "
    "stripspace submodule submodule--helper subtree switch symbolic-ref tag unpack-file unpack-objects update-index "
    "update-ref update-server-info upload-archive upload-archive--writer upload-pack var verify-commit verify-pack "
    "verify-tag version web--browse whatchanged worktree write-tree "
).split())


def _git_word_follows(text: str, at: int) -> bool:
    """True when the word at `at` (just past "git ") is an option or a name in GIT_COMMANDS."""
    word = re.match(r"[^\s,;:)`]*", text[at:]).group(0)
    return word.startswith("-") or word in GIT_COMMANDS
# Text that names a git or gr2 run that already happened (its failure, exit or label) is a diagnostic, not a line
# to run; its values are not checked.
_DIAGNOSTIC = re.compile(r"^(?:git|gr2) [\w-]+:|\b(?:failed|exited|timed out|returned|succeeded|staged|FAILED|"
                         r"runs inside|PR group|= true)\b")
_QUOTERS = {"_shown", "shown", "quote"}

ALLOWLIST: dict[tuple[str, str], str] = {
    ('gr2/python_cli/griplink.py', 'f"{shlex.join(verb)} again", 3)'):
        'shlex.join quotes each word; verb is the literal verb name from the caller, griplink.py',
    ('gr2/python_cli/griplink.py', 'f"member, run gr2 push{flag} --private-remote (said once for each address, kept in this clone; gr2 does "'):
        'flag is built quoted: shlex.quote(remote), griplink.py',
    ('gr2/python_cli/app.py', 'typer.echo(f"gr2 {verb}: no workspace root at or above {Path.cwd()}", err=True)'):
        'placeholder: verb is a literal root verb name from the caller (app.py root verbs)',
    ('gr2/python_cli/app.py', 'typer.echo(f"gr2 {verb}: this workspace is in an older shape; {verb} needs the full-mode shape; next: "'):
        'placeholder: verb is a literal root verb name from the caller (app.py root verbs)',
    ('gr2/python_cli/app.py', 'typer.echo(f"gr2 {verb}: git failed: {first}; nothing past that step was written", err=True)'):
        'placeholder: verb is a literal root verb name from the caller; first is git\'s own message, not a command value',
    ('gr2/python_cli/root_verbs.py', 'f"gr2 {verb}: this workspace\'s names were not fetched (a plain git clone has main only); run "'):
        'placeholder: verb is a literal root verb name from the caller',
    ('gr2/python_cli/root_verbs.py', 'f"gr2 {verb}: this workspace\'s names were not fetched and {shlex.quote(remote)} is not a remote of this root; "'):
        'placeholder: verb is a literal root verb name from the caller; remote is quoted',
    ('gr2/python_cli/root_verbs.py', 'raise RootVerbRefusal(f"gr2 {verb}: cannot list the gr2 names on {shlex.quote(remote)}: "'):
        'placeholder: verb is a literal root verb name from the caller; remote is quoted',
    ('gr2/python_cli/root_verbs.py', 'f"gr2 {verb}: the remote {shlex.quote(remote)} has no gr2 names yet (no {griplink.STOOK}); nothing was "'):
        'placeholder: verb is a literal root verb name from the caller; remote is quoted',
    ('gr2/python_cli/root_verbs.py', 'raise RootVerbRefusal(f"gr2 {verb}: cannot fetch the gr2 names from {shlex.quote(remote)}: "'):
        'placeholder: verb is a literal root verb name from the caller; remote is quoted',
    ('gr2/python_cli/root_verbs.py', 'f"gr2 checkout (or gr2 pull), then gr2 {verb} again", 4)'):
        'placeholder: verb is a literal root verb name from the caller',
    ('gr2/python_cli/root_verbs.py', 'f"git remote add {shlex.quote(remote)} <url>, then gr2 {verb} again", 4)'):
        'placeholder: verb is a literal root verb name from the caller; remote is quoted',
    ('gr2/python_cli/app.py', 'f"another branch belongs in a new lane: gr2 lane create <workspace> {next_steps._shown(unit)} <lane>{repos} "'):
        "repos is built quoted: ' --repos ' + next_steps._shown(key), app.py:2090",
    ('gr2/python_cli/app.py', 'stash_if_dirty(path, f"gr2 exit {owner_unit}/{lane_name}")'):
        'not printed: the stash message, passed to git as one argv item',
    ('gr2/python_cli/app.py', 'restore = f"git -C {shlex.quote(str(path))} stash apply --index {sha}"'):
        "placeholder-safe: sha is git's own rev-parse of stash@{0}, hex",
    # each value in shown is quoted with next_steps._shown (gitops.py:158); _shown_arg alone is not quote-safe
    ('gr2/python_cli/gitops.py', 'super().__init__(f"git {\' \'.join(shown)}: {_masked(_shown_stderr(args, stderr), secrets)}".rstrip(": "))'):
        'shown is built quoted: next_steps._shown(_shown_arg(arg)), gitops.py:158',
    ('gr2/python_cli/grip.py', '"next": None if complete else f"gr2 review publish {next_steps._shown(str(workspace))} gr:{full}" + ('):
        "placeholder-safe: full is the review commit's hex oid, resolved and pushed by gr2",
    ('gr2/python_cli/grip_cli.py', 'typer.echo(f"gr2 {verb}: cannot read grip.toml at HEAD ({exc}); the shared rows come from {spec_path}",'):
        'placeholder: verb is a literal verb name from the caller; exc and spec_path are prose, not a line to run',
    ('gr2/python_cli/grip_cli.py', 'advice = f"gr2 store {verb}"'):
        'placeholder: verb is a literal store verb name from the caller',
    ('gr2/python_cli/merge_gate.py', 'failed = {"command": f"git -C {next_steps._shown(repo)} fetch --no-tags <remote> {spec}",'):
        'spec is built quoted: next_steps._shown(refspec), merge_gate.py:659',
    ('gr2/python_cli/next_steps.py', 'f"{\'\' if n == \'test\' else f\' --name {_shown(n)}\'} -- <your {_shown(n)} command>" for n in checks'):
        "the value is '' or a nested f-string that quotes n with _shown (walked on its own)",
    ('gr2/python_cli/next_steps.py', 'f"{_shown(p)}){pushed} && gr2 review publish {_shown(workspace)} \\"$R\\" --remote {_shown(rem)} && "'):
        'pushed is built quoted: _shown(p), _shown(rem), _shown(feature), next_steps.py:231',
    ('gr2/python_cli/next_steps.py', 'f"gr2 check run {_shown(p)} --remote {_shown(rem)} --head {_shown(head)} -- <your test command> && {merge}")'):
        'merge is built quoted: _shown(workspace), _shown(feature), _shown(into), an int, next_steps.py:228',
    ('gr2/python_cli/open_gr_review.py', 'raise OpenGrReviewError(f"lane {target}: could not read {path} (git {args[0]}): "'):
        'diagnostic: names the git verb gr2 ran, not a line to run',
    ('gr2/python_cli/review_diff.py', 'return (f"next: if the clone is shallow (git -C {clone} rev-parse --is-shallow-repository), deepen it from the "'):
        'clone is built quoted: _shown(str(repo)), review_diff.py:24',
    ('gr2/python_cli/review_diff.py', 'f"remote that holds the head (git -C {clone} fetch --unshallow <remote> {_shown(head)}) and show again; "'):
        'clone is built quoted: _shown(str(repo)), review_diff.py:24',
    ('gr2/python_cli/workspace_guidance.py', 'f"`gr2 workspace migrate-gr1 {workspace_root}` to add gr2 alongside it; your gr1 setup keeps working")'):
        'user-typed: the person passed this value in the command that prints it (workspace_guidance.py:47)',
}


def _quoted(value: ast.expr) -> bool:
    if isinstance(value, ast.Call):
        f = value.func
        name = f.attr if isinstance(f, ast.Attribute) else getattr(f, "id", None)
        return name in _QUOTERS
    return False


def _command_spans(text: str) -> list[tuple[int, int]]:
    spans = []
    for m in _START.finditer(text):
        start = m.start(m.lastindex)
        if m.lastindex == 1 and m.group(1) == "git" and m.group(0).startswith(_WORD_OPENERS) \
                and not _git_word_follows(text, m.end()):
            continue   # NAMED LIMITS 7: prose after then/run/with, not a command
        if m.group(0).startswith("`"):
            end = text.find("`", start)
        else:
            ends = [i for i in (text.find(t, start) for t in _ENDS) if i >= 0]
            end = min(ends, default=len(text))
        end = len(text) if end < 0 else end
        if not _DIAGNOSTIC.search(text[start:end]):
            spans.append((start, end))
    return spans


def unquoted_sites(root: Path = PKG) -> list[tuple[str, str]]:
    found = []
    for path in sorted(root.rglob("*.py")):
        source = path.read_text(encoding="utf-8")
        lines = source.splitlines()
        for node in ast.walk(ast.parse(source)):
            if not isinstance(node, ast.JoinedStr):
                continue
            text = "".join(str(p.value) if isinstance(p, ast.Constant) else "\0" for p in node.values)
            holes = [i for i, c in enumerate(text) if c == "\0"]
            values = [p for p in node.values if not isinstance(p, ast.Constant)]
            spans = _command_spans(text)
            for at, part in zip(holes, values):
                if any(s <= at < e for s, e in spans) and not _quoted(part.value):
                    found.append((str(path.relative_to(root.parent)), lines[part.value.lineno - 1].strip()))
    return found


def test_every_value_in_a_printed_git_or_gr2_command_is_quoted_or_allowlisted() -> None:
    bare = [site for site in unquoted_sites() if site not in ALLOWLIST]
    assert not bare, "\n".join(f"{f}: {line}" for f, line in bare)


def test_every_allowlist_entry_still_names_a_site() -> None:
    sites = set(unquoted_sites())
    assert not [key for key in ALLOWLIST if key not in sites]


def test_the_walker_finds_a_bare_value_and_passes_a_quoted_one(tmp_path: Path) -> None:
    pkg = tmp_path / "gr2"
    pkg.mkdir()
    (pkg / "m.py").write_text(
        "a = f'run `git -C {p} fetch` or {allow}'\n"
        "b = f'next: gr2 review open {_shown(w)} {n}'\n"
        "c = f'{name}: plain prose {x}'\n"
        "d = f'git push {shlex.quote(r)}'\n"
        "e = f'git add failed with exit {rc}'\n"
        "f = f'next: deepen it (git -C {c} fetch) then git push {r}'\n"
        "g = f'it moved; then git push {t}'\n"
        "h = f'to see it run gr2 review show {u}'\n"
        "i = f'start over with git fetch {v}'\n"
        "j = f'gr2: fast git reader unavailable; reading with git ({reason})'\n"
        "k = f'see `git log {x}`'\n", encoding="utf-8")
    assert unquoted_sites(pkg) == [("gr2/m.py", "a = f'run `git -C {p} fetch` or {allow}'"),
                                   ("gr2/m.py", "b = f'next: gr2 review open {_shown(w)} {n}'"),
                                   ("gr2/m.py", "f = f'next: deepen it (git -C {c} fetch) then git push {r}'"),
                                   ("gr2/m.py", "f = f'next: deepen it (git -C {c} fetch) then git push {r}'"),
                                   ("gr2/m.py", "g = f'it moved; then git push {t}'"),
                                   ("gr2/m.py", "h = f'to see it run gr2 review show {u}'"),
                                   ("gr2/m.py", "i = f'start over with git fetch {v}'"),
                                   ("gr2/m.py", "k = f'see `git log {x}`'")]


def test_every_git_word_the_package_prints_after_then_run_or_with_is_a_listed_command() -> None:
    """The words gr2's f-strings print after then/run/with + git (measured on dev ad4302ef over every f-string in
    gr2/gr2: -C, config, remote, commit and reset, plus the prose "(git" in griplink.py) are each an option or in
    GIT_COMMANDS, apart from that one prose word, so the narrowed opener loses none of the spans the package opens
    this way, and a command word dropped from the list reds here."""
    words = set()
    for path in sorted(PKG.rglob("*.py")):
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
            if isinstance(node, ast.JoinedStr):
                text = "".join(str(p.value) if isinstance(p, ast.Constant) else "\0" for p in node.values)
                words |= {m.group(1) for m in re.finditer(r"\b(?:then|run|with) git ([^\s,;:)`]*)", text)}
    # "(git" is prose ("with git (git rm -r --cached -- ..."), whose command a "(" opener already covers.
    unlisted = [w for w in sorted(words) if not _git_word_follows(w, 0)]
    assert unlisted == ["(git"], f"unlisted words after then/run/with git: {unlisted}; all words: {sorted(words)}"
