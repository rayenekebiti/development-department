#!/bin/sh
set -eu

# Install into a dedicated container volume, never the operator's real ~/.claude.
/opt/development-department/install.sh --no-plugins >/dev/null
# Keep running after Ctrl-C/TERM reach Claude, so uncommitted work is still saved as a branch.
trap : INT TERM
status=0
claude --settings /etc/development-department/settings.json "$@" || status=$?
/usr/local/bin/development-department-snapshot /work || echo "Could not save uncommitted work." >&2
exit "$status"
