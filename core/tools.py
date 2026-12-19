"""Whitelisted tools, Windows system integrations, argument validation, and verification."""

from __future__ import annotations

import base64
from concurrent.futures import ThreadPoolExecutor
import ctypes
from ctypes import wintypes
from dataclasses import dataclass
from datetime import datetime
from difflib import SequenceMatcher
from email.utils import parsedate_to_datetime
import ipaddress
import os
from pathlib import Path
import re
import shutil
import socket
import subprocess
import threading
import time
from typing import Any, Callable
from urllib.parse import parse_qs, quote_plus, urlparse
from urllib.robotparser import RobotFileParser
import webbrowser
try:
    import winreg
except ImportError:  # Linux test environment
    winreg = None  # type: ignore
import xml.etree.ElementTree as ET

try:
    from bs4 import BeautifulSoup
except ImportError:
    BeautifulSoup = None  # type: ignore
try:
    import httpx
except ImportError:
    httpx = None  # type: ignore
try:
    import mss
except ImportError:
    mss = None  # type: ignore
try:
    from PIL import Image
except ImportError:
    Image = None  # type: ignore
try:
    import psutil
except ImportError:
    psutil = None  # type: ignore

from core.config import (
    geocode_city_sync,
    get_named_folders,
    is_path_allowed,
    load_config,
)
from core.documents import create_document_file, edit_document_file, read_document_file
from core.memory import MemoryStore
from core.learning_engine import LearningEngine
from core.windows_ctrl import (
    BROWSER_PROCESS_MAP,
    build_installed_apps_index,
    close_apps_gracefully,
    close_tab_native,
    close_window_native,
    find_matching_windows,
    focus_window_native,
    list_installed_browsers,
    list_open_windows_native,
    resolve_app_target,
    switch_tab_native,
)

_ACTIVE_SESSION_CONTEXT: Any = None
_DIAGNOSTICS_PROVIDER: Callable[[], dict[str, Any]] | None = None


def bind_session_context(ctx: Any) -> None:
    """Bind current active SessionContext so context-aware tools (like close_tab) can inspect last opened targets."""
    global _ACTIVE_SESSION_CONTEXT
    _ACTIVE_SESSION_CONTEXT = ctx


def get_bound_session_context() -> Any:
    return _ACTIVE_SESSION_CONTEXT


def bind_diagnostics_provider(fn: Callable[[], dict[str, Any]] | None) -> None:
    """Bind server runtime diagnostics callback for EDITH self-check tool."""
    global _DIAGNOSTICS_PROVIDER
    _DIAGNOSTICS_PROVIDER = fn

# --- Safety Constants ---
FORBIDDEN_EXECUTABLES = {
    "cmd",
    "cmd.exe",
    "powershell",
    "powershell.exe",
    "pwsh",
    "pwsh.exe",
    "bash",
    "bash.exe",
    "sh",
    "sh.exe",
    "wsl",
    "wsl.exe",
    "wscript",
    "wscript.exe",
    "cscript",
    "cscript.exe",
    "mshta",
    "mshta.exe",
    "reg",
    "reg.exe",
    "regedit",
    "regedit.exe",
    "rundll32",
    "rundll32.exe",
    "msiexec",
    "msiexec.exe",
}

FORBIDDEN_FILE_EXTENSIONS = {
    ".exe",
    ".bat",
    ".cmd",
    ".ps1",
    ".psm1",
    ".psd1",
    ".vbs",
    ".vbe",
    ".js",
    ".jse",
    ".wsf",
    ".wsh",
    ".msi",
    ".msp",
    ".scr",
    ".pif",
    ".com",
    ".hta",
    ".reg",
    ".cpl",
    ".msc",
    ".jar",
    ".py",
    ".pyw",
    ".lnk",
    ".sh",
}

CRITICAL_PROCESSES = {
    "system",
    "idle",
    "smss.exe",
    "csrss.exe",
    "wininit.exe",
    "services.exe",
    "lsass.exe",
    "svchost.exe",
    "winlogon.exe",
    "explorer.exe",
    "dwm.exe",
    "fontdrvhost.exe",
    "sihost.exe",
    "taskmgr.exe",
}

# Known UWP / alias process names for verification after launch
APP_PROCESS_HINTS: dict[str, tuple[str, ...]] = {
    "calc.exe": ("calculatorapp.exe", "calculator.exe", "calc.exe"),
    "calculator": ("calculatorapp.exe", "calculator.exe", "calc.exe"),
    "ms-settings:": ("systemsettings.exe",),
    "settings": ("systemsettings.exe",),
    "ms-screenclip:": ("screenclippinghost.exe", "snippingtool.exe"),
    "snipping tool": ("screenclippinghost.exe", "snippingtool.exe"),
    "ms-clock:": ("time.exe",),
    "ms-windows-store:": ("winstore.app.exe",),
    "notepad.exe": ("notepad.exe",),
    "mspaint.exe": ("mspaint.exe",),
    "msedge.exe": ("msedge.exe",),
    "chrome.exe": ("chrome.exe",),
    "firefox.exe": ("firefox.exe",),
    "code.exe": ("code.exe",),
    "explorer.exe": ("explorer.exe",),
    "taskmgr.exe": ("taskmgr.exe",),
    "spotify:": ("spotify.exe",),
}

# --- Win32 SendInput Definitions ---
INPUT_KEYBOARD = 1
KEYEVENTF_EXTENDEDKEY = 0x0001
KEYEVENTF_KEYUP = 0x0002
KEYEVENTF_UNICODE = 0x0004

VK_CODES: dict[str, int] = {
    "backspace": 0x08,
    "tab": 0x09,
    "enter": 0x0D,
    "shift": 0x10,
    "ctrl": 0x11,
    "alt": 0x12,
    "escape": 0x1B,
    "space": 0x20,
    "pageup": 0x21,
    "pagedown": 0x22,
    "end": 0x23,
    "home": 0x24,
    "left": 0x25,
    "up": 0x26,
    "right": 0x27,
    "down": 0x28,
    "printscreen": 0x2C,
    "delete": 0x2E,
    "win": 0x5B,
    "f1": 0x70,
    "f2": 0x71,
    "f3": 0x72,
    "f4": 0x73,
    "f5": 0x74,
    "f6": 0x75,
    "f7": 0x76,
    "f8": 0x77,
    "f9": 0x78,
    "f10": 0x79,
    "f11": 0x7A,
    "f12": 0x7B,
    "volumemute": 0xAD,
    "volumedown": 0xAE,
    "volumeup": 0xAF,
    "nexttrack": 0xB0,
    "prevtrack": 0xB1,
    "playpause": 0xB3,
}
# Add letter keys A-Z for allowed combos
for _ch in "abcdefghijklmnopqrstuvwxyz":
    VK_CODES[_ch] = ord(_ch.upper())

EXTENDED_KEYS = {
    "pageup",
    "pagedown",
    "end",
    "home",
    "left",
    "up",
    "right",
    "down",
    "delete",
    "printscreen",
    "win",
    "volumemute",
    "volumedown",
    "volumeup",
    "nexttrack",
    "prevtrack",
    "playpause",
}

ALLOWED_SINGLE_KEYS = {
    "enter",
    "tab",
    "escape",
    "space",
    "backspace",
    "delete",
    "up",
    "down",
    "left",
    "right",
    "home",
    "end",
    "pageup",
    "pagedown",
    "printscreen",
    "playpause",
    "nexttrack",
    "prevtrack",
    "volumeup",
    "volumedown",
    "volumemute",
    *{f"f{i}" for i in range(1, 13)},
}

ALLOWED_KEY_COMBOS = {
    "ctrl+c",
    "ctrl+v",
    "ctrl+x",
    "ctrl+z",
    "ctrl+y",
    "ctrl+a",
    "ctrl+s",
    "ctrl+f",
    "ctrl+n",
    "ctrl+t",
    "ctrl+w",
    "ctrl+tab",
    "ctrl+shift+tab",
    "alt+tab",
    "win+d",
}

KEY_ALIASES = {
    "control": "ctrl",
    "lctrl": "ctrl",
    "rctrl": "ctrl",
    "esc": "escape",
    "return": "enter",
    "del": "delete",
    "pgup": "pageup",
    "pgdn": "pagedown",
    "windows": "win",
    "super": "win",
    "lwin": "win",
    "spacebar": "space",
    "play": "playpause",
    "pause": "playpause",
    "play_pause": "playpause",
    "mute": "volumemute",
}


class _MOUSEINPUT(ctypes.Structure):
    _fields_ = [
        ("dx", wintypes.LONG),
        ("dy", wintypes.LONG),
        ("mouseData", wintypes.DWORD),
        ("dwFlags", wintypes.DWORD),
        ("time", wintypes.DWORD),
        ("dwExtraInfo", ctypes.c_size_t),
    ]


class _KEYBDINPUT(ctypes.Structure):
    _fields_ = [
        ("wVk", wintypes.WORD),
        ("wScan", wintypes.WORD),
        ("dwFlags", wintypes.DWORD),
        ("time", wintypes.DWORD),
        ("dwExtraInfo", ctypes.c_size_t),
    ]


class _HARDWAREINPUT(ctypes.Structure):
    _fields_ = [
        ("uMsg", wintypes.DWORD),
        ("wParamL", wintypes.WORD),
        ("wParamH", wintypes.WORD),
    ]


class _INPUT_UNION(ctypes.Union):
    _fields_ = [
        ("mi", _MOUSEINPUT),
        ("ki", _KEYBDINPUT),
        ("hi", _HARDWAREINPUT),
    ]


class _INPUT(ctypes.Structure):
    _fields_ = [
        ("type", wintypes.DWORD),
        ("union", _INPUT_UNION),
    ]


def _send_inputs(inputs: list[_INPUT]) -> int:
    if not inputs:
        return 0
    arr = (_INPUT * len(inputs))(*inputs)
    return int(ctypes.windll.user32.SendInput(len(inputs), arr, ctypes.sizeof(_INPUT)))


def _make_vk_input(vk: int, key_up: bool = False, extended: bool = False) -> _INPUT:
    flags = 0
    if extended:
        flags |= KEYEVENTF_EXTENDEDKEY
    if key_up:
        flags |= KEYEVENTF_KEYUP
    inp = _INPUT()
    inp.type = INPUT_KEYBOARD
    inp.union.ki = _KEYBDINPUT(wVk=vk, wScan=0, dwFlags=flags, time=0, dwExtraInfo=0)
    return inp


def _make_unicode_input(char_code: int, key_up: bool = False) -> _INPUT:
    flags = KEYEVENTF_UNICODE | (KEYEVENTF_KEYUP if key_up else 0)
    inp = _INPUT()
    inp.type = INPUT_KEYBOARD
    inp.union.ki = _KEYBDINPUT(wVk=0, wScan=char_code, dwFlags=flags, time=0, dwExtraInfo=0)
    return inp


# --- Core Audio Helpers ---
def _with_endpoint_volume(fn: Callable[[Any], Any]) -> Any:
    import comtypes
    from comtypes import CLSCTX_ALL
    from pycaw.pycaw import AudioUtilities, IAudioEndpointVolume

    comtypes.CoInitialize()
    try:
        speakers = AudioUtilities.GetSpeakers()
        if hasattr(speakers, "EndpointVolume"):
            volume_iface = speakers.EndpointVolume
        else:
            interface = speakers.Activate(IAudioEndpointVolume._iid_, CLSCTX_ALL, None)
            volume_iface = ctypes.cast(interface, ctypes.POINTER(IAudioEndpointVolume))
        return fn(volume_iface)
    finally:
        comtypes.CoUninitialize()


def get_system_mute_and_volume() -> tuple[bool, int | None]:
    """Return (is_muted, volume_percent_0_to_100)."""
    try:
        def _read(ep: Any) -> tuple[bool, int]:
            muted = bool(ep.GetMute())
            level = int(round(ep.GetMasterVolumeLevelScalar() * 100))
            return muted, level

        return _with_endpoint_volume(_read)
    except Exception:
        return False, None


# --- App Resolution Helpers ---
def _lookup_app_paths_registry(exe_name: str) -> str | None:
    subkey = f"SOFTWARE\\Microsoft\\Windows\\CurrentVersion\\App Paths\\{exe_name}"
    if winreg is None:
        return None
    for hive in (winreg.HKEY_CURRENT_USER, winreg.HKEY_LOCAL_MACHINE):
        try:
            with winreg.OpenKey(hive, subkey) as key:
                val, _ = winreg.QueryValueEx(key, "")
                if val:
                    cleaned = str(val).strip().strip('"')
                    if Path(cleaned).exists():
                        return cleaned
        except OSError:
            continue
    return None


def _resolve_executable(target: str) -> str | None:
    """Resolve safe GUI executable without invoking a shell."""
    cleaned = target.strip().strip('"')
    exe_base = Path(cleaned).name.lower()
    if exe_base in FORBIDDEN_EXECUTABLES or Path(cleaned).stem.lower() in FORBIDDEN_EXECUTABLES:
        return None

    candidate_path = Path(os.path.expandvars(cleaned)).expanduser()
    if candidate_path.is_file():
        return str(candidate_path)

    which_hit = shutil.which(cleaned)
    if which_hit and Path(which_hit).suffix.lower() == ".exe":
        return which_hit

    exe_name = cleaned if cleaned.lower().endswith(".exe") else f"{cleaned}.exe"
    if exe_name.lower() in FORBIDDEN_EXECUTABLES:
        return None

    which_exe = shutil.which(exe_name)
    if which_exe:
        return which_exe

    reg_hit = _lookup_app_paths_registry(exe_name)
    if reg_hit:
        return reg_hit

    # Common user/system GUI install locations
    search_bases = [
        Path(os.environ.get("LOCALAPPDATA", "")) / "Programs",
        Path(os.environ.get("ProgramFiles", "C:\\Program Files")),
        Path(os.environ.get("ProgramFiles(x86)", "C:\\Program Files (x86)")),
    ]
    for base in search_bases:
        if not base.exists():
            continue
        direct_hits = list(base.glob(f"*/{exe_name}"))
        if direct_hits:
            return str(direct_hits[0])
    return None


def _is_process_running(names: tuple[str, ...]) -> bool:
    targets = {n.lower() for n in names if n}
    for proc in psutil.process_iter(["name"]):
        try:
            pname = (proc.info.get("name") or "").lower()
            if pname in targets:
                return True
        except (psutil.NoSuchProcess, psutil.AccessDenied):
            continue
    return False


