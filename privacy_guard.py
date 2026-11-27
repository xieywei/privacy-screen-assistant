#!/usr/bin/env python3
"""
Linux X11 + RustDesk 独立隐私屏脚本（初版 CLI）
- 支持三种画面隐私模式：
  1) xrandr : 软件 Gamma 黑屏（单外接屏可用，物理屏黑屏，RustDesk 仍可见真实桌面）
  2) ddc    : 硬件 DDC/CI 关闭显示器（需安装 ddcutil 并在显示器菜单开启 DDC/CI）
  3) image  : 在指定物理屏区域全屏覆盖特定图片或纯黑（配合虚拟屏/显卡欺骗器，RustDesk 切到虚拟屏工作）
- 输入控制：
  - 内核级 EVIOCGRAB 独占接管本机物理鼠标和物理键盘（不影响 RustDesk 的 XTest 远程键鼠）
  - 本机鼠标完全禁用；本机键盘不向桌面发送任何按键，仅监听退出指令（如输入 unlock 后回车）
"""

import argparse
import fcntl
import os
import pwd
import re
import select
import signal
import struct
import subprocess
import sys
import time
from pathlib import Path

PID_FILE = Path("/tmp/privacy_guard.pid")
EVIOCGRAB = (1 << 30) | (4 << 16) | (ord("E") << 8) | 0x90  # 0x40044590
INPUT_EVENT_FMT = "llHHi"
INPUT_EVENT_SIZE = struct.calcsize(INPUT_EVENT_FMT)
EV_KEY = 1

# Linux 标准键盘事件码 (linux/input-event-codes.h)
KEY_ESC = 1
KEY_BACKSPACE = 14
KEY_ENTER = 28
KEY_KPENTER = 96
KEY_LEFTSHIFT = 42
KEY_RIGHTSHIFT = 54

KEYMAP = {
    2: ("1", "!"), 3: ("2", "@"), 4: ("3", "#"), 5: ("4", "$"),
    6: ("5", "%"), 7: ("6", "^"), 8: ("7", "&"), 9: ("8", "*"),
    10: ("9", "("), 11: ("0", ")"), 12: ("-", "_"), 13: ("=", "+"),
    16: ("q", "Q"), 17: ("w", "W"), 18: ("e", "E"), 19: ("r", "R"),
    20: ("t", "T"), 21: ("y", "Y"), 22: ("u", "U"), 23: ("i", "I"),
    24: ("o", "O"), 25: ("p", "P"),
    30: ("a", "A"), 31: ("s", "S"), 32: ("d", "D"), 33: ("f", "F"),
    34: ("g", "G"), 35: ("h", "H"), 36: ("j", "J"), 37: ("k", "K"),
    38: ("l", "L"),
    44: ("z", "Z"), 45: ("x", "X"), 46: ("c", "C"), 47: ("v", "V"),
    48: ("b", "B"), 49: ("n", "N"), 50: ("m", "M"),
    57: (" ", " "),
    # 小键盘数字
    71: ("7", "7"), 72: ("8", "8"), 73: ("9", "9"),
    75: ("4", "4"), 76: ("5", "5"), 77: ("6", "6"),
    79: ("1", "1"), 80: ("2", "2"), 81: ("3", "3"), 82: ("0", "0"),
}


def build_x11_env() -> dict:
    """在 sudo 运行时自动补齐 DISPLAY 和 XAUTHORITY，保证 xrandr / GUI 可连接当前 X11 会话。"""
    env = os.environ.copy()
    if not env.get("DISPLAY"):
        env["DISPLAY"] = ":0"

    if not env.get("XAUTHORITY"):
        sudo_user = env.get("SUDO_USER")
        if sudo_user:
            pw = pwd.getpwnam(sudo_user)
            candidates = [
                Path(pw.pw_dir) / ".Xauthority",
                Path(f"/run/user/{pw.pw_uid}/gdm/Xauthority"),
            ]
            for c in candidates:
                if c.exists():
                    env["XAUTHORITY"] = str(c)
                    break
    return env


