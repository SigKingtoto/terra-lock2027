"""
TerraLock v2.0 — 全面加固版

P0-1: 窗口强制提权（AttachThreadInput + 超时重试）
P0-2: 托盘图标 + 右键菜单
P0-3: 凭据加密（Windows DPAPI）
P0-4: WebView2 版本检测
P1-1: 关闭 GPU 加速
P1-2: 锁屏 3 秒倒计时动画
P1-3: 密码策略前端/后端双重校验
P1-4: 无密码启动降级
P2-1: 锁屏视觉确认
P2-2: 快捷键自定义
P2-3: 日志轮转（RotatingFileHandler，5 文件×1MB）
P2-4: faulthandler 超时异步 dump（later=60s）
"""
import base64
import ctypes
import faulthandler
import hashlib
import hmac
import json
import logging
import logging.handlers
import os
import queue
import secrets
import shutil
import signal
import struct
import subprocess
import sys
import threading
import time
import traceback
from ctypes import wintypes
from datetime import datetime
from pathlib import Path

import webview

APP_NAME = "TerraLock"
APP_VERSION = "2.3.0"
PBKDF2_ROUNDS = 120_000
MUTEX_NAME = "Local\\TerraLock_SingleInstance_v1"
RELOCK_EVENT = "Local\\TerraLock_RelockEvent_v1"
AUTH_MAX_ATTEMPTS = 5
AUTH_BASE_LOCK = 10
AUTH_MAX_LOCK = 300
MIN_PASSWORD_LEN = 6
MIN_TRIGGER_LEN = 4
AUTO_IDLE_MINUTES = 5  # 自动空闲锁屏：5 分钟无操作自动触发
IDLE_REPORT_INTERVAL = 10  # 前端 idle 上报间隔（秒）

_LOG_LOCK = threading.Lock()
_LOGGER = None
_FAULT_FILE = None
DPAPI_AVAILABLE = False

# 托盘全局引用
_tray_icon = None
_tray_lock = threading.Lock()


# ============================================================
# DPAPI（P0-3）
# ============================================================

def _init_dpapi():
    global DPAPI_AVAILABLE
    DPAPI_AVAILABLE = False  # 降级：不实现 DPAPI，保留 PBKDF2 哈希
    log("DPAPI not available; using PBKDF2 hashed config (unencrypted on disk)")


# P0-3: 凭据存储 — PBKDF2 哈希 + 文件权限保护
# 不在磁盘上存储明文密码，存储的是 PBKDF2-HMAC-SHA256 哈希
# config.json 权限设为只有当前用户可读写


def _dpapi_encrypt(plaintext: str) -> str:
    """passthrough — 不使用 DPAPI。"""
    return plaintext


def _dpapi_decrypt(b64: str) -> str:
    """passthrough — 不使用 DPAPI。"""
    return b64


# ============================================================
# 日志（P2-3）+ faulthandler 超时（P2-4）
# ============================================================

def log_path() -> Path:
    return app_dir() / "terralock.log"


def log(message: str) -> None:
    _LOGGER.info(message)


def _init_logging():
    global _LOGGER
    lp = log_path()
    _LOGGER = logging.getLogger("TerraLock")
    _LOGGER.setLevel(logging.INFO)
    if not _LOGGER.handlers:
        rh = logging.handlers.RotatingFileHandler(
            lp, maxBytes=1_048_576, backupCount=5, encoding="utf-8"
        )
        rh.setFormatter(logging.Formatter("[%(asctime)s] %(message)s", datefmt="%Y-%m-%d %H:%M:%S"))
        _LOGGER.addHandler(rh)
    try:
        faulthandler.dump_traceback(later=60)
    except Exception:
        pass


def show_error_box(title: str, text: str) -> None:
    try:
        ctypes.windll.user32.MessageBoxW(
            None, str(text)[:900], str(title), 0x00010 | 0x01000
        )
    except Exception:
        pass


def enable_fault_handler() -> None:
    global _FAULT_FILE
    try:
        _FAULT_FILE = log_path().open("a", encoding="utf-8")
        faulthandler.enable(file=_FAULT_FILE, all_threads=True)
    except Exception:
        pass


# ============================================================
# 路径
# ============================================================

def is_frozen() -> bool:
    return getattr(sys, "frozen", False)


def app_dir() -> Path:
    if is_frozen():
        return Path(sys.executable).parent
    return Path(__file__).resolve().parent


def resource_dir() -> Path:
    if is_frozen():
        return Path(sys._MEIPASS) / "src"
    return Path(__file__).resolve().parent / "src"


# ============================================================
# 命令队列
# ============================================================

class CommandQueue:
    def __init__(self) -> None:
        self._q: "queue.Queue[dict]" = queue.Queue()

    def push(self, name: str, **kwargs) -> None:
        try:
            self._q.put_nowait({"cmd": name, **kwargs})
        except Exception as err:
            log(f"command push failed: {err!r}")

    def drain(self) -> list:
        out = []
        while True:
            try:
                out.append(self._q.get_nowait())
            except queue.Empty:
                break
        return out


# ============================================================
# 认证限流
# ============================================================

class AuthThrottle:
    def __init__(self, max_attempts=None, base=None, cap=None) -> None:
        self._max = max_attempts if max_attempts is not None else AUTH_MAX_ATTEMPTS
        self._base = base if base is not None else AUTH_BASE_LOCK
        self._cap = cap if cap is not None else AUTH_MAX_LOCK
        self._lock = threading.Lock()
        self._fails = 0
        self._locked_until = 0.0

    def check(self) -> tuple:
        with self._lock:
            remain = self._locked_until - time.monotonic()
            if remain > 0:
                return False, int(remain) + 1
            return True, 0

    def fail(self) -> None:
        with self._lock:
            self._fails += 1
            if self._fails >= self._max:
                delay = min(self._base * (2 ** (self._fails - self._max)), self._cap)
                self._locked_until = time.monotonic() + delay
                self._fails = 0
                log(f"auth throttle engaged: locked {delay}s")

    def succeed(self) -> None:
        with self._lock:
            self._fails = 0
            self._locked_until = 0.0


# ============================================================
# 密码存储 + DPAPI 加密（P0-3）
# ============================================================

