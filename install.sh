#!/usr/bin/env bash
# 把隐私屏助手安装到当前用户，或用 --system 安装到本机所有用户。
# 安装位置由本脚本在目标电脑上决定，源码里不写死任何家目录。
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
SYSTEM=0
if [[ "${1:-}" == "--system" ]]; then
    SYSTEM=1
fi
if [[ "${1:-}" == "--uninstall" ]]; then
    exec "${SCRIPT_DIR}/uninstall.sh" "${@:2}"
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

if ! command -v python3 >/dev/null 2>&1; then
    echo "需要 python3。" >&2
    exit 1
fi
if ! python3 -c 'import gi' >/dev/null 2>&1; then
    echo "需要 PyGObject（Debian/Ubuntu：sudo apt install python3-gi gir1.2-gtk-3.0 gir1.2-gdkpixbuf-2.0）。" >&2
    exit 1
fi
if ! command -v xrandr >/dev/null 2>&1; then
    echo "需要 xrandr（Debian/Ubuntu：sudo apt install x11-xserver-utils）。" >&2
    exit 1
fi

mkdir -p "${PREFIX}/icons" "${APP_DIR}" "${BIN_DIR}"
install -m 0755 "${SCRIPT_DIR}/privacy_guard_gui.py" "${PREFIX}/privacy_guard_gui.py"
install -m 0755 "${SCRIPT_DIR}/privacy_guard.py" "${PREFIX}/privacy_guard.py"
install -m 0644 "${SCRIPT_DIR}/icons/"*.svg "${PREFIX}/icons/"

cat > "${APP_DIR}/privacy-screen-assistant.desktop" << DESKTOP
[Desktop Entry]
Version=1.0
Type=Application
Name=Privacy Screen Assistant
Name[zh_CN]=隐私屏助手
GenericName=Local privacy screen for X11
GenericName[zh_CN]=Linux X11 隐私屏
Comment=Black out or cover a local X11 monitor and hold local keyboard and mouse. No network connection.
Comment[zh_CN]=在 Linux X11 上把物理屏幕变黑或盖上图片，并暂时接管本机键鼠。程序不联网。
Exec=${PREFIX}/privacy_guard_gui.py
Icon=${PREFIX}/icons/privacy-guard-app.svg
Terminal=false
Categories=Utility;System;Security;
Keywords=privacy;screen;blackout;xrandr;x11;
StartupNotify=true
DESKTOP
chmod 0644 "${APP_DIR}/privacy-screen-assistant.desktop"

cat > "${BIN_DIR}/privacy-screen-assistant" << LAUNCHER
#!/usr/bin/env bash
exec "${PREFIX}/privacy_guard_gui.py" "\$@"
LAUNCHER
chmod 0755 "${BIN_DIR}/privacy-screen-assistant"

if command -v update-desktop-database >/dev/null 2>&1; then
    update-desktop-database "${APP_DIR}" >/dev/null 2>&1 || true
fi

echo "已安装到 ${PREFIX}"
echo "应用菜单中搜索「隐私屏助手」，或运行 privacy-screen-assistant。"
if [[ "$SYSTEM" -eq 0 && ":${PATH}:" != *":${HOME}/.local/bin:"* ]]; then
    echo "如果命令找不到，请把 ${HOME}/.local/bin 加入 PATH，或从应用菜单启动。"
fi
