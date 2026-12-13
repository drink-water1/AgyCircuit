"""Read remaining quotas from the installed CLIs using their current logins."""

from __future__ import annotations

from contextlib import contextmanager
import json
import math
import os
import queue
import re
import subprocess
import threading
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable

_REFRESH_INTERVAL = 90
_RETRY_INTERVAL = 20
_FRESH_TTL = 300.0
_CACHE_STALE_TTL = 1800.0
_lock = threading.Lock()
_idle = threading.Condition(_lock)
_paused_slots: set[str] = set()
_cache: dict[tuple[str, str], dict[str, Any]] = {}
_checking: set[tuple[str, str]] = set()


def parse_iso_ts(value: Any) -> float:
    if value is None or value == "" or isinstance(value, bool):
        return 0.0
    try:
        if isinstance(value, (int, float)):
            v = float(value)
            if not math.isfinite(v) or v <= 0:
                return 0.0
            return v / 1000.0 if v > 1e12 else v
        text = str(value).strip()
        if not text:
            return 0.0
        parsed = datetime.fromisoformat(text.replace("Z", "+00:00"))
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=timezone.utc)
        return parsed.timestamp()
    except (TypeError, ValueError, OverflowError, OSError):
        return 0.0


def is_window_expired(window: dict[str, Any] | None, now_ts: float | None = None) -> bool:
    """Return True if a quota window's reset_time is already in the past."""
    if not isinstance(window, dict):
        return False
    rt = window.get("reset_time") or window.get("resetTime") or ""
    ts = parse_iso_ts(rt)
    if ts <= 0:
        return False
    ref = time.time() if now_ts is None else now_ts
    return ts <= ref


def _active_group_windows(group: dict[str, Any], now_ts: float | None = None) -> dict[str, dict[str, Any]]:
    windows = group.get("windows")
    if not isinstance(windows, dict):
        return {}
    return {
        k: w for k, w in windows.items()
        if isinstance(w, dict) and not is_window_expired(w, now_ts)
    }


def is_fresh_cli_snapshot(
    snap: dict[str, Any] | None,
    *,
    max_age_sec: float = _FRESH_TTL,
    now_ts: float | None = None,
) -> bool:
    """Return True iff `snap` contains non-empty, non-expired CLI /usage quota within `max_age_sec`."""
    if not isinstance(snap, dict):
        return False
    groups = snap.get("quota_groups")
    if not isinstance(groups, list) or not groups:
        return False
    ref = time.time() if now_ts is None else now_ts
    checked_ts = parse_iso_ts(snap.get("quota_checked_at"))
    if checked_ts <= 0 or (ref - checked_ts) > max_age_sec:
        return False
    # At least one group must have a non-expired window
    return any(_active_group_windows(g, ref) for g in groups if isinstance(g, dict))


def _cli_groups_to_window_summary(
    groups: list[dict[str, Any]],
    window_name: str,
    now_ts: float | None = None,
) -> dict[str, Any]:
    percents: list[float] = []
    resets: list[str] = []
    models: list[dict[str, Any]] = []
    pools: list[dict[str, Any]] = []
    for g in groups:
        if not isinstance(g, dict):
            continue
        w = (g.get("windows") or {}).get(window_name)
        if not isinstance(w, dict) or is_window_expired(w, now_ts):
            continue
        pct = w.get("percent")
        if not isinstance(pct, (int, float)) or not math.isfinite(pct):
            continue
        pct_f = round(float(pct), 1)
        rt = str(w.get("reset_time") or "")
        percents.append(pct_f)
        if rt:
            resets.append(rt)
        g_models = [str(m) for m in (g.get("models") or []) if str(m).strip()]
        pools.append({
            "name": str(g.get("name") or "Antigravity"),
            "percent": pct_f,
            "reset_time": rt,
            "models": g_models or [str(g.get("name") or "Antigravity")],
        })
        for mname in (g_models or [str(g.get("name") or "Antigravity")]):
            models.append({
                "label": mname,
                "modelId": mname,
                "percent": pct_f,
                "reset_time": rt,
                "variants": [mname],
            })
    if not percents:
        return {"percent": None, "reset_time": "", "models": [], "pools": []}
    return {
        "percent": round(min(percents), 1),
        "reset_time": min(resets) if resets else "",
        "models": models,
        "pools": pools,
    }


def _format_checked_time_short(value: Any) -> str:
    ts = parse_iso_ts(value)
    if ts <= 0:
        return ""
    try:
        return datetime.fromtimestamp(ts, timezone.utc).astimezone().strftime("%H:%M")
    except (ValueError, OverflowError, OSError):
        return ""


