"""Real PTY terminal sessions for embedded xterm.js tabs (ConPTY, POSIX PTY and WSL PTY)."""

from __future__ import annotations

import atexit
import base64
import ctypes
import json
import os
import re
import shutil
import subprocess
import sys
import threading
import time
from collections import deque
from pathlib import Path, PureWindowsPath
from typing import Any
from uuid import UUID, uuid4

import platform_paths
import gemini_session
import redaction
from backends import native as native_backend
import codex_runner
import wsl_agy_profiles as profiles

if os.name == "nt":
    from ctypes import wintypes

MAX_BUFFER_BYTES = 2 * 1024 * 1024
MAX_READ_CHUNK_BYTES = 128 * 1024
MAX_WRITE_BYTES = 64 * 1024
MAX_CLIPBOARD_TEXT_CHARS = 256 * 1024
MAX_SESSIONS = 16
COALESCE_WINDOW_SEC = 0.012
COALESCE_BYTES_TARGET = 32 * 1024

SPECIAL_SLOTS = frozenset({"agy1", "codex", "pwsh", "wsl-bash"})

_configured_proxy_bytes = redaction.configured_proxy_bytes
_StreamingByteRedactor = redaction.StreamingByteRedactor


# Runs inside Ubuntu WSL as the selected user, bridging stdin JSON frames (input/resize/kill)
# to a real Linux PTY master fd while streaming raw PTY bytes unbuffered to stdout.
_WSL_PTY_SHIM = r"""
import base64, errno, fcntl, json, os, pty, select, signal, struct, sys, termios

def set_winsize(fd, cols, rows):
    try:
        fcntl.ioctl(fd, termios.TIOCSWINSZ, struct.pack("HHHH", rows, cols, 0, 0))
    except OSError:
        pass

def main():
    if len(sys.argv) < 4:
        sys.exit(2)
    cols = max(20, min(400, int(sys.argv[1])))
    rows = max(5, min(160, int(sys.argv[2])))
    cmd = sys.argv[3:]

    pid, master_fd = pty.fork()
    if pid == 0:
        env = dict(os.environ)
        env["TERM"] = "xterm-256color"
        env["COLORTERM"] = "truecolor"
        env.setdefault("LANG", "C.UTF-8")
        env.setdefault("LC_ALL", "C.UTF-8")
        try:
            os.execvpe(cmd[0], cmd, env)
        except Exception as exc:
            try:
                os.write(2, f"exec failed: {exc}\r\n".encode("utf-8", "replace"))
            except OSError:
                pass
            os._exit(127)

    set_winsize(master_fd, cols, rows)
    stdin_fd = sys.stdin.fileno()
    stdout_fd = sys.stdout.fileno()
    for fd in (master_fd, stdin_fd):
        flags = fcntl.fcntl(fd, fcntl.F_GETFL)
        fcntl.fcntl(fd, fcntl.F_SETFL, flags | os.O_NONBLOCK)

    in_buf = bytearray()
    stdin_open = True
    master_open = True

    def kill_child():
        try:
            os.killpg(pid, signal.SIGTERM)
        except OSError:
            try:
                os.kill(pid, signal.SIGTERM)
            except OSError:
                pass

    def write_all(fd, data):
        view = memoryview(data)
        total = 0
        while total < len(view):
            try:
                n = os.write(fd, view[total:])
                if n <= 0:
                    break
                total += n
            except BlockingIOError:
                select.select([], [fd], [], 0.2)
            except OSError:
                break

    try:
        while master_open:
            rfds = [master_fd]
            if stdin_open:
                rfds.append(stdin_fd)
            try:
                ready, _, _ = select.select(rfds, [], [], 0.2)
            except InterruptedError:
                continue
            if master_fd in ready:
                try:
                    chunk = os.read(master_fd, 16384)
                except BlockingIOError:
                    chunk = b""
                except OSError as exc:
                    if exc.errno in (errno.EIO, errno.EBADF):
                        master_open = False
                        chunk = b""
                    else:
                        raise
                if not chunk and master_open:
                    if not ready:
                        pass
                    else:
                        # EOF on master PTY
                        try:
                            wpid, _ = os.waitpid(pid, os.WNOHANG)
                            if wpid == pid:
                                master_open = False
                        except ChildProcessError:
                            master_open = False
                elif chunk:
                    write_all(stdout_fd, chunk)
            if stdin_open and stdin_fd in ready:
                try:
                    raw = os.read(stdin_fd, 65536)
                except BlockingIOError:
                    raw = b""
                except OSError:
                    raw = b""
                    stdin_open = False
                if not raw:
                    stdin_open = False
                    kill_child()
                else:
                    in_buf.extend(raw)
                    while True:
                        nl = in_buf.find(b"\n")
                        if nl < 0:
                            break
                        line = bytes(in_buf[:nl])
                        del in_buf[:nl + 1]
                        if not line.strip():
                            continue
                        try:
                            msg = json.loads(line.decode("utf-8"))
                        except Exception:
                            continue
                        kind = msg.get("t")
                        if kind == "i":
                            try:
                                payload = base64.b64decode(msg.get("d") or "")
                            except Exception:
                                payload = b""
                            if payload:
                                write_all(master_fd, payload)
                        elif kind == "r":
                            try:
                                c = max(20, min(400, int(msg.get("c", cols))))
                                r = max(5, min(160, int(msg.get("r", rows))))
                                cols, rows = c, r
                                set_winsize(master_fd, cols, rows)
                                try:
                                    os.killpg(pid, signal.SIGWINCH)
                                except OSError:
                                    pass
                            except Exception:
                                pass
                        elif kind == "k":
                            kill_child()
            # Check child exit even when no data is arriving
            if master_open:
                try:
                    wpid, status = os.waitpid(pid, os.WNOHANG)
                    if wpid == pid:
                        # Drain any remaining bytes from master_fd
                        while True:
                            try:
                                tail = os.read(master_fd, 16384)
                                if not tail:
                                    break
                                write_all(stdout_fd, tail)
                            except (BlockingIOError, OSError):
                                break
                        code = os.waitstatus_to_exitcode(status) if hasattr(os, "waitstatus_to_exitcode") else 0
                        os._exit(code if code >= 0 else 128 + abs(code))
                except ChildProcessError:
                    master_open = False
    finally:
        try:
            os.close(master_fd)
        except OSError:
            pass
        try:
            _, status = os.waitpid(pid, 0)
            code = os.waitstatus_to_exitcode(status) if hasattr(os, "waitstatus_to_exitcode") else 0
            os._exit(code if code >= 0 else 128 + abs(code))
        except ChildProcessError:
            os._exit(0)

if __name__ == "__main__":
    main()
""".strip()


def resolve_terminal_transport(slot: str) -> str:
    if slot in SPECIAL_SLOTS:
        if slot == "wsl-bash":
            if not platform_paths.is_windows():
                raise ValueError(f"槽位 {slot} 仅支持 Windows WSL 环境。")
            return "wsl_pty"
        return "conpty" if platform_paths.is_windows() else "posix_pty"
    if isinstance(slot, str) and profiles.PROFILE_ID.fullmatch(slot):
        if not platform_paths.is_windows():
            raise ValueError(f"WSL 槽位 {slot} 仅支持 Windows 平台。")
        return "wsl_pty"
    raise ValueError(f"槽位 {slot} 暂不支持内嵌真终端，请使用外部终端接管或改用 WSL/AGY-1/Codex 槽位。")


