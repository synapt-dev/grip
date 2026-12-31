<p align="center">
  <img src="assets/banner.svg" alt="gitgrip - git a grip" width="600">
</p>

<p align="center">
  <a href="https://crates.io/crates/gitgrip"><img src="https://img.shields.io/crates/v/gitgrip.svg?style=flat-square&color=9A3412" alt="crates.io version"></a>
  <a href="https://github.com/synapt-dev/grip/blob/main/LICENSE"><img src="https://img.shields.io/crates/l/gitgrip.svg?style=flat-square&color=7C2D12" alt="license"></a>
  <a href="https://crates.io/crates/gitgrip"><img src="https://img.shields.io/crates/d/gitgrip.svg?style=flat-square&color=431407" alt="downloads"></a>
</p>

<p align="center">
  Multi-repo workflow tool for synchronized branches, linked PRs, and gated merges.
</p>

---

> **Two tools live here.** gr1 (the `gr` command) is the finished 1.0 tool, written in Rust; gr2 (the `gr2` command) is its successor, written in Python and still an alpha. Pick gr1 for a stable tool today, or gr2 to try what comes next.

> **gr1 has reached 1.0 and is now in maintenance mode.** [gr2](gr2/docs/GR2-MVP.md) is the active development target, bringing declarative workspace specs, lane-aware execution, and a migration path from gr1. See the [migration playbook](gr2/docs/GR1-GR2-MIGRATION-PLAYBOOK.md) for details. gr1 will receive critical bug fixes only.

> The Rust gr2 prototype is frozen as reference material; active gr2 work is Python-first and governed by the [core-engine seam](gr2/docs/CORE-ENGINE-SEAM.md).

Manage multiple related repositories as a single workspace with synchronized branches, linked pull requests, and gated merges.

Inspired by Android's [repo tool](https://source.android.com/docs/setup/create/repo), gitgrip brings manifest-based multi-repo management to any project.

## Concepts

| Term | Definition |
|------|-----------|
| **Gripspace** | The `.gitgrip/` directory — workspace-level config, state, and manifest. One per workspace, shared across all griptrees. |
| **Griptree** | A worktree-based checkout managed by gitgrip. Each agent or feature branch gets its own griptree with isolated code but shared gripspace config. |
| **Manifest** | The config file (`gripspace.yml`) inside `.gitgrip/` that defines repos, scripts, hooks, and workspace settings. |
| **Repo** | A git repository within the workspace. Multiple repos coexist under one gripspace. |

## Features

- **Manifest-based configuration** - Define all your repos in a single YAML file
- **Composable workspaces** - Inherit repos, scripts, hooks, and env from shared gripspace repositories
- **Multi-platform support** - Works with GitHub, GitLab, Azure DevOps, and Bitbucket (even mixed in one workspace)
- **Synchronized branches** - Create and checkout branches across all repos at once
- **Linked PRs** - Create pull requests that reference each other across repos
- **Gated merges** - Every linked PR's gates (approval, checks, mergeable) are checked before any PR merges, unless waived with `--skip-gate` or `--force`; the merges themselves are separate platform merges, so a PR already merged stays merged if a later one fails
- **Status dashboard** - See the state of all repos at a glance

## Installation

### gr2 (Python CLI, alpha)

This section installs gr2. The sections after it (Homebrew, crates.io, GitHub Releases, source) install gr1, the Rust tool; pick one.

gr2 is the workspace layer for multi-repo work: a workspace over your repos,
isolated lanes to work in, and one grouped review per slice. Install the alpha
from PyPI (the package is `gitgrip`; the command is `gr2`):

```bash
uv tool install --compile-bytecode --pre gitgrip
```

Without uv: `pip install --pre gitgrip`.