def _classify_error_kind(error_text: str, exc: BaseException | None = None) -> str:
    if isinstance(exc, (subprocess.TimeoutExpired, queue.Empty)):
        return "timeout"
    text = str(error_text or "")
    low = text.lower()
    if not low and exc is None:
        return ""
    if "超时" in text or "timeout" in low or "timed out" in low:
        return "timeout"
    if "资格" in text or "eligibility" in low:
        return "eligibility"
    if any(
        tok in low
        for tok in (
            "鉴权",
            "登录",
            "凭据",
            "auth",
            "unauthenticated",
            "sign in",
            "login",
            "logged in",
            "not logged",
            "unauthorized",
            "401",
            "403",
            "credential",
            "keyring",
            "oauth",
        )
    ):
        return "auth"
    if isinstance(exc, (OSError, subprocess.SubprocessError)) or any(tok in low for tok in ("网络", "连接", "network", "connection")):
        return "network"
    return "error" if text else ""


def compute_quota_status(
    telem: dict[str, Any] | None,
    *,
    ready: bool = True,
    reason: str = "",
    is_dsh: bool = False,
) -> tuple[str, str]:
    """Return `(quota_status, quota_status_text)` while preserving cached context."""
    if is_dsh:
        return "na", reason or "DSH headless 不提供额度读数"
    data = telem if isinstance(telem, dict) else {}
    groups = data.get("quota_groups") if isinstance(data.get("quota_groups"), list) else []
    has_cached = bool(
        groups
        or data.get("has_quota")
        or data.get("quota_5h_percent") is not None
        or data.get("quota_7d_percent") is not None
    )
    checked_at = str(data.get("quota_checked_at") or "").strip()
    time_label = _format_checked_time_short(checked_at)
    checking = bool(data.get("quota_checking", False))
    error = str(data.get("quota_error") or "").strip()
    stale = bool(data.get("quota_stale", False))

    if checking:
        if has_cached and time_label:
            return "checking", f"正在刷新额度（先展示 {time_label} 的缓存）…"
        if has_cached:
            return "checking", "正在刷新额度（先展示上次缓存）…"
        return "checking", "正在查询 CLI 额度…"

    if error:
        if has_cached and time_label:
            return "error", f"刷新失败，保留 {time_label} 的额度：{error}"
        if has_cached:
            return "error", f"刷新失败，已保留上次额度：{error}"
        return "error", error

    if not ready and not has_cached:
        return "offline", reason or "CLI 未就绪"

    if has_cached:
        if stale:
            return "stale", f"缓存于 {time_label}（已过期，建议刷新）" if time_label else "缓存已过期，建议刷新"
        return "ok", f"更新于 {time_label}" if time_label else "额度已更新"

    return "empty", "还未查询额度"


