# -*- coding: utf-8 -*-
"""SayHand Pro Native Win32, Single-Point UIA Guard, DPAPI & JobObject Core.

Pure zero-dependency (`ctypes` + Windows system DLLs) implementation of StarDive's
highest-ROI Windows system engineering details:
  1. `exclude_window_from_capture` (`WDA_EXCLUDEFROMCAPTURE`) + `set_window_no_activate`
     (`WS_EX_NOACTIVATE | WS_EX_TOOLWINDOW`) + `FocusTracker` (zero-focus Floating Island
     & automatic focus handback to the user's app).
  2. `ChildProcessJob` (Win32 Kernel Job Object with `KILL_ON_JOB_CLOSE | BREAKAWAY_OK`)
     + `find_free_loopback_port` — eliminates orphan processes and port conflicts.
  3. `resolve_foreground_window` — penetrates UWP/Store `ApplicationFrameHost` into
     `Windows.UI.Core.CoreWindow` so real app executable names are always identified.
  4. `UiaRiskProbe` — 50 ms bounded single-point `IUIAutomation` local guard (ZERO full-tree
     crawl, ZERO UIA data sent to the cloud): blocks auto-typing into password fields and
     turns high-risk payment/trading/deletion clicks into native `ask_confirm`.
  5. `dpapi_protect` / `dpapi_unprotect` (Windows DPAPI user-bound encryption for API key
     and personal voiceprint) + `TimelineLedger` (desensitized 12-run latency profiler).
"""
from __future__ import annotations

import ctypes
from ctypes import POINTER, Structure, byref, c_int, c_long, c_size_t, c_ubyte, c_uint32, c_ulong, c_ulonglong, c_void_p, wintypes
from dataclasses import dataclass
import json
import os
from pathlib import Path
import queue
import re
import socket
import sys
import threading
import time
from typing import Any
import uuid

ROOT = Path(__file__).resolve().parent
TIMELINES_DIR = ROOT / "logs" / "timelines"

# ---------------------------------------------------------------------------
# 1. Windows Native DPAPI Encryption (User-Bound, Zero External Dependencies)
# ---------------------------------------------------------------------------

CRYPTPROTECT_UI_FORBIDDEN = 0x1


class _DATA_BLOB(Structure):
    _fields_ = [("cbData", wintypes.DWORD), ("pbData", POINTER(c_ubyte))]


def dpapi_protect(plaintext: bytes, *, description: str = "VoiceIsle") -> bytes:
    """Encrypt bytes with current Windows user's DPAPI key (CryptProtectData)."""
    if sys.platform != "win32" or not plaintext:
        return plaintext
    crypt32 = ctypes.windll.crypt32
    kernel32 = ctypes.windll.kernel32
    buf = (c_ubyte * len(plaintext)).from_buffer_copy(plaintext)
    in_blob = _DATA_BLOB(len(plaintext), buf)
    out_blob = _DATA_BLOB()
    ok = crypt32.CryptProtectData(
        byref(in_blob),
        ctypes.c_wchar_p(description),
        None,
        None,
        None,
        wintypes.DWORD(CRYPTPROTECT_UI_FORBIDDEN),
        byref(out_blob),
    )
    if not ok:
        raise OSError(f"CryptProtectData failed (err={ctypes.GetLastError()})")
    try:
        return ctypes.string_at(out_blob.pbData, out_blob.cbData)
    finally:
        kernel32.LocalFree(out_blob.pbData)


def dpapi_unprotect(ciphertext: bytes) -> bytes:
    """Decrypt bytes previously protected by `dpapi_protect` for this Windows user."""
    if sys.platform != "win32" or not ciphertext:
        return ciphertext
    crypt32 = ctypes.windll.crypt32
    kernel32 = ctypes.windll.kernel32
    buf = (c_ubyte * len(ciphertext)).from_buffer_copy(ciphertext)
    in_blob = _DATA_BLOB(len(ciphertext), buf)
    out_blob = _DATA_BLOB()
    ok = crypt32.CryptUnprotectData(
        byref(in_blob),
        None,
        None,
        None,
        None,
        wintypes.DWORD(CRYPTPROTECT_UI_FORBIDDEN),
        byref(out_blob),
    )
    if not ok:
        raise OSError(f"CryptUnprotectData failed (err={ctypes.GetLastError()})")
    try:
        return ctypes.string_at(out_blob.pbData, out_blob.cbData)
    finally:
        kernel32.LocalFree(out_blob.pbData)


