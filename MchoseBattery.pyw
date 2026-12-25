"""迈从 MCHOSE G87 V2 无线键盘电量托盘监控

协议（逆向自官方网页驱动 / 客户端）：
  通道   usagePage 1 / usage 0，interface 1，reportId 0，65 字节写入
  请求   00 55 05 00 38 38 00 00 00 + 56 字节 0
  响应   AA 05 ...  ->  第 40 字节 = 电量百分比
"""

import ctypes
import json
import os
import sys
import threading
import time
import winreg
from datetime import datetime

import hid
import pystray
from PIL import Image, ImageDraw, ImageFont

VID = 0x3837
PID = 0x3033
DEVICE_NAME = "迈从 G87 V2"
# 12 月固件把电量挪到 0x8038 块；旧固件在 0x0038 块，按顺序尝试
READ_ADDRS = (0x8038, 0x0038)

APP_DIR = os.path.join(os.environ.get("APPDATA", os.path.expanduser("~")), "MchoseBattery")
CFG_PATH = os.path.join(APP_DIR, "config.json")
RUN_KEY = r"Software\Microsoft\Windows\CurrentVersion\Run"
RUN_NAME = "MchoseBattery"

DEFAULT_CFG = {"interval_min": 10, "autostart": False, "low_threshold": 20}
INTERVAL_CHOICES = [1, 5, 10, 15, 30, 60]

cfg = dict(DEFAULT_CFG)
state = {"pct": None, "updated": None, "low_notified": False}
wake = threading.Event()
stop = threading.Event()


# ---------------- 配置 ----------------
def load_cfg():
    global cfg
    try:
        with open(CFG_PATH, "r", encoding="utf-8") as f:
            cfg.update(json.load(f))
    except Exception:
        pass


def save_cfg():
    try:
        os.makedirs(APP_DIR, exist_ok=True)
        with open(CFG_PATH, "w", encoding="utf-8") as f:
            json.dump(cfg, f, ensure_ascii=False, indent=2)
    except Exception:
        pass


LOG_PATH = os.path.join(APP_DIR, "debug.log")


def dlog(msg):
    """滚动写入诊断日志，单文件上限 200KB。"""
    try:
        os.makedirs(APP_DIR, exist_ok=True)
        if os.path.exists(LOG_PATH) and os.path.getsize(LOG_PATH) > 200_000:
            os.replace(LOG_PATH, LOG_PATH + ".old")
        with open(LOG_PATH, "a", encoding="utf-8") as f:
            f.write(f"{datetime.now():%m-%d %H:%M:%S} {msg}\n")
    except Exception:
        pass


# ---------------- 开机自启 ----------------
def autostart_command():
    if getattr(sys, "frozen", False):
        return f'"{os.path.normpath(sys.executable)}"'
    pyw = sys.executable
    if pyw.lower().endswith("python.exe"):
        pyw = pyw[:-10] + "pythonw.exe"
    return f'"{os.path.normpath(pyw)}" "{os.path.normpath(os.path.abspath(__file__))}"'


def apply_autostart(on):
    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, RUN_KEY, 0, winreg.KEY_SET_VALUE) as k:
            if on:
                cmd = autostart_command()
                winreg.SetValueEx(k, RUN_NAME, 0, winreg.REG_SZ, cmd)
                dlog(f"开机自启已写入: {cmd}")
            else:
                try:
                    winreg.DeleteValue(k, RUN_NAME)
                    dlog("开机自启已移除")
                except FileNotFoundError:
                    pass
    except Exception as e:
        dlog(f"开机自启写入失败: {e!r}")


# ---------------- HID 读数 ----------------
def read_battery():
    """返回 0-100 的整数，失败返回 None。"""
    try:
        for d in hid.enumerate(VID, PID):
            if d.get("usage_page") == 1 and d.get("interface_number") == 1:
                dev = hid.device()
                try:
                    dev.open_path(d["path"])
                    for addr in READ_ADDRS:
                        a = [addr & 0xFF, (addr >> 8) & 0xFF, (addr >> 16) & 0xFF, (addr >> 24) & 0xFF]
                        crc = sum(a) & 0xFF
                        pkt = [0x00, 0x55, 0x05, 0x00, crc] + a + [0] * 56
                        dev.write(pkt)
                        deadline = time.time() + 1.2
                        while time.time() < deadline:
                            r = dev.read(64, 250)
                            if (r and len(r) >= 41 and r[0] == 0xAA and r[1] == 0x05
                                    and list(r[4:8]) == a):
                                val = r[40]
                                if 0 <= val <= 100:
                                    return val
                                break
                finally:
                    dev.close()
                dlog("读电量: 设备已找到但没有收到 AA 05 响应帧")
                return None
    except Exception as e:
        dlog(f"读电量异常: {e!r}")
        return None
    dlog("读电量: 未枚举到目标接口（设备未连接？）")
    return None