def prefer_cli_quota(
    file_telemetry: dict[str, Any],
    cli_snapshot: dict[str, Any],
    *,
    max_age_sec: float = _FRESH_TTL,
    cache_stale_sec: float = _CACHE_STALE_TTL,
    now_ts: float | None = None,
) -> dict[str, Any]:
    """Merge file-backed telemetry with live CLI /usage snapshot.

    Always prioritizes valid, non-expired live CLI /usage over older or stale
    `agy-telemetry-cache` data so stale cache percentages never pull down fresh
    CLI quota readings. Preserves cached groups and timestamps while refreshing
    or when a probe fails.
    """
    ref = time.time() if now_ts is None else now_ts
    merged = dict(file_telemetry or {})
    file_groups = merged.get("quota_groups") if isinstance(merged.get("quota_groups"), list) else []
    cli_groups = cli_snapshot.get("quota_groups") if isinstance(cli_snapshot.get("quota_groups"), list) else []
    cli_checked_at = str(cli_snapshot.get("quota_checked_at") or "")
    cli_ts = parse_iso_ts(cli_checked_at)
    file_ts = parse_iso_ts(merged.get("quota_checked_at"))
    file_source = str(merged.get("quota_source") or "").strip().lower()
    file_is_cache = file_source in ("", "agy-telemetry-cache", "cache")
    file_stale = bool(merged.get("quota_stale")) or (file_ts > 0 and (ref - file_ts) > cache_stale_sec)

    cli_has_valid = bool(cli_groups) and any(
        _active_group_windows(g, ref) for g in cli_groups if isinstance(g, dict)
    )
    file_has_valid = bool(file_groups) and any(
        _active_group_windows(g, ref) for g in file_groups if isinstance(g, dict)
    )
    cli_fresh = is_fresh_cli_snapshot(cli_snapshot, max_age_sec=max_age_sec, now_ts=ref)
    use_cli_primary = cli_has_valid and (
        cli_fresh or file_is_cache or file_stale or cli_ts >= file_ts
    )

    if cli_groups and (cli_has_valid or not file_groups or cli_ts >= file_ts):
        merged["quota_groups"] = cli_groups
    else:
        merged["quota_groups"] = file_groups

    quota_err = str(cli_snapshot.get("quota_error") or "")
    merged["quota_error"] = quota_err
    merged["quota_error_kind"] = str(
        cli_snapshot.get("quota_error_kind") or (_classify_error_kind(quota_err) if quota_err else "")
    )
    merged["quota_checking"] = bool(cli_snapshot.get("quota_checking", False))
    merged["quota_coalesced"] = bool(cli_snapshot.get("quota_coalesced", False))

    if use_cli_primary:
        q5 = _cli_groups_to_window_summary(cli_groups, "5h", ref)
        q7 = _cli_groups_to_window_summary(cli_groups, "7d", ref)
        merged["quota_5h"] = q5
        merged["quota_7d"] = q7
        merged["quota_5h_percent"] = q5["percent"]
        merged["quota_7d_percent"] = q7["percent"]
        merged["matched_model_quota"] = None
        merged["quota_checked_at"] = cli_checked_at
        merged["quota_source"] = "cli_usage"
        merged["quota_stale"] = False
        merged["has_quota"] = True
    elif cli_checked_at and cli_ts >= file_ts:
        merged["quota_checked_at"] = cli_checked_at
    elif (file_stale or bool(cli_groups)) and not cli_has_valid and not file_has_valid:
        merged["quota_stale"] = True

    status, status_text = compute_quota_status(merged)
    merged["quota_status"] = status
    merged["quota_status_text"] = status_text
    return merged


def enrich_cli_telemetry(
    cli_snapshot: dict[str, Any] | None = None,
    *,
    now_ts: float | None = None,
) -> dict[str, Any]:
    """Normalize a CLI quota snapshot into full window telemetry (5h/7d/has_quota)."""
    empty_win = {"percent": None, "reset_time": "", "models": [], "pools": []}
    base: dict[str, Any] = {
        "has_quota": False,
        "quota_stale": False,
        "quota_source": "",
        "quota_checked_at": "",
        "quota_error": "",
        "quota_error_kind": "",
        "quota_checking": False,
        "quota_coalesced": False,
        "quota_status": "empty",
        "quota_status_text": "还未查询额度",
        "quota_groups": [],
        "quota_5h": {**empty_win, "models": [], "pools": []},
        "quota_7d": {**empty_win, "models": [], "pools": []},
        "quota_5h_percent": None,
        "quota_7d_percent": None,
        "matched_model_quota": None,
    }
    snap = cli_snapshot if isinstance(cli_snapshot, dict) else {}
    return prefer_cli_quota(base, snap, now_ts=now_ts)


def _reset_iso(value: Any) -> str:
    try:
        if isinstance(value, (float, int)):
            parsed = datetime.fromtimestamp(value, timezone.utc)
        else:
            parsed = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
        return parsed.isoformat() if parsed.tzinfo and parsed.timestamp() > 86400 else ""
    except (TypeError, ValueError, OverflowError, OSError):
        return ""


def _window(percent: float, reset: Any) -> dict[str, Any]:
    return {"percent": round(min(100.0, max(0.0, percent)), 1), "reset_time": _reset_iso(reset)}


def _agy_group_models(group: dict[str, Any]) -> list[str]:
    reported = group.get("models")
    if isinstance(reported, list):
        names = [
            model if isinstance(model, str)
            else str(model.get("name") or model.get("display_name") or model.get("id") or "")
            for model in reported if isinstance(model, (str, dict))
        ]
    else:
        description = str(group.get("description") or "")
        match = re.fullmatch(r"\s*Models within this group\s*:\s*(.+?)\s*", description, re.IGNORECASE)
        names = match.group(1).split(",") if match else []
    return list(dict.fromkeys(value.strip() for value in names if value.strip()))