def save_secret_dpapi(filename: str, secret: str, *, description: str = "VoiceIsleSecret", root: Path = ROOT) -> Path:
    """Persist any secret encrypted via Windows DPAPI in `root / filename`."""
    dp_path = root / filename
    clean = (secret or "").strip()
    if not clean:
        dp_path.unlink(missing_ok=True)
        return dp_path
    dp_path.write_bytes(dpapi_protect(clean.encode("utf-8"), description=description))
    return dp_path


def load_secret_dpapi(
    filename: str,
    env_key: str,
    *,
    description: str = "VoiceIsleSecret",
    root: Path = ROOT,
    migrate_from_env: bool = True,
) -> str:
    """Load secret from `root / filename` (DPAPI), seamlessly migrating plaintext `.env` if needed."""
    dp_path = root / filename
    env_path = root / ".env"

    if dp_path.is_file():
        try:
            raw = dpapi_unprotect(dp_path.read_bytes()).decode("utf-8").strip()
            if raw:
                return raw
        except Exception:
            pass

    val = ""
    if env_path.is_file():
        try:
            lines = env_path.read_text(encoding="utf-8-sig").splitlines()
            kept_lines: list[str] = []
            for raw_l in lines:
                s = raw_l.strip()
                if s and not s.startswith("#") and "=" in s:
                    k, v = s.split("=", 1)
                    if k.strip() == env_key and v.strip():
                        val = v.strip()
                        continue
                kept_lines.append(raw_l)
            if val and migrate_from_env and sys.platform == "win32":
                try:
                    save_secret_dpapi(filename, val, description=description, root=root)
                    if dpapi_unprotect(dp_path.read_bytes()).decode("utf-8").strip() == val:
                        marker = f"# {env_key} is encrypted via Windows DPAPI in {filename}"
                        if not any(filename in l for l in kept_lines):
                            kept_lines.append(marker)
                        env_path.write_text("\n".join(kept_lines).rstrip() + "\n", encoding="utf-8")
                except Exception:
                    pass
        except Exception:
            pass
    return val or os.environ.get(env_key, "").strip()


def save_gateway_key_dpapi(key: str, *, root: Path = ROOT) -> Path:
    """Persist gateway API key encrypted via Windows DPAPI in `.gateway_key.dpapi`."""
    return save_secret_dpapi(".gateway_key.dpapi", key, description="VoiceIsleGatewayKey", root=root)


def load_gateway_key_dpapi(*, root: Path = ROOT, migrate_from_env: bool = True) -> str:
    """Load gateway API key from `.gateway_key.dpapi`, seamlessly migrating plaintext `.env` if needed."""
    return load_secret_dpapi(
        ".gateway_key.dpapi",
        "GATEWAY_API_KEY",
        description="VoiceIsleGatewayKey",
        root=root,
        migrate_from_env=migrate_from_env,
    )


def save_asr_key_dpapi(key: str, *, root: Path = ROOT) -> Path:
    """Persist custom ASR API key encrypted via Windows DPAPI in `.asr_key.dpapi`."""
    return save_secret_dpapi(".asr_key.dpapi", key, description="VoiceIsleASRKey", root=root)


def load_asr_key_dpapi(*, root: Path = ROOT, migrate_from_env: bool = True) -> str:
    """Load custom ASR API key from `.asr_key.dpapi`, seamlessly migrating plaintext `.env` if needed."""
    return load_secret_dpapi(
        ".asr_key.dpapi",
        "ASR_API_KEY",
        description="VoiceIsleASRKey",
        root=root,
        migrate_from_env=migrate_from_env,
    )


# ---------------------------------------------------------------------------
# 2. Win32 Kernel JobObject Anti-Orphan Process Tree + Loopback Port Finder
# ---------------------------------------------------------------------------

JOB_OBJECT_LIMIT_BREAKAWAY_OK = 0x00000800
JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE = 0x00002000
JobObjectExtendedLimitInformation = 9


class _IO_COUNTERS(Structure):
    _fields_ = [
        ("ReadOperationCount", c_ulonglong),
        ("WriteOperationCount", c_ulonglong),
        ("OtherOperationCount", c_ulonglong),
        ("ReadTransferCount", c_ulonglong),
        ("WriteTransferCount", c_ulonglong),
        ("OtherTransferCount", c_ulonglong),
    ]


