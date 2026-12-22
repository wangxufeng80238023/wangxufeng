#!/bin/zsh
set -euo pipefail

LABEL="com.echoear.workhub"
PLIST_DIR="${HOME}/Library/LaunchAgents"
PLIST_PATH="${PLIST_DIR}/${LABEL}.plist"
HUB_DIR="/Users/wangxufeng/.gemini/antigravity/scratch/esp32-echoear-work/mac_hub"
LOG_PATH="${HUB_DIR}/hub.log"
UID_NUM="$(id -u)"

mkdir -p "${PLIST_DIR}"

# Compile native Apple Speech CLI if missing
if [[ ! -x "${HUB_DIR}/apple_asr" ]] && command -v clang >/dev/null 2>&1; then
  (cd "${HUB_DIR}" && clang -O2 -fobjc-arc apple_asr.m -framework Speech -framework Foundation -o apple_asr) || true
fi

# Unload existing agent if already installed
launchctl bootout "gui/${UID_NUM}/${LABEL}" 2>/dev/null || true

# Stop any foreground start_hub.sh uvicorn occupying port 8765
pkill -f "uvicorn server:app.*8765" 2>/dev/null || true
sleep 1

cat > "${PLIST_PATH}" <<EOF
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
  <key>Label</key>
  <string>${LABEL}</string>

  <key>WorkingDirectory</key>
  <string>${HUB_DIR}</string>

  <key>ProgramArguments</key>
  <array>
    <string>/opt/anaconda3/bin/python3</string>
    <string>-m</string>
    <string>uvicorn</string>
    <string>server:app</string>
    <string>--host</string>
    <string>0.0.0.0</string>
    <string>--port</string>
    <string>8765</string>
    <string>--log-level</string>
    <string>info</string>
  </array>

  <key>EnvironmentVariables</key>
  <dict>
    <key>PYTHONUNBUFFERED</key>
    <string>1</string>
    <key>PATH</key>
    <string>/opt/homebrew/bin:/opt/anaconda3/bin:/usr/local/bin:/usr/bin:/bin:/usr/sbin:/sbin</string>
  </dict>

  <key>RunAtLoad</key>
  <true/>

  <key>KeepAlive</key>
  <true/>

  <key>ThrottleInterval</key>
  <integer>5</integer>

  <key>StandardOutPath</key>
  <string>${LOG_PATH}</string>

  <key>StandardErrorPath</key>
  <string>${LOG_PATH}</string>
</dict>
</plist>
EOF

launchctl bootstrap "gui/${UID_NUM}" "${PLIST_PATH}"
launchctl kickstart -k "gui/${UID_NUM}/${LABEL}"

sleep 2
echo "LaunchAgent installed: ${PLIST_PATH}"
curl -s http://127.0.0.1:8765/api/status | /opt/anaconda3/bin/python3 -c 'import sys, json; d = json.load(sys.stdin); print("HUB_BACKGROUND_OK contacts=", len(d.get("all_contacts", [])), "lan=", d.get("lan_ip"), "device_online=", d.get("device", {}).get("online"))'