**Used gr2 2.0.0a5 to 2.0.0a14?** Some gr2 commands in these versions could
write a private repository's files, name or address, or work you had not pushed
yet, to a public repository. The lines above leave an older gr2 in place.
Upgrade with `uv tool install --prerelease allow gitgrip@latest`, or
`pip install --pre -U gitgrip`, and check with `gr2 --version`. Then read
[who is affected, what to do after the upgrade, and how to look](https://github.com/synapt-dev/grip/releases/tag/gr2/v2.0.0a15).

Start with [gr2/README.md](gr2/README.md) for the five-minute walk. Everything
below installs the Rust gr1 `gr`.

### Homebrew (macOS/Linux)

```bash
brew tap synapt-dev/tap
brew install synapt-dev/tap/gitgrip
```

If you installed from the earlier tap, run `brew untap laynepenney/tap` as
well. That tap is archived, and leaving both tapped makes the bare formula
name ambiguous.

### From crates.io

```bash
cargo install gitgrip
```

### From GitHub Releases

Pre-built binaries for Linux (x86_64), macOS (Apple Silicon) and Windows (x86_64) are available on the [releases page](https://github.com/synapt-dev/grip/releases).

### From Source

```bash
git clone https://github.com/synapt-dev/grip.git
cd grip
cargo build --release

# Binary is at target/release/gr (or gr.exe on Windows)
# Install to ~/.cargo/bin:
cargo install --path .
```

## Quick Start

You need two git repositories of your own, each with a remote you can push to (two small repos you own are fine). Clone both into one new folder and push any local commits first. gr2 commits in your name, so if `git config user.name` prints nothing, export `GIT_AUTHOR_NAME`, `GIT_AUTHOR_EMAIL`, `GIT_COMMITTER_NAME` and `GIT_COMMITTER_EMAIL` first:

```text
mkdir ~/ws
git clone <your-repo-a-url> ~/ws/repo-a
git clone <your-repo-b-url> ~/ws/repo-b
```

Each command below names the workspace folder, so you can run them from anywhere:

```bash
gr2 workspace init ~/ws
gr2 workspace materialize ~/ws --yes
gr2 workspace status ~/ws
gr2 store init ~/ws
gr2 store commit -C ~/ws -m "first snapshot"
```

- `workspace init` scans the folder and writes `.grip/workspace_spec.toml`.
- `workspace materialize` builds the `.grip` layout and a default unit.
- `workspace status` says what kind of workspace this is.
- `store init` makes the workspace snapshot store.
- `store commit` records the workspace once; lanes start from a recorded snapshot.

`store init` also installs two git hooks in `~/ws`, so a plain `git commit` or `git push` there runs the same check as `gr2 store commit`: each member's recorded commit must already be on its remote. If your git config sets `core.hooksPath`, git skips those hooks, and gr2 says so on stderr.

That is the whole first step. The everyday commands across repos are `cd ~/ws && gr2 status` and `gr2 sync run ~/ws` (fetch every repo and fast-forward the clean ones); `gr2 branch` switches only the workspace's own repo. [gr2/README.md](gr2/README.md) carries on from here with lanes and grouped review.

**Which `gr` did you get?** `pip install --pre gitgrip` (or the `uv tool install` line above) installs three commands: `gr2`, `gr` and `git-review`. The command to type for gr2 is `gr2`. On a machine with only that install, `gr` runs gr2 too, so gr1's commands such as `gr init` and `gr spawn` answer "No such command", `gr sync` prints help, and `gr branch` switches only the workspace's own repo, not each member. gr1 is the Rust tool, installed from Homebrew, crates.io, GitHub Releases or source (see Installation above), and its Quick Start is the next section.

## Quick Start (gr1)

> This Quick Start is for gr1, the Rust tool. If you only installed gr2 from PyPI, start with the section above instead.

### 1. Create a manifest repository

Create a new repo to hold your workspace config (e.g., `my-workspace`), then add a `gripspace.yml`:

```yaml
version: 1

manifest:
  url: git@github.com:your-org/my-workspace.git

repos:
  frontend:
    url: git@github.com:your-org/frontend.git
    path: ./frontend
    default_branch: main

  backend:
    url: git@github.com:your-org/backend.git
    path: ./backend
    default_branch: main

  shared:
    url: git@github.com:your-org/shared-libs.git
    path: ./shared
    default_branch: main

settings:
  pr_prefix: "[cross-repo]"
  # Stops at an unexpected merge error. Never undoes a merge: see "Merge Strategies" below.
  merge_strategy: all-or-nothing
```

### 2. Initialize a workspace

**From a manifest URL:**
```bash
gr init git@github.com:your-org/my-workspace.git
```

**From existing local directories:**
```bash
# Auto-scan current directory for git repos
gr init --from-dirs

# Scan specific directories
gr init --from-dirs --dirs ./frontend ./backend

# Interactive mode - preview and edit manifest before saving
gr init --from-dirs --interactive
```

This creates the gripspace at `.gitgrip/` with the manifest at `.gitgrip/spaces/main/gripspace.yml` (with legacy `.gitgrip/manifests/manifest.yaml` compatibility).

### 3. Start working

```bash
# Check status of all repos
gr status

# Create a feature branch across all repos
gr branch feature/new-feature

# Make changes, commit in each repo, then create linked PRs
gr pr create --title "Add new feature"

# Sync all repos with latest from remote
gr sync
```

## Tutorial

For gr2, start with the gr2 walk at the top of [grip-tutorial](https://github.com/synapt-dev/grip-tutorial). For gr1, work through the [layered gripspaces codelab](https://synapt.dev/grip/tutorial/)
with its [runnable fixture](https://github.com/synapt-dev/grip-tutorial).
The six chapters start from a clean workspace, then build through materialization,
composition, overrides, and extension.

## Commands

| Command | Description |
|---------|-------------|
| `gr init <url>` | Initialize workspace from manifest repo |
| `gr init --from-dirs` | Initialize workspace from existing local directories |
| `gr sync` | Pull latest from all repos (parallel by default) |
| `gr sync --sequential` | Pull repos one at a time |
| `gr status` | Show status of all repos |
| `gr branch [name]` | Create or list branches |
| `gr checkout <branch>` | Checkout branch across repos |
| `gr checkout -b <branch>` | Create and checkout branch in one command |
| `gr checkout add <name>` | Create an independent child checkout from cached repos |
| `gr add [files]` | Stage changes across repos |
| `gr diff` | Show diff across repos |
| `gr commit -m "msg"` | Commit across repos |
| `gr push` | Push across repos |
| `gr pr create` | Create linked PRs |
| `gr pr status` | Show PR status |
| `gr pr merge` | Merge all linked PRs |
| `gr pr checks` | Show CI check status |
| `gr pr diff` | Show PR diff |
| `gr repo add <url>` | Add a new repository to workspace |
| `gr repo list` | List all repositories |
| `gr repo remove <name>` | Remove a repository |
| `gr group list` | List all groups and repos |
| `gr group add <group> <repos>` | Add repos to a group |
| `gr group remove <group> <repos>` | Remove repos from a group |
| `gr manifest schema` | Show manifest schema specification |
| `gr forall -c "cmd"` | Run command in each repo |
| `gr tree add <branch>` | Create a worktree-based workspace |
| `gr tree list` | List all griptrees |
| `gr tree remove <branch>` | Remove a griptree |
| `gr tree return` | Return to griptree base branch, sync, and optionally prune feature branch |
| `gr pull` | Pull latest changes across repos |
| `gr rebase` | Rebase across repos |
| `gr rebase --upstream` | Rebase onto per-repo upstream (griptree-aware) |
| `gr grep <pattern>` | Search across all repos |
| `gr prune` | Clean up merged branches (dry-run) |
| `gr prune --execute` | Delete merged branches |
| `gr gc` | Run garbage collection across repos |
| `gr cherry-pick <sha>` | Cherry-pick commits across repos |
| `gr ci run/list/status` | CI/CD pipeline operations |
| `gr link` | Manage file links |
| `gr run <script>` | Run workspace scripts |
| `gr env` | Show environment variables |
| `gr cache status` | Show machine-level cache state for workspace repos |
| `gr cache bootstrap` | Materialize missing machine-level repo caches |
| `gr cache update` | Fetch updates into existing machine-level repo caches |
| `gr bench` | Run performance benchmarks |
| `gr completions <shell>` | Generate shell completions |

### Command Details

#### `gr init <manifest-url>`

Initialize a new workspace by cloning the manifest repository and all defined repos.

#### `gr init --from-dirs`

Initialize a workspace from existing local git repositories. Discovers repos, extracts remote URLs and default branches, and generates a manifest.

| Option | Description |
|--------|-------------|
| `--from-dirs` | Create workspace from existing directories |
| `--dirs <paths>` | Specific directories to scan (default: all subdirs) |
| `-i, --interactive` | Preview manifest and confirm before writing |

**Features:**
- Auto-detects remote URLs and default branches
- Handles duplicate directory names with auto-suffixing
- Initializes manifest as a git repository with initial commit
- In interactive mode, edit the generated YAML before saving

#### `gr sync [options]`

Pull latest changes from the manifest and all repositories. Syncs in parallel by default for faster performance.

| Option | Description |
|--------|-------------|
| `--sequential` | Sync repos one at a time (slower but ordered output) |
| `--group <name>` | Only sync repos in this group |
| `-f, --force` | Force sync even with local changes |
| `--reset-refs` | Hard-reset reference repos to configured upstream branches |

#### `gr status`

Show status of all repositories including branch, changes, and sync state.

#### `gr cache <subcommand>`

Manage the machine-level bare-repo cache used by workspace repos.

By default caches live under `~/.grip/cache/`, keyed by canonical repo identity.
You can override the cache root with `GRIP_CACHE_DIR` when you need a custom or
isolated cache location.

| Subcommand | Description |
|-----------|-------------|
| `gr cache status` | Show whether each workspace repo has a cache and where it lives |
| `gr cache bootstrap` | Create missing caches without touching existing ones |
| `gr cache update` | Fetch updates into existing caches |
| `gr cache remove <repo>` | Remove one repo cache explicitly |

**Examples:**

```bash
# See where caches are currently resolved
gr cache status

# Create missing caches before materializing child checkouts
gr cache bootstrap

# Use a custom cache root for an isolated environment
GRIP_CACHE_DIR=/tmp/grip-cache gr cache status
```

#### `gr checkout <branch>`

Checkout a branch across all repos. Can also create branches with the `-b` flag.

| Option | Description |
|--------|-------------|
| `-b` | Create branch if it doesn't exist |
| `--base` | Checkout the griptree base branch (griptree workspaces only) |

#### `gr checkout add <name>`

Create an independent child checkout under `.grip/checkouts/<name>/` using the
workspace cache as an accelerator.

Unlike `gr tree add`, this creates normal child clones with their own `.git`
directories. The checkout keeps the canonical remote URL as `origin`; the cache
is only used to speed up materialization.

| Option | Description |
|--------|-------------|
| `--repo <name>` | Only materialize specific repos |
| `--group <name>` | Only materialize repos in a group |

**Examples:**

```bash
# Materialize all repos into an independent child checkout
gr checkout add sandbox

# Materialize only the docs group
gr checkout add docs-only --group docs

# Materialize just one repo
gr checkout add app-only --repo app
```

#### `gr checkout list`

Show the currently materialized child checkouts under
`.grip/checkouts/`.

**Examples:**

```bash
# List all materialized child checkouts
gr checkout list
```

#### `gr checkout remove <name>`

Remove a materialized child checkout under `.grip/checkouts/<name>/`.

This deletes the child clone only. It does not delete the shared cache under
`~/.grip/cache/`.

**Examples:**

```bash
# Remove a disposable child checkout
gr checkout remove sandbox
```

#### `gr branch [name]`

Create a new branch across all repositories, or list existing branches. Manifest repo is always included.

| Option | Description |
|--------|-------------|
| `-r, --repo <repos...>` | Only operate on specific repos |
| `-d, --delete` | Delete the branch |
| `-m, --move` | Move commits to new branch |

#### `gr pr create`

Create linked PRs across repos with changes.

Run from inside a repo, it opens PRs for the repos on that repo's branch and
lists any other repo with commits ahead on a different branch. Run from the
workspace root with repos on different branches, it refuses and names each
group. `--repo` includes repos regardless of branch (`--repo manifest` selects
the manifest).

| Option | Description |
|--------|-------------|
| `-t, --title <title>` | PR title |
| `-b, --body <body>` | PR body |
| `-d, --draft` | Create as draft |
| `--push` | Push branches first |
| `--repo <repos>` | Only these repos, comma-separated, whatever branch they are on (`manifest` names the manifest) |
| `--base <branch>` | Base branch for the PR (overrides the grip target) |

#### `gr pr merge`

Merge all linked PRs, after checking each one's gates. The merges are separate platform merges, not one transaction: a PR already merged stays merged if a later one fails. See Merge Strategies for which failures stop the remaining merges.

| Option | Description |
|--------|-------------|
| `-m, --method <method>` | merge, squash, or rebase. Defaults to `settings.merge_method`, or a merge commit |
| `--skip-gate <gate>` | Waive ONE named gate and no others: `approval`, `checks`, `mergeable`. Repeatable |
| `-f, --force` | Waive every gate. Prefer `--skip-gate` |
| `-u, --update` | Update branch from base if behind, then retry merge |
| `--auto` | Enable auto-merge (merges when all checks pass) |

Three gates run before a merge: `approval` (a formal platform approval exists),
`checks` (status checks are passing), and `mergeable` (the platform reports the
PR as mergeable). Waiving one names it; `--force` waives all three.

Prefer `--skip-gate` whenever a single gate does not apply to your workflow. A
workspace that ratifies by review *comments* rather than formal approvals, for
example, can never pass the `approval` gate — reaching for `--force` there
suppresses the check and mergeability gates too, every time, invisibly.

Whatever is waived is printed **at the moment of the merge**, alongside the
resolved target:

```
MERGING acme/widgets#412  fix/parser -> main  method=Merge  WAIVED=approval
  suppressed: widgets PR #412: no formal approval [approval]
```

`gr pr merge` takes no PR number — it merges whatever PR the current branch
owns — so that line is what tells you the command resolved to the PR you meant.

**Merge method.** With no `--method`, the method comes from `settings.merge_method`
in the manifest, defaulting to `merge` — a real merge commit with two parents.
The host is never asked to *choose* a method, only whether the chosen one is
permitted; if it is not, the merge is refused rather than silently performed with
a different strategy.

After a `merge`, the resulting commit is checked in the local repository and a
warning is printed if it does not have two parents. A hosting platform reports
*that* a merge happened, not *which strategy* produced the commit.

#### `gr repo add <url>`

Add a new repository to the workspace. Parses the URL, updates the manifest, and optionally clones the repo.

| Option | Description |
|--------|-------------|
| `--path <path>` | Local path (default: `./<repo-name>`) |
| `--name <name>` | Name in manifest (default: from URL) |
| `--branch <branch>` | Default branch (default: `main`) |
| `--no-clone` | Only update manifest, skip cloning |

If the workspace is on a feature branch, the new repo will be checked out to that branch automatically.

#### `gr forall -c "<command>"`

Run a command in each repository (like AOSP's `repo forall`).

| Option | Description |
|--------|-------------|
| `-c, --command` | Command to run (required) |
| `-r, --repo <repos...>` | Only run in specific repos |
| `--include-manifest` | Include manifest repo |
| `--continue-on-error` | Continue if command fails |

Environment variables available in command:
- `REPO_NAME` - Repository name
- `REPO_PATH` - Absolute path to repo
- `REPO_URL` - Repository URL

## Gripspace Format

The manifest file (`gripspace.yml`) inside your gripspace (`.gitgrip/`) defines the workspace:

```yaml
version: 1

# Inherit from shared gripspace repositories (optional)
gripspaces:
  - url: git@github.com:your-org/base-workspace.git
    rev: main  # Pin to branch/tag/commit (default: remote HEAD)

manifest:
  url: git@github.com:your-org/workspace.git
  # Generate files from gripspace + local parts
  composefile:
    - dest: CLAUDE.md
      parts:
        - gripspace: base-workspace
          src: CODI.md
        - src: LOCAL_DOCS.md

repos:
  repo-name:
    url: git@github.com:your-org/repo.git
    path: ./local-path
    default_branch: main

settings:
  pr_prefix: "[cross-repo]"
  merge_strategy: all-or-nothing
```

### Gripspace Includes

Compose workspaces from shared base configurations using `gripspaces:`. External gripspace repos are cloned into `.gitgrip/spaces/` and their manifests are merged into the local gripspace.

What gets merged: repos, scripts, env, hooks, linkfiles, and copyfiles. Local values always win on conflict. Resolution is recursive (max depth 5) with cycle detection.

```yaml
gripspaces:
  - url: git@github.com:org/platform-base.git     # Shared infra repos + hooks
  - url: git@github.com:org/frontend-tools.git     # Frontend tooling scripts
    rev: v2.0.0                                     # Pin to a specific version
```

### Merge Strategies

- **all-or-nothing** - Without `--force`, an unexpected merge error stops the remaining merges; with `--force` they continue. A PR the platform reports as behind its base (unless `--update` brings it up to date), blocked by branch protection, or not merged after a reported success, or whose merge method the host does not permit, is counted as failed and the rest continue. PRs already merged stay merged (no rollback)
- **independent** - Every failed merge is reported and the rest continue

## Multi-Platform Support

gitgrip supports multiple hosting platforms. The platform is auto-detected from the repository URL.

### Supported Platforms

| Platform | URL Patterns |
|----------|--------------|
| GitHub | `git@github.com:org/repo.git`, `https://github.com/org/repo.git` |
| GitLab | `git@gitlab.com:group/repo.git`, `https://gitlab.com/group/repo.git` |
| Azure DevOps | `git@ssh.dev.azure.com:v3/org/project/repo`, `https://dev.azure.com/org/project/_git/repo` |
| Bitbucket | `git@bitbucket.org:org/repo.git`, `https://bitbucket.org/org/repo.git` |

### Authentication

Each platform requires its own authentication:

**GitHub:**
```bash
export GITHUB_TOKEN=your-token
# or
gh auth login
```

**GitLab:**
```bash
export GITLAB_TOKEN=your-token
# or
glab auth login
```

**Azure DevOps:**
```bash
export AZURE_DEVOPS_TOKEN=your-pat
# or
az login
```

**Bitbucket:**
```bash
export BITBUCKET_TOKEN=your-app-password
```

### Mixed-Platform Workspaces

A single manifest can contain repos from different platforms:

```yaml
repos:
  frontend:
    url: git@github.com:org/frontend.git
    path: ./frontend

  backend:
    url: git@gitlab.com:org/backend.git
    path: ./backend

  infra:
    url: https://dev.azure.com/org/project/_git/infra
    path: ./infra
```

### Self-Hosted Instances

For GitHub Enterprise, GitLab self-hosted, or Azure DevOps Server, add a `platform` config:

```yaml
repos:
  internal:
    url: git@gitlab.company.com:team/repo.git
    path: ./internal
    platform:
      type: gitlab
      baseUrl: https://gitlab.company.com
```

## Griptrees (Multi-Branch Workspaces)

Work on multiple branches simultaneously without switching. Each griptree is an isolated worktree-based checkout that shares the same gripspace config (`.gitgrip/`) but has its own code directories.

<p align="center">
  <img src="assets/griptree-concept.svg" alt="Griptrees Concept" width="700">
</p>

```bash
# Create a griptree for a feature branch
gr tree add feat/new-feature

# Creates a sibling directory with all repos on that branch:
# ../feat-new-feature/
#   ├── frontend/
#   ├── backend/
#   └── shared/

# Work in the griptree
cd ../feat-new-feature
gr status

# List all griptrees
gr tree list

# Lock to prevent accidental removal
gr tree lock feat/new-feature

# Remove when done (branches are preserved)
gr tree remove feat/new-feature
```

<p align="center">
  <img src="assets/griptree-workflow.svg" alt="Griptree Workflow" width="700">
</p>

**Upstream Tracking:**

Each griptree records per-repo upstream defaults so repos can track different branches:

```bash
# tree add sets branch tracking to the upstream configured for each repo
gr tree add feat/new-feature

# Sync uses per-repo upstream when on the griptree base branch
# and repairs missing upstream tracking automatically
gr sync

# Rebase onto the upstream configured for each repo
gr rebase --upstream

# Return to the griptree base branch
gr checkout --base

# Optional all-in-one post-merge return flow
gr tree return --autostash --prune-current --prune-remote
```

**Benefits:**
- No branch switching required
- Shared git objects (fast creation, minimal disk usage)
- Independent working directories
- Per-repo upstream tracking (different repos can target different branches)

## Shorthand

Use `gr` as the primary command:

```bash
gr status
gr sync
gr branch feature/foo
```

The long form `gitgrip` also works.

## Shell Completions

Generate shell completions for tab completion:

```bash
# Bash
gr completions bash > ~/.local/share/bash-completion/completions/gr
# Or add to ~/.bashrc:
eval "$(gr completions bash)"

# Zsh
gr completions zsh > ~/.zfunc/_gr
# Or add to ~/.zshrc:
eval "$(gr completions zsh)"

# Fish
gr completions fish > ~/.config/fish/completions/gr.fish

# PowerShell
gr completions powershell >> $PROFILE
```

Supported shells: `bash`, `zsh`, `fish`, `elvish`, `powershell`

## Requirements

- Git
- Platform CLI (optional, for token auth fallback):
  - GitHub: `gh` CLI
  - GitLab: `glab` CLI
  - Azure DevOps: `az` CLI

## Documentation

Additional documentation is available in the `docs/` folder:

- **[MANIFEST.md](docs/MANIFEST.md)** - Complete manifest reference with examples
- **[SKILL.md](docs/SKILL.md)** - Exportable skill file for AI assistants
- **[TELEMETRY.md](docs/TELEMETRY.md)** - Telemetry, tracing, and benchmarks

View the manifest schema from the CLI, as YAML, as JSON, or as a Markdown table:

```bash
gr manifest schema
gr manifest schema --format json
gr manifest schema --format markdown
```

## AI Assistant Integration

gitgrip includes a skill file for AI coding assistants (Claude Code, Codex, etc.).

### Setup for Claude Code

Copy the skill file to your workspace:

```bash
mkdir -p .claude/skills/gitgrip
cp docs/SKILL.md .claude/skills/gitgrip/SKILL.md
```

Or copy from an existing gitgrip workspace.

That file covers `gr` (gr1) and needs a clone of this repository. Starting agents in tmux ([gr spawn](docs/gr-spawn.md)) and the MCP server below are gr1 only, so they need gr1 from Homebrew, crates.io, GitHub Releases or source (see Installation above). For `gr2`, the skill ships inside the package; print it with `gr2 help agent`:

```bash
mkdir -p .claude/skills/gr2-review && gr2 help agent > .claude/skills/gr2-review/SKILL.md
```

### What the Skill Provides

The skill file teaches AI assistants to:
- Use `gr` commands instead of raw `git` commands
- Follow multi-repo workflow patterns
- Create proper linked PRs across repos
- Manage branches and sync correctly

### MCP Server (Tool Calling)

gitgrip can run as a stdio MCP server that exposes agent operations as tools:

- `gitgrip_agent_context`
- `gitgrip_agent_build`
- `gitgrip_agent_test`
- `gitgrip_agent_verify`
- `gitgrip_agent_generate_context`

Add this to your MCP client config (for example `.mcp.json`):

```json
{
  "mcpServers": {
    "gitgrip": {
      "type": "stdio",
      "command": "gitgrip",
      "args": ["mcp", "server"]
    }
  }
}
```

## History

This project was originally written in TypeScript and published to npm as `gitgrip`. It was rewritten in Rust for better performance and additional features.

## Contributing

To send a change, read [CONTRIBUTING.md](CONTRIBUTING.md). It takes you from a fork to an open pull request.

## License

MIT
