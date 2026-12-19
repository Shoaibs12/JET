"""Session context tracking for multi-turn reference resolution and pending follow-up slots."""

from __future__ import annotations

from datetime import datetime
from pathlib import Path
import re
import threading
from typing import Any
from urllib.parse import urlparse

_SITE_TITLES = {"youtube": "YouTube", "wikipedia": "Wikipedia", "google": "Google", "github": "GitHub", "gmail": "Gmail", "reddit": "Reddit", "instagram": "Instagram", "twitter": "Twitter", "x": "X", "amazon": "Amazon", "chatgpt": "ChatGPT", "openai": "OpenAI", "stackoverflow": "Stack Overflow", "netflix": "Netflix", "spotify": "Spotify", "whatsapp": "WhatsApp"}


def derive_tab_title(url: str, window_title: str = "") -> str:
    """Best-known tab title: real window title, else site name from the URL host."""
    wt = str(window_title or "").strip()
    # Strip browser suffixes like " - Brave" / " - Google Chrome"
    wt = re.sub(r"\s+-\s+(Brave|Google Chrome|Microsoft\s+Edge|Mozilla Firefox|Opera)$", "", wt).strip()
    if wt and wt.lower() not in ("new tab", "untitled"):
        return wt
    host = (urlparse(str(url or "")).hostname or "").lower()
    host = re.sub(r"^(www\.|m\.|en\.)", "", host)
    stem = host.split(".")[0] if host else ""
    return _SITE_TITLES.get(stem, stem.capitalize() if stem else (wt or "Tab"))


def tab_matches(tab: dict[str, Any], match: str) -> bool:
    m = re.sub(r"\b(the|tab|page|site|please)\b", " ", str(match or "").lower()).strip()
    m = re.sub(r"\s+", " ", m)
    if not m:
        return False
    hay = f"{tab.get('title','')} {tab.get('url','')} {tab.get('browser','')}".lower()
    return m in hay or all(w in hay for w in m.split())


KNOWN_APP_KEYWORDS = (
    "brave",
    "chrome",
    "edge",
    "firefox",
    "vscode",
    "vs code",
    "visual studio code",
    "spotify",
    "notepad",
    "word",
    "winword",
    "excel",
    "powerpoint",
    "calculator",
    "paint",
    "explorer",
    "task manager",
    "vlc",
    "discord",
    "telegram",
    "whatsapp",
)


def _now_hhmmss() -> str:
    return datetime.now().strftime("%H:%M:%S")