def parse_agy(payload: dict[str, Any]) -> list[dict[str, Any]]:
    if payload.get("status") != "SUCCESS":
        diagnostic = " ".join(
            str(payload.get(k, "")) for k in ("error", "message", "response", "finished_reason")
        ).lower()
        if "eligibility" in diagnostic:
            raise ValueError("Antigravity CLI 资格检查失败。可在该账号的终端运行 /usage 查看原因。")
        if any(
            tok in diagnostic
            for tok in (
                "auth",
                "unauthenticated",
                "sign in",
                "login",
                "logged in",
                "not logged",
                "unauthorized",
                "401",
                "403",
                "credential",
                "keyring",
                "oauth",
            )
        ):
            raise ValueError("Antigravity CLI 登录或鉴权检查失败，请检查该槽位账号登录状态。")
        if "timeout" in diagnostic or "timed out" in diagnostic:
            raise ValueError("Antigravity CLI 额度查询超时，请稍后重试。")
        raise ValueError("Antigravity CLI 未返回可用额度，请检查登录和网络。")
    command = payload.get("command") or {}
    if command.get("name") != "usage":
        raise ValueError("当前 CLI 未提供结构化 /usage 结果。")
    rows = []
    for group in (command.get("data") or {}).get("groups", []):
        windows = {}
        for bucket in group.get("buckets", []):
            window = {"5h": "5h", "weekly": "7d", "7d": "7d"}.get(bucket.get("window"))
            fraction = bucket.get("remaining_fraction")
            if window and isinstance(fraction, (int, float)) and math.isfinite(fraction):
                windows[window] = _window(fraction * 100, bucket.get("reset_time"))
        if windows:
            rows.append({
                "name": str(group.get("name") or "Antigravity"),
                "models": _agy_group_models(group),
                "windows": windows,
            })
    return rows


def parse_codex(payload: dict[str, Any]) -> list[dict[str, Any]]:
    rows = []
    limits = payload.get("rateLimits") or {}
    buckets = payload.get("rateLimitsByLimitId") or {}
    snapshots = {**buckets}
    if limits:
        snapshots = {"codex": limits, **{key: value for key, value in snapshots.items() if key != "codex"}}
    for key, data in snapshots.items():
        windows = {}
        for period in ("primary", "secondary"):
            bucket = data.get(period) or {}
            window = {300: "5h", 10080: "7d"}.get(bucket.get("windowDurationMins"))
            used = bucket.get("usedPercent")
            if window and isinstance(used, (int, float)) and math.isfinite(used):
                windows[window] = _window(100 - used, bucket.get("resetsAt"))
        if windows:
            rows.append({"name": str(data.get("limitName") or ("Codex" if key == "codex" else key)), "windows": windows})
    return rows


def _codex_request(exe: str, method: str, params: dict[str, Any]) -> dict[str, Any]:
    messages = [
        {"id": 1, "method": "initialize", "params": {"clientInfo": {"name": "agy_task_board", "version": "1.3.0"}}},
        {"method": "initialized"},
        {"id": 2, "method": method, "params": params},
    ]
    replies: queue.Queue[dict[str, Any]] = queue.Queue()
    with subprocess.Popen(
        [exe, "app-server", "--listen", "stdio://"],
        cwd=Path.home(), stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
        text=True, encoding="utf-8", errors="replace",
        creationflags=subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0,
    ) as proc:
        def read_replies() -> None:
            try:
                for line in proc.stdout:
                    try:
                        response = json.loads(line)
                    except ValueError:
                        continue
                    if isinstance(response, dict) and response.get("id") == 2:
                        replies.put(response)
                        return
            finally:
                replies.put({})

        reader = threading.Thread(target=read_replies, daemon=True)
        reader.start()
        try:
            for message in messages:
                proc.stdin.write(json.dumps(message) + "\n")
            proc.stdin.flush()
            reply = replies.get(timeout=12)
            result = reply.get("result")
            return result if isinstance(result, dict) else {}
        finally:
            if proc.poll() is None:
                proc.kill()
            proc.wait(timeout=4)
            reader.join(timeout=1)



def read_codex(exe: str) -> list[dict[str, Any]]:
    result = _codex_request(exe, "account/rateLimits/read", {})
    if not result:
        raise ValueError("Codex CLI 未返回额度，请检查登录和账户方案。")
    return parse_codex(result)


def read_codex_models(exe: str) -> list[dict[str, Any]]:
    models = []
    cursor = None
    while True:
        params: dict[str, Any] = {"limit": 100, "includeHidden": False}
        if cursor:
            params["cursor"] = cursor
        result = _codex_request(exe, "model/list", params)
        if not result:
            raise ValueError("Codex CLI 未返回模型目录。")
        for entry in result.get("data", []):
            model = entry.get("model")
            if isinstance(model, str) and model:
                models.append({"id": model, "name": str(entry.get("displayName") or model)})
        next_cursor = result.get("nextCursor")
        if not next_cursor or next_cursor == cursor:
            return list({entry["id"]: entry for entry in models}.values())
        cursor = next_cursor