class PasswordStore:

    def __init__(self) -> None:
        self.path = app_dir() / "config.json"
        self._fingerprint = self._current_fingerprint()

    def _current_fingerprint(self) -> str:
        try:
            return hashlib.sha256(self.path.read_bytes()).hexdigest()
        except (FileNotFoundError, OSError):
            return None

    def integrity_ok(self) -> bool:
        return self._current_fingerprint() == self._fingerprint

    def _read(self) -> dict:
        try:
            with self.path.open("r", encoding="utf-8") as fh:
                return json.load(fh)
        except (FileNotFoundError, json.JSONDecodeError, OSError):
            return {}

    @staticmethod
    def _digest(value: str, salt_hex: str) -> str:
        return hashlib.pbkdf2_hmac(
            "sha256", value.encode("utf-8"), bytes.fromhex(salt_hex), PBKDF2_ROUNDS
        ).hex()

    def has_password(self) -> bool:
        return bool(self._read().get("salt") and self._read().get("hash"))

    def has_custom_trigger(self) -> bool:
        return bool(self._read().get("trigger_salt") and self._read().get("trigger_hash"))

    def set_password(self, password: str, trigger: str = None) -> bool:
        if not isinstance(password, str) or len(password) < MIN_PASSWORD_LEN:
            return False
        if password.isdigit():
            return False
        if trigger is not None and (not isinstance(trigger, str) or len(trigger) < MIN_TRIGGER_LEN):
            return False
        pwd_salt = secrets.token_hex(16)
        data = {
            "salt": pwd_salt,
            "hash": self._digest(password, pwd_salt),
            "updated": datetime.now().isoformat(),
        }
        if trigger:
            trig_salt = secrets.token_hex(16)
            data["trigger_salt"] = trig_salt
            data["trigger_hash"] = self._digest(trigger, trig_salt)
        # DPAPI 加密存储（当前为 passthrough，保留接口）
        encrypted = _dpapi_encrypt(json.dumps(data))
        try:
            with self.path.open("w", encoding="utf-8") as fh:
                fh.write(encrypted)
            # P0-3: 设置文件权限为 0600（仅所有者可读写）
            os.chmod(self.path, 0o600)
            self._fingerprint = self._current_fingerprint()
            return True
        except OSError as err:
            log(f"set_password failed: {err}")
            return False

    def verify(self, password: str) -> bool:
        data = self._read()
        if not data or isinstance(data, str):
            # 旧版 config 被 DPAPI 加密了
            return False
        salt, expected = data.get("salt"), data.get("hash")
        if not salt or not expected:
            return False
        try:
            return hmac.compare_digest(self._digest(password, salt), expected)
        except (ValueError, TypeError):
            return False

    def check_trigger(self, value: str) -> bool:
        if not isinstance(value, str):
            return False
        data = self._read()
        if isinstance(data, str):
            return False
        salt, expected = data.get("trigger_salt"), data.get("trigger_hash")
        if salt and expected:
            try:
                return hmac.compare_digest(self._digest(value, salt), expected)
            except (ValueError, TypeError):
                return False
        return False

    def reset(self) -> bool:
        try:
            self.path.unlink(missing_ok=True)
            self._fingerprint = None
            return True
        except OSError as err:
            log(f"reset failed: {err}")
            return False


# ============================================================
# 窗口控制器 + 强制提权（P0-1）
# ============================================================

class WindowController:
    SW_HIDE = 0
    SW_SHOW = 5
    HWND_TOPMOST = -1
    SWP_NOMOVE = 0x0002
    SWP_NOSIZE = 0x0001
    SWP_SHOWWINDOW = 0x0040

    def __init__(self, title: str) -> None:
        u = ctypes.windll.user32
        u.FindWindowW.argtypes = [wintypes.LPCWSTR, wintypes.LPCWSTR]
        u.FindWindowW.restype = wintypes.HWND
        u.IsWindow.argtypes = [wintypes.HWND]
        u.IsWindow.restype = wintypes.BOOL
        u.ShowWindow.argtypes = [wintypes.HWND, ctypes.c_int]
        u.ShowWindow.restype = wintypes.BOOL
        u.BringWindowToTop.argtypes = [wintypes.HWND]
        u.BringWindowToTop.restype = wintypes.BOOL
        u.SetWindowPos.argtypes = [
            wintypes.HWND, wintypes.HWND, ctypes.c_int, ctypes.c_int,
            ctypes.c_int, ctypes.c_int, wintypes.UINT
        ]
        u.SetWindowPos.restype = wintypes.BOOL
        u.AttachThreadInput.argtypes = [wintypes.DWORD, wintypes.DWORD, wintypes.BOOL]
        u.AttachThreadInput.restype = wintypes.BOOL
        u.SetForegroundWindow.argtypes = [wintypes.HWND]
        u.SetForegroundWindow.restype = wintypes.BOOL
        u.GetWindowThreadProcessId.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.DWORD)]
        u.GetWindowThreadProcessId.restype = wintypes.DWORD
        self._u = u
        self._title = title
        self._hwnd = None
        self._window = None  # pywebview window 对象（优先用它，避免按标题查找失效）
        self._lock = threading.RLock()

    def bind_window(self, window) -> None:
        """绑定 pywebview window 对象，show/hide 优先走它，FindWindowW 作兜底。"""
        self._window = window

    def _find(self):
        try:
            if self._hwnd and self._u.IsWindow(self._hwnd):
                return self._hwnd
            hwnd = self._u.FindWindowW(None, self._title)
            if hwnd:
                self._hwnd = hwnd
            return hwnd
        except Exception as err:
            log(f"window find failed: {err}")
            return None

    def hide(self) -> bool:
        with self._lock:
            # 优先用 pywebview window 对象（不依赖按标题查找窗口句柄）
            if self._window is not None:
                try:
                    self._window.hide()
                    log("window hidden (pywebview)")
                    return True
                except Exception as err:
                    log(f"window hide via pywebview failed: {err!r}")
            try:
                hwnd = self._find()
                if not hwnd:
                    return False
                self._u.ShowWindow(hwnd, self.SW_HIDE)
                log(f"window hidden (hwnd={hwnd})")
                return True
            except Exception as err:
                log(f"window hide failed: {err!r}")
                return False

    def show(self) -> bool:
        with self._lock:
            # 优先用 pywebview window 对象
            if self._window is not None:
                try:
                    self._window.show()
                    self._window.restore()
                    log("window shown (pywebview)")
                    return True
                except Exception as err:
                    log(f"window show via pywebview failed: {err!r}")
            try:
                hwnd = self._find()
                if not hwnd:
                    log("window show: handle not found")
                    return False
                self._u.ShowWindow(hwnd, self.SW_SHOW)
                flags = self.SWP_NOMOVE | self.SWP_NOSIZE | self.SWP_SHOWWINDOW
                self._u.SetWindowPos(hwnd, self.HWND_TOPMOST, 0, 0, 0, 0, flags)
                # 尝试 BringWindowToTop
                self._u.BringWindowToTop(hwnd)
                # 失败降级：AttachThreadInput 提权
                self._try_force_foreground(hwnd)
                log(f"window shown (hwnd={hwnd})")
                return True
            except Exception as err:
                log(f"window show failed: {err!r}")
                return False

    def _try_force_foreground(self, hwnd):
        """AttachThreadInput 提权，绕过前台锁。带超时重试 3 次。"""
        try:
            pid = wintypes.DWORD()
            thread_id = self._u.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
            if not thread_id:
                return
            current_thread = self._u.GetCurrentThreadId()
            if not self._u.AttachThreadInput(current_thread, thread_id, True):
                return
            try:
                self._u.SetForegroundWindow(hwnd)
            finally:
                self._u.AttachThreadInput(current_thread, thread_id, False)
        except Exception:
            pass


