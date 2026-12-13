"""Run commands explicitly configured on an AGY review node."""

from __future__ import annotations

import json
import os
import re
import shutil
import signal
import subprocess
import tempfile
import threading
import time
from pathlib import Path
from typing import Any


MAX_CHECKS = 6
DEFAULT_TIMEOUT = 120
MAX_OUTPUT_BYTES = 16 * 1024 * 1024
OUTPUT_TAIL_BYTES = 2400
_SHELLS = {"cmd", "powershell", "pwsh", "bash", "sh", "zsh", "fish", "wsl"}
_SECRET_VALUE = re.compile(
    r"(?i)(\b(?:access[_-]?token|refresh[_-]?token|api[_-]?key|client[_-]?secret|password)\s*[=:]\s*|\bBearer\s+)\S+"
)


def normalize_checks(raw: Any) -> list[dict[str, Any]]:
    if not isinstance(raw, list) or len(raw) > MAX_CHECKS:
        raise ValueError(f"验收命令必须为列表，最多 {MAX_CHECKS} 条。")
    checks = []
    for check in raw:
        if not isinstance(check, dict) or set(check) - {"argv", "timeout_sec"}:
            raise ValueError("每条验收命令只接受 argv 和 timeout_sec。")
        argv = check.get("argv")
        timeout = check.get("timeout_sec", DEFAULT_TIMEOUT)
        if (
            not isinstance(argv, list) or not 1 <= len(argv) <= 40
            or not all(isinstance(arg, str) and len(arg) <= 1500 and arg.isprintable() for arg in argv)
            or not argv[0].strip() or argv[0].startswith("-") or len(" ".join(argv)) > 8000
        ):
            raise ValueError("argv 必须包含可执行程序和独立的参数，不能使用命令字符串。")
        executable = Path(argv[0]).stem.lower()
        if executable in _SHELLS:
            raise ValueError("请在 argv 中填写直接执行的程序，例如 npm、node、git 或 python。")
        if type(timeout) is not int or not 1 <= timeout <= 900:
            raise ValueError("timeout_sec 必须是 1 至 900 秒的整数。")
        checks.append({"argv": argv, "timeout_sec": timeout})
    return checks


def _resolve_argv(argv: list[str], workdir: Path) -> list[str]:
    program, *args = argv
    if "/" in program or "\\" in program or Path(program).drive:
        executable = (workdir / program).resolve()
        if not executable.is_file():
            raise ValueError("未找到配置的验收程序。")
    else:
        name = program.lower()
        if os.name == "nt" and name in {"npm", "npx"}:
            resolved = shutil.which(name + ".cmd")
        else:
            resolved = shutil.which(program)
        if not resolved:
            raise ValueError("在 AGY 服务的 PATH 中找不到验收程序。")
        executable = Path(resolved)
    if os.name == "nt":
        if executable.name.lower() in {"npm.cmd", "npx.cmd"}:
            cli = executable.parent / "node_modules" / "npm" / "bin" / (executable.stem.lower() + "-cli.js")
            node = executable.parent / "node.exe"
            node_path = str(node) if node.is_file() else shutil.which("node")
            if not node_path or not cli.is_file():
                raise ValueError("无法找到 npm 的官方 CLI 入口，请改用 node 和 npm-cli.js 的路径。")
            return [node_path, str(cli), *args]
        if executable.suffix.lower() != ".exe":
            raise ValueError("Windows 验收命令需要 .exe 程序，或受支持的 npm/npx。")
    return [str(executable), *args]


def _stop(proc: subprocess.Popen[bytes]) -> None:
    if proc.poll() is not None:
        return
    if os.name == "nt":
        try:
            subprocess.run(
                ["taskkill.exe", "/PID", str(proc.pid), "/T", "/F"], timeout=5,
                stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                creationflags=subprocess.CREATE_NO_WINDOW,
            )
        except (OSError, subprocess.TimeoutExpired):
            pass
        if proc.poll() is None:
            proc.kill()
    else:
        try:
            os.killpg(proc.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
    proc.wait(timeout=5)


def run_check(check: dict[str, Any], workdir: Path, cancel: threading.Event) -> dict[str, Any]:
    started = time.monotonic()
    result = {"argv": check["argv"], "exit_code": None, "status": "error", "seconds": 0.0, "output": ""}
    try:
        if cancel.is_set():
            return {**result, "status": "canceled"}
        argv = _resolve_argv(check["argv"], workdir)
        with tempfile.TemporaryFile() as log:
            options = {"creationflags": subprocess.CREATE_NO_WINDOW} if os.name == "nt" else {"start_new_session": True}
            proc = subprocess.Popen(
                argv, cwd=workdir, shell=False, stdin=subprocess.DEVNULL,
                stdout=log, stderr=subprocess.STDOUT, **options,
            )
            try:
                deadline = started + check["timeout_sec"]
                while True:
                    exit_code = proc.poll()
                    if exit_code is not None:
                        result["exit_code"] = exit_code
                        result["status"] = "passed" if exit_code == 0 else "failed"
                        break
                    if cancel.is_set():
                        result["status"] = "canceled"
                        break
                    time_left = deadline - time.monotonic()
                    if time_left <= 0:
                        result["status"] = "timeout"
                        break
                    if os.fstat(log.fileno()).st_size > MAX_OUTPUT_BYTES:
                        result["status"] = "output_limit"
                        break
                    cancel.wait(min(0.1, time_left))
            finally:
                _stop(proc)
            size = log.seek(0, os.SEEK_END)
            log.seek(max(0, size - OUTPUT_TAIL_BYTES))
            output = log.read(OUTPUT_TAIL_BYTES).decode("utf-8", errors="replace").strip()
            result["output"] = _SECRET_VALUE.sub(r"\1[已隐藏]", output)
    except (OSError, ValueError, subprocess.TimeoutExpired) as exc:
        result["status"] = "error"
        result["output"] = _SECRET_VALUE.sub(r"\1[已隐藏]", str(exc))[:OUTPUT_TAIL_BYTES]
    result["seconds"] = round(time.monotonic() - started, 2)
    return result


def enforce_checks(report: Any, results: list[dict[str, Any]]) -> Any:
    failed = [r for r in results if r["status"] != "passed"]
    if not failed or not isinstance(report, dict) or report.get("pass") is not True:
        return report
    issues = [
        f"命令验收未通过（{item['status']}，退出码 {item['exit_code']}）。请复查 {json.dumps(item['argv'], ensure_ascii=False)}。"
        for item in failed
    ]
    return {**report, "pass": False, "summary": "调度器记录的命令失败，审查通过结论无效。", "reject_nodes": [], "issues": issues}
