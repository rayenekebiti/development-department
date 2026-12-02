#!/bin/sh
set -eu

# Install into a dedicated container volume, never the operator's real ~/.claude.
/opt/development-department/install.sh --no-plugins >/dev/null
exec claude --settings /etc/development-department/settings.json "$@"