def _windows_to_wsl_path(workdir: str) -> str:
    convert = getattr(profiles, "windows_to_wsl_path", None)
    if convert:
        return convert(workdir)
    path = PureWindowsPath(workdir)
    if path.is_absolute() and len(path.drive) == 2 and path.drive.endswith(":"):
        return "/".join(("/mnt", path.drive[0].lower(), *path.parts[1:]))
    if workdir.startswith("/") and not workdir.startswith("//"):
        return workdir
    raise ValueError("WSL 工作目录需要绝对路径。")


def _find_agy1_exe() -> str:
    found = native_backend.find_exe("agy1")
    if not found:
        raise RuntimeError("未找到官方 agy CLI，请先安装或登录 Antigravity CLI。")
    return found


def _find_pwsh_exe() -> str:
    if platform_paths.is_windows():
        return platform_paths.find_pwsh()
    env_shell = str(os.environ.get("SHELL") or "").strip()
    if env_shell and Path(env_shell).is_file() and os.access(env_shell, os.X_OK):
        return env_shell
    return shutil.which("zsh") or shutil.which("bash") or "/bin/sh"


def _build_native_command(
    slot: str,
    *,
    conversation_id: str = "",
    skip_permissions: bool = False,
    model: str = "",
    login: bool = False,
) -> list[str]:
    if slot == "agy1":
        exe = _find_agy1_exe()
        if login:
            if platform_paths.is_wsl():
                return [exe]
            cmd = [exe, "login"]
            if platform_paths.is_linux() and not (os.environ.get("DISPLAY") or os.environ.get("WAYLAND_DISPLAY")):
                cmd.append("--no-browser")
            return cmd
        cmd = [exe]
        if conversation_id:
            cmd.extend(["--conversation", conversation_id])
        policy = gemini_session.flags(model)
        if policy:
            cmd.extend(policy)
        elif skip_permissions:
            cmd.append("--dangerously-skip-permissions")
        if model:
            cmd.extend(["--model", model])
        return cmd
    if slot == "codex":
        exe = codex_runner.find_codex()
        if not exe:
            raise RuntimeError("未找到官方 Codex CLI。")
        if login:
            return [exe, "login"]
        if conversation_id:
            cid = str(UUID(conversation_id))
            cmd = [exe, "resume", *codex_runner.RECURSION_ARGS, "--sandbox", "workspace-write"]
            if skip_permissions:
                cmd.append("--full-auto")
            cmd.append(cid)
            return cmd
        cmd = [exe, *codex_runner.RECURSION_ARGS, "--sandbox", "workspace-write"]
        if skip_permissions:
            cmd.append("--full-auto")
        if model:
            cmd.extend(["-m", model])
        return cmd
    if slot == "pwsh":
        exe = _find_pwsh_exe()
        if platform_paths.is_windows():
            return [exe, "-NoLogo"]
        return [exe, "-l"]
    raise ValueError(f"未知本地终端槽位：{slot}")


def _build_wsl_command(
    slot: str,
    workdir: str,
    cols: int,
    rows: int,
    *,
    conversation_id: str = "",
    skip_permissions: bool = False,
    model: str = "",
    login: bool = False,
) -> list[str]:
    wsl_cwd = _windows_to_wsl_path(workdir)
    if slot == "wsl-bash":
        distro = profiles.resolve_distro()
        wsl_exe = getattr(profiles, "_wsl_exe", None)
        base = [wsl_exe() if callable(wsl_exe) else "wsl.exe", "--distribution", distro, "--cd", wsl_cwd, "--exec"]
        return [*base, "python3", "-u", "-c", _WSL_PTY_SHIM, str(cols), str(rows), "/bin/bash", "-l"]

    if login:
        agy_cmd = [profiles.SHARED_AGY]  # WSL AGY signs in on first interactive startup.
    else:
        agy_cmd = [profiles.SHARED_AGY]
        if conversation_id:
            agy_cmd.extend(["--conversation", conversation_id])
        policy = gemini_session.flags(model)
        if policy:
            agy_cmd.extend(policy)
        elif skip_permissions:
            agy_cmd.append("--dangerously-skip-permissions")
        if model:
            agy_cmd.extend(["--model", model])
    return profiles.command(
        slot,
        wsl_cwd,
        ["python3", "-u", "-c", _WSL_PTY_SHIM, str(cols), str(rows), *agy_cmd],
    )