# ---------------- 图标 ----------------
def taskbar_is_light():
    try:
        with winreg.OpenKey(
            winreg.HKEY_CURRENT_USER,
            r"Software\Microsoft\Windows\CurrentVersion\Themes\Personalize",
        ) as k:
            v, _ = winreg.QueryValueEx(k, "SystemUsesLightTheme")
            return bool(v)
    except Exception:
        return False


def _load_font(size):
    windir = os.environ.get("WINDIR", r"C:\Windows")
    for name in ("seguibl.ttf", "segoeuib.ttf", "arialbd.ttf", "tahomabd.ttf"):
        p = os.path.join(windir, "Fonts", name)
        if os.path.exists(p):
            try:
                return ImageFont.truetype(p, size)
            except Exception:
                pass
    return ImageFont.load_default()


def _fit_font(dr, text, box_w, box_h, stroke):
    size = 62
    while size > 9:
        f = _load_font(size)
        b = dr.textbbox((0, 0), text, font=f, stroke_width=stroke)
        if (b[2] - b[0]) <= box_w and (b[3] - b[1]) <= box_h:
            return f
        size -= 2
    return _load_font(10)


def make_icon(pct):
    """直接在图标上画电量数字，低电量时整组变红。"""
    size = 64
    img = Image.new("RGBA", (size, size), (0, 0, 0, 0))
    dr = ImageDraw.Draw(img)

    light_taskbar = taskbar_is_light()
    main = (24, 24, 27, 255) if light_taskbar else (252, 252, 252, 255)

    if pct is None:
        text, fill = "--", main
    else:
        text = str(pct)
        if pct <= cfg["low_threshold"]:
            fill = (206, 38, 38, 255)
        elif pct <= cfg["low_threshold"] + 15:
            fill = (186, 108, 0, 255)
        else:
            fill = main

    font = _fit_font(dr, text, 62, 58, 0)
    dr.text((size / 2, size / 2 + 1), text, font=font, fill=fill, anchor="mm")
    return img


def tooltip():
    p = state["pct"]
    if p is None:
        return f"{DEVICE_NAME} — 未连接"
    t = state["updated"]
    suffix = f"（{t.strftime('%H:%M')} 更新）" if t else ""
    return f"{DEVICE_NAME} — {p}%{suffix}"


UI_MSG = 0x8000 + 1  # WM_APP+1：把 UI 更新投递回托盘消息线程


def refresh_ui():
    try:
        icon.icon = make_icon(state["pct"])
        icon.title = tooltip()
        # pystray 的 win32 后端会缓存菜单句柄，动态文字只在重建时求值，
        # 所以每次读数变化都要让菜单失效，否则右键菜单第一行永远是旧值。
        icon.update_menu()
    except Exception as e:
        dlog(f"refresh_ui 失败: {e!r}")


def _on_ui_msg(wparam, lparam):
    """由 pystray 的 _message_handlers 在托盘消息线程里调用。"""
    refresh_ui()
    n = state.pop("pending_notify", None)
    if n:
        try:
            icon.notify(n[0], n[1])
        except Exception as e:
            dlog(f"notify 失败: {e!r}")
    return 0


def post_ui_update():
    """工作线程只读数据，界面改动一律 PostMessage 回主线程做。"""
    try:
        hwnd = getattr(icon, "_hwnd", None)
        if not hwnd:
            dlog("post_ui_update: 窗口句柄尚未就绪")
            return
        u32 = ctypes.windll.user32
        u32.PostMessageW.argtypes = [ctypes.c_void_p, ctypes.c_uint, ctypes.c_void_p, ctypes.c_void_p]
        u32.PostMessageW.restype = ctypes.c_int
        u32.PostMessageW(ctypes.c_void_p(int(hwnd)), UI_MSG, None, None)
    except Exception as e:
        dlog(f"post_ui_update 失败: {e!r}")


# ---------------- 刷新循环 ----------------
def do_refresh():
    pct = read_battery()
    state["pct"] = pct
    state["updated"] = datetime.now()
    dlog(f"refresh -> {pct}")

    if pct is not None:
        if pct <= cfg["low_threshold"]:
            if not state["low_notified"]:
                state["low_notified"] = True
                state["pending_notify"] = (
                    f"键盘剩余电量 {pct}%，该充电了",
                    "迈从 G87 V2 电量偏低",
                )
        elif pct > cfg["low_threshold"] + 5:
            state["low_notified"] = False
    post_ui_update()