# --- Tool Implementations ---
def tool_open_app(args: dict[str, Any], _memory: MemoryStore) -> dict[str, Any]:
    raw_name = str(args.get("name", "")).strip()
    if not raw_name or len(raw_name) > 80:
        return {"ok": False, "verified": False, "message": "Invalid app name."}
    if any(ch in raw_name for ch in ("&", "|", ";", ">", "<", "`", "\n", "\r")):
        return {"ok": False, "verified": False, "message": "Invalid characters in app name."}

    normalized = raw_name.lower()
    if normalized in FORBIDDEN_EXECUTABLES or Path(normalized).stem in FORBIDDEN_EXECUTABLES:
        return {
            "ok": False,
            "verified": False,
            "message": f"Refused to launch shell/system interpreter '{raw_name}'.",
        }

    hit, suggestions = resolve_app_target(raw_name, include_protocols=True)
    if not hit:
        # Fallback to explicit PATH/shortcut lookup if configured
        cfg = load_config()
        shortcuts = {k.lower(): v for k, v in (cfg.get("app_shortcuts") or {}).items()}
        tgt = shortcuts.get(normalized, raw_name)
        exe_fallback = _resolve_executable(tgt) if ("\\" not in tgt and "/" not in tgt or normalized in shortcuts) else None
        if exe_fallback:
            hit = {
                "name": raw_name,
                "name_lower": normalized,
                "target": exe_fallback,
                "exe_name": Path(exe_fallback).name.lower(),
                "stem": Path(exe_fallback).stem.lower(),
                "kind": "exe",
                "source": "fallback",
            }
        else:
            sugg_txt = f" Closest installed apps: {', '.join(suggestions)}." if suggestions else ""
            return {
                "ok": False,
                "verified": False,
                "message": f"'{raw_name}' is not installed or could not be found.{sugg_txt}",
                "data": {"app": raw_name, "installed": False, "suggestions": suggestions},
            }

    target = hit["target"]
    target_lower = target.lower().strip()
    if target_lower in FORBIDDEN_EXECUTABLES or Path(target_lower).stem in FORBIDDEN_EXECUTABLES:
        return {"ok": False, "verified": False, "message": f"Target '{target}' is blocked by safety rules."}

    if hit["kind"] == "protocol" or re.match(r"^[a-zA-Z][a-zA-Z0-9+.-]*:$", target_lower):
        allowed_protocols = {"ms-settings:", "ms-screenclip:", "spotify:", "ms-clock:", "ms-windows-store:"}
        cfg = load_config()
        shortcuts_l = {k.lower() for k in (cfg.get("app_shortcuts") or {})}
        if target_lower not in allowed_protocols and normalized not in shortcuts_l and hit["name_lower"] not in shortcuts_l:
            return {"ok": False, "verified": False, "message": f"Protocol '{target}' is not allowed."}
        try:
            os.startfile(target)  # noqa: S606 - validated protocol
        except OSError as exc:
            return {"ok": False, "verified": False, "message": f"Failed to open {raw_name}: {exc}"}

        time.sleep(0.6)
        hints = APP_PROCESS_HINTS.get(target_lower) or APP_PROCESS_HINTS.get(normalized, ())
        verified = _is_process_running(hints) if hints else True
        wins = find_matching_windows(hit["name"])
        win_info = wins[0] if wins else None
        return {
            "ok": True,
            "verified": verified or bool(win_info),
            "message": f"Opened {hit['name']}.",
            "data": {
                "app": hit["name"],
                "target": target,
                "process_name": hints[0] if hints else hit["exe_name"],
                "process_verified": verified,
                "window": win_info,
            },
        }

    exe_path = target
    exe_name = Path(exe_path).name.lower()
    if exe_name in FORBIDDEN_EXECUTABLES or not Path(exe_path).exists():
        return {"ok": False, "verified": False, "message": f"Executable for '{hit['name']}' is unavailable."}

    try:
        creationflags = getattr(subprocess, "DETACHED_PROCESS", 0) | getattr(
            subprocess, "CREATE_NEW_PROCESS_GROUP", 0
        )
        proc = subprocess.Popen(
            [exe_path],
            shell=False,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            creationflags=creationflags,
        )
    except OSError as exc:
        return {"ok": False, "verified": False, "message": f"Failed to launch {hit['name']}: {exc}"}

    time.sleep(0.7)
    hints = APP_PROCESS_HINTS.get(exe_name) or APP_PROCESS_HINTS.get(normalized) or (exe_name,)
    running = _is_process_running(hints) or (proc.poll() is None)
    wins = find_matching_windows(hit["stem"]) or find_matching_windows(hit["name"])
    win_info = wins[0] if wins else None
    if not running and not win_info:
        return {
            "ok": False,
            "verified": False,
            "message": f"Launched {hit['name']} ({exe_name}), but process exited immediately.",
        }

    return {
        "ok": True,
        "verified": True,
        "message": f"Opened {hit['name']} ({exe_name}) and verified it is running.",
        "data": {
            "app": hit["name"],
            "exe": exe_path,
            "process_name": exe_name,
            "pid": proc.pid,
            "window": win_info,
        },
    }


def tool_open_url(args: dict[str, Any], _memory: MemoryStore) -> dict[str, Any]:
    raw_url = str(args.get("url", "")).strip()
    browser_req = str(args.get("browser", "")).strip()
    if not raw_url or len(raw_url) > 500 or any(c.isspace() for c in raw_url):
        return {"ok": False, "verified": False, "message": "Invalid URL."}

    parsed = urlparse(raw_url)
    if not parsed.scheme:
        if re.match(r"^[a-zA-Z0-9.-]+\.[a-zA-Z]{2,}(/.*)?$", raw_url):
            raw_url = f"https://{raw_url}"
            parsed = urlparse(raw_url)
        else:
            return {"ok": False, "verified": False, "message": "URL must start with http:// or https://."}

    if parsed.scheme.lower() not in ("http", "https") or not parsed.netloc:
        return {
            "ok": False,
            "verified": False,
            "message": f"Blocked URL scheme '{parsed.scheme}'. Only http and https are allowed.",
        }

    if browser_req:
        hit, suggestions = resolve_app_target(browser_req, include_protocols=False)
        installed_browsers = [b["name"] for b in list_installed_browsers()]
        if not hit:
            return {
                "ok": False,
                "verified": False,
                "message": (
                    f"{browser_req} does not appear to be installed. "
                    + (f"Installed browsers: {', '.join(installed_browsers)}." if installed_browsers else f"Closest: {', '.join(suggestions)}.")
                ),
                "data": {"browser": browser_req, "installed": False, "installed_browsers": installed_browsers},
            }
        exe_path = hit["target"]
        try:
            creationflags = getattr(subprocess, "DETACHED_PROCESS", 0) | getattr(
                subprocess, "CREATE_NEW_PROCESS_GROUP", 0
            )
            proc = subprocess.Popen(
                [exe_path, "--new-tab", raw_url],
                shell=False,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                creationflags=creationflags,
            )
        except OSError as exc:
            return {"ok": False, "verified": False, "message": f"Failed to open URL in {hit['name']}: {exc}"}

        time.sleep(0.8)
        proc_ok = _is_process_running((hit["exe_name"],)) or (proc.poll() is None)
        wins = find_matching_windows(hit["stem"]) or find_matching_windows(hit["name"])
        win_info = wins[0] if wins else None
        return {
            "ok": bool(proc_ok or win_info),
            "verified": bool(proc_ok and win_info),
            "message": f"Opened {raw_url} in {hit['name']}.",
            "data": {
                "url": raw_url,
                "browser": hit["name"],
                "process_name": hit["exe_name"],
                "window": win_info,
            },
        }

    opened = webbrowser.open(raw_url, new=2)
    if not opened:
        return {"ok": False, "verified": False, "message": f"Browser failed to open {raw_url}."}

    time.sleep(0.6)
    all_wins = list_open_windows_native()
    fg_win = next((w for w in all_wins if w.get("is_foreground")), None)
    browser_wins = [w for w in all_wins if w["process_name"].lower() in set().union(*BROWSER_PROCESS_MAP.values())]
    chosen_win = fg_win if (fg_win and fg_win in browser_wins) else (browser_wins[0] if browser_wins else fg_win)
    return {
        "ok": True,
        "verified": True,
        "message": f"Opened {raw_url} in the default browser.",
        "data": {
            "url": raw_url,
            "browser": chosen_win["process_name"] if chosen_win else "default",
            "window": chosen_win,
        },
    }


def tool_close_app(args: dict[str, Any], _memory: MemoryStore) -> dict[str, Any]:
    raw_names = args.get("names")
    single_name = str(args.get("name", "")).strip()
    targets: list[str] = []
    if isinstance(raw_names, list):
        targets.extend(str(n).strip() for n in raw_names if str(n).strip())
    if single_name and single_name not in targets:
        targets.append(single_name)

    if not targets:
        ctx = get_bound_session_context()
        if ctx:
            if getattr(ctx, "last_opened_apps", None):
                targets = list(ctx.last_opened_apps)
            elif getattr(ctx, "last_opened_app", None):
                targets = [str(ctx.last_opened_app)]
    return close_apps_gracefully(
        targets,
        force=bool(args.get("force", False)),
        confirm_unsaved_approved=bool(args.get("confirm_unsaved", False)),
    )


def tool_list_open_windows(args: dict[str, Any], _memory: MemoryStore) -> dict[str, Any]:
    filt = str(args.get("filter", "")).strip()
    wins = list_open_windows_native(filter_query=filt)
    ctx = get_bound_session_context()
    known_tabs = [dict(t) for t in getattr(ctx, "opened_tabs", [])] if ctx else []
    summary_lines = [f"{i + 1}. {w['title']} ({w['process_name']})" for i, w in enumerate(wins[:15])]
    return {
        "ok": True,
        "verified": True,
        "message": (
            f"Found {len(wins)} open window(s)"
            + (f" matching '{filt}'" if filt else "")
            + (": " + "; ".join(summary_lines) if summary_lines else ".")
            + (f" Known browser tabs: {', '.join(t.get('title','') for t in known_tabs)}." if known_tabs else "")
        ),
        "data": {"windows": wins, "count": len(wins), "known_tabs": known_tabs},
    }


def tool_focus_window(args: dict[str, Any], _memory: MemoryStore) -> dict[str, Any]:
    target = str(args.get("target", "")).strip()
    if not target:
        return {"ok": False, "verified": False, "message": "Window target name or title is required."}
    return focus_window_native(target)


def tool_close_window(args: dict[str, Any], _memory: MemoryStore) -> dict[str, Any]:
    target = str(args.get("target", "")).strip()
    if not target:
        ctx = get_bound_session_context()
        if ctx and getattr(ctx, "last_active_window", None) and ctx.last_active_window.get("hwnd"):
            target = str(ctx.last_active_window["hwnd"])
    if not target:
        return {"ok": False, "verified": False, "message": "Specify which window to close."}
    return close_window_native(target, confirm_unsaved_approved=bool(args.get("confirm_unsaved", False)))


def tool_switch_tab(args: dict[str, Any], memory: MemoryStore) -> dict[str, Any]:
    """V3.1: switch to a tracked browser tab ('the YouTube tab', 'the other tab')."""
    match = str(args.get("match", "") or args.get("target", "")).strip()
    browser = str(args.get("browser", "")).strip()
    ctx = get_bound_session_context()
    known = [dict(t) for t in getattr(ctx, "opened_tabs", [])] if ctx else []
    tab = ctx.resolve_tab_reference(match, browser=browser) if ctx else None
    if tab is None and known and match:
        return {"ok": False, "verified": False,
                "message": f"No tracked tab matches '{match}'. Tabs JET knows are open: "
                           + ", ".join(f"{t.get('title')} in {t.get('browser')}" for t in known) + ".",
                "data": {"known_tabs": known}}
    return switch_tab_native(
        match=match or str((tab or {}).get("title", "")),
        browser=browser or str((tab or {}).get("browser", "")),
        known_tabs=known, target_tab=tab,
        send_keys_fn=lambda keys: bool(tool_press_keys({"keys": keys}, memory).get("ok")),
    )


def tool_close_tab(args: dict[str, Any], memory: MemoryStore) -> dict[str, Any]:
    target = str(args.get("target", "") or args.get("match", "")).strip()
    browser = str(args.get("browser", "")).strip()
    ctx = get_bound_session_context()
    known = [dict(t) for t in getattr(ctx, "opened_tabs", [])] if ctx else []
    tab = ctx.resolve_tab_reference(target, browser=browser) if (ctx and target) else None
    # Closing a specific non-active tab: switch to it first, then Ctrl+W.
    if tab and ctx and tab.get("url") != getattr(ctx, "active_tab_url", ""):
        sw = tool_switch_tab({"match": tab.get("title", ""), "browser": tab.get("browser", "")}, memory)
        if not sw.get("ok"):
            return sw
    last_tab = tab or (getattr(ctx, "last_opened_tab", None) if ctx else None)
    res = close_tab_native(
        target=browser or (str(tab.get("browser", "")) if tab else ""),
        last_tab_info=last_tab,
        send_ctrl_w_fn=lambda: bool(tool_press_keys({"keys": "ctrl+w"}, memory).get("ok")),
    )
    if res.get("ok"):
        res.setdefault("data", {})["closed_tab"] = tab or last_tab or {}
        if tab:
            res["message"] = f"Closed the {tab.get('title')} tab in {tab.get('browser')}."
    return res


_WEB_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36"
    ),
    "Accept-Language": "en-US,en;q=0.9",
}

_WEATHER_CACHE_LOCK = threading.RLock()
_WEATHER_CACHE: dict[str, tuple[float, dict[str, Any]]] = {}

WMO_WEATHER_CODES: dict[int, str] = {
    0: "Clear sky",
    1: "Mainly clear",
    2: "Partly cloudy",
    3: "Overcast",
    45: "Fog",
    48: "Depositing rime fog",
    51: "Light drizzle",
    53: "Moderate drizzle",
    55: "Dense drizzle",
    56: "Freezing drizzle",
    57: "Heavy freezing drizzle",
    61: "Light rain",
    63: "Moderate rain",
    65: "Heavy rain",
    66: "Freezing rain",
    67: "Heavy freezing rain",
    71: "Light snow",
    73: "Moderate snow",
    75: "Heavy snow",
    77: "Snow grains",
    80: "Light rain showers",
    81: "Moderate rain showers",
    82: "Violent rain showers",
    85: "Light snow showers",
    86: "Heavy snow showers",
    95: "Thunderstorm",
    96: "Thunderstorm with slight hail",
    99: "Thunderstorm with heavy hail",
}


def clear_weather_cache() -> None:
    """Clear the in-memory 30-minute Open-Meteo weather cache."""
    with _WEATHER_CACHE_LOCK:
        _WEATHER_CACHE.clear()


def _format_iso_clock(iso_dt: str | None) -> str | None:
    if not iso_dt:
        return None
    try:
        return datetime.fromisoformat(str(iso_dt)).strftime("%I:%M %p").lstrip("0")
    except ValueError:
        return str(iso_dt)


def _aqi_category(us_aqi: int | float | None) -> str | None:
    if us_aqi is None:
        return None
    val = float(us_aqi)
    if val <= 50:
        return "Good"
    if val <= 100:
        return "Moderate"
    if val <= 150:
        return "Unhealthy for sensitive groups"
    if val <= 200:
        return "Unhealthy"
    if val <= 300:
        return "Very unhealthy"
    return "Hazardous"


