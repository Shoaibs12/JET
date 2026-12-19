"""Dynamic Windows app discovery, fuzzy app resolution, and Win32 window/tab management."""

from __future__ import annotations

import ctypes
from ctypes import wintypes
from dataclasses import dataclass
from difflib import get_close_matches
import os
from pathlib import Path
import re
import struct
import subprocess
import sys
import threading
import time
from typing import Any, Callable
import urllib.request

try:
    import winreg
except ImportError:  # Linux test environment
    winreg = None  # type: ignore

try:
    import psutil
except ImportError:
    psutil = None  # type: ignore

IS_WINDOWS = sys.platform.startswith("win")

from core.config import load_config

SW_RESTORE = 9
WM_CLOSE = 0x0010
DWMWA_CLOAKED = 14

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

BROWSER_PROCESS_MAP: dict[str, tuple[str, ...]] = {
    "brave": ("brave.exe",),
    "brave browser": ("brave.exe",),
    "chrome": ("chrome.exe",),
    "google chrome": ("chrome.exe",),
    "edge": ("msedge.exe",),
    "microsoft edge": ("msedge.exe",),
    "firefox": ("firefox.exe",),
    "mozilla firefox": ("firefox.exe",),
    "opera": ("opera.exe",),
}

APP_ALIASES: dict[str, tuple[str, ...]] = {
    "brave": ("brave", "brave browser", "brave.exe"),
    "chrome": ("chrome", "google chrome", "chrome.exe"),
    "edge": ("edge", "microsoft edge", "msedge.exe"),
    "firefox": ("firefox", "mozilla firefox", "firefox.exe"),
    "vscode": ("vscode", "vs code", "visual studio code", "code.exe"),
    "word": ("word", "microsoft word", "winword", "winword.exe"),
    "excel": ("excel", "microsoft excel", "excel.exe"),
    "powerpoint": ("powerpoint", "microsoft powerpoint", "powerpnt.exe"),
    "onenote": ("onenote", "microsoft onenote", "onenote.exe"),
    "notepad": ("notepad", "notepad.exe"),
    "calculator": ("calculator", "calc", "calc.exe", "calculatorapp.exe"),
    "paint": ("paint", "mspaint", "mspaint.exe"),
    "vlc": ("vlc", "vlc media player", "vlc.exe"),
    "spotify": ("spotify", "spotify.exe", "spotify:"),
    "explorer": ("explorer", "file explorer", "files", "explorer.exe"),
    "task manager": ("task manager", "taskmgr", "taskmgr.exe"),
    "settings": ("settings", "ms-settings:"),
    "zoom": ("zoom", "zoom workplace", "zoom.exe"),
    "adobe acrobat": ("adobe acrobat", "acrobat", "acrobat.exe"),
    "github desktop": ("github desktop", "githubdesktop.exe"),
}

EDITOR_PROCESSES = {
    "notepad.exe",
    "winword.exe",
    "excel.exe",
    "powerpnt.exe",
    "wordpad.exe",
    "code.exe",
}

_APP_INDEX_LOCK = threading.RLock()
_APP_INDEX_CACHE: tuple[float, list[dict[str, str]]] | None = None
_APP_INDEX_TTL_SEC = 180.0


def parse_lnk_target(lnk_path: Path) -> str | None:
    """Parse MS-SHLLINK (.lnk) target executable path without spawning PowerShell or WScript."""
    try:
        data = lnk_path.read_bytes()
    except OSError:
        return None
    if len(data) < 0x4C or data[:4] != b"\x4c\x00\x00\x00":
        return None
    flags = struct.unpack_from("<I", data, 0x14)[0]
    offset = 0x4C
    if flags & 0x01:
        if offset + 2 > len(data):
            return None
        id_len = struct.unpack_from("<H", data, offset)[0]
        offset += 2 + id_len
    if flags & 0x02:
        if offset + 0x1C <= len(data):
            _info_size, hdr_size, li_flags = struct.unpack_from("<III", data, offset)
            local_base_off = struct.unpack_from("<I", data, offset + 0x10)[0]
            common_suffix_off = struct.unpack_from("<I", data, offset + 0x18)[0]
            if (li_flags & 0x01) and local_base_off:
                p0 = offset + local_base_off
                end0 = data.find(b"\x00", p0)
                base_str = data[p0:end0].decode("mbcs", errors="ignore") if end0 != -1 else ""
                suf_str = ""
                if common_suffix_off:
                    p1 = offset + common_suffix_off
                    end1 = data.find(b"\x00", p1)
                    suf_str = data[p1:end1].decode("mbcs", errors="ignore") if end1 != -1 else ""
                full = (base_str + suf_str).strip()
                if full and Path(full).exists():
                    return full
                if hdr_size >= 0x24 and offset + 0x24 <= len(data):
                    u_base = struct.unpack_from("<I", data, offset + 0x1C)[0]
                    if u_base:
                        p0 = offset + u_base
                        end0 = p0
                        while end0 + 1 < len(data) and data[end0 : end0 + 2] != b"\x00\x00":
                            end0 += 2
                        b_u = data[p0:end0].decode("utf-16le", errors="ignore").strip()
                        if b_u and Path(b_u).exists():
                            return b_u
    return None


def _is_forbidden_exe(path_or_name: str) -> bool:
    cleaned = str(path_or_name or "").strip().strip('"').lower()
    if not cleaned:
        return True
    name = Path(cleaned).name.lower()
    stem = Path(cleaned).stem.lower()
    return name in FORBIDDEN_EXECUTABLES or stem in FORBIDDEN_EXECUTABLES