if os.name == "nt":
    _kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)

    class _COORD(ctypes.Structure):
        _fields_ = [("X", wintypes.SHORT), ("Y", wintypes.SHORT)]

    class _STARTUPINFOW(ctypes.Structure):
        _fields_ = [
            ("cb", wintypes.DWORD),
            ("lpReserved", wintypes.LPWSTR),
            ("lpDesktop", wintypes.LPWSTR),
            ("lpTitle", wintypes.LPWSTR),
            ("dwX", wintypes.DWORD),
            ("dwY", wintypes.DWORD),
            ("dwXSize", wintypes.DWORD),
            ("dwYSize", wintypes.DWORD),
            ("dwXCountChars", wintypes.DWORD),
            ("dwYCountChars", wintypes.DWORD),
            ("dwFillAttribute", wintypes.DWORD),
            ("dwFlags", wintypes.DWORD),
            ("wShowWindow", wintypes.WORD),
            ("cbReserved2", wintypes.WORD),
            ("lpReserved2", ctypes.POINTER(ctypes.c_byte)),
            ("hStdInput", wintypes.HANDLE),
            ("hStdOutput", wintypes.HANDLE),
            ("hStdError", wintypes.HANDLE),
        ]

    class _STARTUPINFOEXW(ctypes.Structure):
        _fields_ = [
            ("StartupInfo", _STARTUPINFOW),
            ("lpAttributeList", ctypes.c_void_p),
        ]

    class _PROCESS_INFORMATION(ctypes.Structure):
        _fields_ = [
            ("hProcess", wintypes.HANDLE),
            ("hThread", wintypes.HANDLE),
            ("dwProcessId", wintypes.DWORD),
            ("dwThreadId", wintypes.DWORD),
        ]

    class _JOBOBJECT_BASIC_LIMIT_INFORMATION(ctypes.Structure):
        _fields_ = [
            ("PerProcessUserTimeLimit", ctypes.c_longlong),
            ("PerJobUserTimeLimit", ctypes.c_longlong),
            ("LimitFlags", wintypes.DWORD),
            ("MinimumWorkingSetSize", ctypes.c_size_t),
            ("MaximumWorkingSetSize", ctypes.c_size_t),
            ("ActiveProcessLimit", wintypes.DWORD),
            ("Affinity", ctypes.c_size_t),
            ("PriorityClass", wintypes.DWORD),
            ("SchedulingClass", wintypes.DWORD),
        ]

    class _IO_COUNTERS(ctypes.Structure):
        _fields_ = [
            ("ReadOperationCount", ctypes.c_ulonglong),
            ("WriteOperationCount", ctypes.c_ulonglong),
            ("OtherOperationCount", ctypes.c_ulonglong),
            ("ReadTransferCount", ctypes.c_ulonglong),
            ("WriteTransferCount", ctypes.c_ulonglong),
            ("OtherTransferCount", ctypes.c_ulonglong),
        ]

    class _JOBOBJECT_EXTENDED_LIMIT_INFORMATION(ctypes.Structure):
        _fields_ = [
            ("BasicLimitInformation", _JOBOBJECT_BASIC_LIMIT_INFORMATION),
            ("IoInfo", _IO_COUNTERS),
            ("ProcessMemoryLimit", ctypes.c_size_t),
            ("JobMemoryLimit", ctypes.c_size_t),
            ("PeakProcessMemoryUsed", ctypes.c_size_t),
            ("PeakJobMemoryUsed", ctypes.c_size_t),
        ]

    _HPCON = ctypes.c_void_p
    _PROC_THREAD_ATTRIBUTE_PSEUDOCONSOLE = 0x00020016
    _EXTENDED_STARTUPINFO_PRESENT = 0x00080000
    _CREATE_UNICODE_ENVIRONMENT = 0x00000400
    _STARTF_USESTDHANDLES = 0x00000100
    _JOB_OBJECT_EXTENDED_LIMIT_INFORMATION = 9
    _JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE = 0x00002000

    _kernel32.CreatePipe.argtypes = [
        ctypes.POINTER(wintypes.HANDLE),
        ctypes.POINTER(wintypes.HANDLE),
        ctypes.c_void_p,
        wintypes.DWORD,
    ]
    _kernel32.CreatePipe.restype = wintypes.BOOL

    _kernel32.CreatePseudoConsole.argtypes = [
        _COORD,
        wintypes.HANDLE,
        wintypes.HANDLE,
        wintypes.DWORD,
        ctypes.POINTER(_HPCON),
    ]
    _kernel32.CreatePseudoConsole.restype = ctypes.c_long

    _kernel32.ResizePseudoConsole.argtypes = [_HPCON, _COORD]
    _kernel32.ResizePseudoConsole.restype = ctypes.c_long

    _kernel32.ClosePseudoConsole.argtypes = [_HPCON]
    _kernel32.ClosePseudoConsole.restype = None

    _kernel32.InitializeProcThreadAttributeList.argtypes = [
        ctypes.c_void_p,
        wintypes.DWORD,
        wintypes.DWORD,
        ctypes.POINTER(ctypes.c_size_t),
    ]
    _kernel32.InitializeProcThreadAttributeList.restype = wintypes.BOOL

    _kernel32.UpdateProcThreadAttribute.argtypes = [
        ctypes.c_void_p,
        wintypes.DWORD,
        ctypes.c_size_t,
        ctypes.c_void_p,
        ctypes.c_size_t,
        ctypes.c_void_p,
        ctypes.c_void_p,
    ]
    _kernel32.UpdateProcThreadAttribute.restype = wintypes.BOOL

    _kernel32.DeleteProcThreadAttributeList.argtypes = [ctypes.c_void_p]
    _kernel32.DeleteProcThreadAttributeList.restype = None

    _kernel32.CreateProcessW.argtypes = [
        wintypes.LPCWSTR,
        wintypes.LPWSTR,
        ctypes.c_void_p,
        ctypes.c_void_p,
        wintypes.BOOL,
        wintypes.DWORD,
        ctypes.c_void_p,
        wintypes.LPCWSTR,
        ctypes.POINTER(_STARTUPINFOEXW),
        ctypes.POINTER(_PROCESS_INFORMATION),
    ]
    _kernel32.CreateProcessW.restype = wintypes.BOOL

    _kernel32.ReadFile.argtypes = [
        wintypes.HANDLE,
        ctypes.c_void_p,
        wintypes.DWORD,
        ctypes.POINTER(wintypes.DWORD),
        ctypes.c_void_p,
    ]
    _kernel32.ReadFile.restype = wintypes.BOOL

    _kernel32.WriteFile.argtypes = [
        wintypes.HANDLE,
        ctypes.c_void_p,
        wintypes.DWORD,
        ctypes.POINTER(wintypes.DWORD),
        ctypes.c_void_p,
    ]
    _kernel32.WriteFile.restype = wintypes.BOOL

    _kernel32.WaitForSingleObject.argtypes = [wintypes.HANDLE, wintypes.DWORD]
    _kernel32.WaitForSingleObject.restype = wintypes.DWORD

    _kernel32.GetExitCodeProcess.argtypes = [wintypes.HANDLE, ctypes.POINTER(wintypes.DWORD)]
    _kernel32.GetExitCodeProcess.restype = wintypes.BOOL

    _kernel32.TerminateProcess.argtypes = [wintypes.HANDLE, wintypes.UINT]
    _kernel32.TerminateProcess.restype = wintypes.BOOL

    _kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
    _kernel32.CloseHandle.restype = wintypes.BOOL

    _kernel32.CreateJobObjectW.argtypes = [ctypes.c_void_p, wintypes.LPCWSTR]
    _kernel32.CreateJobObjectW.restype = wintypes.HANDLE

    _kernel32.SetInformationJobObject.argtypes = [
        wintypes.HANDLE,
        ctypes.c_int,
        ctypes.c_void_p,
        wintypes.DWORD,
    ]
    _kernel32.SetInformationJobObject.restype = wintypes.BOOL

    _kernel32.AssignProcessToJobObject.argtypes = [wintypes.HANDLE, wintypes.HANDLE]
    _kernel32.AssignProcessToJobObject.restype = wintypes.BOOL

    _kernel32.GlobalLock.argtypes = [wintypes.HANDLE]
    _kernel32.GlobalLock.restype = ctypes.c_void_p

    _kernel32.GlobalUnlock.argtypes = [wintypes.HANDLE]
    _kernel32.GlobalUnlock.restype = wintypes.BOOL

    _kernel32.GlobalSize.argtypes = [wintypes.HANDLE]
    _kernel32.GlobalSize.restype = ctypes.c_size_t

    _user32 = ctypes.WinDLL("user32", use_last_error=True)
    _CF_BITMAP = 2
    _CF_DIB = 8
    _CF_UNICODETEXT = 13
    _CF_DIBV5 = 17

    _user32.OpenClipboard.argtypes = [wintypes.HWND]
    _user32.OpenClipboard.restype = wintypes.BOOL

    _user32.CloseClipboard.argtypes = []
    _user32.CloseClipboard.restype = wintypes.BOOL

    _user32.IsClipboardFormatAvailable.argtypes = [wintypes.UINT]
    _user32.IsClipboardFormatAvailable.restype = wintypes.BOOL

    _user32.GetClipboardData.argtypes = [wintypes.UINT]
    _user32.GetClipboardData.restype = wintypes.HANDLE

    _user32.RegisterClipboardFormatW.argtypes = [wintypes.LPCWSTR]
    _user32.RegisterClipboardFormatW.restype = wintypes.UINT

    _CF_PNG = int(_user32.RegisterClipboardFormatW("PNG") or 0)


def _build_windows_env_block(extra: dict[str, str]) -> ctypes.Array[ctypes.c_wchar]:
    merged = dict(os.environ)
    merged.update(extra)
    items = sorted(merged.items(), key=lambda kv: kv[0].upper())
    text = "".join(f"{k}={v}\0" for k, v in items) + "\0"
    return ctypes.create_unicode_buffer(text)