def _weather_suggestion(
    current_temp: float | None,
    today_high: float | None,
    today_low: float | None,
    today_rain: float | None,
    tomorrow_rain: float | None,
    condition: str,
    us_aqi: float | None,
    address: str = "sir",
) -> str:
    cond_l = condition.lower()
    max_rain = max(float(today_rain or 0), float(tomorrow_rain or 0))
    if any(k in cond_l for k in ("rain", "drizzle", "shower", "thunderstorm")) or max_rain >= 50:
        return f"I'd recommend keeping an umbrella handy, {address}."
    if us_aqi is not None and us_aqi >= 150:
        return f"Air quality is elevated, {address}; limiting prolonged outdoor exertion would be prudent."
    if (current_temp is not None and current_temp >= 34) or (today_high is not None and today_high >= 36):
        return f"Staying well hydrated and avoiding peak midday sun would be advisable, {address}."
    if (current_temp is not None and current_temp <= 15) or (today_low is not None and today_low <= 12):
        return f"A light jacket is advisable if heading out this evening, {address}."
    return f"Conditions look comfortable overall, {address}."


def _decode_bing_url(href: str) -> str:
    if not href:
        return ""
    if "bing.com/ck/a" in href:
        try:
            u_param = parse_qs(urlparse(href).query).get("u", [""])[0]
            if u_param.startswith("a1"):
                b64 = u_param[2:]
                pad = "=" * (-len(b64) % 4)
                decoded = base64.urlsafe_b64decode((b64 + pad).encode("ascii")).decode("utf-8", errors="ignore")
                if decoded.startswith(("http://", "https://")):
                    return decoded
        except Exception:
            pass
    return href


def _strip_html_text(raw: str) -> str:
    if not raw:
        return ""
    if "<" in raw and ">" in raw:
        return BeautifulSoup(raw, "html.parser").get_text(" ", strip=True)
    return re.sub(r"\s+", " ", raw).strip()


def _parse_rss_or_atom(xml_text: str, source_fallback: str) -> list[dict[str, Any]]:
    items: list[dict[str, Any]] = []
    try:
        root = ET.fromstring(xml_text)
    except ET.ParseError:
        return items

    atom_ns = "{http://www.w3.org/2005/Atom}"
    channel_title = (root.findtext("./channel/title") or "").strip() or source_fallback

    rss_nodes = root.findall(".//item")
    if rss_nodes:
        for node in rss_nodes:
            title = _strip_html_text(node.findtext("title") or "")
            link = (node.findtext("link") or "").strip()
            desc = _strip_html_text(node.findtext("description") or "")[:240]
            pub_raw = (node.findtext("pubDate") or node.findtext("{http://purl.org/dc/elements/1.1/}date") or "").strip()
            src_el = node.find("source")
            src_name = (src_el.text or "").strip() if src_el is not None and src_el.text else channel_title
            if not title or not link:
                continue
            ts_sort = 0.0
            pub_fmt = pub_raw
            if pub_raw:
                try:
                    dt = parsedate_to_datetime(pub_raw)
                    ts_sort = dt.timestamp()
                    pub_fmt = dt.astimezone().strftime("%d %b %I:%M %p").lstrip("0")
                except Exception:
                    pass
            items.append(
                {
                    "title": title,
                    "source": src_name or source_fallback,
                    "published": pub_fmt,
                    "url": link,
                    "summary": desc,
                    "_ts": ts_sort,
                }
            )
        return items

    # Atom fallback
    feed_title = _strip_html_text(root.findtext(f"{atom_ns}title") or "") or source_fallback
    for entry in root.findall(f".//{atom_ns}entry"):
        title = _strip_html_text(entry.findtext(f"{atom_ns}title") or "")
        link = ""
        for l_el in entry.findall(f"{atom_ns}link"):
            rel = l_el.attrib.get("rel", "alternate")
            if rel in ("alternate", "") and l_el.attrib.get("href"):
                link = l_el.attrib["href"].strip()
                break
        desc = _strip_html_text(
            entry.findtext(f"{atom_ns}summary") or entry.findtext(f"{atom_ns}content") or ""
        )[:240]
        pub_raw = (entry.findtext(f"{atom_ns}published") or entry.findtext(f"{atom_ns}updated") or "").strip()
        if not title or not link:
            continue
        ts_sort = 0.0
        pub_fmt = pub_raw
        if pub_raw:
            try:
                dt = datetime.fromisoformat(pub_raw.replace("Z", "+00:00"))
                ts_sort = dt.timestamp()
                pub_fmt = dt.astimezone().strftime("%d %b %I:%M %p").lstrip("0")
            except Exception:
                pass
        items.append(
            {
                "title": title,
                "source": feed_title,
                "published": pub_fmt,
                "url": link,
                "summary": desc,
                "_ts": ts_sort,
            }
        )
    return items


def _is_public_url_target(parsed_url: Any) -> tuple[bool, str]:
    host = (parsed_url.hostname or "").strip().lower()
    if not host:
        return False, "URL has no valid hostname."
    if host in ("localhost", "localhost.localdomain") or host.endswith(".local"):
        return False, "Blocked local/internal hostname."
    try:
        ip_obj = ipaddress.ip_address(host)
        if ip_obj.is_private or ip_obj.is_loopback or ip_obj.is_link_local or ip_obj.is_multicast or ip_obj.is_reserved:
            return False, f"Blocked non-public IP address '{host}'."
        return True, ""
    except ValueError:
        pass
    try:
        infos = socket.getaddrinfo(host, None)
        for info in infos:
            addr = info[4][0]
            ip_obj = ipaddress.ip_address(addr)
            if ip_obj.is_private or ip_obj.is_loopback or ip_obj.is_link_local or ip_obj.is_multicast or ip_obj.is_reserved:
                return False, f"Hostname '{host}' resolved to non-public address '{addr}'."
    except Exception:
        # Let httpx handle DNS errors cleanly during request
        return True, ""
    return True, ""


def tool_get_weather(args: dict[str, Any], _memory: MemoryStore) -> dict[str, Any]:
    """Fetch live + 2-day forecast and AQI from Open-Meteo (free, no key), cached for 30 minutes."""
    cfg = load_config()
    w_cfg = cfg.get("weather", {})
    address = str(cfg.get("greeting", {}).get("address_style", "sir") or "sir")
    req_city = str(args.get("city", "") or "").strip()

    target_city = str(w_cfg.get("city", "Nagpur, Maharashtra")).strip() or "Nagpur, Maharashtra"
    lat = float(w_cfg.get("latitude", 21.1458))
    lon = float(w_cfg.get("longitude", 79.0882))
    tz = str(w_cfg.get("timezone", "Asia/Kolkata") or "auto")
    cache_sec = max(60, int(w_cfg.get("cache_minutes", 30)) * 60)

    if req_city and req_city.lower() not in target_city.lower():
        try:
            geo = geocode_city_sync(req_city, raise_on_error=True)
        except Exception as exc:
            return {
                "ok": False,
                "verified": False,
                "message": (
                    f"I attempted to look up live weather for '{req_city}' via Open-Meteo geocoding, {address}, "
                    f"but the request failed: {exc}."
                ),
            }
        if not geo:
            return {
                "ok": False,
                "verified": False,
                "message": (
                    f"I attempted to look up coordinates for '{req_city}' via Open-Meteo geocoding, {address}, "
                    "but no matching location was found."
                ),
            }
        target_city = geo["display_name"]
        lat = float(geo["latitude"])
        lon = float(geo["longitude"])
        tz = geo.get("timezone") or "auto"

    cache_key = f"{lat:.3f},{lon:.3f}"
    now_mono = time.monotonic()
    with _WEATHER_CACHE_LOCK:
        cached_entry = _WEATHER_CACHE.get(cache_key)
        if cached_entry and (now_mono - cached_entry[0]) < cache_sec:
            cached_data = dict(cached_entry[1])
            cached_data["cached"] = True
            return {
                "ok": True,
                "verified": True,
                "message": cached_data["spoken_summary"],
                "data": cached_data,
            }

    forecast_url = "https://api.open-meteo.com/v1/forecast"
    forecast_params = {
        "latitude": lat,
        "longitude": lon,
        "timezone": tz or "auto",
        "current": "temperature_2m,relative_humidity_2m,apparent_temperature,weather_code,wind_speed_10m,precipitation",
        "daily": "weather_code,temperature_2m_max,temperature_2m_min,precipitation_probability_max,sunrise,sunset",
        "forecast_days": 2,
    }
    aqi_url = "https://air-quality-api.open-meteo.com/v1/air-quality"
    aqi_params = {
        "latitude": lat,
        "longitude": lon,
        "timezone": tz or "auto",
        "current": "us_aqi,european_aqi,pm2_5",
    }

    try:
        with httpx.Client(timeout=8.0, headers=_WEB_HEADERS) as client:
            f_resp = client.get(forecast_url, params=forecast_params)
            f_resp.raise_for_status()
            f_json = f_resp.json()

            aqi_json: dict[str, Any] = {}
            try:
                a_resp = client.get(aqi_url, params=aqi_params, timeout=4.0)
                if a_resp.status_code == 200:
                    aqi_json = a_resp.json()
            except Exception:
                aqi_json = {}
    except Exception as exc:
        return {
            "ok": False,
            "verified": False,
            "message": (
                f"I attempted to fetch live weather for {target_city} from Open-Meteo, {address}, "
                f"but the request failed: {exc}."
            ),
        }

    cur = f_json.get("current") or {}
    daily = f_json.get("daily") or {}
    if not cur or "temperature_2m" not in cur:
        return {
            "ok": False,
            "verified": False,
            "message": f"Open-Meteo returned an incomplete forecast payload for {target_city}, sir.",
        }

    def _d_val(key: str, idx: int, default: Any = None) -> Any:
        arr = daily.get(key) or []
        return arr[idx] if idx < len(arr) else default

    cur_code = int(cur.get("weather_code", 0) or 0)
    today_code = int(_d_val("weather_code", 0, cur_code) or 0)
    tom_code = int(_d_val("weather_code", 1, today_code) or 0)

    cur_cond = WMO_WEATHER_CODES.get(cur_code, f"Weather code {cur_code}")
    today_cond = WMO_WEATHER_CODES.get(today_code, cur_cond)
    tom_cond = WMO_WEATHER_CODES.get(tom_code, today_cond)

    cur_temp = cur.get("temperature_2m")
    feels_like = cur.get("apparent_temperature")
    humidity = cur.get("relative_humidity_2m")
    wind_kmh = cur.get("wind_speed_10m")

    today_high = _d_val("temperature_2m_max", 0)
    today_low = _d_val("temperature_2m_min", 0)
    today_rain = _d_val("precipitation_probability_max", 0)
    today_sunrise = _format_iso_clock(_d_val("sunrise", 0))
    today_sunset = _format_iso_clock(_d_val("sunset", 0))

    tom_high = _d_val("temperature_2m_max", 1)
    tom_low = _d_val("temperature_2m_min", 1)
    tom_rain = _d_val("precipitation_probability_max", 1)
    tom_sunrise = _format_iso_clock(_d_val("sunrise", 1))
    tom_sunset = _format_iso_clock(_d_val("sunset", 1))

    aqi_cur = aqi_json.get("current") or {}
    us_aqi = aqi_cur.get("us_aqi")
    pm2_5 = aqi_cur.get("pm2_5")
    aqi_cat = _aqi_category(us_aqi)

    as_of_str = datetime.now().strftime("%I:%M %p").lstrip("0")
    suggestion = _weather_suggestion(cur_temp, today_high, today_low, today_rain, tom_rain, cur_cond, us_aqi, address)

    aqi_phrase = f", US AQI {int(round(us_aqi))} ({aqi_cat})" if us_aqi is not None else ""
    sun_phrase = f", sunrise {today_sunrise}, sunset {today_sunset}" if today_sunrise and today_sunset else ""
    today_rain_txt = f"{int(round(today_rain))}%" if today_rain is not None else "n/a"
    tom_rain_txt = f"{int(round(tom_rain))}%" if tom_rain is not None else "n/a"

    spoken_summary = (
        f"It is currently {cur_temp}°C and {cur_cond.lower()} in {target_city}, {address} (as of {as_of_str}). "
        f"Humidity is {humidity}%, wind {wind_kmh} km/h{aqi_phrase}. "
        f"Today's high is {today_high}°C with a low of {today_low}°C and a {today_rain_txt} rain chance{sun_phrase}. "
        f"Tomorrow looks {tom_cond.lower()} with a high of {tom_high}°C, a low of {tom_low}°C, and a {tom_rain_txt} rain chance. "
        f"{suggestion}"
    )

    payload = {
        "city": target_city,
        "latitude": lat,
        "longitude": lon,
        "as_of": as_of_str,
        "cached": False,
        "current": {
            "temp_c": cur_temp,
            "feels_like_c": feels_like,
            "condition": cur_cond,
            "weather_code": cur_code,
            "humidity_percent": humidity,
            "wind_kmh": wind_kmh,
            "aqi": us_aqi,
            "aqi_category": aqi_cat,
            "pm2_5": pm2_5,
        },
        "today": {
            "date": _d_val("time", 0),
            "high_c": today_high,
            "low_c": today_low,
            "condition": today_cond,
            "rain_probability_percent": today_rain,
            "sunrise": today_sunrise,
            "sunset": today_sunset,
        },
        "tomorrow": {
            "date": _d_val("time", 1),
            "high_c": tom_high,
            "low_c": tom_low,
            "condition": tom_cond,
            "rain_probability_percent": tom_rain,
            "sunrise": tom_sunrise,
            "sunset": tom_sunset,
        },
        "suggestion": suggestion,
        "spoken_summary": spoken_summary,
    }
    with _WEATHER_CACHE_LOCK:
        _WEATHER_CACHE[cache_key] = (now_mono, payload)

    return {
        "ok": True,
        "verified": True,
        "message": spoken_summary,
        "data": payload,
    }