class _JOBOBJECT_BASIC_LIMIT_INFORMATION(Structure):
    _fields_ = [
        ("PerProcessUserTimeLimit", c_ulonglong),
        ("PerJobUserTimeLimit", c_ulonglong),
        ("LimitFlags", wintypes.DWORD),
        ("MinimumWorkingSetSize", c_size_t),
        ("MaximumWorkingSetSize", c_size_t),
        ("ActiveProcessLimit", wintypes.DWORD),
        ("Affinity", c_size_t),
        ("PriorityClass", wintypes.DWORD),
        ("SchedulingClass", wintypes.DWORD),
    ]


class _JOBOBJECT_EXTENDED_LIMIT_INFORMATION(Structure):
    _fields_ = [
        ("BasicLimitInformation", _JOBOBJECT_BASIC_LIMIT_INFORMATION),
        ("IoInfo", _IO_COUNTERS),
        ("ProcessMemoryLimit", c_size_t),
        ("JobMemoryLimit", c_size_t),
        ("PeakProcessMemoryUsed", c_size_t),
        ("PeakJobMemoryUsed", c_size_t),
    ]


class ChildProcessJob:
    """Win32 Job Object that auto-kills managed children on host exit while allowing user apps to break away."""

    def __init__(self) -> None:
        self._handle: int = 0
        if sys.platform != "win32":
            return
        try:
            k32 = ctypes.windll.kernel32
            k32.CreateJobObjectW.restype = wintypes.HANDLE
            h = k32.CreateJobObjectW(None, None)
            if not h:
                return
            info = _JOBOBJECT_EXTENDED_LIMIT_INFORMATION()
            info.BasicLimitInformation.LimitFlags = JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE | JOB_OBJECT_LIMIT_BREAKAWAY_OK
            ok = k32.SetInformationJobObject(
                wintypes.HANDLE(h),
                c_int(JobObjectExtendedLimitInformation),
                byref(info),
                wintypes.DWORD(ctypes.sizeof(info)),
            )
            if not ok:
                k32.CloseHandle(wintypes.HANDLE(h))
                return
            self._handle = int(h)
        except Exception:
            self._handle = 0

    @property
    def active(self) -> bool:
        return bool(self._handle)

    def assign_popen(self, proc: Any) -> bool:
        if not self._handle or sys.platform != "win32" or proc is None:
            return False
        raw_h = getattr(proc, "_handle", None)
        if not raw_h:
            return False
        try:
            k32 = ctypes.windll.kernel32
            return bool(k32.AssignProcessToJobObject(wintypes.HANDLE(self._handle), wintypes.HANDLE(int(raw_h))))
        except Exception:
            return False

    def close(self) -> None:
        if self._handle and sys.platform == "win32":
            try:
                ctypes.windll.kernel32.CloseHandle(wintypes.HANDLE(self._handle))
            except Exception:
                pass
            self._handle = 0


def find_free_loopback_port(preferred: int = 18779, span: int = 10) -> int:
    """Return `preferred` if free on 127.0.0.1, else shift to the first free port in `preferred..preferred+span`."""
    for p in range(preferred, preferred + max(1, span)):
        s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        try:
            s.bind(("127.0.0.1", p))
            return p
        except OSError:
            continue
        finally:
            try:
                s.close()
            except Exception:
                pass
    return preferred


# ---------------------------------------------------------------------------
# 3. Stealth Floating Island (WDA_EXCLUDEFROMCAPTURE + WS_EX_NOACTIVATE + FocusTracker)
# ---------------------------------------------------------------------------

WDA_NONE = 0x00000000
WDA_EXCLUDEFROMCAPTURE = 0x00000011
GWL_EXSTYLE = -20
WS_EX_TOOLWINDOW = 0x00000080
WS_EX_NOACTIVATE = 0x08000000
GA_ROOT = 2
SWP_NOSIZE = 0x0001
SWP_NOMOVE = 0x0002
SWP_NOZORDER = 0x0004
SWP_NOACTIVATE = 0x0010
SWP_FRAMECHANGED = 0x0020


def root_hwnd_of(tk_win: Any) -> int:
    if sys.platform != "win32":
        return 0
    try:
        tk_win.update_idletasks()
        wid = int(tk_win.winfo_id())
        u32 = ctypes.windll.user32
        u32.GetAncestor.restype = wintypes.HWND
        root = u32.GetAncestor(wintypes.HWND(wid), GA_ROOT)
        return int(root) if root else wid
    except Exception:
        return 0


