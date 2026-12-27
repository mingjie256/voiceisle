# -*- coding: utf-8 -*-
"""macOS 平台层（voiceisle_win32.py 的 macOS 对应实现）。

提供与 Windows 版同名接口，供 voiceisle_bridge.py / voiceisle_audio.py 等共享模块调用：
  - 密钥保存：优先使用 macOS 钥匙串（security CLI）；钥匙串不可用时回退为本机加密文件。
  - 声纹等二进制加密：openssl AES-256-CBC，密钥保存在钥匙串/回退文件。
  - 前台窗口上下文：NSWorkspace + CGWindowListCopyWindowInfo。
  - 锁屏检测：CGSessionCopyCurrentDictionary。
  - 本机语音朗读：say 命令。
  - 权限检查：屏幕录制 / 辅助功能。
  - 桥接所需的 UiaRiskProbe / TimelineLedger 兼容桩。
"""
from __future__ import annotations

import base64
import ctypes
import json
import os
import secrets
import socket
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parent
KEYCHAIN_SERVICE = "VoiceIsle"
KEYCHAIN_ACCOUNT = "voiceisle"
# 回退文件（钥匙串不可用时使用），权限 0600
FALLBACK_SECRET_DIR = Path.home() / ".voiceisle"


# ---------------------------------------------------------------------------
# 1. 密钥：钥匙串优先，加密文件回退
# ---------------------------------------------------------------------------

def _keychain_set(account: str, secret: str) -> bool:
    try:
        r = subprocess.run(
            ["security", "add-generic-password", "-s", KEYCHAIN_SERVICE, "-a", account, "-w", secret, "-U"],
            capture_output=True, text=True, timeout=8,
        )
        return r.returncode == 0
    except Exception:
        return False


def _keychain_get(account: str) -> str:
    try:
        r = subprocess.run(
            ["security", "find-generic-password", "-s", KEYCHAIN_SERVICE, "-a", account, "-w"],
            capture_output=True, text=True, timeout=8,
        )
        if r.returncode == 0:
            return r.stdout.strip()
    except Exception:
        pass
    return ""


def _keychain_delete(account: str) -> None:
    try:
        subprocess.run(
            ["security", "delete-generic-password", "-s", KEYCHAIN_SERVICE, "-a", account],
            capture_output=True, text=True, timeout=8,
        )
    except Exception:
        pass


def _fallback_key_path() -> Path:
    FALLBACK_SECRET_DIR.mkdir(parents=True, exist_ok=True)
    try:
        os.chmod(FALLBACK_SECRET_DIR, 0o700)
    except Exception:
        pass
    return FALLBACK_SECRET_DIR / ".mac_enc_key"


def _local_enc_key() -> bytes:
    p = _fallback_key_path()
    if p.is_file():
        try:
            raw = p.read_text(encoding="utf-8").strip()
            if raw:
                return raw.encode("utf-8")
        except Exception:
            pass
    key = base64.urlsafe_b64encode(secrets.token_bytes(32)).decode("ascii")
    p.write_text(key, encoding="utf-8")
    try:
        os.chmod(p, 0o600)
    except Exception:
        pass
    return key.encode("utf-8")


def _openssl_run(args: list[str], data: bytes, passphrase: bytes) -> bytes:
    """用 stdin 传数据、环境变量传口令（避免命令行泄露）。"""
    env = dict(os.environ)
    env["VOICEISLE_ENC_PASS"] = passphrase.decode("utf-8", errors="replace")
    cmd = ["openssl", "enc"] + args + ["-pass", "env:VOICEISLE_ENC_PASS"]
    r = subprocess.run(cmd, input=data, capture_output=True, timeout=15, env=env)
    return r.stdout if r.returncode == 0 else b""


def dpapi_protect(plaintext: bytes, *, description: str = "VoiceIsle") -> bytes:
    """macOS 下的加密保存（等价于 Windows DPAPI）：openssl AES-256-CBC。"""
    if not plaintext:
        return plaintext
    key = _local_enc_key()
    enc = _openssl_run(["-aes-256-cbc", "-pbkdf2", "-salt"], plaintext, key)
    return b"LGMAC1:" + base64.b64encode(enc) if enc else plaintext


