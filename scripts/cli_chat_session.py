"""Persistent ACP sessions and stream-json chat across native, Windows and WSL backends."""

from __future__ import annotations

import atexit
import copy
import json
import math
import os
import re
import queue
import signal
import subprocess
import threading
import time
from collections import deque
from concurrent.futures import Future, TimeoutError as FutureTimeout
from pathlib import Path, PureWindowsPath
from uuid import uuid4

import platform_paths
import gemini_session
from backends import native as native_backend, windows as windows_backend
import wsl_agy_profiles as profiles
import project_bridge


CHAT_MODES = ("auto", "accept-edits", "plan")
CHAT_EFFORTS = ("low", "medium", "high", "xhigh", "max")

def resolve_transport(slot: str) -> str:
    if slot in ("agy2", "agy3", "agy4"):
        return "stream_json"
    if slot == "agy1":
        return "acp"
    if isinstance(slot, str) and profiles.PROFILE_ID.fullmatch(slot):
        return "acp"
    raise ValueError("未知 AGY 对话槽位")


def windows_to_wsl_path(workdir: str) -> str:
    convert = getattr(profiles, "windows_to_wsl_path", None)
    if convert:
        return convert(workdir)
    path = PureWindowsPath(workdir)
    if path.is_absolute() and len(path.drive) == 2 and path.drive.endswith(":"):
        return "/".join(("/mnt", path.drive[0].lower(), *path.parts[1:]))
    if workdir.startswith("/") and not workdir.startswith("//"):
        return workdir
    raise ValueError("WSL 工作目录需要绝对路径")


def _launch(slot, workdir, exe, *, skip_permissions=False, policy=()):
    if slot == "agy1":
        binary = (exe or "").strip() or native_backend.find_exe("agy1") or "agy"
        cmd = native_backend.acp_command(binary, skip_permissions=skip_permissions)
    elif slot in ("agy2", "agy3", "agy4"):
        cmd = windows_backend.acp_command(slot, workdir, skip_permissions=skip_permissions)
    else:
        build = getattr(profiles, "acp_command", None)
        cwd = windows_to_wsl_path(workdir)
        if build:
            try:
                cmd = build(slot, cwd, skip_permissions=skip_permissions)
            except TypeError:
                cmd = build(slot, cwd)
                if skip_permissions and "--dangerously-skip-permissions" not in cmd:
                    cmd = [*cmd, "--dangerously-skip-permissions"]
        else:
            extra = ["--dangerously-skip-permissions"] if skip_permissions else []
            cmd = profiles.command(slot, cwd, [profiles.SHARED_AGY, "acp", "--stdio", *extra])
    if policy:
        # Global CLI flags must precede the acp subcommand, including under wsl.exe.
        pos = len(cmd) - 1 - cmd[::-1].index("acp")
        cmd[pos:pos] = policy
    popen_kw: dict = {
        "cwd": workdir,
        "stdin": subprocess.PIPE,
        "stdout": subprocess.PIPE,
        "stderr": subprocess.DEVNULL,
        "text": True,
        "encoding": "utf-8",
        "bufsize": 1,
        "start_new_session": os.name != "nt",
        "creationflags": (platform_paths.no_window_flags() | platform_paths.new_process_group_flags()),
    }
    proc = subprocess.Popen(cmd, **popen_kw)
    return proc


def _id(prefix):
    return prefix + "-" + uuid4().hex


LOCATION_ERROR = "User location is not supported for the API use"


def _has_location_error(value):
    return LOCATION_ERROR.lower() in str(value or "").lower()


def _usage_fields(usage):
    if not isinstance(usage, dict):
        return {}
    aliases = {
        "used": ("used", "context_tokens", "contextTokens"),
        "size": ("size", "context_size", "context_limit", "contextWindow", "contextLimit"),
        "input_tokens": ("input_tokens", "inputTokens", "prompt_tokens", "promptTokens"),
        "output_tokens": ("output_tokens", "outputTokens", "completion_tokens"),
        "cache_hit_rate": ("cache_hit_rate", "cacheHitRate"),
        "tok_per_sec": ("tok_per_sec", "speed"),
    }
    result = {}
    for field, keys in aliases.items():
        for key in keys:
            value = usage.get(key)
            if type(value) in (int, float) and math.isfinite(value) and value >= 0:
                result[field] = value
                break
    return result


def _command_list(update):
    commands = update.get("availableCommands")
    if not isinstance(commands, list):
        return None
    return [
        {"name": entry["name"].lstrip("/"), "description": str(entry.get("description") or "")[:200]}
        for entry in commands[:100]
        if isinstance(entry, dict) and isinstance(entry.get("name"), str)
        and re.fullmatch(r"/?[A-Za-z0-9_:-]{1,64}", entry["name"])
    ]


