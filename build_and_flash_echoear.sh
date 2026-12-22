#!/bin/zsh
set -euo pipefail

export CMAKE_POLICY_VERSION_MINIMUM=3.5
source /Users/wangxufeng/esp/esp-idf/export.sh

XIAOZHI_DIR="/Users/wangxufeng/.gemini/antigravity/scratch/esp32-kid-study/xiaozhi-esp32"
WORK_DIR="/Users/wangxufeng/.gemini/antigravity/scratch/esp32-echoear-work"
BUILD_DIR="${XIAOZHI_DIR}/build_echoear"
SDKCFG="${WORK_DIR}/sdkconfig.echoear"
DEFAULTS="${WORK_DIR}/sdkconfig.defaults.echoear"
IDF_PY_BIN="/Users/wangxufeng/.espressif/python_env/idf6.1_py3.12_env/bin/python"

# Auto-update Mac LAN IP in sdkconfig.defaults.echoear if changed
LAN_IP=$(ipconfig getifaddr en0 2>/dev/null || ipconfig getifaddr en1 2>/dev/null || echo "192.168.2.17")
echo "Using Mac Hub LAN IP: ${LAN_IP}:8765"

cd "${XIAOZHI_DIR}"

if [[ "${1:-}" == "--clean-config" ]] || [[ ! -f "${SDKCFG}" ]]; then
  rm -f "${SDKCFG}"
  idf.py -B "${BUILD_DIR}" \
    -D "SDKCONFIG=${SDKCFG}" \
    -D "SDKCONFIG_DEFAULTS=${XIAOZHI_DIR}/sdkconfig.defaults;${XIAOZHI_DIR}/sdkconfig.defaults.esp32s3;${DEFAULTS}" \
    reconfigure
fi

idf.py -B "${BUILD_DIR}" \
  -D "SDKCONFIG=${SDKCFG}" \
  -D "SDKCONFIG_DEFAULTS=${XIAOZHI_DIR}/sdkconfig.defaults;${XIAOZHI_DIR}/sdkconfig.defaults.esp32s3;${DEFAULTS}" \
  build

echo "Build complete:"
ls -lh "${BUILD_DIR}/xiaozhi.bin" "${BUILD_DIR}/generated_assets.bin"

if [[ "${1:-}" == "--flash-first" ]] || [[ "${2:-}" == "--flash-first" ]]; then
  PORT="${PORT:-/dev/cu.usbmodem1101}"
  echo "Flashing FULL first-time EchoEar image to ${PORT}..."
  "${IDF_PY_BIN}" -m esptool --chip esp32s3 -p "${PORT}" -b 460800 --before usb-reset --after hard-reset \
    write-flash --flash-mode dio --flash-size 16MB --flash-freq 80m \
    0x0 "${BUILD_DIR}/bootloader/bootloader.bin" \
    0x8000 "${BUILD_DIR}/partition_table/partition-table.bin" \
    0xd000 "${BUILD_DIR}/ota_data_initial.bin" \
    0x20000 "${BUILD_DIR}/xiaozhi.bin" \
    0x800000 "${BUILD_DIR}/generated_assets.bin"
elif [[ "${1:-}" == "--flash" ]] || [[ "${2:-}" == "--flash" ]]; then
  PORT="${PORT:-/dev/cu.usbmodem1101}"
  echo "Fast-flashing EchoEar app (preserving Wi-Fi) to ${PORT}..."
  "${IDF_PY_BIN}" -m esptool --chip esp32s3 -p "${PORT}" -b 460800 --before usb-reset --after hard-reset \
    write-flash --flash-mode dio --flash-size 16MB --flash-freq 80m \
    0x20000 "${BUILD_DIR}/xiaozhi.bin"
fi