def tool_web_search(args: dict[str, Any], _memory: MemoryStore) -> dict[str, Any]:
    """Fetch top 5 search results server-side (Bing HTML + Google News RSS + DDG API). Never opens a browser."""
    query = str(args.get("query", "")).strip()
    if not query or len(query) > 300:
        return {"ok": False, "verified": False, "message": "Search query must be 1-300 characters."}

    as_of = datetime.now().strftime("%Y-%m-%d %I:%M %p")
    bing_results: list[dict[str, str]] = []
    news_results: list[dict[str, str]] = []
    errors: list[str] = []

    try:
        with httpx.Client(timeout=8.0, follow_redirects=True, headers=_WEB_HEADERS) as client:
            # 1. Server-side Bing web search
            try:
                b_resp = client.get(f"https://www.bing.com/search?q={quote_plus(query)}&setlang=en")
                if b_resp.status_code == 200:
                    soup = BeautifulSoup(b_resp.text, "html.parser")
                    for item in soup.select("li.b_algo")[:8]:
                        a = item.select_one("h2 a")
                        p = item.select_one(".b_caption p, p")
                        if not a:
                            continue
                        title = a.get_text(" ", strip=True)
                        raw_href = str(a.get("href", "")).strip()
                        real_url = _decode_bing_url(raw_href)
                        snip = p.get_text(" ", strip=True) if p else ""
                        if not title or not real_url.startswith(("http://", "https://")):
                            continue
                        src = urlparse(real_url).netloc.replace("www.", "")
                        bing_results.append(
                            {
                                "title": title,
                                "url": real_url,
                                "source": src,
                                "snippet": snip[:320],
                            }
                        )
                else:
                    errors.append(f"Bing HTTP {b_resp.status_code}")
            except Exception as exc:
                errors.append(f"Bing: {exc}")

            # 2. Google News RSS search (especially strong on current events / recent dates)
            try:
                g_resp = client.get(
                    f"https://news.google.com/rss/search?q={quote_plus(query)}&hl=en-IN&gl=IN&ceid=IN:en"
                )
                if g_resp.status_code == 200:
                    for item in _parse_rss_or_atom(g_resp.text, "Google News")[:6]:
                        news_results.append(
                            {
                                "title": item["title"],
                                "url": item["url"],
                                "source": item["source"],
                                "published": item["published"],
                                "snippet": f"{item['source']} ({item['published']}): {item['title']}",
                            }
                        )
                else:
                    errors.append(f"Google News HTTP {g_resp.status_code}")
            except Exception as exc:
                errors.append(f"Google News: {exc}")

            # 3. Fallback DDG Instant Answer JSON
            if not bing_results and not news_results:
                try:
                    api_resp = client.get(
                        f"https://api.duckduckgo.com/?q={quote_plus(query)}&format=json&no_html=1&skip_disambig=1"
                    )
                    if api_resp.status_code == 200:
                        data = api_resp.json()
                        if data.get("AbstractText"):
                            bing_results.append(
                                {
                                    "title": data.get("Heading") or query,
                                    "url": data.get("AbstractURL") or "",
                                    "source": data.get("AbstractSource") or "DuckDuckGo",
                                    "snippet": data["AbstractText"][:320],
                                }
                            )
                except Exception as exc:
                    errors.append(f"DDG API: {exc}")
    except Exception as exc:
        return {"ok": False, "verified": False, "message": f"Web search request failed: {exc}"}

    # Interleave fresh News RSS items with direct Bing web results (with real snippets/URLs)
    q_low = query.lower()
    prefer_news = any(
        k in q_low
        for k in ("latest", "news", "today", "recent", "current", "2025", "2026", "update", "happening", "price", "score")
    )
    ordered: list[dict[str, str]] = []
    primary, secondary = (news_results, bing_results) if prefer_news else (bing_results, news_results)
    max_len = max(len(primary), len(secondary))
    for i in range(max_len):
        if i < len(primary):
            ordered.append(primary[i])
        if i < len(secondary):
            ordered.append(secondary[i])
    deduped: list[dict[str, str]] = []
    seen_titles: set[str] = set()
    for r in ordered:
        tkey = re.sub(r"[^a-z0-9]+", "", r.get("title", "").lower())[:48]
        if not tkey or tkey in seen_titles:
            continue
        seen_titles.add(tkey)
        deduped.append(r)
        if len(deduped) >= 5:
            break

    if not deduped:
        err_detail = f" Errors: {'; '.join(errors)}." if errors else ""
        return {
            "ok": False,
            "verified": False,
            "message": f"Web search returned no usable results for '{query}'.{err_detail}",
            "data": {"query": query, "as_of": as_of, "results": [], "errors": errors},
        }

    return {
        "ok": True,
        "verified": True,
        "message": f"Fetched {len(deduped)} web result(s) for '{query}' as of {as_of}.",
        "data": {"query": query, "as_of": as_of, "results": deduped},
    }


def tool_fetch_url(args: dict[str, Any], _memory: MemoryStore) -> dict[str, Any]:
    """Download an http/https webpage (respecting robots.txt and a strict 10s limit) and extract readable text."""
    raw_url = str(args.get("url", "")).strip()
    if not raw_url or len(raw_url) > 600 or any(c.isspace() for c in raw_url):
        return {"ok": False, "verified": False, "message": "Invalid URL."}

    parsed = urlparse(raw_url)
    if parsed.scheme.lower() not in ("http", "https") or not parsed.netloc:
        return {"ok": False, "verified": False, "message": "URL must use http:// or https://."}
    if parsed.netloc.lower() == "news.google.com" and parsed.path.startswith("/rss/articles"):
        return {
            "ok": False,
            "verified": True,
            "message": "Google News RSS wrapper URLs require browser JS redirection and cannot be fetched directly.",
        }

    is_public, pub_err = _is_public_url_target(parsed)
    if not is_public:
        return {"ok": False, "verified": False, "message": pub_err}

    try:
        max_chars = int(args.get("max_chars", 2500))
    except (TypeError, ValueError):
        max_chars = 2500
    max_chars = max(500, min(6000, max_chars))

    deadline = time.monotonic() + 10.0
    as_of = datetime.now().strftime("%Y-%m-%d %I:%M %p")
    robots_url = f"{parsed.scheme}://{parsed.netloc}/robots.txt"

    try:
        with httpx.Client(timeout=httpx.Timeout(10.0, connect=4.0), follow_redirects=True, headers=_WEB_HEADERS) as client:
            # 1. Polite robots.txt check within overall 10s budget
            try:
                rob_resp = client.get(robots_url, timeout=min(2.5, max(0.5, deadline - time.monotonic())))
                if rob_resp.status_code == 200 and rob_resp.text:
                    rp = RobotFileParser()
                    rp.parse(rob_resp.text.splitlines())
                    if not rp.can_fetch("JETBot", raw_url) or not rp.can_fetch("*", raw_url):
                        return {
                            "ok": False,
                            "verified": True,
                            "message": f"Fetch declined: '{raw_url}' is disallowed by {parsed.netloc}/robots.txt.",
                        }
            except Exception:
                # If robots.txt is unreachable within 2.5s, proceed cleanly with overall timeout still enforced
                pass

            rem = deadline - time.monotonic()
            if rem <= 0.4:
                return {"ok": False, "verified": False, "message": f"Timed out (10s limit) before fetching {raw_url}."}

            resp = client.get(raw_url, timeout=rem)
            resp.raise_for_status()
            ok_dest, err_dest = _is_public_url_target(urlparse(str(resp.url)))
            if not ok_dest:
                return {"ok": False, "verified": False, "message": err_dest}
            if len(resp.content) > 1_500_000:
                return {"ok": False, "verified": False, "message": f"Page exceeded 1.5 MB size limit ({len(resp.content)} bytes)."}
    except Exception as exc:
        return {"ok": False, "verified": False, "message": f"Failed to fetch '{raw_url}': {exc}"}

    ctype = str(resp.headers.get("content-type", "")).lower()
    if "html" not in ctype and "xml" not in ctype and "text" not in ctype:
        return {"ok": False, "verified": False, "message": f"Unsupported content-type '{ctype}' at {raw_url}."}

    if "text/plain" in ctype:
        title = parsed.netloc
        clean_text = re.sub(r"\s+", " ", resp.text).strip()
    else:
        soup = BeautifulSoup(resp.text, "html.parser")
        title = soup.title.get_text(" ", strip=True) if soup.title else parsed.netloc
        for tag in soup.select("script, style, noscript, iframe, svg, canvas, nav, header, footer, aside, form"):
            tag.decompose()
        for el in list(soup.find_all(attrs={"role": re.compile(r"^(navigation|banner|complementary|contentinfo)$", re.I)})):
            el.decompose()
        ad_re = re.compile(r"(cookie|consent|advert|promo|sidebar|newsletter|popup|modal|social-share)", re.I)
        for el in list(soup.find_all(True)):
            cls_str = " ".join(el.get("class") or [])
            id_str = str(el.get("id") or "")
            if (cls_str or id_str) and ad_re.search(f"{cls_str} {id_str}") and len(el.get_text(strip=True)) < 500:
                el.decompose()

        container = soup.find("article") or soup.find("main")
        if container and len(container.get_text(" ", strip=True)) >= 200:
            raw_text = container.get_text(" ", strip=True)
        elif soup.body:
            raw_text = soup.body.get_text(" ", strip=True)
        else:
            raw_text = soup.get_text(" ", strip=True)
        clean_text = re.sub(r"\s+", " ", raw_text).strip()

    if not clean_text:
        return {"ok": False, "verified": True, "message": f"No readable text could be extracted from {raw_url}."}

    truncated = len(clean_text) > max_chars
    excerpt = clean_text[:max_chars]
    return {
        "ok": True,
        "verified": True,
        "message": f"Extracted {len(excerpt)} chars from '{title}' ({resp.url}) as of {as_of}.",
        "data": {
            "url": str(resp.url),
            "title": title,
            "as_of": as_of,
            "char_count": len(excerpt),
            "truncated": truncated,
            "content": excerpt,
        },
    }


def tool_get_news(args: dict[str, Any], _memory: MemoryStore) -> dict[str, Any]:
    """Fetch top RSS headlines from configured India/Tech feeds for concise Jarvis briefing."""
    cfg = load_config()
    news_cfg = cfg.get("news", {})
    all_feeds = news_cfg.get("feeds") or []
    enabled_feeds = [f for f in all_feeds if f.get("enabled", True) and f.get("url")]

    topic = str(args.get("topic", "") or "").strip()
    topic_low = topic.lower()
    try:
        limit = int(args.get("limit", news_cfg.get("max_items", 6)))
    except (TypeError, ValueError):
        limit = int(news_cfg.get("max_items", 6))
    limit = max(2, min(12, limit))

    if not enabled_feeds:
        return {
            "ok": False,
            "verified": False,
            "message": "No RSS news feeds are enabled in Settings, sir.",
        }

    # Narrow to India/Tech feeds if explicitly requested by category, otherwise fetch all enabled
    selected_feeds = enabled_feeds
    if topic_low in ("india", "indian", "national"):
        cat_hits = [f for f in enabled_feeds if str(f.get("category", "")).lower() == "india"]
        if cat_hits:
            selected_feeds = cat_hits
    elif topic_low in ("tech", "technology", "ai", "science"):
        cat_hits = [f for f in enabled_feeds if str(f.get("category", "")).lower() == "tech"]
        if cat_hits:
            selected_feeds = cat_hits

    def _fetch_one(feed: dict[str, Any]) -> tuple[list[dict[str, Any]], str | None]:
        try:
            with httpx.Client(timeout=6.0, follow_redirects=True, headers=_WEB_HEADERS) as client:
                r = client.get(str(feed["url"]))
                r.raise_for_status()
            parsed_items = _parse_rss_or_atom(r.text, str(feed.get("name", "RSS")))
            for it in parsed_items:
                it["category"] = feed.get("category", "general")
                it["feed_name"] = feed.get("name", it["source"])
            return parsed_items[:12], None
        except Exception as exc:
            return [], f"{feed.get('name', feed['url'])}: {exc}"

    per_feed_lists: list[list[dict[str, Any]]] = []
    feed_errors: list[str] = []
    with ThreadPoolExecutor(max_workers=min(4, len(selected_feeds))) as pool:
        for items, err in pool.map(_fetch_one, selected_feeds):
            if err:
                feed_errors.append(err)
            if items:
                per_feed_lists.append(items)

    # Filter by topic keyword if topic is specific (not generic india/tech/latest/today)
    generic_topics = {"", "all", "top", "latest", "today", "headlines", "india", "indian", "national", "tech", "technology"}
    keyword_filter = topic_low if topic_low not in generic_topics else ""

    # Round-robin across feeds so briefing covers diverse sources cleanly, then sort recent
    merged: list[dict[str, Any]] = []
    seen_titles: set[str] = set()
    max_depth = max((len(lst) for lst in per_feed_lists), default=0)
    for depth in range(max_depth):
        for lst in per_feed_lists:
            if depth >= len(lst):
                continue
            item = lst[depth]
            if keyword_filter:
                hay = f"{item['title']} {item['summary']}".lower()
                if keyword_filter not in hay:
                    continue
            tkey = re.sub(r"[^a-z0-9]+", "", item["title"].lower())[:48]
            if tkey and tkey not in seen_titles:
                seen_titles.add(tkey)
                merged.append(item)

    merged.sort(key=lambda x: float(x.get("_ts", 0.0)), reverse=True)
    top_items = [
        {k: v for k, v in it.items() if k != "_ts"}
        for it in merged[:limit]
    ]
    as_of = datetime.now().strftime("%Y-%m-%d %I:%M %p")

    if not top_items:
        return {
            "ok": False,
            "verified": False,
            "message": (
                f"Could not retrieve news headlines"
                f"{f' matching {topic!r}' if topic else ''}. Feed errors: {'; '.join(feed_errors) or 'no matching articles'}."
            ),
            "data": {"as_of": as_of, "headlines": [], "feed_errors": feed_errors},
        }

    return {
        "ok": True,
        "verified": True,
        "message": f"Fetched {len(top_items)} headline(s) from {len(per_feed_lists)} RSS feed(s) as of {as_of}.",
        "data": {
            "as_of": as_of,
            "topic": topic or "top",
            "headlines": top_items,
            "feed_errors": feed_errors,
        },
    }


def _phonetic_skeleton(token: str) -> str:
    """Compact phonetic consonant skeleton resilient to English/South-Asian STT spelling shifts (shwaib/shweb ~= shoaib)."""
    w = re.sub(r"[^a-z0-9]", "", token.lower())
    if not w:
        return ""
    for src, dst in (
        ("sh", "S"),
        ("ch", "C"),
        ("th", "T"),
        ("ph", "F"),
        ("kh", "K"),
        ("gh", "G"),
        ("qu", "K"),
        ("ck", "K"),
    ):
        w = w.replace(src, dst)
    w = re.sub(r"c([eiy])", r"s\1", w)
    w = w.replace("c", "k").replace("z", "s").replace("q", "k").replace("v", "w")
    head = w[0]
    tail = re.sub(r"[aeiouhwy]", "", w[1:])
    skel = head + tail
    skel = re.sub(r"(.)\1+", r"\1", skel)
    return skel


def _split_name_tokens(text: str) -> list[str]:
    spaced = re.sub(r"([a-z0-9])([A-Z])", r"\1 \2", text)
    spaced = re.sub(r"[._\-/\\]+", " ", spaced).lower()
    return [t for t in re.findall(r"[a-z0-9]+", spaced) if t]


