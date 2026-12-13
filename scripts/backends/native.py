"""Native host backend adapter for cross-platform Antigravity CLI (`agy1` on Windows/macOS/Linux)."""

from __future__ import annotations

import os
import re
import shlex
import subprocess
import sys
from pathlib import Path
from typing import Any

import platform_paths

_URL_CREDS_RE = re.compile(r"([A-Za-z][A-Za-z0-9+.-]*://)([^/@\s]+)@")
_ENV_SECRET_RE = re.compile(
    r"(?:^|_)(?:PROXY|TOKEN|SECRET|PASSWORD|PASSWD|CREDENTIAL|CREDENTIALS|API_KEY|AUTH)(?:_|$)|^(?:HTTP|HTTPS|ALL|NO|FTP)_PROXY$",
    re.IGNORECASE,
)
_SENSITIVE_KV_TEXT_RE = re.compile(
    r"\b((?:[A-Za-z0-9_]*?(?:PROXY|TOKEN|SECRET|PASSWORD|PASSWD|CREDENTIAL|CREDENTIALS|API_KEY|AUTH)[A-Za-z0-9_]*)|(?:HTTP|HTTPS|ALL|NO|FTP)_PROXY)\s*=\s*(?:\"[^\"]*\"|'[^']*'|[^\s\"'`,;]+)",
    re.IGNORECASE,
)


def _redact_text(text: Any) -> str:
    raw = "" if text is None else str(text)
    if not raw:
        return ""
    cleaned = raw
    for env_key in (
        "AGY_DOCKER_HTTP_PROXY",
        "HTTP_PROXY",
        "HTTPS_PROXY",
        "ALL_PROXY",
        "FTP_PROXY",
        "http_proxy",
        "https_proxy",
        "all_proxy",
        "ftp_proxy",
    ):
        env_val = str(os.environ.get(env_key) or "").strip()
        if env_val:
            cleaned = cleaned.replace(env_val, "<redacted>")
    cleaned = _URL_CREDS_RE.sub(r"\1<redacted>@", cleaned)
    cleaned = _SENSITIVE_KV_TEXT_RE.sub(lambda m: f"{m.group(1)}=<redacted>", cleaned)
    return cleaned


def _redact_env_kv(spec: str) -> str:
    if "=" not in spec:
        return _redact_text(spec)
    key, val = spec.split("=", 1)
    if _ENV_SECRET_RE.search(key.strip()):
        return f"{key}=<redacted>"
    safe_val = _redact_text(val)
    return f"{key}={safe_val}"


def _public_command(cmd: list[str]) -> list[str]:
    out: list[str] = []
    redact_next = False
    for raw in cmd:
        item = str(raw)
        if redact_next:
            redact_next = False
            out.append(_redact_env_kv(item))
            continue
        if item in ("-e", "--env"):
            out.append(item)
            redact_next = True
            continue
        if item.startswith("--env="):
            out.append("--env=" + _redact_env_kv(item[6:]))
            continue
        if item.startswith("-e") and "=" in item[2:]:
            out.append("-e" + _redact_env_kv(item[2:]))
            continue
        out.append(_URL_CREDS_RE.sub(r"\1<redacted>@", item))
    return out


def find_exe(slot: str = "agy1") -> str:
    return platform_paths.find_native_agy(slot)


def command(
    exe: str,
    args: list[str],
) -> list[str]:
    clean_exe = (exe or "").strip() or find_exe()
    if not clean_exe:
        raise ValueError("未找到官方 agy CLI 可执行文件。")
    return [clean_exe, *args]


def acp_command(exe: str = "", *, skip_permissions: bool = False) -> list[str]:
    binary = (exe or "").strip() or find_exe() or "agy"
    cmd = [binary, "acp", "--stdio"]
    if skip_permissions:
        cmd.append("--dangerously-skip-permissions")
    return cmd


_PROXY_ENV_KEYS = frozenset({
    "HTTP_PROXY",
    "HTTPS_PROXY",
    "ALL_PROXY",
    "FTP_PROXY",
    "NO_PROXY",
    "http_proxy",
    "https_proxy",
    "all_proxy",
    "ftp_proxy",
    "no_proxy",
})


def _token_references_proxy_env(token: str) -> bool:
    tok = str(token).strip()
    if tok in _PROXY_ENV_KEYS:
        return True
    if tok.startswith("--env="):
        tok = tok[6:]
    elif tok.startswith("-e") and len(tok) > 2:
        tok = tok[2:]
    key = tok.split("=", 1)[0].strip()
    return key in _PROXY_ENV_KEYS