def _session_config(frame):
    if not isinstance(frame, dict):
        return None
    options = frame.get("configOptions")
    legacy = (("model", "models", "availableModels", "currentModelId"),
              ("mode", "modes", "availableModes", "currentModeId"))
    if not isinstance(options, list) and not any(key in frame for _, key, _, _ in legacy):
        return None
    parsed = {}
    for entry in (options[:24] if isinstance(options, list) else []):
        if not isinstance(entry, dict) or entry.get("type") != "select":
            continue
        category = entry.get("category")
        config_id = entry.get("id") or entry.get("configId")
        if category not in ("model", "mode", "thought_level") or not isinstance(config_id, str) or not config_id:
            continue
        choices = {}
        values = entry.get("options")
        for option in (values[:150] if isinstance(values, list) else []):
            if not isinstance(option, dict):
                continue
            group = option.get("options")
            for item in (group[:150] if isinstance(group, list) else [option]):
                if not isinstance(item, dict) or not isinstance(item.get("value"), str) or not item["value"]:
                    continue
                choices[item["value"]] = str(item.get("name") or item["value"])[:160]
        if choices:
            parsed[config_id] = {
                "id": config_id, "name": str(entry.get("name") or category)[:100],
                "category": category, "value": str(entry.get("currentValue") or ""),
                "options": [{"value": value, "name": name} for value, name in choices.items()],
            }
    categories = {setting["category"] for setting in parsed.values()}
    for category, key, available, current in legacy:
        descriptor = frame.get(key)
        if category in categories or not isinstance(descriptor, dict):
            continue
        entries = descriptor.get(available)
        if not isinstance(entries, list):
            continue
        value_id = "modelId" if category == "model" else "id"
        choices = [
            {"value": item[value_id], "name": str(item.get("name") or item[value_id])[:160]}
            for item in entries[:150] if isinstance(item, dict)
            and isinstance(item.get(value_id), str) and item[value_id]
        ]
        if choices:
            config_id = "legacy-" + category
            parsed[config_id] = {"id": config_id, "category": category, "name": category,
                                 "value": str(descriptor.get(current) or ""), "options": choices}
    return parsed


def _tool_output(update):
    blocks = update.get("content")
    texts = []
    for block in (blocks[:20] if isinstance(blocks, list) else []):
        if not isinstance(block, dict):
            continue
        content = block.get("content")
        if isinstance(content, dict) and content.get("type") == "text" and isinstance(content.get("text"), str):
            texts.append(content["text"][:2000])
    if texts:
        return "\n".join(texts)[:4000]
    raw = update.get("rawOutput")
    return raw[:4000] if isinstance(raw, str) else ""


class _RpcError(ValueError):
    pass


def _windows_job(process):
    """Keep a handle to the whole tree even if its leader exits before cleanup."""
    import ctypes
    from ctypes import wintypes as wt

    class BasicLimits(ctypes.Structure):
        _fields_ = [
            ("process_time", ctypes.c_int64), ("job_time", ctypes.c_int64), ("flags", wt.DWORD),
            ("min_working_set", ctypes.c_size_t), ("max_working_set", ctypes.c_size_t),
            ("process_limit", wt.DWORD), ("affinity", ctypes.c_size_t),
            ("priority", wt.DWORD), ("scheduling", wt.DWORD),
        ]

    class ExtendedLimits(ctypes.Structure):
        _fields_ = [("basic", BasicLimits), ("io_counters", ctypes.c_uint64 * 6),
                    ("memory_limits_and_peaks", ctypes.c_size_t * 4)]

    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel.CreateJobObjectW.argtypes = [wt.LPVOID, wt.LPCWSTR]
    kernel.CreateJobObjectW.restype = wt.HANDLE
    kernel.SetInformationJobObject.argtypes = [wt.HANDLE, ctypes.c_int, wt.LPVOID, wt.DWORD]
    kernel.AssignProcessToJobObject.argtypes = [wt.HANDLE, wt.HANDLE]
    kernel.CloseHandle.argtypes = [wt.HANDLE]
    job = kernel.CreateJobObjectW(None, None)
    if not job:
        return None
    limits = ExtendedLimits()
    limits.basic.flags = 0x2000  # JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
    if (kernel.SetInformationJobObject(job, 9, ctypes.byref(limits), ctypes.sizeof(limits))
            and kernel.AssignProcessToJobObject(job, int(process._handle))):
        return lambda: kernel.CloseHandle(job)
    # Some Windows hosts prohibit nested jobs. Retain taskkill /T as fallback.
    kernel.CloseHandle(job)
    return None


class _Wire:
    """One connection generation. Only the writer touches the child's stdin."""

    def __init__(self, process, dispatch, disconnected):
        self.process = process
        self.dispatch = dispatch
        self.disconnected = disconnected
        self.outbox = queue.SimpleQueue()
        self.lock = threading.RLock()
        self.reap_lock = threading.Lock()
        self.waiters = {}
        self.next_id = 0
        self.dead = False
        self.release_job = _windows_job(process) if os.name == "nt" else None
        self.reaped = False
        self.threads = [
            threading.Thread(target=self._write, daemon=True),
            threading.Thread(target=self._read, daemon=True),
        ]
        if process.stderr:
            self.threads.append(threading.Thread(target=self._drain_stderr, daemon=True))

    def start(self):
        for thread in self.threads:
            thread.start()

    def send(self, **message):
        with self.lock:
            if self.dead:
                raise ConnectionError("ACP 连接已断开")
            self.outbox.put({"jsonrpc": "2.0", **message})

    def request(self, method, params):
        with self.lock:
            self.next_id += 1
            future = Future()
            self.send(id=self.next_id, method=method, params=params)
            self.waiters[self.next_id] = future
            return future

    def _drain_stderr(self):
        with self.process.stderr as stream:
            while stream.read(8192):
                pass

    def _write(self):
        try:
            with self.process.stdin as stream:
                while (message := self.outbox.get()) is not None:
                    stream.write(json.dumps(message, ensure_ascii=False) + "\n")
                    stream.flush()
        except (OSError, ValueError, UnicodeError):
            self._reap()

    def _read(self):
        reason = "ACP 子进程已断开"
        try:
            with self.process.stdout as stream:
                for line in stream:
                    frame = json.loads(line)
                    if not isinstance(frame, dict) or frame.get("jsonrpc") != "2.0":
                        raise ValueError("无效的 ACP JSON-RPC 报文")
                    if "method" in frame:
                        self.dispatch(self, frame)
                        continue
                    with self.lock:
                        future = self.waiters.pop(frame.get("id"), None)
                    if future:
                        if "error" in frame:
                            error = frame["error"]
                            message = error.get("message", "ACP 请求失败") if isinstance(error, dict) else str(error)
                            if isinstance(error, dict) and _has_location_error(error.get("data")) and not _has_location_error(message):
                                message += f": {LOCATION_ERROR}"
                            future.set_exception(_RpcError(message))
                        elif "result" in frame:
                            future.set_result(frame["result"])
                        else:
                            future.set_exception(ValueError("ACP 响应缺少 result 或 error"))
        except Exception as exc:
            reason = f"ACP 协议错误：{exc}"
        finally:
            with self.lock:
                self.dead = True
                pending, self.waiters = self.waiters, {}
                self.outbox.put(None)
            self.disconnected(self, reason)
            for future in pending.values():
                future.set_exception(ConnectionError(reason))
            self._reap()

    def _reap(self):
        with self.reap_lock:
            if self.reaped:
                return
            proc = self.process
            if self.release_job:
                self.release_job()
            elif os.name == "nt":
                if proc.poll() is None:
                    try:
                        subprocess.run(["taskkill.exe", "/PID", str(proc.pid), "/T", "/F"],
                                       stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                                       timeout=3, creationflags=platform_paths.no_window_flags())
                    except (OSError, subprocess.TimeoutExpired):
                        pass
            else:
                try:
                    os.killpg(proc.pid, signal.SIGKILL)
                except (ProcessLookupError, PermissionError, OSError):
                    pass
            if proc.poll() is None:
                proc.kill()
            proc.wait()
            self.reaped = True

    def close(self):
        # FIFO ensures prior denial/close frames are flushed before stdin EOF.
        self.outbox.put(None)
        try:
            self.process.wait(timeout=0.35)
        except subprocess.TimeoutExpired:
            pass
        self._reap()
        for thread in self.threads:
            thread.join(timeout=2)


