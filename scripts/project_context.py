"""Lightweight, size-bounded cross-account shared project context.

Stores per-project long-lived facts (`project.md`) and a rolling cross-account
handoff log (`handoff.md` + `handoff.json`) under `C:\\Users\\Public\\agy\\project_context`
so Windows slots (`agy1`-`agy4`), WSL slots (`agy-wsl-*`), `codex`, and `dsh`
automatically share context for the same project folder without duplicating
large conversation databases.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import threading
import time
from contextlib import contextmanager
from pathlib import Path
from typing import Any
from urllib.parse import unquote, urlparse
from uuid import uuid4

import platform_paths

_INITIAL_CONTEXT_ROOT = platform_paths.project_context_dir()
PUBLIC_CONTEXT_ROOT = _INITIAL_CONTEXT_ROOT


def _context_root(root: Path | None = None) -> Path:
    if root is not None:
        return root
    if PUBLIC_CONTEXT_ROOT != _INITIAL_CONTEXT_ROOT:
        return PUBLIC_CONTEXT_ROOT
    return platform_paths.project_context_dir()

MAX_PROJECT_MD_BYTES = 12 * 1024
MAX_HANDOFF_ENTRIES = 12
MAX_HANDOFF_SUMMARY_CHARS = 900
MAX_HANDOFF_BYTES = 24 * 1024
DEFAULT_PROMPT_CHARS = 3200

_THREAD_LOCK = threading.RLock()
_WSL_MNT_RE = re.compile(r"^/mnt/([a-zA-Z])(?:/(.*))?$")
_WIN_DRIVE_RE = re.compile(r"^([a-zA-Z]):[\\/]?(.*)$")


def decode_workspace_uri(uri_or_path: str) -> str:
    """Convert a file:// URI, /mnt/<drive>/... WSL path, or Windows path to a clean path."""
    raw = str(uri_or_path or "").strip()
    if not raw:
        return ""
    if raw.lower().startswith("file://"):
        parsed = urlparse(raw)
        path = unquote(parsed.path or "")
        # Windows file:///D:/foo or file:///d%3A/foo -> /D:/foo -> D:/foo
        if len(path) >= 3 and path[0] == "/" and path[2] == ":":
            path = path[1:]
        raw = path
    return canonical_project_path(raw)


def canonical_project_path(workdir: str) -> str:
    """Normalize Windows and WSL /mnt/<drive> paths to the same canonical form."""
    raw = str(workdir or "").strip()
    if not raw:
        return ""
    m_wsl = _WSL_MNT_RE.match(raw)
    if m_wsl:
        drive = m_wsl.group(1).upper()
        rest = (m_wsl.group(2) or "").replace("/", "\\").strip("\\")
        return f"{drive}:\\{rest}" if rest else f"{drive}:\\"
    m_win = _WIN_DRIVE_RE.match(raw)
    if m_win:
        drive = m_win.group(1).upper()
        rest = m_win.group(2).replace("/", "\\").strip("\\")
        return f"{drive}:\\{rest}" if rest else f"{drive}:\\"
    normalized = raw.rstrip("/\\")
    return normalized or raw


def project_identity(workdir: str) -> dict[str, str]:
    """Return stable cross-OS project identity for a workspace folder."""
    canon = canonical_project_path(workdir)
    if not canon:
        return {"workdir": "", "project_name": "未归类", "project_key": "", "dir_name": ""}
    key = canon.lower()
    # Extract human-readable folder name
    parts = [p for p in re.split(r"[\\/]+", canon) if p]
    name = parts[-1] if parts else canon
    if name.endswith(":"):
        name = name[:-1] + "盘"
    slug = re.sub(r"[^0-9A-Za-z\u4e00-\u9fff._-]+", "-", name).strip(".-")[:32] or "project"
    digest = hashlib.sha256(key.encode("utf-8")).hexdigest()[:8]
    return {
        "workdir": canon,
        "project_name": name,
        "project_key": key,
        "dir_name": f"{slug}-{digest}",
    }


