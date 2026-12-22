#!/bin/zsh
set -euo pipefail

LABEL="com.echoear.workhub"
PLIST_PATH="${HOME}/Library/LaunchAgents/${LABEL}.plist"
UID_NUM="$(id -u)"

launchctl bootout "gui/${UID_NUM}/${LABEL}" 2>/dev/null || true
rm -f "${PLIST_PATH}"
echo "EchoEar background service removed (${PLIST_PATH})."