def _hval(handle: Any) -> int:
    if handle is None:
        return 0
    if hasattr(handle, "value"):
        return int(handle.value or 0)
    return int(handle)


class _WinConPtyProcess:
    """Zero-dependency Windows 10/11 ConPTY backend built on kernel32.CreatePseudoConsole."""

    def __init__(
        self,
        cmd: list[str],
        workdir: str,
        cols: int,
        rows: int,
        *,
        extra_env: dict[str, str] | None = None,
    ) -> None:
        if os.name != "nt":
            raise RuntimeError("ConPTY 仅适用于 Windows。")
        self._lock = threading.Lock()
        self._closed = False
        self._hpc = _HPCON()
        self._in_write = wintypes.HANDLE()
        self._out_read = wintypes.HANDLE()
        self._process = wintypes.HANDLE()
        self._job = wintypes.HANDLE()
        self.pid = 0

        in_read = wintypes.HANDLE()
        out_write = wintypes.HANDLE()
        attr_buf = None
        attr_initialized = False
        try:
            if not _kernel32.CreatePipe(ctypes.byref(in_read), ctypes.byref(self._in_write), None, 0):
                raise ctypes.WinError(ctypes.get_last_error())
            if not _kernel32.CreatePipe(ctypes.byref(self._out_read), ctypes.byref(out_write), None, 0):
                raise ctypes.WinError(ctypes.get_last_error())

            hr = _kernel32.CreatePseudoConsole(
                _COORD(cols, rows),
                in_read,
                out_write,
                0,
                ctypes.byref(self._hpc),
            )
            if hr != 0:
                raise OSError(f"CreatePseudoConsole failed: HRESULT 0x{hr & 0xFFFFFFFF:08X}")

            size = ctypes.c_size_t(0)
            _kernel32.InitializeProcThreadAttributeList(None, 1, 0, ctypes.byref(size))
            if size.value == 0:
                raise ctypes.WinError(ctypes.get_last_error())
            attr_buf = ctypes.create_string_buffer(size.value)
            if not _kernel32.InitializeProcThreadAttributeList(attr_buf, 1, 0, ctypes.byref(size)):
                raise ctypes.WinError(ctypes.get_last_error())
            attr_initialized = True

            # Microsoft docs: pass HPCON value directly as lpValue (not pointer to HPCON).
            if not _kernel32.UpdateProcThreadAttribute(
                attr_buf,
                0,
                _PROC_THREAD_ATTRIBUTE_PSEUDOCONSOLE,
                ctypes.c_void_p(self._hpc.value),
                ctypes.sizeof(wintypes.HANDLE),
                None,
                None,
            ):
                raise ctypes.WinError(ctypes.get_last_error())

            si = _STARTUPINFOEXW()
            si.StartupInfo.cb = ctypes.sizeof(_STARTUPINFOEXW)
            # Critical when parent is an MCP stdio server with redirected pipes:
            # clear standard handles so Windows binds the child strictly to ConPTY,
            # never leaking terminal bytes into the parent's JSON-RPC stdout pipe!
            si.StartupInfo.dwFlags = _STARTF_USESTDHANDLES
            si.StartupInfo.hStdInput = None
            si.StartupInfo.hStdOutput = None
            si.StartupInfo.hStdError = None
            si.lpAttributeList = ctypes.cast(attr_buf, ctypes.c_void_p)
            pi = _PROCESS_INFORMATION()

            cmdline = subprocess.list2cmdline(cmd)
            cmdline_buf = ctypes.create_unicode_buffer(cmdline)
            env_vars = {
                "TERM": "xterm-256color",
                "COLORTERM": "truecolor",
                "FORCE_COLOR": "1",
            }
            if extra_env:
                env_vars.update(extra_env)
            env_block = _build_windows_env_block(env_vars)

            ok = _kernel32.CreateProcessW(
                None,
                cmdline_buf,
                None,
                None,
                False,
                _EXTENDED_STARTUPINFO_PRESENT | _CREATE_UNICODE_ENVIRONMENT,
                ctypes.byref(env_block),
                workdir,
                ctypes.byref(si),
                ctypes.byref(pi),
            )
            if not ok:
                raise ctypes.WinError(ctypes.get_last_error())

            self._process = pi.hProcess
            self.pid = int(pi.dwProcessId)
            self._exit_code: int | None = None
            _kernel32.CloseHandle(pi.hThread)

            # Best-effort kill-on-close job so child trees clean up completely when tab closes.
            job = _kernel32.CreateJobObjectW(None, None)
            if job:
                info = _JOBOBJECT_EXTENDED_LIMIT_INFORMATION()
                info.BasicLimitInformation.LimitFlags = _JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
                if _kernel32.SetInformationJobObject(
                    job,
                    _JOB_OBJECT_EXTENDED_LIMIT_INFORMATION,
                    ctypes.byref(info),
                    ctypes.sizeof(info),
                ) and _kernel32.AssignProcessToJobObject(job, self._process):
                    self._job = job
                else:
                    _kernel32.CloseHandle(job)

            # Watch child process exit so ClosePseudoConsole triggers EOF on out_read cleanly.
            self._exit_watcher = threading.Thread(
                target=self._watch_child_exit,
                name=f"conpty-watch-{self.pid}",
                daemon=True,
            )
            self._exit_watcher.start()
        except Exception:
            self.close()
            raise
        finally:
            if attr_initialized and attr_buf is not None:
                _kernel32.DeleteProcThreadAttributeList(attr_buf)
            if _hval(in_read):
                _kernel32.CloseHandle(in_read)
            if _hval(out_write):
                _kernel32.CloseHandle(out_write)

    def read_chunk(self, max_bytes: int = 16384) -> bytes:
        handle = self._out_read
        if not _hval(handle):
            return b""
        buf = ctypes.create_string_buffer(max_bytes)
        nread = wintypes.DWORD(0)
        ok = _kernel32.ReadFile(handle, buf, max_bytes, ctypes.byref(nread), None)
        if not ok or nread.value == 0:
            return b""
        return buf.raw[: nread.value]

    def write(self, data: bytes) -> None:
        if not data:
            return
        with self._lock:
            if self._closed or not _hval(self._in_write):
                return
            view = memoryview(data)
            written_total = 0
            while written_total < len(view):
                chunk = bytes(view[written_total:])
                nw = wintypes.DWORD(0)
                ok = _kernel32.WriteFile(self._in_write, chunk, len(chunk), ctypes.byref(nw), None)
                if not ok or nw.value == 0:
                    break
                written_total += int(nw.value)

    def resize(self, cols: int, rows: int) -> None:
        with self._lock:
            if self._closed or not _hval(self._hpc):
                return
            _kernel32.ResizePseudoConsole(self._hpc, _COORD(cols, rows))

    def _watch_child_exit(self) -> None:
        proc = self._process
        if not _hval(proc):
            return
        _kernel32.WaitForSingleObject(proc, 0xFFFFFFFF)
        code = wintypes.DWORD(0)
        if _kernel32.GetExitCodeProcess(proc, ctypes.byref(code)):
            self._exit_code = int(code.value)
        # Brief grace period so conhost finishes writing final VT bytes before EOF.
        time.sleep(0.05)
        with self._lock:
            hpc = self._hpc
            self._hpc = _HPCON()
        if _hval(hpc):
            try:
                _kernel32.ClosePseudoConsole(hpc)
            except Exception:
                pass

    def wait_exit_code(self, timeout_ms: int = 1500) -> int | None:
        if self._exit_code is not None:
            return self._exit_code
        proc = self._process
        if not _hval(proc):
            return self._exit_code
        _kernel32.WaitForSingleObject(proc, timeout_ms)
        code = wintypes.DWORD(0)
        if _kernel32.GetExitCodeProcess(proc, ctypes.byref(code)):
            self._exit_code = int(code.value)
            return self._exit_code
        return None

    def close(self) -> None:
        with self._lock:
            if self._closed:
                return
            self._closed = True
            hpc = self._hpc
            self._hpc = _HPCON()
            proc = self._process
            self._process = wintypes.HANDLE()
            job = self._job
            self._job = wintypes.HANDLE()
            in_w = self._in_write
            self._in_write = wintypes.HANDLE()
            out_r = self._out_read
            self._out_read = wintypes.HANDLE()

        # ClosePseudoConsole first to signal EOF on out_read and tear down conhost cleanly.
        if _hval(hpc):
            try:
                _kernel32.ClosePseudoConsole(hpc)
            except Exception:
                pass
        if _hval(job):
            try:
                _kernel32.CloseHandle(job)
            except Exception:
                pass
        if _hval(proc):
            try:
                _kernel32.TerminateProcess(proc, 1)
            except Exception:
                pass
            try:
                _kernel32.CloseHandle(proc)
            except Exception:
                pass
        if _hval(in_w):
            try:
                _kernel32.CloseHandle(in_w)
            except Exception:
                pass
        if _hval(out_r):
            try:
                _kernel32.CloseHandle(out_r)
            except Exception:
                pass


