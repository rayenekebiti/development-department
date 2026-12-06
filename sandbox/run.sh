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
# Covered: .git itself, hooks (content, executable bit, symlink targets and the content they point
# at), config with its includes, a core.hooksPath directory (even inside the checkout), and the
# same files for submodules under .git/modules.
git_entry() {
  local mode=-
  if [ -x "$1" ]; then mode=x; fi
  if [ -L "$1" ]; then
    printf 'link %s -> %s %s %s\n' "$1" "$(readlink "$1")" "$mode" \
      "$(if [ -f "$1" ]; then cksum < "$1"; else echo none; fi)"
  elif [ -f "$1" ]; then printf 'file %s %s %s\n' "$1" "$mode" "$(cksum < "$1")"
  elif [ -d "$1" ]; then printf 'dir %s\n' "$1"
  elif [ -e "$1" ]; then printf 'other %s\n' "$1"
  fi
}
git_tree() {
  local p
  git_entry "$1"
  if [ -d "$1" ] && [ ! -L "$1" ]; then
    find "$1" -mindepth 1 -print 2>/dev/null | while IFS= read -r p; do git_entry "$p"; done
  fi
}
bounded() {  # A planted FIFO in an include must not hang the launcher.
  if command -v timeout >/dev/null 2>&1; then timeout 10 "$@"; else "$@"; fi
}
git_config_surface() {  # $1: a git config file
  local hooks_path
  git_entry "$1"
  [ -f "$1" ] || return 0
  # Reading with --file runs no hooks or fsmonitor; --includes folds in included files.
  printf 'effective %s %s\n' "$1" "$(bounded git config --file "$1" --includes --list 2>&1 | cksum)"
  hooks_path="$(bounded git config --file "$1" --get core.hooksPath 2>/dev/null || true)"
  if [ -n "$hooks_path" ]; then
    case "$hooks_path" in
      "~"/*) hooks_path="$HOME/${hooks_path#\~/}" ;;
      /*) ;;
      *) hooks_path="$PROJECT_DIR/$hooks_path" ;;
    esac
    git_tree "$hooks_path"
  fi
}
git_exec_surface() {
  local g="$PROJECT_DIR/.git" p
  {
    git_entry "$g"
    git_tree "$g/hooks"
    git_config_surface "$g/config"
    for p in "$g/config.worktree" "$g/commondir" "$g/info/attributes" "$g"/worktrees/*/config.worktree; do
      git_entry "$p"
    done
    if [ -d "$g/modules" ] && [ ! -L "$g/modules" ]; then
      find "$g/modules" \( -name config -o -name config.worktree -o -name commondir \) -type f -print 2>/dev/null |
        while IFS= read -r p; do git_config_surface "$p"; done
      find "$g/modules" -type d -name hooks -print 2>/dev/null | while IFS= read -r p; do git_tree "$p"; done
    else
      git_entry "$g/modules"
    fi
  } | LC_ALL=C sort
}
# Paths, link targets and config values are written by the session: keep only printable ASCII,
# tab and newline, so nothing can rewrite the terminal or hide the warning.
printable() { LC_ALL=C tr -cd '\011\012\040-\176'; }
git_surface_check() {
  [ -f "$LOCK_DIR/git-surface" ] || return 0
  local changed=0
  if ! git_exec_surface | cmp -s - "$LOCK_DIR/git-surface"; then
    changed=1
    {
      echo "WARNING: the session changed git hooks or git config in $PROJECT_DIR/.git."
      echo "These run on your machine at the next git command. Review before using git there:"
      { git_exec_surface | diff "$LOCK_DIR/git-surface" - || true; } | printable
      if [ -f "$PROJECT_DIR/.git/config" ] && [ ! -L "$PROJECT_DIR/.git/config" ]; then
        { diff "$LOCK_DIR/config.before" "$PROJECT_DIR/.git/config" || true; } | printable
      fi
      echo "WARNING: git hooks or config changed (see above). Inspect $PROJECT_DIR/.git before running git there."
    } >&2
  fi
  rm -f "$LOCK_DIR/git-surface" "$LOCK_DIR/config.before"
  return "$changed"
}

cleanup() {
  status=$?
  # Exit 3 so scripts notice; the warning itself is printed above.
  if ! git_surface_check && [ "$status" = 0 ]; then status=3; fi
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
cp "$PROJECT_DIR/.git/config" "$LOCK_DIR/config.before" 2>/dev/null || : > "$LOCK_DIR/config.before"

if [ "$BUILD" = 1 ]; then
  "${COMPOSE[@]}" build agent
fi
if [ "$#" = 0 ]; then
  set -- --agent team-lead
fi
"${COMPOSE[@]}" run --rm agent "$@"