class _Chat:
    def __init__(self, slot, workdir, exe, conversation_id, model, mode, capacity, *, auto_approve=False):
        self.id = _id("chat")
        self.slot, self.workdir, self.exe = slot, workdir, exe
        self.model, self.mode = model, mode
        self.effort = ""
        self.auto_approve = bool(auto_approve)
        self.conversation_id = conversation_id
        self.transport = resolve_transport(slot)
        self.state, self.error = "starting", ""
        self.created = self.active = time.time()
        self.last_io = time.monotonic()
        self.events = deque(maxlen=capacity)
        self.seq = 0
        self.pending_permissions = {}
        self.tools = {}
        self.lock = threading.RLock()
        self.updates = threading.Condition(self.lock)
        # Serializes process replacement with send, hibernate and close.
        # Protocol callbacks only take lock, never lifecycle.
        self.lifecycle = threading.RLock()
        self.wire = None
        self.supports_close = False
        self.history_state = ""
        self.usage = {}
        self.commands = []
        self.pending_commands = None
        self.config = {}
        self.replay_mode = ""
        self.turn = ""
        self.context_ticket = None
        self.cancel = threading.Event()
        self.worker = None
        self.cancel_deadline = None

    def emit(self, kind, text, /, **data):
        with self.updates:
            self.seq += 1
            self.active, self.last_io = time.time(), time.monotonic()
            self.events.append(dict(seq=self.seq, ts=self.active, kind=kind, text=text, data=data))
            self.updates.notify_all()

    def update_usage(self, usage):
        fields = _usage_fields(usage)
        if fields:
            self.usage.update(fields)
            self.emit("status", "usage", state=self.state, reason="usage", usage=dict(self.usage))

    def status(self, state, reason, **extra):
        self.state = state
        self.emit("status", reason, state=state, reason=reason, **extra)

    def summary(self):
        return dict(session_id=self.id, slot=self.slot, workdir=self.workdir, model=self.model,
                    mode=self.mode, conversation_id=self.conversation_id, transport=self.transport,
                    supports_inline_approval=self.transport == "acp", auto_approve=self.auto_approve,
                    state=self.state, history_state=self.history_state, usage=dict(self.usage),
                    commands=list(self.commands), config=list(self.config.values()), effort=self.effort,
                    created_at=self.created, last_active_at=self.active, last_seq=self.seq,
                    truncated=self.seq > len(self.events), pending_approval_count=len(self.pending_permissions),
                    error=self.error)

    def finish(self, reason, error="", *, keep_session=False, **extra):
        self.error = error
        if error:
            self.emit("error", error, detail=error, code="location_unsupported" if _has_location_error(error) else "")
        if self.turn and self.context_ticket and self.mode != "plan" and reason == "end_turn" and not error and not self.cancel.is_set():
            last = "".join(e["text"] for e in self.events
                           if e["kind"] == "delta" and e["data"].get("turn_id") == self.turn)[-5200:]
            _, facts = project_bridge.extract(last)
            notice = project_bridge.publish(self.workdir, self.context_ticket, self.slot, facts)
            if notice:
                self.emit("notice", notice)
        self.context_ticket = None
        if self.turn:
            self.emit("turn_done", reason, turn_id=self.turn, stop_reason=reason,
                      conversation_id=self.conversation_id, **extra)
        self.turn = ""
        self.cancel_deadline = None
        self.tools.clear()
        self.status("error" if error and not keep_session else "idle", error or reason)