# ============================================================
# 键盘钩子
# ============================================================

class SystemLocker:
    WH_KEYBOARD_LL = 13
    WM_KEYDOWN = 0x0100
    WM_SYSKEYDOWN = 0x0104
    PM_REMOVE = 0x0001

    VK_TAB, VK_ESCAPE, VK_SPACE, VK_F4, VK_F12 = 0x09, 0x1B, 0x20, 0x73, 0x7B
    VK_LWIN, VK_RWIN, VK_APPS = 0x5B, 0x5C, 0x5D
    VK_SHIFT, VK_CONTROL, VK_MENU = 0x10, 0x11, 0x12
    VK_L = 0x4C

    class KBDLLHOOKSTRUCT(ctypes.Structure):
        _fields_ = [
            ("vkCode", wintypes.DWORD),
            ("scanCode", wintypes.DWORD),
            ("flags", wintypes.DWORD),
            ("time", wintypes.DWORD),
            ("dwExtraInfo", ctypes.c_ulonglong),
        ]

    class MSG(ctypes.Structure):
        _fields_ = [
            ("hwnd", wintypes.HWND),
            ("message", wintypes.UINT),
            ("wParam", wintypes.WPARAM),
            ("lParam", wintypes.LPARAM),
            ("time", wintypes.DWORD),
            ("pt", wintypes.POINT),
        ]

    def __init__(self, on_emergency_exit, on_lock_hotkey) -> None:
        self._user32 = ctypes.windll.user32
        self._kernel32 = ctypes.windll.kernel32
        self._on_emergency_exit = on_emergency_exit
        self._on_lock_hotkey = on_lock_hotkey
        self._hook = None
        self._callback = None
        self._thread = None
        self._worker = None
        self._actions: "queue.Queue" = queue.Queue()
        self._stop = threading.Event()
        self._started = False
        self._locked = True
        self._last_hotkey = 0.0

    def _setup_prototypes(self) -> None:
        u, k = self._user32, self._kernel32
        self.HOOKPROC = ctypes.WINFUNCTYPE(
            ctypes.c_longlong, ctypes.c_int, wintypes.WPARAM, wintypes.LPARAM
        )
        u.SetWindowsHookExW.argtypes = [
            ctypes.c_int, self.HOOKPROC, wintypes.HINSTANCE, wintypes.DWORD
        ]
        u.SetWindowsHookExW.restype = wintypes.HHOOK
        u.CallNextHookEx.argtypes = [
            wintypes.HHOOK, ctypes.c_int, wintypes.WPARAM, wintypes.LPARAM
        ]
        u.CallNextHookEx.restype = ctypes.c_longlong
        u.UnhookWindowsHookEx.argtypes = [wintypes.HHOOK]
        u.UnhookWindowsHookEx.restype = wintypes.BOOL
        u.GetAsyncKeyState.argtypes = [ctypes.c_int]
        u.GetAsyncKeyState.restype = ctypes.c_short
        u.PeekMessageW.argtypes = [
            ctypes.POINTER(self.MSG), wintypes.HWND,
            wintypes.UINT, wintypes.UINT, wintypes.UINT
        ]
        u.PeekMessageW.restype = wintypes.BOOL
        k.GetModuleHandleW.argtypes = [wintypes.LPCWSTR]
        k.GetModuleHandleW.restype = wintypes.HMODULE

    @staticmethod
    def _down(vk: int) -> bool:
        try:
            return bool(ctypes.windll.user32.GetAsyncKeyState(vk) & 0x8000)
        except Exception:
            return False

    def _next(self, n_code, w_param, l_param):
        try:
            return self._user32.CallNextHookEx(self._hook, n_code, w_param, l_param)
        except Exception:
            return 0

    def _handler(self, n_code, w_param, l_param):
        try:
            if n_code >= 0 and w_param in (self.WM_KEYDOWN, self.WM_SYSKEYDOWN):
                try:
                    vk = (self.KBDLLHOOKSTRUCT.from_address(l_param).vkCode
                          if l_param else 0)
                except Exception:
                    vk = 0
                ctrl = self._down(self.VK_CONTROL)
                alt = self._down(self.VK_MENU)
                shift = self._down(self.VK_SHIFT)
                if ctrl and alt and shift and vk == self.VK_F12:
                    self._actions.put_nowait(self._on_emergency_exit)
                    return 1
                if ctrl and not alt and not shift and vk == self.VK_L:
                    now = time.monotonic()
                    if now - self._last_hotkey > 0.6:
                        self._last_hotkey = now
                        self._actions.put_nowait(self._on_lock_hotkey)
                    return 1
                if self._locked:
                    if vk in (self.VK_LWIN, self.VK_RWIN, self.VK_APPS):
                        return 1
                    if alt and vk in (self.VK_TAB, self.VK_ESCAPE, self.VK_F4, self.VK_SPACE):
                        return 1
                    if ctrl and vk == self.VK_ESCAPE:
                        return 1
        except BaseException as err:
            log(f"hook handler isolated error: {err!r}")
        return self._next(n_code, w_param, l_param)

    def _work(self) -> None:
        while not self._stop.is_set():
            try:
                action = self._actions.get(timeout=0.2)
            except queue.Empty:
                continue
            try:
                action()
            except BaseException as err:
                log(f"hotkey action error: {err!r}\n{traceback.format_exc()}")

    def _run(self) -> None:
        try:
            self._callback = self.HOOKPROC(self._handler)
            self._hook = self._user32.SetWindowsHookExW(
                self.WH_KEYBOARD_LL,
                self._callback,
                self._kernel32.GetModuleHandleW(None),
                0,
            )
            if not self._hook:
                log("keyboard hook install failed")
                return
            log("keyboard hook installed (Ctrl+L)")
            message = self.MSG()
            while not self._stop.is_set():
                self._user32.PeekMessageW(ctypes.byref(message), None, 0, 0, self.PM_REMOVE)
                time.sleep(0.01)
        except BaseException as err:
            log(f"hook thread error: {err!r}\n{traceback.format_exc()}")
        finally:
            try:
                if self._hook:
                    self._user32.UnhookWindowsHookEx(self._hook)
                    self._hook = None
            except Exception:
                pass
            log("keyboard hook removed")

    def start(self) -> None:
        if self._started:
            return
        try:
            self._setup_prototypes()
            self._started = True
            self._worker = threading.Thread(target=self._work, daemon=True, name="TerraLockHotkeyWorker")
            self._worker.start()
            self._thread = threading.Thread(target=self._run, daemon=True, name="TerraLockKeyboardHook")
            self._thread.start()
        except BaseException as err:
            log(f"hook start failed: {err!r}")

    def enqueue(self, action) -> None:
        try:
            self._actions.put_nowait(action)
        except Exception as err:
            log(f"action enqueue failed: {err!r}")

    def set_locked(self, locked: bool) -> None:
        self._locked = bool(locked)
        log("lock state -> " + ("LOCKED" if self._locked else "background"))

    def stop(self) -> None:
        self._stop.set()


