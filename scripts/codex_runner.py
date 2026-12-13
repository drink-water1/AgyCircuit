"""Run workflow nodes through the official Codex CLI."""

from __future__ import annotations

from datetime import datetime, timezone
import json
import os
import re
import shutil
import subprocess
import tempfile
import threading
import time
from pathlib import Path
from typing import Any, Callable
from uuid import UUID

import project_context

# Disable the plugin inside child CLIs, including existing Codex installations.
RECURSION_ARGS = [
    arg for server in ("agycircuit", "agy-circuit", "agy-c4-test")
    for arg in ("-c", f'mcp_servers.{server}={{command="python",enabled=false}}')
]
_CODEX_UUID_RE = re.compile(r"([0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12})", re.IGNORECASE)


def find_codex() -> str:
    if os.name == "nt":
        local = Path(os.environ.get("LOCALAPPDATA") or Path.home() / "AppData" / "Local")
        root = local / "OpenAI" / "Codex" / "bin"
        if root.is_dir():
            candidates = sorted(root.glob("*/codex.exe"), key=lambda path: path.stat().st_mtime, reverse=True)
            if candidates:
                return str(candidates[0])
        return shutil.which("codex.exe") or shutil.which("codex.cmd") or shutil.which("codex") or ""
    return shutil.which("codex") or ""


def launch_takeover(workdir: str, conversation_id: str) -> dict[str, Any]:
    exe = find_codex()
    if not exe:
        raise RuntimeError("未找到官方 Codex CLI。")
    base_cmd = ["cmd.exe", "/c", exe] if os.name == "nt" and exe.lower().endswith((".cmd", ".bat")) else [exe]
    if conversation_id:
        args = [*base_cmd, "resume", *RECURSION_ARGS, "--sandbox", "workspace-write", str(UUID(conversation_id))]
    else:
        args = [*base_cmd, *RECURSION_ARGS, "--sandbox", "workspace-write"]
    if os.name == "nt":
        wt = Path(os.environ.get("LOCALAPPDATA") or Path.home() / "AppData" / "Local") / "Microsoft" / "WindowsApps" / "wt.exe"
        wt_bin = str(wt) if wt.is_file() else (shutil.which("wt.exe") or "")
        if wt_bin:
            command = [wt_bin, "-w", "new", "new-tab", "--title", "Codex", "-d", workdir, *args]
            subprocess.Popen([p.replace(";", r"\;") for p in command], cwd=workdir)
        else:
            subprocess.Popen(args, cwd=workdir, creationflags=subprocess.CREATE_NEW_CONSOLE)
    else:
        raise RuntimeError("请在终端中运行 codex resume 接管此节点。")
    return {"launched": True, "slot": "codex", "workdir": workdir, "conversation_id": conversation_id or ""}


def _parse_codex_timestamp(raw: Any, fallback_mtime: float = 0.0) -> tuple[float, str]:
    stamp = fallback_mtime
    if isinstance(raw, (int, float)) and raw > 0:
        stamp = float(raw)
    elif isinstance(raw, str) and raw.strip():
        text = raw.strip()
        if text.endswith("Z"):
            text = text[:-1] + "+00:00"
        m_frac = re.match(r"^(.*)\.(\d+)([+-].*)?$", text)
        if m_frac:
            frac = (m_frac.group(2) + "000000")[:6]
            text = f"{m_frac.group(1)}.{frac}{m_frac.group(3) or ''}"
        try:
            dt = datetime.fromisoformat(text)
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=timezone.utc)
            stamp = dt.timestamp()
        except ValueError:
            pass
    if stamp <= 0:
        return 0.0, ""
    try:
        modified = datetime.fromtimestamp(stamp).strftime("%Y-%m-%d %H:%M")
    except (OSError, OverflowError, ValueError):
        modified = ""
    return stamp, modified


