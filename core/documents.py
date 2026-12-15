"""Document creation (.docx/.txt/.md), reading (.docx/.pdf/.txt/.md), recent lookup, and editing."""

from __future__ import annotations

import os
from pathlib import Path
import re
from typing import Any

from core.config import get_named_folders, is_path_allowed

DOC_EXTENSIONS = {".docx", ".pdf", ".txt", ".md"}


def _sanitize_doc_filename(title: str, ext: str) -> str:
    clean = re.sub(r'[<>:"/\\|?*\x00-\x1f]+', " ", str(title or "")).strip()
    clean = re.sub(r"\s+", " ", clean)[:80].strip(" .")
    if not clean:
        clean = "Untitled Document"
    if not clean.lower().endswith(ext.lower()):
        clean = f"{clean}{ext}"
    return clean


def _split_chunks(text: str, max_chars: int = 750) -> list[str]:
    cleaned = re.sub(r"\n{3,}", "\n\n", str(text or "")).strip()
    if not cleaned:
        return []
    if len(cleaned) <= max_chars:
        return [cleaned]

    chunks: list[str] = []
    paras = [p.strip() for p in re.split(r"\n{2,}", cleaned) if p.strip()]
    buf = ""
    for p in paras:
        if len(p) > max_chars:
            if buf:
                chunks.append(buf)
                buf = ""
            sentences = re.split(r"(?<=[.!?])\s+", p)
            for s in sentences:
                s = s.strip()
                if not s:
                    continue
                if len(buf) + len(s) + 1 <= max_chars:
                    buf = f"{buf} {s}".strip()
                else:
                    if buf:
                        chunks.append(buf)
                    while len(s) > max_chars:
                        chunks.append(s[:max_chars].strip())
                        s = s[max_chars:].strip()
                    buf = s
        elif len(buf) + len(p) + 2 <= max_chars:
            buf = f"{buf}\n\n{p}".strip() if buf else p
        else:
            if buf:
                chunks.append(buf)
            buf = p
    if buf:
        chunks.append(buf)
    return chunks


def find_recent_document(file_type: str = "") -> Path | None:
    """Find most recently modified document matching optional extension inside Documents/Downloads/Desktop."""
    named = get_named_folders()
    roots = [named["documents"], named["downloads"], named["desktop"]]
    ft = str(file_type or "").strip().lower().lstrip(".")
    if ft in ("word", "doc", "docx"):
        allowed_exts = {".docx"}
    elif ft in ("pdf",):
        allowed_exts = {".pdf"}
    elif ft in ("txt", "md", "text", "markdown"):
        allowed_exts = {f".{ft}" if ft in ("txt", "md") else ".txt", ".md"}
    else:
        allowed_exts = set(DOC_EXTENSIONS)

    candidates: list[tuple[float, Path]] = []
    skip_dirs = {"appdata", "node_modules", ".git", ".venv", "__pycache__"}
    for root in roots:
        if not root.exists():
            continue
        for dirpath, dirnames, filenames in os.walk(root):
            dirnames[:] = [d for d in dirnames if d.lower() not in skip_dirs and not d.startswith(".")]
            rel_parts = Path(dirpath).parts[len(root.parts) :]
            if len(rel_parts) > 4:
                dirnames[:] = []
                continue
            for fn in filenames:
                if fn.startswith("~$"):
                    continue
                p = Path(dirpath) / fn
                if p.suffix.lower() in allowed_exts:
                    ok, resolved, _ = is_path_allowed(p)
                    if ok and resolved and resolved.is_file():
                        try:
                            candidates.append((resolved.stat().st_mtime, resolved))
                        except OSError:
                            continue
    if not candidates:
        return None
    candidates.sort(key=lambda item: item[0], reverse=True)
    return candidates[0][1]



def resolve_document_path(raw_path: str) -> tuple[bool, Path | None, str]:
    """Resolve explicit path or document inside Documents/JET if relative."""
    cleaned = str(raw_path or "").strip()
    if not cleaned:
        return False, None, "Document path is required."
    ok, resolved, err = is_path_allowed(cleaned)
    if ok and resolved and resolved.exists():
        return True, resolved, ""

    # Try under Documents\JET\<cleaned> or with .docx
    jet_dir = get_named_folders()["documents"] / "JET"
    for candidate_name in (cleaned, f"{cleaned}.docx", f"{cleaned}.md", f"{cleaned}.txt", f"{cleaned}.pdf"):
        cand = jet_dir / candidate_name
        ok_c, res_c, _ = is_path_allowed(cand)
        if ok_c and res_c and res_c.exists():
            return True, res_c, ""

    if not ok:
        return False, None, err
    return False, resolved, f"Document not found: {cleaned}"


