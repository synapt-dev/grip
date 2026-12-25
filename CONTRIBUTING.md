# Contributing to grip

Thank you for helping. This page takes you from a fork to an open pull request.

Two tools live in this repository:

- **gr2**, the Python tool, in `gr2/`.
- **gr** (also called gr1), the Rust tool, in `src/`.

Found a security problem? Please do not open an issue. Follow [SECURITY.md](SECURITY.md).

## 1. Fork, then clone your fork

You cannot push to this repository, so you work in your own copy. Press **Fork** on GitHub, then:

```bash
git clone https://github.com/YOUR-USERNAME/grip.git
cd grip
git remote add upstream https://github.com/synapt-dev/grip.git
git fetch upstream
```

## 2. Branch from `dev`

```bash
git switch -c fix/short-name upstream/dev
```

`dev` is where changes are collected. `main` holds what has been released, and it only receives changes from `dev`. Starting from `upstream/dev` works even if your fork copied only `main`.

## 3. Make the change

Add a test for what you change. If a user would notice the change, add a line to `CHANGELOG.md` under **Unreleased**, and begin it with `gr2` in backquotes if it is about gr2.

Then commit it:

```bash
git add -A
git commit -m "Say what the change does"
```

## 4. Run the checks before you send

Run the part that matches what you changed. CI runs both parts on every pull request.

### If you changed gr2 (Python)

You need Python 3.11 or newer. On Debian or Ubuntu, install the venv module first:

```bash
sudo apt install python3-venv
```

Then, from the repository root:

```bash
python3 -m venv ~/grip-venv && source ~/grip-venv/bin/activate
pip install -e "gr2[dev]"
cd gr2
pytest
```

The venv matters: on Debian and Ubuntu, `pip install` outside a venv stops with `externally-managed-environment`.

The whole suite is long: in one piece it took CI 38 to 55 minutes. While you work, run only the test files near your change, from `gr2/`:

```bash
pytest tests/test_ci_shards.py
```

CI splits the suite into six parts. To run one of them, from `gr2/`:

```bash
GR2_TEST_SHARD=1/6 pytest
```

`ruff check .`, also from `gr2/`, shows style findings. CI prints them but does not fail on them, and there are many old ones, so look only at the lines you touched.

### If you changed gr (Rust)

Install Rust with [rustup](https://rustup.rs). The version is pinned in `rust-toolchain.toml`, and rustup picks it up by itself. From the repository root:

```bash
cargo fmt --all --check
./scripts/ci-clippy.sh
cargo test --workspace --all-features --no-fail-fast
```

Use the script and not plain `cargo clippy`: it runs the same command as CI, and it treats warnings as errors. It stops if your clippy does not belong to the pinned Rust version, and it says what to fix. Keep `--workspace`: without it, cargo tests only the root package.

If `cargo fmt --all --check` complains, run `cargo fmt --all` and commit the result.

### What you can leave to CI

CI also tests the Rust code on macOS and Windows, makes a release build, builds the benchmarks and runs a test that needs tmux. You do not have to repeat these.

One check can surprise you: **Boundary Lint** fails if `workspace.toml`, `agent.toml`, `repo.toml` or `g2_` appears in a file under `src`, `tests`, `.github` or `benches`. Markdown and JSON files are not searched. If your change needs one of these words, say so in the pull request.

## 5. Open the pull request against `dev`

```bash
git push -u origin fix/short-name
```

Open the pull request on GitHub.

> **Check the base branch.** GitHub suggests `main`. Change **base** to `dev` before you press **Create pull request**. If it is already open against `main`, press **Edit** beside the title and change the base there.

The form asks for a summary, the issue it closes if there is one, and how you tested it. Say which checks you ran and which you did not.

## 6. What happens next

- **Each pull request waits for a maintainer before its checks start.** This is expected and does not mean that anything is wrong with your change. After you push new commits, the checks can wait for a maintainer again.
- **One result sums up the rest.** It is named **CI**, and it passes only when every job it waits for has passed.
- **A maintainer reviews and merges.** You do not merge it yourself. If you are asked for changes, push them to the same branch and the pull request updates.
- **It reaches users with the next release**, when `dev` is brought into `main`.

If `dev` has moved on and your branch conflicts:

```bash
git fetch upstream
git rebase upstream/dev
git push --force-with-lease
```

Do this only on your own branch.

## Questions

Open an issue. Everyone taking part follows the [Code of Conduct](CODE_OF_CONDUCT.md).