def _macos_env_requires_pty(cmd: list[str], env: dict[str, str] | None) -> bool:
    if any(_token_references_proxy_env(tok) for tok in cmd):
        return True
    if env is None:
        return False
    for key, val in env.items():
        if key in _PROXY_ENV_KEYS or os.environ.get(key) != val:
            return True
    return False


def launch_external_terminal(
    cmd: list[str],
    workdir: str | Path | None = None,
    *,
    title: str = "Antigravity CLI",
    env: dict[str, str] | None = None,
) -> dict[str, Any]:
    """Launch an interactive CLI command in an OS-native terminal without personal paths or HUD."""
    cwd_path = Path(workdir) if workdir else platform_paths.safe_inspect_cwd()
    cwd_str = str(cwd_path if cwd_path.is_dir() else platform_paths.safe_inspect_cwd())
    public_cmd = _public_command(cmd)
    public_cmd_str = shlex.join(public_cmd)
    popen_extra: dict[str, Any] = {"env": env} if env is not None else {}

    if platform_paths.is_windows():
        wt_exe = platform_paths.find_windows_terminal()
        if wt_exe:
            wt_cmd = [wt_exe, "-w", "new", "new-tab", "--title", title, "-d", cwd_str, *cmd]
            escaped = [part.replace(";", r"\;") for part in wt_cmd]
            proc = subprocess.Popen(escaped, cwd=cwd_str, **popen_extra)
            return {"launched": True, "pid": proc.pid, "terminal": wt_exe, "command": public_cmd, "command_str": public_cmd_str}
        proc = subprocess.Popen(
            cmd,
            cwd=cwd_str,
            creationflags=getattr(subprocess, "CREATE_NEW_CONSOLE", 0),
            **popen_extra,
        )
        return {"launched": True, "pid": proc.pid, "terminal": "console", "command": public_cmd, "command_str": public_cmd_str}

    if platform_paths.is_macos():
        if _macos_env_requires_pty(cmd, env):
            raise RuntimeError(
                "macOS Terminal.app 无法安全传递代理或自定义环境变量（为避免代理密文进入命令行、AppleScript 或终端历史记录，已拒绝外部终端启动）。"
                "请改用内置 PTY 终端进行登录或接管。"
            )
        shell_cmd = f"cd {shlex.quote(cwd_str)} && {shlex.join(cmd)}"
        osa_escaped = shell_cmd.replace("\\", "\\\\").replace('"', '\\"')
        script = f'tell application "Terminal"\nactivate\ndo script "{osa_escaped}"\nend tell'
        proc = subprocess.run(
            ["osascript", "-e", script],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=15,
        )
        if proc.returncode != 0:
            detail = _redact_text((proc.stderr or proc.stdout or f"exit {proc.returncode}").strip())
            raise RuntimeError(f"无法启动 macOS Terminal.app：{detail}")
        return {"launched": True, "terminal": "Terminal.app", "command": public_cmd, "command_str": public_cmd_str}

    # Linux desktop terminal emulators when display server is available
    shell_cmd = f"cd {shlex.quote(cwd_str)} && {shlex.join(cmd)}"
    if os.environ.get("DISPLAY") or os.environ.get("WAYLAND_DISPLAY"):
        for term, build_args in (
            ("x-terminal-emulator", lambda: ["x-terminal-emulator", "-e", "/bin/sh", "-lc", shell_cmd]),
            ("gnome-terminal", lambda: ["gnome-terminal", "--", "/bin/sh", "-lc", shell_cmd]),
            ("konsole", lambda: ["konsole", "-e", "/bin/sh", "-lc", shell_cmd]),
            ("xfce4-terminal", lambda: ["xfce4-terminal", "-e", shell_cmd]),
            ("xterm", lambda: ["xterm", "-T", title, "-e", "/bin/sh", "-lc", shell_cmd]),
        ):
            term_bin = shutil_which(term)
            if term_bin:
                proc = subprocess.Popen(build_args(), cwd=cwd_str, start_new_session=True, **popen_extra)
                return {
                    "launched": True,
                    "pid": proc.pid,
                    "terminal": term_bin,
                    "command": public_cmd,
                    "command_str": public_cmd_str,
                }

    return {
        "launched": False,
        "terminal": "none",
        "command": public_cmd,
        "command_str": public_cmd_str,
        "reason": "未检测到可用的图形终端窗口，请复制命令并在终端中运行。",
    }


def shutil_which(name: str) -> str:
    import shutil
    return shutil.which(name) or ""
