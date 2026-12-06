#!/bin/sh
# Runs inside the container after the session. Records uncommitted and untracked work as the branch
# `session-uncommitted` (parent: HEAD) without touching HEAD, the index or any file, so it comes back
# to the host with the other branches and the clone can then be deleted.
set -eu

repo="${1:-/work}"
cd "$repo"
[ -d .git ] || exit 0

tmp="$(mktemp -d)"
trap 'rm -rf "$tmp"' EXIT
export GIT_INDEX_FILE="$tmp/index"
# The session's own hooks must not be able to block or alter the snapshot.
g() { git -c core.hooksPath=/dev/null -c core.fsmonitor=false "$@"; }

EMPTY_TREE=4b825dc642cb6eb9a060e54bf8d69288fbee4904
if parent="$(g rev-parse -q --verify 'HEAD^{commit}' 2>/dev/null)"; then
  g read-tree HEAD
  base_tree="$(g rev-parse 'HEAD^{tree}')"
else
  parent=""
  base_tree="$EMPTY_TREE"
fi
g add -A
tree="$(g write-tree)"
[ "$tree" != "$base_tree" ] || exit 0

commit="$(g -c user.name=sandbox -c user.email=sandbox@localhost \
  commit-tree "$tree" ${parent:+-p "$parent"} -m "Uncommitted work at the end of the sandbox session")"
g update-ref refs/heads/session-uncommitted "$commit"
echo "Saved uncommitted work as branch session-uncommitted." >&2
