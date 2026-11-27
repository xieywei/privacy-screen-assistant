#!/usr/bin/env python3
"""
隐私屏助手 (Linux X11 + RustDesk 独立隐私屏桌面软件，GTK 3 + AyatanaAppIndicator3)

核心能力：
1. 自动扫描并标注本机 X11 显示器与物理键鼠设备（自动区分鼠标宏键盘、2.4G 接收器、服务器 BMC/IPMI）。
2. 三种隐私屏模式：
   - xrandr : 软件 Gamma 亮度归零（单外接屏黑屏，RustDesk 远程端仍可见真实桌面）
   - image  : 在选定物理屏区域全屏铺满指定图片或纯黑遮罩（配合虚拟屏/显卡欺骗器，RustDesk 切至第 2 屏操作）
   - ddc    : 硬件 DDC/CI 熄屏（支持 D6 待机熄屏 / 10 硬件亮度归零）
3. 可自定义本机键盘退出方式（支持自由组合）：
   - 输入特定指令后按 Enter 退出
   - 直接按本机键盘的 ESC 键退出（可自定义按 1 次或连按 N 次）
4. 多重谨慎防锁死保障：
   - 启动前硬件与解锁方式强校验、首次不限时安全测试提醒
   - 内置紧急保底解锁（2 秒内连按 5 次 ESC 或 Ctrl+Alt+Backspace）
   - 主进程-Worker 管道心跳保活（GUI 异常退出 0.2s 内自动恢复）
   - 内核级 EVIOCGRAB 释放（kill -9 也会由内核自动解锁）
   - 异常残留检测 + 一键紧急恢复显示 (--emergency-restore)
5. 原生桌面软件体验：
   - 单实例 Gio.Application，支持 Ubuntu 应用菜单图标启动
   - 右上角系统托盘常驻图标：待机显示简洁盾牌，隐私运行中切换为醒目红色标志 + 状态文字，支持一键开关与退出
"""

import argparse
import fcntl
import json
import os
import pwd
import re
import select
import shutil
import signal
import struct
import subprocess
import sys
import tempfile
import threading
import time
from datetime import datetime
from pathlib import Path

# ==================== 路径与底层常量 ====================

APP_DIR = Path(__file__).resolve().parent
ICONS_DIR = APP_DIR / "icons"
APP_ICON_PATH = ICONS_DIR / "privacy-guard-app.svg"
CONFIG_PATH = Path.home() / ".config" / "privacy-screen-assistant" / "config.json"
PID_FILE = Path("/tmp/privacy_guard_gui_worker.pid")

EVIOCGRAB = (1 << 30) | (4 << 16) | (ord("E") << 8) | 0x90  # 0x40044590
INPUT_EVENT_FMT = "llHHi"
INPUT_EVENT_SIZE = struct.calcsize(INPUT_EVENT_FMT)
EV_KEY = 1

KEY_ESC = 1
KEY_BACKSPACE = 14
KEY_ENTER = 28
KEY_LEFTCTRL = 29
KEY_LEFTSHIFT = 42
KEY_RIGHTSHIFT = 54
KEY_LEFTALT = 56
KEY_KPENTER = 96
KEY_RIGHTCTRL = 97
KEY_RIGHTALT = 100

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
    71: ("7", "7"), 72: ("8", "8"), 73: ("9", "9"),
    75: ("4", "4"), 76: ("5", "5"), 77: ("6", "6"),
    79: ("1", "1"), 80: ("2", "2"), 81: ("3", "3"), 82: ("0", "0"),
}

DEFAULT_CONFIG = {
    "mode": "xrandr",            # xrandr | image | ddc
    "output": "",
    "image_path": "",
    "fit_mode": "contain",       # contain | cover | stretch
    "ddc_action": "power",       # power (D6 04/01) | brightness (10 0/70)
    "ddc_display": "",
    "unlock_by_cmd": True,
    "unlock_cmd": "unlock",
    "unlock_by_esc": True,
    "esc_press_count": 1,        # 1=按一次ESC立即退出，2/3=连按N次防误触
    "enable_panic_unlock": True, # 紧急保底：2秒内连按5次ESC 或 Ctrl+Alt+Backspace
    "timeout": 15,               # 默认给15秒安全测试，通过后可改0(不限时)
    "block_mouse": True,
    "block_keyboard": True,
    "minimize_to_tray": True,
    "has_passed_test": False,
}


def load_config() -> dict:
    cfg = DEFAULT_CONFIG.copy()
    try:
        if CONFIG_PATH.is_file():
            data = json.loads(CONFIG_PATH.read_text(encoding="utf-8"))
            if isinstance(data, dict):
                cfg.update(data)
    except Exception:
        pass
    return cfg


def save_config(cfg: dict) -> None:
    try:
        CONFIG_PATH.parent.mkdir(parents=True, exist_ok=True)
        CONFIG_PATH.write_text(json.dumps(cfg, ensure_ascii=False, indent=2), encoding="utf-8")
        os.chmod(CONFIG_PATH, 0o600)
    except Exception:
        pass


def config_path_for_display() -> str:
    """日志里只显示家目录缩写，避免把本机用户名写进可被截图的记录。"""
    home = str(Path.home())
    text = str(CONFIG_PATH)
    if text.startswith(home + os.sep):
        return "~" + text[len(home):]
    return "配置文件"


def build_x11_env() -> dict:
    env = os.environ.copy()
    if not env.get("DISPLAY"):
        env["DISPLAY"] = ":0"

    if not env.get("XAUTHORITY"):
        target_user = env.get("SUDO_USER") or env.get("PKEXEC_UID")
        pw = None
        if target_user:
            try:
                pw = pwd.getpwuid(int(target_user)) if target_user.isdigit() else pwd.getpwnam(target_user)
            except KeyError:
                pw = None
        if pw is None:
            try:
                pw = pwd.getpwuid(os.getuid())
            except KeyError:
                pw = None
        if pw is not None:
            candidates = [
                Path(f"/run/user/{pw.pw_uid}/gdm/Xauthority"),
                Path(pw.pw_dir) / ".Xauthority",
            ]
            for c in candidates:
                if c.exists():
                    env["XAUTHORITY"] = str(c)
                    break
    return env


def has_key_bit(key_hex_str: str, keycode: int) -> bool:
    words = [int(w, 16) for w in key_hex_str.split()]
    word_bits = struct.calcsize("L") * 8
    idx = keycode // word_bits
    bit = keycode % word_bits
    if idx >= len(words):
        return False
    return bool((words[-1 - idx] >> bit) & 1)


def classify_device_tag(name: str, is_kbd: bool) -> str:
    """给设备加上易懂的硬件分类标签，便于用户识别复合 USB/BMC 设备。"""
    low = name.lower()
    if "american megatrends" in low or "bmc" in low or "ipmi" in low or "virtual" in low:
        return "服务器 BMC/IPMI 远程管理卡"
    if is_kbd and "mouse" in low and ("gaming" in low or "keyboard" in low):
        return "游戏鼠标附带宏按键接口"
    if "2.4g" in low or "receiver" in low or "dongle" in low:
        return "2.4G 无线键鼠复合接收器"
    return "物理输入设备"


def find_physical_input_devices():
    """返回 (mice, keyboards)，每项为 (dev_path, name, phys, tag)。"""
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

        # 过滤纯软件虚拟设备（uinput 通常 Bus=0006 且 Phys 为空）
        if not phys or bus in ("0000", "0006"):
            continue

        ev_match = re.search(r"\b(event\d+)\b", handlers)
        if not ev_match:
            continue
        dev_path = f"/dev/input/{ev_match.group(1)}"

        if re.search(r"\bmouse\d+\b", handlers):
            mice.append((dev_path, name, phys, classify_device_tag(name, is_kbd=False)))

        if (
            re.search(r"\bkbd\b", handlers)
            and key_bits
            and has_key_bit(key_bits, 30)  # KEY_A
            and has_key_bit(key_bits, 44)  # KEY_Z
            and has_key_bit(key_bits, KEY_ENTER)
        ):
            keyboards.append((dev_path, name, phys, classify_device_tag(name, is_kbd=True)))

    return mice, keyboards


def can_access_input_devices(devices) -> bool:
    if not devices:
        return os.geteuid() == 0
    return all(os.access(dev_path, os.R_OK) for dev_path in devices)


def parse_xrandr_output(text: str):
    """解析 xrandr --query 文本，返回 [(name, is_primary, w, h, x, y), ...]"""
    outputs = []
    pattern = re.compile(r"^(\S+)\s+connected\s+(primary\s+)?(\d+)x(\d+)\+(\d+)\+(\d+)")
    for line in text.splitlines():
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


def get_xrandr_outputs(env: dict):
    out = subprocess.check_output(["xrandr", "--query"], env=env, text=True)
    return parse_xrandr_output(out)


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
    primaries = [o for o in all_outputs if o[1]]
    return [primaries[0]] if primaries else [all_outputs[0]]