def build_installed_apps_index(force_refresh: bool = False) -> list[dict[str, str]]:
    """Scan Start Menu shortcuts, Registry App Paths, and Program install dirs into a unified index."""
    global _APP_INDEX_CACHE
    now = time.monotonic()
    with _APP_INDEX_LOCK:
        if not force_refresh and _APP_INDEX_CACHE and (now - _APP_INDEX_CACHE[0]) < _APP_INDEX_TTL_SEC:
            return list(_APP_INDEX_CACHE[1])

    entries: list[dict[str, str]] = []
    seen_keys: set[tuple[str, str]] = set()

    def _add(name: str, target: str, source: str, kind: str = "exe") -> None:
        clean_name = re.sub(r"\s+", " ", str(name or "").strip())
        clean_target = str(target or "").strip().strip('"')
        if not clean_name or not clean_target:
            return
        low_n = clean_name.lower()
        if "uninstall" in low_n or low_n.startswith("unins"):
            return
        if kind == "exe":
            if _is_forbidden_exe(clean_target) or not clean_target.lower().endswith(".exe"):
                return
            if not Path(clean_target).is_file():
                return
        key = (low_n, clean_target.lower())
        if key not in seen_keys:
            seen_keys.add(key)
            entries.append(
                {
                    "name": clean_name,
                    "name_lower": low_n,
                    "target": clean_target,
                    "exe_name": Path(clean_target).name.lower() if kind == "exe" else clean_target.lower(),
                    "stem": Path(clean_target).stem.lower() if kind == "exe" else low_n,
                    "source": source,
                    "kind": kind,
                }
            )

    # 1. Start Menu shortcuts (.lnk)
    start_dirs = [
        Path(os.environ.get("APPDATA", "")) / "Microsoft" / "Windows" / "Start Menu" / "Programs",
        Path(os.environ.get("ProgramData", "C:\\ProgramData")) / "Microsoft" / "Windows" / "Start Menu" / "Programs",
    ]
    for root in start_dirs:
        if not root.exists():
            continue
        for lnk in root.rglob("*.lnk"):
            tgt = parse_lnk_target(lnk)
            if tgt and tgt.lower().endswith(".exe"):
                _add(lnk.stem, tgt, "start_menu", kind="exe")

    # 2. Registry App Paths (HKCU + HKLM)
    subkey_base = r"SOFTWARE\Microsoft\Windows\CurrentVersion\App Paths"
    for hive in ((winreg.HKEY_CURRENT_USER, winreg.HKEY_LOCAL_MACHINE) if winreg else ()):
        try:
            with winreg.OpenKey(hive, subkey_base) as parent:
                idx = 0
                while True:
                    try:
                        subname = winreg.EnumKey(parent, idx)
                        idx += 1
                    except OSError:
                        break
                    try:
                        with winreg.OpenKey(parent, subname) as subk:
                            val, _ = winreg.QueryValueEx(subk, "")
                            if val:
                                p_str = str(val).strip().strip('"')
                                stem = Path(subname).stem
                                _add(stem, p_str, "registry", kind="exe")
                    except OSError:
                        continue
        except OSError:
            continue

    # 3. Common install folders + System32 standard apps
    common_roots = [
        Path(os.environ.get("LOCALAPPDATA", "")) / "Programs",
        Path(os.environ.get("LOCALAPPDATA", "")),
        Path(os.environ.get("ProgramFiles", "C:\\Program Files")),
        Path(os.environ.get("ProgramFiles(x86)", "C:\\Program Files (x86)")),
    ]
    known_rel_exes = [
        ("Brave", Path("BraveSoftware/Brave-Browser/Application/brave.exe")),
        ("Google Chrome", Path("Google/Chrome/Application/chrome.exe")),
        ("Microsoft Edge", Path("Microsoft/Edge/Application/msedge.exe")),
        ("Firefox", Path("Mozilla Firefox/firefox.exe")),
        ("Visual Studio Code", Path("Microsoft VS Code/Code.exe")),
        ("Word", Path("Microsoft Office/root/Office16/WINWORD.EXE")),
        ("Excel", Path("Microsoft Office/root/Office16/EXCEL.EXE")),
        ("PowerPoint", Path("Microsoft Office/root/Office16/POWERPNT.EXE")),
        ("Spotify", Path("Spotify/Spotify.exe")),
        ("VLC media player", Path("VideoLAN/VLC/vlc.exe")),
    ]
    for friendly, rel in known_rel_exes:
        for base in common_roots:
            if not base.exists():
                continue
            cand = base / rel
            if cand.is_file():
                _add(friendly, str(cand), "install_dir", kind="exe")

    # 4. System utilities + config shortcuts
    sys_dir = Path(os.environ.get("WINDIR", "C:\\Windows")) / "System32"
    for label, exe_name in (("Notepad", "notepad.exe"), ("Calculator", "calc.exe"), ("Paint", "mspaint.exe"), ("Task Manager", "taskmgr.exe")):
        cand = sys_dir / exe_name
        if cand.is_file():
            _add(label, str(cand), "system32", kind="exe")
    win_explorer = Path(os.environ.get("WINDIR", "C:\\Windows")) / "explorer.exe"
    if win_explorer.is_file():
        _add("File Explorer", str(win_explorer), "windows", kind="exe")

    cfg = load_config()
    for alias, tgt in (cfg.get("app_shortcuts") or {}).items():
        tgt_s = str(tgt or "").strip()
        if re.match(r"^[a-zA-Z][a-zA-Z0-9+.-]*:$", tgt_s):
            _add(alias, tgt_s, "protocol", kind="protocol")
        elif tgt_s:
            _add(alias, tgt_s, "config", kind="exe")

    with _APP_INDEX_LOCK:
        _APP_INDEX_CACHE = (now, entries)
    return list(entries)