def create_document_file(
    title: str,
    content: str = "",
    file_type: str = "docx",
    folder: str = "",
    open_after: bool = False,
) -> dict[str, Any]:
    """Create a .docx (via python-docx), .txt, or .md file in Documents/JET or an allowed folder."""
    clean_title = str(title or "").strip()
    if not clean_title:
        return {
            "ok": False,
            "verified": False,
            "needs_slot": "title",
            "message": "What title would you like me to use for the document, sir?",
        }

    ft = str(file_type or "docx").strip().lower().lstrip(".")
    if ft in ("word", "doc"):
        ft = "docx"
    elif ft in ("text",):
        ft = "txt"
    elif ft in ("markdown",):
        ft = "md"
    if ft not in ("docx", "txt", "md"):
        return {"ok": False, "verified": False, "message": f"Unsupported document type '{file_type}'. Use docx, txt, or md."}

    named = get_named_folders()
    folder_l = str(folder or "").strip().lower()
    if not folder_l:
        target_dir = named["documents"] / "JET"
    elif folder_l in named:
        target_dir = named[folder_l]
    else:
        ok_d, res_d, err_d = is_path_allowed(folder)
        if not ok_d or not res_d:
            return {"ok": False, "verified": False, "message": err_d}
        target_dir = res_d

    target_dir.mkdir(parents=True, exist_ok=True)
    ext = f".{ft}"
    out_path = target_dir / _sanitize_doc_filename(clean_title, ext)
    allowed, resolved, err = is_path_allowed(out_path)
    if not allowed or not resolved:
        return {"ok": False, "verified": False, "message": err}

    body = str(content or "").strip()

    if ft == "docx":
        try:
            from docx import Document
        except ImportError as exc:
            return {"ok": False, "verified": False, "message": f"python-docx is not installed yet: {exc}"}

        doc = Document()
        doc.add_heading(clean_title, level=0)
        if body:
            for line in body.splitlines():
                s = line.strip()
                if not s:
                    continue
                if s.startswith("## "):
                    doc.add_heading(s[3:].strip(), level=2)
                elif s.startswith("# "):
                    doc.add_heading(s[2:].strip(), level=1)
                elif s.startswith(("- ", "* ")):
                    doc.add_paragraph(s[2:].strip(), style="List Bullet")
                else:
                    doc.add_paragraph(s)
        doc.save(str(resolved))
    elif ft == "md":
        text_out = f"# {clean_title}\n\n{body}\n" if body else f"# {clean_title}\n"
        resolved.write_text(text_out, encoding="utf-8")
    else:
        text_out = f"{clean_title}\n{'=' * len(clean_title)}\n\n{body}\n" if body else f"{clean_title}\n"
        resolved.write_text(text_out, encoding="utf-8")

    verified = resolved.exists() and resolved.stat().st_size > 0
    if not verified:
        return {"ok": False, "verified": False, "message": f"Failed to verify created document {resolved}."}

    opened = False
    if open_after:
        try:
            os.startfile(str(resolved))  # noqa: S606 - validated inside allowed roots
            opened = True
        except OSError:
            opened = False

    return {
        "ok": True,
        "verified": True,
        "message": f"Created '{resolved.name}' at {resolved}{' and opened it' if opened else ''}.",
        "data": {
            "title": clean_title,
            "path": str(resolved),
            "file_type": ft,
            "size_bytes": resolved.stat().st_size,
            "opened": opened,
        },
    }