def _read_codex_rollout_meta(path: Path) -> dict[str, Any]:
    cid = ""
    cwd = ""
    timestamp = ""
    fallback_title = ""
    try:
        with path.open("r", encoding="utf-8", errors="replace") as fh:
            for idx, line in enumerate(fh):
                if idx >= 12 or (cid and cwd and fallback_title):
                    break
                line = line.strip()
                if not line:
                    continue
                try:
                    obj = json.loads(line)
                except ValueError:
                    continue
                kind = obj.get("type")
                payload = obj.get("payload") or {}
                if kind == "session_meta" and isinstance(payload, dict):
                    cid = str(payload.get("id") or payload.get("session_id") or cid).strip().lower()
                    cwd = str(payload.get("cwd") or cwd).strip()
                    timestamp = str(payload.get("timestamp") or obj.get("timestamp") or timestamp).strip()
                elif not fallback_title and kind == "response_item" and isinstance(payload, dict):
                    if payload.get("role") == "user":
                        for part in payload.get("content") or []:
                            if isinstance(part, dict) and part.get("type") in {"input_text", "text"}:
                                txt = str(part.get("text") or "").strip()
                                if txt and not txt.startswith("# AGENTS.md") and not txt.startswith("<environment_context>"):
                                    fallback_title = " ".join(txt.splitlines())[:160]
                                    break
    except OSError:
        return {}
    if not cid:
        m = _CODEX_UUID_RE.search(path.name)
        if m:
            cid = m.group(1).lower()
    if not cid:
        return {}
    return {"id": cid, "cwd": cwd, "timestamp": timestamp, "fallback_title": fallback_title}


def list_codex_conversations(limit: int = 120, codex_home: Path | None = None) -> list[dict[str, Any]]:
    """Read local Codex CLI sessions from ~/.codex/session_index.jsonl and ~/.codex/sessions/."""
    home = codex_home or Path(os.environ.get("CODEX_HOME") or (Path.home() / ".codex"))
    if not home.is_dir():
        return []

    index_map: dict[str, dict[str, Any]] = {}
    index_path = home / "session_index.jsonl"
    if index_path.is_file():
        try:
            with index_path.open("r", encoding="utf-8", errors="replace") as fh:
                for line in fh:
                    line = line.strip()
                    if not line:
                        continue
                    try:
                        item = json.loads(line)
                    except ValueError:
                        continue
                    cid = str(item.get("id") or "").strip().lower()
                    if not _CODEX_UUID_RE.fullmatch(cid):
                        continue
                    stamp, modified = _parse_codex_timestamp(item.get("updated_at"))
                    prev = index_map.get(cid)
                    if prev is None or stamp >= prev.get("updated_at", 0.0):
                        index_map[cid] = {
                            "title": str(item.get("thread_name") or "").strip(),
                            "updated_at": stamp,
                            "modified": modified,
                        }
        except OSError:
            pass

    records: dict[str, dict[str, Any]] = {}
    sessions_dir = home / "sessions"
    if sessions_dir.is_dir():
        rollouts: list[tuple[float, Path]] = []
        try:
            for p in sessions_dir.rglob("*.jsonl"):
                try:
                    rollouts.append((p.stat().st_mtime, p))
                except OSError:
                    continue
        except OSError:
            rollouts = []
        rollouts.sort(key=lambda pair: pair[0], reverse=True)
        for mtime, rpath in rollouts[: max(limit * 3, 250)]:
            meta = _read_codex_rollout_meta(rpath)
            cid = meta.get("id") or ""
            if not cid:
                continue
            idx_entry = index_map.get(cid, {})
            stamp, modified = _parse_codex_timestamp(meta.get("timestamp"), fallback_mtime=mtime)
            if idx_entry.get("updated_at", 0.0) > stamp:
                stamp = idx_entry["updated_at"]
                modified = idx_entry.get("modified") or modified
            elif mtime > stamp:
                stamp, modified = _parse_codex_timestamp(None, fallback_mtime=mtime)
            cwd = meta.get("cwd") or ""
            ident = project_context.project_identity(cwd) if cwd else {"workdir": "", "project_name": "未归类", "project_key": ""}
            title = str(idx_entry.get("title") or meta.get("fallback_title") or "").strip()
            existing = records.get(cid)
            if existing is None or stamp >= existing["updated_at"]:
                records[cid] = {
                    "conversation_id": cid,
                    "title": title[:240],
                    "status": "saved",
                    "modified": modified,
                    "updated_at": stamp,
                    "slot": "codex",
                    "workdir": ident["workdir"],
                    "project_name": ident["project_name"],
                    "project_key": ident["project_key"],
                }

    for cid, idx_entry in index_map.items():
        if cid in records:
            continue
        records[cid] = {
            "conversation_id": cid,
            "title": str(idx_entry.get("title") or "").strip()[:240],
            "status": "saved",
            "modified": str(idx_entry.get("modified") or ""),
            "updated_at": float(idx_entry.get("updated_at") or 0.0),
            "slot": "codex",
            "workdir": "",
            "project_name": "未归类",
            "project_key": "",
        }

    ordered = sorted(records.values(), key=lambda item: item["updated_at"], reverse=True)
    return ordered[:limit]