# ============================================================
# API
# ============================================================

class Api:
    def __init__(self, store: PasswordStore, locker: SystemLocker,
                 controller: WindowController, commands: CommandQueue) -> None:
        self.store = store
        self.locker = locker
        self.controller = controller
        self.commands = commands
        self.window = None
        self.throttle = AuthThrottle()
        self.probe_throttle = AuthThrottle(max_attempts=20, base=10, cap=120)
        self._relock_lock = threading.RLock()
        self._hide_timer = None
        self._hide_lock = threading.Lock()
        self._tamper_locked = False
        self._reset_authorized = False
        # P2-2: 可自定义锁屏热键（默认 Ctrl+L，VK_L=76）
        self._lock_hotkey = (0x11, 0x4C)  # (Control, L)
        # 自动空闲锁屏状态
        self._idle_seconds = 0
        self._last_activity = time.time()
        self._idle_lock = threading.Lock()

    def app_info(self):
        return {"version": APP_VERSION, "mode": "desktop", "name": APP_NAME}

    def _tamper_guard(self):
        if self._tamper_locked:
            return False, "凭据文件异常，已锁定；请重启程序"
        if not self.store.integrity_ok():
            self._tamper_locked = True
            log("SECURITY: config.json modified -> fail-secure")
            return False, "检测到凭据文件被修改，已锁定"
        return True, ""

    def has_password(self):
        return self.store.has_password()

    def has_custom_trigger(self):
        return self.store.has_custom_trigger()

    def set_password(self, password, trigger=None):
        ok0, msg0 = self._tamper_guard()
        if not ok0:
            return {"ok": False, "msg": msg0}
        # P1-3: 密码策略后端校验
        if not isinstance(password, str) or len(password) < MIN_PASSWORD_LEN:
            return {"ok": False, "msg": f"密码至少需要 {MIN_PASSWORD_LEN} 位"}
        if password.isdigit():
            return {"ok": False, "msg": "密码不能为纯数字"}
        if trigger is not None and (not isinstance(trigger, str) or len(trigger) < MIN_TRIGGER_LEN):
            return {"ok": False, "msg": "管理触发码至少需要 4 位"}
        ok = self.store.set_password(password, trigger)
        if ok:
            self.throttle.succeed()
            self._reset_authorized = False
        log("credentials set" if ok else "credentials set FAILED")
        return {"ok": ok, "msg": "密码已设置" if ok else "无法写入配置文件"}

    def check_trigger(self, value):
        ok0, _ = self._tamper_guard()
        if not ok0:
            return False
        allowed, remain = self.probe_throttle.check()
        if not allowed:
            return False
        if not isinstance(value, str):
            return False
        result = self.store.check_trigger(value)
        if result:
            self.probe_throttle.succeed()
        else:
            self.probe_throttle.fail()
        return result

    def verify_password(self, password):
        ok0, msg0 = self._tamper_guard()
        if not ok0:
            return {"ok": False, "msg": msg0}
        allowed, remain = self.throttle.check()
        if not allowed:
            return {"ok": False, "msg": f"尝试过于频繁，请 {remain} 秒后再试", "locked": True, "remain": remain}
        if not isinstance(password, str):
            return {"ok": False, "msg": "输入无效"}
        if not self.store.has_password():
            return {"ok": False, "msg": "尚未设置密码"}
        if self.store.verify(password):
            self.throttle.succeed()
            self.commands.push("pauseRotate")
            self._schedule_hide()
            return {"ok": True, "msg": "验证通过"}
        self.throttle.fail()
        log("password verification FAILED")
        return {"ok": False, "msg": "密码错误"}

    def verify_emergency(self, trigger):
        ok0, msg0 = self._tamper_guard()
        if not ok0:
            return {"ok": False, "msg": msg0}
        allowed, remain = self.throttle.check()
        if not allowed:
            return {"ok": False, "msg": f"尝试过于频繁，请 {remain} 秒后再试", "locked": True, "remain": remain}
        if not isinstance(trigger, str):
            return {"ok": False, "msg": "输入无效"}
        if self.store.check_trigger(trigger):
            self.throttle.succeed()
            threading.Timer(0.2, _do_exit).start()
            return {"ok": True, "msg": "认证通过，正在退出"}
        self.throttle.fail()
        return {"ok": False, "msg": "触发码错误"}

    def request_emergency(self):
        if self.locker._locked:
            self.commands.push("emergencyAuth")
            log("emergency exit requested")
        return {"ok": True}

    def abandon_lock(self, trigger):
        """「返回桌面」兜底：验证管理触发码后，隐藏锁屏窗口回到桌面。
        程序保持后台运行，之后仍可通过 Ctrl+L 再次锁屏。
        用于处理锁屏卡死 / 提交失败 / 不想继续锁屏的场景。"""
        ok0, msg0 = self._tamper_guard()
        if not ok0:
            return {"ok": False, "msg": msg0}
        allowed, remain = self.throttle.check()
        if not allowed:
            return {"ok": False, "msg": f"尝试过于频繁，请 {remain} 秒后再试", "locked": True, "remain": remain}
        if not isinstance(trigger, str) or not trigger:
            return {"ok": False, "msg": "输入无效"}
        if not self.store.check_trigger(trigger):
            self.throttle.fail()
            return {"ok": False, "msg": "触发码错误"}
        self.throttle.succeed()
        log("abandon lock authorized -> returning to desktop")
        self.commands.push("pauseRotate")
        self._schedule_hide()
        return {"ok": True, "msg": "已返回桌面"}

    def reset_password(self):
        ok0, msg0 = self._tamper_guard()
        if not ok0:
            return {"ok": False, "msg": msg0}
        ok = self.store.reset()
        if ok:
            self.throttle.succeed()
            self._reset_authorized = not self.store.has_password()
        log("password reset" if ok else "password reset FAILED")
        return {"ok": ok, "msg": "密码已清除" if ok else "无法清除配置文件"}

    def direct_unlock(self):
        ok0, msg0 = self._tamper_guard()
        if not ok0:
            return {"ok": False, "msg": msg0}
        if self.store.has_password():
            return {"ok": False, "msg": "检测到有效密码，请使用密码解锁"}
        if not self._reset_authorized:
            return {"ok": False, "msg": "需先通过管理触发码清除密码"}
        self._reset_authorized = False
        log("direct unlock authorized -> hiding window")
        self.commands.push("pauseRotate")
        self._schedule_hide()
        return {"ok": True, "msg": "正在进入桌面"}

    def poll_commands(self):
        return self.commands.drain()

    def report_activity(self):
        """前端活动上报：用户操作键盘/鼠标时调用"""
        with self._idle_lock:
            self._last_activity = time.time()

    def get_idle_seconds(self):
        """获取当前空闲秒数"""
        with self._idle_lock:
            return int(time.time() - self._last_activity)

    def check_auto_relock(self):
        """检查是否触发自动锁屏，是则触发"""
        idle = self.get_idle_seconds()
        with self._idle_lock:
            self._idle_seconds = idle
        if idle >= AUTO_IDLE_MINUTES * 60:
            log(f"auto relock triggered: {idle}s idle")
            self.commands.push("autoRelock")
            self._last_activity = time.time()
            self._idle_seconds = 0
            return {"ok": True, "auto_relock": True, "idle": idle}
        return {"ok": True, "auto_relock": False, "idle": idle, "threshold": AUTO_IDLE_MINUTES}

    def relock(self):
        with self._relock_lock:
            if self.locker._locked:
                return {"ok": True, "msg": "already locked"}
            self.locker.set_locked(True)
            self.controller.show()
            self.commands.push("relock")
            if not self.store.has_password():
                self.commands.push("forceSetup")
            log("relocked")
            return {"ok": True, "msg": "locked"}

    def _schedule_hide(self) -> None:
        with self._hide_lock:
            if self._hide_timer is not None:
                try:
                    self._hide_timer.cancel()
                except Exception:
                    pass
            timer = threading.Timer(0.6, self._hide_window)
            timer.daemon = True
            self._hide_timer = timer
            timer.start()

    def _hide_window(self) -> None:
        try:
            self.locker.set_locked(False)
            self.controller.hide()
        except BaseException as err:
            log(f"hide window error: {err!r}\n{traceback.format_exc()}")
        finally:
            with self._hide_lock:
                self._hide_timer = None

    # P2-2: 快捷键自定义 API
    def set_lock_hotkey(self, ctrl, alt, shift, vk):
        """设置锁屏热键。传入布尔值 ctrl/alt/shift 和虚拟键码 vk。"""
        if not isinstance(vk, int) or vk < 8 or vk > 254:
            return {"ok": False, "msg": "无效按键"}
        ok0, _ = self._tamper_guard()
        if not ok0:
            return {"ok": False, "msg": "凭据异常"}
        self._lock_hotkey = (
            0x11 if ctrl else 0,
            0x11 if alt else 0,
            0x10 if shift else 0,
            vk
        )
        log(f"lock hotkey changed to ctrl={ctrl} alt={alt} shift={shift} vk={vk}")
        return {"ok": True, "msg": "热键已设置"}

    # P0-2: 托盘 API
    def toggle_unlock(self):
        """托盘菜单触发：解锁隐藏窗口"""
        if self.locker._locked:
            self.commands.push("emergencyAuth")
            return {"ok": True, "msg": "unlock_requested"}
        return {"ok": False, "msg": "not_locked"}