def _token_similarity(q_tok: str, f_tok: str) -> float:
    if q_tok == f_tok:
        return 1.0
    if len(q_tok) > 4 and q_tok.rstrip("s") == f_tok.rstrip("s"):
        return 0.96
    if len(q_tok) >= 3 and len(f_tok) >= 3 and (q_tok in f_tok or f_tok in q_tok):
        return 0.88 if min(len(q_tok), len(f_tok)) / max(len(q_tok), len(f_tok)) >= 0.5 else 0.72
    seq = SequenceMatcher(None, q_tok, f_tok).ratio()
    pk_q = _phonetic_skeleton(q_tok)
    pk_f = _phonetic_skeleton(f_tok)
    if len(pk_q) >= 2 and pk_q == pk_f and seq >= 0.50:
        return max(seq, 0.94)
    if len(pk_q) >= 2 and len(pk_f) >= 2:
        pk_seq = SequenceMatcher(None, pk_q, pk_f).ratio()
        if pk_seq >= 0.80 and seq >= 0.52:
            return max(seq, 0.82)
    return seq


def fuzzy_find_files(query: str, max_results: int = 25) -> list[dict[str, Any]]:
    """Search allowed folders with exact substring, token, edit-distance, and phonetic matching."""
    q_raw = str(query or "").strip()
    if not q_raw:
        return []
    q_lower = q_raw.lower()
    raw_tokens = _split_name_tokens(q_raw)
    ext_map = {"pdf": ".pdf", "pdfs": ".pdf", "docx": ".docx", "doc": ".docx", "word": ".docx", "txt": ".txt", "md": ".md"}
    target_ext: str | None = None
    content_tokens: list[str] = []
    stop_tokens = {"file", "files", "document", "documents", "my", "the", "a", "an", "open"}
    for t in raw_tokens:
        if t in ext_map and target_ext is None:
            target_ext = ext_map[t]
        elif t not in stop_tokens:
            content_tokens.append(t)
    if not content_tokens and target_ext is None:
        content_tokens = [t for t in raw_tokens if t]

    named = get_named_folders()
    search_roots = [
        named["desktop"],
        named["documents"],
        named["downloads"],
        named["clips"],
        named["home"],
    ]
    skip_dirs = {
        "appdata",
        "node_modules",
        ".git",
        ".venv",
        "venv",
        "__pycache__",
        ".cache",
        ".cargo",
        ".rustup",
        ".npm",
        "application data",
        "local settings",
    }

    matches: list[dict[str, Any]] = []
    seen_paths: set[str] = set()
    max_visited = 15000
    visited = 0

    for root in search_roots:
        if not root.exists():
            continue
        for dirpath, dirnames, filenames in os.walk(root):
            dirnames[:] = [d for d in dirnames if d.lower() not in skip_dirs and not d.startswith(".")]
            rel_parts = Path(dirpath).parts[len(root.parts) :]
            if len(rel_parts) > 5:
                dirnames[:] = []
                continue

            for fname in filenames:
                if fname.startswith("~$"):
                    continue
                visited += 1
                f_low = fname.lower()
                stem = Path(fname).stem
                ext = Path(fname).suffix.lower()

                if target_ext and ext != target_ext and q_lower not in f_low:
                    if visited >= max_visited:
                        break
                    continue

                exact_sub = q_lower in f_low
                score = 0.0
                if exact_sub:
                    score = 1.0 if stem.lower() == q_lower else 0.95
                elif not content_tokens and target_ext and ext == target_ext:
                    score = 0.85
                elif content_tokens:
                    stem_tokens = _split_name_tokens(stem)
                    if stem_tokens:
                        best_per_q = [max(_token_similarity(qt, ft) for ft in stem_tokens) for qt in content_tokens]
                        mean_score = sum(best_per_q) / len(best_per_q)
                        min_score = min(best_per_q)
                        compact_q = "".join(content_tokens)
                        compact_f = "".join(stem_tokens)
                        compact_ratio = SequenceMatcher(None, compact_q, compact_f).ratio()
                        score = max(mean_score, compact_ratio)
                        # Reward coverage when every query token matched strongly + extension matched
                        if min_score >= 0.72:
                            score = max(score, mean_score + (0.04 if target_ext and ext == target_ext else 0.0))
                        elif len(content_tokens) >= 2 and min_score < 0.45:
                            score *= 0.82

                threshold = 0.62 if content_tokens else 0.50
                if exact_sub or score >= threshold:
                    full_path = Path(dirpath) / fname
                    allowed, resolved, _ = is_path_allowed(full_path)
                    if allowed and resolved and resolved.exists():
                        key = str(resolved).lower()
                        if key not in seen_paths:
                            seen_paths.add(key)
                            try:
                                st = resolved.stat()
                                matches.append(
                                    {
                                        "name": resolved.name,
                                        "path": str(resolved),
                                        "size_bytes": st.st_size,
                                        "mtime": round(st.st_mtime, 2),
                                        "score": round(min(1.0, score), 3),
                                    }
                                )
                            except OSError:
                                pass
                if visited >= max_visited:
                    break
            if visited >= max_visited:
                break
        if visited >= max_visited:
            break

    matches.sort(key=lambda m: (m["score"], m["mtime"]), reverse=True)
    return matches[:max_results]


def tool_find_files(args: dict[str, Any], _memory: MemoryStore) -> dict[str, Any]:
    query = str(args.get("query", "")).strip()
    if not query or len(query) > 120:
        return {"ok": False, "verified": False, "message": "File search query must be 1-120 characters."}

    matches = fuzzy_find_files(query, max_results=25)
    numbered = "; ".join(f"{i + 1}. {m['name']}" for i, m in enumerate(matches[:8]))
    return {
        "ok": True,
        "verified": True,
        "message": (
            f"Found {len(matches)} file(s) matching '{query}'"
            + (f": {numbered}" if numbered else ".")
        ),
        "data": {"query": query, "matches": matches},
    }


def tool_open_file(args: dict[str, Any], _memory: MemoryStore) -> dict[str, Any]:
    raw_path = str(args.get("path", "")).strip()
    if not raw_path:
        return {"ok": False, "verified": False, "message": "File path or filename is required."}

    allowed, resolved, err = is_path_allowed(raw_path)
    if allowed and resolved and resolved.exists() and resolved.is_file():
        target_path = resolved
    else:
        # Support fuzzy / phonetic filename resolution when passed a filename/query
        matches = fuzzy_find_files(raw_path, max_results=6)
        if not matches:
            return {
                "ok": False,
                "verified": False,
                "message": err if not allowed else f"Could not find a file matching '{raw_path}'.",
            }
        top = matches[0]
        second = matches[1] if len(matches) > 1 else None
        exact_name = top["name"].lower() == Path(raw_path).name.lower()
        clear_winner = exact_name or second is None or (top["score"] >= 0.80 and (top["score"] - second["score"]) >= 0.10)
        if not clear_winner:
            numbered = "; ".join(f"{i + 1}. {m['name']}" for i, m in enumerate(matches[:5]))
            return {
                "ok": True,
                "verified": True,
                "message": f"Found {len(matches)} possible files matching '{raw_path}': {numbered}. Ask the user which one to open.",
                "data": {"ambiguous": True, "opened": False, "query": raw_path, "matches": matches[:5]},
            }
        target_path = Path(top["path"])

    allowed_t, resolved_t, err_t = is_path_allowed(target_path)
    if not allowed_t or not resolved_t or not resolved_t.exists():
        return {"ok": False, "verified": False, "message": err_t or f"File does not exist: {target_path}"}

    if resolved_t.is_file() and resolved_t.suffix.lower() in FORBIDDEN_FILE_EXTENSIONS:
        return {
            "ok": False,
            "verified": False,
            "message": f"Blocked opening executable/script file '{resolved_t.name}'.",
        }

    try:
        os.startfile(str(resolved_t))  # noqa: S606 - path validated inside allowed roots and non-executable
    except OSError as exc:
        return {"ok": False, "verified": False, "message": f"Failed to open {resolved_t}: {exc}"}

    return {
        "ok": True,
        "verified": resolved_t.exists(),
        "message": f"Opened '{resolved_t.name}' at {resolved_t}.",
        "data": {"path": str(resolved_t), "name": resolved_t.name, "opened": True},
    }


def tool_create_document(args: dict[str, Any], _memory: MemoryStore) -> dict[str, Any]:
    return create_document_file(
        title=str(args.get("title", "")).strip(),
        content=str(args.get("content", "")),
        file_type=str(args.get("file_type", "docx")),
        folder=str(args.get("folder", "")),
        open_after=bool(args.get("open_after", True)),
    )


def tool_read_document(args: dict[str, Any], _memory: MemoryStore) -> dict[str, Any]:
    return read_document_file(
        path=str(args.get("path", "")).strip(),
        recent=bool(args.get("recent", False)),
        file_type=str(args.get("file_type", "")).strip(),
        chunk_index=int(args.get("chunk_index", 0) or 0),
    )


def tool_edit_document(args: dict[str, Any], _memory: MemoryStore) -> dict[str, Any]:
    return edit_document_file(
        path=str(args.get("path", "")).strip(),
        content=str(args.get("content", "")),
        mode=str(args.get("mode", "append")),
        old_text=str(args.get("old_text", "")),
    )


def tool_get_capabilities(_args: dict[str, Any], _memory: MemoryStore) -> dict[str, Any]:
    """Generate an honest, dynamic capability and limitation summary directly from TOOLS_REGISTRY."""
    groups: dict[str, list[str]] = {
        "Apps & Windows": [],
        "Files & Documents": [],
        "Live Information": [],
        "Memory & Learning": [],
        "System, Media & Utilities": [],
    }
    app_names = {"open_app", "close_app", "open_url", "list_open_windows", "focus_window", "close_window", "close_tab", "switch_tab", "read_screen", "describe_screen", "take_screenshot"}
    doc_names = {"find_files", "open_file", "read_text_file", "create_document", "read_document", "edit_document", "create_note"}
    info_names = {"get_weather", "web_search", "fetch_url", "get_news"}
    memory_names = {"remember_fact", "forget_fact", "correct_fact", "recall_memory",
                    "propose_routine", "approve_routine", "run_routine", "offer_feedback"}

    for name, spec in TOOLS_REGISTRY.items():
        if name == "get_capabilities":
            continue
        label = f"{name}{' (confirm)' if spec.confirm_required else ''}"
        if name in app_names:
            groups["Apps & Windows"].append(label)
        elif name in doc_names:
            groups["Files & Documents"].append(label)
        elif name in info_names:
            groups["Live Information"].append(label)
        elif name in memory_names:
            groups["Memory & Learning"].append(label)
        else:
            groups["System, Media & Utilities"].append(label)

    limitations = [
        "No arbitrary shell/PowerShell execution",
        "No file deletion",
        "No sending emails or chat messages",
        "Screen reading/describing always needs confirmation; sensitive screens are blocked by default",
        "File access restricted to Home, Desktop, Documents, Downloads, and D:\\Clips",
    ]
    summary_parts = [f"{k}: {', '.join(v)}" for k, v in groups.items() if v]
    return {
        "ok": True,
        "verified": True,
        "message": "Capabilities (live tool registry): " + " | ".join(summary_parts) + ". Limitations: " + "; ".join(limitations) + ".",
        "data": {
            "tool_count": len(TOOLS_REGISTRY),
            "tools": sorted(TOOLS_REGISTRY.keys()),
            "groups": groups,
            "limitations": limitations,
        },
    }


def _expanded_diagnostics(stats: dict[str, Any], fps_info: dict[str, Any],
                          cfg: dict[str, Any]) -> dict[str, Any]:
    """Brick 7: perf grading + screen/setup readiness; never raises into diagnostics."""
    try:
        from core.perf import build_expanded_diagnostics

        fps_val = fps_info.get("fps") if isinstance(fps_info, dict) else None
        return build_expanded_diagnostics(
            stats=stats,
            fps=float(fps_val) if isinstance(fps_val, (int, float)) else None,
            density=str(cfg.get("orb_density", "medium")),
        )
    except Exception as exc:
        return {"error": str(exc)}