def emergency_restore_displays(env: dict = None) -> list:
    """紧急恢复函数：尝试停止残留 worker，将所有 X11 显示器恢复亮度 1.0，并尝试 DDC 唤醒。"""
    env = env or build_x11_env()
    msgs = []

    # 1. 尝试终止残留 worker
    if PID_FILE.exists():
        try:
            pid = int(PID_FILE.read_text().strip())
            os.kill(pid, signal.SIGTERM)
            msgs.append(f"已向残留后端进程 PID={pid} 发送停止信号。")
        except ProcessLookupError:
            PID_FILE.unlink(missing_ok=True)
        except PermissionError:
            msgs.append(f"检测到特权残留进程 PID={pid}，如未自动退出请执行 sudo kill {pid}。")
        except Exception:
            pass

    # 2. 恢复所有已连接 X11 显示器亮度
    try:
        outs = get_xrandr_outputs(env)
        for name, *_ in outs:
            subprocess.run(["xrandr", "--output", name, "--brightness", "1"], env=env, check=False)
        if outs:
            msgs.append(f"已将 X11 显示器亮度全部恢复为 1.0：{', '.join(o[0] for o in outs)}")
    except Exception as e:
        msgs.append(f"xrandr 恢复失败：{e}")

    # 3. 如有 ddcutil 且为 root/可访问 i2c，尝试唤醒
    if shutil.which("ddcutil") and os.geteuid() == 0:
        subprocess.run(["ddcutil", "setvcp", "D6", "01"], check=False, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        subprocess.run(["ddcutil", "setvcp", "10", "70"], check=False, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        msgs.append("已发送 DDC/CI 唤醒与亮度恢复指令。")

    return msgs


def check_stale_worker_pid():
    """若存在残留且存活的 worker PID，返回其 int PID，否则返回 None。"""
    if not PID_FILE.exists():
        return None
    try:
        pid = int(PID_FILE.read_text().strip())
        if pid == os.getpid():
            return None
        os.kill(pid, 0)  # 检查进程是否存活
        return pid
    except ProcessLookupError:
        PID_FILE.unlink(missing_ok=True)
        return None
    except PermissionError:
        # 进程存在但属主为 root
        return int(PID_FILE.read_text().strip())
    except Exception:
        return None


# ==================== 后台 Worker（输入独占接管 + 显示控制） ====================

def emit_worker_event(event_type: str, **payload):
    msg = {"type": event_type, **payload}
    sys.stdout.write(json.dumps(msg, ensure_ascii=False) + "\n")
    sys.stdout.flush()


class KeyUnlockTracker:
    """
    可测试的纯状态机：跟踪本机物理键盘输入并判断是否触发解锁。
    支持：
    - 输入特定指令后按 Enter 退出
    - 直接按 ESC 退出（1 次或 1.8 秒内连按 N 次）
    - 紧急防锁死保底（2.0 秒内快速连按 5 次 ESC 或 Ctrl+Alt+Backspace）
    """

    def __init__(
        self,
        unlock_by_cmd: bool,
        unlock_cmd: str,
        unlock_by_esc: bool,
        esc_press_count: int,
        enable_panic_unlock: bool,
    ):
        self.unlock_by_cmd = unlock_by_cmd
        self.unlock_cmd = unlock_cmd
        self.unlock_by_esc = unlock_by_esc
        self.esc_press_count = max(1, int(esc_press_count))
        self.enable_panic_unlock = enable_panic_unlock

        self.typed_buf = ""
        self.shift_held = False
        self.ctrl_held = False
        self.alt_held = False
        self.esc_timestamps = []

    def feed(self, code: int, value: int, now: float = None):
        """
        处理单个 EV_KEY 事件。
        返回解锁原因字符串（如 'local_cmd' / 'local_esc' / 'panic_esc5' / 'panic_chord'），未解锁返回 None。
        """
        if now is None:
            now = time.monotonic()

        # 维护修饰键状态
        if code in (KEY_LEFTSHIFT, KEY_RIGHTSHIFT):
            self.shift_held = (value != 0)
            return None
        if code in (KEY_LEFTCTRL, KEY_RIGHTCTRL):
            self.ctrl_held = (value != 0)
            return None
        if code in (KEY_LEFTALT, KEY_RIGHTALT):
            self.alt_held = (value != 0)
            return None

        # 只在按键按下 (value == 1) 时判定
        if value != 1:
            return None

        # 紧急保底组合键：Ctrl + Alt + Backspace
        if self.enable_panic_unlock and code == KEY_BACKSPACE and self.ctrl_held and self.alt_held:
            return "panic_chord"

        if code == KEY_ESC:
            self.typed_buf = ""
            # 记录最近 2.0 秒内的 ESC 按下时间戳
            self.esc_timestamps = [t for t in self.esc_timestamps if (now - t) <= 2.0]
            self.esc_timestamps.append(now)

            # 1) 用户配置的 ESC 退出
            if self.unlock_by_esc:
                recent = [t for t in self.esc_timestamps if (now - t) <= 1.8]
                if len(recent) >= self.esc_press_count:
                    return "local_esc"

            # 2) 紧急保底：2 秒内连按 5 次 ESC 强制退出
            if self.enable_panic_unlock and len(self.esc_timestamps) >= 5:
                return "panic_esc5"
            return None

        if code == KEY_BACKSPACE:
            self.typed_buf = self.typed_buf[:-1]
            return None

        if code in (KEY_ENTER, KEY_KPENTER):
            if self.unlock_by_cmd and self.unlock_cmd and self.typed_buf.endswith(self.unlock_cmd):
                return "local_cmd"
            self.typed_buf = ""
            return None

        if code in KEYMAP:
            ch = KEYMAP[code][1 if self.shift_held else 0]
            self.typed_buf = (self.typed_buf + ch)[-128:]
        return None


def run_worker(args):
    """特权/非特权后端进程：负责 EVIOCGRAB 接管、xrandr/ddc 控制与防锁死兜底。"""
    env = build_x11_env()
    if getattr(args, "unlock_file", ""):
        secret_path = args.unlock_file
        try:
            args.unlock_cmd = Path(secret_path).read_text(encoding="utf-8")
        except OSError:
            args.unlock_cmd = ""
        finally:
            try:
                os.unlink(secret_path)
            except OSError:
                pass
    mice_devs = [d for d in args.mouse_dev if d]
    kbd_devs = [d for d in args.kbd_dev if d]

    # 防按键粘连：等待启动触发按键弹起
    time.sleep(0.4)

    stop_flag = False
    stop_reason = "remote_stop"

    def handle_signal(_signum, _frame):
        nonlocal stop_flag, stop_reason
        stop_flag = True
        stop_reason = "signal"

    for sig in (signal.SIGINT, signal.SIGTERM, signal.SIGHUP):
        signal.signal(sig, handle_signal)

    PID_FILE.write_text(str(os.getpid()))

    grabbed_fds = []
    kbd_fds = set()
    xrandr_targets = []
    ddc_activated = False

    try:
        # 1. 独占接管物理鼠标与键盘
        dev_plan = [(p, False) for p in mice_devs] + [(p, True) for p in kbd_devs]
        path_to_fd = {}
        for dev_path, is_kbd in dev_plan:
            if dev_path in path_to_fd:
                if is_kbd:
                    kbd_fds.add(path_to_fd[dev_path])
                continue
            try:
                fd = os.open(dev_path, os.O_RDONLY | os.O_NONBLOCK)
                fcntl.ioctl(fd, EVIOCGRAB, 1)
                grabbed_fds.append((fd, dev_path))
                path_to_fd[dev_path] = fd
                if is_kbd:
                    kbd_fds.add(fd)
            except PermissionError:
                emit_worker_event("error", msg=f"无权限打开 {dev_path}，请通过系统弹窗授权或将用户加入 input 组。")
                return 2
            except OSError as e:
                emit_worker_event("log", msg=f"跳过设备 {dev_path}: {e}")

        emit_worker_event(
            "log",
            msg=f"已接管 {len(mice_devs)} 个鼠标节点、{len(kbd_devs)} 个键盘节点（RustDesk 远程输入完全不受影响）。",
        )

        # 2. 启用显示隐私遮蔽
        if args.mode == "xrandr":
            all_outs = get_xrandr_outputs(env)
            targets = pick_target_outputs(all_outs, args.output)
            for name, *_ in targets:
                subprocess.run(["xrandr", "--output", name, "--brightness", "0"], env=env, check=True)
                xrandr_targets.append(name)
            emit_worker_event("log", msg=f"xrandr 物理屏黑屏已生效：{', '.join(xrandr_targets)}")

        elif args.mode == "ddc":
            cmd = ["ddcutil"]
            if args.ddc_display:
                cmd += ["--display", args.ddc_display]
            if args.ddc_action == "brightness":
                cmd += ["setvcp", "10", "0"]
                desc = "硬件亮度归零 (VCP 10=0)"
            else:
                cmd += ["setvcp", "D6", "04"]
                desc = "硬件待机熄屏 (VCP D6=04)"
            subprocess.run(cmd, check=True)
            ddc_activated = True
            emit_worker_event("log", msg=f"DDC/CI 已生效：{desc}")

        elif args.mode == "image":
            emit_worker_event("log", msg="输入接管已就绪，通知 GUI 打开物理屏图片/纯黑遮罩。")

        emit_worker_event("ready", pid=os.getpid())

        # 3. 监听物理键盘退出机制 + stdin 心跳/停止管道
        stdin_fd = sys.stdin.fileno()
        try:
            os.set_blocking(stdin_fd, False)
        except OSError:
            pass

        tracker = KeyUnlockTracker(
            unlock_by_cmd=args.unlock_by_cmd,
            unlock_cmd=args.unlock_cmd,
            unlock_by_esc=args.unlock_by_esc,
            esc_press_count=args.esc_press_count,
            enable_panic_unlock=args.enable_panic_unlock,
        )

        stdin_buf = b""
        deadline = time.monotonic() + args.timeout if args.timeout > 0 else None
        ev_fds = [fd for fd, _ in grabbed_fds]

        while not stop_flag:
            if deadline and time.monotonic() >= deadline:
                stop_reason = "timeout"
                emit_worker_event("log", msg="达到预设自动恢复时间，正在自动退出隐私模式...")
                break

            watch_fds = ev_fds + [stdin_fd]
            try:
                readable, _, _ = select.select(watch_fds, [], [], 0.2)
            except InterruptedError:
                continue

            for fd in readable:
                if fd == stdin_fd:
                    try:
                        chunk = os.read(stdin_fd, 256)
                    except BlockingIOError:
                        continue
                    if not chunk:  # EOF -> GUI 关闭或崩溃，立即自恢复
                        stop_flag = True
                        stop_reason = "gui_closed"
                        break
                    stdin_buf += chunk
                    if b"STOP" in stdin_buf:
                        stop_flag = True
                        stop_reason = "gui_stop"
                        break
                    continue

                while True:
                    try:
                        data = os.read(fd, INPUT_EVENT_SIZE)
                    except BlockingIOError:
                        break
                    if len(data) < INPUT_EVENT_SIZE:
                        break
                    if fd not in kbd_fds:
                        continue  # 丢弃物理鼠标事件

                    _sec, _usec, ev_type, code, value = struct.unpack(INPUT_EVENT_FMT, data)
                    if ev_type != EV_KEY:
                        continue

                    reason = tracker.feed(code, value)
                    if reason:
                        stop_flag = True
                        stop_reason = reason
                        reason_text = {
                            "local_cmd": "本机键盘输入退出指令 + Enter",
                            "local_esc": f"本机键盘按下 ESC（{args.esc_press_count} 次）",
                            "panic_esc5": "紧急保底解锁（快速连按 5 次 ESC）",
                            "panic_chord": "紧急保底解锁（Ctrl+Alt+Backspace）",
                        }.get(reason, reason)
                        emit_worker_event("log", msg=f"触发解锁：{reason_text}，正在恢复...")
                        break

        return 0

    except Exception as e:
        emit_worker_event("error", msg=str(e))
        return 1

    finally:
        # 无论何种退出方式，均兜底恢复显示与物理输入设备
        if xrandr_targets:
            for name in xrandr_targets:
                subprocess.run(["xrandr", "--output", name, "--brightness", "1"], env=env, check=False)
            emit_worker_event("log", msg=f"已恢复 xrandr 亮度：{', '.join(xrandr_targets)}")

        if ddc_activated:
            cmd = ["ddcutil"]
            if args.ddc_display:
                cmd += ["--display", args.ddc_display]
            if args.ddc_action == "brightness":
                cmd += ["setvcp", "10", "70"]
            else:
                cmd += ["setvcp", "D6", "01"]
            subprocess.run(cmd, check=False)
            emit_worker_event("log", msg="已发送 DDC/CI 显示器恢复指令。")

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
        emit_worker_event("stopped", reason=stop_reason)


# ==================== GTK 3 桌面应用 + 右上角托盘常驻标志 ====================

def launch_gui():
    import gi
    gi.require_version("Gdk", "3.0")
    gi.require_version("Gtk", "3.0")
    gi.require_version("GdkPixbuf", "2.0")
    from gi.repository import Gdk, GdkPixbuf, Gio, GLib, Gtk

    # 可选加载 Ubuntu 右上角托盘 (AyatanaAppIndicator3)
    AppIndicator = None
    try:
        gi.require_version("AyatanaAppIndicator3", "0.1")
        from gi.repository import AyatanaAppIndicator3 as AppIndicator
    except Exception:
        try:
            gi.require_version("AppIndicator3", "0.1")
            from gi.repository import AppIndicator3 as AppIndicator
        except Exception:
            AppIndicator = None

    # 可选加载桌面通知 (Notify)
    Notify = None
    try:
        gi.require_version("Notify", "0.7")
        from gi.repository import Notify as _Notify
        _Notify.init("隐私屏助手")
        Notify = _Notify
    except Exception:
        Notify = None

    CSS = b"""
    .status-idle {
        background-color: #eef2f6;
        color: #1f2937;
        border: 1px solid #cbd5e1;
        border-radius: 8px;
        padding: 10px 14px;
    }
    .status-active {
        background-color: #fef2f2;
        color: #991b1b;
        border: 1px solid #f87171;
        border-radius: 8px;
        padding: 10px 14px;
    }
    .warn-box {
        background-color: #fffbeb;
        color: #92400e;
        border: 1px solid #fcd34d;
        border-radius: 6px;
        padding: 6px 10px;
    }
    .safe-box {
        background-color: #f0fdf4;
        color: #166534;
        border: 1px solid #86efac;
        border-radius: 6px;
        padding: 6px 10px;
    }
    .btn-start {
        background-image: none;
        background-color: #2563eb;
        color: #ffffff;
        font-weight: bold;
        border-radius: 6px;
        padding: 9px 18px;
    }
    .btn-start:hover {
        background-color: #1d4ed8;
    }
    .btn-stop {
        background-image: none;
        background-color: #dc2626;
        color: #ffffff;
        font-weight: bold;
        border-radius: 6px;
        padding: 9px 18px;
    }
    .btn-stop:hover {
        background-color: #b91c1c;
    }
    .cover-window {
        background-color: #000000;
    }
    """

    class CoverWindow(Gtk.Window):
        """在指定物理显示器几何区域 (w, h, x, y) 显示无边框置顶图片或纯黑遮罩。"""

        def __init__(self, w: int, h: int, x: int, y: int, image_path: str, fit_mode: str):
            super().__init__(type=Gtk.WindowType.TOPLEVEL)
            self.set_decorated(False)
            self.set_keep_above(True)
            self.set_skip_taskbar_hint(True)
            self.set_skip_pager_hint(True)
            self.set_accept_focus(False)
            self.set_focus_on_map(False)
            self.set_resizable(False)
            self.set_default_size(w, h)
            self.set_size_request(w, h)
            self.get_style_context().add_class("cover-window")

            box = Gtk.Box()
            box.get_style_context().add_class("cover-window")
            self.add(box)

            if image_path and Path(image_path).is_file():
                pixbuf = self._load_scaled_pixbuf(image_path, w, h, fit_mode)
                if pixbuf is not None:
                    img_widget = Gtk.Image.new_from_pixbuf(pixbuf)
                    img_widget.set_halign(Gtk.Align.CENTER)
                    img_widget.set_valign(Gtk.Align.CENTER)
                    box.pack_start(img_widget, True, True, 0)

            self.move(x, y)
            self.show_all()
            self.move(x, y)

            win = self.get_window()
            if win is not None:
                blank_cursor = Gdk.Cursor.new_for_display(win.get_display(), Gdk.CursorType.BLANK_CURSOR)
                win.set_cursor(blank_cursor)

            self._keep_top_id = GLib.timeout_add(600, self._keep_on_top, x, y)

        def _keep_on_top(self, x: int, y: int):
            if not self.get_visible():
                return False
            self.set_keep_above(True)
            self.move(x, y)
            return True

        @staticmethod
        def _load_scaled_pixbuf(path: str, target_w: int, target_h: int, fit_mode: str):
            src = GdkPixbuf.Pixbuf.new_from_file(path)
            sw, sh = src.get_width(), src.get_height()
            if sw <= 0 or sh <= 0:
                return None
            if fit_mode == "stretch":
                return src.scale_simple(target_w, target_h, GdkPixbuf.InterpType.BILINEAR)
            if fit_mode == "cover":
                scale = max(target_w / sw, target_h / sh)
                nw, nh = max(1, int(round(sw * scale))), max(1, int(round(sh * scale)))
                scaled = src.scale_simple(nw, nh, GdkPixbuf.InterpType.BILINEAR)
                crop_x = max(0, (nw - target_w) // 2)
                crop_y = max(0, (nh - target_h) // 2)
                return scaled.new_subpixbuf(
                    crop_x, crop_y, min(target_w, nw - crop_x), min(target_h, nh - crop_y)
                )
            scale = min(target_w / sw, target_h / sh)
            nw, nh = max(1, int(round(sw * scale))), max(1, int(round(sh * scale)))
            return src.scale_simple(nw, nh, GdkPixbuf.InterpType.BILINEAR)

        def close_cover(self):
            if getattr(self, "_keep_top_id", None):
                GLib.source_remove(self._keep_top_id)
                self._keep_top_id = None
            self.destroy()

    class PrivacyGuardWindow(Gtk.ApplicationWindow):
        def __init__(self, app):
            super().__init__(application=app, title="隐私屏助手 (RustDesk · Linux X11)")
            self.app = app
            self.set_default_size(670, 760)
            self.set_border_width(12)
            self.set_position(Gtk.WindowPosition.CENTER)
            if APP_ICON_PATH.is_file():
                try:
                    self.set_icon_from_file(str(APP_ICON_PATH))
                except Exception:
                    pass

            self.env = build_x11_env()
            self.cfg = load_config()
            self.worker_proc = None
            self.privacy_active = False
            self.started_at = None
            self.active_timeout = 0
            self.cover_windows = []
            self.outputs_cache = []
            self.mouse_checks = []
            self.kbd_checks = []
            self.indicator = None
            self.tray_item_toggle = None
            self.tray_item_status = None
            self.quitting = False

            self._apply_css()
            self._build_ui()
            self._setup_tray_indicator()
            self._refresh_all()
            self._check_stale_on_startup()

            self.connect("delete-event", self._on_window_delete)
            GLib.timeout_add(500, self._tick_timer)

        def _apply_css(self):
            provider = Gtk.CssProvider()
            provider.load_from_data(CSS)
            Gtk.StyleContext.add_provider_for_screen(
                Gdk.Screen.get_default(), provider, Gtk.STYLE_PROVIDER_PRIORITY_APPLICATION
            )

        def _notify(self, title: str, body: str):
            if Notify is None:
                return
            try:
                icon = str(APP_ICON_PATH) if APP_ICON_PATH.is_file() else "dialog-information"
                n = Notify.Notification.new(title, body, icon)
                n.show()
            except Exception:
                pass

        # ---- 右上角系统托盘 (AyatanaAppIndicator3) ----
        def _setup_tray_indicator(self):
            if AppIndicator is None:
                return
            try:
                self.indicator = AppIndicator.Indicator.new_with_path(
                    "privacy-screen-assistant",
                    "privacy-guard-tray-idle",
                    AppIndicator.IndicatorCategory.APPLICATION_STATUS,
                    str(ICONS_DIR),
                )
                self.indicator.set_status(AppIndicator.IndicatorStatus.ACTIVE)
                self.indicator.set_title("隐私屏助手")

                menu = Gtk.Menu()

                self.tray_item_status = Gtk.MenuItem(label="状态：⚪ 待机中")
                self.tray_item_status.set_sensitive(False)
                menu.append(self.tray_item_status)

                menu.append(Gtk.SeparatorMenuItem())

                item_show = Gtk.MenuItem(label="显示 / 隐藏主窗口")
                item_show.connect("activate", self._on_tray_toggle_window)
                menu.append(item_show)

                self.tray_item_toggle = Gtk.MenuItem(label="🛡️ 开启隐私模式")
                self.tray_item_toggle.connect("activate", self._on_toggle_clicked)
                menu.append(self.tray_item_toggle)

                item_restore = Gtk.MenuItem(label="🆘 紧急恢复所有显示器")
                item_restore.connect("activate", self._on_emergency_restore)
                menu.append(item_restore)

                menu.append(Gtk.SeparatorMenuItem())

                item_quit = Gtk.MenuItem(label="完全退出程序")
                item_quit.connect("activate", lambda *_: self._quit_application())
                menu.append(item_quit)

                menu.show_all()
                self.indicator.set_menu(menu)
                self._update_tray_state(active=False, label_text="")
            except Exception as e:
                self._log(f"[提示] 右上角托盘初始化失败（不影响主窗口使用）：{e}")
                self.indicator = None

        def _update_tray_state(self, active: bool, label_text: str = ""):
            if self.indicator is None:
                return
            try:
                if active:
                    self.indicator.set_icon_full("privacy-guard-tray-active", "隐私模式运行中")
                    self.indicator.set_label(label_text or "隐私中", "隐私 999s")
                    if self.tray_item_status:
                        self.tray_item_status.set_label("状态：🛡️ 隐私模式运行中")
                    if self.tray_item_toggle:
                        self.tray_item_toggle.set_label("🔓 退出隐私模式")
                else:
                    self.indicator.set_icon_full("privacy-guard-tray-idle", "隐私屏助手待机中")
                    self.indicator.set_label("", "")
                    if self.tray_item_status:
                        self.tray_item_status.set_label("状态：⚪ 待机中")
                    if self.tray_item_toggle:
                        self.tray_item_toggle.set_label("🛡️ 开启隐私模式")
            except Exception:
                pass

        def _on_tray_toggle_window(self, _widget):
            if self.get_visible():
                self.hide()
            else:
                self.present()

        # ---- 主界面构建 ----
        def _build_ui(self):
            outer = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=8)
            self.add(outer)

            # 1. 状态横幅
            self.status_box = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=10)
            self.status_box.get_style_context().add_class("status-idle")
            self.status_label = Gtk.Label(xalign=0)
            self.status_label.set_markup("<b>⚪ 待机中</b> — 物理显示器与本机键鼠处于正常状态")
            self.timer_label = Gtk.Label(xalign=1)
            self.status_box.pack_start(self.status_label, True, True, 0)
            self.status_box.pack_end(self.timer_label, False, False, 0)
            outer.pack_start(self.status_box, False, False, 0)

            # 警告/提示条
            self.hint_box = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=6)
            self.hint_box.get_style_context().add_class("warn-box")
            self.hint_label = Gtk.Label(xalign=0)
            self.hint_label.set_line_wrap(True)
            self.hint_box.pack_start(self.hint_label, True, True, 0)
            outer.pack_start(self.hint_box, False, False, 0)

            # 滚动主区，保证小分辨率屏幕也不会挤出边界
            scroll = Gtk.ScrolledWindow()
            scroll.set_policy(Gtk.PolicyType.NEVER, Gtk.PolicyType.AUTOMATIC)
            scroll.set_vexpand(True)
            body = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=10)
            body.set_margin_end(4)
            scroll.add(body)
            outer.pack_start(scroll, True, True, 0)

            # 2. 画面隐私设置
            frame_disp = Gtk.Frame(label=" 1. 隐私屏模式与显示器 ")
            disp_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=8)
            disp_box.set_border_width(10)
            frame_disp.add(disp_box)
            body.pack_start(frame_disp, False, False, 0)

            mode_row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=12)
            self.rb_xrandr = Gtk.RadioButton.new_with_label(None, "X11 黑屏 (xrandr·单屏可用)")
            self.rb_ddc = Gtk.RadioButton.new_with_label_from_widget(
                self.rb_xrandr, "硬件熄屏 (ddcutil·单屏可用)"
            )
            self.rb_image = Gtk.RadioButton.new_with_label_from_widget(
                self.rb_xrandr, "物理屏显示图片 (需双屏/欺骗器)"
            )
            for rb in (self.rb_xrandr, self.rb_ddc, self.rb_image):
                rb.connect("toggled", self._on_mode_changed)
                mode_row.pack_start(rb, False, False, 0)
            disp_box.pack_start(mode_row, False, False, 0)

            if self.cfg["mode"] == "image":
                self.rb_image.set_active(True)
            elif self.cfg["mode"] == "ddc" and shutil.which("ddcutil"):
                self.rb_ddc.set_active(True)
            else:
                self.rb_xrandr.set_active(True)

            if not shutil.which("ddcutil"):
                self.rb_ddc.set_sensitive(False)
                self.rb_ddc.set_tooltip_text("未检测到 ddcutil，请执行 sudo apt install ddcutil")

            # 目标显示器 + 刷新
            out_row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
            out_row.pack_start(Gtk.Label(label="目标物理显示器："), False, False, 0)
            self.output_combo = Gtk.ComboBoxText()
            out_row.pack_start(self.output_combo, True, True, 0)
            btn_refresh = Gtk.Button(label="🔄 刷新屏幕与设备")
            btn_refresh.connect("clicked", lambda *_: self._refresh_all())
            out_row.pack_end(btn_refresh, False, False, 0)
            disp_box.pack_start(out_row, False, False, 0)

            # DDC 方式子选项
            self.ddc_row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
            self.ddc_row.pack_start(Gtk.Label(label="DDC/CI 硬件控制方式："), False, False, 0)
            self.ddc_action_combo = Gtk.ComboBoxText()
            self.ddc_action_combo.append("power", "显示器待机熄屏 (VCP D6: 04/01)")
            self.ddc_action_combo.append("brightness", "硬件背光亮度归零 (VCP 10: 0/70)")
            self.ddc_action_combo.set_active_id(self.cfg.get("ddc_action", "power"))
            self.ddc_row.pack_start(self.ddc_action_combo, True, True, 0)
            disp_box.pack_start(self.ddc_row, False, False, 0)

            # 图片选择区
            self.img_section = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=6)
            img_row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=6)
            img_row.pack_start(Gtk.Label(label="展示图片："), False, False, 0)
            self.img_entry = Gtk.Entry()
            self.img_entry.set_placeholder_text("留空则纯黑遮罩，或选择本地图片 (PNG/JPG/BMP/WebP)")
            self.img_entry.set_text(self.cfg.get("image_path", ""))
            self.img_entry.connect("changed", lambda *_: self._update_image_preview())
            img_row.pack_start(self.img_entry, True, True, 0)

            btn_pick = Gtk.Button(label="选择图片...")
            btn_pick.connect("clicked", self._on_pick_image)
            img_row.pack_start(btn_pick, False, False, 0)

            btn_clear = Gtk.Button(label="清空")
            btn_clear.connect("clicked", lambda *_: self.img_entry.set_text(""))
            img_row.pack_start(btn_clear, False, False, 0)
            self.img_section.pack_start(img_row, False, False, 0)

            fit_row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=10)
            fit_row.pack_start(Gtk.Label(label="图片适配方式："), False, False, 0)
            self.fit_combo = Gtk.ComboBoxText()
            self.fit_combo.append("contain", "保持比例完整显示（黑边）")
            self.fit_combo.append("cover", "保持比例铺满裁剪")
            self.fit_combo.append("stretch", "拉伸铺满全屏")
            self.fit_combo.set_active_id(self.cfg.get("fit_mode", "contain"))
            fit_row.pack_start(self.fit_combo, False, False, 0)

            self.preview_img = Gtk.Image()
            fit_row.pack_end(self.preview_img, False, False, 0)
            self.img_section.pack_start(fit_row, False, False, 0)
            disp_box.pack_start(self.img_section, False, False, 0)

            # 3. 本机键鼠与退出方式设置
            frame_unlock = Gtk.Frame(label=" 2. 本机键鼠接管与退出方式 ")
            ul_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=8)
            ul_box.set_border_width(10)
            frame_unlock.add(ul_box)
            body.pack_start(frame_unlock, False, False, 0)

            chk_row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=16)
            self.chk_mouse = Gtk.CheckButton(label="禁用本机物理鼠标")
            self.chk_mouse.set_active(bool(self.cfg.get("block_mouse", True)))
            self.chk_mouse.connect("toggled", lambda *_: self._update_hints())
            self.chk_kbd = Gtk.CheckButton(label="接管本机物理键盘（拦截桌面输入）")
            self.chk_kbd.set_active(bool(self.cfg.get("block_keyboard", True)))
            self.chk_kbd.connect("toggled", self._on_kbd_toggle)
            chk_row.pack_start(self.chk_mouse, False, False, 0)
            chk_row.pack_start(self.chk_kbd, False, False, 0)
            ul_box.pack_start(chk_row, False, False, 0)

            # 退出方式 1：输入指令 + Enter
            self.unlock_methods_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=6)
            cmd_row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
            self.chk_unlock_cmd = Gtk.CheckButton(label="方式 A：输入指令后按 Enter 退出")
            self.chk_unlock_cmd.set_active(bool(self.cfg.get("unlock_by_cmd", True)))
            self.chk_unlock_cmd.connect("toggled", lambda *_: self._update_unlock_widgets())
            cmd_row.pack_start(self.chk_unlock_cmd, False, False, 0)

            self.unlock_entry = Gtk.Entry()
            self.unlock_entry.set_text(self.cfg.get("unlock_cmd", "unlock"))
            self.unlock_entry.set_placeholder_text("例如 unlock")
            cmd_row.pack_start(self.unlock_entry, True, True, 0)

            self.chk_mask = Gtk.CheckButton(label="隐藏")
            self.chk_mask.connect("toggled", lambda w: self.unlock_entry.set_visibility(not w.get_active()))
            cmd_row.pack_start(self.chk_mask, False, False, 0)
            self.unlock_methods_box.pack_start(cmd_row, False, False, 0)

            # 退出方式 2：直接按 ESC
            esc_row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
            self.chk_unlock_esc = Gtk.CheckButton(label="方式 B：直接按本机键盘 ESC 退出")
            self.chk_unlock_esc.set_active(bool(self.cfg.get("unlock_by_esc", True)))
            self.chk_unlock_esc.connect("toggled", lambda *_: self._update_unlock_widgets())
            esc_row.pack_start(self.chk_unlock_esc, False, False, 0)

            esc_row.pack_start(Gtk.Label(label="触发次数："), False, False, 0)
            esc_adj = Gtk.Adjustment(value=int(self.cfg.get("esc_press_count", 1)), lower=1, upper=5, step_increment=1)
            self.esc_spin = Gtk.SpinButton(adjustment=esc_adj, climb_rate=1, digits=0)
            self.esc_spin.set_tooltip_text("1 = 按一次 ESC 立即退出；2 或 3 = 1.8 秒内连按多次防误触")
            esc_row.pack_start(self.esc_spin, False, False, 0)
            esc_row.pack_start(Gtk.Label(label="次（1=单按即退，2~3=连按防误触）"), False, False, 0)
            self.unlock_methods_box.pack_start(esc_row, False, False, 0)
            ul_box.pack_start(self.unlock_methods_box, False, False, 0)

            # 设备明细折叠框
            self.dev_expander = Gtk.Expander(label="查看/筛选本机物理键鼠设备")
            dev_scroll = Gtk.ScrolledWindow()
            dev_scroll.set_min_content_height(115)
            dev_scroll.set_policy(Gtk.PolicyType.AUTOMATIC, Gtk.PolicyType.AUTOMATIC)
            self.dev_list_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=3)
            self.dev_list_box.set_border_width(6)
            dev_scroll.add(self.dev_list_box)
            self.dev_expander.add(dev_scroll)
            ul_box.pack_start(self.dev_expander, False, False, 0)

            # 4. 自动恢复测试与防锁死保障
            frame_safe = Gtk.Frame(label=" 3. 自动恢复测试与防锁死保障 ")
            safe_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=8)
            safe_box.set_border_width(10)
            frame_safe.add(safe_box)
            body.pack_start(frame_safe, False, False, 0)

            to_row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=6)
            to_row.pack_start(Gtk.Label(label="自动恢复倒计时（秒，0=不限时）："), False, False, 0)
            adj = Gtk.Adjustment(value=int(self.cfg.get("timeout", 15)), lower=0, upper=86400, step_increment=5)
            self.timeout_spin = Gtk.SpinButton(adjustment=adj, climb_rate=1, digits=0)
            to_row.pack_start(self.timeout_spin, False, False, 0)
            for sec, title in [(15, "测试15s"), (30, "测试30s"), (60, "60s"), (0, "不限时")]:
                b = Gtk.Button(label=title)
                b.connect("clicked", lambda _w, s=sec: self.timeout_spin.set_value(s))
                to_row.pack_start(b, False, False, 0)
            safe_box.pack_start(to_row, False, False, 0)

            self.chk_panic = Gtk.CheckButton(
                label="启用紧急防锁死保底：2 秒内连按 5 次 ESC 或 Ctrl+Alt+Backspace 强制解锁（强烈建议保持开启）"
            )
            self.chk_panic.set_active(bool(self.cfg.get("enable_panic_unlock", True)))
            safe_box.pack_start(self.chk_panic, False, False, 0)

            tray_row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=12)
            self.chk_min_tray = Gtk.CheckButton(label="关闭主窗口时最小化到右上角状态栏（程序常驻后台）")
            self.chk_min_tray.set_active(bool(self.cfg.get("minimize_to_tray", True)))
            tray_row.pack_start(self.chk_min_tray, False, False, 0)
            safe_box.pack_start(tray_row, False, False, 0)

            safe_banner = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=6)
            safe_banner.get_style_context().add_class("safe-box")
            lbl_safe = Gtk.Label(xalign=0)
            lbl_safe.set_line_wrap(True)
            lbl_safe.set_markup(
                "🛡️ <b>多重防锁死说明</b>：① 窗口关闭/崩溃时管道断开，0.2 秒内自动恢复显示并释放键鼠；"
                "② 内核级设备锁在进程退出时自动解除；③ RustDesk 远程键鼠始终可用，随时可点右上角红色图标退出。"
            )
            safe_banner.pack_start(lbl_safe, True, True, 0)
            safe_box.pack_start(safe_banner, False, False, 0)

            # 5. 日志区
            frame_log = Gtk.Frame(label=" 运行日志 ")
            log_scroll = Gtk.ScrolledWindow()
            log_scroll.set_min_content_height(105)
            self.log_view = Gtk.TextView()
            self.log_view.set_editable(False)
            self.log_view.set_wrap_mode(Gtk.WrapMode.WORD_CHAR)
            self.log_buf = self.log_view.get_buffer()
            log_scroll.add(self.log_view)
            frame_log.add(log_scroll)
            body.pack_start(frame_log, True, True, 0)

            # 6. 底部固定主操作栏
            btn_row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
            self.btn_toggle = Gtk.Button(label="🛡️ 开启隐私模式")
            self.btn_toggle.get_style_context().add_class("btn-start")
            self.btn_toggle.connect("clicked", self._on_toggle_clicked)
            btn_row.pack_start(self.btn_toggle, True, True, 0)

            btn_restore = Gtk.Button(label="🆘 紧急恢复显示")
            btn_restore.connect("clicked", self._on_emergency_restore)
            btn_row.pack_start(btn_restore, False, False, 0)

            btn_save = Gtk.Button(label="💾 保存设置")
            btn_save.connect("clicked", self._on_save_clicked)
            btn_row.pack_start(btn_save, False, False, 0)

            btn_env = Gtk.Button(label="🩺 环境自检")
            btn_env.connect("clicked", self._on_env_check)
            btn_row.pack_start(btn_env, False, False, 0)
            outer.pack_end(btn_row, False, False, 0)

            self._update_mode_sensitivity()
            self._update_unlock_widgets()
            self._update_image_preview()

        def _log(self, msg: str):
            ts = datetime.now().strftime("%H:%M:%S")
            end_iter = self.log_buf.get_end_iter()
            self.log_buf.insert(end_iter, f"[{ts}] {msg}\n")
            mark = self.log_buf.create_mark(None, self.log_buf.get_end_iter(), False)
            self.log_view.scroll_to_mark(mark, 0.0, False, 0.0, 0.0)

        def _check_stale_on_startup(self):
            stale_pid = check_stale_worker_pid()
            if stale_pid:
                self._log(f"⚠️ 检测到上次异常残留的后端进程 PID={stale_pid}，可点击「紧急恢复显示」清理。")

        def _current_mode(self) -> str:
            if self.rb_image.get_active():
                return "image"
            if self.rb_ddc.get_active():
                return "ddc"
            return "xrandr"

        def _on_mode_changed(self, _widget):
            self._update_mode_sensitivity()
            self._update_hints()

        def _on_kbd_toggle(self, _widget):
            self._update_unlock_widgets()
            self._update_hints()

        def _update_mode_sensitivity(self):
            mode = self._current_mode()
            self.img_section.set_sensitive(mode == "image")
            self.ddc_row.set_sensitive(mode == "ddc")
            self.output_combo.set_sensitive(mode in ("xrandr", "image"))

        def _update_unlock_widgets(self):
            kbd_on = self.chk_kbd.get_active()
            self.unlock_methods_box.set_sensitive(kbd_on)
            self.unlock_entry.set_sensitive(kbd_on and self.chk_unlock_cmd.get_active())
            self.chk_mask.set_sensitive(kbd_on and self.chk_unlock_cmd.get_active())
            self.esc_spin.set_sensitive(kbd_on and self.chk_unlock_esc.get_active())

        def _update_image_preview(self):
            path = self.img_entry.get_text().strip()
            if path and Path(path).is_file():
                try:
                    pb = GdkPixbuf.Pixbuf.new_from_file_at_scale(path, 96, 54, True)
                    self.preview_img.set_from_pixbuf(pb)
                    return
                except Exception:
                    pass
            self.preview_img.clear()

        def _on_pick_image(self, _widget):
            dialog = Gtk.FileChooserDialog(
                title="选择要在物理屏展示的图片",
                parent=self,
                action=Gtk.FileChooserAction.OPEN,
            )
            dialog.add_buttons(
                Gtk.STOCK_CANCEL, Gtk.ResponseType.CANCEL,
                Gtk.STOCK_OPEN, Gtk.ResponseType.OK,
            )
            flt = Gtk.FileFilter()
            flt.set_name("图片文件 (PNG/JPG/BMP/WebP)")
            for mime in ("image/png", "image/jpeg", "image/bmp", "image/webp", "image/gif"):
                flt.add_mime_type(mime)
            dialog.add_filter(flt)
            if dialog.run() == Gtk.ResponseType.OK:
                self.img_entry.set_text(dialog.get_filename())
            dialog.destroy()

        def _refresh_all(self):
            self.output_combo.remove_all()
            self.outputs_cache = []
            try:
                self.outputs_cache = get_xrandr_outputs(self.env)
                for name, is_prim, w, h, x, y in self.outputs_cache:
                    tag = " [主屏]" if is_prim else ""
                    self.output_combo.append(name, f"{name}  ({w}x{h}+{x}+{y}){tag}")
                if len(self.outputs_cache) > 1:
                    self.output_combo.append("all", "全部显示器 (all)")
                saved_out = self.cfg.get("output", "")
                if saved_out and self.output_combo.set_active_id(saved_out):
                    pass
                elif self.outputs_cache:
                    prim = [o[0] for o in self.outputs_cache if o[1]]
                    self.output_combo.set_active_id(prim[0] if prim else self.outputs_cache[0][0])
            except Exception as e:
                self._log(f"读取 xrandr 显示器失败：{e}")

            for child in self.dev_list_box.get_children():
                self.dev_list_box.remove(child)
            self.mouse_checks.clear()
            self.kbd_checks.clear()

            mice, kbds = find_physical_input_devices()
            lbl_m = Gtk.Label(xalign=0)
            lbl_m.set_markup(f"<b>物理鼠标 ({len(mice)})：</b>")
            self.dev_list_box.pack_start(lbl_m, False, False, 0)
            for path, name, phys, tag in mice:
                cb = Gtk.CheckButton(label=f"{path}  |  {name}  [{tag}]")
                cb.set_tooltip_text(f"物理路径：{phys}")
                cb.set_active(True)
                self.dev_list_box.pack_start(cb, False, False, 0)
                self.mouse_checks.append((path, cb))

            lbl_k = Gtk.Label(xalign=0)
            lbl_k.set_markup(f"<b>物理键盘 ({len(kbds)})：</b>")
            self.dev_list_box.pack_start(lbl_k, False, False, 4)
            for path, name, phys, tag in kbds:
                cb = Gtk.CheckButton(label=f"{path}  |  {name}  [{tag}]")
                cb.set_tooltip_text(f"物理路径：{phys}")
                cb.set_active(True)
                self.dev_list_box.pack_start(cb, False, False, 0)
                self.kbd_checks.append((path, cb))

            self.dev_list_box.show_all()
            self.dev_expander.set_label(
                f"查看/筛选本机物理键鼠设备（鼠标 {len(mice)} 个 / 键盘 {len(kbds)} 个）"
            )
            self._update_hints()
            self._log(f"自动扫描完成：检测到 {len(self.outputs_cache)} 块显示器、{len(mice)} 个鼠标、{len(kbds)} 个键盘。")

        def _selected_devices(self):
            mice = [p for p, cb in self.mouse_checks if cb.get_active()] if self.chk_mouse.get_active() else []
            kbds = [p for p, cb in self.kbd_checks if cb.get_active()] if self.chk_kbd.get_active() else []
            return mice, kbds

        def _update_hints(self):
            hints = []
            mice, kbds = self._selected_devices()
            need_devs = mice + kbds
            if need_devs and not can_access_input_devices(need_devs):
                hints.append(
                    "当前用户不在 input 组：开启时将自动弹出系统授权框 (pkexec)；"
                    "如需永久免密，可运行 sudo usermod -aG input $USER 后重新登录。"
                )
            if self._current_mode() == "image" and len(self.outputs_cache) <= 1:
                hints.append(
                    "当前仅检测到 1 块显示器：图片遮罩会同时被 RustDesk 截获。"
                    "若需「物理屏看图片 + 远程看真实桌面」，请接入虚拟屏/显卡欺骗器，或改用 xrandr / ddc 黑屏模式。"
                )
            if hints:
                self.hint_label.set_text("⚠️ " + "\n⚠️ ".join(hints))
                self.hint_box.show()
            else:
                self.hint_box.hide()

        def _collect_config(self) -> dict:
            return {
                "mode": self._current_mode(),
                "output": self.output_combo.get_active_id() or "",
                "image_path": self.img_entry.get_text().strip(),
                "fit_mode": self.fit_combo.get_active_id() or "contain",
                "ddc_action": self.ddc_action_combo.get_active_id() or "power",
                "ddc_display": self.cfg.get("ddc_display", ""),
                "unlock_by_cmd": self.chk_unlock_cmd.get_active(),
                "unlock_cmd": self.unlock_entry.get_text(),
                "unlock_by_esc": self.chk_unlock_esc.get_active(),
                "esc_press_count": int(self.esc_spin.get_value()),
                "enable_panic_unlock": self.chk_panic.get_active(),
                "timeout": int(self.timeout_spin.get_value()),
                "block_mouse": self.chk_mouse.get_active(),
                "block_keyboard": self.chk_kbd.get_active(),
                "minimize_to_tray": self.chk_min_tray.get_active(),
                "has_passed_test": self.cfg.get("has_passed_test", False),
            }

        def _on_save_clicked(self, _widget):
            self.cfg = self._collect_config()
            save_config(self.cfg)
            self._log(f"配置已保存到 {config_path_for_display()}")

        def _on_emergency_restore(self, _widget):
            if self.privacy_active or self.worker_proc is not None:
                self._stop_privacy()
            msgs = emergency_restore_displays(self.env)
            for m in msgs:
                self._log(f"[紧急恢复] {m}")
            self._notify("隐私屏助手", "已执行紧急恢复所有显示器。")

        def _on_env_check(self, _widget):
            mice, kbds = find_physical_input_devices()
            all_devs = [p for p, _, _, _ in mice] + [p for p, _, _, _ in kbds]
            lines = [
                f"Python：{sys.version.split()[0]}",
                f"会话类型：{os.environ.get('XDG_SESSION_TYPE', '未知')} (DISPLAY={self.env.get('DISPLAY')})",
                f"xrandr：{shutil.which('xrandr') or '未安装'}",
                f"ddcutil：{shutil.which('ddcutil') or '未安装'}",
                f"pkexec：{shutil.which('pkexec') or '未安装'}",
                f"右上角状态栏图标 (AyatanaAppIndicator3)：{'已启用' if self.indicator else '未启用'}",
                f"当前已激活显示器：{len(self.outputs_cache)} 块",
                f"输入设备直读权限：{'已具备（免密）' if can_access_input_devices(all_devs) else '未加入 input 组（启动时弹窗授权）'}",
            ]
            dlg = Gtk.MessageDialog(
                transient_for=self,
                flags=0,
                message_type=Gtk.MessageType.INFO,
                buttons=Gtk.ButtonsType.OK,
                text="本机作为被控端的环境自检结果",
            )
            dlg.format_secondary_text("\n".join(lines))
            dlg.run()
            dlg.destroy()

        def _show_error(self, title: str, detail: str):
            dlg = Gtk.MessageDialog(
                transient_for=self,
                flags=0,
                message_type=Gtk.MessageType.ERROR,
                buttons=Gtk.ButtonsType.OK,
                text=title,
            )
            dlg.format_secondary_text(detail)
            dlg.run()
            dlg.destroy()

        def _set_controls_locked(self, locked: bool):
            for w in (
                self.rb_xrandr, self.rb_image, self.rb_ddc,
                self.output_combo, self.ddc_row, self.img_section,
                self.chk_mouse, self.chk_kbd, self.unlock_methods_box,
                self.timeout_spin, self.chk_panic,
            ):
                w.set_sensitive(not locked)
            if not locked:
                self._update_mode_sensitivity()
                self._update_unlock_widgets()
                if not shutil.which("ddcutil"):
                    self.rb_ddc.set_sensitive(False)

        def _format_unlock_summary(self, cfg: dict) -> str:
            parts = []
            if cfg["block_keyboard"]:
                if cfg["unlock_by_cmd"] and cfg["unlock_cmd"]:
                    parts.append("输入退出指令后按 Enter")
                if cfg["unlock_by_esc"]:
                    n = cfg["esc_press_count"]
                    parts.append("按 ESC" if n == 1 else f"连按 {n} 次 ESC")
            if not parts:
                parts.append("远程点击退出")
            return " 或 ".join(parts)

        def _on_toggle_clicked(self, _widget):
            if self.privacy_active or self.worker_proc is not None:
                self._stop_privacy()
            else:
                self._start_privacy()

        def _start_privacy(self):
            cfg = self._collect_config()

            # ---- 防锁死强校验 ----
            if cfg["block_keyboard"]:
                if not cfg["unlock_by_cmd"] and not cfg["unlock_by_esc"]:
                    if not cfg["enable_panic_unlock"] and cfg["timeout"] <= 0:
                        self._show_error(
                            "防锁死拦截：未配置任何本机退出方式",
                            "您接管了本机物理键盘，但未开启「指令+Enter」「ESC退出」「紧急保底」或「自动超时」。\n"
                            "请至少开启一种本机退出方式！",
                        )
                        return
                if cfg["unlock_by_cmd"] and not cfg["unlock_cmd"]:
                    self._show_error("退出指令不能为空", "您勾选了「输入指令后按 Enter 退出」，请填写退出指令内容（如 unlock）。")
                    return

            if cfg["mode"] == "image" and cfg["image_path"] and not Path(cfg["image_path"]).is_file():
                self._show_error("图片路径无效", f"找不到文件：{cfg['image_path']}")
                return

            # 单屏防误触拦截：单屏下 image 遮罩会同时盖住 RustDesk 画面并阻挡点击
            if cfg["mode"] == "image" and (len(self.outputs_cache) <= 1 or cfg["output"] == "all"):
                dlg = Gtk.MessageDialog(
                    transient_for=self,
                    flags=0,
                    message_type=Gtk.MessageType.WARNING,
                    text="单屏（或遮蔽全部屏幕）无法使用「物理屏显示图片」",
                )
                dlg.format_secondary_text(
                    "Linux X11 下同一块屏幕的显存与 RustDesk 共享：在唯一的屏幕上全屏盖图后，\n"
                    "远程控制端也会被图片挡住且无法点击操作。\n\n"
                    "• 若当前只有 1 块显示器：请改用「X11 黑屏 (xrandr)」或「硬件熄屏 (ddcutil)」，\n"
                    "  物理屏变黑而远程端仍可正常看到并操作真实桌面。\n"
                    "• 若需要「物理屏显示特定图片 + 远程看真实桌面」：请先给空闲显卡口插一个\n"
                    "  HDMI/DP 显卡欺骗器（或启用第 2 块虚拟屏），再仅遮蔽物理屏并让 RustDesk 切到第 2 屏。"
                )
                dlg.add_buttons("改用 X11 黑屏 (xrandr)", 1)
                if shutil.which("ddcutil"):
                    dlg.add_buttons("改用硬件熄屏 (ddcutil)", 2)
                dlg.add_buttons("取消", Gtk.ResponseType.CANCEL)
                resp = dlg.run()
                dlg.destroy()
                if resp == 1:
                    self.rb_xrandr.set_active(True)
                    cfg["mode"] = "xrandr"
                elif resp == 2:
                    self.rb_ddc.set_active(True)
                    cfg["mode"] = "ddc"
                else:
                    return

            mice, kbds = self._selected_devices()
            if cfg["block_keyboard"] and not kbds and cfg["timeout"] == 0:
                dlg = Gtk.MessageDialog(
                    transient_for=self,
                    flags=0,
                    message_type=Gtk.MessageType.WARNING,
                    buttons=Gtk.ButtonsType.YES_NO,
                    text="未选中任何本机物理键盘",
                )
                dlg.format_secondary_text(
                    "当前未选中物理键盘且未设置自动恢复超时，开启后本机将无法通过键盘退出（只能通过远程点击退出）。\n"
                    "是否仍要继续开启？"
                )
                resp = dlg.run()
                dlg.destroy()
                if resp != Gtk.ResponseType.YES:
                    return

            # 首次直接选“不限时”时给予防锁死安全测试引导
            if cfg["timeout"] == 0 and not cfg.get("has_passed_test", False):
                dlg = Gtk.MessageDialog(
                    transient_for=self,
                    flags=0,
                    message_type=Gtk.MessageType.QUESTION,
                    text="防锁死建议：首次使用推荐先进行 15 秒安全测试",
                )
                dlg.format_secondary_text(
                    "检测到您尚未完成过一次自动恢复测试。\n"
                    "建议先用 15 秒自动恢复试跑一次，确认您的外接屏和本机解锁方式均正常。"
                )
                dlg.add_buttons(
                    "先用 15 秒安全测试（推荐）", 1,
                    "直接不限时开启", 2,
                    "取消", Gtk.ResponseType.CANCEL,
                )
                resp = dlg.run()
                dlg.destroy()
                if resp == 1:
                    cfg["timeout"] = 15
                    self.timeout_spin.set_value(15)
                elif resp != 2:
                    return

            save_config(cfg)

            need_root = (
                (cfg["mode"] == "ddc")
                or (bool(mice or kbds) and not can_access_input_devices(mice + kbds))
            )

            script_path = str(Path(__file__).resolve())
            worker_args = [
                sys.executable, script_path, "--worker",
                "--mode", cfg["mode"],
                "--output", cfg["output"],
                "--ddc-action", cfg["ddc_action"],
                "--esc-press-count", str(cfg["esc_press_count"]),
                "--timeout", str(cfg["timeout"]),
            ]
            unlock_file = ""
            try:
                runtime_dir = os.environ.get("XDG_RUNTIME_DIR") or "/dev/shm"
                fd, unlock_file = tempfile.mkstemp(prefix="psa-", dir=runtime_dir)
                os.fchmod(fd, 0o600)
                os.write(fd, cfg["unlock_cmd"].encode("utf-8"))
                os.close(fd)
            except OSError:
                unlock_file = ""
            if unlock_file:
                worker_args += ["--unlock-file", unlock_file]
            if cfg["unlock_by_cmd"]:
                worker_args.append("--unlock-by-cmd")
            if cfg["unlock_by_esc"]:
                worker_args.append("--unlock-by-esc")
            if cfg["enable_panic_unlock"]:
                worker_args.append("--enable-panic-unlock")
            if cfg["ddc_display"]:
                worker_args += ["--ddc-display", cfg["ddc_display"]]
            for m in mice:
                worker_args += ["--mouse-dev", m]
            for k in kbds:
                worker_args += ["--kbd-dev", k]

            if need_root:
                if not shutil.which("pkexec"):
                    self._show_error("需要管理员权限", "当前无权读取输入设备且未找到 pkexec，请用 sudo -E 运行。")
                    return
                cmd = [
                    "pkexec", "env",
                    f"DISPLAY={self.env.get('DISPLAY', ':0')}",
                    f"XAUTHORITY={self.env.get('XAUTHORITY', '')}",
                ] + worker_args
                self._log("正在通过系统授权框 (pkexec) 启动隐私屏后端...")
            else:
                cmd = worker_args
                self._log("正在启动隐私屏后端...")

            self._set_controls_locked(True)
            self.btn_toggle.set_label("⏳ 正在启动...")
            self.btn_toggle.set_sensitive(False)

            try:
                self.worker_proc = subprocess.Popen(
                    cmd,
                    stdin=subprocess.PIPE,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.PIPE,
                    env=self.env,
                    text=True,
                    bufsize=1,
                )
            except Exception as e:
                if unlock_file:
                    try:
                        os.unlink(unlock_file)
                    except OSError:
                        pass
                self._log(f"启动后端失败：{e}")
                self._reset_to_idle()
                return

            def _reap_unlock_file(path, proc):
                if not path:
                    return
                try:
                    proc.wait()
                except Exception:
                    pass
                try:
                    os.unlink(path)
                except OSError:
                    pass

            threading.Thread(
                target=_reap_unlock_file,
                args=(unlock_file, self.worker_proc),
                daemon=True,
            ).start()

            self.active_timeout = cfg["timeout"]
            self._pending_cfg = cfg
            threading.Thread(target=self._read_worker_stdout, args=(self.worker_proc,), daemon=True).start()
            threading.Thread(target=self._read_worker_stderr, args=(self.worker_proc,), daemon=True).start()

        def _read_worker_stdout(self, proc):
            try:
                for line in proc.stdout:
                    line = line.strip()
                    if not line:
                        continue
                    try:
                        ev = json.loads(line)
                    except json.JSONDecodeError:
                        GLib.idle_add(self._log, line)
                        continue
                    GLib.idle_add(self._handle_worker_event, ev)
            finally:
                rc = proc.wait()
                GLib.idle_add(self._on_worker_exit, proc, rc)

        def _read_worker_stderr(self, proc):
            for line in proc.stderr:
                line = line.strip()
                if line:
                    GLib.idle_add(self._log, f"[stderr] {line}")

        def _handle_worker_event(self, ev: dict):
            etype = ev.get("type")
            if etype == "log":
                self._log(ev.get("msg", ""))
            elif etype == "error":
                self._log(f"[错误] {ev.get('msg', '')}")
                self._show_error("隐私模式启动/运行出错", ev.get("msg", "未知错误"))
            elif etype == "ready":
                self.privacy_active = True
                self.started_at = time.monotonic()
                cfg = self._pending_cfg
                if cfg["mode"] == "image":
                    self._open_cover_windows(cfg)

                unlock_desc = self._format_unlock_summary(cfg)
                self.status_box.get_style_context().remove_class("status-idle")
                self.status_box.get_style_context().add_class("status-active")
                self.status_label.set_markup(
                    f"<b>🛡️ 隐私模式运行中</b> — 退出方式：{GLib.markup_escape_text(unlock_desc)}"
                )
                self.btn_toggle.get_style_context().remove_class("btn-start")
                self.btn_toggle.get_style_context().add_class("btn-stop")
                self.btn_toggle.set_label("🔓 退出隐私模式")
                self.btn_toggle.set_sensitive(True)

                init_tray_lbl = f"隐私 {self.active_timeout}s" if self.active_timeout > 0 else "隐私中"
                self._update_tray_state(active=True, label_text=init_tray_lbl)
                self._notify("隐私模式已开启", f"退出方式：{unlock_desc}，或点击右上角红色图标退出。")

            elif etype == "stopped":
                reason = ev.get("reason", "")
                reason_map = {
                    "local_cmd": "本机键盘指令 + Enter",
                    "local_esc": "本机键盘 ESC",
                    "panic_esc5": "紧急保底（5 次 ESC）",
                    "panic_chord": "紧急保底（Ctrl+Alt+Backspace）",
                    "gui_stop": "远程 GUI / 托盘按钮",
                    "timeout": "安全倒计时自动恢复",
                    "gui_closed": "程序退出",
                    "signal": "系统终止信号",
                }
                desc = reason_map.get(reason, reason)
                self._log(f"隐私模式已安全退出（来源：{desc}）。")
                if not self.cfg.get("has_passed_test"):
                    self.cfg["has_passed_test"] = True
                    save_config(self.cfg)
                if not self.quitting:
                    self._notify("隐私模式已退出", f"物理显示器与本机键鼠已恢复（{desc}）。")

        def _open_cover_windows(self, cfg: dict):
            self._close_cover_windows()
            try:
                all_outs = get_xrandr_outputs(self.env)
                targets = pick_target_outputs(all_outs, cfg["output"])
                for name, _, w, h, x, y in targets:
                    cw = CoverWindow(w, h, x, y, cfg["image_path"], cfg["fit_mode"])
                    self.cover_windows.append(cw)
                    self._log(f"已在物理屏 {name} ({w}x{h}+{x}+{y}) 上打开全屏遮罩。")
            except Exception as e:
                self._log(f"[错误] 打开图片遮罩窗口失败：{e}")

        def _close_cover_windows(self):
            for cw in self.cover_windows:
                try:
                    cw.close_cover()
                except Exception:
                    pass
            self.cover_windows.clear()

        def _stop_privacy(self):
            self._close_cover_windows()
            proc = self.worker_proc
            if proc is not None and proc.poll() is None:
                self._log("正在请求后端恢复显示并释放物理键鼠...")
                try:
                    if proc.stdin:
                        proc.stdin.write("STOP\n")
                        proc.stdin.flush()
                        proc.stdin.close()
                except Exception:
                    try:
                        proc.terminate()
                    except Exception:
                        pass

        def _on_worker_exit(self, proc, rc: int):
            if proc is not self.worker_proc:
                return
            if not self.privacy_active and rc in (126, 127):
                self._log("已取消系统管理员授权。")
            elif not self.privacy_active and rc != 0:
                self._log(f"后端异常退出（退出码 {rc}）。")
            self._reset_to_idle()

        def _reset_to_idle(self):
            self._close_cover_windows()
            self.worker_proc = None
            self.privacy_active = False
            self.started_at = None
            self.timer_label.set_text("")
            self.status_box.get_style_context().remove_class("status-active")
            self.status_box.get_style_context().add_class("status-idle")
            self.status_label.set_markup("<b>⚪ 待机中</b> — 物理显示器与本机键鼠处于正常状态")
            self.btn_toggle.get_style_context().remove_class("btn-stop")
            self.btn_toggle.get_style_context().add_class("btn-start")
            self.btn_toggle.set_label("🛡️ 开启隐私模式")
            self.btn_toggle.set_sensitive(True)
            self._set_controls_locked(False)
            self._update_tray_state(active=False, label_text="")

        def _tick_timer(self):
            if self.privacy_active and self.started_at is not None:
                elapsed = int(time.monotonic() - self.started_at)
                if self.active_timeout > 0:
                    remain = max(0, self.active_timeout - elapsed)
                    self.timer_label.set_text(f"剩余 {remain}s")
                    self._update_tray_state(active=True, label_text=f"隐私 {remain}s")
                else:
                    mins, secs = divmod(elapsed, 60)
                    self.timer_label.set_text(f"已运行 {mins:02d}:{secs:02d}")
                    self._update_tray_state(active=True, label_text="隐私中")
            return True

        def _on_window_delete(self, _widget, _event):
            # 若启用最小化到右上角托盘且托盘可用，则隐藏主窗口保持后台运行
            if not self.quitting and self.indicator is not None and self.chk_min_tray.get_active():
                self.hide()
                state_txt = "隐私模式仍在运行中，可点击右上角红色图标随时退出。" if self.privacy_active else "程序已最小化到右上角状态栏，可随时点击图标唤出。"
                self._notify("隐私屏助手已转入后台", state_txt)
                return True  # 阻止销毁窗口
            self._quit_application()
            return False

        def _quit_application(self):
            self.quitting = True
            if self.worker_proc is not None and self.worker_proc.poll() is None:
                self._stop_privacy()
                try:
                    self.worker_proc.wait(timeout=3)
                except subprocess.TimeoutExpired:
                    pass
            self._close_cover_windows()
            self.app.quit()

    class PrivacyGuardApp(Gtk.Application):
        def __init__(self):
            super().__init__(
                application_id="io.github.xieywei.privacy-screen-assistant",
                flags=Gio.ApplicationFlags.FLAGS_NONE,
            )
            self.win = None

        def do_activate(self):
            if self.win is None:
                self.win = PrivacyGuardWindow(self)
                self.win.show_all()
                self.win._update_hints()
            else:
                self.win.present()

    app = PrivacyGuardApp()
    sys.exit(app.run([]))