class _WslPtyProcess:
    """Runs _WSL_PTY_SHIM inside Ubuntu WSL and speaks framed JSON stdin / raw PTY stdout."""

    def __init__(self, cmd: list[str], workdir: str) -> None:
        self._lock = threading.Lock()
        self._closed = False
        self._proc = subprocess.Popen(
            cmd,
            cwd=workdir if os.path.isdir(workdir) else None,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            bufsize=0,
            creationflags=(platform_paths.no_window_flags() | platform_paths.new_process_group_flags()),
        )
        self.pid = int(self._proc.pid or 0)

    def read_chunk(self, max_bytes: int = 16384) -> bytes:
        stream = self._proc.stdout
        if stream is None:
            return b""
        try:
            return stream.read1(max_bytes) if hasattr(stream, "read1") else stream.read(max_bytes)
        except Exception:
            return b""

    def _send_frame(self, payload: dict[str, Any]) -> None:
        raw = (json.dumps(payload, separators=(",", ":")) + "\n").encode("utf-8")
        with self._lock:
            if self._closed or self._proc.stdin is None:
                return
            try:
                self._proc.stdin.write(raw)
                self._proc.stdin.flush()
            except OSError:
                pass

    def write(self, data: bytes) -> None:
        if not data:
            return
        self._send_frame({"t": "i", "d": base64.b64encode(data).decode("ascii")})

    def resize(self, cols: int, rows: int) -> None:
        self._send_frame({"t": "r", "c": int(cols), "r": int(rows)})

    def wait_exit_code(self, timeout_ms: int = 1500) -> int | None:
        try:
            return int(self._proc.wait(timeout=timeout_ms / 1000.0))
        except Exception:
            return self._proc.poll()

    def close(self) -> None:
        with self._lock:
            if self._closed:
                return
            self._closed = True
            stdin = self._proc.stdin
        if stdin is not None:
            try:
                stdin.write(b'{"t":"k"}\n')
                stdin.flush()
            except OSError:
                pass
            try:
                stdin.close()
            except OSError:
                pass
        try:
            self._proc.terminate()
        except OSError:
            pass
        try:
            self._proc.wait(timeout=1.0)
        except Exception:
            try:
                self._proc.kill()
            except OSError:
                pass
        if self._proc.stdout is not None:
            try:
                self._proc.stdout.close()
            except OSError:
                pass


class _PosixPtyProcess:
    """Native POSIX pty backend when running circuit_mcp on macOS/Linux/WSL."""

    def __init__(
        self,
        cmd: list[str],
        workdir: str,
        cols: int,
        rows: int,
        *,
        on_close: Any = None,
        extra_env: dict[str, str] | None = None,
    ) -> None:
        import fcntl
        import pty
        import signal
        import struct
        import termios

        self._lock = threading.Lock()
        self._closed = False
        self._on_close = on_close
        self._fcntl = fcntl
        self._termios = termios
        self._struct = struct
        self._signal = signal

        pid, master_fd = pty.fork()
        if pid == 0:
            try:
                if workdir and os.path.isdir(workdir):
                    os.chdir(workdir)
                env = dict(os.environ)
                if extra_env:
                    env.update(extra_env)
                env["TERM"] = "xterm-256color"
                env["COLORTERM"] = "truecolor"
                os.execvpe(cmd[0], cmd, env)
            except BaseException as exc:
                try:
                    os.write(2, f"PTY exec failed ({cmd[0]}): {exc}\n".encode("utf-8", errors="replace"))
                except OSError:
                    pass
                os._exit(127)
        self.pid = int(pid)
        self._master_fd = master_fd
        self.resize(cols, rows)

    def read_chunk(self, max_bytes: int = 16384) -> bytes:
        try:
            return os.read(self._master_fd, max_bytes)
        except OSError:
            return b""

    def write(self, data: bytes) -> None:
        if not data:
            return
        with self._lock:
            if self._closed:
                return
            try:
                os.write(self._master_fd, data)
            except OSError:
                pass

    def resize(self, cols: int, rows: int) -> None:
        with self._lock:
            if self._closed:
                return
            try:
                self._fcntl.ioctl(
                    self._master_fd,
                    self._termios.TIOCSWINSZ,
                    self._struct.pack("HHHH", rows, cols, 0, 0),
                )
                os.killpg(self.pid, self._signal.SIGWINCH)
            except OSError:
                pass

    def wait_exit_code(self, timeout_ms: int = 1500) -> int | None:
        deadline = time.monotonic() + timeout_ms / 1000.0
        while time.monotonic() < deadline:
            try:
                wpid, status = os.waitpid(self.pid, os.WNOHANG)
                if wpid == self.pid:
                    return os.waitstatus_to_exitcode(status) if hasattr(os, "waitstatus_to_exitcode") else 0
            except ChildProcessError:
                return 0
            time.sleep(0.02)
        return None

    def close(self) -> None:
        with self._lock:
            if self._closed:
                return
            self._closed = True
            fd = self._master_fd
            self._master_fd = -1
            on_close = self._on_close
            self._on_close = None
        if callable(on_close):
            try:
                on_close()
            except Exception:
                pass
        try:
            os.killpg(self.pid, self._signal.SIGTERM)
        except OSError:
            pass
        if fd >= 0:
            try:
                os.close(fd)
            except OSError:
                pass
        deadline = time.monotonic() + 0.5
        while time.monotonic() < deadline:
            try:
                wpid, _ = os.waitpid(self.pid, os.WNOHANG)
                if wpid == self.pid:
                    break
            except ChildProcessError:
                break
            time.sleep(0.02)
        else:
            try:
                os.killpg(self.pid, self._signal.SIGKILL)
                os.waitpid(self.pid, os.WNOHANG)
            except OSError:
                pass