def _expand_app_query_terms(query: str) -> list[str]:
    q = query.strip().lower()
    terms = [q]
    for canonical, syns in APP_ALIASES.items():
        if q == canonical or q in syns:
            for s in syns:
                if s not in terms:
                    terms.append(s)
            if canonical not in terms:
                terms.append(canonical)
    return terms


def resolve_app_target(query: str, include_protocols: bool = True) -> tuple[dict[str, str] | None, list[str]]:
    """Resolve app name using discovered installed-apps index, returning (match, suggestions)."""
    raw = str(query or "").strip()
    if not raw or _is_forbidden_exe(raw):
        return None, []
    apps = build_installed_apps_index()
    if not include_protocols:
        apps = [a for a in apps if a["kind"] == "exe"]

    terms = _expand_app_query_terms(raw)

    # 1. Exact match on name_lower, exe_name, or stem
    for term in terms:
        for app in apps:
            if term in (app["name_lower"], app["exe_name"], app["stem"]):
                return app, []

    # 2. Word-boundary / substring match preferring clean Start Menu / install entries
    candidates: list[tuple[int, dict[str, str]]] = []
    for app in apps:
        if any(bad in app["name_lower"] for bad in ("proxy", "bug report", "language preferences", "reset preferences")):
            base_penalty = 10
        else:
            base_penalty = 0
        for t_idx, term in enumerate(terms):
            if app["name_lower"].startswith(term):
                candidates.append((base_penalty + t_idx, app))
                break
            if re.search(rf"\b{re.escape(term)}\b", app["name_lower"]):
                candidates.append((2 + base_penalty + t_idx, app))
                break
            if len(term) >= 4 and term in app["name_lower"]:
                candidates.append((5 + base_penalty + t_idx, app))
                break
    if candidates:
        candidates.sort(key=lambda pair: (pair[0], len(pair[1]["name"])))
        return candidates[0][1], []

    # 3. Fuzzy closest installed suggestions
    names_pool = list(dict.fromkeys(a["name"] for a in apps))
    close = get_close_matches(raw, names_pool, n=4, cutoff=0.45)
    # If user asked for an un-installed browser (e.g. Firefox), suggest installed browsers!
    if raw.lower() in ("firefox", "opera", "safari", "vivaldi", "arc"):
        installed_browsers = [a["name"] for a in list_installed_browsers()]
        for b in installed_browsers:
            if b not in close:
                close.append(b)
    return None, close[:4]


def list_installed_browsers() -> list[dict[str, str]]:
    apps = build_installed_apps_index()
    browsers: list[dict[str, str]] = []
    seen: set[str] = set()
    browser_exes = {"brave.exe", "chrome.exe", "msedge.exe", "firefox.exe", "opera.exe"}
    for app in apps:
        if app["kind"] == "exe" and app["exe_name"] in browser_exes and app["exe_name"] not in seen:
            seen.add(app["exe_name"])
            browsers.append(app)
    return browsers


def list_open_windows_native(filter_query: str = "") -> list[dict[str, Any]]:
    """Enumerate visible non-cloaked top-level desktop windows with process metadata."""
    user32 = ctypes.windll.user32
    try:
        dwmapi = ctypes.windll.dwmapi
    except Exception:
        dwmapi = None

    pid_names: dict[int, str] = {}
    for proc in psutil.process_iter(["pid", "name"]):
        try:
            pid_names[int(proc.info["pid"])] = str(proc.info.get("name") or "")
        except (psutil.NoSuchProcess, psutil.AccessDenied):
            continue

    fg_hwnd = int(user32.GetForegroundWindow() or 0)
    results: list[dict[str, Any]] = []
    EnumWindowsProc = ctypes.WINFUNCTYPE(ctypes.c_bool, wintypes.HWND, wintypes.LPARAM)

    def _callback(hwnd: int, _lparam: int) -> bool:
        if not user32.IsWindowVisible(hwnd):
            return True
        if dwmapi is not None:
            cloaked = ctypes.c_int(0)
            hr = dwmapi.DwmGetWindowAttribute(hwnd, DWMWA_CLOAKED, ctypes.byref(cloaked), ctypes.sizeof(cloaked))
            if hr == 0 and cloaked.value != 0:
                return True
        length = int(user32.GetWindowTextLengthW(hwnd))
        if length <= 0:
            return True
        buf = ctypes.create_unicode_buffer(length + 1)
        user32.GetWindowTextW(hwnd, buf, length + 1)
        title = buf.value.strip()
        if not title or title in ("Program Manager", "Windows Input Experience"):
            return True

        pid_val = wintypes.DWORD(0)
        user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid_val))
        pid = int(pid_val.value)
        proc_name = pid_names.get(pid, "")
        if proc_name.lower() in ("textinputhost.exe", "shellexperiencehost.exe", "searchhost.exe", "lockapp.exe"):
            return True

        results.append(
            {
                "hwnd": int(hwnd),
                "title": title,
                "pid": pid,
                "process_name": proc_name,
                "is_minimized": bool(user32.IsIconic(hwnd)),
                "is_foreground": int(hwnd) == fg_hwnd,
            }
        )
        return True

    user32.EnumWindows(EnumWindowsProc(_callback), 0)
    q = str(filter_query or "").strip().lower()
    if q:
        terms = _expand_app_query_terms(q)
        results = [
            w
            for w in results
            if any(
                t in w["title"].lower()
                or t in w["process_name"].lower()
                for t in terms
            )
        ]
    return results


