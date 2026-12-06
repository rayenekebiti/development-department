#!/usr/bin/env bash
# Run Claude Code on a fresh clone of the selected checkout, behind an egress allowlist; fetch its branches back.
set -euo pipefail

HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
PROJECT_DIR="$(pwd -P)"
BUILD=1
CLEANUP=0

while [ "$#" -gt 0 ]; do
  case "$1" in
    --project)
      [ "$#" -ge 2 ] || { echo "--project needs a directory" >&2; exit 2; }
      PROJECT_DIR="$(cd "$2" && pwd -P)"
      shift 2
      ;;
    --no-build) BUILD=0; shift ;;
    --cleanup) CLEANUP=1; shift ;;
    --) shift; break ;;
    -h|--help) sed -n '1,2p' "$0"; exit 0 ;;
    *) break ;;
  esac
done

command -v docker >/dev/null || { echo "Docker is required." >&2; exit 1; }
docker compose version >/dev/null 2>&1 || { echo "The Docker Compose plugin is required." >&2; exit 1; }
REPO_ROOT="$(git -C "$PROJECT_DIR" rev-parse --show-toplevel 2>/dev/null)" || {
  echo "Use a standalone git checkout; do not mount your home directory." >&2
  exit 1
}
REPO_ROOT="$(cd "$REPO_ROOT" && pwd -P)"
if [ "$REPO_ROOT" != "$PROJECT_DIR" ]; then
  echo "Select the repository root, not a subdirectory: $REPO_ROOT" >&2
  exit 2
fi
HOME_DIR="$(cd "$HOME" && pwd -P)"
case "$PROJECT_DIR" in
  /|"$HOME_DIR"|"$HOME_DIR"/.ssh|"$HOME_DIR"/.aws|"$HOME_DIR"/.claude)
    echo "Refusing to use a home or credential directory as the project: $PROJECT_DIR" >&2
    exit 2
    ;;
esac

export PROJECT_DIR HOST_UID="$(id -u)" HOST_GID="$(id -g)"
PROJECT_SLUG="$(basename "$PROJECT_DIR" | tr -cd 'A-Za-z0-9_.-' | tr 'A-Z' 'a-z' | cut -c1-40)"
PROJECT_HASH="$(printf '%s' "$PROJECT_DIR" | cksum | awk '{print $1}')"
export COMPOSE_PROJECT_NAME="development-department-${PROJECT_SLUG:-project}-${PROJECT_HASH}-${HOST_UID}-${HOST_GID}"
# The image embeds numeric ownership and a CLI version. Never share its tag across concurrent projects.
export AGENT_IMAGE="development-department-agent:${COMPOSE_PROJECT_NAME}"
COMPOSE=(docker compose --project-directory "$HERE" -f "$HERE/docker-compose.yml")

# One Compose project owns the proxy, networks and login volume. Never let one launcher tear down
# another active session for the same checkout (including during --cleanup).
LOCK_ROOT="${XDG_CACHE_HOME:-$HOME/.cache}/development-department/locks"
mkdir -p "$LOCK_ROOT"
chmod 0700 "$LOCK_ROOT"
LOCK_DIR="$LOCK_ROOT/$COMPOSE_PROJECT_NAME.lock"
if ! mkdir "$LOCK_DIR" 2>/dev/null; then
  echo "Another launcher is using this checkout (or left a stale lock): $LOCK_DIR" >&2
  echo "Wait for it to exit; remove the lock directory only if no launcher is active." >&2
  exit 2
fi
# The container never sees this checkout. It works in a fresh clone, so nothing it writes there (git
# hooks, config, filters) can run on the host through this checkout's .git. Inside the container the
# entrypoint saves uncommitted work as the branch session-uncommitted. Afterwards every branch comes
# back with a fetch, which runs none of the clone's hooks or config (fsck checks every incoming object),
# and the clone is deleted, so no untrusted repository is left for a git-aware shell prompt to enter.
CLONES_ROOT="${XDG_CACHE_HOME:-$HOME/.cache}/development-department/clones/$COMPOSE_PROJECT_NAME"
WORK_DIR="$CLONES_ROOT/$(date +%Y%m%d-%H%M%S)-$$"
export WORK_DIR
EMPTY_TREE=4b825dc642cb6eb9a060e54bf8d69288fbee4904
BASE="$(git -C "$PROJECT_DIR" rev-parse -q --verify 'HEAD^{commit}' 2>/dev/null || echo "$EMPTY_TREE")"
# Branch names, paths and commit subjects come from the session: print only printable ASCII.
printable() { LC_ALL=C tr -cd '\011\012\040-\176'; }