def read_document_file(
    path: str = "",
    recent: bool = False,
    file_type: str = "",
    chunk_index: int = 0,
) -> dict[str, Any]:
    """Read .docx, .pdf, .txt, or .md inside allowed roots, supporting recent lookup and chunking."""
    raw = str(path or "").strip()
    is_recent = bool(recent) or not raw or raw.lower() in ("recent", "latest", "last", "recent word", "recent word file", "recent pdf")

    if is_recent:
        inferred_ft = file_type
        if not inferred_ft and "word" in raw.lower():
            inferred_ft = "docx"
        elif not inferred_ft and "pdf" in raw.lower():
            inferred_ft = "pdf"
        resolved = find_recent_document(inferred_ft)
        if not resolved:
            return {
                "ok": False,
                "verified": True,
                "message": f"No matching {inferred_ft or 'document'} files found in Documents, Downloads, or Desktop.",
            }
    else:
        ok, resolved, err = resolve_document_path(raw)
        if not ok or not resolved:
            return {"ok": False, "verified": False, "message": err}

    ext = resolved.suffix.lower()
    size = resolved.stat().st_size
    if size > 15 * 1024 * 1024:
        return {"ok": False, "verified": False, "message": f"Document '{resolved.name}' is too large ({size} bytes; max 15 MB)."}

    text = ""
    if ext == ".docx":
        try:
            from docx import Document
        except ImportError as exc:
            return {"ok": False, "verified": False, "message": f"python-docx is not installed yet: {exc}"}
        doc = Document(str(resolved))
        parts: list[str] = []
        for p in doc.paragraphs:
            if p.text.strip():
                parts.append(p.text.strip())
        for tbl in doc.tables:
            for row in tbl.rows:
                row_txt = " | ".join(cell.text.strip() for cell in row.cells if cell.text.strip())
                if row_txt:
                    parts.append(row_txt)
        text = "\n\n".join(parts)
    elif ext == ".pdf":
        try:
            from pypdf import PdfReader
        except ImportError as exc:
            return {"ok": False, "verified": False, "message": f"pypdf is not installed yet: {exc}"}
        reader = PdfReader(str(resolved))
        pages: list[str] = []
        for idx, page in enumerate(reader.pages[:30]):
            extracted = (page.extract_text() or "").strip()
            if extracted:
                pages.append(f"[Page {idx + 1}] {extracted}")
        text = "\n\n".join(pages)
    elif ext in (".txt", ".md", ".csv", ".log", ".json", ".py"):
        raw_bytes = resolved.read_bytes()
        try:
            text = raw_bytes.decode("utf-8")
        except UnicodeDecodeError:
            text = raw_bytes.decode("cp1252", errors="replace")
    else:
        return {"ok": False, "verified": False, "message": f"Unsupported file extension '{ext}' for reading."}

    text = text.strip()
    if not text:
        return {"ok": False, "verified": True, "message": f"Document '{resolved.name}' appears to have no readable text."}

    chunks = _split_chunks(text, max_chars=750)
    idx = max(0, min(int(chunk_index or 0), max(0, len(chunks) - 1)))
    chunk_text = chunks[idx] if chunks else text[:750]
    summary_needed = len(text) > 900

    return {
        "ok": True,
        "verified": True,
        "message": (
            f"Read '{resolved.name}' ({len(text)} chars, {len(chunks)} chunk(s), showing chunk {idx + 1}/{len(chunks)})."
        ),
        "data": {
            "title": resolved.stem,
            "name": resolved.name,
            "path": str(resolved),
            "ext": ext,
            "char_count": len(text),
            "summary_needed": summary_needed,
            "total_chunks": len(chunks),
            "chunk_index": idx,
            "chunk_text": chunk_text,
            "chunks": chunks[:16],
            "excerpt": text[:3500],
        },
    }


def edit_document_file(
    path: str,
    content: str = "",
    mode: str = "append",
    old_text: str = "",
) -> dict[str, Any]:
    """Edit/append content in a .docx, .txt, or .md document (run only after user confirmation)."""
    ok, resolved, err = resolve_document_path(path)
    if not ok or not resolved:
        return {"ok": False, "verified": False, "message": err}

    ext = resolved.suffix.lower()
    if ext not in (".docx", ".txt", ".md"):
        return {"ok": False, "verified": False, "message": f"Editing '{ext}' files is not supported; use .docx, .txt, or .md."}

    mode_l = str(mode or "append").strip().lower()
    body = str(content or "").strip()
    if not body and mode_l != "replace":
        return {"ok": False, "verified": False, "message": "Content to add or replace is required."}

    before_mtime = resolved.stat().st_mtime
    if ext == ".docx":
        try:
            from docx import Document
        except ImportError as exc:
            return {"ok": False, "verified": False, "message": f"python-docx is not installed yet: {exc}"}
        doc = Document(str(resolved))
        if mode_l == "replace" and old_text:
            replaced = 0
            for p in doc.paragraphs:
                if old_text in p.text:
                    p.text = p.text.replace(old_text, body)
                    replaced += 1
            if replaced == 0:
                return {"ok": False, "verified": False, "message": f"Text '{old_text}' was not found in '{resolved.name}'."}
        elif mode_l in ("heading", "add_heading"):
            doc.add_heading(body, level=1)
        else:
            for line in body.splitlines():
                s = line.strip()
                if not s:
                    continue
                if s.startswith("## "):
                    doc.add_heading(s[3:].strip(), level=2)
                elif s.startswith("# "):
                    doc.add_heading(s[2:].strip(), level=1)
                elif s.startswith(("- ", "* ")):
                    doc.add_paragraph(s[2:].strip(), style="List Bullet")
                else:
                    doc.add_paragraph(s)
        doc.save(str(resolved))
    else:
        existing = resolved.read_text(encoding="utf-8", errors="replace")
        if mode_l == "replace" and old_text:
            if old_text not in existing:
                return {"ok": False, "verified": False, "message": f"Text '{old_text}' not found in '{resolved.name}'."}
            updated = existing.replace(old_text, body)
        else:
            sep = "\n" if existing.endswith("\n") or not existing else "\n\n"
            updated = f"{existing}{sep}{body}\n"
        resolved.write_text(updated, encoding="utf-8")

    after_stat = resolved.stat()
    verified = after_stat.st_size > 0 and after_stat.st_mtime >= before_mtime
    return {
        "ok": verified,
        "verified": verified,
        "message": f"Updated '{resolved.name}' ({mode_l}) at {resolved}.",
        "data": {"path": str(resolved), "name": resolved.name, "mode": mode_l, "size_bytes": after_stat.st_size},
    }