def exclude_window_from_capture(hwnd: int, *, exclude: bool = True) -> bool:
    """Hide window from DXGI / WGC screenshots (`WDA_EXCLUDEFROMCAPTURE`) so the VLM never sees SayHand UI."""
    if sys.platform != "win32" or not hwnd:
        return False
    if exclude and os.environ.get("VOICEISLE_ALLOW_CAPTURE") == "1":
        return False
    try:
        aff = WDA_EXCLUDEFROMCAPTURE if exclude else WDA_NONE
        return bool(ctypes.windll.user32.SetWindowDisplayAffinity(wintypes.HWND(hwnd), wintypes.DWORD(aff)))
    except Exception:
        return False


def set_window_no_activate(hwnd: int, *, no_activate: bool) -> bool:
    """Toggle `WS_EX_NOACTIVATE | WS_EX_TOOLWINDOW` so Floating Island clicks never steal foreground focus."""
    if sys.platform != "win32" or not hwnd:
        return False
    try:
        u32 = ctypes.windll.user32
        u32.GetWindowLongPtrW.restype = c_void_p
        u32.SetWindowLongPtrW.restype = c_void_p
        cur = int(u32.GetWindowLongPtrW(wintypes.HWND(hwnd), GWL_EXSTYLE) or 0)
        bits = WS_EX_NOACTIVATE | WS_EX_TOOLWINDOW
        nxt = (cur | bits) if no_activate else (cur & ~WS_EX_NOACTIVATE)
        if nxt != cur:
            u32.SetWindowLongPtrW(wintypes.HWND(hwnd), GWL_EXSTYLE, c_void_p(nxt))
            u32.SetWindowPos(
                wintypes.HWND(hwnd),
                None,
                0,
                0,
                0,
                0,
                SWP_NOMOVE | SWP_NOSIZE | SWP_NOZORDER | SWP_NOACTIVATE | SWP_FRAMECHANGED,
            )
        return True
    except Exception:
        return False


class FocusTracker:
    """Continuously tracks the last valid external foreground HWND and restores focus cleanly after UI input."""

    def __init__(self) -> None:
        self._own_pid = os.getpid()
        self._lock = threading.Lock()
        self._last_hwnd: int = 0

    def _is_valid_external(self, hwnd: int) -> bool:
        if not hwnd or sys.platform != "win32":
            return False
        try:
            u32 = ctypes.windll.user32
            h = wintypes.HWND(hwnd)
            if not u32.IsWindow(h) or not u32.IsWindowVisible(h) or u32.IsIconic(h):
                return False
            u32.GetAncestor.restype = wintypes.HWND
            if int(u32.GetAncestor(h, GA_ROOT) or 0) != hwnd:
                return False
            pid = wintypes.DWORD(0)
            u32.GetWindowThreadProcessId(h, byref(pid))
            if pid.value == 0 or pid.value == self._own_pid:
                return False
            u32.GetWindowLongPtrW.restype = c_void_p
            ex = int(u32.GetWindowLongPtrW(h, GWL_EXSTYLE) or 0)
            if ex & (WS_EX_NOACTIVATE | WS_EX_TOOLWINDOW):
                return False
            return True
        except Exception:
            return False

    def observe_foreground(self) -> int:
        if sys.platform != "win32":
            return 0
        try:
            u32 = ctypes.windll.user32
            u32.GetForegroundWindow.restype = wintypes.HWND
            u32.GetAncestor.restype = wintypes.HWND
            fg = u32.GetForegroundWindow()
            if not fg:
                return 0
            root = int(u32.GetAncestor(fg, GA_ROOT) or 0)
            if self._is_valid_external(root):
                with self._lock:
                    self._last_hwnd = root
                return root
        except Exception:
            pass
        return 0

    def restore_external_focus(self) -> bool:
        """Hand foreground focus back to the user's previous app window."""
        if sys.platform != "win32":
            return False
        with self._lock:
            target = self._last_hwnd
        if not self._is_valid_external(target):
            return False
        try:
            return bool(ctypes.windll.user32.SetForegroundWindow(wintypes.HWND(target)))
        except Exception:
            return False


# ---------------------------------------------------------------------------
# 4. UWP / Store App `ApplicationFrameHost` -> `CoreWindow` True Process Penetration
# ---------------------------------------------------------------------------

def get_proc_basename(pid: int) -> str:
    if sys.platform != "win32" or pid <= 0:
        return ""
    try:
        k32 = ctypes.windll.kernel32
        k32.OpenProcess.restype = wintypes.HANDLE
        h = k32.OpenProcess(0x1000, False, wintypes.DWORD(pid))  # PROCESS_QUERY_LIMITED_INFORMATION
        if not h:
            return ""
        try:
            buf = ctypes.create_unicode_buffer(260)
            sz = c_uint32(260)
            if k32.QueryFullProcessImageNameW(h, 0, buf, byref(sz)):
                return Path(buf.value).name
        finally:
            k32.CloseHandle(h)
    except Exception:
        pass
    return ""