class ChatSessionManager:
    def __init__(self, *, idle_hibernate_sec=900.0, max_events=2000, acp_launcher=None,
                 stream_runner=None, permission_timeout_sec=120.0, rpc_timeout_sec=20.0):
        if min(idle_hibernate_sec, max_events, permission_timeout_sec, rpc_timeout_sec) <= 0:
            raise ValueError("超时和缓冲容量必须大于零")
        self.idle = idle_hibernate_sec
        self.capacity = max_events
        self.permission_timeout = permission_timeout_sec
        self.rpc_timeout = rpc_timeout_sec
        self.launch = acp_launcher or _launch
        self.runner = stream_runner
        self.lock = threading.RLock()
        self.sessions = {}
        self.stop = threading.Event()
        self.monitor = None
        atexit.register(self.shutdown_all)

    def _get(self, session_id):
        with self.lock:
            if session_id not in self.sessions:
                raise ValueError("聊天会话不存在或已关闭")
            return self.sessions[session_id]

    def _snapshot(self):
        with self.lock:
            return list(self.sessions.values())

    def start_session(self, *, slot, workdir, exe="", conversation_id="", model="", mode="", effort="", replay_history=False, auto_approve=False):
        if not workdir or not Path(workdir).is_absolute() or not Path(workdir).is_dir():
            raise ValueError("工作目录必须为已存在的绝对目录")
        chat = _Chat(slot, str(Path(workdir).resolve()), exe, conversation_id, model, mode, self.capacity, auto_approve=auto_approve)
        chat.effort = effort
        with chat.lifecycle:
            with self.lock:
                if self.stop.is_set():
                    raise ValueError("会话管理器已关闭")
                self.sessions[chat.id] = chat
                if self.monitor is None:
                    self.monitor = threading.Thread(target=self._maintain, daemon=True)
                    self.monitor.start()
            try:
                if replay_history and chat.conversation_id and chat.transport == "stream_json":
                    # Older dedicated Windows accounts can continue through the legacy transport
                    # if their native CLI cannot establish an ACP session.
                    chat.transport = "acp"
                    try:
                        self._connect(chat, replay_history=True)
                    except (OSError, ValueError, ConnectionError):
                        self._detach(chat)
                        with chat.lock:
                            chat.transport = "stream_json"
                            chat.history_state = "unavailable"
                            chat.state, chat.error = "starting", ""
                elif chat.transport == "acp":
                    self._connect(chat, replay_history=replay_history)
                with chat.lock:
                    if chat.state == "error":
                        raise ConnectionError(chat.error)
                    chat.status("idle", "connected")
                    return self.poll_events(chat.id)
            except Exception:
                self.close_session(chat.id)
                raise

    def _connect(self, chat, *, replay_history=False):
        if self.launch is _launch:
            policy = gemini_session.flags(chat.model, chat.mode)
            if policy:
                chat.mode = "accept-edits"
            proc = _launch(chat.slot, chat.workdir, chat.exe,
                           skip_permissions=chat.auto_approve and not policy, policy=policy)
        else:
            proc = self.launch(chat.slot, chat.workdir, chat.exe)
        wire = _Wire(proc, lambda w, msg: self._frame(chat, w, msg),
                     lambda w, reason: self._lost(chat, w, reason))
        with chat.lock:
            chat.wire = wire
            chat.supports_close = False
        wire.start()

        def call(method, params, *, timeout=None):
            try:
                return wire.request(method, params).result(self.rpc_timeout if timeout is None else timeout)
            except FutureTimeout as exc:
                raise ValueError(f"等待 ACP {method} 响应超时") from exc

        hello = call("initialize", dict(protocolVersion=1, clientCapabilities={},
                                        clientInfo=dict(name="agycircuit-chat", version="1.0.1")))
        if hello.get("protocolVersion") != 1:
            raise ValueError("服务端未协商 ACP v1")
        capabilities = hello.get("agentCapabilities", {})
        chat.supports_close = "close" in capabilities.get("sessionCapabilities", {})
        if isinstance(chat.slot, str) and profiles.PROFILE_ID.fullmatch(chat.slot):
            cwd = windows_to_wsl_path(chat.workdir)
        else:
            cwd = chat.workdir
        params = dict(cwd=cwd, mcpServers=[])
        if chat.conversation_id:
            params["sessionId"] = chat.conversation_id
            can_load = capabilities.get("loadSession")
            if replay_history and can_load:
                with chat.lock:
                    chat.replay_mode = "show"
                try:
                    setup = call("session/load", params, timeout=max(self.rpc_timeout, 35.0))
                    with chat.lock:
                        chat.history_state = "loaded" if any(
                            event["kind"] in ("history_user", "delta") for event in chat.events
                        ) else "empty"
                finally:
                    with chat.lock:
                        chat.replay_mode = ""
            else:
                if replay_history:
                    chat.history_state = "unavailable"
                try:
                    setup = call("session/resume", params)
                except _RpcError:
                    if not can_load:
                        raise
                    with chat.lock:
                        chat.replay_mode = "skip"
                    try:
                        setup = call("session/load", params)
                    finally:
                        with chat.lock:
                            chat.replay_mode = ""
        else:
            setup = call("session/new", params)
            cid = setup.get("sessionId")
            if not isinstance(cid, str) or not cid:
                raise ValueError("ACP 未返回 sessionId")
            with chat.lock:
                chat.conversation_id = cid
                pending = chat.pending_commands
                if pending and pending[0] == cid:
                    chat.commands = pending[1]
                chat.pending_commands = None
        with chat.lock:
            desired_model, desired_mode, desired_effort = chat.model, chat.mode, chat.effort
            commands = _command_list(setup)
            if commands is not None:
                chat.commands = commands
            self._apply_config(chat, setup)
            chat.update_usage(setup.get("usage"))
        inferred_effort = ""
        model_cfg = next((opt for opt in chat.config.values() if opt["category"] == "model"), None)
        if desired_model and model_cfg and not model_cfg["id"].startswith("legacy-"):
            option_values = {item["value"] for item in model_cfg["options"]}
            if desired_model not in option_values:
                m_suffix = re.match(r"^(.+)-(low|medium|high|xhigh|max)$", desired_model, re.IGNORECASE)
                if m_suffix and m_suffix.group(1) in option_values:
                    desired_model = m_suffix.group(1)
                    if not desired_effort:
                        inferred_effort = m_suffix.group(2).lower()
        for field, key, value in (("model", "modelId", desired_model), ("mode", "modeId", desired_mode)):
            current = next((opt for opt in chat.config.values() if opt["category"] == field), None)
            if value and (not current or current["value"] != value):
                if current and not current["id"].startswith("legacy-") and value in {item["value"] for item in current["options"]}:
                    result = call("session/set_config_option", {"sessionId": chat.conversation_id, "configId": current["id"], "value": value})
                    with chat.lock:
                        self._apply_config(chat, result)
                else:
                    call(f"session/set_{field}", {"sessionId": chat.conversation_id, key: value})
                with chat.lock:
                    setattr(chat, field, value)
        target_effort = desired_effort or inferred_effort
        if target_effort:
            choice = next((opt for opt in chat.config.values() if opt["category"] == "thought_level"), None)
            supported_efforts = {item["value"] for item in choice["options"]} if choice else set()
            if not choice or target_effort not in supported_efforts:
                if desired_effort:
                    raise ValueError("当前模型未提供此推理档位。请用 /effort 选择有效档位。")
            elif choice["value"] != target_effort:
                updated = call("session/set_config_option", {"sessionId": chat.conversation_id,
                               "configId": choice["id"], "value": target_effort})
                with chat.lock:
                    if not self._apply_config(chat, updated):
                        choice["value"] = target_effort
                        chat.effort = target_effort

    @staticmethod
    def _apply_config(chat, frame):
        config = _session_config(frame)
        if config is None:
            return False
        chat.config = config
        for entry in config.values():
            if entry["category"] in ("model", "mode") and entry["value"]:
                setattr(chat, entry["category"], entry["value"])
            elif entry["category"] == "thought_level" and entry["value"]:
                chat.effort = entry["value"]
        return True

    def configure(self, session_id, config_id, value):
        chat = self._get(session_id)
        if config_id == "auto_approve":
            norm = str(value or "").strip().lower()
            if norm not in ("true", "false", "1", "0", "on", "off"):
                raise ValueError("auto_approve 仅支持 true 或 false。")
            enabled = norm in ("true", "1", "on")
            with chat.lock:
                chat.auto_approve = enabled
                if enabled and chat.pending_permissions:
                    self._approve_all_pending(chat)
                return {"session": chat.summary()}
        with chat.lifecycle:
            with chat.lock:
                if chat.turn or chat.state not in ("idle", "hibernated"):
                    raise ValueError("请等当前轮回复结束后再调整配置。")
                if chat.transport == "stream_json":
                    from agy_runner import agy_supports_effort_flag
                    if config_id == "stream-model":
                        chat.model = value
                        if not agy_supports_effort_flag(value, chat.effort):
                            chat.effort = ""
                    elif config_id == "stream-mode" and (not value or value in CHAT_MODES):
                        chat.mode = value
                    elif config_id == "stream-effort" and (not value or value in CHAT_EFFORTS):
                        if value and not agy_supports_effort_flag(chat.model, value):
                            raise ValueError("先选择支持单独推理档位的模型。模型名称已带档位时，请直接换模型。")
                        chat.effort = value
                    else:
                        raise ValueError("该流式会话不支持此设置值。")
                    return {"session": chat.summary()}
                compatibility = {"compat-model": "model", "compat-mode": "mode"}.get(config_id)
                if config_id not in chat.config and not compatibility:
                    raise ValueError("该会话未公开这项配置。")
                needs_resume = chat.state == "hibernated"
            if needs_resume:
                try:
                    self._connect(chat)
                except Exception:
                    self._detach(chat)
                    raise
                with chat.lock:
                    chat.status("idle", "connected")
            with chat.lock:
                option = chat.config.get(config_id)
                if not chat.wire:
                    raise ValueError("CLI 连接已断开，请重新打开这条会话。")
                if compatibility:
                    if any(setting["category"] == compatibility for setting in chat.config.values()):
                        raise ValueError("CLI 已发布这项配置，请重新打开配置选择。")
                    if not value or (compatibility == "mode" and value not in CHAT_MODES):
                        raise ValueError("请选择一个明确的模型或模式。")
                elif not option or value not in {item["value"] for item in option["options"]}:
                    raise ValueError("该会话不支持这个配置值，请重新打开配置。")
                if (option["value"] if option else getattr(chat, compatibility)) == value:
                    return {"session": chat.summary()}
                if config_id in ("legacy-model", "compat-model"):
                    method, args = "session/set_model", {"modelId": value}
                elif config_id in ("legacy-mode", "compat-mode"):
                    method, args = "session/set_mode", {"modeId": value}
                else:
                    method, args = "session/set_config_option", {"configId": config_id, "value": value}
                future = chat.wire.request(method, {"sessionId": chat.conversation_id, **args})
            try:
                updated = future.result(self.rpc_timeout)
            except FutureTimeout as exc:
                raise ValueError("CLI 配置请求超时，请核对当前会话状态后重试。") from exc
            with chat.lock:
                if not self._apply_config(chat, updated):
                    current = chat.config.get(config_id)
                    if compatibility:
                        setattr(chat, compatibility, value)
                    elif current:
                        current["value"] = value
                        if current["category"] in ("model", "mode"):
                            setattr(chat, current["category"], value)
                thought = next((entry for entry in chat.config.values() if entry["category"] == "thought_level"), None)
                if thought:
                    chat.effort = thought["value"]
                return {"session": chat.summary()}

    def _lost(self, chat, wire, reason):
        with chat.lock:
            if chat.wire is wire:
                chat.pending_permissions.clear()
                chat.finish("disconnected", reason)

    def _frame(self, chat, wire, frame):
        method = frame["method"]
        params = frame.get("params") or {}
        with chat.lock:
            active = chat.wire is wire and params.get("sessionId") == chat.conversation_id
            if "id" in frame:
                if method != "session/request_permission":
                    wire.send(id=frame["id"], error=dict(code=-32601, message="Method not found"))
                elif active and chat.turn and not chat.cancel.is_set():
                    self._permission(chat, frame["id"], params)
                else:
                    wire.send(id=frame["id"], result={"outcome": {"outcome": "cancelled"}})
            elif method == "session/update" and active and chat.replay_mode != "skip":
                update = params.get("update", {})
                kind = update.get("sessionUpdate")
                if kind == "user_message_chunk" and chat.replay_mode == "show":
                    content = update.get("content", {})
                    if content.get("type") == "text" and content.get("text"):
                        chat.emit("history_user", content["text"], message_id=update.get("messageId") or "")
                elif kind in ("agent_message_chunk", "agent_thought_chunk"):
                    content = update.get("content", {})
                    if content.get("type") == "text" and content.get("text"):
                        chat.emit("delta" if kind == "agent_message_chunk" else "thought",
                                  content["text"], turn_id=chat.turn)
                elif kind in ("tool_call", "tool_call_update"):
                    tool_id = update.get("toolCallId", "")
                    tool = chat.tools.setdefault(tool_id, dict(title="", tool_name="", state="pending"))
                    if update.get("title"):
                        tool["title"] = update["title"]
                    if update.get("name") or not tool["tool_name"]:
                        tool["tool_name"] = update.get("name") or tool["title"]
                    if update.get("status"):
                        tool["state"] = update["status"]
                    output = _tool_output(update)
                    if output:
                        tool["output"] = output
                    chat.emit("tool", tool["title"], tool_call_id=tool_id, turn_id=chat.turn, **tool)
                elif kind == "available_commands_update":
                    commands = _command_list(update)
                    if commands is not None:
                        chat.commands = commands
                elif kind == "config_option_update":
                    self._apply_config(chat, update)
                elif kind in ("usage", "usage_update"):
                    chat.update_usage(update.get("usage", update))
            elif method == "session/update" and chat.wire is wire and not chat.conversation_id:
                update = params.get("update", {})
                if update.get("sessionUpdate") == "available_commands_update":
                    commands = _command_list(update)
                    if commands is not None:
                        chat.pending_commands = (params.get("sessionId"), commands)

    @staticmethod
    def _pick_allow_option(options):
        for preferred in ("allow_always", "allow_once"):
            for opt in options:
                if opt.get("kind") == preferred and opt.get("option_id"):
                    return opt["option_id"]
        return ""

    def _approve_all_pending(self, chat):
        for request_id in list(chat.pending_permissions):
            entry = chat.pending_permissions.get(request_id)
            if not entry:
                continue
            opt_id = self._pick_allow_option(entry[1].get("options") or [])
            if not opt_id:
                continue
            try:
                self._resolve(chat, request_id, "allow", opt_id)
            except (ConnectionError, ValueError):
                break

    def _permission(self, chat, rpc_id, params):
        tool = params.get("toolCall") or {}
        title = tool.get("title") or "工具审批"
        request_id = _id("perm")
        options = [dict(option_id=o["optionId"], name=o.get("name", ""), kind=o.get("kind", ""))
                   for o in params.get("options", []) if isinstance(o, dict) and o.get("optionId")]
        if chat.auto_approve and chat.wire:
            opt_id = self._pick_allow_option(options)
            if opt_id:
                try:
                    chat.wire.send(id=rpc_id, result=dict(outcome=dict(outcome="selected", optionId=opt_id)))
                    chat.emit("approval_resolved", "allow", request_id=request_id, decision="allow",
                              option_id=opt_id, auto=True, title=title, tool_name=tool.get("name") or title)
                    return
                except ConnectionError:
                    return
        data = dict(request_id=request_id, title=title, tool_name=tool.get("name") or title,
                    kind=tool.get("kind", ""), options=options,
                    raw_input_preview=json.dumps(tool.get("rawInput", {}), ensure_ascii=False)[:512])
        chat.pending_permissions[request_id] = (rpc_id, data, time.monotonic() + self.permission_timeout)
        chat.state = "awaiting_approval"
        chat.emit("approval_request", title, **data)

    def _resolve(self, chat, request_id, decision, option_id=""):
        if request_id not in chat.pending_permissions or decision not in ("allow", "deny"):
            raise ValueError("无效或已过期的审批请求")
        rpc_id, data, deadline = chat.pending_permissions[request_id]
        if time.monotonic() >= deadline:
            decision, option_id = "deny", ""
        kind = "allow" if decision == "allow" else "reject"
        valid = {o["option_id"]: o["kind"] for o in data["options"]
                 if o["kind"] in (kind + "_once", kind + "_always")}
        if option_id and option_id not in valid:
            raise ValueError("审批选项与决定不匹配")
        if not option_id:
            option_id = next((k for k, v in valid.items() if v == kind + "_once"), "")
        if decision == "allow" and not option_id:
            raise ValueError("没有单次允许选项，请显式选择审批选项")
        outcome = dict(outcome="selected", optionId=option_id) if option_id else dict(outcome="cancelled")
        chat.wire.send(id=rpc_id, result=dict(outcome=outcome))
        del chat.pending_permissions[request_id]
        chat.state = "awaiting_approval" if chat.pending_permissions else "running"
        chat.emit("approval_resolved", decision, request_id=request_id, decision=decision, option_id=option_id)
        return dict(ok=True, session_id=chat.id, request_id=request_id, decision=decision,
                    option_id=option_id, state=chat.state)

    def resolve_approval(self, session_id, request_id, decision, *, option_id=""):
        chat = self._get(session_id)
        with chat.lock:
            return self._resolve(chat, request_id, decision, option_id)

    def resolve_permission(self, chat_id, request_id, option_id="", allow=None):
        chat = self._get(chat_id)
        with chat.lock:
            if isinstance(option_id, bool) and allow is None:
                allow, option_id = option_id, ""
            if allow is None:
                entry = chat.pending_permissions.get(request_id)
                kinds = {o["option_id"]: o["kind"] for o in entry[1]["options"]} if entry else {}
                if option_id not in kinds:
                    raise ValueError("请选择有效审批选项")
                allow = kinds[option_id] in ("allow_once", "allow_always")
            if type(allow) is not bool:
                raise ValueError("allow 必须是布尔值")
            return self._resolve(chat, request_id, "allow" if allow else "deny", option_id)

    def _deny_all(self, chat):
        for request_id in list(chat.pending_permissions):
            try:
                self._resolve(chat, request_id, "deny")
            except ConnectionError:
                chat.pending_permissions.clear()
                break

    def send_message(self, session_id, prompt):
        if not isinstance(prompt, str) or not prompt.strip():
            raise ValueError("消息不能为空")
        chat = self._get(session_id)
        with chat.lifecycle:
            with chat.lock:
                resumed = chat.state == "hibernated"
                if chat.state not in ("idle", "hibernated"):
                    raise ValueError(f"当前状态无法发送消息：{chat.state}")
                if resumed:
                    chat.status("starting", "resuming")
            if resumed:
                try:
                    self._connect(chat)
                except Exception as exc:
                    self._detach(chat)
                    with chat.lock:
                        chat.finish("resume_failed", str(exc) or "ACP 恢复超时")
                    raise
            with chat.lock:
                if chat.state == "error":
                    raise ConnectionError(chat.error)
                chat.turn = turn = _id("turn")
                chat.cancel = threading.Event()
                chat.status("running", "prompt", resumed_from_hibernation=resumed)
                chat.emit("user", prompt, turn_id=turn)
                # Do not rewrite slash commands or paste context into raw PTYs.
                if not prompt.lstrip().startswith("/"):
                    shared, chat.context_ticket, warning = project_bridge.prepare(
                        chat.workdir, structured=chat.mode == "plan", hint=prompt,
                        task_id=chat.conversation_id or chat.id,
                    )
                    if shared and not project_bridge.current(chat.workdir, chat.context_ticket):
                        shared, chat.context_ticket = "", None
                    if chat.mode == "plan":
                        chat.context_ticket = None
                    if warning:
                        chat.emit("notice", warning)
                    if shared:
                        prompt = shared + "\n\n【本轮用户请求】\n" + prompt
                result = dict(ok=True, session_id=session_id, turn_id=turn, state="running",
                              seq=chat.seq, resumed_from_hibernation=resumed)
                try:
                    if chat.transport == "acp":
                        wire = chat.wire
                        future = wire.request("session/prompt", dict(sessionId=chat.conversation_id,
                                              prompt=[dict(type="text", text=prompt)]))
                        future.add_done_callback(lambda f: self._prompt_done(chat, wire, turn, f))
                    else:
                        chat.worker = threading.Thread(target=self._stream, args=(chat, turn, prompt), daemon=True)
                        chat.worker.start()
                except Exception as exc:
                    chat.finish("error", str(exc))
                    raise
                return result

    def _prompt_done(self, chat, wire, turn, future):
        with chat.lock:
            if chat.wire is not wire or chat.turn != turn:
                return
            self._deny_all(chat)
            try:
                result = future.result()
                chat.update_usage(result.get("usage"))
                recent = "".join(event["text"] for event in chat.events
                                 if event["kind"] == "delta" and event["data"].get("turn_id") == turn)[-4000:]
                if "FAILED_PRECONDITION" in recent and _has_location_error(recent):
                    chat.emit("notice", "Antigravity 上游拒绝了本次请求（地区可用性，HTTP 400）。当前会话仍可查看。")
                chat.finish(result.get("stopReason") or "end_turn")
            except _RpcError as exc:
                chat.finish("error", str(exc), keep_session=_has_location_error(exc))
            except Exception as exc:
                chat.finish("error", str(exc))

    def _stream(self, chat, turn, prompt):
        streamed = waiting = False

        def event(e):
            nonlocal streamed, waiting
            with chat.lock:
                if chat.turn != turn:
                    return
                if e.get("conversation_id"):
                    chat.conversation_id = e["conversation_id"]
                if e.get("status") == "WAITING" or e.get("denied_actions"):
                    waiting = True
                if e.get("kind") == "delta" and e.get("delta"):
                    streamed = True
                    chat.emit("delta", e["delta"], turn_id=turn)
                elif e.get("kind") == "tool":
                    chat.emit("tool", e.get("summary", ""), tool_name=e.get("tool", ""), state=e.get("state", ""))
                chat.update_usage(e.get("usage"))

        try:
            run = self.runner
            if run is None:
                from agy_runner import run_node_headless as run
            result = run(circuit_id=chat.id, node_id=turn, attempt=1, slot=chat.slot,
                         workdir=chat.workdir, conversation_id=chat.conversation_id,
                         prompt=prompt, model=chat.model, mode=chat.mode, effort=chat.effort,
                         cancel_event=chat.cancel, on_event=event)
            with chat.lock:
                if chat.turn != turn:
                    return
                chat.conversation_id = result.get("conversation_id") or chat.conversation_id
                status = result.get("status")
                if not streamed and result.get("response"):
                    chat.emit("delta", result["response"], turn_id=turn)
                if waiting or status == "WAITING" or result.get("denied_actions"):
                    chat.emit("status", "本轮需要审批，请打开外部终端接管。", state="idle",
                              reason="approval_unsupported", conversation_id=chat.conversation_id)
                    chat.finish("approval_unsupported", approval_unsupported=True)
                elif status == "SUCCESS":
                    chat.finish("end_turn")
                elif status in ("CANCELED", "CANCELLED"):
                    chat.finish("cancelled")
                else:
                    error = result.get("error") or "stream-json 执行失败"
                    chat.finish("error", error, keep_session=_has_location_error(error))
        except Exception as exc:
            with chat.lock:
                if chat.turn == turn:
                    chat.finish("error", str(exc))

    def poll_events(self, session_id, after_seq=0, limit=200, wait_ms=0):
        if type(after_seq) is not int or after_seq < 0 or type(limit) is not int or limit < 1:
            raise ValueError("无效的事件游标或条数")
        chat = self._get(session_id)
        with chat.updates:
            if wait_ms and chat.turn and chat.seq <= after_seq:
                chat.updates.wait_for(
                    lambda: chat.seq > after_seq or not chat.turn,
                    timeout=min(750, wait_ms) / 1000,
                )
            events = [e for e in chat.events if e["seq"] > after_seq][:limit]
            cursor = events[-1]["seq"] if events else after_seq
            return copy.deepcopy(dict(ok=True, session=chat.summary(), events=events, next_seq=cursor,
                                      has_more=cursor < chat.seq,
                                      pending_approvals=[v[1] for v in chat.pending_permissions.values()]))

    def poll(self, chat_id, after_seq=0, limit=200):
        return self.poll_events(chat_id, after_seq, limit)

    def cancel_turn(self, session_id):
        chat = self._get(session_id)
        with chat.lock:
            if not chat.turn:
                raise ValueError("当前没有正在执行的轮次")
            if not chat.cancel.is_set():
                chat.cancel.set()
                if chat.wire:
                    chat.wire.send(method="session/cancel", params=dict(sessionId=chat.conversation_id))
                    self._deny_all(chat)
                    chat.cancel_deadline = time.monotonic() + self.rpc_timeout
            return dict(ok=True, session_id=session_id, canceled=True, state=chat.state)

    def _detach(self, chat):
        with chat.lock:
            wire = chat.wire
            if not wire:
                return
            self._deny_all(chat)
            chat.wire = None
            if chat.supports_close and chat.conversation_id:
                try:
                    wire.request("session/close", dict(sessionId=chat.conversation_id))
                except ConnectionError:
                    pass
        wire.close()

    def close_session(self, session_id):
        chat = self._get(session_id)
        with chat.lifecycle:
            with chat.lock:
                chat.cancel.set()
                chat.turn = ""
            self._detach(chat)
            if chat.worker and chat.worker.is_alive():
                chat.worker.join()
            with chat.lock:
                chat.status("closed", "closed")
            with self.lock:
                self.sessions.pop(session_id, None)
        return dict(ok=True, session_id=session_id, closed=True)

    def list_sessions(self):
        summaries = []
        for chat in self._snapshot():
            with chat.lock:
                summaries.append(chat.summary())
        return dict(ok=True, sessions=summaries)

    def has_running_slot(self, slot):
        return any(s["slot"] == slot and s["state"] in ("starting", "running", "awaiting_approval")
                   for s in self.list_sessions()["sessions"])

    def close_slot_sessions(self, slot):
        count = 0
        for chat in self._snapshot():
            if chat.slot == slot:
                with chat.lifecycle:
                    if chat.state == "closed":
                        continue
                    if chat.turn or chat.state == "starting":
                        raise ValueError("该槽位有活跃对话")
                    self.close_session(chat.id)
                    count += 1
        return count

    def hibernate_idle_sessions(self, *, now=None):
        hibernated = []
        for chat in self._snapshot():
            if chat.transport != "acp" or not chat.lifecycle.acquire(blocking=False):
                continue
            try:
                with chat.lock:
                    elapsed = time.monotonic() - chat.last_io if now is None else now - chat.active
                    if chat.state != "idle" or chat.pending_permissions or elapsed < self.idle:
                        continue
                self._detach(chat)
                with chat.lock:
                    chat.status("hibernated", "idle_timeout")
                    hibernated.append(chat.id)
            finally:
                chat.lifecycle.release()
        return hibernated

    def _maintain(self):
        interval = max(0.02, min(1.0, self.idle / 2, self.permission_timeout / 2, self.rpc_timeout / 2))
        while not self.stop.wait(interval):
            for chat in self._snapshot():
                with chat.lock:
                    now = time.monotonic()
                    for key, (_, _, deadline) in list(chat.pending_permissions.items()):
                        if deadline <= now:
                            try:
                                self._resolve(chat, key, "deny")
                            except ConnectionError:
                                break
                    expired = chat.cancel_deadline is not None and now >= chat.cancel_deadline
                if expired:
                    with chat.lifecycle:
                        with chat.lock:
                            if chat.cancel_deadline is None or chat.cancel_deadline > now:
                                continue
                            chat.finish("cancelled", "ACP 中断响应超时，已关闭进程")
                        self._detach(chat)
            self.hibernate_idle_sessions()

    def shutdown_all(self):
        with self.lock:
            self.stop.set()
            sessions = list(self.sessions.values())
        for chat in sessions:
            with chat.lifecycle:
                if chat.state != "closed":
                    self.close_session(chat.id)
        if self.monitor:
            self.monitor.join()
        atexit.unregister(self.shutdown_all)

    close_all = shutdown_all


CHAT_MANAGER = ChatSessionManager()
