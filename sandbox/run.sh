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
    --cleanup) CLEANUP=1; BUILD=0; shift ;;
    --) shift; break ;;
    -h|--help) sed -n '1,2p' "$0"; exit 0 ;;
    *) break ;;
  esac
done

command -v docker >/dev/null || { echo "Docker is required." >&2; exit 1; }
docker compose version >/dev/null 2>&1 || { echo "The Docker Compose plugin is required." >&2; exit 1; }
git -C "$PROJECT_DIR" rev-parse --show-toplevel >/dev/null 2>&1 || {
  echo "Use a standalone git checkout; do not mount your home directory." >&2
  exit 1
}
if [ -f "$PROJECT_DIR/.git" ]; then
  echo "A linked worktree points to git metadata outside its mount. Use a separate full clone." >&2
  exit 2
fi
case "$PROJECT_DIR" in
  /|"$HOME"|"$HOME"/.ssh|"$HOME"/.aws|"$HOME"/.claude)
    echo "Refusing to mount a home or credential directory: $PROJECT_DIR" >&2
    exit 2
    ;;
esac

export PROJECT_DIR HOST_UID="$(id -u)" HOST_GID="$(id -g)"
PROJECT_SLUG="$(basename "$PROJECT_DIR" | tr -cd 'A-Za-z0-9_.-' | tr 'A-Z' 'a-z')"
PROJECT_HASH="$(printf '%s' "$PROJECT_DIR" | cksum | awk '{print $1}')"
export COMPOSE_PROJECT_NAME="development-department-${PROJECT_SLUG:-project}-${PROJECT_HASH}"
COMPOSE=(docker compose --project-directory "$HERE" -f "$HERE/docker-compose.yml")

if [ "$CLEANUP" = 1 ]; then
  exec "${COMPOSE[@]}" down --volumes --remove-orphans
fi
cleanup() {
  "${COMPOSE[@]}" down --remove-orphans >/dev/null 2>&1 || true
}
trap cleanup EXIT
if [ "$BUILD" = 1 ]; then
  "${COMPOSE[@]}" build agent
fi
if [ "$#" = 0 ]; then
  set -- --agent team-lead
fi
"${COMPOSE[@]}" run --rm agent "$@"
