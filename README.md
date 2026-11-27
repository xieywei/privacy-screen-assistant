# 隐私屏助手

在 Linux X11 电脑上，把选定的物理屏幕变黑或盖上一张图片，并暂时接管本机的物理鼠标和键盘。远程控制软件通过 X11 注入的键鼠不受影响，因此适合在远程协助时避免旁边的人看到或操作这台电脑。

这是一个独立的本地程序。它不连接网络，也不上传配置、屏幕内容或按键。

## 功能

- **X11 黑屏**：把选定显示器的亮度调到 0。物理屏幕变黑，远程端仍能看到真实桌面。
- **图片遮罩**：在选定显示器上铺满一张本地图片，或铺一块纯黑。单屏时遮罩也会挡住远程画面，所以这种方式需要第二块屏幕或显卡虚拟屏。
- **硬件熄屏**：通过 `ddcutil` 让显示器待机，或把背光亮度调到 0。显示器需要打开 DDC/CI。
- **本机键鼠**：可单独禁用物理鼠标、接管物理键盘。退出方式可以是输入指令后按 Enter、按一次或连按 Esc，也可以两者都开。
- **防锁死**：默认 15 秒后自动恢复。另外可以在 2 秒内连按 5 次 Esc，或按 Ctrl+Alt+Backspace 强制退出。关闭窗口或程序异常退出时，后台也会恢复屏幕并放开键鼠。
- **托盘**：安装了 Ayatana AppIndicator 或 AppIndicator 时，图标会留在状态栏。

命令行脚本 `privacy_guard.py` 提供同样的三种屏幕模式，适合不打开图形窗口时使用。

## 环境

- Linux，使用 X11。Wayland 不能用。
- Python 3
- PyGObject 和 GTK 3
- `xrandr`
- 可选：`ddcutil`（硬件熄屏）、PolicyKit 的 `pkexec`（还没有输入设备权限时弹窗授权）、Ayatana AppIndicator（状态栏图标）

Debian、Ubuntu 可以先安装：

```bash
sudo apt install python3 python3-gi gir1.2-gtk-3.0 gir1.2-gdkpixbuf-2.0 x11-xserver-utils policykit-1 gir1.2-ayatanaappindicator3-0.1
sudo apt install ddcutil
```

Fedora 对应的包名通常是 `python3-gobject gtk3 gdk-pixbuf2 xrandr polkit ayatana-appindicator`。Arch 通常是 `python gtk3 gdk-pixbuf2 xorg-xrandr polkit libayatana-appindicator`。

如果希望启动时不再弹出授权框，可以把自己加入 `input` 组，然后重新登录：

```bash
sudo usermod -aG input "$USER"
```

## 安装

在这份源码目录里执行：

```bash
./install.sh
```

程序会装到 `~/.local/share/privacy-screen-assistant`，并在应用菜单里加入「隐私屏助手」。命令行名称是 `privacy-screen-assistant`。如果终端找不到这个命令，把 `~/.local/bin` 加入 `PATH`，或者直接从应用菜单启动。

给这台电脑的所有用户安装：

```bash
sudo ./install.sh --system
```

系统安装位置是 `/usr/local/share/privacy-screen-assistant`。

卸载：

```bash
./uninstall.sh
```

系统安装则用 `sudo ./uninstall.sh --system`。卸载不会删除 `~/.config/privacy-screen-assistant/`。那个目录只保存在本机，确认不再需要后可以自行删除。

## 使用

1. 从应用菜单打开「隐私屏助手」，或运行 `privacy-screen-assistant`。
2. 选择屏幕模式和目标显示器。图片模式可以留空，这时遮罩是纯黑。
3. 第一次使用时保留 15 秒自动恢复，确认变黑和解锁都正常，再改成不限时。
4. 点击「开启隐私模式」。
5. 用事先设定的指令或 Esc 退出，也可以点窗口或托盘里的退出按钮。屏幕打不开时，点「紧急恢复显示」，或在另一个终端执行：

```bash
privacy-screen-assistant --emergency-restore
```

直接使用命令行：

```bash
python3 privacy_guard.py --list-devices
python3 privacy_guard.py --mode xrandr --timeout 15
python3 privacy_guard.py --stop
```

`--timeout 15` 会在 15 秒后自动恢复。确认无误后再去掉超时。

## 隐私

公开的源码不包含使用者的用户名、家目录、邮箱或密钥。安装脚本在每台电脑上生成自己的启动文件。

程序运行时：

- 不访问网络。
- 设置保存在本机 `~/.config/privacy-screen-assistant/config.json`，文件权限是仅本人可读写。
- 退出口令不会放进进程参数，也不会显示在窗口状态文字里。它只在启动瞬间写入一个仅本人可读的临时文件，后台读完后立即删除。
- 界面日志里的配置位置写成 `~/.config/...`，不展开本机用户名。

窗口里的「环境自检」只在本机显示 Python 版本和有没有安装 `xrandr`、`ddcutil`，不显示解释器的完整路径。