def tool_run_diagnostics(_args: dict[str, Any], memory: MemoryStore) -> dict[str, Any]:
    """EDITH guardian self-test checking health, DB, mic, wake engine, speaker gate, providers, RAM/CPU, and FPS."""
    cfg = load_config()
    stats = collect_system_stats()
    db_ok = False
    try:
        _ = memory.get_recent_messages(limit=1)
        _ = memory.get_pending_reminders()
        db_ok = memory.db_path.exists()
    except Exception:
        db_ok = False

    # Microphone check via sounddevice
    mic_info: dict[str, Any] = {"ok": False, "device": None, "sample_rate": None, "error": None}
    try:
        import sounddevice as sd

        devs = list(sd.query_devices())
        try:
            default_in_idx = sd.default.device[0]
        except Exception:
            default_in_idx = None
        in_dev = None
        if default_in_idx is not None and 0 <= int(default_in_idx) < len(devs):
            in_dev = devs[int(default_in_idx)]
        else:
            for d in devs:
                if int(d.get("max_input_channels", 0) or 0) > 0:
                    in_dev = d
                    break
        if in_dev and int(in_dev.get("max_input_channels", 0) or 0) > 0:
            mic_info = {
                "ok": True,
                "device": str(in_dev.get("name", "Default Microphone")),
                "sample_rate": int(float(in_dev.get("default_samplerate", 16000) or 16000)),
                "error": None,
            }
        else:
            mic_info["error"] = "No active recording input device found."
    except Exception as exc:
        mic_info["error"] = str(exc)

    runtime_diag: dict[str, Any] = {}
    if _DIAGNOSTICS_PROVIDER is not None:
        try:
            runtime_diag = _DIAGNOSTICS_PROVIDER() or {}
        except Exception as exc:
            runtime_diag = {"runtime_error": str(exc)}

    # Fallback wake & speaker & provider checks if invoked standalone without running FastAPI server
    wake_info = runtime_diag.get("wake")
    if not isinstance(wake_info, dict):
        hf_cfg = cfg.get("hands_free", {})
        enabled_phrases = [p.get("phrase") for p in cfg.get("wake_phrases", []) if p.get("enabled")]
        vosk_exists = (Path(__file__).resolve().parent.parent / "models" / "vosk-model-small-en-us-0.15").exists()
        wake_info = {
            "enabled": bool(hf_cfg.get("enabled", True)),
            "muted": bool(hf_cfg.get("muted", False)),
            "running": False,
            "model_ready": vosk_exists,
            "enabled_phrases": len(enabled_phrases),
            "status": "model_ready (server loop inactive in CLI)" if vosk_exists else "vosk model missing",
        }

    speaker_info = runtime_diag.get("speaker")
    if not isinstance(speaker_info, dict):
        try:
            from core.speaker import OwnerVoiceVerifier

            sv = OwnerVoiceVerifier(memory)
            speaker_info = sv.get_status()
        except Exception as exc:
            speaker_info = {"enabled": False, "enrolled": False, "error": str(exc)}

    providers_info = runtime_diag.get("providers")
    usage_info = runtime_diag.get("usage")
    if not isinstance(providers_info, dict) or not isinstance(usage_info, dict):
        try:
            from core.config import get_gemini_api_key, get_groq_api_key, get_openrouter_api_key
            from core.memory import utc_today

            today_rows = memory.get_api_usage_for_date(utc_today())
            p_cfg = cfg.get("providers", {})
            providers_info = {
                "groq": {"enabled": bool(p_cfg.get("groq", {}).get("enabled", True)), "key_present": bool(get_groq_api_key()), "status": "ready" if get_groq_api_key() else "missing_key"},
                "gemini": {"enabled": bool(p_cfg.get("gemini", {}).get("enabled", True)), "key_present": bool(get_gemini_api_key()), "status": "ready (privacy locked)" if get_gemini_api_key() else "missing_key"},
                "openrouter": {"enabled": bool(p_cfg.get("openrouter", {}).get("enabled", True)), "key_present": bool(get_openrouter_api_key()), "status": "key_present" if get_openrouter_api_key() else "missing_key"},
                "ollama": {"enabled": bool(p_cfg.get("ollama", {}).get("enabled", True)), "status": "checked when server online"},
            }
            usage_info = {"date_utc": utc_today(), "raw_models": today_rows}
        except Exception as exc:
            providers_info = {"error": str(exc)}
            usage_info = {}

    fps_info = runtime_diag.get("fps")
    if not isinstance(fps_info, dict):
        fps_info = {
            "fps": None,
            "density": cfg.get("orb_density", "medium"),
            "connected_clients": 0,
            "note": "No live browser client telemetry yet",
        }

    rss_mb = float(stats.get("jet_ram_mb", stats.get("jet_rss_mb", 0.0)) or 0.0)
    ram_ok = rss_mb <= 650.0
    issues: list[str] = []
    if not db_ok:
        issues.append("SQLite database check failed (cause: DB unreachable; fix: check jet.db permissions).")
    if not mic_info.get("ok"):
        issues.append(f"Microphone check failed (cause: {mic_info.get('error')}; fix: check Windows privacy/input device).")
    if not wake_info.get("model_ready"):
        issues.append("Wake engine Vosk model missing (fix: run setup or download vosk-model-small-en-us-0.15).")
    if not ram_ok:
        issues.append(f"JET RAM elevated at {rss_mb:.0f} MB (target ~600 MB; fix: restart backend if stale).")

    for pname in ("groq", "gemini", "openrouter", "ollama"):
        p_st = providers_info.get(pname, {}) if isinstance(providers_info, dict) else {}
        if not isinstance(p_st, dict) or not p_st.get("enabled", True):
            continue
        st_str = str(p_st.get("status", "")).lower()
        if any(bad in st_str for bad in ("invalid", "401", "error", "missing_key")):
            issues.append(
                f"Provider {pname}: {p_st.get('error') or p_st.get('status')} (fix: verify API key in .env)."
            )

    fps_val = fps_info.get("fps")
    fps_txt = f"{fps_val:.1f} FPS" if isinstance(fps_val, (int, float)) else "UI telemetry disconnected"
    mic_txt = mic_info.get("device") if mic_info.get("ok") else f"Unavailable ({mic_info.get('error')})"
    sp_txt = (
        f"enrolled ({speaker_info.get('mode')}, thresh {speaker_info.get('threshold')})"
        if speaker_info.get("enrolled")
        else ("disabled" if not speaker_info.get("enabled") else "not enrolled")
    )
    wake_txt = (
        f"muted"
        if wake_info.get("muted")
        else ("active" if wake_info.get("running") else wake_info.get("status", "ready"))
    )

    prov_parts: list[str] = []
    for pname in cfg.get("providers", {}).get("order", ["groq", "gemini", "openrouter", "ollama"]):
        p_st = providers_info.get(pname, {}) if isinstance(providers_info, dict) else {}
        if isinstance(p_st, dict):
            prov_parts.append(f"{pname}={p_st.get('status', 'unknown')}")

    report = (
        f"EDITH diagnostics: Core DB {'OK' if db_ok else 'FAIL'}; "
        f"Mic {mic_txt}; Wake {wake_txt}; Speaker gate {sp_txt}; "
        f"Providers [{', '.join(prov_parts)}]; "
        f"CPU {stats['cpu_percent']:.1f}%, Sys RAM {stats['ram_percent']:.1f}%, JET RSS {rss_mb:.1f} MB, Orb {fps_txt}."
    )
    if issues:
        report += " Warnings: " + " | ".join(issues[:4])
    else:
        report += " All active subsystems nominal."

    return {
        "ok": db_ok,
        "verified": True,
        "message": report,
        "data": {
            "health": {"db_ok": db_ok, "tool_count": len(TOOLS_REGISTRY)},
            "microphone": mic_info,
            "wake": wake_info,
            "speaker": speaker_info,
            "providers": providers_info,
            "usage": usage_info,
            "system": stats,
            "fps": fps_info,
            "issues": issues,
            "expanded": _expanded_diagnostics(stats, fps_info, cfg),
        },
    }


def tool_read_text_file(args: dict[str, Any], _memory: MemoryStore) -> dict[str, Any]:
    raw_path = str(args.get("path", "")).strip()
    allowed, resolved, err = is_path_allowed(raw_path)
    if not allowed or not resolved:
        return {"ok": False, "verified": False, "message": err}

    if not resolved.exists() or not resolved.is_file():
        return {"ok": False, "verified": False, "message": f"Text file not found: {resolved}"}

    size = resolved.stat().st_size
    if size > 512 * 1024:
        return {
            "ok": False,
            "verified": False,
            "message": f"File is too large to read directly ({size} bytes; max 512 KB).",
        }

    raw_bytes = resolved.read_bytes()
    if b"\x00" in raw_bytes[:4096]:
        return {"ok": False, "verified": False, "message": "File appears to be binary, not text."}

    try:
        content = raw_bytes.decode("utf-8")
    except UnicodeDecodeError:
        content = raw_bytes.decode("cp1252", errors="replace")

    max_chars = 12000
    truncated = len(content) > max_chars
    snippet = content[:max_chars]
    return {
        "ok": True,
        "verified": True,
        "message": f"Read {len(snippet)} characters from '{resolved.name}'{' (truncated)' if truncated else ''}.",
        "data": {
            "path": str(resolved),
            "size_bytes": size,
            "truncated": truncated,
            "content": snippet,
        },
    }


def tool_create_note(args: dict[str, Any], memory: MemoryStore) -> dict[str, Any]:
    title = str(args.get("title", "")).strip()
    body = str(args.get("body", "")).strip()
    if not title or len(title) > 120:
        return {"ok": False, "verified": False, "message": "Note title must be 1-120 characters."}
    if not body or len(body) > 10000:
        return {"ok": False, "verified": False, "message": "Note body must be 1-10000 characters."}

    notes_dir = get_named_folders()["documents"] / "JET" / "Notes"
    notes_dir.mkdir(parents=True, exist_ok=True)
    slug = re.sub(r"[^a-zA-Z0-9_-]+", "_", title).strip("_")[:48] or "note"
    ts = datetime.now().strftime("%Y%m%d_%H%M%S")
    note_path = notes_dir / f"{ts}_{slug}.md"

    allowed, resolved, err = is_path_allowed(note_path)
    if not allowed or not resolved:
        return {"ok": False, "verified": False, "message": err}

    resolved.write_text(f"# {title}\n\n{body}\n", encoding="utf-8")
    fact = memory.add_fact(title=title, content=body, file_path=str(resolved), tags="note")

    verified = resolved.exists() and resolved.stat().st_size > 0 and bool(fact.get("id"))
    if not verified:
        return {"ok": False, "verified": False, "message": "Failed to verify saved note."}

    return {
        "ok": True,
        "verified": True,
        "message": f"Note '{title}' saved to {resolved} and SQLite.",
        "data": {"id": fact["id"], "title": title, "path": str(resolved)},
    }


def tool_set_reminder(args: dict[str, Any], memory: MemoryStore) -> dict[str, Any]:
    raw_minutes = args.get("minutes")
    text = str(args.get("text", "")).strip()
    try:
        minutes = float(raw_minutes)
    except (TypeError, ValueError):
        return {"ok": False, "verified": False, "message": "Minutes must be a positive number."}

    if minutes <= 0 or minutes > 43200:
        return {"ok": False, "verified": False, "message": "Minutes must be between 0 and 43200 (30 days)."}
    if not text or len(text) > 500:
        return {"ok": False, "verified": False, "message": "Reminder text must be 1-500 characters."}

    reminder = memory.add_reminder(minutes=minutes, text=text)
    pending = memory.get_pending_reminders()
    verified = any(r["id"] == reminder["id"] for r in pending)
    if not verified:
        return {"ok": False, "verified": False, "message": "Reminder was not found in database after insert."}

    return {
        "ok": True,
        "verified": True,
        "message": f"Reminder set for {minutes:g} minute(s): '{text}' (due {reminder['due_at']}).",
        "data": reminder,
    }


def tool_type_text(args: dict[str, Any], _memory: MemoryStore) -> dict[str, Any]:
    text = str(args.get("text", ""))
    if not text or len(text) > 1000:
        return {"ok": False, "verified": False, "message": "Text must be 1-1000 characters."}

    sent_total = 0
    expected_total = 0
    for ch in text:
        if ch == "\n":
            events = [_make_vk_input(VK_CODES["enter"], False), _make_vk_input(VK_CODES["enter"], True)]
        elif ch == "\t":
            events = [_make_vk_input(VK_CODES["tab"], False), _make_vk_input(VK_CODES["tab"], True)]
        else:
            code = ord(ch)
            events = [_make_unicode_input(code, False), _make_unicode_input(code, True)]
        expected_total += len(events)
        sent_total += _send_inputs(events)
        time.sleep(0.002)

    verified = sent_total == expected_total
    return {
        "ok": verified,
        "verified": verified,
        "message": (
            f"Typed {len(text)} character(s)."
            if verified
            else f"Partial keyboard input: sent {sent_total}/{expected_total} events."
        ),
        "data": {"length": len(text), "events_sent": sent_total},
    }


def tool_press_keys(args: dict[str, Any], _memory: MemoryStore) -> dict[str, Any]:
    raw_keys = args.get("keys")
    if isinstance(raw_keys, str):
        parts = [p.strip().lower() for p in raw_keys.split("+") if p.strip()]
    elif isinstance(raw_keys, list):
        parts = [str(p).strip().lower() for p in raw_keys if str(p).strip()]
    else:
        return {"ok": False, "verified": False, "message": "keys must be a string or list of key names."}

    if not parts:
        return {"ok": False, "verified": False, "message": "No keys provided."}

    normalized_parts = [KEY_ALIASES.get(p, p) for p in parts]
    combo = "+".join(normalized_parts)

    if len(normalized_parts) == 1:
        if normalized_parts[0] not in ALLOWED_SINGLE_KEYS:
            return {
                "ok": False,
                "verified": False,
                "message": f"Key '{combo}' is not in the allowed keys whitelist.",
            }
    elif combo not in ALLOWED_KEY_COMBOS:
        return {
            "ok": False,
            "verified": False,
            "message": f"Key combination '{combo}' is not in the allowed combos whitelist.",
        }

    downs = [
        _make_vk_input(VK_CODES[k], key_up=False, extended=(k in EXTENDED_KEYS))
        for k in normalized_parts
    ]
    ups = [
        _make_vk_input(VK_CODES[k], key_up=True, extended=(k in EXTENDED_KEYS))
        for k in reversed(normalized_parts)
    ]
    events = downs + ups
    sent = _send_inputs(events)
    verified = sent == len(events)
    return {
        "ok": verified,
        "verified": verified,
        "message": f"Pressed '{combo}'." if verified else f"Failed to send '{combo}' ({sent}/{len(events)} events).",
        "data": {"combo": combo, "events_sent": sent},
    }


def collect_system_stats() -> dict[str, Any]:
    """Collect live CPU, RAM, battery, disk, and JET process RSS metrics."""
    cpu_pct = psutil.cpu_percent(interval=0.15)
    vm = psutil.virtual_memory()
    proc_rss_mb = round(psutil.Process().memory_info().rss / (1024 * 1024), 1)
    bat = psutil.sensors_battery()
    battery_info = None
    if bat is not None:
        battery_info = {
            "percent": round(float(bat.percent), 1),
            "plugged_in": bool(bat.power_plugged),
            "secs_left": int(bat.secsleft) if bat.secsleft not in (-1, -2) else None,
        }
    muted, vol = get_system_mute_and_volume()
    return {
        "cpu_percent": round(float(cpu_pct), 1),
        "ram_percent": round(float(vm.percent), 1),
        "ram_used_mb": round(vm.used / (1024 * 1024), 0),
        "ram_total_mb": round(vm.total / (1024 * 1024), 0),
        "jet_ram_mb": proc_rss_mb,
        "battery": battery_info,
        "volume_percent": vol,
        "muted": muted,
    }


def tool_get_system_stats(_args: dict[str, Any], _memory: MemoryStore) -> dict[str, Any]:
    stats = collect_system_stats()
    bat = stats["battery"]
    bat_str = (
        f"{bat['percent']}% ({'charging' if bat['plugged_in'] else 'on battery'})"
        if bat
        else "unavailable"
    )
    msg = (
        f"CPU: {stats['cpu_percent']}%, "
        f"RAM: {stats['ram_percent']}% ({int(stats['ram_used_mb'])}/{int(stats['ram_total_mb'])} MB), "
        f"Battery: {bat_str}, "
        f"JET backend RAM: {stats['jet_ram_mb']} MB."
    )
    return {"ok": True, "verified": True, "message": msg, "data": stats}


def tool_get_time(_args: dict[str, Any], _memory: MemoryStore) -> dict[str, Any]:
    now = datetime.now()
    formatted = now.strftime("%A, %B %d, %Y at %I:%M:%S %p")
    return {
        "ok": True,
        "verified": True,
        "message": f"It is {formatted}.",
        "data": {
            "iso": now.isoformat(timespec="seconds"),
            "time": now.strftime("%I:%M %p"),
            "date": now.strftime("%A, %B %d, %Y"),
        },
    }


def tool_take_screenshot(_args: dict[str, Any], _memory: MemoryStore) -> dict[str, Any]:
    shots_dir = get_named_folders()["documents"] / "JET" / "Screenshots"
    shots_dir.mkdir(parents=True, exist_ok=True)
    ts = datetime.now().strftime("%Y%m%d_%H%M%S_%f")[:18]
    out_path = shots_dir / f"screenshot_{ts}.png"

    allowed, resolved, err = is_path_allowed(out_path)
    if not allowed or not resolved:
        return {"ok": False, "verified": False, "message": err}

    try:
        with mss.mss() as sct:
            monitor = sct.monitors[1] if len(sct.monitors) > 1 else sct.monitors[0]
            raw = sct.grab(monitor)
            img = Image.frombytes("RGB", raw.size, raw.bgra, "raw", "BGRX")
            img.save(str(resolved), format="PNG")
    except Exception as exc:
        return {"ok": False, "verified": False, "message": f"Screenshot failed: {exc}"}

    if not resolved.exists() or resolved.stat().st_size == 0:
        return {"ok": False, "verified": False, "message": "Screenshot file was not created."}

    with Image.open(resolved) as verify_img:
        width, height = verify_img.size

    return {
        "ok": True,
        "verified": True,
        "message": f"Screenshot saved to {resolved} ({width}x{height}).",
        "data": {
            "path": str(resolved),
            "width": width,
            "height": height,
            "size_bytes": resolved.stat().st_size,
        },
    }