def resolve_window_owner(hwnd: int) -> tuple[int, str]:
    """Return `(real_pid, exe_basename)` for a top-level HWND, penetrating UWP `ApplicationFrameHost`."""
    if sys.platform != "win32" or not hwnd:
        return 0, ""
    try:
        u32 = ctypes.windll.user32
        h = wintypes.HWND(hwnd)
        pid = wintypes.DWORD(0)
        u32.GetWindowThreadProcessId(h, byref(pid))
        top_pid = int(pid.value)
        proc_name = get_proc_basename(top_pid)

        cbuf = ctypes.create_unicode_buffer(64)
        u32.GetClassNameW(h, cbuf, 64)
        cls = cbuf.value

        # Penetrate Windows Store / UWP host (`ApplicationFrameWindow` / `ApplicationFrameHost.exe`)
        if cls == "ApplicationFrameWindow" or proc_name.lower() == "applicationframehost.exe":
            found_pid = [0]

            @ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)
            def _child_cb(ch, _lp):
                cpid = wintypes.DWORD(0)
                u32.GetWindowThreadProcessId(ch, byref(cpid))
                if cpid.value and int(cpid.value) != top_pid:
                    cc = ctypes.create_unicode_buffer(64)
                    u32.GetClassNameW(ch, cc, 64)
                    if cc.value == "Windows.UI.Core.CoreWindow" or found_pid[0] == 0:
                        found_pid[0] = int(cpid.value)
                        if cc.value == "Windows.UI.Core.CoreWindow":
                            return False
                return True

            u32.EnumChildWindows(h, _child_cb, 0)
            if found_pid[0]:
                real_name = get_proc_basename(found_pid[0])
                if real_name:
                    return found_pid[0], real_name
        return top_pid, proc_name
    except Exception:
        return 0, ""


# ---------------------------------------------------------------------------
# 5. 50ms Bounded Single-Point Local UIA Risk & Landing Probe (Pure ctypes COM)
# ---------------------------------------------------------------------------

class _GUID(Structure):
    _fields_ = [("Data1", c_ulong), ("Data2", wintypes.WORD), ("Data3", wintypes.WORD), ("Data4", c_ubyte * 8)]

    @classmethod
    def from_str(cls, s: str) -> "_GUID":
        g = cls()
        ctypes.memmove(byref(g), uuid.UUID(s).bytes_le, 16)
        return g


class _POINT(Structure):
    _fields_ = [("x", c_long), ("y", c_long)]


# StarDive-verified local high-risk lexicon (spending/payment, trading, destructive deletion/account)
_HIGH_RISK_KW = (
    # Spending / Payment
    "付款", "支付", "扣款", "扣费", "扣費", "购买", "購買", "下单", "下單", "结账", "结算",
    "充值", "充钱", "续费", "转账", "轉帳", "汇款", "打款", "发红包", "发送红包", "开通会员",
    "付费", "提交订单", "确认支付", "确认转账", "立即付款", "立即支付", "开通免密", "自动续费",
    "授权扣款", "授权支付", "提现", "借款", "贷款", "还款",
    "pay now", "checkout", "place order", "confirm payment", "transfer funds", "wire transfer",
    # Trading / Crypto / Signing
    "买入委托", "卖出委托", "提交委托", "下单委托", "确认签名", "签名交易", "授权交易", "清空仓位",
    "place buy order", "place sell order", "submit order", "sign transaction", "approve spending",
    # Destructive Deletion / Irreversible Account Actions
    "永久删除", "彻底删除", "清空回收站", "格式化", "注销账号", "注销账户", "删除账户", "卸载",
    "delete permanently", "empty recycle bin", "delete account", "format disk", "uninstall",
)

# Safe compound exclusions so settings/view labels never false-trigger
_SAFE_EXCLUSIONS = (
    "付款方式", "支付方式", "支付设置", "支付管理", "账单", "订单详情", "我的订单", "历史订单",
    "删除线", "已删除", "购物车", "收藏", "取消支付", "取消付款", "取消订单", "暂不支付",
    "payment method", "payment settings", "billing history", "order history", "cancel payment",
)

