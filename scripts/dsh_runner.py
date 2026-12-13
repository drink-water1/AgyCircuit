"""Run a workflow node using the installed DeepSeek Harness headless CLI."""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import tempfile
import threading
import time
from pathlib import Path
from typing import Any, Callable

from codex_runner import stop_process


def find_dsh() -> list[str]:
    if os.name != "nt":
        exe = shutil.which("dsh")
        return [exe] if exe else []
    local = Path(os.environ.get("LOCALAPPDATA") or Path.home() / "AppData/Local")
    install = local / "Programs/DeepSeek Harness"
    exe = install / "DeepSeek Harness.exe"
    resources = install / "resources"
    cli = Path("dsh/node_modules/@deepseek-ai/dsh-desktop-host/lib/cli.js")
    unpacked = resources / "app.asar.unpacked" / cli
    entry = resources / "app.asar" / cli if (resources / "app.asar").is_file() else resources / "app" / cli
    if exe.is_file() and (entry.is_file() or (resources / "app.asar").is_file() or unpacked.is_file()):
        return [str(exe), "--expose-internals", str(unpacked if unpacked.is_file() and not (resources / "app.asar").is_file() else entry)]
    fallback = shutil.which("dsh.exe")
    return [fallback] if fallback else []


def run_node(
    *,
    workdir: str,
    prompt: str,
    model: str,
    read_only: bool,
    json_schema: dict[str, Any] | None,
    conversation_id: str,
    cancel_event: threading.Event | None,
    on_event: Callable[[dict[str, Any]], None] | None,
    compute_telemetry: Callable,
    timeout: float = 600,
) -> dict[str, Any]:
    command = find_dsh()
    if not command:
        return {"status": "WAITING", "error": "未找到 DeepSeek Harness 桌面版的 headless CLI。"}
    if model:
        return {"status": "ERROR", "error": "DSH 节点使用 DSH 配置中的默认模型，请清空节点模型 ID。"}
    folder = Path(workdir)
    if not folder.is_absolute() or not folder.is_dir():
        return {"status": "ERROR", "error": "工作目录必须是已存在的绝对路径。"}
    if json_schema:
        prompt += "\n请只返回一个符合此 JSON Schema 的 JSON 对象：\n" + json.dumps(json_schema, ensure_ascii=False)
    env = os.environ.copy()
    if len(command) == 3:
        env["ELECTRON_RUN_AS_NODE"] = "1"
    result: dict[str, Any] = {"status": "ERROR"}
    activity = {
        "turn_start": "DSH 开始运行",
        "step_start": "DSH 正在处理",
        "step_end": "DSH 已完成当前步骤",
    }
    started = time.monotonic()
    totals: dict[str, int] = {"outputTokens": 0, "totalTokens": 0}
    with tempfile.TemporaryDirectory(prefix="agy-dsh-") as tmp:
        run_dir = Path(tmp)
        patch = run_dir / "headless.json"
        # Enable the installed credential providers for this invocation only.
        # The sandbox and approval policy are chosen by the node role.
        policy = "read-only" if read_only else "workspace-write"
        overlay = [{"id": name, "disabled": False} for name in ("credentials", "authorization", "deepseek-account")]
        overlay.extend([
            {"id": "permission", "disabled": True},
            {"id": "sandbox-policy", "config": {"mode": policy}},
            {"id": "approval", "config": {"policy": "ask"}},
        ])
        patch.write_text(json.dumps(overlay), encoding="utf-8")
        args = [*command, "--profile", "headless", "--patch", str(patch), "--json"]
        if conversation_id:
            args.extend(["--session-id", conversation_id])
        input_file = run_dir / "prompt.txt"
        stdout_file = run_dir / "events.jsonl"
        stderr_file = run_dir / "stderr.txt"
        input_file.write_text(prompt, encoding="utf-8")
        with input_file.open("rb") as stdin, stdout_file.open("wb") as stdout, stderr_file.open("wb") as stderr:
            proc = subprocess.Popen(
                [*args, "-"], cwd=folder, stdin=stdin, stdout=stdout, stderr=stderr, env=env,
                creationflags=subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0,
            )
        try:
            with stdout_file.open("rb") as stream:
                while True:
                    if cancel_event is not None and cancel_event.is_set():
                        result.update(status="CANCELED", error="已停止")
                        break
                    if time.monotonic() - started >= timeout:
                        result["error"] = "DSH 节点超时"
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
                    try:
                        event = json.loads(line)
                    except ValueError:
                        continue
                    if not isinstance(event, dict):
                        continue
                    kind = event.get("type")
                    progress: dict[str, Any] = {}
                    if kind == "session":
                        result["conversation_id"] = event.get("sessionId") or ""
                        progress = {"kind": "init", "summary": "已连接 DSH headless 会话"}
                    elif kind == "status":
                        phase = event.get("phase")
                        if phase in activity:
                            progress = {"kind": "status", "summary": activity[phase]}
                        if isinstance(event.get("usage"), dict):
                            usage = {key: value for key, value in event["usage"].items() if type(value) is int}
                            for key in totals:
                                totals[key] += usage.get(key, 0)
                            result["usage"] = {**usage, **totals}
                            result["telemetry"] = compute_telemetry(result["usage"], time.monotonic() - started, "")
                            progress["telemetry"] = result["telemetry"]
                        reason = event.get("reason") or {}
                        if phase == "turn_end" and reason.get("kind") == "error":
                            error = reason.get("error") or {}
                            result["error"] = " · ".join(str(error.get(key)) for key in ("code", "message") if error.get(key))
                    elif kind == "text" and event.get("text"):
                        progress = {"kind": "delta", "preview": str(event["text"])[-800:]}
                    elif kind in ("tool_call", "tool_result"):
                        name = event.get("tool") or "工具"
                        progress = {"kind": "tool", "summary": f"DSH {'调用' if kind == 'tool_call' else '完成'} {name}"}
                    elif kind == "final":
                        result["response"] = event.get("text") or ""
                    elif kind == "error":
                        result["error"] = str(event.get("message") or "DSH 启动失败")
                    if progress and on_event:
                        progress["conversation_id"] = result.get("conversation_id", "")
                        on_event(progress)
        finally:
            stop_process(proc)
        if proc.returncode == 0 and result.get("response") and not result.get("error"):
            result["status"] = "SUCCESS"
            if json_schema:
                # DSH reports plain text, including an optional Markdown JSON fence.
                body = result["response"].strip()
                if body.startswith("```") and body.endswith("```") and "\n" in body:
                    body = body.split("\n", 1)[1][:-3].strip()
                try:
                    result["structured_output"] = json.loads(body)
                except ValueError:
                    pass
        elif not result.get("error"):
            with stderr_file.open("rb") as stderr:
                stderr.seek(max(0, stderr_file.stat().st_size - 3200))
                diagnostic = stderr.read().decode("utf-8", errors="replace").strip()
            result["error"] = diagnostic[-1200:] or f"DSH 没有返回完整结果（退出码 {proc.returncode}）"
        if result["status"] == "ERROR" and "MISSING_CREDENTIAL" in result.get("error", ""):
            result["status"] = "WAITING"
    result["duration_seconds"] = round(time.monotonic() - started, 2)
    return result