def stop_process(proc: subprocess.Popen) -> None:
    if proc.poll() is not None:
        return
    if os.name == "nt":
        taskkill = Path(os.environ.get("SystemRoot", r"C:\Windows")) / "System32" / "taskkill.exe"
        try:
            subprocess.run(
                [str(taskkill), "/PID", str(proc.pid), "/T", "/F"],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                creationflags=subprocess.CREATE_NO_WINDOW,
                timeout=5,
            )
        except (OSError, subprocess.TimeoutExpired):
            pass
    if proc.poll() is None:
        proc.kill()
    proc.wait(timeout=5)



def _strict_schema(schema: dict[str, Any]) -> dict[str, Any]:
    """Adapt optional fields in a plugin schema for Codex structured output."""
    result = dict(schema)
    if isinstance(result.get("properties"), dict):
        required = set(result.get("required", []))
        fields = {}
        for key, value in result["properties"].items():
            field = _strict_schema(value)
            fields[key] = field if key in required else {"anyOf": [field, {"type": "null"}]}
        result.update(properties=fields, required=list(fields), additionalProperties=False)
    if isinstance(result.get("items"), dict):
        result["items"] = _strict_schema(result["items"])
    if "anyOf" in result:
        result["anyOf"] = [_strict_schema(choice) for choice in result["anyOf"]]
    return result