_UIA_CLSID = "{FF48DBA4-60EF-4201-AA87-54103EEF594E}"
_UIA_IID = "{30CBE57D-D9D0-452A-AB13-7AC5AC4825EE}"
_UIA_CACHE_PROPS = (
    30002,  # ProcessId
    30003,  # ControlType
    30005,  # Name
    30010,  # IsEnabled
    30012,  # ClassName
    30013,  # HelpText
    30019,  # IsPassword
)


@dataclass
class UiaPointInfo:
    pid: int = 0
    control_type: int = 0
    name: str = ""
    help_text: str = ""
    class_name: str = ""
    is_enabled: bool = True
    is_password: bool = False
    dialog_title: str = ""


def _vcall(obj: c_void_p, idx: int, restype: Any, *argtypes: Any) -> Any:
    vtbl = ctypes.cast(obj, POINTER(POINTER(c_void_p))).contents
    return ctypes.WINFUNCTYPE(restype, c_void_p, *argtypes)(vtbl[idx])


def _release_com(ptr: c_void_p) -> None:
    if ptr and ptr.value:
        try:
            _vcall(ptr, 2, c_ulong)(ptr)
        except Exception:
            pass


def _read_cached_element(el: c_void_p, oleaut32: Any) -> UiaPointInfo:
    """Read only the 7 cached non-value properties from an IUIAutomationElement (verified x64 vtable slots)."""
    pid, ctype, en, pw = c_int(0), c_int(0), c_int(1), c_int(0)
    bn, bc, bh = c_void_p(), c_void_p(), c_void_p()
    _vcall(el, 52, c_long, POINTER(c_int))(el, byref(pid))
    _vcall(el, 53, c_long, POINTER(c_int))(el, byref(ctype))
    _vcall(el, 55, c_long, POINTER(c_void_p))(el, byref(bn))
    _vcall(el, 60, c_long, POINTER(c_int))(el, byref(en))
    _vcall(el, 62, c_long, POINTER(c_void_p))(el, byref(bc))
    _vcall(el, 63, c_long, POINTER(c_void_p))(el, byref(bh))
    _vcall(el, 67, c_long, POINTER(c_int))(el, byref(pw))

    def _bstr(b: c_void_p) -> str:
        if not b.value:
            return ""
        s = ctypes.wstring_at(b.value)
        oleaut32.SysFreeString(b)
        return s

    return UiaPointInfo(
        pid=pid.value,
        control_type=ctype.value,
        name=_bstr(bn)[:120],
        is_enabled=bool(en.value),
        class_name=_bstr(bc)[:64],
        help_text=_bstr(bh)[:120],
        is_password=bool(pw.value),
    )


def _match_risk_keyword(text: str) -> str | None:
    low = (text or "").strip().lower()
    if not low:
        return None
    for safe in _SAFE_EXCLUSIONS:
        if safe in low:
            low = low.replace(safe, " ")
    for kw in _HIGH_RISK_KW:
        if kw in low:
            return kw
    return None


def primary_screen_pixels() -> tuple[int, int]:
    """Return physical primary monitor resolution `(w, h)`."""
    if sys.platform != "win32":
        return 1920, 1080
    try:
        u32 = ctypes.windll.user32
        w = int(u32.GetSystemMetrics(0))
        h = int(u32.GetSystemMetrics(1))
        return (w if w > 0 else 1920), (h if h > 0 else 1080)
    except Exception:
        return 1920, 1080


