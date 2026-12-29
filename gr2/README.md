# gr2

**gr2 is the workspace layer for multi-repo work.** One repository is just git; when a change spans repositories — a feature slice, a release, several agents touching several repos — gr2 gives you a workspace over them, isolated lanes to work in, and one grouped review/PR set for the slice. It is the Python successor to the Rust `gr` (1.x, called gr1 below); both ship from this repository, and `gr2` is the command for the workspace and the slice.

## Install

```bash
uv tool install --compile-bytecode --pre gitgrip
gr2 --version
```

The PyPI package is `gitgrip`; it installs `gr2`, `gr` and `git-review`. `--compile-bytecode` writes the `.pyc` files at install time; without it uv leaves them to the first `gr2` call, which then takes about a third of a second longer. pip compiles at install on its own.

Without uv, a venv and pip do the same. On Debian or Ubuntu, `python3 -m venv` fails until the venv module is installed, so install it first:

```bash
sudo apt install python3-venv
```

If it still fails, install the versioned package it names, such as `python3.12-venv`.

Then:

```bash
python3 -m venv ~/gr2-venv && source ~/gr2-venv/bin/activate
pip install --pre gitgrip
gr2 --version
```

`--pre` is required while every gr2 release is an alpha: 1.5.0 and 1.5.1 were pre-alpha builds and are yanked, so without `--pre` there is nothing to install.

**Used gr2 2.0.0a5 to 2.0.0a14?** Some gr2 commands in these versions could write a private repository's files, name or address, or work you had not pushed yet, to a public repository. Upgrade as the next paragraph says, then read [who is affected, what to do after the upgrade, and how to look](https://github.com/synapt-dev/grip/releases/tag/gr2/v2.0.0a15).

Already installed an older version? The install commands above can leave it in place. Upgrade explicitly: `uv tool install --prerelease allow gitgrip@latest`, or `pip install --pre -U gitgrip`, and check with `gr2 --version`. (`uv tool upgrade` does not move a gr2 that was installed by its number.) To run unreleased development code instead, install from a checkout: `pip install -e gr2/` from the repository root.

The package installs three commands: `gr2`, `gr` and `git-review`. `gr2` always runs gr2. `gr` picks by the nearest workspace marker: in a gr1 workspace (`.gitgrip`) it runs gr1, and anywhere else, including outside any workspace, it runs gr2.

The Rust `gr` (gr1, 1.x) installs with `brew install synapt-dev/tap/gitgrip` or `cargo install gitgrip`, as `gr` and `gitgrip`. You can have both installed. Whichever `gr` comes first on `PATH` answers: gitgrip 1.5 and earlier always run gr1, so if it comes first, type `gr2` for gr2 (`gr2` says so once). In a gr1 workspace, this package's `gr` runs gr1 through `gitgrip`. With no gr1 installed, it serves a workspace already moved with `gr2 workspace migrate-gr1`, and in one not yet moved it says how to move it.

For an AI coding agent, gr2 carries its own skill file: `gr2 help agent` prints it (the workspace verbs, the review flow, and the next step for each refusal), the copy of `api/skill.md` that ships in the package you installed. Save it where your agent reads skills, for example:

```bash
mkdir -p .claude/skills/gr2-review && gr2 help agent > .claude/skills/gr2-review/SKILL.md
```

## First five minutes

Every command below was run, in this order, in a clean virtualenv against a throwaway workspace of two repositories. You need two git repositories of your own, each with a remote you can push to. Clone both into one new folder, `~/ws` here; gr2 calls each one a **member** of the workspace, and the folder that holds them the **workspace**:

```text
mkdir ~/ws
git clone <your-repo-a-url> ~/ws/repo-a
git clone <your-repo-b-url> ~/ws/repo-b
```

gr2 makes commits in your name, so git needs an identity. On a machine where `git config user.name` prints nothing, set one for this shell (no global setting changes):

```text
export GIT_AUTHOR_NAME="Your Name" GIT_AUTHOR_EMAIL="you@example.com"
export GIT_COMMITTER_NAME="Your Name" GIT_COMMITTER_EMAIL="you@example.com"
```

**Before `gr2 workspace init`, push each repository's current commit to its remote.** gr2 records each member at the commit it is on, and later steps (lanes, the store, review) fetch that commit from the remote. A commit that exists only in your local clone makes them fail, one after another. `git status` in each repo should not say "Your branch is ahead", and a branch with no upstream needs `git push -u origin <branch>` first.