def find_matching_windows(target: str) -> list[dict[str, Any]]:
    """Match visible windows by HWND integer, app/process alias, or title substring."""
    raw = str(target or "").strip()
    if not raw:
        return []
    wins = list_open_windows_native()
    if raw.isdigit():
        hwnd_num = int(raw)
        return [w for w in wins if w["hwnd"] == hwnd_num]

    terms = _expand_app_query_terms(raw)
    matched: list[dict[str, Any]] = []
    for w in wins:
        proc_l = w["process_name"].lower()
        proc_stem = Path(proc_l).stem.lower() if proc_l else ""
        title_l = w["title"].lower()
        if any(t == proc_l or t == proc_stem or t in title_l or (len(t) >= 3 and t in proc_l) for t in terms):
            matched.append(w)
    return matched


def window_looks_unsaved(win: dict[str, Any]) -> bool:
    """Detect common unsaved-document / editor indicators before closing."""
    title = str(win.get("title") or "").strip()
    proc = str(win.get("process_name") or "").lower()
    if title.startswith(("*", "•", "●")):
        return True
    if proc in EDITOR_PROCESSES:
        t_low = title.lower()
        if "untitled" in t_low or "document" in t_low or "*" in title or "unsaved" in t_low:
            return True
    return False


def focus_window_native(target: str | int) -> dict[str, Any]:
    """Restore (if minimized) and focus a matching desktop window, verifying foreground state."""
    wins = find_matching_windows(str(target))
    if not wins:
        return {"ok": False, "verified": False, "message": f"No open window found matching '{target}'."}

    win = wins[0]
    hwnd = int(win["hwnd"])
    user32 = ctypes.windll.user32
    kernel32 = ctypes.windll.kernel32

    try:
        if user32.IsIconic(hwnd):
            user32.ShowWindow(hwnd, SW_RESTORE)
        fg = int(user32.GetForegroundWindow() or 0)
        cur_tid = kernel32.GetCurrentThreadId()
        fg_tid = user32.GetWindowThreadProcessId(fg, None) if fg else 0
        attached = False
        if fg_tid and fg_tid != cur_tid:
            attached = bool(user32.AttachThreadInput(cur_tid, fg_tid, True))
        try:
            user32.BringWindowToTop(hwnd)
            user32.SetForegroundWindow(hwnd)
        finally:
            if attached:
                user32.AttachThreadInput(cur_tid, fg_tid, False)
        time.sleep(0.18)
        fg_after = int(user32.GetForegroundWindow() or 0)
        verified = fg_after == hwnd or not bool(user32.IsIconic(hwnd))
        return {
            "ok": True,
            "verified": verified,
            "message": f"Focused window '{win['title']}' ({win['process_name']}).",
            "data": {**win, "foreground_now": fg_after == hwnd},
        }
    except Exception as exc:
        return {"ok": False, "verified": False, "message": f"Failed to focus window '{win['title']}': {exc}"}


def close_window_native(target: str | int, confirm_unsaved_approved: bool = False) -> dict[str, Any]:
    """Send graceful WM_CLOSE to a matching window and verify dismissal."""
    wins = find_matching_windows(str(target))
    if not wins:
        return {"ok": False, "verified": False, "message": f"No open window found matching '{target}'."}

    win = wins[0]
    if window_looks_unsaved(win) and not confirm_unsaved_approved:
        return {
            "ok": False,
            "verified": True,
            "needs_confirmation": True,
            "confirm_reason": f"Window '{win['title']}' ({win['process_name']}) may have unsaved changes.",
            "message": f"Confirmation needed before closing '{win['title']}' because it may have unsaved changes.",
            "data": win,
        }

    hwnd = int(win["hwnd"])
    user32 = ctypes.windll.user32
    user32.PostMessageW(hwnd, WM_CLOSE, 0, 0)

    deadline = time.monotonic() + 2.0
    closed = False
    while time.monotonic() < deadline:
        if not user32.IsWindow(hwnd) or not user32.IsWindowVisible(hwnd):
            closed = True
            break
        time.sleep(0.12)

    return {
        "ok": closed,
        "verified": closed,
        "message": (
            f"Closed window '{win['title']}' ({win['process_name']})."
            if closed
            else f"Sent close request to '{win['title']}', but window stayed open (it may be showing a save prompt)."
        ),
        "data": win,
    }


