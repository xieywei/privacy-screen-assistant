#!/usr/bin/env bash
set -euo pipefail

SYSTEM=0
if [[ "${1:-}" == "--system" ]]; then
    SYSTEM=1
fi

if [[ "$SYSTEM" -eq 1 ]]; then
    PREFIX="${PREFIX:-/usr/local/share/privacy-screen-assistant}"
    APP_DIR="${APP_DIR:-/usr/local/share/applications}"
    BIN_DIR="${BIN_DIR:-/usr/local/bin}"
else
    PREFIX="${PREFIX:-${HOME}/.local/share/privacy-screen-assistant}"
    APP_DIR="${APP_DIR:-${HOME}/.local/share/applications}"
    BIN_DIR="${BIN_DIR:-${HOME}/.local/bin}"
fi

rm -f "${APP_DIR}/privacy-screen-assistant.desktop" "${BIN_DIR}/privacy-screen-assistant"
rm -rf "${PREFIX}"
if command -v update-desktop-database >/dev/null 2>&1; then
    update-desktop-database "${APP_DIR}" >/dev/null 2>&1 || true
fi
echo "已移除程序文件。本机配置仍留在 ~/.config/privacy-screen-assistant/ ，如需一并删除请手动移除该目录。"