def worker():
    while not stop.is_set():
        try:
            do_refresh()
        except Exception as e:
            dlog(f"do_refresh 异常: {e!r}")
        minutes = cfg.get("interval_min", 10)
        timeout = minutes * 60 if minutes else None
        woke = wake.wait(timeout)
        wake.clear()
        if stop.is_set():
            break
        if not woke and timeout is None:
            continue


# ---------------- 菜单动作 ----------------
def on_refresh(icon_, item):
    dlog("点击: 立即刷新")
    wake.set()


def set_interval(m):
    def handler(icon_, item):
        cfg["interval_min"] = m
        save_cfg()
        wake.set()

    return handler


def toggle_autostart(icon_, item):
    cfg["autostart"] = not cfg["autostart"]
    apply_autostart(cfg["autostart"])
    save_cfg()


def set_threshold(v):
    def handler(icon_, item):
        cfg["low_threshold"] = v
        save_cfg()
        refresh_ui()

    return handler


def on_quit(icon_, item):
    stop.set()
    wake.set()
    icon_.stop()


# ---------------- 组装 ----------------
def build_menu():
    interval_items = [
        pystray.MenuItem(
            f"{m} 分钟",
            set_interval(m),
            checked=lambda item, m=m: cfg.get("interval_min") == m,
            radio=True,
        )
        for m in INTERVAL_CHOICES
    ]
    interval_items.append(pystray.MenuItem(
        "关闭自动刷新",
        set_interval(0),
        checked=lambda item: cfg.get("interval_min") == 0,
        radio=True,
    ))

    threshold_items = [
        pystray.MenuItem(
            f"{v}%",
            set_threshold(v),
            checked=lambda item, v=v: cfg.get("low_threshold") == v,
            radio=True,
        )
        for v in (10, 20, 30)
    ]

    return pystray.Menu(
        pystray.MenuItem(lambda item: tooltip(), lambda icon_, item: None, enabled=False),
        pystray.Menu.SEPARATOR,
        pystray.MenuItem("立即刷新", on_refresh, default=True),
        pystray.MenuItem("自动刷新间隔", pystray.Menu(*interval_items)),
        pystray.MenuItem("低电量提醒", pystray.Menu(*threshold_items)),
        pystray.Menu.SEPARATOR,
        pystray.MenuItem("开机自启", toggle_autostart, checked=lambda item: cfg.get("autostart", False)),
        pystray.Menu.SEPARATOR,
        pystray.MenuItem("退出", on_quit),
    )


load_cfg()
apply_autostart(cfg.get("autostart", False))
icon = pystray.Icon("mchose_battery", make_icon(None), f"{DEVICE_NAME} — 读取中…", build_menu())


_SINGLETON_MUTEX = None


def acquire_single_instance():
    """同名互斥量：已有实例则返回 False，避免开机自启的 .pyw 和手动启动的 exe 各占一个图标。"""
    global _SINGLETON_MUTEX
    try:
        k32 = ctypes.WinDLL("kernel32", use_last_error=True)
        k32.CreateMutexW.restype = ctypes.c_void_p
        k32.CreateMutexW.argtypes = [ctypes.c_void_p, ctypes.c_bool, ctypes.c_wchar_p]
        k32.CloseHandle.argtypes = [ctypes.c_void_p]
        h = k32.CreateMutexW(None, False, "Local\\MchoseBatteryTray_SingleInstance")
        if h and ctypes.get_last_error() == 183:  # ERROR_ALREADY_EXISTS
            k32.CloseHandle(h)
            return False
        _SINGLETON_MUTEX = h
        return True
    except Exception as e:
        dlog(f"单实例检测失败(忽略): {e!r}")
        return True


def setup(icon_):
    icon_.visible = True
    try:
        icon_._message_handlers[UI_MSG] = _on_ui_msg
    except Exception as e:
        dlog(f"注册 UI 消息失败: {e!r}")
    dlog(f"启动: frozen={getattr(sys, 'frozen', False)} exe={sys.executable}")
    refresh_ui()
    threading.Thread(target=worker, daemon=True).start()


if __name__ == "__main__":
    if "--selftest" in sys.argv:
        print("battery =", read_battery())
        sys.exit(0)
    if not acquire_single_instance():
        dlog("已有实例在运行，本次启动直接退出")
        sys.exit(0)
    icon.run(setup=setup)