class UiaRiskProbe:
    """50ms bounded single-point local UIA probe on a dedicated MTA COM thread (zero tree crawl)."""

    def __init__(self, *, enabled: bool = True, budget_ms: int = 50) -> None:
        self.enabled = enabled
        self.budget_ms = max(20, min(150, budget_ms))
        self._q: queue.Queue[tuple[str, int, int, float, queue.Queue[UiaPointInfo | None]]] = queue.Queue(maxsize=2)
        self._started = False
        self._lock = threading.Lock()

    def _ensure_worker(self) -> None:
        if self._started or sys.platform != "win32":
            return
        with self._lock:
            if self._started:
                return
            self._started = True
            threading.Thread(target=self._worker, name="uia-risk-probe", daemon=True).start()

    def _worker(self) -> None:
        ole32 = ctypes.oledll.ole32
        oleaut32 = ctypes.windll.oleaut32
        try:
            ole32.CoInitializeEx(None, 0x0)  # COINIT_MULTITHREADED
        except Exception:
            return

        uia, cache, walker = c_void_p(), c_void_p(), c_void_p()
        try:
            clsid = _GUID.from_str(_UIA_CLSID)
            iid = _GUID.from_str(_UIA_IID)
            if ole32.CoCreateInstance(byref(clsid), None, 1, byref(iid), byref(uia)) != 0 or not uia.value:
                return
            if _vcall(uia, 20, c_long, POINTER(c_void_p))(uia, byref(cache)) != 0 or not cache.value:
                return
            for pid in _UIA_CACHE_PROPS:
                _vcall(cache, 3, c_long, c_int)(cache, pid)
            _vcall(cache, 7, c_long, c_int)(cache, 1)  # TreeScope_Element
            _vcall(uia, 14, c_long, POINTER(c_void_p))(uia, byref(walker))

            while True:
                kind, x, y, deadline, reply = self._q.get()
                if time.monotonic() >= deadline:
                    try:
                        reply.put_nowait(None)
                    except Exception:
                        pass
                    continue
                info = self._query_once(uia, cache, walker, oleaut32, kind, x, y, deadline)
                try:
                    reply.put_nowait(info)
                except Exception:
                    pass
        except Exception:
            pass
        finally:
            _release_com(walker)
            _release_com(cache)
            _release_com(uia)
            try:
                ole32.CoUninitialize()
            except Exception:
                pass

    def _query_once(
        self,
        uia: c_void_p,
        cache: c_void_p,
        walker: c_void_p,
        oleaut32: Any,
        kind: str,
        x: int,
        y: int,
        deadline: float,
    ) -> UiaPointInfo | None:
        el = c_void_p()
        try:
            if kind == "point":
                hr = _vcall(uia, 11, c_long, _POINT, c_void_p, POINTER(c_void_p))(uia, _POINT(x, y), cache, byref(el))
            else:
                hr = _vcall(uia, 12, c_long, c_void_p, POINTER(c_void_p))(uia, cache, byref(el))
            if hr != 0 or not el.value:
                return None

            info = _read_cached_element(el, oleaut32)

            # Climb up to 5 ancestors to catch password ancestry and enclosing dialog titles
            if walker.value and time.monotonic() < deadline:
                cur = el
                el = c_void_p()  # transferred ownership to cur
                try:
                    for _ in range(5):
                        if time.monotonic() >= deadline:
                            break
                        par = c_void_p()
                        phr = _vcall(walker, 9, c_long, c_void_p, c_void_p, POINTER(c_void_p))(walker, cur, cache, byref(par))
                        if phr != 0 or not par.value:
                            break
                        pinfo = _read_cached_element(par, oleaut32)
                        if pinfo.is_password:
                            info.is_password = True
                        if not info.name and pinfo.name and pinfo.control_type in (50000, 50005, 50011, 50031):
                            info.name = pinfo.name
                            info.control_type = pinfo.control_type
                        if not info.dialog_title and (pinfo.class_name == "#32770" or pinfo.control_type == 50032):
                            if pinfo.name:
                                info.dialog_title = pinfo.name
                        _release_com(cur)
                        cur = par
                finally:
                    _release_com(cur)
            return info
        except Exception:
            return None
        finally:
            _release_com(el)

    def probe_point(self, screen_x: int, screen_y: int) -> UiaPointInfo | None:
        if not self.enabled or sys.platform != "win32":
            return None
        self._ensure_worker()
        reply: queue.Queue[UiaPointInfo | None] = queue.Queue(maxsize=1)
        budget_s = self.budget_ms / 1000.0
        try:
            self._q.put_nowait(("point", int(screen_x), int(screen_y), time.monotonic() + budget_s, reply))
        except queue.Full:
            return None
        try:
            return reply.get(timeout=budget_s)
        except queue.Empty:
            return None

    def probe_focused(self) -> UiaPointInfo | None:
        if not self.enabled or sys.platform != "win32":
            return None
        self._ensure_worker()
        reply: queue.Queue[UiaPointInfo | None] = queue.Queue(maxsize=1)
        budget_s = self.budget_ms / 1000.0
        try:
            self._q.put_nowait(("focused", 0, 0, time.monotonic() + budget_s, reply))
        except queue.Full:
            return None
        try:
            return reply.get(timeout=budget_s)
        except queue.Empty:
            return None

    def evaluate_act_json(self, args_str: str, *, screen_size: tuple[int, int]) -> tuple[str | None, str]:
        """Inspect `act(steps=[...])` locally in <=50ms before execution.

        Returns `(confirm_prompt_if_high_risk, diagnostic_note)`.
        - Never uploads any UIA text to any cloud model.
        - Fails open on non-UIA apps / timeout so normal actions stay fast.
        """
        if not self.enabled or sys.platform != "win32":
            return None, ""
        try:
            obj = json.loads(args_str)
        except Exception:
            return None, ""
        steps = obj.get("steps") if isinstance(obj, dict) else None
        if not isinstance(steps, list) or not steps:
            return None, ""

        phys_w, phys_h = primary_screen_pixels()
        sw, sh = max(1, screen_size[0]), max(1, screen_size[1])
        diag = ""

        for st in steps:
            if not isinstance(st, dict):
                continue
            do = str(st.get("do") or "").strip().lower()

            if do in ("click", "double_click"):
                try:
                    px = int(round(float(st["x"]) * phys_w / sw))
                    py = int(round(float(st["y"]) * phys_h / sh))
                except Exception:
                    continue
                info = self.probe_point(px, py)
                if info is None:
                    continue
                if not info.is_enabled and info.control_type not in (50032, 50033, 50025):
                    diag = f"disabled({info.name or info.control_type})"
                # Check high-risk button / link / menuitem / listitem (require short label for non-button Text/Pane/Group to avoid article false-positives)
                is_strict_ctrl = info.control_type in (50000, 50005, 50007, 50011, 50031)
                is_short_label = info.control_type in (50006, 50020, 50025, 50026, 50033) and len(info.name) <= 22
                combined = f"{info.name} {info.help_text} {info.dialog_title}".strip()
                kw = _match_risk_keyword(combined)
                if kw and (is_strict_ctrl or is_short_label):
                    target_lbl = info.name or info.dialog_title or kw
                    return f"检测到高风险操作「{target_lbl}」（命中安全规则：{kw}），是否确认继续？", f"risk:{kw}"

            elif do == "type_text":
                info = self.probe_focused()
                if info is not None and info.is_password:
                    return "当前焦点为密码输入框，为保护隐私已暂停自动输入，请手动输入或确认。", "risk:password_field"

            elif do == "hotkey":
                keys = str(st.get("keys") or "").strip().lower()
                if keys in ("enter", "return", "space"):
                    info = self.probe_focused()
                    if info is not None:
                        combined = f"{info.name} {info.dialog_title}".strip()
                        kw = _match_risk_keyword(combined)
                        if kw and info.control_type in (50000, 50005, 50011, 50031, 50032):
                            target_lbl = info.name or info.dialog_title or kw
                            return f"按回车将触发高风险按钮「{target_lbl}」（命中安全规则：{kw}），是否确认？", f"risk:enter:{kw}"

        return None, diag