def close_tab_native(
    target: str = "",
    last_tab_info: dict[str, Any] | None = None,
    send_ctrl_w_fn: Callable[[], bool] | None = None,
) -> dict[str, Any]:
    """Focus a browser window (last opened tab's browser/HWND if known) and send Ctrl+W cleanly."""
    browser_exes = {"brave.exe", "chrome.exe", "msedge.exe", "firefox.exe", "opera.exe"}
    wins = list_open_windows_native()

    target_win: dict[str, Any] | None = None
    if target:
        hits = find_matching_windows(target)
        browser_hits = [h for h in hits if h["process_name"].lower() in browser_exes]
        target_win = (browser_hits or hits)[0] if (browser_hits or hits) else None
    elif last_tab_info:
        if last_tab_info.get("hwnd"):
            hwnd_num = int(last_tab_info["hwnd"])
            target_win = next((w for w in wins if w["hwnd"] == hwnd_num), None)
        if not target_win and last_tab_info.get("browser"):
            hits = find_matching_windows(str(last_tab_info["browser"]))
            browser_hits = [h for h in hits if h["process_name"].lower() in browser_exes]
            if browser_hits:
                target_win = browser_hits[0]

    if not target_win:
        fg = [w for w in wins if w["is_foreground"] and w["process_name"].lower() in browser_exes]
        any_b = [w for w in wins if w["process_name"].lower() in browser_exes]
        target_win = (fg or any_b)[0] if (fg or any_b) else None

    if not target_win:
        return {"ok": False, "verified": False, "message": "No open browser window found to close a tab."}

    title_before = target_win["title"]
    hwnd = int(target_win["hwnd"])
    focus_res = focus_window_native(str(hwnd))
    if not focus_res.get("ok"):
        return focus_res

    time.sleep(0.15)
    sent = send_ctrl_w_fn() if send_ctrl_w_fn else False
    if not sent:
        return {"ok": False, "verified": False, "message": "Failed to send Ctrl+W to close browser tab."}

    time.sleep(0.4)
    user32 = ctypes.windll.user32
    still_exists = bool(user32.IsWindow(hwnd))
    if not still_exists:
        return {
            "ok": True,
            "verified": True,
            "message": f"Closed the last tab and browser window ('{title_before}').",
            "data": {"hwnd": hwnd, "process_name": target_win["process_name"], "window_closed": True},
        }

    after_wins = list_open_windows_native()
    after_win = next((w for w in after_wins if w["hwnd"] == hwnd), None)
    title_after = after_win["title"] if after_win else ""
    verified_change = (title_after != title_before) or (after_win is None)
    return {
        "ok": True,
        "verified": verified_change,
        "message": (
            f"Closed tab '{title_before}' in {target_win['process_name']} (now showing '{title_after}')."
            if verified_change
            else f"Sent Ctrl+W to {target_win['process_name']} ('{title_before}')."
        ),
        "data": {
            "hwnd": hwnd,
            "process_name": target_win["process_name"],
            "title_before": title_before,
            "title_after": title_after,
            "window_closed": False,
        },
    }


def _resolve_target_process_names(raw_name: str) -> set[str]:
    low = raw_name.strip().lower()
    candidates: set[str] = set()
    for b_alias, b_procs in BROWSER_PROCESS_MAP.items():
        if low == b_alias or low in b_alias:
            candidates.update(b_procs)
    for _canon, syns in APP_ALIASES.items():
        if low in syns:
            for s in syns:
                if s.endswith(".exe"):
                    candidates.add(s)
    app_hit, _ = resolve_app_target(raw_name, include_protocols=False)
    if app_hit and app_hit.get("exe_name"):
        candidates.add(app_hit["exe_name"].lower())
    cfg = load_config()
    sc = {k.lower(): v for k, v in (cfg.get("app_shortcuts") or {}).items()}
    if low in sc and sc[low].lower().endswith(".exe"):
        candidates.add(Path(sc[low]).name.lower())
    if low.endswith(".exe"):
        candidates.add(Path(low).name.lower())
    else:
        candidates.add(f"{low}.exe")
    candidates -= CRITICAL_PROCESSES
    return candidates


def close_apps_gracefully(
    targets: list[str],
    force: bool = False,
    confirm_unsaved_approved: bool = False,
) -> dict[str, Any]:
    """
    Close one or more apps gracefully via WM_CLOSE first; terminate only when force=True (after user confirmation).
    Also flags potentially unsaved editor windows unless confirm_unsaved_approved=True.
    """
    cleaned_targets = [str(t).strip() for t in targets if str(t).strip()]
    if not cleaned_targets:
        return {"ok": False, "verified": False, "message": "No application name specified."}

    my_pid = os.getpid()
    summary_items: list[str] = []
    closed_any = False
    still_alive_names: list[str] = []

    for raw_name in cleaned_targets:
        if _is_forbidden_exe(raw_name) or raw_name.lower() in CRITICAL_PROCESSES:
            return {"ok": False, "verified": False, "message": f"Refused to close protected system process '{raw_name}'."}

        procs_to_close_names = _resolve_target_process_names(raw_name)
        matching_wins = find_matching_windows(raw_name)
        for win in matching_wins:
            if window_looks_unsaved(win) and not confirm_unsaved_approved:
                return {
                    "ok": False,
                    "verified": True,
                    "needs_confirmation": True,
                    "confirm_reason": f"'{win['title']}' ({win['process_name']}) may have unsaved work.",
                    "message": f"Confirmation needed before closing '{win['title']}' because it may have unsaved edits.",
                    "data": win,
                }

        matched_procs: list[psutil.Process] = []
        for proc in psutil.process_iter(["pid", "name"]):
            try:
                if proc.pid == my_pid:
                    continue
                pname = (proc.info.get("name") or "").lower()
                if pname in CRITICAL_PROCESSES or "python" in pname:
                    continue
                if pname in procs_to_close_names or any(Path(pname).stem == Path(c).stem for c in procs_to_close_names):
                    matched_procs.append(proc)
            except (psutil.NoSuchProcess, psutil.AccessDenied):
                continue

        if not matched_procs and not matching_wins:
            summary_items.append(f"{raw_name} was not running")
            continue

        # 1. Always try graceful WM_CLOSE on all visible windows of this app first
        user32 = ctypes.windll.user32
        for w in matching_wins:
            user32.PostMessageW(int(w["hwnd"]), WM_CLOSE, 0, 0)

        _, alive = psutil.wait_procs(matched_procs, timeout=2.0)

        if alive and force:
            for p in alive:
                try:
                    p.terminate()
                except (psutil.NoSuchProcess, psutil.AccessDenied):
                    pass
            _, alive = psutil.wait_procs(alive, timeout=1.5)

        if not alive:
            closed_any = True
            summary_items.append(f"closed {raw_name} gracefully")
        else:
            still_alive_names.append(raw_name)
            summary_items.append(f"sent close request to {raw_name} ({len(alive)} process(es) still running)")

    all_done = len(still_alive_names) == 0 and closed_any
    return {
        "ok": closed_any or all_done,
        "verified": all_done,
        "needs_force_confirmation": bool(still_alive_names and not force),
        "still_running": still_alive_names,
        "message": "; ".join(summary_items) + "." if summary_items else "Nothing closed.",
        "data": {"targets": cleaned_targets, "still_running": still_alive_names, "process_name": ", ".join(cleaned_targets)},
    }