class SessionContext:
    """In-memory, thread-safe conversation state for coreference, ordinals, and pending slots."""

    def __init__(self) -> None:
        self._lock = threading.RLock()
        self.last_search_results: list[dict[str, Any]] = []
        self.last_search_kind: str = ""  # file | web | news | window
        self.last_opened_file: dict[str, Any] | None = None
        self.last_opened_app: dict[str, Any] | None = None
        self.last_opened_apps: list[dict[str, Any]] = []
        self.last_opened_tab: dict[str, Any] | None = None
        self.opened_tabs: list[dict[str, Any]] = []  # V3.1: every tab JET opened
        self.active_tab_url: str = ""
        self.last_active_window: dict[str, Any] | None = None
        self.pending_question: dict[str, Any] | None = None
        self._just_requested_slot: bool = False
        self.last_tool_result: dict[str, Any] | None = None
        self.recent_entities: list[str] = []
        self.active_document: dict[str, Any] | None = None
        self.personality_override: str | None = None

    def clear(self) -> None:
        with self._lock:
            self.last_search_results.clear()
            self.last_search_kind = ""
            self.last_opened_file = None
            self.last_opened_app = None
            self.last_opened_apps.clear()
            self.last_opened_tab = None
            self.opened_tabs.clear()
            self.active_tab_url = ""
            self.last_active_window = None
            self.pending_question = None
            self._just_requested_slot = False
            self.last_tool_result = None
            self.recent_entities.clear()
            self.active_document = None
            self.personality_override = None

    def set_personality_override(self, mode: str | None) -> None:
        with self._lock:
            cleaned = str(mode or "").strip().lower()
            self.personality_override = cleaned if cleaned in ("jarvis", "friday", "edith") else None

    def has_pending_question(self) -> bool:
        with self._lock:
            return self.pending_question is not None

    def _add_entity(self, label: str) -> None:
        cleaned = str(label or "").strip()
        if not cleaned:
            return
        self.recent_entities = [e for e in self.recent_entities if e.lower() != cleaned.lower()]
        self.recent_entities.insert(0, cleaned)
        self.recent_entities = self.recent_entities[:16]

    def _track_app(self, app_info: dict[str, Any]) -> None:
        name = str(app_info.get("name") or app_info.get("app") or "").strip()
        if not name:
            return
        entry = {
            "name": name,
            "exe": app_info.get("exe", ""),
            "process_name": app_info.get("process_name") or (Path(str(app_info["exe"])).name if app_info.get("exe") else ""),
            "pid": app_info.get("pid"),
            "hwnd": app_info.get("hwnd"),
            "window_title": app_info.get("window_title", ""),
            "opened_at": _now_hhmmss(),
        }
        self.last_opened_app = entry
        low = name.lower()
        self.last_opened_apps = [a for a in self.last_opened_apps if a["name"].lower() != low]
        self.last_opened_apps.insert(0, entry)
        self.last_opened_apps = self.last_opened_apps[:8]
        self._add_entity(name)

    # ---- V3.1 browser tab tracking ----
    def register_tab(self, browser: str, url: str, title: str = "", hwnd: Any = None, process_name: str = "") -> dict[str, Any]:
        with self._lock:
            entry = {"browser": str(browser or "default browser"), "url": str(url or ""),
                     "title": derive_tab_title(url, title), "hwnd": hwnd,
                     "process_name": process_name, "opened_at": _now_hhmmss()}
            self.opened_tabs = [t for t in self.opened_tabs
                                if not (t["url"] == entry["url"] and t["browser"].lower() == entry["browser"].lower())]
            self.opened_tabs.append(entry)
            self.opened_tabs = self.opened_tabs[-12:]
            self.last_opened_tab = dict(entry)
            self.active_tab_url = entry["url"]
            self._add_entity(entry["title"])
            return dict(entry)

    def resolve_tab_reference(self, match: str = "", browser: str = "") -> dict[str, Any] | None:
        """Resolve 'the YouTube tab' / 'the other tab' / 'first tab' / 'last tab'."""
        with self._lock:
            tabs = [t for t in self.opened_tabs
                    if not browser or browser.lower() in str(t.get("browser", "")).lower()
                    or str(t.get("browser", "")).lower() in browser.lower()]
            if not tabs:
                return None
            m = str(match or "").strip().lower()
            if m in ("", "it", "that", "the tab", "current", "active"):
                return next((dict(t) for t in tabs if t["url"] == self.active_tab_url), dict(tabs[-1]))
            if "other" in m:
                others = [t for t in tabs if t["url"] != self.active_tab_url]
                return dict(others[-1]) if others else dict(tabs[-1])
            ordinals = {"first": 0, "second": 1, "third": 2, "fourth": 3, "fifth": 4}
            for word, idx in ordinals.items():
                if word in m and idx < len(tabs):
                    return dict(tabs[idx])
            if "last" in m or "latest" in m or "recent" in m:
                return dict(tabs[-1])
            for t in reversed(tabs):
                if tab_matches(t, m):
                    return dict(t)
            return None

    def mark_tab_active(self, url: str = "", title: str = "") -> None:
        with self._lock:
            for t in self.opened_tabs:
                if (url and t["url"] == url) or (title and tab_matches(t, title)):
                    self.active_tab_url = t["url"]
                    self.last_opened_tab = dict(t)
                    if title:
                        t["title"] = derive_tab_title(t["url"], title)
                    return

    def remove_tab(self, url: str = "", match: str = "", browser: str = "") -> dict[str, Any] | None:
        with self._lock:
            target = None
            for t in self.opened_tabs:
                if (url and t["url"] == url) or (match and tab_matches(t, match)):
                    target = t
                    break
            if target is None and browser:
                rest = [t for t in self.opened_tabs if browser.lower() not in str(t.get("browser", "")).lower()]
                removed = len(self.opened_tabs) - len(rest)
                self.opened_tabs = rest
                if self.last_opened_tab and browser.lower() in str(self.last_opened_tab.get("browser", "")).lower():
                    self.last_opened_tab = dict(rest[-1]) if rest else None
                return {"removed": removed} if removed else None
            if target is None:
                return None
            self.opened_tabs = [t for t in self.opened_tabs if t is not target]
            if self.active_tab_url == target["url"]:
                self.active_tab_url = self.opened_tabs[-1]["url"] if self.opened_tabs else ""
            self.last_opened_tab = dict(self.opened_tabs[-1]) if self.opened_tabs else None
            return dict(target)

    def record_user_mentions(self, user_text: str) -> None:
        """Capture explicit app/browser/entity mentions in user text for follow-up 'them' resolution."""
        low = user_text.lower()
        with self._lock:
            for kw in KNOWN_APP_KEYWORDS:
                if re.search(rf"\b{re.escape(kw)}\b", low):
                    canonical = "vs code" if kw in ("vscode", "visual studio code") else kw
                    self._add_entity(canonical)
                    if not any(a["name"].lower() == canonical for a in self.last_opened_apps):
                        self.last_opened_apps.append(
                            {
                                "name": canonical,
                                "exe": "",
                                "process_name": "",
                                "pid": None,
                                "hwnd": None,
                                "window_title": "",
                                "opened_at": _now_hhmmss(),
                            }
                        )
                        self.last_opened_apps = self.last_opened_apps[:8]

    def set_pending_question(
        self,
        action: str,
        missing_slot: str,
        question: str,
        partial_args: dict[str, Any] | None = None,
    ) -> None:
        with self._lock:
            self._just_requested_slot = True
            self.pending_question = {
                "action": action,
                "missing_slot": missing_slot,
                "question": question,
                "partial_args": dict(partial_args or {}),
                "asked_at": _now_hhmmss(),
            }

    def clear_pending_question(self) -> None:
        with self._lock:
            self.pending_question = None
            self._just_requested_slot = False

    def set_active_document_chunks(self, path: str, title: str, chunks: list[str], chunk_index: int = 0) -> None:
        with self._lock:
            self.active_document = {
                "path": path,
                "title": title,
                "chunks": chunks,
                "chunk_index": chunk_index,
            }

    def record_tool_execution(self, tool_name: str, args: dict[str, Any], res: dict[str, Any]) -> None:
        """Update session context synchronously after a tool call finishes."""
        ok = bool(res.get("ok"))
        data = res.get("data") if isinstance(res.get("data"), dict) else {}
        with self._lock:
            self.last_tool_result = {
                "tool": tool_name,
                "args": dict(args or {}),
                "ok": ok,
                "summary": str(res.get("message", ""))[:260],
                "timestamp": _now_hhmmss(),
            }

            if tool_name == "find_files" and ok:
                matches = data.get("matches") or []
                self.last_search_kind = "file"
                self.last_search_results = [
                    {
                        "index": idx + 1,
                        "type": "file",
                        "name": m.get("name", Path(str(m.get("path", ""))).name),
                        "path": m.get("path", ""),
                        "ext": Path(str(m.get("path", ""))).suffix.lower(),
                        "score": m.get("score"),
                        "size_bytes": m.get("size_bytes"),
                    }
                    for idx, m in enumerate(matches[:15])
                ]
                if matches:
                    self._add_entity(matches[0].get("name", ""))

            elif tool_name in ("web_search", "get_news") and ok:
                raw_items = data.get("results") if tool_name == "web_search" else data.get("headlines")
                items = raw_items or []
                self.last_search_kind = "web" if tool_name == "web_search" else "news"
                self.last_search_results = [
                    {
                        "index": idx + 1,
                        "type": self.last_search_kind,
                        "title": it.get("title", ""),
                        "url": it.get("url", ""),
                        "source": it.get("source", ""),
                    }
                    for idx, it in enumerate(items[:10])
                ]

            elif tool_name == "list_open_windows" and ok:
                wins = data.get("windows") or []
                self.last_search_kind = "window"
                self.last_search_results = [
                    {
                        "index": idx + 1,
                        "type": "window",
                        "hwnd": w.get("hwnd"),
                        "title": w.get("title", ""),
                        "process_name": w.get("process_name", ""),
                        "pid": w.get("pid"),
                    }
                    for idx, w in enumerate(wins[:15])
                ]

            elif tool_name == "open_file" and ok:
                if data.get("ambiguous") and isinstance(data.get("matches"), list):
                    matches = data["matches"]
                    self.last_search_kind = "file"
                    self.last_search_results = [
                        {
                            "index": idx + 1,
                            "type": "file",
                            "name": m.get("name", Path(str(m.get("path", ""))).name),
                            "path": m.get("path", ""),
                            "ext": Path(str(m.get("path", ""))).suffix.lower(),
                            "score": m.get("score"),
                            "size_bytes": m.get("size_bytes"),
                        }
                        for idx, m in enumerate(matches[:15])
                    ]
                else:
                    fpath = str(data.get("path") or args.get("path") or "")
                    fname = str(data.get("name") or (Path(fpath).name if fpath else ""))
                    self.last_opened_file = {"name": fname, "path": fpath, "opened_at": _now_hhmmss()}
                    self._add_entity(fname or fpath)
                    self.pending_question = None

            elif tool_name in ("create_document", "read_document", "edit_document", "create_note", "read_text_file") and ok:
                fpath = str(data.get("path") or args.get("path") or "")
                fname = Path(fpath).name if fpath else str(data.get("title") or "")
                if fpath:
                    self.last_opened_file = {"name": fname, "path": fpath, "opened_at": _now_hhmmss()}
                    self._add_entity(fname)
                if isinstance(data.get("chunks"), list):
                    self.active_document = {
                        "path": fpath,
                        "title": data.get("title") or fname,
                        "chunks": data["chunks"],
                        "chunk_index": int(data.get("chunk_index", 0)),
                    }
                if tool_name in ("create_document", "edit_document", "create_note"):
                    self.pending_question = None

            elif tool_name == "open_app" and ok:
                win = data.get("window") if isinstance(data.get("window"), dict) else {}
                merged = dict(data or {"name": args.get("name", "")})
                if win:
                    merged.setdefault("hwnd", win.get("hwnd"))
                    merged.setdefault("window_title", win.get("title", ""))
                    merged.setdefault("process_name", win.get("process_name", ""))
                self._track_app(merged)
                if merged.get("hwnd"):
                    self.last_active_window = {
                        "hwnd": merged.get("hwnd"),
                        "title": merged.get("window_title", ""),
                        "process_name": merged.get("process_name", ""),
                        "pid": merged.get("pid"),
                    }
                self.pending_question = None

            elif tool_name == "open_url" and ok:
                win = data.get("window") if isinstance(data.get("window"), dict) else {}
                browser_name = str(data.get("browser") or args.get("browser") or "default browser")
                url = str(data.get("url") or args.get("url") or "")
                hwnd = data.get("hwnd") or win.get("hwnd")
                wtitle = data.get("window_title") or win.get("title", "")
                pname = data.get("process_name") or win.get("process_name", "")
                self.register_tab(browser_name, url, title=wtitle, hwnd=hwnd, process_name=pname)
                if browser_name and browser_name != "default browser":
                    self._track_app(
                        {
                            "name": browser_name,
                            "exe": data.get("exe", ""),
                            "process_name": pname,
                            "pid": data.get("pid") or win.get("pid"),
                            "hwnd": hwnd,
                            "window_title": wtitle,
                        }
                    )
                if hwnd:
                    self.last_active_window = {
                        "hwnd": hwnd,
                        "title": wtitle,
                        "process_name": pname,
                        "pid": data.get("pid") or win.get("pid"),
                    }
                self._add_entity(url)
                self.pending_question = None

            elif tool_name == "focus_window" and ok:
                self.last_active_window = {
                    "hwnd": data.get("hwnd"),
                    "title": data.get("title", ""),
                    "process_name": data.get("process_name", ""),
                    "pid": data.get("pid"),
                }
                self._add_entity(data.get("process_name") or data.get("title") or "")

            elif tool_name == "switch_tab" and ok:
                tab = data.get("tab") if isinstance(data.get("tab"), dict) else {}
                self.mark_tab_active(url=str(tab.get("url") or data.get("url") or ""),
                                     title=str(data.get("title_after") or tab.get("title") or ""))
                self.pending_question = None

            elif tool_name == "close_tab" and ok:
                closed = data.get("closed_tab") if isinstance(data.get("closed_tab"), dict) else {}
                if closed.get("url") or closed.get("title"):
                    self.remove_tab(url=str(closed.get("url") or ""), match=str(closed.get("title") or ""))
                elif self.active_tab_url:
                    self.remove_tab(url=self.active_tab_url)
                else:
                    self.last_opened_tab = None
                self.pending_question = None

            elif tool_name in ("close_app", "close_window") and ok:
                targets_list: list[str] = []
                if isinstance(args.get("names"), list):
                    targets_list.extend(str(x).lower() for x in args["names"] if x)
                if isinstance(data.get("targets"), list):
                    targets_list.extend(str(x).lower() for x in data["targets"] if x)
                single_t = str(args.get("name") or args.get("target") or data.get("process_name") or "").lower()
                if single_t:
                    targets_list.append(single_t)
                closed_blob = " ".join(targets_list)
                if closed_blob:
                    self.last_opened_apps = [
                        a
                        for a in self.last_opened_apps
                        if a["name"].lower() not in closed_blob
                        and str(a.get("process_name", "")).lower() not in closed_blob
                    ]
                    for _b in list(targets_list):
                        self.remove_tab(browser=_b)
                    if self.last_opened_tab and str(self.last_opened_tab.get("browser", "")).lower() in closed_blob:
                        self.last_opened_tab = None
                if tool_name == "close_window" and self.last_active_window and data.get("hwnd") == self.last_active_window.get("hwnd"):
                    self.last_active_window = None
                self.pending_question = None

    def update_from_turn(self, user_text: str, reply_text: str, tools_called: list[str] | None = None) -> None:
        """Detect if JET asked a clarifying question needing a follow-up slot answer, or clear stale pending slot."""
        with self._lock:
            self.record_user_mentions(user_text)
            self.record_user_mentions(reply_text)
            called = tools_called or []
            if called and not self._just_requested_slot:
                # Tool execution completed unless it explicitly requested a missing slot
                self.pending_question = None
            self._just_requested_slot = False

            r = reply_text.strip()
            r_low = r.lower()
            if r.endswith("?"):
                action = "follow_up"
                missing_slot = "answer"
                partial: dict[str, Any] = {}
                u_low = user_text.lower()
                if any(k in r_low for k in ("title", "name it", "call the", "named", "word file", "document", "filename")):
                    if "word" in u_low or "word" in r_low or "docx" in u_low or "docx" in r_low or "document" in u_low or "document" in r_low:
                        action = "create_document"
                        missing_slot = "title"
                        partial["file_type"] = "docx"
                        partial["open_after"] = True
                    elif "note" in u_low or "note" in r_low:
                        action = "create_note"
                        missing_slot = "title"
                elif any(k in r_low for k in ("which one", "which file", "open the first", "would you like me to open")):
                    action = "open_file"
                    missing_slot = "selection"
                elif any(k in r_low for k in ("city", "location", "where")):
                    action = "get_weather"
                    missing_slot = "city"
                elif any(k in r_low for k in ("continue reading", "next section", "keep reading", "read more")):
                    action = "read_document_next"
                    missing_slot = "confirm"
                self.set_pending_question(action=action, missing_slot=missing_slot, question=r, partial_args=partial)

    def snapshot(self) -> dict[str, Any]:
        with self._lock:
            return {
                "last_search_kind": self.last_search_kind,
                "last_search_results": list(self.last_search_results),
                "last_opened_file": dict(self.last_opened_file) if self.last_opened_file else None,
                "last_opened_app": dict(self.last_opened_app) if self.last_opened_app else None,
                "last_opened_apps": [dict(a) for a in self.last_opened_apps],
                "last_opened_tab": dict(self.last_opened_tab) if self.last_opened_tab else None,
                "opened_tabs": [dict(t) for t in self.opened_tabs],
                "active_tab_url": self.active_tab_url,
                "last_active_window": dict(self.last_active_window) if self.last_active_window else None,
                "pending_question": dict(self.pending_question) if self.pending_question else None,
                "last_tool_result": dict(self.last_tool_result) if self.last_tool_result else None,
                "recent_entities": list(self.recent_entities),
                "active_document": {
                    "path": self.active_document["path"],
                    "title": self.active_document["title"],
                    "chunk_index": self.active_document["chunk_index"],
                    "total_chunks": len(self.active_document["chunks"]),
                }
                if self.active_document
                else None,
            }

    def to_prompt_block(self) -> str:
        """Render concise, high-signal session state for LLM coreference & slot completion."""
        with self._lock:
            lines: list[str] = []
            if self.pending_question:
                pq = self.pending_question
                lines.append(
                    f"ACTIVE PENDING QUESTION: JET asked \"{pq['question']}\" "
                    f"(action={pq['action']}, missing_slot={pq['missing_slot']}, partial_args={pq.get('partial_args', {})}). "
                    "If the user's message directly answers this question (even short words like a title 'Hello World' or 'yes'), "
                    "immediately execute that task using their answer — do NOT restart or refuse."
                )
            if self.last_search_results:
                lines.append(f"Last {self.last_search_kind or 'search'} results (1-based index for 'first/second/third one'):")
                for it in self.last_search_results[:8]:
                    if it.get("type") == "file":
                        lines.append(f"  {it['index']}. {it.get('name')} -> {it.get('path')}")
                    elif it.get("type") == "window":
                        lines.append(
                            f"  {it['index']}. [hwnd={it.get('hwnd')}] {it.get('title')} ({it.get('process_name')})"
                        )
                    else:
                        lines.append(f"  {it['index']}. {it.get('title')} ({it.get('source')}) -> {it.get('url')}")
            if self.last_opened_file:
                lines.append(f"Last opened/created file: {self.last_opened_file['name']} ({self.last_opened_file['path']})")
            if self.opened_tabs:
                lines.append("Browser tabs JET has opened (ALL exist even if not foreground; use switch_tab to go to one, close_tab with target to close one):")
                for i, t in enumerate(self.opened_tabs, 1):
                    active = " [active]" if t.get("url") == self.active_tab_url else ""
                    lines.append(f"  {i}. {t.get('title')} -> {t.get('url')} in {t.get('browser')}{active}")
            elif self.last_opened_tab:
                lines.append(
                    f"Last browser tab JET opened: {self.last_opened_tab.get('url')} "
                    f"in {self.last_opened_tab.get('browser')} (hwnd={self.last_opened_tab.get('hwnd')})"
                )
            if self.last_opened_app:
                lines.append(
                    f"Last opened app: {self.last_opened_app['name']} "
                    f"(process={self.last_opened_app.get('process_name')}, pid={self.last_opened_app.get('pid')})"
                )
            if self.last_opened_apps:
                app_names = ", ".join(a["name"] for a in self.last_opened_apps[:6])
                lines.append(f"Recently opened/discussed apps/browsers (for 'close all of them'): {app_names}")
            if self.last_active_window:
                lines.append(
                    f"Last focused/active window: '{self.last_active_window.get('title')}' "
                    f"({self.last_active_window.get('process_name')}, hwnd={self.last_active_window.get('hwnd')})"
                )
            if self.active_document:
                ad = self.active_document
                lines.append(
                    f"Active document reading: {ad['title']} ({ad['path']}), chunk {ad['chunk_index'] + 1}/{len(ad['chunks'])}"
                )
            if self.last_tool_result:
                lt = self.last_tool_result
                lines.append(f"Last tool result: {lt['tool']} (ok={lt['ok']}) -> {lt['summary']}")
            if self.recent_entities:
                lines.append(f"Recent entities: {', '.join(self.recent_entities[:10])}")
            return "\n".join(lines)