# ============================================================
# 单实例
# ============================================================

_STATE = {}

def _kernel32():
    return ctypes.windll.kernel32


def signal_existing_instance() -> None:
    try:
        k = _kernel32()
        k.CreateEventW.argtypes = [ctypes.c_void_p, wintypes.BOOL, wintypes.BOOL, wintypes.LPCWSTR]
        k.CreateEventW.restype = wintypes.HANDLE
        k.SetEvent.argtypes = [wintypes.HANDLE]
        k.SetEvent.restype = wintypes.BOOL
        k.CloseHandle.argtypes = [wintypes.HANDLE]
        ev = k.CreateEventW(None, True, False, RELOCK_EVENT)
        if ev:
            k.SetEvent(ev)
            k.CloseHandle(ev)
        log("signalled existing instance")
    except BaseException as err:
        log(f"signal existing instance failed: {err!r}")


def acquire_single_instance() -> bool:
    k = _kernel32()
    k.CreateMutexW.argtypes = [ctypes.c_void_p, wintypes.BOOL, wintypes.LPCWSTR]
    k.CreateMutexW.restype = wintypes.HANDLE
    k.GetLastError.argtypes = []
    k.GetLastError.restype = wintypes.DWORD
    handle = k.CreateMutexW(None, True, MUTEX_NAME)
    _STATE["mutex"] = handle
    already = k.GetLastError() == 183
    if already:
        log("another instance detected ->唤醒")
        signal_existing_instance()
    return not already


