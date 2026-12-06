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
# hooks, config, filters) can run on the host through this checkout's .git. Committed work comes back
# with a fetch, which runs none of the clone's hooks or config (fsck checks every incoming object).
CLONES_ROOT="${XDG_CACHE_HOME:-$HOME/.cache}/development-department/clones/$COMPOSE_PROJECT_NAME"
WORK_DIR="$CLONES_ROOT/$(date +%Y%m%d-%H%M%S)-$$"
export WORK_DIR
# Branch names and commit subjects come from the session: print only printable ASCII.
printable() { LC_ALL=C tr -cd '\011\012\040-\176'; }

fetch_back() {
  [ -d "$WORK_DIR/.git" ] || return 0
  if ! git -C "$PROJECT_DIR" -c fetch.fsckObjects=true -c protocol.file.allow=always \
      fetch --quiet --no-tags --no-write-fetch-head "file://$WORK_DIR" '+refs/heads/*:refs/remotes/sandbox/*'; then
    echo "Fetching the session's branches failed; its clone is kept at $WORK_DIR" >&2
    return 1
  fi
  {
    echo "Session branches are now in this checkout as sandbox/* (review, then merge what you want):"
    git -C "$PROJECT_DIR" for-each-ref --format='  %(refname:short) %(objectname:short) %(subject)' \
      refs/remotes/sandbox/ | printable
    if [ "$CLEANUP" = 1 ]; then
      echo "Removed this project's session clones (--cleanup)."
    else
      echo "The session's clone, with any uncommitted files, is at $WORK_DIR"
      echo "Read files there with normal tools; do not run git inside it (its hooks and config are untrusted)."
    fi
  } >&2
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