def _run(key: tuple[str, str], probe: Callable[[], list[dict[str, Any]]]) -> None:
    kind, _slot = key
    label = "模型" if kind == "models" else "额度"
    update: dict[str, Any] = {}
    try:
        entries = probe()
        if not entries:
            raise ValueError("CLI 未返回可选模型。" if kind == "models" else "CLI 未返回 5h 或 7d 额度。")
        update = {
            "entries": entries,
            "checked_at": datetime.now(timezone.utc).isoformat(),
            "error": "",
            "error_kind": "",
        }
    except (subprocess.TimeoutExpired, queue.Empty):
        update = {
            "error": f"CLI {label}查询超时，请稍后重试。",
            "error_kind": "timeout",
        }
    except ValueError as exc:
        msg = str(exc)
        update = {
            "error": msg,
            "error_kind": _classify_error_kind(msg, exc),
        }
    except (OSError, subprocess.SubprocessError) as exc:
        update = {
            "error": f"暂时无法读取 CLI {label}，请检查登录和网络后重试。",
            "error_kind": _classify_error_kind(str(exc), exc) or "network",
        }
    except Exception as exc:
        update = {
            "error": f"CLI {label}格式暂时无法读取。",
            "error_kind": _classify_error_kind(str(exc), exc) or "format",
        }
    finally:
        with _lock:
            if update:
                _cache.setdefault(key, {}).update(update, attempted_at=time.monotonic())
            _checking.discard(key)
            _idle.notify_all()


@contextmanager
def pause_slot_probes(slot: str, timeout: float = 10.0):
    """Wait for this process's quota/model probes without killing any CLI."""
    deadline = time.monotonic() + max(0.0, timeout)
    with _idle:
        if slot in _paused_slots:
            raise ValueError("该槽位正在处理，请稍后再试。")
        _paused_slots.add(slot)
    try:
        with _idle:
            while any(active_slot == slot for _, active_slot in _checking):
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise ValueError("该槽位正在查询额度或模型，请等查询结束后重试删除。")
                _idle.wait(remaining)
        yield
    finally:
        with _idle:
            _paused_slots.discard(slot)
            _idle.notify_all()


def _cached(kind: str, slot: str, probe: Callable[[], list[dict[str, Any]]] | None, force: bool) -> dict[str, Any]:
    key = (kind, slot)
    with _lock:
        cached = _cache.get(key, {})
        interval = _RETRY_INTERVAL if cached.get("error") else (_REFRESH_INTERVAL if kind == "quota" else 300)
        expired = time.monotonic() - cached.get("attempted_at", -interval) >= interval
        already_checking = key in _checking
        coalesced = False
        if probe and slot not in _paused_slots:
            if already_checking:
                coalesced = True
            elif force or expired:
                if cached:
                    cached["error"] = ""
                    cached["error_kind"] = ""
                _checking.add(key)
                threading.Thread(target=_run, args=(key, probe), daemon=True).start()
        return {
            "entries": list(cached.get("entries", [])),
            "checked_at": cached.get("checked_at", ""),
            "error": cached.get("error", ""),
            "error_kind": cached.get("error_kind", ""),
            "checking": key in _checking,
            "coalesced": coalesced,
        }


def snapshot(slot: str, probe: Callable[[], list[dict[str, Any]]] | None = None, force: bool = False) -> dict[str, Any]:
    value = _cached("quota", slot, probe, force)
    snap: dict[str, Any] = {
        "quota_groups": value["entries"],
        "quota_checked_at": value["checked_at"],
        "quota_error": value["error"],
        "quota_error_kind": value["error_kind"],
        "quota_checking": value["checking"],
        "quota_coalesced": value["coalesced"],
        "quota_source": "cli_usage" if value["entries"] else "",
    }
    status, status_text = compute_quota_status(snap)
    snap["quota_status"] = status
    snap["quota_status_text"] = status_text
    return snap


def model_catalog(slot: str, probe: Callable[[], list[dict[str, Any]]] | None, force: bool = False) -> dict[str, Any]:
    value = _cached("models", slot, probe, force)
    return {
        "models": value["entries"],
        "error": value["error"],
        "checking": value["checking"],
        "coalesced": value["coalesced"],
    }