def dpapi_unprotect(ciphertext: bytes) -> bytes:
    if not ciphertext:
        return ciphertext
    if not ciphertext.startswith(b"LGMAC1:"):
        return ciphertext
    key = _local_enc_key()
    raw = base64.b64decode(ciphertext[7:])
    out = _openssl_run(["-d", "-aes-256-cbc", "-pbkdf2"], raw, key)
    if not out:
        raise OSError("dpapi_unprotect: openssl decrypt failed")
    return out


def _secret_file(root: Path, filename: str) -> Path:
    return Path(root) / filename


def save_secret_dpapi(filename: str, secret: str, *, description: str = "VoiceIsleSecret", root: Path = ROOT) -> Path:
    """保存密钥：优先钥匙串；失败则写入本机加密文件（0600）。"""
    clean = (secret or "").strip()
    account = filename.lstrip(".")
    if not clean:
        _keychain_delete(account)
        p = _secret_file(root, filename)
        try:
            p.unlink()
        except Exception:
            pass
        return p
    if _keychain_set(account, clean):
        # 钥匙串成功时，清掉本地回退文件
        try:
            _secret_file(root, filename).unlink()
        except Exception:
            pass
        return _secret_file(root, filename)
    p = _secret_file(root, filename)
    p.write_bytes(dpapi_protect(clean.encode("utf-8")))
    try:
        os.chmod(p, 0o600)
    except Exception:
        pass
    return p


def load_secret_dpapi(
    filename: str,
    env_key: str,
    *,
    description: str = "VoiceIsleSecret",
    root: Path = ROOT,
    migrate_from_env: bool = True,
) -> str:
    account = filename.lstrip(".")
    val = _keychain_get(account)
    if val:
        return val
    p = _secret_file(root, filename)
    if p.is_file():
        try:
            raw = dpapi_unprotect(p.read_bytes()).decode("utf-8").strip()
            if raw:
                return raw
        except Exception:
            pass
    # 旧版 .env 兼容读取（不修改 .env，避免破坏用户文件）
    env_path = Path(root) / ".env"
    if env_path.is_file():
        try:
            for raw_l in env_path.read_text(encoding="utf-8-sig").splitlines():
                s = raw_l.strip()
                if s and not s.startswith("#") and "=" in s:
                    k, v = s.split("=", 1)
                    if k.strip() == env_key and v.strip():
                        return v.strip()
        except Exception:
            pass
    return os.environ.get(env_key, "").strip()


def save_gateway_key_dpapi(key: str, *, root: Path = ROOT) -> Path:
    return save_secret_dpapi(".gateway_key.dpapi", key, description="VoiceIsleGatewayKey", root=root)


def load_gateway_key_dpapi(*, root: Path = ROOT, migrate_from_env: bool = True) -> str:
    return load_secret_dpapi(".gateway_key.dpapi", "GATEWAY_API_KEY", description="VoiceIsleGatewayKey", root=root, migrate_from_env=migrate_from_env)


def save_asr_key_dpapi(key: str, *, root: Path = ROOT) -> Path:
    return save_secret_dpapi(".asr_key.dpapi", key, description="VoiceIsleASRKey", root=root)


def load_asr_key_dpapi(*, root: Path = ROOT, migrate_from_env: bool = True) -> str:
    return load_secret_dpapi(".asr_key.dpapi", "ASR_API_KEY", description="VoiceIsleASRKey", root=root, migrate_from_env=migrate_from_env)


# ---------------------------------------------------------------------------
# 2. 端口 / 子进程 / 进程组
# ---------------------------------------------------------------------------

def find_free_loopback_port(preferred: int = 18779, span: int = 10) -> int:
    for port in range(int(preferred), int(preferred) + max(1, int(span))):
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
            try:
                s.bind(("127.0.0.1", port))
                return port
            except OSError:
                continue
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


class ChildProcessJob:
    """macOS 下的子进程管理（对应 Windows Job Object）。"""

    def __init__(self) -> None:
        self._procs: list[subprocess.Popen[Any]] = []
        self._lock = threading.Lock()

    @property
    def active(self) -> bool:
        with self._lock:
            self._procs = [p for p in self._procs if p.poll() is None]
            return bool(self._procs)

    def assign_popen(self, proc: Any) -> bool:
        with self._lock:
            self._procs.append(proc)
        return True

    def close(self) -> None:
        with self._lock:
            procs = list(self._procs)
            self._procs.clear()
        for p in procs:
            try:
                if p.poll() is None:
                    p.terminate()
            except Exception:
                pass
        deadline = time.time() + 2.0
        for p in procs:
            try:
                p.wait(timeout=max(0.1, deadline - time.time()))
            except Exception:
                try:
                    p.kill()
                except Exception:
                    pass