def _project_dir(workdir: str, root: Path | None = None) -> tuple[dict[str, str], Path]:
    ident = project_identity(workdir)
    if not ident["dir_name"]:
        raise ValueError("工作目录为空，无法定位项目共享上下文。")
    base = _context_root(root) / ident["dir_name"]
    return ident, base


@contextmanager
def _dir_lock(folder: Path):
    with _THREAD_LOCK:
        folder.mkdir(parents=True, exist_ok=True)
        lock_path = folder / ".lock"
        if os.name != "nt":
            try:
                import fcntl
            except ImportError:
                yield
                return
            with lock_path.open("a+b") as handle:
                fcntl.flock(handle.fileno(), fcntl.LOCK_EX)
                try:
                    yield
                finally:
                    fcntl.flock(handle.fileno(), fcntl.LOCK_UN)
            return
        import msvcrt

        with lock_path.open("a+b") as handle:
            handle.seek(0)
            msvcrt.locking(handle.fileno(), msvcrt.LK_LOCK, 1)
            try:
                yield
            finally:
                handle.seek(0)
                msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)


def _atomic_write_text(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.{uuid4().hex}.tmp")
    try:
        tmp.write_text(text, encoding="utf-8")
        os.replace(tmp, path)
    finally:
        tmp.unlink(missing_ok=True)


def _compact_summary(text: str, limit: int = MAX_HANDOFF_SUMMARY_CHARS) -> str:
    cleaned = re.sub(r"\r\n?", "\n", str(text or "")).strip()
    if not cleaned:
        return ""
    # Collapse excessive blank lines
    cleaned = re.sub(r"\n{3,}", "\n\n", cleaned)
    if len(cleaned) <= limit:
        return cleaned
    head = int(limit * 0.6)
    tail = max(120, limit - head - 24)
    return cleaned[:head].rstrip() + "\n...(略)...\n" + cleaned[-tail:].lstrip()


def _format_handoff_markdown(ident: dict[str, str], entries: list[dict[str, Any]]) -> str:
    lines = [
        f"# 跨账号项目交接记录 · {ident['project_name']}",
        f"- 工作目录：`{ident['workdir']}`",
        f"- 保留上限：最近 {MAX_HANDOFF_ENTRIES} 条（自动滚动覆盖旧记录）",
        "",
    ]
    for entry in entries:
        ts = entry.get("time_str") or ""
        slot = entry.get("slot") or "-"
        model = entry.get("model") or ""
        label = entry.get("node_label") or entry.get("node_id") or "节点"
        status = entry.get("status") or ""
        gate = entry.get("gate_result") or ""
        badge = f"{status}/{gate}" if gate else status
        header = f"## [{ts}] {label} ({slot}" + (f" · {model}" if model else "") + f") · {badge}"
        lines.append(header)
        if entry.get("circuit_title"):
            lines.append(f"- 流程：{entry['circuit_title']} (`{entry.get('circuit_id', '')}`)")
        if entry.get("error_text"):
            lines.append(f"- 卡点：{entry['error_text']}")
        if entry.get("summary"):
            lines.append(entry["summary"])
        lines.append("")
    return "\n".join(lines).strip() + "\n"


def _prune_entries(entries: list[dict[str, Any]]) -> list[dict[str, Any]]:
    kept = list(entries)[-MAX_HANDOFF_ENTRIES:]
    while len(kept) > 1:
        encoded = json.dumps(kept, ensure_ascii=False).encode("utf-8")
        if len(encoded) <= MAX_HANDOFF_BYTES:
            break
        kept.pop(0)
    return kept


def _dir_size_bytes(folder: Path) -> int:
    if not folder.is_dir():
        return 0
    total = 0
    for name in ("meta.json", "project.md", "handoff.json", "handoff.md"):
        p = folder / name
        if p.is_file():
            try:
                total += p.stat().st_size
            except OSError:
                pass
    return total


def read_shared_context(
    workdir: str,
    *,
    max_chars: int = DEFAULT_PROMPT_CHARS,
    exclude_circuit_id: str = "",
    root: Path | None = None,
) -> dict[str, Any]:
    """Read bounded shared project facts + recent cross-account handoff entries."""
    ident = project_identity(workdir)
    if not ident["dir_name"]:
        return {
            "exists": False,
            "workdir": "",
            "project_name": "",
            "project_key": "",
            "path": "",
            "project_md": "",
            "handoff_entries": [],
            "prompt_text": "",
            "size_bytes": 0,
        }
    folder = _context_root(root) / ident["dir_name"]
    project_md = ""
    entries: list[dict[str, Any]] = []
    if folder.is_dir():
        pmd = folder / "project.md"
        if pmd.is_file():
            try:
                project_md = pmd.read_text(encoding="utf-8", errors="replace").strip()
            except OSError:
                project_md = ""
        hjson = folder / "handoff.json"
        if hjson.is_file():
            try:
                loaded = json.loads(hjson.read_text(encoding="utf-8", errors="replace"))
                if isinstance(loaded, list):
                    entries = [e for e in loaded if isinstance(e, dict)]
            except (OSError, ValueError):
                entries = []

    relevant = [
        e for e in entries
        if not (exclude_circuit_id and str(e.get("circuit_id") or "") == exclude_circuit_id)
    ]
    # Allocate space to recent records newest-first, then display the selected
    # records in chronological order. Never let older entries trim the newest.
    max_chars = max(0, int(max_chars))
    facts_head = "### 项目共享事实 (project.md)\n"
    handoffs_head = "### 近期跨账号交接记录 (handoff.md)"
    facts = ""
    if project_md and max_chars > len(facts_head):
        facts_budget = int(max_chars * 0.45) if relevant else max_chars
        if facts_budget > len(facts_head):
            facts = facts_head + project_md[:facts_budget - len(facts_head)].rstrip()
    remaining = max_chars - len(facts) - (2 if facts else 0) - len(handoffs_head)
    blocks: list[str] = []
    if remaining >= 48:
        for e in reversed(relevant[-5:]):
            ts = e.get("time_str") or ""
            slot = e.get("slot") or "-"
            label = e.get("node_label") or e.get("node_id") or "节点"
            status = e.get("status") or ""
            gate = e.get("gate_result") or ""
            tag = f"{status}/{gate}" if gate else status
            snippet = _compact_summary(e.get("summary") or "", limit=420)
            err = str(e.get("error_text") or "").strip()[:180]
            block = f"- [{ts}] `{slot}` · {label} ({tag})"
            if e.get("circuit_title"):
                block += f" · 流程《{e['circuit_title']}》"
            if err:
                block += f"\n  卡点：{err}"
            if snippet:
                block += f"\n  摘要：{snippet.replace(chr(10), ' ')}"
            room = remaining - 1
            if room < 48:
                break
            if len(block) > room:
                if not blocks:
                    blocks.append(block[:room - 1].rstrip() + "…")
                break
            blocks.append(block)
            remaining -= len(block) + 1
    handoffs = "\n".join([handoffs_head, *reversed(blocks)]) if blocks else ""
    prompt_text = "\n\n".join(part for part in (facts, handoffs) if part).strip()

    return {
        "exists": bool(project_md or entries),
        "workdir": ident["workdir"],
        "project_name": ident["project_name"],
        "project_key": ident["project_key"],
        "path": str(folder),
        "project_md": project_md,
        "handoff_entries": entries,
        "handoff_count": len(entries),
        "prompt_text": prompt_text,
        "size_bytes": _dir_size_bytes(folder),
    }


def record_handoff(
    workdir: str,
    *,
    circuit_id: str = "",
    circuit_title: str = "",
    node_id: str = "",
    node_label: str = "",
    role: str = "",
    slot: str = "",
    model: str = "",
    status: str = "done",
    summary: str = "",
    gate_result: str = "",
    error_text: str = "",
    root: Path | None = None,
) -> dict[str, Any]:
    """Append a bounded cross-account handoff entry for the given project."""
    compact_sum = _compact_summary(summary)
    compact_err = str(error_text or "").strip()[:320]
    if not compact_sum and not compact_err:
        return {"recorded": False, "reason": "empty"}
    ident, folder = _project_dir(workdir, root=root)
    now = time.time()
    entry = {
        "timestamp": now,
        "time_str": time.strftime("%m-%d %H:%M", time.localtime(now)),
        "circuit_id": str(circuit_id or "")[:64],
        "circuit_title": str(circuit_title or "")[:120],
        "node_id": str(node_id or "")[:64],
        "node_label": str(node_label or "")[:120],
        "role": str(role or "")[:32],
        "slot": str(slot or "")[:40],
        "model": str(model or "")[:64],
        "status": str(status or "")[:24],
        "gate_result": str(gate_result or "")[:24],
        "summary": compact_sum,
        "error_text": compact_err,
    }
    with _dir_lock(folder):
        hjson = folder / "handoff.json"
        entries: list[dict[str, Any]] = []
        if hjson.is_file():
            try:
                loaded = json.loads(hjson.read_text(encoding="utf-8", errors="replace"))
                if isinstance(loaded, list):
                    entries = [e for e in loaded if isinstance(e, dict)]
            except (OSError, ValueError):
                entries = []
        # Deduplicate repeated write for the exact same (circuit_id, node_id, slot, status)
        if entry["circuit_id"] and entry["node_id"]:
            entries = [
                e for e in entries
                if not (
                    e.get("circuit_id") == entry["circuit_id"]
                    and e.get("node_id") == entry["node_id"]
                    and e.get("slot") == entry["slot"]
                    and e.get("status") == entry["status"]
                )
            ]
        entries.append(entry)
        entries = _prune_entries(entries)
        meta = {
            "workdir": ident["workdir"],
            "project_name": ident["project_name"],
            "project_key": ident["project_key"],
            "updated_at": now,
            "handoff_count": len(entries),
        }
        _atomic_write_text(folder / "meta.json", json.dumps(meta, ensure_ascii=False, indent=2) + "\n")
        _atomic_write_text(hjson, json.dumps(entries, ensure_ascii=False, indent=2) + "\n")
        _atomic_write_text(folder / "handoff.md", _format_handoff_markdown(ident, entries))
        size_bytes = _dir_size_bytes(folder)
    return {"recorded": True, "path": str(folder), "handoff_count": len(entries), "size_bytes": size_bytes}


def save_project_facts(workdir: str, content: str, *, root: Path | None = None) -> dict[str, Any]:
    """Save bounded persistent project facts (`project.md`)."""
    ident, folder = _project_dir(workdir, root=root)
    text = str(content or "").strip()
    raw_bytes = text.encode("utf-8")
    if len(raw_bytes) > MAX_PROJECT_MD_BYTES:
        raise ValueError(f"project.md 超出大小上限（最大 {MAX_PROJECT_MD_BYTES // 1024} KB）。")
    with _dir_lock(folder):
        now = time.time()
        _atomic_write_text(folder / "project.md", (text + "\n") if text else "")
        meta = {
            "workdir": ident["workdir"],
            "project_name": ident["project_name"],
            "project_key": ident["project_key"],
            "updated_at": now,
        }
        _atomic_write_text(folder / "meta.json", json.dumps(meta, ensure_ascii=False, indent=2) + "\n")
        size_bytes = _dir_size_bytes(folder)
    return {"saved": True, "path": str(folder), "size_bytes": size_bytes}


def clear_handoff(workdir: str, *, root: Path | None = None) -> dict[str, Any]:
    """Clear rolling handoff entries while preserving `project.md`."""
    ident, folder = _project_dir(workdir, root=root)
    if not folder.is_dir():
        return {"cleared": True, "path": str(folder), "size_bytes": 0}
    with _dir_lock(folder):
        for name in ("handoff.json", "handoff.md"):
            (folder / name).unlink(missing_ok=True)
        size_bytes = _dir_size_bytes(folder)
    return {"cleared": True, "path": str(folder), "size_bytes": size_bytes}