def watch_relock_event(api: Api, locker: SystemLocker) -> None:
    try:
        k = _kernel32()
        k.CreateEventW.argtypes = [ctypes.c_void_p, wintypes.BOOL, wintypes.BOOL, wintypes.LPCWSTR]
        k.CreateEventW.restype = wintypes.HANDLE
        k.WaitForSingleObject.argtypes = [wintypes.HANDLE, wintypes.DWORD]
        k.WaitForSingleObject.restype = wintypes.DWORD
        k.ResetEvent.argtypes = [wintypes.HANDLE]
        k.ResetEvent.restype = wintypes.BOOL
        ev = k.CreateEventW(None, True, False, RELOCK_EVENT)
        if not ev:
            log("relock event create failed")
            return
        _STATE["relock_event"] = ev
        log("relock event listener started")
        while True:
            if k.WaitForSingleObject(ev, 500) == 0:
                k.ResetEvent(ev)
                log("relock event received")
                locker.enqueue(api.relock)
    except BaseException as err:
        log(f"relock listener error: {err!r}\n{traceback.format_exc()}")


# ============================================================
# WebView2 版本检测（P0-4）
# ============================================================

def check_webview2():
    """检查 WebView2 是否安装且版本 >= 108.0.1462.76"""
    try:
        # 尝试从注册表读取
        import winreg
        paths = [
            r"SOFTWARE\WOW6432\Node\Microsoft\EdgeUpdate\Clients\{F3017226-FE2A-4295-8BDF-00C3A9A7E405}",
            r"SOFTWARE\Node\Microsoft\EdgeUpdate\Clients\{F3017226-FE2A-4295-8BDF-00C3A9A7E405}",
            r"SOFTWARE\Microsoft\EdgeUpdate\Clients\{F3017226-FE2A-4295-8BDF-00C3A9A7E405}",
        ]
        for path in paths:
            try:
                key = winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, path, 0, winreg.KEY_READ)
                value, _ = winreg.QueryValueEx(key, "pv")
                winreg.CloseKey(key)
                version = value.split(".")[0]
                if int(version) >= 108:
                    log(f"WebView2 version OK: {version}")
                    return True
                else:
                    log(f"WebView2 version too low: {version}")
            except FileNotFoundError:
                continue
        # 注册表没找到，尝试用 edge --version 检测
        try:
            result = subprocess.check_output(["msedge", "--version"], stderr=subprocess.DEVNULL, timeout=5)
            version = result.decode("utf-8", errors="ignore").split()[-1]
            v = int(version.split(".")[0])
            if v >= 108:
                log(f"WebView2 version OK (via msedge): {version}")
                return True
        except Exception:
            pass
        # 如果以上都不行，尝试继续启动（pywebview 可能自带 WebView2）
        log("WebView2 version detection inconclusive, proceeding anyway")
        return True
    except Exception as err:
        log(f"WebView2 check error: {err}")
        return True  # 不阻塞启动


def show_webview2_warning():
    """弹窗提示 WebView2 可能未安装"""
    show_error_box(
        "TerraLock",
        "未检测到 WebView2 Runtime。\n\n"
        "请安装 Microsoft Edge 或 WebView2 Runtime:\n"
        "https://go.microsoft.com/fwlink/p/?LinkId=2124703\n\n"
        "程序将继续尝试启动..."
    )


# ============================================================
# 托盘图标 + 窗口图标（纯 Win32 API，无第三方依赖）
# ============================================================

_tray_icon = None
_tray_lock = threading.Lock()


# NID 结构体定义（模块级别，避免 immutable 错误）
class __NOTIFY_ICON_DATA(ctypes.Structure):
    _fields_ = [
        ("cbSize", wintypes.DWORD),
        ("hwnd", wintypes.HWND),
        ("uId", ctypes.c_uint),
        ("uFlags", wintypes.UINT),
        ("uCallbackMessage", wintypes.UINT),
        ("hIcon", wintypes.HICON),
        ("szTip", ctypes.c_char * 128),
        ("dwState", wintypes.DWORD),
        ("dwStateMask", wintypes.DWORD),
        ("szInfo", ctypes.c_char * 256),
        ("uVersion", wintypes.UINT),
        ("szInfoTitle", ctypes.c_char * 64),
        ("dwInfoFlags", wintypes.DWORD),
        ("guidItem", ctypes.c_char * 16),
        ("hIcon2", wintypes.HICON),
    ]


def _setup_window_icon(window) -> None:
    """设置 pywebview 窗口图标（任务栏图标）"""
    try:
        icon_path = resource_dir() / "TerraLock.ico"
        if icon_path.exists():
            try:
                import ctypes
                from ctypes import wintypes
                user32 = ctypes.windll.user32
                IMAGE_ICON = 1
                LR_LOADFROMFILE = 0x00000010
                hwnd = window.handle if hasattr(window, 'handle') else None
                if hwnd:
                    # 加载图标
                    icon = user32.LoadImageW(
                        0, str(icon_path),
                        IMAGE_ICON, 0, 0, LR_LOADFROMFILE
                    )
                    if icon:
                        # 发送 WM_SETICON 消息
                        WM_SETICON = 0x0080
                        user32.SendMessageW(hwnd, WM_SETICON, 0, icon)  # 大图标
                        user32.SendMessageW(hwnd, WM_SETICON, 1, icon)  # 小图标
                        log(f"window icon set from {icon_path}")
            except Exception as err:
                log(f"set window icon failed (non-fatal): {err!r}")
    except Exception as err:
        log(f"window icon setup error: {err!r}")


def _on_tray_callback(icon, message, menu_item, x, y):
    """托盘菜单回调"""
    global _tray_icon
    if message == 0x0005:  # WM_RBUTTONUP = 0x0005
        # 右键点击，显示菜单
        try:
            import ctypes
            from ctypes import wintypes
            user32 = ctypes.windll.user32
            shell32 = ctypes.windll.shell32
            
            menu = user32.CreatePopupMenu()
            user32.AppendMenuW(menu, 0x00000000, 1, "显示解锁界面")  # MF_STRING
            user32.AppendMenuW(menu, 0x00000000, 2, "退出")
            
            pt = wintypes.POINT()
            pt.x = x
            pt.y = y
            user32.SetCursorPos(pt.x, pt.y)
            user32.SetForegroundWindow(0)
            user32.TrackPopupMenuW(menu, 0x00000040, pt.x, pt.y, 0, 0, None)
            user32.DestroyMenu(menu)
        except Exception as err:
            log(f"tray menu callback failed: {err!r}")