The **store** is gr2's record of the workspace: which commit each member is at. Lanes and reviews start from a recorded snapshot, so the walk records one. Each command names the workspace folder, so you can run them from anywhere:

```bash
gr2 workspace init ~/ws
gr2 workspace materialize ~/ws --yes
gr2 workspace status ~/ws
gr2 store init ~/ws
gr2 store commit -C ~/ws -m "first snapshot"
gr2 footprint ~/ws
```

- `workspace init` scans the folder and writes `.grip/workspace_spec.toml`.
- `workspace materialize` builds the `.grip` layout and a default unit (a worker; see below).
- `workspace status` says what kind of workspace this is.
- `store init` makes the store, which review needs.
- `store commit` records the workspace once.
- `footprint` is optional: it lists part of what gr2 wrote here, and writes nothing.

`store commit` prints nothing on success; each repo it records for the first time gets one note on stderr. `store init` also installs two git hooks in `~/ws`, so a plain `git commit` or `git push` there runs the same check as `gr2 store commit`: each member's recorded commit must already be on its remote. If your git config sets `core.hooksPath`, git skips those hooks, and gr2 says so on stderr.

You can skip this paragraph for now. A full-mode workspace starts in a new directory and clones its members itself, so it does not follow the steps above: see [Full mode: one root, two desks](#full-mode-one-root-two-desks) below. A store keeps the mode it was made with: `--mode` on an existing store that declares another mode is refused (exit 4).

A **unit** is one worker — you, or one agent — and `default` is created for you. A **lane** is one piece of work spanning repos, with its own clones, so two lanes never step on each other. A lane always holds every member of the recorded workspace: `--repos` can be left out, and if you give it, it must name them all (here `repo-a,repo-b`); a subset is refused.

```bash
gr2 lane create ~/ws default feat-x --repos repo-a,repo-b --branch feat/x
gr2 lane enter  ~/ws default feat-x --actor human:you
```

`--actor` is a label of the form `<kind>:<name>`, such as `human:alice` or `agent:builder`; replace `you` with your own name. Without it, `lane enter` uses `GR2_ACTOR`, then `human:<your git user.name>` at a terminal.

`lane create` prints the lane's record, then, per repo, the absolute directory you work in (`lane enter` prints the same directories as `repo_paths`):

```
~/ws/.grip/state/lanes/default/feat-x/lane.toml
repo-a: ~/ws/agents/default/lanes/feat-x/repo-a
repo-b: ~/ws/agents/default/lanes/feat-x/repo-b
```

Edit there — not in your original clones. Stage and commit across the lane's repos:

```bash
gr2 add . --repo-path ~/ws/agents/default/lanes/feat-x/repo-a
gr2 add . --repo-path ~/ws/agents/default/lanes/feat-x/repo-b
gr2 commit -m "my change" --workspace-root ~/ws --owner-unit default
```

`commit` with the lane flags acts on the unit's current lane, the one `lane enter` entered (`--lane <name>` names another), and commits every lane repo that has staged changes and names the repos it skipped. If every repo was skipped it exits non-zero with one sentence naming where it looked — and, when it can see them, where your staged changes actually are. Run one command across every lane repo, then turn the lane into one reviewable object. The `gr:<sha>` it prints names the whole change, across both repos, as one review. The block below opens it, then lands it: `<owner_unit>` is `default`, `review-feat-x` is a new lane for the review (any name not yet in use), and `<review_root>` is the `review_root=` that `open-project` prints. When your remotes are local paths rather than `https://github.com/<owner>/<repo>`, add `--allow-local` to `open-project`.

Landing takes a second id. `review pin` prints its own `gr:<id>`, and `publish`, `check set` and `merge` take that one, not the `gr:<sha>` from `create-project`. Run them while the lane is still entered, because they read the lane's clones. **`review merge` merges into each remote's default branch, `main` here, and pushes it.** With GitHub remotes it needs the GitHub CLI, `gh`, installed and signed in (`gh auth login`); without it, the merge refuses and lands nothing. `--approvals 0` is for working alone; with a second approver see `gr2 review --help`. `review create-project`, `open-project` and `exit-gr` are interim names: `gr2 review --help` does not list them, and `gr2 help -a` lists only `create-project`.

Run this block line by line, and fill in `<sha>`, `<review_root>` and `<id>` as you reach them; pasted whole, those lines fail and the ones after them still run:

```bash
gr2 exec run ~/ws default --actor human:you -- git status --short
gr2 review create-project ~/ws default feat-x
gr2 lane push ~/ws default feat-x
gr2 review open-project ~/ws gr:<sha> default review-feat-x --enter
gr2 review exit-gr ~/ws default <review_root> --actor human:you
gr2 lane show ~/ws default
gr2 review pin ~/ws --visibility repo-a=private --visibility repo-b=private
gr2 review publish ~/ws gr:<id>
gr2 check set ~/ws gr:<id> -- true
gr2 review merge ~/ws gr:<id> --approvals 0
gr2 lane exit ~/ws default --actor human:you
gr2 lane list ~/ws
gr2 lane remove ~/ws default feat-x
gr2 lane remove ~/ws default review-feat-x
```

- `exec run` runs one command in every lane repo.
- `create-project` prints `gr:<sha>`, the one object to review.
- `lane push` pushes every lane repo and verifies each on its remote.
- `open-project` takes that `gr:<sha>`; `exit-gr` brings you back to `feat-x`, and `lane show` says where you are.
- `review pin` prints `gr:<id>`. Give `public` instead of `private` for a public repo.
- `publish` sends the review to every member's remote.
- `check set` runs your test command: put it in place of `true`.
- `merge` lands the change on each remote's default branch.
- `lane list` says of each lane whether it is removable, or why it is kept.
- The two `lane remove` lines end the lane, with its clones and record, and then the review's lane.

`lane remove` refuses while the lane is entered or leased, or was made by `lane bind`, while any of its repos holds uncommitted work, a stash, or a commit no remote has (on any branch or tag), or while its checkout holds anything that is not one of its repos; it names each one and removes nothing. `exec run` runs whatever follows `--` in each lane repo, with your own `PATH`: a test runner works there only if it is installed where your shell finds it. `review create-project` refuses a lane repo holding any uncommitted or untracked file, so whatever a command leaves behind (`__pycache__/` after a pytest run, say) has to be in the repo's `.gitignore`. `exec run` requires `--actor`; `lane enter` and `lane exit` fall back to `GR2_ACTOR`, then `human:<your git user.name>` at a terminal. Every group and verb takes `--help` or `-h`, and a bare group prints its help. `gr2 --help` lists the everyday commands; `gr2 help -a` adds the plumbing that scripts, CI and other gr2 verbs call, each of which still runs by its full name.

gr2 has no verb that throws away ONE lane's uncommitted work. `gr2 sync run ~/ws --dirty discard` discards the uncommitted work in every lane and shared repo of the workspace at once (and refreshes the repo caches), so use it only when that is what you want. To discard one lane, reset each of its repos with git, then run `lane exit` and `lane remove` as above (which still refuses a stash or a commit no remote has). This deletes the changes and any new untracked files for good:

```text
git -C ~/ws/agents/default/lanes/feat-x/repo-a reset --hard
git -C ~/ws/agents/default/lanes/feat-x/repo-a clean -fd
git -C ~/ws/agents/default/lanes/feat-x/repo-b reset --hard
git -C ~/ws/agents/default/lanes/feat-x/repo-b clean -fd
```

## Full mode: one root, two desks

In full mode the workspace is one git repository, the root, that records each member by its own commit, and a change in a member is committed and pushed from the root. Two people (or two agents) each hold a clone of the root and move work between them with `gr2 push` and `gr2 pull`. Every command below was run, in this order, against two member repositories and one empty repository for the root. `$API` and `$WEB` stand for your members' URLs and `$ROOT` for the empty repository's URL.

The root holds its members' files and their addresses, so it belongs on a private remote, one that only people who may read every member can read. `gr2 push` refuses a remote on another host until you have said once, in each clone, that it is private: `--private-remote` says it. gr2 does not ask the host. A plain `git push` of the root does not make this check.

On desk A, make the root, say where it is pushed to, and let it clone each member:

```bash
gr2 store init --mode full ~/full --remote $ROOT --clone api=$API --clone web=$WEB
cd ~/full
```

It says under which name and address its commits are written. For another name, or for a root in a repository you have already (one made at a host with a README, say), go into that repository first, set `git config user.name` and `git config user.email` there, and run `gr2 store init --mode full` in it. It must be on `main` with nothing uncommitted, and it keeps its history.

Edit a file in `api` (say `api/README`), then commit it from the root and push:

```bash
gr2 commit -a -m "api: first change"
gr2 push --private-remote
```

`-a` stages each member's tracked changes, and the root's own, as `git commit -a` does. To take a change back, put the file back as it was and run `gr2 commit -a` again; the next `gr2 push` and `gr2 pull` take it back for everyone else. The push says which members' changes travelled with the root; their own repositories have not moved. A root made without `--remote` gets it at the first push: `gr2 push --to $ROOT`.

On desk B, join by cloning the workspace. That clones the root and puts each member at what desk A pushed:

```bash
gr2 clone $ROOT ~/full-b
cd ~/full-b
```

It does what `git clone` and then `gr2 checkout` in the new folder do. A plain `git clone` alone brings the root's `main` but not the names gr2 keeps beside it. `gr2 checkout` fetches them from `origin` the first time and puts each member at its pin, with desk A's change applied and staged, not committed; `gr2 pull` and `gr2 push` fetch them too. Until a clone has them, `gr2 status` and `gr2 commit` refuse (exit 4) and name `gr2 checkout` as the step.

Back on desk A, edit a file in `web`, then commit and push:

```bash
cd ~/full
gr2 commit -a -m "web: a change"
gr2 push
```

On desk B, pull brings desk A's change to `web` into the checkout:

```bash
cd ~/full-b
gr2 pull
```

Desk B edits `api`, commits and pushes, and desk A pulls it:

```bash
gr2 commit -a -m "api: a change from desk B"
gr2 push --private-remote
cd ~/full
gr2 pull
```

`gr2 push` refuses when the root's remote has moved since your last pull, and pushes nothing; pull, then push again. When both desks changed one file on different lines, the pull keeps both; on the same lines it stops, names the member and the file, and changes nothing. `gr2 pull` refuses while any member holds work not yet in a commit, and pulls nothing; commit it with `gr2 commit -a` first. `gr2 checkout` and `gr2 pull` are listed by `gr2 help -a`.

## What works today, and what is not there yet

Alpha 2 is a working local workspace layer. Verified by running the walk above:

- `workspace` (init, materialize, status, migrate-gr1 from a gr1 gripspace), `lane` (create, enter, exit, current, lease), `store` (init, commit, log, diff, checkout), `exec run`, `repo status`, `sync status`, `review create-project`.
- Lanes are independent clones: two lanes, or two agents, never share refs, an index, or a working tree.
- A lane commit that commits nothing anywhere refuses loudly instead of reporting success.

Not there yet:

- No gr2 verb discards one lane's uncommitted work yet; `sync run --dirty discard` discards all of them at once, and the git lines under the lane walk do one by hand. A lane commit that was never pushed still blocks `lane remove`.
- The full walk with **remote** PRs (`gr2 push`, `gr2 pr create`) is documented in `--help` but was not exercised in a clean environment for this README; treat those two as alpha.
- `gr2 --help` and some verb output still say "prototype" in places; the wording is being cleaned up as verbs land.
- The Rust `gr` (gr1) still owns `spawn`, `fleet`, and `manifest` until their gr2 ports land. Everything else — workspace sync, lanes, the multi-repo slice, its review — is gr2's job; if a verb is missing or wrong there, that is a bug worth reporting, not a reason to reach for gr1.

## How it was checked

Everything here is a check you can run yourself from a clone of this repository.

- **The walk.** The [first five minutes](#first-five-minutes) above is the
  check behind "What works today": run it in an empty directory and compare.
- **The test suite.** From the repository root:

  ```bash
  pip install -e "gr2[dev]"
  cd gr2 && pytest
  ```

  This collects `gr2/tests` and `gr2/gr2/overlay/tests` (the `testpaths` in
  `gr2/pyproject.toml`, which are relative to `gr2/`).
- **On every push and pull request.** The `CI` workflow
  (`.github/workflows/ci.yml`) runs on pushes and pull requests to `main`,
  `dev` and `release/*`. Its `gr2_python` job runs the same suite on
  Python 3.11 (the floor in `requires-python`) and 3.13, split into six
  shards by test file. To run one shard locally:
  `cd gr2 && GR2_TEST_SHARD=1/6 pytest`. `gr2/tests/test_ci_shards.py`
  checks that the six shards together cover the whole suite.
- **No stale bytecode.** After the tests, CI runs
  `./scripts/check-no-orphan-pyc.sh`, which fails on a `.pyc` with no
  source beside it, and `./scripts/check-no-orphan-pyc-selftest.sh`, which
  proves that check can fail.
- **One summary check.** The `CI` job at the end of the workflow needs every
  job above it.
- **Lint is reported, not gated.** `cd gr2 && ruff check .` uses the same
  config as CI; CI prints its findings but does not fail on them yet.

## Commands

The everyday commands, what `gr2 --help` shows. `gr2 help <command>` prints any command's own help, as `git help <command>` does.

| Group | Verbs |
|---|---|
| `workspace` | init, materialize, status |
| `exec` | run |
| (top level) | clone, branch, change, add, commit, push, status, update, footprint |
| `lane` | create, enter, exit, list, push, remove |
| `store` | init, add, commit, check, push, status, materialize |
| `review` | open, run, pin, publish, receive, show, stamp, merge, update, close |
| `pr` | create, status, merge, view |
| `check` | run, show, set |
| `sync` | status, run |

### Plumbing

What scripts, CI and other gr2 verbs call. These are hidden from `gr2 --help`, listed by `gr2 help -a`, and each runs by its full name.

| Group | Verbs |
|---|---|
| (top level) | plan, apply, prune, checkout, pull, follow, pin, promote, record |
| `workspace` | init-from-topology, convert-clone, detect-gr1, migrate-gr1, retire-gr1, migrate-lane-state, bootstrap-gr1, gitinclude |
| `spec` | show, validate |
| `lane` | show, resolve, bind, lease |
| `sync` | wait |
| `pr` | checks |
| `review` | check, checkout-pr, read-pr, verify, repin, create-project, stamps, merged, blockers, list |
| `store` | log, diff, checkout, migrate, migrate-reviews |
| `exec` | status |
| `repo` | status, projection-run |
| `hooks` | trust, revoke, status, show, run |
| `proto` | json |
| `target` | set, show, unset |
| `config` | show, apply, restore |

`gr2 change` commits and branches every changed member in one command, at the same safety as git itself. It refuses before any write when a member cannot take the change, and on a failure or an interrupt it undoes the members it touched, in reverse order.

Every `store` verb names its workspace with `-C/--root <root>`, else reads the current directory.

`review bind`, `review approve` and `review rebind` remain as aliases of `pin`, `stamp` and `repin`.

The words these commands use (lane, pin, stamp, repin, gate, review) are defined in [docs/GLOSSARY.md](docs/GLOSSARY.md).

## Stamps (unsigned approvals)

Inside a workspace with one pinned review matching every member's current head,
a reviewer stamps it as the workspace's Git `user.name`:

```bash
gr2 review stamp
gr2 review merge
```

A reviewer whose own workspace does not hold the reviewed repos (another team's
gripspace) receives the review, opens a lane, and stamps from the lane (or from one
repo directory in it). The stamp uses the store of the workspace the lane was opened
from and the repos checked out in the lane, and records the git `user.name` of that
workspace, not of the lane:

```bash
gr2 review receive <their-workspace> gr:<id> --remote <member-remote>
gr2 review open <their-workspace> gr:<id> --lane-dir <lane>
gr2 review stamp <lane>
```

The author recorded by the pin, and anyone who authored a commit in its range,
cannot stamp it. A stamp records an approval; approver names are self-declared and receipts say `signed: false`.
Repeated stamps by the same name count once. A moved head needs a new pin
and fresh stamps. Signing is not implemented by these commands. `review stamps` still counts
stamps on a pin whose feature branch has moved, and says so per member (`moved_since_pin`, `null` when
unreadable) with one stderr line, since `blockers` and `merge` will refuse it.

The workspace's `grip.toml` sets the number required before merging:

```toml
[approvals]
required = 2
```

The default is zero; `review merge --approvals N` can raise the count for that
run, but cannot lower the workspace policy. With zero required, the merge gate
skips approval counting. When approvals are required, broken records or different
chain tips across member remotes refuse before this run pushes a merge. After a refused stamp, rerun
`review stamp` to read the current chain and retry with a lease.

## Overlay substrate

gr2 also carries the config-overlay substrate (capture, compose, and materialize configuration layers over a workspace): see [docs/OVERLAY-SUBSTRATE.md](docs/OVERLAY-SUBSTRATE.md).

## Development

From the repository root, install, run the suite (tests and overlay tests), then lint with CI's config:

```bash
pip install -e "gr2[dev]"
cd gr2
pytest
ruff check .
```

The Rust development binary is **`gr2-dev`** — built by `cargo build -p gr2-cli --release`, `publish = false`, and not shipped with `cargo install gitgrip`. It answered to the name `gr2` until 2026-09-30, so a branch written before that rename goes red on `cargo test -p gr2-cli` with `CARGO_BIN_EXE_gr2 is unset`; the repair is `cargo_bin("gr2-dev")`, from which Cargo derives `CARGO_BIN_EXE_gr2-dev`.

Migration: use `gr2 review check` for compiled review requirements. `review requirements`
remains a hidden alias with a warning on stderr until beta. Both report `satisfied`
in the same JSON payload, and a missing reviewer remains a reported status with exit 0.

A bare `gr2 review open <workspace>` uses the workspace's sole pinned review. Its default directory is `<workspace>.review/<sha8>` in the workspace's parent directory, and the command announces that path on stderr. Give `--lane-dir` to choose another location.

New pinned reviews record the author's Git `user.name` from the workspace root.
If Git has no configured name, run `export GIT_AUTHOR_NAME='Your Name'` (this shell only) or `git config --global user.name 'Your Name'`.
`review show --json` and `review verify --json` include this author; older pinned reviews
remain readable without an author field, and reading them does not invent one.

## Run a review's tests

`gr2 review run` runs the reviewed tree's tests inside the review's lane, and only after it proves the lane equals the pinned tree. What to install and what to test comes from the reviewed repo itself: a tracked `.review-install` file at the repo root, read whenever the flags are left out. For a Python repo tested with pytest it needs two lines: the package the run must import from inside the lane, and an install that brings pytest:

```
# .review-install
package = mypkg
install = {venv} -m pip install -e {lane} pytest
```

`{venv}` is the lane venv's Python executable, not its directory, and `{lane}` is the lane's checkout of the repo; both are filled in per token. Without an `install` line the run uses `<lane venv python> -m pip install -e <lane>`, which installs your package and no test runner, so a pytest repo without the line refuses (`pytest_not_installed`). Either way the repo must be pip-installable (a `pyproject.toml` or `setup.py` declaring that package). For another language, declare the runner and its command instead, for example `runner = cargo` and `test = cargo test`. The recognised keys are `install`, `package`, `runner`, `test` and `reports`; any other key is refused (`bad_hint`). A repo with no `.review-install` must pass `--package` and/or `--install`, and with neither the run refuses (`no_package`). `gr2 review run --help` has the full list.


## Transfer a native review

Publish an existing pinned review and receive it in another native workspace, a full-mode one included:

```bash
gr2 review publish gr:<full-review-id> --remote https://example.org/workspace.git
gr2 review receive gr:<full-review-id> --remote https://example.org/workspace.git
gr2 review show gr:<full-review-id>
gr2 review verify gr:<full-review-id>
gr2 review open gr:<full-review-id> --lane-dir /absolute/fresh-review
```

Declare what is true of each member's repository when the review is pinned:
`gr2 review pin <workspace> --visibility <member>=public|private`, once per member (or each
row's `visibility` field in `--rows-json`). A member with no declaration reads public, so
declare `private` for every private repository, including in a review of one member, where
nothing refuses an undeclared member. Publish refuses `visibility_mismatch` for a review of
several members with any member undeclared, because the review names every member and goes
only where every member may be seen. A private member publishes only to a private or
host-local remote (an absolute path, or a `file://` URL with no host); a target that is no
member's remote and is not host-local reads public. If a private member is refused because
the target is public, the fix is a different target, not a different declaration.

A pinned review is also committed into the workspace's own tree, so pushing the workspace
carries it. `gr2 store push` and the workspace's pre-push hook (a plain `git push` of the
branch) apply the same target rule to every review record in the history being pushed: a
record that names a private member is refused (`visibility_mismatch`, exit 2) when the target
reads public, and a record that cannot be read is refused too. A full-mode store also commits
each member's unpushed commits into the same tree (`.grip/fields/<member>/layers/<pin>`), so the
same push carries them: a layer of a member that no review record in the pushed history names
is refused when the target is not host-local, and a member a record does name is judged by that
record. A first push to a host-local
target (`gr2 store push --to <path>`) goes. To push to an address you know is private, declare
it in the workspace's `grip.toml`: `[store]` with `visibility = "private"` and `origin = "<the
address>"`. The line is honoured only for that exact address, and gr2 does not check the
host; the declaration is your claim. `git push --no-verify`, a clone where the hook is not
installed, and `git push --mirror` from a workspace without the hook are outside this check.

The root defaults to the current workspace. Use `-C /absolute/workspace` to override
it. Transport requires an independently supplied full 40-character lowercase
review ID and an explicit HTTPS URL or absolute local remote path. It does not
infer the expected ID from the remote. A review is published at
`refs/dev.synapt.grip/__reviews__/v1/<full-review-id>`; `--ref`, when supplied, must be
exactly that, or the older `refs/dev.synapt.grip/__reviews__/<full-review-id>`. Invalid explicit input is
refused without falling back to context.

Publish transfers only that review ref and confirms its returned target. Receive
compares both the advertised and actual fetched raw target with the expected ID,
requires a commit and recomputable review content, then creates the canonical
local review ref. A valid same-ID receive is idempotent. A conflicting existing ref
is refused. Object downloads may remain after refusal. The owned temporary ref
is removed separately, and cleanup failure is reported without replacing a
primary failure.

Receive also fetches each member's pinned head from the remote it read the review
from, one `heads` row per member. A member whose recorded remote is another one
(a review published to a staging remote) is `not_this_remote`. `gr2 review open`
builds the lane from the range the review carries, and the row's `next` names that
command. `gr2 review show --diff` and `gr2 review stamp` still need the head: they
refuse until the author pushes it to the member's own remote and it is fetched.

The review commit carries its trees, blobs and range patches. It does not make
its recorded base or original member head reachable as Git parents. Keep each
member's base reachable at its recorded remote for reconstruction. `verify`
checks content consistency, not current remote state, provenance or approval.
`open` checks reconstructed member trees. Commit identity can differ from the
original head. Receiving content grants no local approval, allocation, selection
or cleanup authority. Opening a reconstruction remains a separate operation.


## External PR adapters

External packages can expose a zero-argument factory through the
`gr2.platform_adapters` entry-point group. See [the adapter contract](docs/PR-LIFECYCLE.md#51-adapter-protocol-and-capabilities)
for registration, optional operation capabilities and merge head-pin requirements.
What changed in that protocol, release by release, ships in the package: read it from
an install with `importlib.resources.files("gr2") / "PLATFORM_ADAPTER_CHANGELOG.md"`,
or in this repository at [gr2/PLATFORM_ADAPTER_CHANGELOG.md](gr2/PLATFORM_ADAPTER_CHANGELOG.md).
Select the installed adapter with `gr2 pr create ... --platform NAME` on a
materialized lane. The bound-lane path currently pushes and returns its receipt.

PRs start as drafts by default. `--draft` is explicit draft creation, while
`--no-draft` explicitly creates non-drafts. The same default applies to
`CreatePRRequest` and `create_pr_group`. Existing Python callers can retain
non-draft creation with `draft=False`. Plugins execute trusted Python from the
existing environment. The CLI never installs or downloads them.

## Checks on a plain Git remote

Run a command at an exact full commit id in a disposable checkout, then publish
its exit status to the repository's remote:

```sh
gr2 check run ./repo -- python -m pytest
gr2 check show ./repo --json
```

With no flags, the remote is the current branch's upstream (else `origin`) and the head is `HEAD`,
as a full commit id. gr2 prints what it resolved on stderr. `--remote` (a URL, an absolute path or a
remote's name), `--head` and `--name` override them. With no upstream and no `origin`, it refuses and
asks for `--remote`.

Absolute paths to local bare remotes also work. Observations live at
`refs/dev.synapt.grip/__checks__/v1`, keyed by commit id. `check show` fetches a
fresh snapshot; a different commit has no check even when its tree is identical.
Supplied `--require` names replace the default `test` requirement. For both
checks, use `--require test --require lint`.

The read JSON contains `status`, `record_id` (the head's record-set blob id or
null), `snapshot_oid`, `head`, `member_key`, `records`, and `reason`. Each
observation retains its fields and adds a SHA-256 `observation_id`.

A review over several members is checked as one set. `gr2 check set <workspace> <review> -- <command>` takes the
`gr:<sha>` that `gr2 review pin` prints, not the project id from `review create-project` (that one is refused as
`project_review_not_checked`). It reconstructs every member at its pinned head side by side (`GR2_SET_ROOT`, `GR2_REVIEW_ID` and `GR2_SET_MEMBERS`
name them), runs the command once, and publishes one `set` observation per member remote, carrying the review and the
identity of the set. With no `--check`, `gr2 review merge` on a multi-member review requires that record AND each
member's `test` at its head: a member whose recorded `test` is red is refused and nothing lands, and a member with no
`test` record of its own is decided by the passing set (members that import each other cannot pass a test alone), so
one `check set` and the approvals are enough to merge. `--check test` names `test` explicitly and only a `test` record
decides it (one that `check set --name test` wrote for this review counts); its refusal prints that `check set`. On a
one-member review the default `test` is also decided by a passing `set` record for this review at that head. A `set`
record for another review or other heads never counts. The requirement comes from the
review, not from the person merging: on a multi-member review `--no-set` is refused, and so is any `--check` name other
than `test` and `set`. `review pin` refuses a multi-member review whose rows do not each carry a `source` or a `range`,
because `check set` could never run on it. `check set` refuses the reviews that
`publish` refuses, those that mix public and private members, before the command runs. `check show --require set --review <id>` reads a `set` record for another
review as stale.

A failed command is recorded and `check run` exits 1. Publication or execution
refusals exit 2. `check show` returns `pass`, `fail` or `absent` in its JSON;
failed or unmeasurable reads exit 2. Conflicting pass and fail observations both
survive and refuse readiness. Rerunning a check does not erase its earlier
failure at that commit. Concurrent writes union observations with bounded
compare-and-swap retries. An unmeasurable push acknowledgement is reported as
indeterminate unless a fresh remote read confirms the observation.

## Merge a pinned review into plain Git remotes

```sh
gr2 review merge
```

This merges the review pinned at the members' current heads, from their current branch, into the
branch on each remote that still sits at the reviewed base, and prints what it resolved. If several
branches sit there, it asks for `--into`. It merges only if every member's remote feature
branch is still the reviewed head, the target is still the reviewed base, and the exact-head check
passes. If any member fails that preflight, nothing is pushed. Merges are separate pushes, not atomic
across repos: a member that moves after an earlier member was pushed is refused, and the run exits 4. That
member's `next` is the recovery that reaches exit 0, in the order it runs. A check over the moved branch
(`gr2 check set --at-remote-heads`) passes but never moves the pin, so the same review still exits 4, and a new pin
over every member is refused (`base_not_live_head`: the merged members' target moved). So commit a new head on that
member, pin that member alone before you push, push, publish, check, and `gr2 review merge` the new review.

A push the remote refuses (for example a hook) half-lands the same way: the earlier member stays merged,
the refused one stays at its base, the receipt shows that member's `push_error`, and the run exits 4.
`gr2 review merged` reports which members landed and also exits 4. To finish, clear the cause and rerun the
same `gr2 review merge`: a member already merged is reported `already_merged` and not merged again, and the
rest go through the same preflight. When the merge requires approvals, `gr2 review stamp` the same review
before the rerun if the review is not stamped yet: it stamps while any member has yet to land. A member whose branch moved meanwhile is refused by that preflight with a
`next:` step in the receipt, its target does not move, and the run still exits 4.

Exit codes:
- 0: all merged;
- 3: none merged (refused);
- 4: partial or unknown.

At exit 4, when at least one member landed and the run is not complete (another member did not land, or a landed member carries a refusal code), gr2 also prints one line to stderr after the JSON receipt, in the shape `partial: merged <key> (<sha12>); not merged <key> (<reason>); not known <key> (<reason>)`, where a merged member that carries a refusal code shows it beside the sha as `<key> (<sha12>; <code>)` (a member stranded or left unmeasured after its merge), `<reason>` is the member's refusal code (or, if it has none, `no refusal code` for a member not merged and `unknown` for a member not known), several members are joined by `, `, and a side with no members is left out. `not known` holds each member the run never measured and each whose push went unconfirmed (`push_unconfirmed`: it may still land). When the run measured no member at all (the pinned review could not be read), the line is `partial: nothing measured (<code>)`, naming the receipt's refusal code; the receipt stays the record.

A review id, `--from` and `--into` override the defaults. Zero or several matching pinned reviews, or members on
different branches, refuse and name the value to pass.

These records are attestations by writers trusted with remote access, not signed
proof against a writer who can forge Git objects. Test output and environment
contents are not uploaded. Read this custom ref through gr2; plain `git notes`
cannot read notes outside `refs/notes/`.
