#!/bin/zsh
set -euo pipefail
export PYTHONUNBUFFERED=1
cd "$(dirname "$0")/mac_hub"

if [[ ! -x "./apple_asr" ]] && command -v clang >/dev/null 2>&1; then
  echo "Compiling native macOS Apple Speech CLI (apple_asr)..."
  clang -O2 -fobjc-arc apple_asr.m -framework Speech -framework Foundation -o apple_asr || true
fi

LAN_IP=$(ipconfig getifaddr en0 2>/dev/null || ipconfig getifaddr en1 2>/dev/null || echo "127.0.0.1")
echo "====================================================="
echo " EchoEar 桌面工作副驾 · Mac 伴侣服务已启动"
echo " 管理控制台: http://localhost:8765"
echo " 局域网地址: http://${LAN_IP}:8765"
echo "====================================================="

exec /opt/anaconda3/bin/python3 -m uvicorn server:app --host 0.0.0.0 --port 8765 --log-level info