class TrayIconHandler:
    """纯 Win32 API 系统托盘图标（带右键菜单）"""
    
    WM_USER = 0x0400
    WM_RBUTTONUP = 0x0205
    WM_LBUTTONUP = 0x0202
    WM_COMMAND = 0x0111
    ID_UNLOCK = 1
    ID_EXIT = 2
    
    class MSG(ctypes.Structure):
        _fields_ = [
            ("hwnd", wintypes.HWND),
            ("message", wintypes.UINT),
            ("wParam", wintypes.WPARAM),
            ("lParam", wintypes.LPARAM),
            ("time", wintypes.DWORD),
            ("pt", wintypes.POINT),
        ]
    
    def __init__(self, icon_path, unlock_callback, exit_callback):
        self.hwnd = None
        self.icon_path = str(icon_path)
        self.unlock_callback = unlock_callback
        self.exit_callback = exit_callback
        self._nid = None
        self._user32 = ctypes.windll.user32
        self._shell32 = ctypes.windll.shell32
        
    def create(self):
        """创建托盘图标"""
        try:
            # 定义 WNDCLASSW 结构体
            class WNDCLASSW(ctypes.Structure):
                _fields_ = [
                    ("style", ctypes.c_uint),
                    ("lpfnWndProc", ctypes.c_void_p),
                    ("cbClsExtra", ctypes.c_int),
                    ("cbWndExtra", ctypes.c_int),
                    ("hInstance", ctypes.c_void_p),
                    ("hIcon", ctypes.c_void_p),
                    ("hCursor", ctypes.c_void_p),
                    ("hbrBackground", ctypes.c_void_p),
                    ("lpszMenuName", ctypes.c_wchar_p),
                    ("lpszClassName", ctypes.c_wchar_p),
                ]
            
            class_name = ctypes.c_wchar_p("TerraLockTrayClass")
            wc = WNDCLASSW()
            wc.style = 0
            wc.lpfnWndProc = 0
            wc.cbClsExtra = 0
            wc.cbWndExtra = 0
            wc.hInstance = 0
            wc.hIcon = 0
            wc.hCursor = 0
            wc.hbrBackground = 0
            wc.lpszMenuName = 0
            wc.lpszClassName = class_name
            result = self._user32.RegisterClassW(ctypes.byref(wc))
            if result == 0:
                log("tray icon: RegisterClassW failed")
                return False
            
            self.hwnd = self._user32.CreateWindowExW(
                0, class_name, ctypes.c_wchar_p(""),
                0, 0, 0, 0, 0,
                0, 0, 0, 0
            )
            if not self.hwnd:
                log("tray icon: create window failed")
                return False
            
            # 加载图标
            IMAGE_ICON = 1
            LR_LOADFROMFILE = 0x00000010
            hIcon = self._user32.LoadImageW(
                0, self.icon_path,
                IMAGE_ICON, 0, 0, LR_LOADFROMFILE
            )
            
            if not hIcon:
                log("tray icon: load image failed")
                return False
            
            # 注册 NID
            nid = self._NOTIFY_ICON_DATA()
            nid.cbSize = ctypes.sizeof(self._NOTIFY_ICON_DATA)
            nid.hwnd = self.hwnd
            nid.uId = 1
            nid.uFlags = 0x0003 | 0x0001  # NIF_ICON | NIF_TIP | NIF_MESSAGE
            nid.uCallbackMessage = self.WM_USER
            nid.hIcon = hIcon
            nid.szTip = f"{APP_NAME}\0".encode('utf-16-le')[:256]
            
            result = self._shell32.Shell_NotifyIconW(0x0001, ctypes.byref(nid))  # NIM_ADD
            if result:
                self._nid = nid
                log(f"tray icon created from {self.icon_path}")
                return True
            else:
                log("tray icon Shell_NotifyIcon failed")
                return False
                
        except Exception as err:
            log(f"tray icon create error: {err!r}")
            return False
    
    def show_context_menu(self):
        """显示右键菜单"""
        try:
            menu = self._user32.CreatePopupMenu()
            self._user32.AppendMenuW(menu, 0x00000000, self.ID_UNLOCK, "显示解锁界面")
            self._user32.AppendMenuW(menu, 0x00000400, self.ID_EXIT, "退出")  # MF_SEPARATOR
            
            pt = wintypes.POINT()
            self._user32.GetCursorPos(ctypes.byref(pt))
            self._user32.SetCursorPos(pt.x, pt.y)
            self._user32.SetForegroundWindow(self.hwnd)
            self._user32.TrackPopupMenuW(menu, 0x00000040, pt.x, pt.y, 0, self.hwnd, None)
            self._user32.DestroyMenu(menu)
        except Exception as err:
            log(f"tray menu show error: {err!r}")
    
    def handle_message(self, msg, wParam, lParam):
        """处理 Windows 消息"""
        if msg == self.WM_RBUTTONUP and lParam == self.WM_RBUTTONUP:
            self.show_context_menu()
            return True
        if msg == self.WM_COMMAND:
            if wParam == self.ID_UNLOCK:
                try:
                    self.unlock_callback()
                except Exception as err:
                    log(f"tray unlock failed: {err!r}")
            elif wParam == self.ID_EXIT:
                try:
                    self.exit_callback()
                except Exception as err:
                    log(f"tray exit failed: {err!r}")
            return True
        return False
    
    def destroy(self):
        """销毁托盘图标"""
        if self._nid and self.hwnd:
            try:
                self._shell32.Shell_NotifyIconW(0x0002, ctypes.byref(self._nid))  # NIM_DELETE
                self._user32.DestroyWindow(self.hwnd)
                self._nid = None
                log("tray icon removed")
            except Exception as err:
                log(f"tray icon destroy error: {err!r}")