# Files that can run on checkout, on cd, or on commit: anything under a dot-named file or folder
# (.gitattributes filters, .gitmodules, .husky/, .githooks/, .envrc, .vscode/, hook-manager rc files),
# hook-manager configs without a dot (package.json, lefthook*, lint-staged.config.*), the checkout's
# in-tree hooks directory (as configured and as resolved) together with every folder above it, and any
# symlink or submodule. Matching is case-insensitive. This is a review aid, not a boundary: the
# operator is told to inspect every branch with git diff before checking it out.
lower() { printf '%s' "$1" | tr 'A-Z' 'a-z'; }
HOOKS_REL=()
add_hooks_rel() {
  case "$1" in
    "$PROJECT_DIR"/.git|"$PROJECT_DIR"/.git/*) ;;
    "$PROJECT_DIR"/*) HOOKS_REL+=("$(lower "${1#"$PROJECT_DIR"/}")") ;;
  esac
}
lexical_abs() {  # Absolute path with "." and ".." applied, following no symlinks.
  local in="$1" out="" part parts
  case "$in" in /*) ;; *) in="$PROJECT_DIR/$in" ;; esac
  IFS=/ read -r -a parts <<<"$in"
  for part in ${parts[@]+"${parts[@]}"}; do
    case "$part" in ''|.) ;; ..) out="${out%/*}" ;; *) out="$out/$part" ;; esac
  done
  printf '%s\n' "${out:-/}"
}
# Plain --git-path gives the configured path (~ expanded, relative to the root); with
# --path-format=absolute git also resolves symlinks. A branch can redirect either one.
if hooks_cfg="$(git -C "$PROJECT_DIR" rev-parse --git-path hooks 2>/dev/null)"; then
  add_hooks_rel "$(lexical_abs "$hooks_cfg")"
fi
if hooks_abs="$(git -C "$PROJECT_DIR" rev-parse --path-format=absolute --git-path hooks 2>/dev/null)"; then
  add_hooks_rel "$(lexical_abs "$hooks_abs")"
fi
risky_path() {
  local p h
  p="$(lower "$1")"
  case "/$p" in */.*) return 0 ;; esac
  case "${p##*/}" in package.json|lefthook*|lint-staged.config.*) return 0 ;; esac
  for h in ${HOOKS_REL[@]+"${HOOKS_REL[@]}"}; do
    # The hooks folder, any folder above it (a symlink there redirects it), or anything inside it.
    case "$h/" in "$p"/*) return 0 ;; esac
    case "$p" in "$h"/*) return 0 ;; esac
  done
  return 1
}
flag_risky_branches() {  # $1: refs before the fetch, $2: refs after
  local obj ref meta path risky
  printf '%s\n' "$2" | while read -r obj ref; do
    [ -n "$ref" ] || continue
    # Branches this session did not change were already reported by an earlier run.
    if printf '%s\n' "$1" | grep -qxF "$obj $ref"; then continue; fi
    # --raw -z prints ":oldmode newmode oldsha newsha status" NUL path NUL for every changed path.
    risky="$(git -C "$PROJECT_DIR" diff --raw -z --no-renames --no-ext-diff --no-textconv "$BASE" "$ref" -- |
      while IFS= read -r -d '' meta && IFS= read -r -d '' path; do
        case "$meta" in
          :120000\ *|:??????\ 120000\ *) printf '    %s (symlink)\n' "$path" ;;
          :160000\ *|:??????\ 160000\ *) printf '    %s (submodule)\n' "$path" ;;
          *) if risky_path "$path"; then printf '    %s\n' "$path"; fi ;;
        esac
      done)"
    if [ -n "$risky" ]; then
      printf 'WARNING: %s changes dotfiles, hook-manager config, hook files or symlinks, which can run on checkout, cd or commit:\n' \
        "${ref#refs/remotes/}"
      printf '%s\n' "$risky"
      printf '  Review them with: git diff %s %s -- <path>   (do not check the branch out first)\n' \
        "$(git -C "$PROJECT_DIR" rev-parse --short "$BASE")" "${ref#refs/remotes/}"
    fi
  done | printable
}

remove_clone() {  # The session may leave read-only folders; never claim a removal that did not happen.
  chmod -R u+w "$WORK_DIR" 2>/dev/null || true
  rm -rf "$WORK_DIR" 2>/dev/null || true
  if [ -e "$WORK_DIR" ] || [ -L "$WORK_DIR" ]; then
    echo "WARNING: could not delete $WORK_DIR. Do not cd into it or run git there; delete it yourself." >&2
    return 1
  fi
}

archive_clone() {  # Keep a failed session's clone only as an archive nobody can cd into.
  if tar -C "$CLONES_ROOT" -cf "$WORK_DIR.tar" "$(basename "$WORK_DIR")" && remove_clone; then
    echo "The session's clone was archived to $WORK_DIR.tar. It holds untrusted git metadata:" >&2
    echo "list it with tar -tf, extract it only into a throwaway location, and never run git there." >&2
  else
    echo "WARNING: could not archive $WORK_DIR. Delete it; do not cd into it or run git there." >&2
  fi
}

fetch_back() {
  local before after
  [ -e "$WORK_DIR" ] || return 0
  before="$(git -C "$PROJECT_DIR" for-each-ref --format='%(objectname) %(refname)' refs/remotes/sandbox/)"
  if ! git -C "$PROJECT_DIR" -c fetch.fsckObjects=true -c protocol.file.allow=always \
      fetch --quiet --no-tags --no-write-fetch-head "file://$WORK_DIR" '+refs/heads/*:refs/remotes/sandbox/*'; then
    echo "Fetching the session's branches failed." >&2
    archive_clone
    return 1
  fi
  local removed=1
  remove_clone || removed=0
  after="$(git -C "$PROJECT_DIR" for-each-ref --format='%(objectname) %(refname)' refs/remotes/sandbox/)"
  {
    echo "Session branches are now in this checkout as sandbox/* (uncommitted work: sandbox/session-uncommitted)."
    git -C "$PROJECT_DIR" for-each-ref --format='  %(refname:short) %(objectname:short) %(subject)' \
      refs/remotes/sandbox/ | printable
    echo "Review every branch with git log -p / git diff before checking it out or merging it."
    if [ "$removed" = 1 ]; then echo "The session clone was deleted."; fi
    flag_risky_branches "$before" "$after"
  } >&2
  [ "$removed" = 1 ]
}

cleanup() {
  status=$?
  if ! fetch_back; then status=1; fi
  if [ "$CLEANUP" = 1 ]; then
    if ! "${COMPOSE[@]}" down --volumes --remove-orphans; then status=1; fi
    if [ "$status" = 0 ]; then rm -rf "$CLONES_ROOT"; fi
  else
    # Stop the egress proxy and remove networks; retain only this project's dedicated home volume.
    if ! "${COMPOSE[@]}" down --remove-orphans; then status=1; fi
  fi
  rmdir "$LOCK_DIR" 2>/dev/null || true
  exit "$status"
}
trap cleanup EXIT

if [ -n "$(git -C "$PROJECT_DIR" status --porcelain 2>/dev/null)" ]; then
  echo "Note: uncommitted and untracked files are not copied; the session starts from HEAD." >&2
fi
mkdir -p "$CLONES_ROOT"
chmod 0700 "$CLONES_ROOT"
git clone --quiet --no-local --no-hardlinks "$PROJECT_DIR" "$WORK_DIR"
# The clone's "origin" is this checkout, which the container cannot reach. Name it "host" (its
# branches as of now) and point "origin" at the real upstream, if there is one.
git -C "$WORK_DIR" remote rename origin host
if upstream="$(git -C "$PROJECT_DIR" remote get-url origin 2>/dev/null)"; then
  git -C "$WORK_DIR" remote add origin "$upstream"
fi

if [ "$BUILD" = 1 ]; then
  "${COMPOSE[@]}" build agent
fi
if [ "$#" = 0 ]; then
  set -- --agent team-lead
fi
"${COMPOSE[@]}" run --rm agent "$@"