def main():
    parser = argparse.ArgumentParser(description="隐私屏助手 (Linux X11 + RustDesk)")
    parser.add_argument("--emergency-restore", action="store_true",
                        help="紧急恢复所有 X11 显示器亮度并尝试终止残留隐私屏进程")
    parser.add_argument("--worker", action="store_true", help=argparse.SUPPRESS)
    parser.add_argument("--mode", choices=["xrandr", "ddc", "image"], default="xrandr", help=argparse.SUPPRESS)
    parser.add_argument("--output", default="", help=argparse.SUPPRESS)
    parser.add_argument("--ddc-action", choices=["power", "brightness"], default="power", help=argparse.SUPPRESS)
    parser.add_argument("--ddc-display", default="", help=argparse.SUPPRESS)
    parser.add_argument("--unlock-by-cmd", action="store_true", help=argparse.SUPPRESS)
    parser.add_argument("--unlock-cmd", default="unlock", help=argparse.SUPPRESS)
    parser.add_argument("--unlock-file", default="", help=argparse.SUPPRESS)
    parser.add_argument("--unlock-by-esc", action="store_true", help=argparse.SUPPRESS)
    parser.add_argument("--esc-press-count", type=int, default=1, help=argparse.SUPPRESS)
    parser.add_argument("--enable-panic-unlock", action="store_true", help=argparse.SUPPRESS)
    parser.add_argument("--timeout", type=int, default=0, help=argparse.SUPPRESS)
    parser.add_argument("--mouse-dev", action="append", default=[], help=argparse.SUPPRESS)
    parser.add_argument("--kbd-dev", action="append", default=[], help=argparse.SUPPRESS)
    args = parser.parse_args()

    if args.emergency_restore:
        for line in emergency_restore_displays():
            print(line)
        return

    if args.worker:
        sys.exit(run_worker(args))
    else:
        launch_gui()


if __name__ == "__main__":
    main()