def has_key_bit(key_hex_str: str, keycode: int) -> bool:
    """检查 /proc/bus/input/devices 中的 B: KEY= 位图是否包含某个按键码。"""
    words = [int(w, 16) for w in key_hex_str.split()]
    word_bits = struct.calcsize("L") * 8
    idx = keycode // word_bits
    bit = keycode % word_bits
    if idx >= len(words):
        return False
    return bool((words[-1 - idx] >> bit) & 1)


def find_physical_input_devices():
    """
    解析 /proc/bus/input/devices，只返回真实物理鼠标与物理键盘对应的 /dev/input/eventX。
    自动排除虚拟设备（Bus=0006/0000 或无 Phys 路径的 uinput/RustDesk/XTEST 设备）。
    """
    text = Path("/proc/bus/input/devices").read_text(encoding="utf-8", errors="ignore")
    mice = []
    keyboards = []

    for block in text.strip().split("\n\n"):
        bus = ""
        name = ""
        phys = ""
        handlers = ""
        key_bits = ""

        for line in block.splitlines():
            if line.startswith("I:"):
                m = re.search(r"Bus=([0-9a-fA-F]+)", line)
                if m:
                    bus = m.group(1)
            elif line.startswith("N: Name="):
                name = line.split("=", 1)[1].strip().strip('"')
            elif line.startswith("P: Phys="):
                phys = line.split("=", 1)[1].strip()
            elif line.startswith("H: Handlers="):
                handlers = line.split("=", 1)[1].strip()
            elif line.startswith("B: KEY="):
                key_bits = line.split("=", 1)[1].strip()

        # 过滤虚拟设备（uinput 通常 Bus=0006 且 Phys 为空）
        if not phys or bus in ("0000", "0006"):
            continue

        ev_match = re.search(r"\b(event\d+)\b", handlers)
        if not ev_match:
            continue
        dev_path = f"/dev/input/{ev_match.group(1)}"

        # 物理鼠标 / 指针设备
        if re.search(r"\bmouse\d+\b", handlers):
            mice.append((dev_path, name, phys))

        # 物理标准键盘（必须具备 A、Z、Enter 键，自动排除电源键/多媒体键）
        if (
            re.search(r"\bkbd\b", handlers)
            and key_bits
            and has_key_bit(key_bits, 30)  # KEY_A
            and has_key_bit(key_bits, 44)  # KEY_Z
            and has_key_bit(key_bits, KEY_ENTER)
        ):
            keyboards.append((dev_path, name, phys))

    return mice, keyboards


def get_xrandr_outputs(env: dict):
    """返回所有已连接且激活的 X11 显示器: [(name, is_primary, w, h, x, y), ...]"""
    out = subprocess.check_output(["xrandr", "--query"], env=env, text=True)
    outputs = []
    pattern = re.compile(r"^(\S+)\s+connected\s+(primary\s+)?(\d+)x(\d+)\+(\d+)\+(\d+)")
    for line in out.splitlines():
        m = pattern.match(line)
        if m:
            outputs.append((
                m.group(1),
                bool(m.group(2)),
                int(m.group(3)),
                int(m.group(4)),
                int(m.group(5)),
                int(m.group(6)),
            ))
    return outputs


def pick_target_outputs(all_outputs, requested: str):
    if not all_outputs:
        raise RuntimeError("未检测到已激活的 X11 显示器，请检查 DISPLAY 和 XAUTHORITY。")
    if requested == "all":
        return all_outputs
    if requested:
        matched = [o for o in all_outputs if o[0] == requested]
        if not matched:
            names = ", ".join(o[0] for o in all_outputs)
            raise RuntimeError(f"找不到显示器 '{requested}'，当前可用：{names}")
        return matched
    # 默认选主显示器，否则选第一个
    primaries = [o for o in all_outputs if o[1]]
    return [primaries[0]] if primaries else [all_outputs[0]]