def run_node(
    *,
    workdir: str,
    prompt: str,
    model: str,
    effort: str,
    read_only: bool,
    json_schema: dict[str, Any] | None,
    cancel_event: threading.Event | None,
    on_event: Callable[[dict[str, Any]], None] | None,
    compute_telemetry: Callable,
    timeout: float = 1800,
    idle_timeout: float = 600,
) -> dict[str, Any]:
    exe = find_codex()
    if not exe:
        return {"status": "WAITING", "error": "未找到官方 Codex CLI。"}
    folder = Path(workdir)
    if not folder.is_absolute() or not folder.is_dir():
        return {"status": "ERROR", "error": "工作目录必须是已存在的绝对路径。"}

    sandbox = "read-only" if read_only else "workspace-write"
    command = [
        exe, "exec", "--json", "--color", "never", "--skip-git-repo-check",
        "--sandbox", sandbox, *RECURSION_ARGS,
        "-c", 'approval_policy="on-request"',
        "-c", "sandbox_workspace_write.network_access=false",
    ]
    if model:
        command.extend(["--model", model])
    if effort in {"low", "medium", "high", "xhigh"}:
        command.extend(["-c", f"model_reasoning_effort={json.dumps(effort)}"])

    result: dict[str, Any] = {"status": "ERROR", "model": model}
    started = time.monotonic()
    last_activity = started
    completed = False
    failed = False
    with tempfile.TemporaryDirectory(prefix="agy-codex-") as tmp:
        run_dir = Path(tmp)
        if json_schema:
            schema_file = run_dir / "schema.json"
            schema_file.write_text(json.dumps(_strict_schema(json_schema), ensure_ascii=False), encoding="utf-8")
            command.extend(["--output-schema", str(schema_file)])
        input_file = run_dir / "prompt.txt"
        stdout_file = run_dir / "events.jsonl"
        stderr_file = run_dir / "stderr.txt"
        input_file.write_text(prompt, encoding="utf-8")
        with input_file.open("rb") as stdin, stdout_file.open("wb") as stdout, stderr_file.open("wb") as stderr:
            proc = subprocess.Popen(
                [*command, "-"], cwd=folder, stdin=stdin, stdout=stdout, stderr=stderr,
                creationflags=subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0,
            )
        try:
            with stdout_file.open("rb") as stream:
                while True:
                    if cancel_event is not None and cancel_event.is_set():
                        result.update(status="CANCELED", error="已停止")
                        break
                    now = time.monotonic()
                    if idle_timeout > 0 and now - last_activity >= idle_timeout:
                        result["error"] = f"Codex 连续 {int(idle_timeout)} 秒无输出超时"
                        break
                    if timeout > 0 and now - started >= timeout:
                        result["error"] = f"Codex 节点总耗时超过 {int(timeout)} 秒上限"
                        break
                    offset = stream.tell()
                    line = stream.readline()
                    running = proc.poll() is None
                    if not line or (running and not line.endswith(b"\n")):
                        if not running:
                            break
                        stream.seek(offset)
                        time.sleep(0.15)
                        continue
                    last_activity = time.monotonic()
                    try:
                        event = json.loads(line)
                    except ValueError:
                        continue
                    kind = event.get("type")
                    if kind in {"thread.started", "turn.started", "turn.completed"} and event.get("model"):
                        result["model"] = str(event["model"])
                    activity: dict[str, Any] = {}
                    if kind == "thread.started":
                        result["conversation_id"] = event.get("thread_id") or ""
                        activity = {"kind": "init", "summary": "已连接官方 Codex 会话"}
                    elif kind in {"item.started", "item.updated", "item.completed"}:
                        item = event.get("item") or {}
                        if item.get("type") == "agent_message":
                            text = item.get("text") or ""
                            if kind == "item.completed":
                                result["response"] = text
                            if text:
                                activity = {"kind": "delta", "preview": text[-1200:]}
                        elif item.get("type") in {"command_execution", "file_change", "mcp_tool_call"}:
                            activity = {"kind": "tool", "summary": "Codex 正在执行工具" if kind != "item.completed" else "Codex 工具调用结束"}
                    elif kind == "turn.completed":
                        completed = True
                        usage = dict(event.get("usage") or {})
                        cached = int(usage.get("cached_input_tokens") or 0)
                        # Codex counts cached tokens in input_tokens; the shared calculator accepts them separately.
                        usage["input_tokens"] = max(0, int(usage.get("input_tokens") or 0) - cached)
                        usage["cache_read_tokens"] = cached
                        result["usage"] = usage
                        elapsed = time.monotonic() - started
                        result["telemetry"] = compute_telemetry(usage, elapsed, str(result["model"]))
                    elif kind in {"error", "turn.failed"}:
                        failed |= kind == "turn.failed"
                        detail = event.get("error")
                        if isinstance(detail, dict):
                            detail = detail.get("message")
                        result["error"] = str(detail or event.get("message") or "Codex 请求失败")
                    if activity and on_event:
                        activity["conversation_id"] = result.get("conversation_id", "")
                        on_event(activity)
        finally:
            stop_process(proc)
        if completed and not failed and proc.returncode == 0 and result.get("response") and result["status"] != "CANCELED":
            result["status"] = "SUCCESS"
            result.pop("error", None)
        elif not result.get("error"):
            with stderr_file.open("rb") as stderr:
                stderr.seek(max(0, stderr_file.stat().st_size - 4000))
                diagnostic = stderr.read().decode("utf-8", errors="replace").strip()
            result["error"] = (diagnostic or f"Codex 没有返回完整结果（退出码 {proc.returncode}）")[-1600:]
    result["duration_seconds"] = round(time.monotonic() - started, 2)
    return result