# ---- V3.1 browser tab switching: CDP -> UI Automation -> Ctrl+Tab cycling ----
BROWSER_EXES = {"brave.exe", "chrome.exe", "msedge.exe", "firefox.exe", "opera.exe"}


def _title_matches_tab(window_title: str, match: str, url: str = "") -> bool:
    from core.context import derive_tab_title, tab_matches
    # Match against the visible title only: including the target URL in the
    # haystack would make every window "match" (V3.1 test caught this).
    if tab_matches({"title": window_title, "url": "", "browser": ""}, match):
        return True
    site = derive_tab_title(url) if url else ""
    return bool(site and site.lower() in str(window_title or "").lower()
                and (not match or site.lower() in match.lower() or match.lower() in site.lower()))


def _cdp_activate_tab(match: str, url: str = "", ports=(9222, 9223, 9229)) -> dict[str, Any] | None:
    """If a Chromium browser was launched with remote debugging, activate via CDP."""
    import json as _json
    for port in ports:
        try:
            with urllib.request.urlopen(f"http://127.0.0.1:{port}/json/list", timeout=0.6) as r:
                pages = _json.loads(r.read().decode("utf-8", "ignore"))
        except Exception:
            continue
        for page in pages if isinstance(pages, list) else []:
            if page.get("type") != "page":
                continue
            if _title_matches_tab(str(page.get("title", "")), match, str(page.get("url", ""))) or \
                    (url and str(page.get("url", "")).rstrip("/") == url.rstrip("/")):
                try:
                    urllib.request.urlopen(f"http://127.0.0.1:{port}/json/activate/{page.get('id')}", timeout=0.6).read()
                    return {"ok": True, "verified": True, "method": "cdp",
                            "message": f"Switched to tab '{page.get('title')}' via CDP.",
                            "data": {"title_after": page.get("title", ""), "url": page.get("url", "")}}
                except Exception:
                    return None
    return None


def _uia_select_tab(hwnd: int, match: str, url: str = "") -> bool:
    """Windows UI Automation: enumerate TabItem controls and select the match."""
    if not IS_WINDOWS:
        return False
    try:
        import comtypes.client  # optional; not a hard dependency
        uia = comtypes.client.CreateObject("UIAutomationClient.CUIAutomation")
        root = uia.ElementFromHandle(hwnd)
        cond = uia.CreatePropertyCondition(30003, 50019)  # ControlType == TabItem
        items = root.FindAll(4, cond)  # TreeScope_Descendants
        for i in range(items.Length):
            el = items.GetElement(i)
            name = str(el.CurrentName or "")
            if _title_matches_tab(name, match, url):
                pattern = el.GetCurrentPattern(10010)  # SelectionItemPattern
                if pattern:
                    pattern.Select()
                    return True
    except Exception:
        return False
    return False


def switch_tab_native(match: str = "", browser: str = "", known_tabs: list[dict[str, Any]] | None = None,
                      target_tab: dict[str, Any] | None = None,
                      send_keys_fn: Callable[[str], bool] | None = None,
                      list_windows_fn: Callable[[], list[dict[str, Any]]] | None = None,
                      focus_fn: Callable[[Any], dict[str, Any]] | None = None,
                      sleep_fn: Callable[[float], None] = time.sleep) -> dict[str, Any]:
    """Switch to a browser tab by title/site, verifying the foreground title.

    Never claims a tracked tab does not exist merely because it is not foreground.
    Window/key layers are injectable so the logic is testable off Windows.
    """
    known = list(known_tabs or [])
    tab = target_tab or {}
    match = str(match or tab.get("title") or "").strip()
    url = str(tab.get("url") or "")
    browser = str(browser or tab.get("browser") or "").strip()
    known_labels = [f"{t.get('title')} ({t.get('browser')})" for t in known]

    cdp = _cdp_activate_tab(match, url) if IS_WINDOWS else None
    if cdp:
        cdp["data"]["tab"] = tab
        return cdp

    list_fn = list_windows_fn or (lambda: list_open_windows_native())
    focus = focus_fn or focus_window_native
    try:
        wins = list_fn()
    except Exception as exc:
        return {"ok": False, "verified": False,
                "message": f"Could not inspect browser windows: {exc}. Tabs JET knows: {', '.join(known_labels) or 'none'}.",
                "data": {"known_tabs": known}}
    browser_wins = [w for w in wins if str(w.get("process_name", "")).lower() in BROWSER_EXES]
    if browser:
        named = [w for w in browser_wins if browser.lower() in str(w.get("process_name", "")).lower()
                 or browser.lower() in str(w.get("title", "")).lower()]
        browser_wins = named or browser_wins
    if tab.get("hwnd"):
        browser_wins.sort(key=lambda w: 0 if w.get("hwnd") == tab.get("hwnd") else 1)
    if not browser_wins:
        return {"ok": False, "verified": False,
                "message": ("No open browser window found. Tabs JET opened earlier: "
                            + (", ".join(known_labels) if known_labels else "none") + "."),
                "data": {"known_tabs": known}}

    win = browser_wins[0]
    title_before = str(win.get("title", ""))
    if _title_matches_tab(title_before, match, url):
        focus(str(win.get("hwnd")))
        return {"ok": True, "verified": True, "method": "already_active",
                "message": f"The {match or title_before} tab is already active ('{title_before}').",
                "data": {"tab": tab, "title_before": title_before, "title_after": title_before,
                         "hwnd": win.get("hwnd"), "process_name": win.get("process_name")}}

    focus_res = focus(str(win.get("hwnd")))
    if not focus_res.get("ok"):
        return focus_res
    sleep_fn(0.15)

    if _uia_select_tab(int(win.get("hwnd") or 0), match, url):
        sleep_fn(0.3)
        after = next((w for w in list_fn() if w.get("hwnd") == win.get("hwnd")), {})
        title_after = str(after.get("title", ""))
        if _title_matches_tab(title_after, match, url):
            return {"ok": True, "verified": True, "method": "uia",
                    "message": f"Switched to the {match} tab ('{title_after}').",
                    "data": {"tab": tab, "title_before": title_before, "title_after": title_after,
                             "hwnd": win.get("hwnd"), "process_name": win.get("process_name")}}

    # Ctrl+Tab cycling with foreground-title verification.
    if send_keys_fn is None:
        return {"ok": False, "verified": False,
                "message": f"Tab '{match}' is tracked but no key-sending layer is available. Known tabs: {', '.join(known_labels)}.",
                "data": {"known_tabs": known, "tab": tab}}
    max_cycles = max(len(known) + 2, 8)
    seen: list[str] = [title_before]
    for _ in range(max_cycles):
        if not send_keys_fn("ctrl+tab"):
            break
        sleep_fn(0.25)
        after = next((w for w in list_fn() if w.get("hwnd") == win.get("hwnd")), None)
        title_after = str((after or {}).get("title", ""))
        if title_after and title_after not in seen:
            seen.append(title_after)
        if _title_matches_tab(title_after, match, url):
            return {"ok": True, "verified": True, "method": "ctrl_tab",
                    "message": f"Switched to the {match} tab ('{title_after}').",
                    "data": {"tab": tab, "title_before": title_before, "title_after": title_after,
                             "hwnd": win.get("hwnd"), "process_name": win.get("process_name"), "seen_titles": seen}}
        if title_after == title_before and len(seen) > 1:
            break  # full cycle
    return {"ok": False, "verified": False, "method": "ctrl_tab",
            "message": (f"I could not bring the {match} tab forward by cycling (saw: {'; '.join(seen)}). "
                        f"Tabs JET knows are open: {', '.join(known_labels) or 'none'}."),
            "data": {"known_tabs": known, "tab": tab, "seen_titles": seen,
                     "hwnd": win.get("hwnd"), "process_name": win.get("process_name")}}