def run_cover_window(geometry: str, image_path: str):
    """子进程：在指定物理屏几何区域 (WxH+X+Y) 显示全屏无边框置顶图片或黑屏。"""
    import tkinter as tk

    m = re.match(r"^(\d+)x(\d+)\+(\d+)\+(\d+)$", geometry)
    if not m:
        sys.exit(1)
    w, h = int(m.group(1)), int(m.group(2))

    root = tk.Tk()
    root.overrideredirect(True)  # 无边框，且不抢占远程窗口焦点
    root.attributes("-topmost", True)
    root.geometry(geometry)
    root.configure(bg="black", cursor="none")

    photo = None
    if image_path:
        try:
            from PIL import Image, ImageTk
            img = Image.open(image_path).resize((w, h), Image.LANCZOS)
            photo = ImageTk.PhotoImage(img)
        except ImportError:
            # 无 Pillow 时尝试 Tkinter 原生 PNG/GIF 加载
            photo = tk.PhotoImage(file=image_path)

    if photo is not None:
        lbl = tk.Label(root, image=photo, bg="black", bd=0, highlightthickness=0)
        lbl.image = photo
        lbl.pack(fill="both", expand=True)

    def keep_on_top():
        root.lift()
        root.after(500, keep_on_top)

    signal.signal(signal.SIGTERM, lambda *_: root.destroy())
    signal.signal(signal.SIGINT, lambda *_: root.destroy())
    root.after(200, keep_on_top)
    root.mainloop()


class DisplayController:
    def __init__(self, mode: str, output_name: str, image_path: str, ddc_display: str, env: dict):
        self.mode = mode
        self.output_name = output_name
        self.image_path = image_path
        self.ddc_display = ddc_display
        self.env = env
        self.targets = []
        self.cover_procs = []

    def activate(self):
        if self.mode == "xrandr":
            outputs = get_xrandr_outputs(self.env)
            self.targets = pick_target_outputs(outputs, self.output_name)
            for name, *_ in self.targets:
                subprocess.run(
                    ["xrandr", "--output", name, "--brightness", "0"],
                    env=self.env,
                    check=True,
                )
            print(f"[显示] xrandr 黑屏已开启: {[o[0] for o in self.targets]}")

        elif self.mode == "ddc":
            cmd = ["ddcutil"]
            if self.ddc_display:
                cmd += ["--display", self.ddc_display]
            cmd += ["setvcp", "D6", "04"]
            subprocess.run(cmd, check=True)
            print("[显示] DDC/CI 物理显示器已关闭")

        elif self.mode == "image":
            outputs = get_xrandr_outputs(self.env)
            self.targets = pick_target_outputs(outputs, self.output_name)
            for name, _, w, h, x, y in self.targets:
                geom = f"{w}x{h}+{x}+{y}"
                cmd = [sys.executable, str(Path(__file__).resolve()), "--_cover", geom]
                if self.image_path:
                    cmd += ["--image", str(Path(self.image_path).resolve())]
                proc = subprocess.Popen(cmd, env=self.env)
                self.cover_procs.append(proc)
            print(f"[显示] 遮罩窗口已开启在 {[o[0] for o in self.targets]}")

    def restore(self):
        if self.mode == "xrandr":
            for name, *_ in self.targets:
                subprocess.run(
                    ["xrandr", "--output", name, "--brightness", "1"],
                    env=self.env,
                    check=False,
                )
            print("[显示] xrandr 亮度已恢复")

        elif self.mode == "ddc":
            cmd = ["ddcutil"]
            if self.ddc_display:
                cmd += ["--display", self.ddc_display]
            cmd += ["setvcp", "D6", "01"]
            subprocess.run(cmd, check=False)
            print("[显示] DDC/CI 物理显示器已唤醒")

        elif self.mode == "image":
            for proc in self.cover_procs:
                if proc.poll() is None:
                    proc.terminate()
                    try:
                        proc.wait(timeout=2)
                    except subprocess.TimeoutExpired:
                        proc.kill()
            self.cover_procs.clear()
            print("[显示] 遮罩窗口已关闭")