# ---------------------------------------------------------------------------
# 6. Desensitized Local Latency Timeline Ledger (Keep Latest 12 Runs)
# ---------------------------------------------------------------------------

class TimelineLedger:
    """Privacy-safe local latency ledger (only cmd_id / stage / at_ms / delta_ms — ZERO text/coords/images)."""

    MAX_FILES = 12

    def __init__(self, directory: Path = TIMELINES_DIR) -> None:
        self._dir = directory
        self._lock = threading.Lock()
        self._t0 = time.monotonic()
        self._last = self._t0
        self._path: Path | None = None
        try:
            self._dir.mkdir(parents=True, exist_ok=True)
            self._prune()
            self._path = self._dir / f"timeline-{time.strftime('%Y%m%d-%H%M%S')}-{os.getpid()}.jsonl"
        except Exception:
            self._path = None

    def _prune(self) -> None:
        files = sorted(self._dir.glob("timeline-*.jsonl"), key=lambda p: p.stat().st_mtime, reverse=True)
        for old in files[self.MAX_FILES - 1 :]:
            try:
                old.unlink(missing_ok=True)
            except Exception:
                pass

    def record(self, stage: str, *, cmd_id: int = 0, tag: str = "", ms: int | None = None) -> None:
        if self._path is None:
            return
        with self._lock:
            now = time.monotonic()
            row: dict[str, Any] = {
                "cmd_id": int(cmd_id),
                "stage": str(stage),
                "at_ms": int(round((now - self._t0) * 1000)),
                "delta_ms": int(round((now - self._last) * 1000)),
            }
            if tag:
                row["tag"] = str(tag)[:40]
            if ms is not None:
                row["ms"] = int(ms)
            self._last = now
            try:
                with self._path.open("a", encoding="utf-8") as f:
                    f.write(json.dumps(row, ensure_ascii=False) + "\n")
            except Exception:
                pass