# ---- Brick 7: deeper UI Automation helpers (find / invoke / set value) ----
# Optional backends only: pywinauto (preferred) or comtypes UIA. These helpers
# are deliberately NOT exposed as LLM tools; they are building blocks for
# verified, confirm-gated flows. Element roots are injectable for mocked tests.
_UIA_SENSITIVE_NAME_CUES = ("password", "passcode", "pin", "otp", "one-time",
                            "verification code", "cvv", "card number")


def uia_backend_status() -> dict[str, Any]:
    """Report which UIA backend is importable; honest on non-Windows."""
    import importlib.util

    if not IS_WINDOWS:
        return {"available": False, "backend": None,
                "error": "UI Automation is Windows-only; unavailable on this platform."}
    if importlib.util.find_spec("pywinauto") is not None:
        return {"available": True, "backend": "pywinauto", "error": None}
    if importlib.util.find_spec("comtypes") is not None:
        return {"available": True, "backend": "comtypes", "error": None}
    return {"available": False, "backend": None,
            "error": "No UIA backend installed (optional: pip install pywinauto)."}


def _uia_element_name(el: Any) -> str:
    for attr in ("window_text", "name", "CurrentName"):
        try:
            value = getattr(el, attr, None)
            text = value() if callable(value) else value
            if text:
                return str(text).strip()
        except Exception:
            continue
    info = getattr(el, "element_info", None)
    return str(getattr(info, "name", "") or "").strip()


def _uia_element_type(el: Any) -> str:
    for attr in ("control_type", "CurrentControlType"):
        try:
            value = getattr(el, attr, None)
            text = value() if callable(value) else value
            if text:
                return str(text)
        except Exception:
            continue
    info = getattr(el, "element_info", None)
    return str(getattr(info, "control_type", "") or "")


def _uia_children(el: Any) -> list[Any]:
    for attr in ("children", "descendants"):
        fn = getattr(el, attr, None)
        if callable(fn):
            try:
                kids = list(fn())
            except Exception:
                continue
            if attr == "descendants":
                return kids
            return kids
    return []


def _uia_walk(root: Any, max_nodes: int = 2000) -> list[Any]:
    """Breadth-first walk with a hard node cap (8 GB / slow-app guard)."""
    seen: list[Any] = []
    queue = [root]
    while queue and len(seen) < max_nodes:
        node = queue.pop(0)
        seen.append(node)
        # descendants() already flattens; only expand via children() to avoid dupes.
        children_fn = getattr(node, "children", None)
        if callable(children_fn):
            try:
                queue.extend(list(children_fn()))
            except Exception:
                pass
        elif node is root:
            queue.extend(_uia_children(node))
    return seen


def _uia_describe(el: Any) -> dict[str, Any]:
    rect = None
    try:
        r = el.rectangle() if callable(getattr(el, "rectangle", None)) else getattr(el, "CurrentBoundingRectangle", None)
        if r is not None:
            rect = {"left": int(getattr(r, "left", 0)), "top": int(getattr(r, "top", 0)),
                    "right": int(getattr(r, "right", 0)), "bottom": int(getattr(r, "bottom", 0))}
    except Exception:
        rect = None
    return {"name": _uia_element_name(el), "control_type": _uia_element_type(el), "rect": rect}


