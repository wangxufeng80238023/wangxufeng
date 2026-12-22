#!/bin/zsh
set -euo pipefail

WORK_DIR="/Users/wangxufeng/.gemini/antigravity/scratch/esp32-echoear-work"
DEFAULTS="${WORK_DIR}/sdkconfig.defaults.echoear"
SDKCFG="${WORK_DIR}/sdkconfig.echoear"
TARGET="${1:-}"

if [[ -z "${TARGET}" ]]; then
  echo "用法："
  echo "  切换到远程 Render： $0 \"https://你的服务.onrender.com/xiaozhi/ota/?token=你的密钥\""
  echo "  切回本机 Mac 局域网： $0 local"
  exit 1
fi

if [[ "${TARGET}" == "local" ]]; then
  LAN_IP=$(ipconfig getifaddr en0 2>/dev/null || ipconfig getifaddr en1 2>/dev/null || echo "192.168.2.17")
  TARGET="http://${LAN_IP}:8765/xiaozhi/ota/"
fi

echo "更新 EchoEar OTA 地址为: ${TARGET}"
/opt/anaconda3/bin/python3 - "${DEFAULTS}" "${SDKCFG}" "${TARGET}" <<'PY'
import re, sys
from pathlib import Path

defaults_p, sdkcfg_p, url = Path(sys.argv[1]), Path(sys.argv[2]), sys.argv[3]
for p in (defaults_p, sdkcfg_p):
    if not p.exists():
        continue
    txt = p.read_text(encoding="utf-8")
    if re.search(r'^CONFIG_OTA_URL=.*$', txt, flags=re.M):
        txt = re.sub(r'^CONFIG_OTA_URL=.*$', f'CONFIG_OTA_URL="{url}"', txt, flags=re.M)
    else:
        txt += f'\nCONFIG_OTA_URL="{url}"\n'
    p.write_text(txt, encoding="utf-8")
print("Updated sdkconfig files OK.")
PY

echo "开始增量编译 EchoEar 固件..."
"${WORK_DIR}/build_and_flash_echoear.sh"

PORT=$(ls /dev/cu.usbmodem* 2>/dev/null | head -n 1 || true)
if [[ -z "${PORT}" ]]; then
  echo "固件已编译完成！未检测到 USB 设备，请插上 EchoEar 后运行："
  echo "  PORT=/dev/cu.usbmodem101 ${WORK_DIR}/build_and_flash_echoear.sh --flash"
  exit 0
fi

IDF_PY_BIN="/Users/wangxufeng/.espressif/python_env/idf6.1_py3.12_env/bin/python"
MAC_OUT=$("${IDF_PY_BIN}" -m esptool --chip esp32s3 -p "${PORT}" --before usb-reset --after no-reset read-mac 2>&1 || true)
if [[ "${MAC_OUT}" != *"90:e5:b1:ad:8a:2c"* ]]; then
  echo "安全拦截：当前设备不是 EchoEar (90:e5:b1:ad:8a:2c)，已中止刷机！"
  exit 2
fi

PORT="${PORT}" "${WORK_DIR}/build_and_flash_echoear.sh" --flash