_DEC_MODE_RE = re.compile(rb"\x1b\[\?([0-9;]+)([hl])")
_TRACKED_DEC_MODES = frozenset({1, 25, 47, 1000, 1002, 1003, 1006, 1047, 1049, 2004})


def _update_dec_modes(modes: dict[int, bool], data: bytes) -> None:
    if b"\x1b[?" not in data:
        return
    for match in _DEC_MODE_RE.finditer(data):
        enabled = match.group(2) == b"h"
        for raw_num in match.group(1).split(b";"):
            if raw_num.isdigit():
                num = int(raw_num)
                if num in _TRACKED_DEC_MODES:
                    modes[num] = enabled


def _encode_dec_modes(modes: dict[int, bool]) -> bytes:
    parts: list[bytes] = []
    # Emit alt-screen before cursor/mouse/paste modes so TUI state matches the tail.
    for num in (1049, 1047, 47, 1, 25, 1000, 1002, 1003, 1006, 2004):
        state = modes.get(num)
        if state is None:
            continue
        if num == 25 and not state:
            parts.append(b"\x1b[?25l")
        elif num != 25 and state:
            parts.append(f"\x1b[?{num}h".encode("ascii"))
    return b"".join(parts)


def _align_tail_start(part: bytes) -> tuple[bytes, bytes]:
    """Trim leading partial ANSI/OSC/line fragment; return (skipped_prefix, aligned_tail)."""
    if not part:
        return b"", b""
    head = part[:16384]
    # Prefer clean full-frame or synchronized-update markers over plain line breaks.
    for marker in (b"\x1b[?2026h", b"\x1b[2J", b"\x1b[H"):
        pos = head.find(marker)
        if pos != -1:
            return part[:pos], part[pos:]
    # Skip past any dangling string terminator (BEL or ST) before choosing a newline.
    scan_from = 0
    for term_bytes, start_bytes in ((b"\x07", b"\x1b]"), (b"\x1b\\", b"\x1bP")):
        tpos = head.find(term_bytes)
        if tpos != -1:
            spos = head.find(start_bytes)
            if spos == -1 or tpos < spos:
                scan_from = max(scan_from, tpos + len(term_bytes))
    for marker in (b"\r\n", b"\n"):
        pos = head.find(marker, scan_from)
        if pos != -1:
            cut = pos + len(marker)
            return part[:cut], part[cut:]
    if scan_from > 0:
        return part[:scan_from], part[scan_from:]
    return b"", part