def tool_set_volume(args: dict[str, Any], _memory: MemoryStore) -> dict[str, Any]:
    try:
        level = int(round(float(args.get("level"))))
    except (TypeError, ValueError):
        return {"ok": False, "verified": False, "message": "Volume level must be an integer 0-100."}

    if level < 0 or level > 100:
        return {"ok": False, "verified": False, "message": "Volume level must be between 0 and 100."}

    try:
        def _apply(ep: Any) -> tuple[int, bool]:
            if level > 0 and ep.GetMute():
                ep.SetMute(0, None)
            ep.SetMasterVolumeLevelScalar(level / 100.0, None)
            actual = int(round(ep.GetMasterVolumeLevelScalar() * 100))
            muted = bool(ep.GetMute())
            return actual, muted

        actual, muted = _with_endpoint_volume(_apply)
    except Exception as exc:
        return {"ok": False, "verified": False, "message": f"Failed to set volume: {exc}"}

    verified = abs(actual - level) <= 2
    return {
        "ok": verified,
        "verified": verified,
        "message": f"System volume set to {actual}%{' (muted)' if muted else ''}.",
        "data": {"requested": level, "actual": actual, "muted": muted},
    }


def tool_media_play_pause(_args: dict[str, Any], _memory: MemoryStore) -> dict[str, Any]:
    vk = VK_CODES["playpause"]
    events = [_make_vk_input(vk, False, extended=True), _make_vk_input(vk, True, extended=True)]
    sent = _send_inputs(events)
    verified = sent == 2
    return {
        "ok": verified,
        "verified": verified,
        "message": "Toggled media play/pause." if verified else "Failed to send media play/pause key.",
        "data": {"events_sent": sent},
    }


def tool_lock_pc(_args: dict[str, Any], _memory: MemoryStore) -> dict[str, Any]:
    ok = bool(ctypes.windll.user32.LockWorkStation())
    return {
        "ok": ok,
        "verified": ok,
        "message": "Workstation locked." if ok else "LockWorkStation call failed.",
        "data": {"locked": ok},
    }


# --- Rule-Only Helpers (Not Exposed to LLM Tool Schema) ---
def rule_close_app(name: str, memory: MemoryStore) -> dict[str, Any]:
    raw_name = str(name).strip()
    if not raw_name or len(raw_name) > 80:
        res = {"ok": False, "verified": False, "message": "Invalid app name."}
        memory.log_action("close_app", {"name": raw_name}, res, success=False, source="rule")
        return res
    res = close_apps_gracefully([raw_name], force=False, confirm_unsaved_approved=False)
    memory.log_action("close_app", {"name": raw_name}, res, success=bool(res.get("ok")), source="rule")
    return res


def rule_adjust_volume(action: str, memory: MemoryStore, level: int | None = None) -> dict[str, Any]:
    action_l = action.lower().strip()
    try:
        if action_l == "set" and level is not None:
            res = tool_set_volume({"level": level}, memory)
            memory.log_action("set_volume", {"level": level}, res, success=res["ok"], source="rule")
            return res

        def _do(ep: Any) -> dict[str, Any]:
            cur_level = int(round(ep.GetMasterVolumeLevelScalar() * 100))
            if action_l == "up":
                new_level = min(100, cur_level + 10)
                if ep.GetMute():
                    ep.SetMute(0, None)
                ep.SetMasterVolumeLevelScalar(new_level / 100.0, None)
            elif action_l == "down":
                new_level = max(0, cur_level - 10)
                ep.SetMasterVolumeLevelScalar(new_level / 100.0, None)
            elif action_l == "mute":
                ep.SetMute(1, None)
            elif action_l == "unmute":
                ep.SetMute(0, None)
            actual = int(round(ep.GetMasterVolumeLevelScalar() * 100))
            muted = bool(ep.GetMute())
            return {
                "ok": True,
                "verified": True,
                "message": (
                    f"System volume muted (level {actual}%)."
                    if muted
                    else f"System volume is now {actual}%."
                ),
                "data": {"volume": actual, "muted": muted},
            }

        res = _with_endpoint_volume(_do)
    except Exception as exc:
        res = {"ok": False, "verified": False, "message": f"Volume command failed: {exc}"}

    memory.log_action("adjust_volume", {"action": action_l, "level": level}, res, success=res["ok"], source="rule")
    return res


def rule_open_folder(folder_name: str, memory: MemoryStore) -> dict[str, Any]:
    key = folder_name.strip().lower()
    folders = get_named_folders()
    if key not in ("downloads", "documents", "desktop", "clips"):
        res = {"ok": False, "verified": False, "message": f"Unsupported folder '{folder_name}'."}
        memory.log_action("open_folder", {"folder": folder_name}, res, success=False, source="rule")
        return res

    target = folders[key]
    allowed, resolved, err = is_path_allowed(target)
    if not allowed or not resolved:
        res = {"ok": False, "verified": False, "message": err}
        memory.log_action("open_folder", {"folder": folder_name}, res, success=False, source="rule")
        return res

    if not resolved.exists():
        res = {"ok": False, "verified": False, "message": f"Folder does not exist: {resolved}"}
        memory.log_action("open_folder", {"folder": folder_name}, res, success=False, source="rule")
        return res

    try:
        os.startfile(str(resolved))  # noqa: S606 - validated named user folder
        res = {
            "ok": True,
            "verified": resolved.exists(),
            "message": f"Opened {key} folder ({resolved}).",
            "data": {"path": str(resolved)},
        }
    except OSError as exc:
        res = {"ok": False, "verified": False, "message": f"Failed to open folder: {exc}"}

    memory.log_action("open_folder", {"folder": folder_name}, res, success=res["ok"], source="rule")
    return res


# --- Brick 7: screen understanding tools (confirm-gated, local-first) ---
def _foreground_window_title() -> str:
    try:
        wins = list_open_windows_native()
        fg = next((w for w in wins if w.get("is_foreground")), None)
        return str((fg or {}).get("title") or "")
    except Exception:
        return ""


def tool_read_screen(args: dict[str, Any], _memory: MemoryStore) -> dict[str, Any]:
    """Local OCR of the screen. Registry confirm_required gates this handler;
    the image never leaves the PC and returned text is redacted."""
    from core.screen import read_screen

    return read_screen(
        confirmed=True,  # user approved via confirm_required prompt (privacy warning shown)
        confirm_sensitive=bool(args.get("confirm_sensitive", False)),
        window_title=_foreground_window_title(),
    )


def tool_describe_screen(args: dict[str, Any], _memory: MemoryStore) -> dict[str, Any]:
    """Describe the screen: confirmed Groq vision if configured, else local OCR summary."""
    from core.screen import describe_screen

    return describe_screen(
        str(args.get("question", "") or "")[:500],
        confirmed=True,  # user approved via confirm_required prompt (privacy warning shown)
        confirm_sensitive=bool(args.get("confirm_sensitive", False)),
        window_title=_foreground_window_title(),
    )


# --- Brick 5: memory + behaviour learning tools (local only, personal) ---
def _learning(memory: MemoryStore) -> LearningEngine:
    return LearningEngine(memory, load_config())


def tool_remember_fact(args: dict[str, Any], memory: MemoryStore) -> dict[str, Any]:
    res = _learning(memory).remember_fact(
        str(args.get("content", "")),
        title=str(args.get("title", "") or ""),
        category=str(args.get("category", "general") or "general"),
    )
    if not res.get("ok"):
        return {"ok": False, "verified": False, "message": res.get("message", "Could not remember that.")}
    fact = res["fact"]
    return {"ok": True, "verified": True,
            "message": f"Remembered, sir: {fact['content']}",
            "data": {"id": fact["id"], "title": fact["title"],
                     "confidence": fact["confidence"], "source": fact["source"],
                     "personal": True}}


def tool_forget_fact(args: dict[str, Any], memory: MemoryStore) -> dict[str, Any]:
    res = _learning(memory).forget_fact(str(args.get("query", "")))
    return {"ok": bool(res.get("ok")), "verified": bool(res.get("ok")),
            "message": res.get("message", "Nothing forgotten."),
            "data": {"forgotten": res.get("forgotten", []), "personal": True}}


def tool_correct_fact(args: dict[str, Any], memory: MemoryStore) -> dict[str, Any]:
    res = _learning(memory).correct_fact(
        str(args.get("query", "")), str(args.get("new_content", "")))
    if not res.get("ok"):
        return {"ok": False, "verified": False, "message": res.get("message", "Could not correct that.")}
    verb = "Corrected" if res.get("corrected") else "Remembered"
    return {"ok": True, "verified": True,
            "message": f"{verb}, sir: {res['fact']['content']}",
            "data": {"id": res["fact"]["id"], "corrected": bool(res.get("corrected")),
                     "personal": True}}


def tool_recall_memory(args: dict[str, Any], memory: MemoryStore) -> dict[str, Any]:
    engine = _learning(memory)
    query = str(args.get("query", "") or "").strip()
    try:
        limit = max(1, min(10, int(args.get("limit") or 5)))
    except (TypeError, ValueError):
        limit = 5
    items = engine.search_memory(query, limit=limit)
    if not items:
        return {"ok": True, "verified": True,
                "message": "I have nothing remembered about that yet, sir."
                           if query else "I have nothing remembered yet, sir.",
                "data": {"items": [], "personal": True}}
    lines = [f"{i['title']}: {i['content']}" for i in items]
    return {"ok": True, "verified": True,
            "message": "Here is what I remember, sir: " + "; ".join(lines) + ".",
            "data": {"items": [{"title": i["title"], "content": i["content"],
                                "confidence": i["confidence"], "source": i["source"]}
                               for i in items],
                     "personal": True}}


def tool_propose_routine(args: dict[str, Any], memory: MemoryStore) -> dict[str, Any]:
    res = _learning(memory).propose_routine(
        str(args.get("name", "")), args.get("steps"),
        description=str(args.get("description", "") or ""))
    return {"ok": bool(res.get("ok")), "verified": bool(res.get("ok")),
            "message": res.get("message", "Could not propose that routine."),
            "data": {"routine": res.get("routine"), "personal": True}}


def tool_approve_routine(args: dict[str, Any], memory: MemoryStore) -> dict[str, Any]:
    # Registry confirm_required=True is the actual user-approval gate; this
    # handler only runs after the user confirms in the UI.
    res = _learning(memory).approve_routine(str(args.get("name", "")))
    return {"ok": bool(res.get("ok")), "verified": bool(res.get("ok")),
            "message": res.get("message", "Could not approve that routine."),
            "data": {"routine": res.get("routine"), "personal": True}}


def tool_run_routine(args: dict[str, Any], memory: MemoryStore) -> dict[str, Any]:
    engine = _learning(memory)
    res = engine.run_routine(
        str(args.get("name", "")),
        lambda tool, step_args: execute_tool(tool, step_args, memory, source="routine"),
    )
    out = {"ok": bool(res.get("ok")), "verified": bool(res.get("ok")),
           "message": res.get("message", "Routine did not run."),
           "data": {"steps": res.get("steps", []), "personal": True}}
    if res.get("needs_approval"):
        out["needs_approval"] = True
    return out


def tool_offer_feedback(args: dict[str, Any], memory: MemoryStore) -> dict[str, Any]:
    res = _learning(memory).record_offer_feedback(
        str(args.get("offer_key", "")), bool(args.get("accepted")))
    return {"ok": bool(res.get("ok")), "verified": bool(res.get("ok")),
            "message": res.get("message", "Offer not found."),
            "data": {"offer": res.get("offer"), "personal": True}}


# --- Tool Registry (Strictly Whitelisted 16 LLM Tools) ---
@dataclass(frozen=True)
class ToolSpec:
    name: str
    description: str
    parameters: dict[str, Any]
    confirm_required: bool
    handler: Callable[[dict[str, Any], MemoryStore], dict[str, Any]]


