#!/usr/bin/env bash
# Block identity markers in the surfaces below.
# Exit 0: clean. Exit 1: a marker was found. Exit 2: the search could not be done.
# A search that fails (no grep, a missing folder, an unreadable file) must never read as a clean one.
#
#   boundary-lint.sh [ROOT]       search the tree at ROOT (default: .)
#   boundary-lint.sh --self-test  plant each marker in a temporary tree and require it to be caught
#
# gr2/ is left out on purpose: these names are allowed for gr2's own files.
set -uo pipefail

SEARCH_PATHS=(src tests .github benches)
PATTERNS=('workspace\.toml' 'agent\.toml' 'repo\.toml' 'g2_')

lint() {
  local root=$1 pattern rc result=0
  for pattern in "${PATTERNS[@]}"; do
    (cd "$root" || exit 2; grep -rnI --exclude='*.md' --exclude='*.json' --exclude='CHANGELOG*' \
      -e "$pattern" "${SEARCH_PATHS[@]}")
    rc=$?
    case $rc in
      0) echo "Boundary lint violation: found forbidden marker pattern '$pattern'."
         result=1 ;;
      1) ;;
      *) echo "boundary lint: the search for '$pattern' failed (exit $rc)" >&2
         return 2 ;;
    esac
  done
  return $result
}

expect() {
  local want=$1 what=$2 got=0
  shift 2
  "$@" >/dev/null 2>&1 || got=$?
  if [[ $got -ne $want ]]; then
    echo "boundary lint self-test FAILED: $what: exit $got, wanted $want" >&2
    exit 2
  fi
}

self_test() {
  local tmp path marker
  tmp=$(mktemp -d) || exit 2
  # shellcheck disable=SC2064
  trap "rm -rf '$tmp'" EXIT
  for path in "${SEARCH_PATHS[@]}"; do mkdir -p "$tmp/$path"; done

  expect 0 "an empty tree is clean" lint "$tmp"
  for path in "${SEARCH_PATHS[@]}"; do
    for marker in workspace.toml agent.toml repo.toml g2_x; do
      echo "$marker" > "$tmp/$path/planted.rs"
      expect 1 "$marker planted in $path" lint "$tmp"
      rm "$tmp/$path/planted.rs"
    done
  done
  # shellcheck disable=SC2123  # taking the search program away is the point
  (PATH=/nonexistent; expect 2 "no search program" lint "$tmp") || exit 2
  rmdir "$tmp/benches"
  expect 2 "a search path is missing" lint "$tmp"
  expect 2 "the root is missing" lint "$tmp/nowhere"
  touch "$tmp/a-file"
  expect 2 "the root is a file" lint "$tmp/a-file"
  echo "boundary lint self-test passed."
}

if [[ "${1:-}" == "--self-test" ]]; then
  self_test
else
  lint "${1:-.}" && echo "Boundary lint passed."
fi