# ---------------------------------------------------------------------------
# 3. 前台窗口上下文（对应 Win 的 _get_windows_context_full）
# ---------------------------------------------------------------------------

_IGNORE_APP_NAMES = {"Dock", "Window Server", "控制中心", "Control Center", "通知中心", "Notification Center"}


def get_foreground_context() -> tuple[str, str, str]:
    """返回 (hint_line, fg_proc, fg_title)。fg_proc 为小写 bundle id（或 app 名）。"""
    try:
        from AppKit import NSWorkspace
        from Quartz import (
            CGWindowListCopyWindowInfo,
            kCGNullWindowID,
            kCGWindowListExcludeDesktopElements,
            kCGWindowListOptionOnScreenOnly,
        )

        app = NSWorkspace.sharedWorkspace().frontmostApplication()
        app_name = str(app.localizedName() or "")
        bundle = str(app.bundleIdentifier() or "")
        pid = int(app.processIdentifier())
        fg_proc = bundle.lower() if bundle else app_name.lower()

        wins = CGWindowListCopyWindowInfo(
            kCGWindowListOptionOnScreenOnly | kCGWindowListExcludeDesktopElements, kCGNullWindowID
        ) or []
        fg_title = ""
        others: list[str] = []
        for w in wins:
            try:
                if int(w.get("kCGWindowLayer", 99)) != 0:
                    continue
                owner = str(w.get("kCGWindowOwnerName") or "")
                name = str(w.get("kCGWindowName") or "").strip()
                owner_pid = int(w.get("kCGWindowOwnerPID") or 0)
                if owner_pid == pid:
                    if name and not fg_title:
                        fg_title = name[:48]
                    continue
                if name and owner and owner not in _IGNORE_APP_NAMES and owner not in ("声屿 VoiceIsle", "VoiceIsle"):
                    short = f"{owner} - {name}"[:40]
                    if short not in others:
                        others.append(short)
                    if len(others) >= 5:
                        break
            except Exception:
                continue
        fg_part = f"{fg_title or app_name or '桌面'}" + (f" ({fg_proc})" if fg_proc else "")
        hint = f"[Mac焦点] 当前激活: {fg_part}" + (f" | 已开窗口: {' / '.join(others)}" if others else "")
        return hint, fg_proc, fg_title
    except Exception:
        return "", "", ""


# ---------------------------------------------------------------------------
# 4. 锁屏 / 权限
# ---------------------------------------------------------------------------

def is_screen_locked() -> bool:
    try:
        from Quartz import CGSessionCopyCurrentDictionary
        d = CGSessionCopyCurrentDictionary()
        if d:
            return bool(d.get("CGSSessionScreenIsLocked", False))
    except Exception:
        pass
    return False


def is_windows_screen_locked() -> bool:
    """历史命名兼容；在 macOS 上返回真实锁屏状态。"""
    return is_screen_locked()


def _appservices():
    try:
        lib = ctypes.CDLL("/System/Library/Frameworks/ApplicationServices.framework/ApplicationServices")
        lib.AXIsProcessTrusted.restype = ctypes.c_bool
        return lib
    except Exception:
        return None


def accessibility_trusted() -> bool:
    lib = _appservices()
    if lib is None:
        return False
    try:
        return bool(lib.AXIsProcessTrusted())
    except Exception:
        return False


def screen_capture_trusted() -> bool:
    try:
        import Quartz
        if hasattr(Quartz, "CGPreflightScreenCaptureAccess"):
            return bool(Quartz.CGPreflightScreenCaptureAccess())
    except Exception:
        pass
    return False


def request_screen_capture() -> None:
    try:
        import Quartz
        if hasattr(Quartz, "CGRequestScreenCaptureAccess"):
            Quartz.CGRequestScreenCaptureAccess()
    except Exception:
        pass


def request_accessibility() -> None:
    """打开系统设置里的辅助功能授权页面（并触发系统授权提示）。"""
    lib = _appservices()
    if lib is not None and hasattr(lib, "AXIsProcessTrustedWithOptions"):
        try:
            class _Opts(dict):
                pass
            # 简化：先用 open 跳转设置页，系统弹窗由首次调用 CGEvent 时触发
        except Exception:
            pass
    open_permission_panel("accessibility")