def _uia_root(window_title: str = "") -> Any:
    """Real UIA root via pywinauto; raises RuntimeError when unavailable."""
    status = uia_backend_status()
    if not status["available"]:
        raise RuntimeError(status["error"])
    if status["backend"] == "pywinauto":
        from pywinauto import Desktop  # optional dependency, Windows only

        desktop = Desktop(backend="uia")
        if window_title:
            return desktop.window(title_re=f".*{re.escape(window_title)}.*")
        return desktop
    raise RuntimeError("comtypes UIA root search is not wired for element helpers; "
                       "install pywinauto for find/invoke/set-value (tab selection still works).")


def find_uia_element(name: str, *, window_title: str = "", control_type: str = "",
                     root: Any = None, exact: bool = False) -> dict[str, Any]:
    """Find a UI element by name (substring, case-insensitive) under a root/window."""
    query = str(name or "").strip()
    if not query:
        return {"ok": False, "verified": False, "message": "Element name is required."}
    try:
        search_root = root if root is not None else _uia_root(window_title)
    except Exception as exc:
        return {"ok": False, "verified": False, "message": str(exc),
                "data": {"uia": uia_backend_status()}}
    q = query.lower()
    matches: list[Any] = []
    for el in _uia_walk(search_root):
        el_name = _uia_element_name(el)
        if not el_name:
            continue
        if control_type and control_type.lower() not in _uia_element_type(el).lower():
            continue
        if (el_name.lower() == q) if exact else (q in el_name.lower()):
            matches.append(el)
    if not matches:
        return {"ok": False, "verified": False,
                "message": f"No UI element matching '{query}' found"
                           + (f" in window '{window_title}'." if window_title else "."),
                "data": {"matches": []}}
    # Prefer exact-name, then shortest name (closest match), like app resolution.
    matches.sort(key=lambda e: (0 if _uia_element_name(e).lower() == q else 1,
                                len(_uia_element_name(e))))
    best = matches[0]
    return {"ok": True, "verified": True,
            "message": f"Found UI element '{_uia_element_name(best)}' ({_uia_element_type(best) or 'unknown type'}).",
            "data": {"element": _uia_describe(best),
                     "matches": [_uia_describe(m) for m in matches[:10]],
                     "match_count": len(matches)},
            "_element": best}


def invoke_uia_element(name: str, *, window_title: str = "", control_type: str = "",
                       root: Any = None) -> dict[str, Any]:
    """Invoke (click/activate) a named element via its Invoke pattern when present."""
    found = find_uia_element(name, window_title=window_title, control_type=control_type, root=root)
    if not found.get("ok"):
        return found
    el = found.pop("_element", None)
    info = found["data"]["element"]
    try:
        invoke = getattr(el, "invoke", None)
        if callable(invoke):
            invoke()
            method = "invoke_pattern"
        elif callable(getattr(el, "click_input", None)):
            el.click_input()
            method = "click_input"
        elif callable(getattr(el, "GetCurrentPattern", None)):
            pattern = el.GetCurrentPattern(10000)  # UIA InvokePattern
            if not pattern:
                raise RuntimeError("element exposes no Invoke pattern")
            pattern.Invoke()
            method = "uia_invoke_pattern"
        else:
            raise RuntimeError("element exposes no invoke/click method")
    except Exception as exc:
        return {"ok": False, "verified": False,
                "message": f"Found '{info['name']}' but could not invoke it: {exc}",
                "data": {"element": info}}
    return {"ok": True, "verified": True, "method": method,
            "message": f"Invoked UI element '{info['name']}'.",
            "data": {"element": info}}


def set_uia_element_value(name: str, value: str, *, window_title: str = "",
                          control_type: str = "", root: Any = None) -> dict[str, Any]:
    """Set an edit element's value. Refuses password-like fields; never echoes value."""
    text = str(value if value is not None else "")
    if len(text) > 2000:
        return {"ok": False, "verified": False, "message": "Value too long (max 2000 characters)."}
    if any(cue in str(name or "").lower() for cue in _UIA_SENSITIVE_NAME_CUES):
        return {"ok": False, "verified": False,
                "message": "Refused: JET does not type into password/PIN/code fields."}
    found = find_uia_element(name, window_title=window_title, control_type=control_type, root=root)
    if not found.get("ok"):
        return found
    el = found.pop("_element", None)
    info = found["data"]["element"]
    if any(cue in info["name"].lower() for cue in _UIA_SENSITIVE_NAME_CUES):
        return {"ok": False, "verified": False,
                "message": "Refused: matched element looks like a password/PIN/code field.",
                "data": {"element": info}}
    try:
        if callable(getattr(el, "set_edit_text", None)):
            el.set_edit_text(text)
            method = "set_edit_text"
        elif callable(getattr(el, "set_value", None)):
            el.set_value(text)
            method = "set_value"
        elif callable(getattr(el, "GetCurrentPattern", None)):
            pattern = el.GetCurrentPattern(10002)  # UIA ValuePattern
            if not pattern:
                raise RuntimeError("element exposes no Value pattern")
            pattern.SetValue(text)
            method = "uia_value_pattern"
        else:
            raise RuntimeError("element exposes no set-value method")
    except Exception as exc:
        return {"ok": False, "verified": False,
                "message": f"Found '{info['name']}' but could not set its value: {exc}",
                "data": {"element": info}}
    return {"ok": True, "verified": True, "method": method,
            "message": f"Set value of UI element '{info['name']}' ({len(text)} characters).",
            "data": {"element": info, "value_length": len(text)}}