def stop_running_instance():
    if not PID_FILE.exists():
        print("当前没有正在运行的 privacy_guard 实例。")
        return
    pid = int(PID_FILE.read_text().strip())
    try:
        os.kill(pid, signal.SIGTERM)
        print(f"已向进程 {pid} 发送退出信号。")
    except ProcessLookupError:
        PID_FILE.unlink(missing_ok=True)
        print("进程已不存在，已清理残留 PID 文件。")


def main():
    parser = argparse.ArgumentParser(description="Linux X11 + RustDesk 隐私屏控制脚本")
    parser.add_argument("--mode", choices=["xrandr", "ddc", "image"], default="xrandr",
                        help="隐私屏模式：xrandr(默认黑屏) / ddc(硬件关屏) / image(物理屏显示图片，需双屏/虚拟屏)")
    parser.add_argument("--output", default="",
                        help="指定要遮蔽的物理显示器名（如 HDMI-1、DP-1，或 all；留空则默认主屏）")
    parser.add_argument("--image", default="",
                        help="image 模式下要展示的图片路径（留空则为纯黑遮罩）")
    parser.add_argument("--ddc-display", default="",
                        help="ddc 模式下指定 ddcutil 的显示器编号（如 1）")
    parser.add_argument("--unlock-cmd", default="unlock",
                        help="本机物理键盘输入该指令后按回车即可退出隐私模式（默认：unlock）")
    parser.add_argument("--timeout", type=int, default=0,
                        help="可选：自动退出超时秒数（首次测试建议设 --timeout 15 防止误操作）")
    parser.add_argument("--list-devices", action="store_true",
                        help="仅列出检测到的显示器与物理键鼠设备，不启动隐私模式")
    parser.add_argument("--stop", action="store_true",
                        help="停止当前正在运行的隐私屏实例")
    # 内部参数：启动子进程遮罩窗口
    parser.add_argument("--_cover", default="", help=argparse.SUPPRESS)
    args = parser.parse_args()

    if args._cover:
        run_cover_window(args._cover, args.image)
        return

    if args.stop:
        stop_running_instance()
        return

    env = build_x11_env()
    mice, keyboards = find_physical_input_devices()

    if args.list_devices:
        print("=== 检测到的 X11 显示器 ===")
        for name, is_prim, w, h, x, y in get_xrandr_outputs(env):
            tag = " [主屏]" if is_prim else ""
            print(f"  {name}: {w}x{h}+{x}+{y}{tag}")
        print("\n=== 将被禁用的物理鼠标 ===")
        for path, name, phys in mice:
            print(f"  {path} | {name} ({phys})")
        print("\n=== 将被接管监听退出指令的物理键盘 ===")
        for path, name, phys in keyboards:
            print(f"  {path} | {name} ({phys})")
        return

    if not keyboards:
        print("[警告] 未检测到物理键盘！为避免本机无法解锁，建议先确认 --list-devices 输出。")
    if args.mode == "image" and args.image and not Path(args.image).is_file():
        sys.exit(f"图片文件不存在: {args.image}")

    # 短暂延时，避免启动脚本时本机刚按下的回车键未弹起导致粘连
    time.sleep(0.5)

    stop_flag = False

    def handle_signal(signum, _frame):
        nonlocal stop_flag
        stop_flag = True

    signal.signal(signal.SIGINT, handle_signal)
    signal.signal(signal.SIGTERM, handle_signal)

    PID_FILE.write_text(str(os.getpid()))
    display = DisplayController(args.mode, args.output, args.image, args.ddc_display, env)

    grabbed_fds = []
    kbd_fds = set()

    try:
        # 1. 打开并独占抓取物理鼠标和物理键盘 (EVIOCGRAB)
        all_dev_paths = [(p, False) for p, _, _ in mice] + [(p, True) for p, _, _ in keyboards]
        seen = set()
        for dev_path, is_kbd in all_dev_paths:
            if dev_path in seen:
                if is_kbd:
                    # 同一设备节点同时兼具鼠键特征时也纳入键盘监听
                    for fd, p in grabbed_fds:
                        if p == dev_path:
                            kbd_fds.add(fd)
                continue
            seen.add(dev_path)
            try:
                fd = os.open(dev_path, os.O_RDONLY | os.O_NONBLOCK)
                fcntl.ioctl(fd, EVIOCGRAB, 1)
                grabbed_fds.append((fd, dev_path))
                if is_kbd:
                    kbd_fds.add(fd)
            except PermissionError:
                sys.exit("权限不足：无法打开 /dev/input/event*。请使用 sudo -E 运行，或将用户加入 input 组。")
            except OSError as e:
                print(f"[警告] 跳过设备 {dev_path}: {e}")

        print(f"[输入] 已独占接管 {len(mice)} 个物理鼠标、{len(keyboards)} 个物理键盘（RustDesk 远程键鼠不受影响）")

        # 2. 启动显示隐私遮蔽
        display.activate()
        print("[就绪] 隐私模式运行中。本机物理键盘输入退出指令后按回车即可退出；远程端按 Ctrl+C 或运行 --stop 退出。")

        # 3. 事件循环：丢弃鼠标事件，仅解析本机物理键盘退出指令
        typed_buf = ""
        shift_held = False
        deadline = time.monotonic() + args.timeout if args.timeout > 0 else None
        fd_list = [fd for fd, _ in grabbed_fds]

        while not stop_flag:
            if deadline and time.monotonic() >= deadline:
                print("[超时] 达到预设自动恢复时间，退出隐私模式。")
                break

            readable, _, _ = select.select(fd_list, [], [], 0.2)
            for fd in readable:
                while True:
                    try:
                        data = os.read(fd, INPUT_EVENT_SIZE)
                    except BlockingIOError:
                        break
                    if len(data) < INPUT_EVENT_SIZE:
                        break
                    if fd not in kbd_fds:
                        continue  # 物理鼠标事件直接丢弃

                    _sec, _usec, ev_type, code, value = struct.unpack(INPUT_EVENT_FMT, data)
                    if ev_type != EV_KEY:
                        continue

                    if code in (KEY_LEFTSHIFT, KEY_RIGHTSHIFT):
                        shift_held = (value != 0)
                        continue

                    if value != 1:  # 只处理按下事件 (value=1)
                        continue

                    if code == KEY_ESC:
                        typed_buf = ""
                    elif code == KEY_BACKSPACE:
                        typed_buf = typed_buf[:-1]
                    elif code in (KEY_ENTER, KEY_KPENTER):
                        if typed_buf.endswith(args.unlock_cmd):
                            print("[解锁] 本机键盘输入退出指令正确，正在恢复...")
                            stop_flag = True
                            break
                        typed_buf = ""
                    elif code in KEYMAP:
                        ch = KEYMAP[code][1 if shift_held else 0]
                        typed_buf = (typed_buf + ch)[-128:]

    finally:
        # 4. 无论如何退出，确保恢复显示并释放物理键鼠
        display.restore()
        for fd, _ in grabbed_fds:
            try:
                fcntl.ioctl(fd, EVIOCGRAB, 0)
            except OSError:
                pass
            try:
                os.close(fd)
            except OSError:
                pass
        PID_FILE.unlink(missing_ok=True)
        print("[完成] 已彻底退出隐私模式，物理键鼠与显示器已恢复。")


if __name__ == "__main__":
    main()
