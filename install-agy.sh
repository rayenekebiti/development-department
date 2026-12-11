#!/usr/bin/env bash
# Installs the development-department plugin for Antigravity (agy) at user scope
# (~/.gemini/config/plugins/development-department/).
#
#   ./install-agy.sh
#
# Safe to re-run. Replaces existing plugin files cleanly and validates the bundle.
set -euo pipefail

HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
PLUGIN_SRC="$HERE/agy-plugin"
PLUGIN_DEST="$HOME/.gemini/config/plugins/development-department"
LOCKED_DIR="$HOME/.config/development-department/locked-tests"

command -v python3 >/dev/null || { echo "python3 is required." >&2; exit 1; }

echo "1/4 Installing agy-plugin -> $PLUGIN_DEST"
rm -rf "$PLUGIN_DEST"
mkdir -p "$PLUGIN_DEST"
cp -R "$PLUGIN_SRC"/. "$PLUGIN_DEST"/

echo "2/4 Bundling shared verification and Astryx helpers"
cp "$HERE/hooks/verification.py" "$PLUGIN_DEST/hooks/verification.py"
cp "$HERE/hooks/live_key_guard.py" "$PLUGIN_DEST/hooks/live_key_guard.py"
cp "$HERE/hooks/format_if_configured.py" "$PLUGIN_DEST/hooks/format_if_configured.py"
cp "$HERE/hooks/team_loop.py" "$PLUGIN_DEST/hooks/team_loop.py"
cp "$HERE/hooks/readonly_guard.py" "$PLUGIN_DEST/hooks/readonly_guard.py"
cp "$HERE/hooks/evidence_gate.py" "$PLUGIN_DEST/hooks/evidence_gate.py"
cp "$HERE/hooks/test_integrity.py" "$PLUGIN_DEST/hooks/test_integrity.py"
cp "$HERE/hooks/langfuse_trace.py" "$PLUGIN_DEST/hooks/langfuse_trace.py"
mkdir -p "$PLUGIN_DEST/tools"
cp "$HERE/tools/"*.py "$PLUGIN_DEST/tools/"
chmod +x "$PLUGIN_DEST"/hooks/*.py "$PLUGIN_DEST"/tools/*.py

echo "3/4 Preparing locked-tests directory -> $LOCKED_DIR"
mkdir -p "$LOCKED_DIR"
chmod 700 "$LOCKED_DIR"

echo "4/4 Validating plugin"
if command -v agy >/dev/null; then
  agy plugin validate "$PLUGIN_DEST" --strict
else
  echo "    agy CLI not on PATH; skipped agy plugin validate"
fi

echo
echo "Done. Launch with:  agy --agent team-lead"
echo "To register locked acceptance tests for a repo:"
echo "  python3 \"$PLUGIN_DEST/hooks/locked_tests.py\" init --project /path/to/repo --tests-dir /path/to/locked-tests --cmd \"pytest .locked-tests\""