class PtyTerminalSession:
    """Single live PTY session with ring-buffered output chunks and long-poll notifications."""

    def __init__(
        self,
        *,
        slot: str,
        workdir: str,
        cols: int = 110,
        rows: int = 32,
        conversation_id: str = "",
        skip_permissions: bool = False,
        model: str = "",
        title: str = "",
        login: bool = False,
    ) -> None:
        self.term_id = "term-" + uuid4().hex[:12]
        self.slot = slot
        self.workdir = workdir
        self.cols = max(20, min(400, int(cols)))
        self.rows = max(5, min(160, int(rows)))
        self.conversation_id = conversation_id
        self.skip_permissions = bool(skip_permissions)
        self.model = model
        self.title = title or ""
        self.login = bool(login)
        self.transport = resolve_terminal_transport(slot)
        self.created_at = time.time()
        self.state = "starting"
        self.exit_code: int | None = None
        self.error = ""
        self.pid = 0

        self._cond = threading.Condition()
        self._resize_lock = threading.Lock()
        self._chunks: deque[tuple[int, bytes, int, int]] = deque()
        self._evicted_dec_modes: dict[int, bool] = {}
        self._buffered_bytes = 0
        self._last_seq = 0
        self._first_seq = 1
        self._backend: Any = None
        self._closed = False
        self._redactor = _StreamingByteRedactor(_configured_proxy_bytes())

        try:
            if self.transport == "wsl_pty":
                cmd = _build_wsl_command(
                    slot,
                    workdir,
                    self.cols,
                    self.rows,
                    conversation_id=conversation_id,
                    skip_permissions=self.skip_permissions,
                    model=model,
                    login=self.login,
                )
                self._backend = _WslPtyProcess(cmd, workdir)
            elif self.transport == "conpty":
                cmd = _build_native_command(
                    slot,
                    conversation_id=conversation_id,
                    skip_permissions=self.skip_permissions,
                    model=model,
                    login=self.login,
                )
                self._backend = _WinConPtyProcess(cmd, workdir, self.cols, self.rows)
            else:
                cmd = _build_native_command(
                    slot,
                    conversation_id=conversation_id,
                    skip_permissions=self.skip_permissions,
                    model=model,
                    login=self.login,
                )
                self._backend = _PosixPtyProcess(cmd, workdir, self.cols, self.rows)
            self.pid = int(getattr(self._backend, "pid", 0) or 0)
            self.state = "running"
        except Exception as exc:
            safe_msg = redaction.redact_text(str(exc))
            self.state = "error"
            self.error = safe_msg
            if safe_msg != str(exc):
                if isinstance(exc, ValueError):
                    raise ValueError(safe_msg) from None
                raise RuntimeError(safe_msg) from None
            raise

        self._reader = threading.Thread(
            target=self._read_loop,
            name=f"pty-read-{self.term_id}",
            daemon=True,
        )
        self._reader.start()

    def _append_bytes(self, data: bytes) -> None:
        if not data:
            return
        with self._cond:
            self._last_seq += 1
            self._chunks.append((self._last_seq, data, self.cols, self.rows))
            self._buffered_bytes += len(data)
            while self._buffered_bytes > MAX_BUFFER_BYTES and len(self._chunks) > 1:
                _, evicted, _, _ = self._chunks.popleft()
                _update_dec_modes(self._evicted_dec_modes, evicted)
                self._buffered_bytes -= len(evicted)
            if self._chunks:
                self._first_seq = self._chunks[0][0]
            self._cond.notify_all()

    def _read_loop(self) -> None:
        backend = self._backend
        try:
            while not self._closed:
                chunk = backend.read_chunk(16384)
                if not chunk:
                    break
                cleaned = self._redactor.feed(chunk)
                if cleaned:
                    self._append_bytes(cleaned)
        except Exception as exc:
            with self._cond:
                if not self._closed:
                    self.error = redaction.redact_text(str(exc))
        finally:
            tail = self._redactor.flush()
            if tail:
                self._append_bytes(tail)
            code = None
            try:
                code = backend.wait_exit_code(timeout_ms=1000)
            except Exception:
                pass
            with self._cond:
                if self.exit_code is None and code is not None:
                    self.exit_code = int(code)
                if self.state != "closed":
                    self.state = "exited"
                self._cond.notify_all()

    def summary(self) -> dict[str, Any]:
        with self._cond:
            return {
                "term_id": self.term_id,
                "slot": self.slot,
                "workdir": self.workdir,
                "transport": self.transport,
                "state": self.state,
                "exit_code": self.exit_code,
                "error": self.error,
                "cols": self.cols,
                "rows": self.rows,
                "pid": self.pid,
                "conversation_id": self.conversation_id,
                "skip_permissions": self.skip_permissions,
                "model": self.model,
                "title": self.title,
                "login": self.login,
                "last_seq": self._last_seq,
                "created_at": self.created_at,
            }

    def read(self, after_seq: int = 0, wait_ms: int = 0, tail_bytes: int = 0) -> dict[str, Any]:
        after_seq = max(0, int(after_seq))
        wait_sec = max(0.0, min(1.5, int(wait_ms) / 1000.0))
        tail_limit = max(0, min(MAX_BUFFER_BYTES, int(tail_bytes or 0)))
        deadline = time.monotonic() + wait_sec

        with self._cond:
            while self._last_seq <= after_seq and self.state == "running" and not self._closed:
                rem = deadline - time.monotonic()
                if rem <= 0:
                    break
                self._cond.wait(timeout=rem)

            # Brief frame-coalescing window so rapid TUI redraw bursts land together smoothly.
            if self._last_seq > after_seq and self.state == "running" and not self._closed and wait_sec > 0:
                pending = sum(len(b) for seq, b, _, _ in self._chunks if seq > after_seq)
                if pending < COALESCE_BYTES_TARGET:
                    self._cond.wait(timeout=COALESCE_WINDOW_SEC)

            dropped = bool(self._chunks and after_seq > 0 and after_seq + 1 < self._first_seq)
            tail_truncated = False
            out = bytearray()
            # Byte offsets refer to the returned payload, including any tail alignment.
            sizes: list[tuple[int, int, int]] = []

            def append_output(data: bytes, cols: int, rows: int) -> None:
                if data and (not sizes or sizes[-1][1:] != (cols, rows)):
                    sizes.append((len(out), cols, rows))
                out.extend(data)

            next_seq = after_seq
            has_more = False

            if after_seq == 0 and tail_limit > 0 and self._chunks:
                chunks_list = list(self._chunks)
                # Fast-attach mode: collect only the newest tail window so mobile/remote
                # clients land at the bottom immediately instead of replaying megabytes of TUI history.
                start_idx = len(chunks_list)
                acc = 0
                for idx in range(len(chunks_list) - 1, -1, -1):
                    c_len = len(chunks_list[idx][1])
                    if start_idx < len(chunks_list) and acc + c_len > tail_limit:
                        break
                    acc += c_len
                    start_idx = idx
                    if acc >= tail_limit:
                        break
                if start_idx > 0:
                    tail_truncated = True
                for seq, chunk, cols, rows in chunks_list[start_idx:]:
                    part = chunk
                    full_prefix_skipped = b""
                    if not out and len(part) > tail_limit:
                        tail_truncated = True
                        split_at = len(part) - tail_limit
                        full_prefix_skipped = part[:split_at]
                        part = part[split_at:]
                        # Skip leading UTF-8 continuation bytes if sliced inside a multi-byte char.
                        cut = 0
                        while cut < len(part) and (part[cut] & 0xC0) == 0x80:
                            cut += 1
                        if cut:
                            full_prefix_skipped += part[:cut]
                            part = part[cut:]
                    if not out and tail_truncated and part:
                        # Compute active DEC private modes before the aligned tail and strip
                        # any partial escape/line fragment so replay never leaks or swallows text.
                        modes = dict(self._evicted_dec_modes)
                        for _, prev_chunk, _, _ in chunks_list[:start_idx]:
                            _update_dec_modes(modes, prev_chunk)
                        if full_prefix_skipped:
                            _update_dec_modes(modes, full_prefix_skipped)
                        skipped, aligned_part = _align_tail_start(part)
                        if skipped:
                            _update_dec_modes(modes, skipped)
                        part = _encode_dec_modes(modes) + b"\x1b\\\x1b[0m" + aligned_part
                    if out and len(out) + len(part) > MAX_READ_CHUNK_BYTES:
                        has_more = True
                        break
                    append_output(part, cols, rows)
                    next_seq = seq
            else:
                for seq, chunk, cols, rows in self._chunks:
                    if seq <= after_seq:
                        continue
                    if out and len(out) + len(chunk) > MAX_READ_CHUNK_BYTES:
                        has_more = True
                        break
                    append_output(chunk, cols, rows)
                    next_seq = seq

            snap = {
                "term_id": self.term_id,
                "slot": self.slot,
                "workdir": self.workdir,
                "transport": self.transport,
                "state": self.state,
                "exit_code": self.exit_code,
                "error": self.error,
                "cols": self.cols,
                "rows": self.rows,
                "conversation_id": self.conversation_id,
                "title": self.title,
                "data_b64": base64.b64encode(bytes(out)).decode("ascii") if out else "",
                "output_sizes": sizes,
                "next_seq": next_seq,
                "last_seq": self._last_seq,
                "dropped": dropped,
                "tail_truncated": tail_truncated,
                "has_more": has_more,
            }
        return snap

    def write(self, data: bytes) -> None:
        if len(data) > MAX_WRITE_BYTES:
            raise ValueError(f"终端写入超出单次上限（{MAX_WRITE_BYTES} 字节）。")
        if self._closed or self.state != "running":
            return
        self._backend.write(data)

    def resize(self, cols: int, rows: int) -> dict[str, Any]:
        cols = max(20, min(400, int(cols)))
        rows = max(5, min(160, int(rows)))
        # Keep backend I/O outside self._cond so read() / _append_bytes() never stall on pipe writes.
        with self._resize_lock:
            with self._cond:
                if (cols, rows) == (self.cols, self.rows):
                    return self.summary()
                active = not self._closed and self.state == "running"
                backend = self._backend
                self.cols, self.rows = cols, rows
            if active and backend is not None:
                backend.resize(cols, rows)
        return self.summary()

    def close(self) -> dict[str, Any]:
        with self._cond:
            self._closed = True
            self.state = "closed"
            self._cond.notify_all()
        try:
            if self._backend is not None:
                self._backend.close()
        except Exception:
            pass
        return self.summary()