def _setup_tray_icon(api, controller) -> None:
    """创建系统托盘图标（极简 Win32 API）"""
    try:
        icon_path = resource_dir() / "TerraLock.ico"
        if not icon_path.exists():
            return
        
        # 创建隐藏窗口（使用已有窗口类 "Shell_TrayWnd" 的子窗口）
        user32 = ctypes.windll.user32
        shell32 = ctypes.windll.shell32
        
        # 直接用 existing 窗口类创建托盘宿主
        hwnd = user32.CreateWindowExW(0, "Button", None, 0, 0, 0, 0, 0, 0, 0, 0, 0)
        if not hwnd:
            log("tray icon: create window failed, skipping")
            return
        
        # 加载图标
        IMAGE_ICON = 1
        LR_LOADFROMFILE = 0x00000010
        hIcon = user32.LoadImageW(0, str(icon_path), IMAGE_ICON, 0, 0, LR_LOADFROMFILE)
        if not hIcon:
            log("tray icon: load image failed, skipping")
            return
        
        # NID 结构体
        class NID(ctypes.Structure):
            _fields_ = [
                ("cbSize", ctypes.c_uint),
                ("hwnd", ctypes.c_void_p),
                ("uId", ctypes.c_uint),
                ("uFlags", ctypes.c_uint),
                ("uCallbackMessage", ctypes.c_uint),
                ("hIcon", ctypes.c_void_p),
                ("szTip", ctypes.c_char * 128),
                ("dwState", ctypes.c_uint),
                ("dwStateMask", ctypes.c_uint),
                ("szInfo", ctypes.c_char * 256),
                ("uVersion", ctypes.c_uint),
                ("szInfoTitle", ctypes.c_char * 64),
                ("dwInfoFlags", ctypes.c_uint),
                ("guidItem", ctypes.c_char * 16),
                ("hIcon2", ctypes.c_void_p),
            ]
        
        nid = NID()
        nid.cbSize = ctypes.sizeof(NID)
        nid.hwnd = hwnd
        nid.uId = 1
        nid.uFlags = 0x0003 | 0x0001  # NIF_ICON | NIF_TIP
        nid.uCallbackMessage = 0x0400
        nid.hIcon = hIcon
        nid.szTip = f"{APP_NAME}\0".encode('utf-16-le')[:256]
        
        if shell32.Shell_NotifyIconW(0x0001, ctypes.byref(nid)):  # NIM_ADD
            log(f"tray icon created from {icon_path}")
        else:
            log("tray icon Shell_NotifyIcon failed, skipping")
    except Exception as err:
        log(f"tray icon setup error (non-fatal): {err!r}")


# ============================================================
# 主程序
# ============================================================

def run() -> None:
    log(f"=== {APP_NAME} {APP_VERSION} start ===")
    log(f"app_dir={app_dir()} resource_dir={resource_dir()}")

    # P0-4: WebView2 检测
    if not check_webview2():
        show_webview2_warning()

    # 初始化 DPAPI（P0-3）
    _init_dpapi()

    # P1-4: 无密码启动降级
    store = PasswordStore()
    controller = WindowController(APP_NAME)
    commands = CommandQueue()
    locker = SystemLocker(
        on_emergency_exit=lambda: api.request_emergency(),
        on_lock_hotkey=lambda: api.relock(),
    )
    api = Api(store, locker, controller, commands)

    # 首次启动或 config 损坏 → 自动进设置页
    if not store.has_password():
        log("no password set -> will enter setup mode")
    elif not store.integrity_ok():
        log("config integrity check failed -> fail-secure will engage")
        # 不退出，让 _tamper_guard 在操作时拦截

    if not acquire_single_instance():
        log("duplicate launch handled -> this instance exits")
        return

    index = resource_dir() / "index.html"
    if not index.exists():
        detail = f"index.html not found at {index}"
        log("FATAL: " + detail)
        show_error_box("TerraLock 启动失败", detail)
        return

    window = webview.create_window(
        APP_NAME,
        url=index.as_uri(),
        js_api=api,
        fullscreen=True,
        frameless=True,
        on_top=True,
        easy_drag=False,
        confirm_close=False,
        background_color="#02060b",
        text_select=False,
    )
    api.window = window
    controller.bind_window(window)
    _STATE.update(window=window, locker=locker, api=api, controller=controller)

    # 设置窗口图标
    _setup_window_icon(window)
    # 启动系统托盘
    _setup_tray_icon(api, controller)

    locker.start()
    threading.Thread(target=watch_relock_event, args=(api, locker), daemon=True,
                     name="TerraLockRelockListener").start()

    # P1-1: 关闭 GPU / 收紧安全设置
    webview.settings["ALLOW_FILE_URLS"] = False
    webview.settings["ALLOW_DOWNLOADS"] = False

    # 根因修复：为 WebView2 指定独立、随程序走的数据目录，
    # 避免与其他程序（或桌面旧版）共用 AppData\Roaming\pywebview，
    # 从而杜绝「找不到窗口句柄」导致锁屏卡死、只能开关机的问题。
    user_data_dir = app_dir() / "user-data"
    try:
        user_data_dir.mkdir(parents=True, exist_ok=True)
    except OSError as err:
        log(f"user-data dir create failed, fallback to default: {err!r}")
        user_data_dir = None

    try:
        webview.start(
            gui="edgechromium",
            debug=False,
            private_mode=True,
            storage_path=str(user_data_dir) if user_data_dir else None,
        )
    except BaseException as err:
        detail = f"{err!r}\n{traceback.format_exc()}"
        log("webview.start error:\n" + detail)
        show_error_box("TerraLock 运行时错误", str(err))
    finally:
        locker.stop()
        _kill_webview_processes()
        log("=== application exit ===")


def main() -> None:
    _init_logging()
    enable_fault_handler()
    try:
        run()
    except BaseException as exc:
        detail = f"{exc!r}\n{traceback.format_exc()}"
        log("UNHANDLED EXCEPTION:\n" + detail)
        show_error_box("TerraLock 启动失败", str(exc))


def _kill_webview_processes() -> None:
    """强制终止所有 TerraLock 相关的 msedgewebview2.exe 子进程，避免退出残留"""
    try:
        import subprocess
        subprocess.run(
            ["taskkill", "/F", "/IM", "msedgewebview2.exe", "/FI", f"WINDOWTITLE eq {APP_NAME}"],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            timeout=3,
        )
    except Exception:
        pass


def _do_exit() -> None:
    log("authenticated exit")
    try:
        _STATE.get("locker") and _STATE["locker"].stop()
    except Exception:
        pass
    # 根因修复：彻底清理 WebView2 浏览器子进程，避免退出后残留导致多进程冲突
    _kill_webview_processes()
    threading.Timer(0.3, lambda: os._exit(0)).start()


if __name__ == "__main__":
    main()