TOOLS_REGISTRY: dict[str, ToolSpec] = {
    "open_app": ToolSpec(
        name="open_app",
        description="Open an installed desktop app or shortcut.",
        parameters={
            "type": "object",
            "properties": {"name": {"type": "string", "description": "App name."}},
            "required": ["name"],
            "additionalProperties": False,
        },
        confirm_required=False,
        handler=tool_open_app,
    ),
    "close_app": ToolSpec(
        name="close_app",
        description="Gracefully close one or more running apps.",
        parameters={
            "type": "object",
            "properties": {
                "name": {"type": "string"},
                "names": {"type": "array", "items": {"type": "string"}},
                "force": {"type": "boolean"},
                "confirm_unsaved": {"type": "boolean"},
            },
            "additionalProperties": False,
        },
        confirm_required=False,
        handler=tool_close_app,
    ),
    "open_url": ToolSpec(
        name="open_url",
        description="Open http/https URL in browser ONLY when explicitly asked to open a webpage.",
        parameters={
            "type": "object",
            "properties": {
                "url": {"type": "string"},
                "browser": {"type": "string", "description": "Optional browser ('brave', 'chrome', 'edge')."},
            },
            "required": ["url"],
            "additionalProperties": False,
        },
        confirm_required=False,
        handler=tool_open_url,
    ),
    "list_open_windows": ToolSpec(
        name="list_open_windows",
        description="List open visible windows and processes.",
        parameters={
            "type": "object",
            "properties": {"filter": {"type": "string"}},
            "additionalProperties": False,
        },
        confirm_required=False,
        handler=tool_list_open_windows,
    ),
    "focus_window": ToolSpec(
        name="focus_window",
        description="Restore and focus a matching window.",
        parameters={
            "type": "object",
            "properties": {"target": {"type": "string"}},
            "required": ["target"],
            "additionalProperties": False,
        },
        confirm_required=False,
        handler=tool_focus_window,
    ),
    "close_window": ToolSpec(
        name="close_window",
        description="Gracefully close a specific window.",
        parameters={
            "type": "object",
            "properties": {"target": {"type": "string"}, "confirm_unsaved": {"type": "boolean"}},
            "additionalProperties": False,
        },
        confirm_required=False,
        handler=tool_close_window,
    ),
    "close_tab": ToolSpec(
        name="close_tab",
        description="Close a browser tab: target names it ('YouTube'); omit target for the active tab.",
        parameters={
            "type": "object",
            "properties": {"target": {"type": "string"}, "browser": {"type": "string"}},
            "additionalProperties": False,
        },
        confirm_required=False,
        handler=tool_close_tab,
    ),
    "switch_tab": ToolSpec(
        name="switch_tab",
        description="Switch to an already-open browser tab by site/title ('YouTube', 'the other tab', 'first tab'). Tracked tabs exist even when not foreground; never open a duplicate instead.",
        parameters={
            "type": "object",
            "properties": {
                "match": {"type": "string", "description": "Tab site/title or reference ('YouTube', 'other', 'first')."},
                "browser": {"type": "string", "description": "Optional browser ('brave', 'chrome', 'edge')."},
            },
            "required": ["match"],
            "additionalProperties": False,
        },
        confirm_required=False,
        handler=tool_switch_tab,
    ),
    "get_weather": ToolSpec(
        name="get_weather",
        description="Live weather, AQI, humidity, wind, and today/tomorrow forecast (omit city to use local city).",
        parameters={
            "type": "object",
            "properties": {"city": {"type": "string", "description": "Optional city override; omit for local city."}},
            "additionalProperties": False,
        },
        confirm_required=False,
        handler=tool_get_weather,
    ),
    "web_search": ToolSpec(
        name="web_search",
        description="Server-side web search returning top 5 snippets/sources without opening a browser.",
        parameters={
            "type": "object",
            "properties": {"query": {"type": "string"}},
            "required": ["query"],
            "additionalProperties": False,
        },
        confirm_required=False,
        handler=tool_web_search,
    ),
    "fetch_url": ToolSpec(
        name="fetch_url",
        description="Fetch readable webpage text server-side (use only if search snippets lack detail).",
        parameters={
            "type": "object",
            "properties": {"url": {"type": "string"}, "max_chars": {"type": "integer"}},
            "required": ["url"],
            "additionalProperties": False,
        },
        confirm_required=False,
        handler=tool_fetch_url,
    ),
    "get_news": ToolSpec(
        name="get_news",
        description="Fetch top RSS news headlines with sources and timestamps.",
        parameters={
            "type": "object",
            "properties": {"topic": {"type": "string"}, "limit": {"type": "integer"}},
            "additionalProperties": False,
        },
        confirm_required=False,
        handler=tool_get_news,
    ),
    "find_files": ToolSpec(
        name="find_files",
        description="Search allowed folders (exact + fuzzy/phonetic filename match).",
        parameters={
            "type": "object",
            "properties": {"query": {"type": "string"}},
            "required": ["query"],
            "additionalProperties": False,
        },
        confirm_required=False,
        handler=tool_find_files,
    ),
    "open_file": ToolSpec(
        name="open_file",
        description="Open non-executable file by exact path or fuzzy name in allowed folders.",
        parameters={
            "type": "object",
            "properties": {"path": {"type": "string"}},
            "required": ["path"],
            "additionalProperties": False,
        },
        confirm_required=False,
        handler=tool_open_file,
    ),
    "read_text_file": ToolSpec(
        name="read_text_file",
        description="Read plain text file inside allowed folders.",
        parameters={
            "type": "object",
            "properties": {"path": {"type": "string"}},
            "required": ["path"],
            "additionalProperties": False,
        },
        confirm_required=False,
        handler=tool_read_text_file,
    ),
    "create_document": ToolSpec(
        name="create_document",
        description="Create .docx, .txt, or .md document (asks title if missing) and optionally open it.",
        parameters={
            "type": "object",
            "properties": {
                "title": {"type": "string"},
                "content": {"type": "string"},
                "file_type": {"type": "string", "description": "docx, txt, or md."},
                "folder": {"type": "string", "description": "Optional folder override; omit for default Documents/JET."},
                "open_after": {"type": "boolean"},
            },
            "required": ["title"],
            "additionalProperties": False,
        },
        confirm_required=False,
        handler=tool_create_document,
    ),
    "read_document": ToolSpec(
        name="read_document",
        description="Read .docx/.pdf/.txt/.md text/chunks (recent=true picks latest matching file).",
        parameters={
            "type": "object",
            "properties": {
                "path": {"type": "string"},
                "recent": {"type": "boolean"},
                "file_type": {"type": "string"},
                "chunk_index": {"type": "integer"},
            },
            "additionalProperties": False,
        },
        confirm_required=False,
        handler=tool_read_document,
    ),
    "edit_document": ToolSpec(
        name="edit_document",
        description="Append/edit .docx/.txt/.md file (confirm required).",
        parameters={
            "type": "object",
            "properties": {
                "path": {"type": "string"},
                "content": {"type": "string"},
                "mode": {"type": "string", "description": "append, heading, or replace."},
                "old_text": {"type": "string"},
            },
            "required": ["path", "content"],
            "additionalProperties": False,
        },
        confirm_required=True,
        handler=tool_edit_document,
    ),
    "get_capabilities": ToolSpec(
        name="get_capabilities",
        description="List verified JET tools and honest limitations.",
        parameters={"type": "object", "properties": {}, "additionalProperties": False},
        confirm_required=False,
        handler=tool_get_capabilities,
    ),
    "run_diagnostics": ToolSpec(
        name="run_diagnostics",
        description="EDITH system self-test checking health, DB, mic, wake engine, speaker gate, AI providers, RAM/CPU, and FPS.",
        parameters={"type": "object", "properties": {}, "additionalProperties": False},
        confirm_required=False,
        handler=tool_run_diagnostics,
    ),
    "create_note": ToolSpec(
        name="create_note",
        description="Save a note to Documents/JET/Notes and SQLite.",
        parameters={
            "type": "object",
            "properties": {"title": {"type": "string"}, "body": {"type": "string"}},
            "required": ["title", "body"],
            "additionalProperties": False,
        },
        confirm_required=False,
        handler=tool_create_note,
    ),
    "set_reminder": ToolSpec(
        name="set_reminder",
        description="Schedule a reminder after N minutes.",
        parameters={
            "type": "object",
            "properties": {"minutes": {"type": "number"}, "text": {"type": "string"}},
            "required": ["minutes", "text"],
            "additionalProperties": False,
        },
        confirm_required=False,
        handler=tool_set_reminder,
    ),
    "type_text": ToolSpec(
        name="type_text",
        description="Type text into active window.",
        parameters={
            "type": "object",
            "properties": {"text": {"type": "string"}},
            "required": ["text"],
            "additionalProperties": False,
        },
        confirm_required=False,
        handler=tool_type_text,
    ),
    "press_keys": ToolSpec(
        name="press_keys",
        description="Press allowed key or combo (enter, escape, ctrl+c, alt+tab, win+d, playpause).",
        parameters={
            "type": "object",
            "properties": {"keys": {"type": "string"}},
            "required": ["keys"],
            "additionalProperties": False,
        },
        confirm_required=False,
        handler=tool_press_keys,
    ),
    "get_system_stats": ToolSpec(
        name="get_system_stats",
        description="Get CPU, RAM, battery, volume, and JET RSS.",
        parameters={"type": "object", "properties": {}, "additionalProperties": False},
        confirm_required=False,
        handler=tool_get_system_stats,
    ),
    "get_time": ToolSpec(
        name="get_time",
        description="Get local date and time.",
        parameters={"type": "object", "properties": {}, "additionalProperties": False},
        confirm_required=False,
        handler=tool_get_time,
    ),
    "take_screenshot": ToolSpec(
        name="take_screenshot",
        description="Save a screenshot of primary display.",
        parameters={"type": "object", "properties": {}, "additionalProperties": False},
        confirm_required=False,
        handler=tool_take_screenshot,
    ),
    "read_screen": ToolSpec(
        name="read_screen",
        description="Read text on the user's screen via local OCR (confirm required, privacy warning; image never leaves PC; sensitive screens need confirm_sensitive after explicit user approval).",
        parameters={
            "type": "object",
            "properties": {"confirm_sensitive": {"type": "boolean"}},
            "additionalProperties": False,
        },
        confirm_required=True,
        handler=tool_read_screen,
    ),
    "describe_screen": ToolSpec(
        name="describe_screen",
        description="Describe what is on the user's screen (confirm required, privacy warning; screenshot may go to configured Groq vision model, never Gemini/OpenRouter by default; sensitive screens blocked unless confirm_sensitive after explicit user approval).",
        parameters={
            "type": "object",
            "properties": {
                "question": {"type": "string", "description": "Optional focus question about the screen."},
                "confirm_sensitive": {"type": "boolean"},
            },
            "additionalProperties": False,
        },
        confirm_required=True,
        handler=tool_describe_screen,
    ),
    "set_volume": ToolSpec(
        name="set_volume",
        description="Set system volume 0-100.",
        parameters={
            "type": "object",
            "properties": {"level": {"type": "integer", "minimum": 0, "maximum": 100}},
            "required": ["level"],
            "additionalProperties": False,
        },
        confirm_required=False,
        handler=tool_set_volume,
    ),
    "media_play_pause": ToolSpec(
        name="media_play_pause",
        description="Toggle media play/pause.",
        parameters={"type": "object", "properties": {}, "additionalProperties": False},
        confirm_required=False,
        handler=tool_media_play_pause,
    ),
    "lock_pc": ToolSpec(
        name="lock_pc",
        description="Lock Windows PC (confirm required).",
        parameters={"type": "object", "properties": {}, "additionalProperties": False},
        confirm_required=True,
        handler=tool_lock_pc,
    ),
    "remember_fact": ToolSpec(
        name="remember_fact",
        description="Remember a personal fact/preference locally (private; never sent to Gemini/OpenRouter).",
        parameters={
            "type": "object",
            "properties": {"content": {"type": "string"}, "title": {"type": "string"},
                           "category": {"type": "string"}},
            "required": ["content"],
            "additionalProperties": False,
        },
        confirm_required=False,
        handler=tool_remember_fact,
    ),
    "forget_fact": ToolSpec(
        name="forget_fact",
        description="Forget remembered facts matching a query (confirm required; content is erased locally).",
        parameters={
            "type": "object",
            "properties": {"query": {"type": "string"}},
            "required": ["query"],
            "additionalProperties": False,
        },
        confirm_required=True,
        handler=tool_forget_fact,
    ),
    "correct_fact": ToolSpec(
        name="correct_fact",
        description="Correct a remembered fact: query identifies it, new_content replaces it.",
        parameters={
            "type": "object",
            "properties": {"query": {"type": "string"}, "new_content": {"type": "string"}},
            "required": ["query", "new_content"],
            "additionalProperties": False,
        },
        confirm_required=False,
        handler=tool_correct_fact,
    ),
    "recall_memory": ToolSpec(
        name="recall_memory",
        description="Recall remembered personal facts matching a query (omit query for strongest memories). Private/local only.",
        parameters={
            "type": "object",
            "properties": {"query": {"type": "string"}, "limit": {"type": "integer"}},
            "additionalProperties": False,
        },
        confirm_required=False,
        handler=tool_recall_memory,
    ),
    "propose_routine": ToolSpec(
        name="propose_routine",
        description="Propose a named routine of safe tool steps. It never runs until the user approves it.",
        parameters={
            "type": "object",
            "properties": {
                "name": {"type": "string"},
                "description": {"type": "string"},
                "steps": {"type": "array", "items": {"type": "object"}},
            },
            "required": ["name", "steps"],
            "additionalProperties": False,
        },
        confirm_required=False,
        handler=tool_propose_routine,
    ),
    "approve_routine": ToolSpec(
        name="approve_routine",
        description="Approve a proposed routine (confirm required: only after explicit user approval).",
        parameters={
            "type": "object",
            "properties": {"name": {"type": "string"}},
            "required": ["name"],
            "additionalProperties": False,
        },
        confirm_required=True,
        handler=tool_approve_routine,
    ),
    "run_routine": ToolSpec(
        name="run_routine",
        description="Run an approved named routine's steps. Unapproved routines never run.",
        parameters={
            "type": "object",
            "properties": {"name": {"type": "string"}},
            "required": ["name"],
            "additionalProperties": False,
        },
        confirm_required=False,
        handler=tool_run_routine,
    ),
    "offer_feedback": ToolSpec(
        name="offer_feedback",
        description="Record accept/reject for a proactive offer by offer_key; repeated rejects suppress it.",
        parameters={
            "type": "object",
            "properties": {"offer_key": {"type": "string"}, "accepted": {"type": "boolean"}},
            "required": ["offer_key", "accepted"],
            "additionalProperties": False,
        },
        confirm_required=False,
        handler=tool_offer_feedback,
    ),
}


def get_llm_tool_schemas(nullable_optional: bool = True) -> list[dict[str, Any]]:
    """Return OpenAI-compatible tool schemas; nullable_optional=False normalizes single types for Gemini/OpenRouter."""
    schemas: list[dict[str, Any]] = []
    for spec in TOOLS_REGISTRY.values():
        params = dict(spec.parameters)
        props = params.get("properties")
        req = set(params.get("required") or [])
        if isinstance(props, dict) and props:
            new_props: dict[str, Any] = {}
            for k, v in props.items():
                pdef = dict(v) if isinstance(v, dict) else v
                if nullable_optional and k not in req and isinstance(pdef, dict) and isinstance(pdef.get("type"), str):
                    pdef["type"] = [pdef["type"], "null"]
                elif not nullable_optional and isinstance(pdef, dict) and isinstance(pdef.get("type"), list):
                    non_null = [t for t in pdef["type"] if t != "null"]
                    pdef["type"] = non_null[0] if non_null else "string"
                new_props[k] = pdef
            params["properties"] = new_props
        schemas.append(
            {
                "type": "function",
                "function": {
                    "name": spec.name,
                    "description": spec.description,
                    "parameters": params,
                },
            }
        )
    return schemas


def get_tool_spec(name: str) -> ToolSpec | None:
    return TOOLS_REGISTRY.get(name)


def is_whitelisted_tool(name: str) -> bool:
    return name in TOOLS_REGISTRY


def execute_tool(
    name: str,
    args: dict[str, Any] | None,
    memory: MemoryStore,
    source: str = "llm",
) -> dict[str, Any]:
    """Validate tool membership, execute it, verify result, and log to action_log."""
    raw_args = args if isinstance(args, dict) else {}
    safe_args = {k: v for k, v in raw_args.items() if v is not None}
    spec = TOOLS_REGISTRY.get(name)
    if not spec:
        res = {
            "ok": False,
            "verified": False,
            "message": f"Tool '{name}' is not in the Phase 1A whitelist.",
        }
        memory.log_action(name, safe_args, res, success=False, source=source)
        return res

    # Reject unknown arguments when additionalProperties is False
    allowed_keys = set(spec.parameters.get("properties", {}).keys())
    unknown_keys = set(safe_args.keys()) - allowed_keys
    if unknown_keys:
        res = {
            "ok": False,
            "verified": False,
            "message": f"Unexpected arguments for {name}: {sorted(unknown_keys)}",
        }
        memory.log_action(name, safe_args, res, success=False, source=source)
        return res

    required_keys = set(spec.parameters.get("required", []))
    missing = [k for k in required_keys if k not in safe_args]
    if missing:
        res = {
            "ok": False,
            "verified": False,
            "message": f"Missing required arguments for {name}: {missing}",
        }
        memory.log_action(name, safe_args, res, success=False, source=source)
        return res

    try:
        res = spec.handler(safe_args, memory)
    except Exception as exc:
        res = {"ok": False, "verified": False, "message": f"Tool '{name}' raised an error: {exc}"}

    memory.log_action(name, safe_args, res, success=bool(res.get("ok")), source=source)
    return res