class PtyTerminalManager:
    def __init__(self) -> None:
        self._lock = threading.RLock()
        self._sessions: dict[str, PtyTerminalSession] = {}

    def open_session(
        self,
        *,
        slot: str,
        workdir: str,
        cols: int = 110,
        rows: int = 32,
        conversation_id: str = "",
        skip_permissions: bool = False,
        model: str = "",
        title: str = "",
        login: bool = False,
    ) -> dict[str, Any]:
        with self._lock:
            live = [s for s in self._sessions.values() if s.state in ("starting", "running")]
            if len(live) >= MAX_SESSIONS:
                raise ValueError(f"同时打开的内嵌终端已达上限（{MAX_SESSIONS} 个），请先关闭不用的标签。")
        session = PtyTerminalSession(
            slot=slot,
            workdir=workdir,
            cols=cols,
            rows=rows,
            conversation_id=conversation_id,
            skip_permissions=skip_permissions,
            model=model,
            title=title,
            login=login,
        )
        with self._lock:
            self._sessions[session.term_id] = session
        return session.summary()

    def _get(self, term_id: str) -> PtyTerminalSession:
        with self._lock:
            session = self._sessions.get(term_id)
        if session is None:
            raise ValueError(f"终端会话 {term_id} 不存在或已关闭。")
        return session

    def list_sessions(self) -> dict[str, Any]:
        with self._lock:
            items = [s.summary() for s in self._sessions.values() if s.state != "closed"]
        items.sort(key=lambda item: item["created_at"])
        return {"sessions": items}

    def read_output(self, term_id: str, *, after_seq: int = 0, wait_ms: int = 0, tail_bytes: int = 0) -> dict[str, Any]:
        return self._get(term_id).read(after_seq=after_seq, wait_ms=wait_ms, tail_bytes=tail_bytes)

    def write_input(self, term_id: str, data: bytes) -> dict[str, Any]:
        session = self._get(term_id)
        session.write(data)
        return {"ok": True, "term_id": term_id, "bytes": len(data)}

    def resize_session(self, term_id: str, *, cols: int, rows: int) -> dict[str, Any]:
        return self._get(term_id).resize(cols, rows)

    def close_session(self, term_id: str) -> dict[str, Any]:
        with self._lock:
            session = self._sessions.pop(term_id, None)
        if session is None:
            return {"term_id": term_id, "state": "closed"}
        return session.close()

    def has_running_slot(self, slot: str) -> bool:
        with self._lock:
            return any(s.slot == slot and s.state in ("starting", "running") for s in self._sessions.values())

    def close_slot_sessions(self, slot: str) -> None:
        with self._lock:
            targets = [s for s in self._sessions.values() if s.slot == slot]
            for s in targets:
                self._sessions.pop(s.term_id, None)
        for s in targets:
            try:
                s.close()
            except Exception:
                pass

    def close_all(self) -> None:
        with self._lock:
            targets = list(self._sessions.values())
            self._sessions.clear()
        for s in targets:
            try:
                s.close()
            except Exception:
                pass


def _read_windows_clipboard() -> dict[str, Any]:
    opened = False
    for _ in range(6):
        if _user32.OpenClipboard(None):
            opened = True
            break
        time.sleep(0.015)
    if not opened:
        return {
            "ok": False,
            "kind": "empty",
            "text": "",
            "has_image": False,
            "source": "win32",
            "error": "剪贴板正被其他程序占用，请重试。",
        }
    try:
        has_image = bool(
            _user32.IsClipboardFormatAvailable(_CF_DIB)
            or _user32.IsClipboardFormatAvailable(_CF_DIBV5)
            or _user32.IsClipboardFormatAvailable(_CF_BITMAP)
            or (_CF_PNG and _user32.IsClipboardFormatAvailable(_CF_PNG))
        )
        text = ""
        if _user32.IsClipboardFormatAvailable(_CF_UNICODETEXT):
            handle = _user32.GetClipboardData(_CF_UNICODETEXT)
            if _hval(handle):
                byte_len = int(_kernel32.GlobalSize(handle) or 0)
                ptr = _kernel32.GlobalLock(handle)
                if ptr:
                    try:
                        if byte_len >= 2:
                            max_chars = min(byte_len // 2, MAX_CLIPBOARD_TEXT_CHARS + 1)
                            raw = ctypes.wstring_at(ptr, max_chars)
                            nul = raw.find("\x00")
                            if nul >= 0:
                                raw = raw[:nul]
                        else:
                            raw = ctypes.wstring_at(ptr)
                        text = raw[:MAX_CLIPBOARD_TEXT_CHARS]
                    finally:
                        _kernel32.GlobalUnlock(handle)
        if text:
            kind = "text"
        elif has_image:
            kind = "image"
        else:
            kind = "empty"
        return {
            "ok": True,
            "kind": kind,
            "text": text,
            "has_image": has_image,
            "source": "win32",
        }
    finally:
        _user32.CloseClipboard()


def _run_clip_cmd(cmd: list[str], timeout: float = 1.5) -> tuple[int, bytes]:
    try:
        proc = subprocess.run(
            cmd,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            timeout=timeout,
            check=False,
        )
        return int(proc.returncode), proc.stdout or b""
    except Exception:
        return 1, b""


def _read_posix_clipboard() -> dict[str, Any]:
    if os.environ.get("WAYLAND_DISPLAY") and shutil.which("wl-paste"):
        rc_list, out_list = _run_clip_cmd(["wl-paste", "--list-types"])
        mimes = [line.strip().lower() for line in out_list.decode("utf-8", "replace").splitlines() if line.strip()] if rc_list == 0 else []
        has_image = any(m.startswith("image/") for m in mimes)
        has_text = any(m.startswith("text/plain") or m in ("utf8_string", "string", "text") for m in mimes)
        text = ""
        if has_text or not mimes:
            rc_txt, out_txt = _run_clip_cmd(["wl-paste", "--no-newline"])
            if rc_txt == 0 and out_txt:
                text = out_txt.decode("utf-8", "replace")[:MAX_CLIPBOARD_TEXT_CHARS]
        kind = "text" if text else ("image" if has_image else "empty")
        return {"ok": True, "kind": kind, "text": text, "has_image": has_image, "source": "wl-paste"}

    if os.environ.get("DISPLAY") and shutil.which("xclip"):
        rc_list, out_list = _run_clip_cmd(["xclip", "-selection", "clipboard", "-t", "TARGETS", "-o"])
        mimes = [line.strip().lower() for line in out_list.decode("utf-8", "replace").splitlines() if line.strip()] if rc_list == 0 else []
        has_image = any(m.startswith("image/") for m in mimes)
        has_text = any(m.startswith("text/plain") or m in ("utf8_string", "string", "text") for m in mimes)
        text = ""
        if has_text or not mimes:
            rc_txt, out_txt = _run_clip_cmd(["xclip", "-selection", "clipboard", "-o", "-t", "UTF8_STRING"])
            if rc_txt != 0:
                rc_txt, out_txt = _run_clip_cmd(["xclip", "-selection", "clipboard", "-o"])
            if rc_txt == 0 and out_txt:
                text = out_txt.decode("utf-8", "replace")[:MAX_CLIPBOARD_TEXT_CHARS]
        kind = "text" if text else ("image" if has_image else "empty")
        return {"ok": True, "kind": kind, "text": text, "has_image": has_image, "source": "xclip"}

    if shutil.which("pbpaste"):
        rc_txt, out_txt = _run_clip_cmd(["pbpaste"])
        text = out_txt.decode("utf-8", "replace")[:MAX_CLIPBOARD_TEXT_CHARS] if rc_txt == 0 else ""
        return {"ok": True, "kind": "text" if text else "empty", "text": text, "has_image": False, "source": "pbpaste"}

    return {
        "ok": False,
        "kind": "empty",
        "text": "",
        "has_image": False,
        "source": "none",
        "error": "未找到可用的剪贴板读取工具。",
    }


def read_host_clipboard() -> dict[str, Any]:
    """Read host clipboard text/image status so sandboxed MCP iframes can paste reliably."""
    if os.name == "nt":
        return _read_windows_clipboard()
    return _read_posix_clipboard()


TERM_MANAGER = PtyTerminalManager()
atexit.register(TERM_MANAGER.close_all)
