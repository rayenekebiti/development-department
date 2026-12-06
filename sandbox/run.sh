#!/usr/bin/env bash
# Build and run Claude Code with only the selected checkout mounted, behind an egress allowlist.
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
if [ -f "$PROJECT_DIR/.git" ]; then
  echo "A linked worktree points to git metadata outside its mount. Use a separate full clone." >&2
  exit 2
fi
HOME_DIR="$(cd "$HOME" && pwd -P)"
case "$PROJECT_DIR" in
  /|"$HOME_DIR"|"$HOME_DIR"/.ssh|"$HOME_DIR"/.aws|"$HOME_DIR"/.claude)
    echo "Refusing to mount a home or credential directory: $PROJECT_DIR" >&2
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
# The checkout's .git is mounted read-write so agents can commit. Git hooks and config written there
# would run on the host at the next git command, so fingerprint them and warn about any change.
git_exec_surface() {
  {
    find "$PROJECT_DIR/.git/hooks" -type f -exec cksum {} + 2>/dev/null || true
    for c in "$PROJECT_DIR/.git/config" "$PROJECT_DIR/.git/config.worktree" "$PROJECT_DIR"/.git/worktrees/*/config.worktree; do
      if [ -f "$c" ]; then cksum "$c"; fi
    done
  } | LC_ALL=C sort
}
git_surface_check() {
  [ -f "$LOCK_DIR/git-surface" ] || return 0
  if ! git_exec_surface | cmp -s - "$LOCK_DIR/git-surface"; then
    {
      echo "WARNING: the session changed git hooks or git config in $PROJECT_DIR/.git."
      echo "These run on your machine at the next git command. Review before using git there:"
      git_exec_surface | diff "$LOCK_DIR/git-surface" - || true
      diff "$LOCK_DIR/config.before" "$PROJECT_DIR/.git/config" || true
    } >&2
  fi
  rm -f "$LOCK_DIR/git-surface" "$LOCK_DIR/config.before"
}

cleanup() {
  status=$?
  git_surface_check
  if [ "$CLEANUP" = 1 ]; then
    if ! "${COMPOSE[@]}" down --volumes --remove-orphans; then status=1; fi
  else
    # Stop the egress proxy and remove networks; retain only this project's dedicated home volume.
    if ! "${COMPOSE[@]}" down --remove-orphans; then status=1; fi
  fi
  rmdir "$LOCK_DIR" 2>/dev/null || true
  exit "$status"
}
trap cleanup EXIT
git_exec_surface > "$LOCK_DIR/git-surface"
cp "$PROJECT_DIR/.git/config" "$LOCK_DIR/config.before"

if [ "$BUILD" = 1 ]; then
  "${COMPOSE[@]}" build agent
fi
if [ "$#" = 0 ]; then
  set -- --agent team-lead
fi
"${COMPOSE[@]}" run --rm agent "$@"