def open_permission_panel(kind: str = "accessibility") -> None:
    urls = {
        "accessibility": "x-apple.systempreferences:com.apple.preference.security?Privacy_Accessibility",
        "screen": "x-apple.systempreferences:com.apple.preference.security?Privacy_ScreenCapture",
        "microphone": "x-apple.systempreferences:com.apple.preference.security?Privacy_Microphone",
        "input": "x-apple.systempreferences:com.apple.preference.security?Privacy_ListenEvent",
    }
    url = urls.get(kind, urls["accessibility"])
    try:
        subprocess.Popen(["open", url], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    except Exception:
        pass


# ---------------------------------------------------------------------------
# 5. 屏幕尺寸
# ---------------------------------------------------------------------------

def primary_screen_pixels() -> tuple[int, int]:
    """返回主屏像素尺寸（Retina 物理像素）。"""
    try:
        from AppKit import NSScreen
        scr = NSScreen.mainScreen()
        if scr is not None:
            f = scr.frame()
            # backingScaleFactor 在 NSScreen 上可用
            try:
                scale = float(scr.backingScaleFactor())
            except Exception:
                scale = 1.0
            return int(f.size.width * scale), int(f.size.height * scale)
    except Exception:
        pass
    return 1440, 900


def screen_points_size() -> tuple[float, float]:
    try:
        from AppKit import NSScreen
        scr = NSScreen.mainScreen()
        if scr is not None:
            f = scr.frame()
            return float(f.size.width), float(f.size.height)
    except Exception:
        pass
    return 1440.0, 900.0


# ---------------------------------------------------------------------------
# 6. 本机 TTS（替代 SAPI）
# ---------------------------------------------------------------------------

class NativeTTS:
    """使用 macOS `say` 的朗读；可异步打断。"""

    def __init__(self, *, enabled: bool = False, rate: int = 2) -> None:
        self.enabled = enabled
        self.rate = rate
        self._proc: subprocess.Popen[Any] | None = None
        self._lock = threading.Lock()
        self._voice = os.environ.get("VOICEISLE_TTS_VOICE", "Tingting")

    def speak(self, text: str) -> None:
        if not self.enabled:
            return
        clean = " ".join((text or "").strip().split())
        if not clean:
            return
        self.stop()
        cmd = ["say"]
        if self._voice:
            cmd += ["-v", self._voice]
        # say 语速：默认约 180 字/分钟，rate 参数 -10..+10 映射到 120..260
        wpm = int(max(110, min(300, 180 + 8 * int(self.rate))))
        cmd += ["-r", str(wpm), clean[:160]]
        try:
            with self._lock:
                self._proc = subprocess.Popen(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        except Exception:
            self._proc = None

    def stop(self) -> None:
        with self._lock:
            p = self._proc
            self._proc = None
        if p is not None and p.poll() is None:
            try:
                p.terminate()
            except Exception:
                pass

    def close(self) -> None:
        self.stop()


# ---------------------------------------------------------------------------
# 7. 桥接兼容桩：UiaRiskProbe / TimelineLedger
# ---------------------------------------------------------------------------

class UiaRiskProbe:
    """macOS 版没有 Windows UIA；保留接口，禁用风险探测（返回 disabled）。"""

    def __init__(self, *, enabled: bool = True, budget_ms: int = 50) -> None:
        self.enabled = False
        self.budget_ms = budget_ms

    def evaluate_act_json(self, args_str: str, *, screen_size: tuple[int, int]) -> tuple[str | None, str]:
        return None, "disabled(macos)"


class TimelineLedger:
    """简单时间线记录（JSON Lines），接口与 Windows 版一致。"""

    def __init__(self, directory: Path | None = None) -> None:
        self.directory = Path(directory) if directory else (Path.home() / "Library" / "Logs" / "VoiceIsle")
        self._file = self.directory / "timeline.jsonl"
        self._lock = threading.Lock()
        try:
            self.directory.mkdir(parents=True, exist_ok=True)
        except Exception:
            pass

    def record(self, stage: str, *, cmd_id: int = 0, tag: str = "", ms: int | None = None) -> None:
        line = json.dumps({"ts": time.time(), "stage": stage, "cmd_id": cmd_id, "tag": tag, "ms": ms}, ensure_ascii=False)
        try:
            with self._lock, self._file.open("a", encoding="utf-8") as f:
                f.write(line + "\n")
        except Exception:
            pass
