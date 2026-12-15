"""Official Antigravity CLI (agy) multi-account runner.

Invokes official `agy` across cross-platform native CLI, Windows legacy slots,
and WSL2 isolated Linux users.
"""

from __future__ import annotations

import json
import os
import re
import shlex
import socket
import shutil
try:
    import sqlite3
except ImportError:
    sqlite3 = None  # type: ignore[assignment]
import subprocess
import sys
import tempfile
import threading
import time
import urllib.request
from datetime import datetime
from pathlib import Path
from typing import Any, Callable
from uuid import uuid4

_SCRIPTS_DIR = str(Path(__file__).resolve().parent)
if _SCRIPTS_DIR not in sys.path:
    sys.path.insert(0, _SCRIPTS_DIR)
import platform_paths
import gemini_session
import redaction
from backends import native as native_backend, windows as windows_backend, wsl as wsl_backend
import codex_runner
import dsh_runner
import project_context
import quota_probe
import quota_hook  # type: ignore
import wsl_agy_profiles

PLUGIN_ROOT = Path(__file__).resolve().parents[1]
PRESETS_FILE = PLUGIN_ROOT / "scripts" / "presets.json"
RUN_SLOT_PS1 = PLUGIN_ROOT / "scripts" / "run_slot.ps1"
_INITIAL_RUNS_ROOT = platform_paths.runs_dir()
_INITIAL_TELEMETRY_DIR = platform_paths.telemetry_dir()
_INITIAL_AGY1_CACHE = platform_paths.agy_telemetry_cache_path()
PUBLIC_RUNS_ROOT = _INITIAL_RUNS_ROOT
PUBLIC_TELEMETRY_DIR = _INITIAL_TELEMETRY_DIR
AGY1_TELEMETRY_CACHE = _INITIAL_AGY1_CACHE
AGY_IDLE_TIMEOUT_SECONDS = 25 * 60
_ORIG_WSL_READ_PROFILES = wsl_agy_profiles.read_profiles


def _runs_root() -> Path:
    if PUBLIC_RUNS_ROOT != _INITIAL_RUNS_ROOT:
        return PUBLIC_RUNS_ROOT
    return platform_paths.runs_dir()


def _telemetry_dir() -> Path:
    if PUBLIC_TELEMETRY_DIR != _INITIAL_TELEMETRY_DIR:
        return PUBLIC_TELEMETRY_DIR
    return platform_paths.telemetry_dir()


def _agy1_cache_path() -> Path:
    if AGY1_TELEMETRY_CACHE != _INITIAL_AGY1_CACHE:
        return AGY1_TELEMETRY_CACHE
    return platform_paths.agy_telemetry_cache_path()


def _load_registry_module() -> Any | None:
    try:
        from accounts import registry as acc_registry
        return acc_registry
    except ImportError:
        return None


def _list_dynamic_accounts() -> dict[str, dict[str, Any]]:
    accounts: dict[str, dict[str, Any]] = {}
    reg = _load_registry_module()
    if reg is not None and hasattr(reg, "list_accounts"):
        try:
            loaded = reg.list_accounts()
            if isinstance(loaded, dict):
                for sid, rec in loaded.items():
                    if isinstance(rec, dict):
                        accounts[str(sid)] = dict(rec)
        except Exception:
            pass
    # Preserve patched wsl_agy_profiles.read_profiles in tests or pre-registry setups on Windows.
    patched_wsl = wsl_agy_profiles.read_profiles is not _ORIG_WSL_READ_PROFILES
    if (reg is None or patched_wsl) and platform_paths.is_windows():
        try:
            for sid, name in wsl_agy_profiles.read_profiles().items():
                if sid not in accounts:
                    accounts[sid] = {
                        "slot": sid,
                        "name": str(name or sid),
                        "backend": "wsl",
                        "username": sid,
                        "distro": "",
                        "enabled": True,
                    }
        except Exception:
            pass
    return accounts


def _get_dynamic_account(slot: str) -> dict[str, Any]:
    reg = _load_registry_module()
    if reg is not None and hasattr(reg, "get_account"):
        return dict(reg.get_account(slot))
    dyn = _list_dynamic_accounts()
    if slot in dyn:
        return dict(dyn[slot])
    raise ValueError(f"未找到动态账号实例：{slot}。")


def _resolve_slot_backend(slot: str, cfg: dict[str, Any] | None = None) -> str:
    if slot and slot.startswith("agy-") and not wsl_agy_profiles.PROFILE_ID.fullmatch(slot):
        raise ValueError("该槽位已停止支持，请重新选择执行账号。")
    if cfg and cfg.get("backend"):
        return str(cfg["backend"]).strip().lower()
    if slot in ("codex", "dsh"):
        return "native"
    if slot == "agy1":
        return "native"
    if slot in ("agy2", "agy3", "agy4"):
        return "windows"
    if wsl_agy_profiles.PROFILE_ID.fullmatch(slot or ""):
        return "wsl"
    return "native"


def load_presets() -> dict[str, Any]:
    presets = json.loads(PRESETS_FILE.read_text(encoding="utf-8"))
    raw_slots = dict(presets.get("slots") or {})
    legacy_win = presets.get("legacy_windows_slots") or {}
    is_win = platform_paths.legacy_windows_enabled()

    out_slots: dict[str, Any] = {}
    for sid, cfg in raw_slots.items():
        if not isinstance(cfg, dict):
            continue
        item = dict(cfg)
        backend = str(item.get("backend") or ("windows" if sid in ("agy2", "agy3", "agy4") else "native")).strip().lower()
        if backend == "windows" and not is_win:
            continue
        item["backend"] = backend
        if sid == "agy1":
            item.setdefault("username", platform_paths.current_username())
            item.setdefault("enabled", True)
        out_slots[sid] = item

    # Retain configured legacy Windows slots (agy2..agy4) on Windows only; never expose fake Windows slots on Mac/Linux.
    if is_win:
        for sid in ("agy2", "agy3", "agy4"):
            if sid in out_slots:
                continue
            if platform_paths.is_legacy_windows_slot_configured(sid):
                base = dict(legacy_win.get(sid) or {})
                win_cfg = platform_paths.legacy_windows_slot_config(sid) or {}
                cands = platform_paths.collect_exe_candidates(win_cfg, base)
                exe_path = platform_paths.resolve_exe_from_candidates(cands, exists_fn=_safe_is_file)
                out_slots[sid] = {
                    "label": win_cfg.get("label") or base.get("label") or f"独立订阅号 ({sid})",
                    "short": win_cfg.get("short") or base.get("short") or sid.upper(),
                    "color": win_cfg.get("color") or base.get("color") or "#34d399",
                    "family": "agy",
                    "backend": "windows",
                    "win_user": win_cfg.get("win_user") or base.get("win_user") or sid,
                    "username": sid,
                    "exe": exe_path,
                    "exe_candidates": cands,
                    "credential_file": str(win_cfg.get("credential_file") or base.get("credential_file") or ""),
                    "enabled": True,
                }

    for slot, acc in _list_dynamic_accounts().items():
        backend = str(acc.get("backend") or _resolve_slot_backend(slot)).strip().lower()
        name = str(acc.get("name") or slot).strip()
        username = str(acc.get("username") or slot).strip()
        distro = str(acc.get("distro") or "").strip()
        enabled = bool(acc.get("enabled", True))
        suffix = ("WSL" if backend == "wsl" else backend.upper())
        out_slots[slot] = {
            "family": "agy",
            "label": f"{name} · {suffix}",
            "short": name,
            "color": "#38bdf8",
            "allow_failover": False,
            "backend": backend,
            "wsl": backend == "wsl",
            "username": username,
            "distro": distro,
            "enabled": enabled,
            "account": acc,
        }

    # Remap template/role references pointing to unconfigured legacy Windows slots -> agy1.
    fallback_agy = "agy1" if "agy1" in out_slots else next((k for k, v in out_slots.items() if v.get("family") == "agy"), "agy1")
    for role_cfg in (presets.get("roles") or {}).values():
        if isinstance(role_cfg, dict) and role_cfg.get("default_slot") in ("agy2", "agy3", "agy4") and role_cfg["default_slot"] not in out_slots:
            role_cfg["default_slot"] = fallback_agy
    for tpl in (presets.get("templates") or {}).values():
        if not isinstance(tpl, dict):
            continue
        for node in tpl.get("nodes") or []:
            if isinstance(node, dict) and node.get("slot") in ("agy2", "agy3", "agy4") and node["slot"] not in out_slots:
                node["slot"] = fallback_agy

    presets["slots"] = out_slots
    return presets


def _safe_is_file(path: str | Path) -> bool:
    return platform_paths.is_file_safe(path)


def find_pwsh() -> str:
    return platform_paths.find_pwsh()


def _read_json_file(path: Path) -> dict[str, Any]:
    try:
        if not path.is_file():
            return {}
        data = json.loads(path.read_text(encoding="utf-8", errors="replace"))
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


_METRICS_LOCKS: dict[str, threading.Lock] = {}
_METRICS_LOCKS_GUARD = threading.Lock()


def _slot_metrics_lock(slot_id: str) -> threading.Lock:
    with _METRICS_LOCKS_GUARD:
        lk = _METRICS_LOCKS.get(slot_id)
        if lk is None:
            lk = threading.Lock()
            _METRICS_LOCKS[slot_id] = lk
        return lk


def _write_json_atomic(path: Path, data: dict[str, Any]) -> None:
    tmp = path.with_name(f".{path.name}.{os.getpid()}.{threading.get_ident()}.{uuid4().hex[:6]}.tmp")
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
        for i in range(3):
            try:
                os.replace(tmp, path)
                return
            except PermissionError:
                time.sleep(0.02 * (i + 1))
        os.replace(tmp, path)
    except OSError:
        pass
    finally:
        try:
            if tmp.exists():
                tmp.unlink()
        except OSError:
            pass


def estimate_context_limit(model: str = "") -> int:
    m = (model or "").lower()
    if "claude" in m:
        return 200_000
    if any(k in m for k in ("gpt", "codex", "o1", "o3", "o4")):
        return 128_000
    return 1_000_000


def _pick_int(d: dict[str, Any], *keys: str) -> int:
    for k in keys:
        v = d.get(k)
        if v is not None and v != "":
            try:
                return max(0, int(v))
            except (TypeError, ValueError):
                continue
    return 0


def compute_usage_telemetry(usage: dict[str, Any] | None, duration_sec: float, model: str = "") -> dict[str, Any]:
    u = usage if isinstance(usage, dict) else {}
    inp = _pick_int(u, "input_tokens", "inputTokens", "prompt_tokens", "promptTokens")
    cached = _pick_int(
        u,
        "cache_read_input_tokens",
        "cache_read_tokens",
        "cached_tokens",
        "cacheReadInputTokens",
        "cachedInputTokens",
        "cacheReadTokens",
    )
    cache_create = _pick_int(
        u,
        "cache_creation_input_tokens",
        "cacheCreationInputTokens",
        "cache_write_tokens",
    )
    out = _pick_int(u, "output_tokens", "outputTokens", "completion_tokens", "completionTokens")
    total = _pick_int(u, "total_tokens", "totalTokens") or (inp + cached + cache_create + out)

    ctx_tokens = inp + cached + cache_create
    ctx_limit = estimate_context_limit(model)
    ctx_pct = round(min(100.0, (ctx_tokens / ctx_limit) * 100.0), 1) if ctx_limit > 0 and ctx_tokens > 0 else 0.0
    cache_hit = round((cached / ctx_tokens) * 100.0, 1) if ctx_tokens > 0 else 0.0
    tok_s = round(out / duration_sec, 1) if duration_sec > 0.05 and out > 0 else 0.0
    return {
        "input_tokens": inp,
        "cache_read_tokens": cached,
        "cache_creation_tokens": cache_create,
        "output_tokens": out,
        "total_tokens": total,
        "context_tokens": ctx_tokens,
        "context_limit": ctx_limit,
        "context_pct": ctx_pct,
        "cache_hit_rate": cache_hit,
        "tok_per_sec": tok_s,
        "model": model or "",
    }


def save_slot_metrics(slot_id: str, metrics: dict[str, Any]) -> None:
    if not slot_id or not metrics:
        return
    path = _telemetry_dir() / f"{slot_id}_metrics.json"
    with _slot_metrics_lock(slot_id):
        existing = _read_json_file(path)
        merged = dict(existing)
        has_ctx = int(metrics.get("context_tokens") or 0) > 0
        has_out = int(metrics.get("output_tokens") or 0) > 0
        for k in (
            "input_tokens",
            "cache_read_tokens",
            "cache_creation_tokens",
            "output_tokens",
            "total_tokens",
            "context_tokens",
            "context_limit",
            "context_pct",
            "cache_hit_rate",
            "tok_per_sec",
        ):
            val = metrics.get(k)
            if val is None:
                continue
            if k in ("cache_hit_rate", "context_pct", "context_tokens", "context_limit", "input_tokens", "cache_read_tokens", "cache_creation_tokens") and has_ctx:
                merged[k] = val
            elif k in ("tok_per_sec", "output_tokens") and has_out:
                merged[k] = val
            elif val != 0 or k not in merged:
                merged[k] = val
        if metrics.get("model"):
            merged["model"] = metrics["model"]
        merged["slot"] = slot_id
        merged["updated_at"] = time.time()
        _write_json_atomic(path, merged)


def _pool_display_name(labels: list[str]) -> str:
    joined = " ".join(labels).lower()
    if "argon" in joined and "claude" not in joined:
        return "Gemini 4 Argon"
    if "claude" in joined or "gpt" in joined:
        return "Claude 5.5 / GPT-OSS"
    if "carbon" in joined or "neon" in joined or "hydrogen" in joined or "flash" in joined:
        return "Gemini 4 (Carbon / Neon / Hydrogen / Flash)"
    return " / ".join(labels[:3]) + (f" (+{len(labels) - 3})" if len(labels) > 3 else "")


def _summarize_window_models(models: list[dict[str, Any]], window_name: str, now_ts: float | None = None) -> dict[str, Any]:
    ref = time.time() if now_ts is None else now_ts
    subset = [m for m in models if isinstance(m, dict) and m.get("window") == window_name]
    items: list[dict[str, Any]] = []
    percents: list[float] = []
    resets: list[str] = []
    seen_labels: set[str] = set()
    pools_map: dict[tuple[float, str], list[str]] = {}

    for m in subset:
        rt = str(m.get("resetTime") or "").strip()
        if rt and quota_probe.is_window_expired({"reset_time": rt}, ref):
            continue
        raw_label = str(m.get("label") or m.get("modelId") or "").strip()
        label = quota_hook._VARIANT_RE.sub("", raw_label).strip() or raw_label
        pct = m.get("remainingPercent")
        if pct is None and m.get("remainingFraction") is not None:
            try:
                pct = round(float(m["remainingFraction"]) * 100.0, 1)
            except (TypeError, ValueError):
                pct = None
        if pct is None:
            continue
        pct_f = round(float(pct), 1)
        percents.append(pct_f)
        if rt:
            resets.append(rt)
        key = label or str(m.get("modelId") or len(items))
        if key not in seen_labels:
            seen_labels.add(key)
            items.append({
                "label": label or key,
                "modelId": str(m.get("modelId") or ""),
                "percent": pct_f,
                "reset_time": rt,
                "variants": m.get("variants") if isinstance(m.get("variants"), list) else [raw_label],
            })
            pools_map.setdefault((pct_f, rt), []).append(label or key)

    if not items:
        return {"percent": None, "reset_time": "", "models": [], "pools": []}

    pools = [
        {
            "name": _pool_display_name(lbls),
            "percent": pct_k,
            "reset_time": rt_k,
            "models": lbls,
        }
        for (pct_k, rt_k), lbls in pools_map.items()
    ]
    return {
        "percent": round(min(percents), 1),
        "reset_time": min(resets) if resets else "",
        "models": items,
        "pools": pools,
    }


def match_model_quota(models: list[dict[str, Any]], model_name: str) -> dict[str, Any] | None:
    if not models:
        return None
    needle = (model_name or "").strip().lower()
    if needle:
        for m in models:
            lbl = str(m.get("label") or "").lower()
            mid = str(m.get("modelId") or "").lower()
            if needle == lbl or needle == mid:
                return m
        tokens = [t for t in needle.replace("_", "-").replace(" ", "-").split("-") if len(t) >= 3]
        best = None
        best_score = 0
        for m in models:
            hay = f"{m.get('label', '')} {m.get('modelId', '')}".lower()
            score = sum(1 for t in tokens if t in hay)
            if score > best_score:
                best_score = score
                best = m
        if best and best_score > 0:
            return best
    return None


_CLI_LOG_EMAIL_RE = re.compile(
    r"(?:authenticated successfully as |applyAuthResult:\s*email=)([A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,})"
)
_LOCAL_CLI_EMAIL_CACHE_LOCK = threading.Lock()
_LOCAL_CLI_EMAIL_CACHE: tuple[float, str] = (0.0, "")
_LOCAL_CLI_EMAIL_TTL = 30.0


def _read_local_cli_email() -> str:
    global _LOCAL_CLI_EMAIL_CACHE
    now = time.monotonic()
    with _LOCAL_CLI_EMAIL_CACHE_LOCK:
        ts, cached_val = _LOCAL_CLI_EMAIL_CACHE
        if ts > 0.0 and (now - ts) < _LOCAL_CLI_EMAIL_TTL:
            return cached_val
    found = ""
    log_dir = Path.home() / ".gemini" / "antigravity-cli" / "log"
    if log_dir.is_dir():
        try:
            logs = sorted(log_dir.glob("cli-*.log"), key=lambda p: p.stat().st_mtime, reverse=True)
        except OSError:
            logs = []
        for lp in logs[:3]:
            try:
                size = lp.stat().st_size
                with lp.open("rb") as fh:
                    if size <= 262_144:
                        raw = fh.read()
                    else:
                        head = fh.read(131_072)
                        fh.seek(max(0, size - 131_072))
                        raw = head + b"\n" + fh.read(131_072)
                text = raw.decode("utf-8", errors="replace")
            except OSError:
                continue
            matches = _CLI_LOG_EMAIL_RE.findall(text)
            if matches:
                found = matches[-1].strip()[:120]
                break
    with _LOCAL_CLI_EMAIL_CACHE_LOCK:
        _LOCAL_CLI_EMAIL_CACHE = (now, found)
    return found


def _read_persisted_slot_email(slot_id: str) -> str:
    if not slot_id:
        return ""
    email_file = _telemetry_dir() / f"{slot_id}_email.txt"
    try:
        if email_file.is_file():
            val = email_file.read_text(encoding="utf-8", errors="replace").strip()
            if val and "@" in val and "\n" not in val:
                return val[:120]
    except OSError:
        pass
    if slot_id == "agy1":
        return _read_local_cli_email()
    return ""


def read_slot_telemetry(slot_id: str) -> dict[str, Any]:
    codex_client = os.environ.get("AGY_CIRCUIT_CODEX_CLIENT") == "1"
    now_ts = time.time()
    telem_dir = _telemetry_dir()
    quota = _read_json_file(telem_dir / f"{slot_id}_quota.json")
    if slot_id == "agy1":
        cache_quota = _read_json_file(_agy1_cache_path())
        q_models = quota.get("models") if isinstance(quota.get("models"), list) else []
        c_models = cache_quota.get("models") if isinstance(cache_quota.get("models"), list) else []
        q_ts = quota_probe.parse_iso_ts(quota.get("checkedAtMs") or quota.get("checkedAt"))
        c_ts = quota_probe.parse_iso_ts(cache_quota.get("checkedAtMs") or cache_quota.get("checkedAt"))
        q_src = str(quota.get("source") or "").strip().lower()
        q_is_live = bool(q_models) and q_src not in ("", "agy-telemetry-cache", "cache")
        if not q_models and c_models:
            quota = {**cache_quota, "source": cache_quota.get("source") or "agy-telemetry-cache"}
        elif c_models and not q_is_live and c_ts > q_ts:
            quota = {**cache_quota, "source": cache_quota.get("source") or "agy-telemetry-cache"}

    checked_ts = quota_probe.parse_iso_ts(quota.get("checkedAtMs") or quota.get("checkedAt"))
    checked_at_str = str(quota.get("checkedAt") or "").strip()
    if not checked_at_str and checked_ts > 0:
        checked_at_str = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(checked_ts))
    quota_src = str(quota.get("source") or "").strip()
    cache_stale = bool(checked_ts > 0 and (now_ts - checked_ts) > quota_probe._CACHE_STALE_TTL)

    models = quota.get("models") if isinstance(quota.get("models"), list) else []
    q5 = _summarize_window_models(models, "5h", now_ts)
    q7 = _summarize_window_models(models, "7d", now_ts)
    all_windows_expired = bool(models) and q5["percent"] is None and q7["percent"] is None
    quota_stale = cache_stale or all_windows_expired

    metrics = _read_json_file(telem_dir / f"{slot_id}_metrics.json")
    model_name = str(metrics.get("model") or quota.get("activeModel") or "").strip()
    ctx_tokens = int(metrics.get("context_tokens") or 0)
    ctx_limit = int(metrics.get("context_limit") or estimate_context_limit(model_name))
    ctx_pct = float(metrics.get("context_pct") or (round(min(100.0, (ctx_tokens / ctx_limit) * 100.0), 1) if ctx_limit > 0 and ctx_tokens > 0 else 0.0))
    matched = match_model_quota(q5["models"] + q7["models"], model_name)

    base_telem: dict[str, Any] = {
        "has_quota": bool((q5["models"] or q7["models"] or quota.get("tierName")) and not all_windows_expired),
        "has_metrics": bool(metrics),
        "account_name": "" if codex_client else str(quota.get("accountName") or ""),
        "account_email": "" if codex_client else (str(quota.get("accountEmail") or quota.get("account_email") or "") or _read_persisted_slot_email(slot_id)),
        "tier": str(quota.get("tierName") or ""),
        "prompt_credits": quota.get("promptCredits"),
        "monthly_prompt_credits": quota.get("monthlyPromptCredits"),
        "flow_credits": quota.get("flowCredits"),
        "quota_groups": [],
        "quota_5h": q5,
        "quota_7d": q7,
        "quota_5h_percent": q5["percent"],
        "quota_7d_percent": q7["percent"],
        "matched_model_quota": matched,
        "context_tokens": ctx_tokens,
        "context_limit": ctx_limit,
        "context_pct": ctx_pct,
        "cache_hit_rate": float(metrics.get("cache_hit_rate") or 0.0),
        "tok_per_sec": float(metrics.get("tok_per_sec") or 0.0),
        "output_tokens": int(metrics.get("output_tokens") or 0),
        "model": model_name,
        "quota_source": quota_src,
        "quota_stale": quota_stale,
        "quota_checked_at": checked_at_str,
        "quota_error": "",
        "quota_error_kind": "",
        "quota_checking": False,
        "quota_coalesced": False,
        "updated_at": float(metrics.get("updated_at") or checked_ts or 0.0),
    }
    disk_groups = quota.get("quota_groups")
    if isinstance(disk_groups, list) and disk_groups:
        base_telem = quota_probe.prefer_cli_quota(
            base_telem,
            {
                "quota_groups": disk_groups,
                "quota_checked_at": checked_at_str,
                "quota_error": "",
                "quota_checking": False,
                "quota_source": "cli_usage",
            },
            now_ts=now_ts,
        )
    else:
        status, status_text = quota_probe.compute_quota_status(base_telem)
        base_telem["quota_status"] = status
        base_telem["quota_status_text"] = status_text
    return base_telem


def _is_current_os_slot(slot: str) -> bool:
    cur_user = platform_paths.current_username().strip().lower()
    return bool(cur_user and cur_user == (slot or "").strip().lower())


def _classify_agy_inspect_failure(slot: str, name: str, diag_text: str, *, is_current_slot: bool) -> str:
    low = (diag_text or "").lower()
    if "eligibility" in low:
        return "Antigravity CLI 资格检查失败。可在该账号的终端运行 /usage 查看原因。"
    if any(tok in low for tok in ("credential", "not logged in", "not authenticated", "unauthenticated", "logged in", "login", "auth", "sign in", "unauthorized", "401", "403", "keyring", "oauth")):
        return f"{slot} 账号鉴权或登录状态失效，请检查该槽位登录与凭据。"
    if "timeout" in low or "timed out" in low or "print_timeout" in low:
        return f"CLI {name}查询超时，请稍后重试。"
    if is_current_slot:
        return f"Antigravity CLI 暂时无法查询{name}，请检查登录和网络。"
    return f"该 Antigravity CLI 账号暂时无法查询{name}，请检查登录和网络。"


def _inspect_agy(slot: str, exe: str, name: str, args: list[str], switch: str) -> str:
    backend = _resolve_slot_backend(slot)
    if backend == "wsl":
        return wsl_agy_profiles.inspect(slot, args)
    if backend == "native" or _is_current_os_slot(slot):
        bin_path = (exe or "").strip() or native_backend.find_exe(slot)
        if not bin_path:
            raise ValueError(f"未找到 {slot} 官方 agy CLI 可执行文件。")
        cwd_dir = platform_paths.safe_inspect_cwd()
        completed = subprocess.run(
            [bin_path, *args], cwd=cwd_dir, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            text=True, encoding="utf-8", errors="replace", timeout=22,
            creationflags=platform_paths.no_window_flags(),
        )
        if completed.returncode:
            diag = "\n".join(x for x in (completed.stderr, completed.stdout) if x)
            raise ValueError(_classify_agy_inspect_failure(slot, name, diag, is_current_slot=True))
        return completed.stdout
    if not platform_paths.is_windows():
        raise ValueError(f"Windows 槽位 {slot} 仅支持 Windows 平台。")
    child_env = {**os.environ, "COMPUTERNAME": os.environ.get("COMPUTERNAME") or socket.gethostname()}
    runs_root = _runs_root()
    runs_root.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix="inspect-", dir=runs_root, ignore_cleanup_errors=True) as temp:
        path = Path(temp)
        if switch == "-ConversationCatalog" and os.name == "nt":
            owner = f"{os.environ['USERDOMAIN']}\\{os.environ['USERNAME']}"
            slot_user = f"{child_env['COMPUTERNAME']}\\{slot}"
            subprocess.run(
                ["icacls.exe", str(path), "/inheritance:r", "/grant:r",
                 f"{owner}:(OI)(CI)F", f"{slot_user}:(OI)(CI)RX"],
                stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, check=True, timeout=5,
                creationflags=platform_paths.no_window_flags(),
            )
        if switch == "-ConversationCatalog":
            current_cli = native_backend.find_exe("agy1")
            if _safe_is_file(current_cli):
                shutil.copyfile(current_cli, path / "agy-history.exe")
        input_file, output_file, error_file = (path / item for item in ("input.txt", "output.txt", "error.txt"))
        input_file.touch()
        command = [
            find_pwsh(), "-NoProfile", "-ExecutionPolicy", "Bypass", "-File", str(RUN_SLOT_PS1),
            "-Slot", slot, "-WorkDir", temp, "-PromptFile", str(input_file),
            "-StdoutFile", str(output_file), "-StderrFile", str(error_file), switch,
        ]
        completed = subprocess.run(
            command, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, env=child_env,
            text=True, encoding="utf-8", errors="replace", timeout=24,
            creationflags=platform_paths.no_window_flags(),
        )
        if completed.returncode:
            err_file_text = ""
            out_file_text = ""
            try:
                if error_file.is_file():
                    err_file_text = error_file.read_text(encoding="utf-8-sig", errors="replace")
            except OSError:
                pass
            try:
                if output_file.is_file():
                    out_file_text = output_file.read_text(encoding="utf-8-sig", errors="replace")
            except OSError:
                pass
            diag = "\n".join(x for x in (completed.stderr, err_file_text, out_file_text) if x)
            raise ValueError(_classify_agy_inspect_failure(slot, name, diag, is_current_slot=False))
        return output_file.read_text(encoding="utf-8-sig")


AGY_CONVERSATION_ID = re.compile(r"[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}", re.IGNORECASE)
_AGY_CONVERSATION_ROW = re.compile(
    rf"^(?P<id>{AGY_CONVERSATION_ID.pattern})\s+\S+\s+\S+\s+"
    r"(?P<modified>\d{4}-\d\d-\d\d\s\d\d:\d\d)\s+(?P<status>\S+)(?:\s+(?P<title>.*))?$",
    re.IGNORECASE,
)


def _read_summaries_db_workspaces(db_path: Path, *, read_only: bool = True) -> dict[str, str]:
    mapping: dict[str, str] = {}
    if sqlite3 is None or not db_path.is_file():
        return mapping
    conn = None
    try:
        if read_only:
            try:
                conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
            except sqlite3.OperationalError:
                conn = sqlite3.connect(f"file:{db_path}?mode=ro&immutable=1", uri=True)
        else:
            conn = sqlite3.connect(str(db_path))
        for cid, uris in conn.execute("SELECT conversation_id, workspace_uris FROM conversation_summaries"):
            if not cid or not uris:
                continue
            try:
                parsed = json.loads(uris)
            except ValueError:
                parsed = []
            if isinstance(parsed, list):
                first = next((str(u).strip() for u in parsed if isinstance(u, str) and u.strip()), "")
                if first:
                    decoded = project_context.decode_workspace_uri(first)
                    if decoded:
                        mapping[str(cid).lower()] = decoded
    except Exception:
        pass
    finally:
        if conn is not None:
            try:
                conn.close()
            except Exception:
                pass
    return mapping


def _local_user_workspaces() -> dict[str, str]:
    result: dict[str, str] = {}
    # Read antigravity first, then antigravity-cli so CLI DB takes precedence
    for sub in ("antigravity", "antigravity-cli"):
        result.update(_read_summaries_db_workspaces(Path.home() / ".gemini" / sub / "conversation_summaries.db"))
    return result


def _inspect_agy_with_workspaces(slot: str, exe: str) -> tuple[str, dict[str, str]]:
    backend = _resolve_slot_backend(slot)
    if backend == "wsl":
        text, raw_ws = wsl_agy_profiles.list_conversations_with_workspaces(slot)
        decoded_ws = {
            str(cid).lower(): project_context.decode_workspace_uri(uri)
            for cid, uri in raw_ws.items()
            if cid and uri
        }
        return text, {k: v for k, v in decoded_ws.items() if v}
    if backend == "native" or _is_current_os_slot(slot):
        text = _inspect_agy(
            slot, exe, "会话列表", ["conversations", "list", "--limit", "0", "--sort", "age"],
            "-ConversationCatalog",
        )
        return text, _local_user_workspaces()

    if not platform_paths.is_windows():
        raise ValueError(f"Windows 槽位 {slot} 仅支持 Windows 平台。")
    child_env = {**os.environ, "COMPUTERNAME": os.environ.get("COMPUTERNAME") or socket.gethostname()}
    runs_root = _runs_root()
    runs_root.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix="inspect-", dir=runs_root, ignore_cleanup_errors=True) as temp:
        path = Path(temp)
        summary_dir = path / "summary_db"
        summary_dir.mkdir(parents=True, exist_ok=True)
        if os.name == "nt":
            owner = f"{os.environ['USERDOMAIN']}\\{os.environ['USERNAME']}"
            slot_user = f"{child_env['COMPUTERNAME']}\\{slot}"
            subprocess.run(
                ["icacls.exe", str(path), "/inheritance:r", "/grant:r",
                 f"{owner}:(OI)(CI)F", f"{slot_user}:(OI)(CI)RX"],
                stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, check=True, timeout=5,
                creationflags=platform_paths.no_window_flags(),
            )
            subprocess.run(
                ["icacls.exe", str(summary_dir), "/inheritance:r", "/grant:r",
                 f"{owner}:(OI)(CI)F", f"{slot_user}:(OI)(CI)M"],
                stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, check=True, timeout=5,
                creationflags=platform_paths.no_window_flags(),
            )
        current_cli = native_backend.find_exe("agy1")
        if _safe_is_file(current_cli):
            shutil.copyfile(current_cli, path / "agy-history.exe")
        input_file, output_file, error_file = (path / item for item in ("input.txt", "output.txt", "error.txt"))
        input_file.touch()
        command = [
            find_pwsh(), "-NoProfile", "-ExecutionPolicy", "Bypass", "-File", str(RUN_SLOT_PS1),
            "-Slot", slot, "-WorkDir", temp, "-PromptFile", str(input_file),
            "-StdoutFile", str(output_file), "-StderrFile", str(error_file),
            "-ConversationCatalog", "-SummaryDbDir", str(summary_dir),
        ]
        completed = subprocess.run(
            command, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, env=child_env,
            text=True, encoding="utf-8", errors="replace", timeout=28,
            creationflags=platform_paths.no_window_flags(),
        )
        if completed.returncode:
            err_file_text = ""
            out_file_text = ""
            try:
                if error_file.is_file():
                    err_file_text = error_file.read_text(encoding="utf-8-sig", errors="replace")
            except OSError:
                pass
            try:
                if output_file.is_file():
                    out_file_text = output_file.read_text(encoding="utf-8-sig", errors="replace")
            except OSError:
                pass
            diag = "\n".join(x for x in (completed.stderr, err_file_text, out_file_text) if x)
            raise ValueError(_classify_agy_inspect_failure(slot, "会话列表", diag, is_current_slot=False))
        workspaces: dict[str, str] = {}
        for name in ("antigravity.db", "antigravity-cli.db"):
            workspaces.update(_read_summaries_db_workspaces(summary_dir / name, read_only=False))
        return output_file.read_text(encoding="utf-8-sig"), workspaces


def list_agy_conversations(slot: str, exe: str) -> list[dict[str, Any]]:
    text, workspaces = _inspect_agy_with_workspaces(slot, exe)
    rows = []
    for line in text.splitlines():
        match = _AGY_CONVERSATION_ROW.fullmatch(line.strip())
        if not match:
            continue
        modified = match["modified"]
        try:
            stamp = datetime.strptime(modified, "%Y-%m-%d %H:%M").timestamp()
        except ValueError:
            continue
        cid = match["id"].lower()
        workdir = workspaces.get(cid, "")
        ident = project_context.project_identity(workdir) if workdir else {"workdir": "", "project_name": "未归类", "project_key": ""}
        rows.append({
            "conversation_id": cid,
            "title": (match["title"] or "").strip()[:240],
            "status": match["status"][:32],
            "modified": modified,
            "updated_at": stamp,
            "slot": slot,
            "workdir": ident["workdir"],
            "project_name": ident["project_name"],
            "project_key": ident["project_key"],
        })
    if not rows and not re.search(r"(?:Saved conversations:\s*0\b|No saved conversations)", text, re.IGNORECASE):
        raise ValueError("该版本 CLI 的会话列表格式无法识别。")
    return sorted(rows, key=lambda item: item["updated_at"], reverse=True)


def _persist_cli_quota_snapshot(slot: str, groups: list[dict[str, Any]], account_email: str = "") -> None:
    if not slot or not groups:
        return
    path = _telemetry_dir() / f"{slot}_quota.json"
    with _slot_metrics_lock(f"{slot}_quota"):
        existing = quota_hook.without_ls_credentials(_read_json_file(path))
        now_iso = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
        merged = dict(existing)
        merged.update({
            "available": True,
            "reason": "ok",
            "slot": slot,
            "source": "cli_usage",
            "quota_groups": groups,
            "checkedAt": now_iso,
            "checkedAtMs": int(time.time() * 1000),
            "updatedAt": time.time(),
        })
        resolved_email = (account_email or "").strip() or str(existing.get("accountEmail") or "").strip() or _read_persisted_slot_email(slot)
        if resolved_email:
            merged["accountEmail"] = resolved_email
        _write_json_atomic(path, merged)


def read_agy_quota(slot: str, exe: str) -> list[dict[str, Any]]:
    output = _inspect_agy(slot, exe, "额度", ["--print", "/usage", "--output-format", "json", "--print-timeout", "12s"], "-Quota")
    try:
        payload = json.loads(output)
    except ValueError:
        raise ValueError("CLI 未返回结构化 /usage 结果。") from None
    groups = quota_probe.parse_agy(payload)
    if groups:
        email = ""
        try:
            backend = _resolve_slot_backend(slot)
            if backend == "wsl":
                email = wsl_agy_profiles.read_profile_email(slot)
            elif backend == "native" or _is_current_os_slot(slot):
                email = _read_local_cli_email()
            else:
                email = _read_persisted_slot_email(slot)
        except Exception:
            email = ""
        _persist_cli_quota_snapshot(slot, groups, account_email=email)
    return groups


def _persist_slot_models(slot: str, models: list[dict[str, Any]]) -> None:
    if not slot or not models:
        return
    path = _telemetry_dir() / f"{slot}_models.json"
    _write_json_atomic(path, {
        "slot": slot,
        "models": models,
        "checked_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "checked_at_ts": time.time(),
    })


def read_agy_models(slot: str, exe: str) -> list[dict[str, Any]]:
    output = _inspect_agy(slot, exe, "模型目录", ["models"], "-ModelCatalog")
    models = {}
    for line in output.splitlines():
        ident, delimiter, label = line.strip().partition("\t")
        if delimiter and label.strip() and re.fullmatch(r"[A-Za-z0-9._-]+", ident):
            models[ident] = {"id": ident, "name": label.strip()}
    result = list(models.values())
    if result:
        _persist_slot_models(slot, result)
    return result


def get_model_catalog(slot: str, start: bool = False, force: bool = False) -> dict[str, Any]:
    info = next((item for item in check_slots() if item["slot"] == slot), None)
    if not info:
        raise ValueError("未知 CLI 槽位。")
    if not info["ready"]:
        return {"models": [], "checking": False, "error": info["reason"] or "CLI 未就绪。"}
    if slot == "dsh":
        return {"models": [], "checking": False, "error": "DSH 节点使用 DSH 已配置的默认模型。"}
    exe = info["exe"]
    probe = None
    if start:
        probe = (lambda: quota_probe.read_codex_models(exe)) if slot == "codex" else (lambda: read_agy_models(slot, exe))
    cat = quota_probe.model_catalog(slot, probe, force)
    if not cat.get("models") and not force:
        disk = _read_json_file(_telemetry_dir() / f"{slot}_models.json")
        disk_models = disk.get("models")
        if isinstance(disk_models, list) and disk_models:
            cat = {**cat, "models": disk_models, "error": ""}
    return cat


_MODEL_CACHE_TTL = 1800.0


def _normalize_model_slug(text: str) -> str:
    raw = (text or "").strip().lower()
    if not raw:
        return ""
    raw = raw.replace("(", " ").replace(")", " ")
    raw = re.sub(r"[^a-z0-9]+", "-", raw).strip("-")
    return raw


def record_unavailable_model_from_error(slot: str, error_text: str) -> list[dict[str, Any]]:
    """Extract 'Available models:' from CLI stderr on invalid model selection and cache it."""
    if not slot or not error_text or "available models:" not in error_text.lower():
        return []
    lines = error_text.splitlines()
    collecting = False
    parsed: dict[str, dict[str, str]] = {}
    for raw in lines:
        stripped = raw.strip()
        if stripped.lower().startswith("available models:"):
            collecting = True
            continue
        if not collecting:
            continue
        if not stripped:
            if parsed:
                break
            continue
        if stripped.startswith(("{", "[", "error:", "agy_error:")):
            break
        ident, delim, label = stripped.partition("\t")
        if delim and label.strip():
            mid = ident.strip()
            mname = label.strip()
        else:
            mname = stripped
            mid = _normalize_model_slug(mname)
        if mid:
            parsed[mid] = {"id": mid, "name": mname}
    result = list(parsed.values())
    if result:
        _persist_slot_models(slot, result)
        with quota_probe._lock:
            quota_probe._cache[("models", slot)] = {
                "entries": result,
                "checked_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
                "error": "",
                "attempted_at": time.monotonic(),
            }
    return result


def get_slot_models(
    slot: str,
    *,
    probe_if_missing: bool = False,
    max_age_sec: float = _MODEL_CACHE_TTL,
    slots_snapshot: list[dict[str, Any]] | None = None,
) -> list[dict[str, Any]] | None:
    mem = quota_probe.model_catalog(slot, None, False).get("models")
    if isinstance(mem, list) and mem:
        return mem
    disk = _read_json_file(_telemetry_dir() / f"{slot}_models.json")
    disk_models = disk.get("models")
    disk_ts = float(disk.get("checked_at_ts") or 0.0)
    if isinstance(disk_models, list) and disk_models and (max_age_sec <= 0 or (time.time() - disk_ts) <= max_age_sec):
        return disk_models
    if not probe_if_missing or slot == "dsh":
        return disk_models if isinstance(disk_models, list) and disk_models else None
    slots = slots_snapshot if slots_snapshot is not None else check_slots()
    info = next((s for s in slots if s.get("slot") == slot), None)
    if not info or not info.get("ready") or not info.get("exe"):
        return None
    try:
        fetched = quota_probe.read_codex_models(info["exe"]) if slot == "codex" else read_agy_models(slot, info["exe"])
        if fetched:
            with quota_probe._lock:
                quota_probe._cache[("models", slot)] = {
                    "entries": fetched,
                    "checked_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
                    "error": "",
                    "attempted_at": time.monotonic(),
                }
            return fetched
    except Exception:
        pass
    return disk_models if isinstance(disk_models, list) and disk_models else None


def slot_supports_model(
    slot: str,
    model: str,
    *,
    probe_if_missing: bool = False,
    slots_snapshot: list[dict[str, Any]] | None = None,
) -> bool | None:
    """Check whether `slot` supports `model`. Returns True/False, or None if catalog is unknown."""
    clean_model = (model or "").strip()
    if not clean_model or slot == "dsh":
        return True
    catalog = get_slot_models(slot, probe_if_missing=probe_if_missing, slots_snapshot=slots_snapshot)
    if not catalog:
        return None
    target_low = clean_model.lower()
    target_slug = _normalize_model_slug(clean_model)
    target_base = _MODEL_EFFORT_SUFFIX_RE.sub("", target_slug)
    for entry in catalog:
        if not isinstance(entry, dict):
            continue
        mid = str(entry.get("id") or "").strip()
        mname = str(entry.get("name") or "").strip()
        if target_low in (mid.lower(), mname.lower()):
            return True
        id_slug = _normalize_model_slug(mid)
        name_slug = _normalize_model_slug(mname)
        if target_slug and target_slug in (id_slug, name_slug):
            return True
        # Match base model when caller omitted effort suffix (e.g. gemini-4-carbon -> gemini-4-carbon-high)
        if target_base == target_slug and target_base and (
            _MODEL_EFFORT_SUFFIX_RE.sub("", id_slug) == target_base
            or _MODEL_EFFORT_SUFFIX_RE.sub("", name_slug) == target_base
        ):
            return True
    return False


LOW_QUOTA_THRESHOLD = 10.0
CRITICAL_QUOTA_THRESHOLD = 5.0
WARN_QUOTA_THRESHOLD = 50.0
_MODEL_EFFORT_SUFFIX_RE = re.compile(r"-(low|medium|high|xhigh|max)$", re.IGNORECASE)


def compute_slot_health(
    ready: bool,
    effective_quota_pct: float | None,
    low_threshold: float = 15.0,
    warn_threshold: float = WARN_QUOTA_THRESHOLD,
    *,
    is_dsh: bool = False,
) -> str:
    """Classify slot health into offline | na | unknown | low | warn | ok (v3.0 UI contract)."""
    if not ready:
        return "offline"
    if is_dsh:
        return "na"
    if effective_quota_pct is None:
        return "unknown"
    if effective_quota_pct < low_threshold:
        return "low"
    if effective_quota_pct < warn_threshold:
        return "warn"
    return "ok"


def slot_family(slot: str) -> str:
    s = (slot or "").strip().lower()
    if not s:
        return ""
    try:
        cfg = load_presets().get("slots", {}).get(s)
        if isinstance(cfg, dict) and cfg.get("family"):
            return str(cfg["family"]).strip().lower()
    except Exception:
        pass
    if s.startswith("agy"):
        return "agy"
    if s == "codex" or s.startswith("codex"):
        return "codex"
    if s == "dsh" or s.startswith("dsh"):
        return "dsh"
    return s


def agy_supports_effort_flag(model: str, effort: str | None = None) -> bool:
    m = (model or "").strip()
    if not m:
        return False
    if effort is not None and not str(effort).strip():
        return False
    low = m.lower()
    if _MODEL_EFFORT_SUFFIX_RE.search(m) or "orchestrator" in low or "gpt-oss" in low:
        return False
    return True


def _to_float_pct(val: Any) -> float | None:
    if val is None or val == "" or isinstance(val, bool):
        return None
    try:
        return round(float(val), 1)
    except (TypeError, ValueError):
        return None


def _extract_group_pct(g: dict[str, Any], now_ts: float | None = None) -> float | None:
    if not isinstance(g, dict):
        return None
    win_pcts: list[float] = []
    windows = g.get("windows")
    if isinstance(windows, dict):
        for w in windows.values():
            if isinstance(w, dict):
                if quota_probe.is_window_expired(w, now_ts):
                    continue
                wp = _to_float_pct(
                    w.get("percent")
                    if w.get("percent") is not None
                    else w.get("remaining_percent")
                    if w.get("remaining_percent") is not None
                    else w.get("remainingPercent")
                )
                if wp is not None:
                    win_pcts.append(wp)
    if win_pcts:
        return round(min(win_pcts), 1)
    if isinstance(windows, dict) and windows:
        # All windows in this group were expired
        return None
    pct = _to_float_pct(
        g.get("percent")
        if g.get("percent") is not None
        else g.get("remaining_percent")
        if g.get("remaining_percent") is not None
        else g.get("remainingPercent")
    )
    if pct is None and g.get("remainingFraction") is not None:
        frac = _to_float_pct(g.get("remainingFraction"))
        if frac is not None:
            pct = round(frac * 100.0, 1)
    return pct


_GENERIC_MODEL_TOKENS = {"low", "medium", "high", "xhigh", "max", "model", "models"}
_VENDOR_MODEL_TOKENS = {"gemini", "claude", "gpt", "openai", "anthropic"}


def slot_effective_quota_pct(slot_info: dict[str, Any], model: str = "") -> float | None:
    if not isinstance(slot_info, dict):
        return None
    telem = slot_info.get("telemetry") if isinstance(slot_info.get("telemetry"), dict) else slot_info
    if not isinstance(telem, dict):
        return None

    now_ts = time.time()
    needle = _MODEL_EFFORT_SUFFIX_RE.sub("", (model or "").strip()).lower()
    tokens = [
        t for t in needle.replace("_", "-").replace(" ", "-").split("-")
        if len(t) >= 3 and t not in _GENERIC_MODEL_TOKENS
    ] if needle else []
    specific_tokens = [t for t in tokens if t not in _VENDOR_MODEL_TOKENS]
    vendor_tokens = [t for t in tokens if t in _VENDOR_MODEL_TOKENS]

    cli_matched_specific: list[float] = []
    group_pcts: list[float] = []

    qgroups = telem.get("quota_groups")
    if isinstance(qgroups, list) and qgroups:
        scored_groups: list[tuple[int, float]] = []
        for g in qgroups:
            if not isinstance(g, dict):
                continue
            pct = _extract_group_pct(g, now_ts)
            if pct is None:
                continue
            group_pcts.append(pct)
            if needle:
                models_in_g = g.get("models") if isinstance(g.get("models"), list) else []
                hay_parts = [str(g.get("name") or ""), str(g.get("label") or "")]
                for m in models_in_g:
                    if isinstance(m, dict):
                        hay_parts.append(str(m.get("label") or ""))
                        hay_parts.append(str(m.get("modelId") or ""))
                    else:
                        hay_parts.append(str(m))
                hay = " ".join(hay_parts).lower()
                score = 0
                if needle in hay:
                    score = 100
                else:
                    spec_hits = sum(1 for t in specific_tokens if t in hay)
                    if spec_hits > 0:
                        score = spec_hits * 10
                    elif not specific_tokens and vendor_tokens:
                        vend_hits = sum(1 for t in vendor_tokens if t in hay)
                        if vend_hits > 0:
                            score = vend_hits
                if score > 0:
                    scored_groups.append((score, pct))
        if scored_groups:
            best_score = max(s for s, _ in scored_groups)
            cli_matched_specific.extend(p for s, p in scored_groups if s == best_score)

    # Prioritize live, non-expired CLI /usage quota groups strictly over legacy file cache
    if cli_matched_specific:
        return round(min(cli_matched_specific), 1)
    if group_pcts and (not model or str(telem.get("quota_source") or "").lower() == "cli_usage"):
        return round(min(group_pcts), 1)
    if group_pcts:
        # Valid non-expired CLI groups exist; prefer them over potentially stale cache
        return round(min(group_pcts), 1)

    # Fallback to file telemetry only when no live CLI quota_groups are available and cache is not stale
    if telem.get("quota_stale"):
        return None
    checked_ts = quota_probe.parse_iso_ts(telem.get("quota_checked_at"))
    if checked_ts > 0 and (now_ts - checked_ts) > quota_probe._CACHE_STALE_TTL:
        return None

    matched_specific: list[float] = []
    q5 = telem.get("quota_5h") if isinstance(telem.get("quota_5h"), dict) else {}
    q7 = telem.get("quota_7d") if isinstance(telem.get("quota_7d"), dict) else {}
    if model:
        for qwin in (q5, q7):
            win_models = [
                m for m in qwin.get("models", [])
                if isinstance(m, dict) and not quota_probe.is_window_expired(m, now_ts)
            ] if isinstance(qwin.get("models"), list) else []
            if win_models:
                matched = match_model_quota(win_models, model)
                if isinstance(matched, dict):
                    pct = _to_float_pct(matched.get("percent"))
                    if pct is not None:
                        matched_specific.append(pct)

    if matched_specific:
        return round(min(matched_specific), 1)

    candidates: list[float] = []
    mmq = telem.get("matched_model_quota")
    if isinstance(mmq, dict) and not quota_probe.is_window_expired(mmq, now_ts):
        p = _to_float_pct(mmq.get("percent"))
        if p is not None:
            candidates.append(p)
    for win_key, pct_key in (("quota_5h", "quota_5h_percent"), ("quota_7d", "quota_7d_percent")):
        qwin = telem.get(win_key) if isinstance(telem.get(win_key), dict) else {}
        if qwin and quota_probe.is_window_expired(qwin, now_ts):
            continue
        p = _to_float_pct(telem.get(pct_key))
        if p is not None:
            candidates.append(p)
    if candidates:
        return round(min(candidates), 1)
    return None


def check_slots(
    active_counts: dict[str, int] | None = None,
    *,
    quota_slots: set[str] | None = None,
    force_quota: bool = False,
) -> list[dict[str, Any]]:
    presets = load_presets()
    counts = active_counts or {}
    result: list[dict[str, Any]] = []

    def _finalize_slot(entry: dict[str, Any]) -> dict[str, Any]:
        is_dsh = entry.get("slot") == "dsh"
        eff = None if is_dsh else slot_effective_quota_pct(entry)
        entry["effective_quota_pct"] = eff
        entry["low_quota_threshold"] = LOW_QUOTA_THRESHOLD
        entry["health"] = compute_slot_health(bool(entry.get("ready")), eff, is_dsh=is_dsh)
        telem = entry.get("telemetry")
        if isinstance(telem, dict):
            q_status, q_status_text = quota_probe.compute_quota_status(
                telem,
                ready=bool(entry.get("ready")),
                reason=str(entry.get("reason") or ""),
                is_dsh=is_dsh,
            )
            telem["quota_status"] = q_status
            telem["quota_status_text"] = q_status_text
        return entry

    for slot_id, cfg in presets.get("slots", {}).items():
        requested = quota_slots is not None and slot_id in quota_slots
        fam = str(cfg.get("family") or slot_family(slot_id)).strip().lower()
        backend = _resolve_slot_backend(slot_id, cfg)
        enabled = bool(cfg.get("enabled", True))
        username = str(cfg.get("username") or "").strip()
        distro = str(cfg.get("distro") or "").strip()
        if slot_id == "dsh":
            command = dsh_runner.find_dsh()
            dsh_telem = quota_probe.prefer_cli_quota(
                read_slot_telemetry(slot_id),
                {
                    "quota_groups": [],
                    "quota_error": "DSH headless 不提供额度读数",
                    "quota_checking": False,
                    "quota_coalesced": False,
                },
            )
            result.append(_finalize_slot({
                "slot": slot_id, "family": fam, "label": cfg["label"], "short": cfg["short"], "color": cfg["color"],
                "backend": "native",
                "username": username or platform_paths.current_username(),
                "distro": "",
                "enabled": True,
                "can_terminal": False,
                "logged_in": None,
                "exe": command[0] if command else "", "ready": bool(command),
                "reason": "" if command else "未找到 DSH headless CLI",
                "running_nodes": counts.get(slot_id, 0),
                "telemetry": dsh_telem,
            }))
            continue
        if slot_id == "codex":
            exe = codex_runner.find_codex()
            cli_snap = quota_probe.snapshot(
                slot_id, (lambda exe=exe: quota_probe.read_codex(exe)) if requested and exe else None, force_quota,
            )
            telemetry = quota_probe.prefer_cli_quota(read_slot_telemetry(slot_id), cli_snap)
            result.append(_finalize_slot({
                "slot": slot_id,
                "family": fam,
                "label": cfg["label"],
                "short": cfg["short"],
                "color": cfg["color"],
                "backend": "native",
                "username": username or platform_paths.current_username(),
                "distro": "",
                "enabled": True,
                "can_terminal": bool(exe),
                "logged_in": False if telemetry.get("quota_error_kind") == "auth" else None,
                "exe": exe,
                "ready": bool(exe),
                "reason": "" if exe else "未找到官方 Codex CLI",
                "running_nodes": counts.get(slot_id, 0),
                "telemetry": telemetry,
            }))
            continue

        telemetry = read_slot_telemetry(slot_id)
        if backend == "wsl":
            has_wsl = platform_paths.is_windows() and bool(shutil.which("wsl.exe"))
            exe_path = wsl_agy_profiles.SHARED_AGY if has_wsl else ""
            username = username or slot_id
            cli_snap = quota_probe.snapshot(
                slot_id,
                (lambda slot=slot_id, exe=exe_path: read_agy_quota(slot, exe)) if requested and has_wsl and enabled else None,
                force_quota,
            )
            telemetry = quota_probe.prefer_cli_quota(telemetry, cli_snap)
            logged_in = (
                False
                if telemetry.get("quota_error_kind") == "auth"
                else (True if (telemetry.get("has_quota") or telemetry.get("account_email")) else None)
            )
            can_terminal = bool(has_wsl and enabled)
            ready = bool(has_wsl and exe_path and enabled and (logged_in is not False))
            if not platform_paths.is_windows():
                reason = f"WSL 槽位 {slot_id} 仅支持 Windows 平台"
            elif not enabled:
                reason = f"WSL 账号 {slot_id} 已禁用"
            elif not has_wsl:
                reason = "未找到 WSL"
            elif logged_in is False:
                reason = f"WSL 账号 {slot_id} 尚未登录或凭据已失效"
            else:
                reason = ""
            result.append(_finalize_slot({
                "slot": slot_id,
                "family": fam,
                "label": cfg.get("label", slot_id),
                "short": cfg.get("short", slot_id.upper()),
                "color": cfg.get("color", "#38bdf8"),
                "allow_failover": cfg.get("allow_failover", False),
                "backend": "wsl",
                "username": username,
                "distro": distro,
                "enabled": enabled,
                "can_terminal": can_terminal,
                "logged_in": logged_in,
                "wsl": True,
                "exe": exe_path,
                "ready": ready,
                "reason": reason,
                "running_nodes": counts.get(slot_id, 0),
                "telemetry": telemetry,
            }))
            continue

        if backend == "windows":
            win_cfg = platform_paths.legacy_windows_slot_config(slot_id) or {}
            exe_path = platform_paths.resolve_slot_exe(cfg, win_cfg, exists_fn=_safe_is_file)
            cred_file = str(cfg.get("credential_file") or win_cfg.get("credential_file") or "")
            has_cred = True if (not cred_file or _is_current_os_slot(slot_id)) else _safe_is_file(cred_file)
            is_win = platform_paths.is_windows()
            ready = bool(is_win and exe_path and has_cred and enabled)
            if not is_win:
                reason = f"Windows 槽位 {slot_id} 仅支持 Windows 平台"
            elif not exe_path:
                reason = "未找到官方 agy.exe"
            elif not has_cred:
                reason = f"尚未保存 {slot_id} 登录凭据（请先运行一次 {slot_id}）"
            elif not enabled:
                reason = f"账号 {slot_id} 已禁用"
            else:
                reason = ""
            cli_snap = quota_probe.snapshot(
                slot_id,
                (lambda slot=slot_id, exe=exe_path: read_agy_quota(slot, exe)) if requested and ready else None,
                force_quota,
            )
            telemetry = quota_probe.prefer_cli_quota(telemetry, cli_snap)
            logged_in = False if (not has_cred or telemetry.get("quota_error_kind") == "auth") else True
            result.append(_finalize_slot({
                "slot": slot_id,
                "family": fam,
                "label": cfg.get("label", slot_id),
                "short": cfg.get("short", slot_id.upper()),
                "color": cfg.get("color", "#34d399"),
                "allow_failover": cfg.get("allow_failover", True),
                "backend": "windows",
                "username": username or str(cfg.get("win_user") or slot_id),
                "distro": "",
                "enabled": enabled,
                "can_terminal": False,
                "logged_in": logged_in,
                "wsl": False,
                "exe": exe_path,
                "ready": ready,
                "reason": reason,
                "running_nodes": counts.get(slot_id, 0),
                "telemetry": telemetry,
            }))
            continue

        # Native host AGY slot (`agy1`) across Windows / macOS / Linux
        exe_path = platform_paths.resolve_slot_exe(cfg, exists_fn=_safe_is_file)
        if not exe_path:
            exe_path = native_backend.find_exe(slot_id)
        cli_snap = quota_probe.snapshot(
            slot_id,
            (lambda slot=slot_id, exe=exe_path: read_agy_quota(slot, exe)) if requested and bool(exe_path) and enabled else None,
            force_quota,
        )
        telemetry = quota_probe.prefer_cli_quota(telemetry, cli_snap)
        local_email = _read_local_cli_email()
        if telemetry.get("quota_error_kind") == "auth":
            logged_in = False
        elif telemetry.get("has_quota") or telemetry.get("account_email") or local_email:
            logged_in = True
        else:
            logged_in = None
        ready = bool(exe_path and enabled and (logged_in is not False))
        can_terminal = bool(exe_path and enabled)
        if not exe_path:
            reason = "未找到官方 agy CLI"
        elif not enabled:
            reason = f"账号 {slot_id} 已禁用"
        elif logged_in is False:
            reason = "官方 agy CLI 尚未登录或凭据已失效，请先完成登录"
        else:
            reason = ""
        result.append(_finalize_slot({
            "slot": slot_id,
            "family": fam,
            "label": cfg.get("label", slot_id),
            "short": cfg.get("short", slot_id.upper()),
            "color": cfg.get("color", "#38bdf8"),
            "allow_failover": cfg.get("allow_failover", True),
            "backend": "native",
            "username": username or platform_paths.current_username(),
            "distro": "",
            "enabled": enabled,
            "can_terminal": can_terminal,
            "logged_in": logged_in,
            "wsl": False,
            "exe": exe_path,
            "ready": ready,
            "reason": reason,
            "running_nodes": counts.get(slot_id, 0),
            "telemetry": telemetry,
        }))
    return result


def _probe_slot_quota_live(slot_info: dict[str, Any], model: str = "") -> float | None:
    sid = str(slot_info.get("slot") or "").strip()
    exe = str(slot_info.get("exe") or "").strip()
    if not sid or not exe or not slot_info.get("ready") or slot_family(sid) != "agy":
        return None
    try:
        groups = read_agy_quota(sid, exe)
        if groups:
            now_iso = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
            with quota_probe._lock:
                quota_probe._cache[("quota", sid)] = {
                    "entries": groups,
                    "checked_at": now_iso,
                    "error": "",
                    "error_kind": "",
                    "attempted_at": time.monotonic(),
                }
            slot_info["telemetry"] = quota_probe.prefer_cli_quota(
                slot_info.get("telemetry") or {},
                {
                    "quota_groups": groups,
                    "quota_checked_at": now_iso,
                    "quota_error": "",
                    "quota_checking": False,
                    "quota_source": "cli_usage",
                },
            )
            return slot_effective_quota_pct(slot_info, model)
    except Exception:
        pass
    return None


def select_same_family_slot(
    preferred_slot: str,
    *,
    model: str = "",
    active_counts: dict[str, int] | None = None,
    exclude_slots: set[str] | None = None,
    low_threshold: float = LOW_QUOTA_THRESHOLD,
    force_switch: bool = False,
    slots_snapshot: list[dict[str, Any]] | None = None,
    probe_models: bool = False,
    probe_quota: bool = False,
) -> dict[str, Any]:
    if wsl_agy_profiles.PROFILE_ID.fullmatch(preferred_slot):
        return {"slot": preferred_slot, "switched": False, "from_slot": preferred_slot, "reason": "wsl_profile_pinned"}
    slots = slots_snapshot if slots_snapshot is not None else check_slots(active_counts=active_counts)
    fam = slot_family(preferred_slot)
    excluded = {str(s).strip() for s in (exclude_slots or set()) if str(s).strip()}
    counts = active_counts or {}

    preferred_info = next((item for item in slots if item.get("slot") == preferred_slot), None)
    preferred_ready = bool(preferred_info and preferred_info.get("ready"))
    preferred_supports = (
        slot_supports_model(preferred_slot, model, probe_if_missing=probe_models, slots_snapshot=slots)
        if (fam == "agy" and model and preferred_ready)
        else True
    )
    preferred_pct = slot_effective_quota_pct(preferred_info, model) if preferred_info else None
    if preferred_pct is None and probe_quota and preferred_ready and preferred_supports is not False and preferred_info:
        preferred_pct = _probe_slot_quota_live(preferred_info, model)

    if not force_switch and preferred_ready and preferred_slot not in excluded and preferred_supports is not False:
        if preferred_pct is None or preferred_pct >= low_threshold:
            return {
                "slot": preferred_slot,
                "switched": False,
                "from_slot": preferred_slot,
                "reason": "preferred_ok",
                "preferred_pct": preferred_pct,
                "chosen_pct": preferred_pct,
            }

    blocked = (excluded | {preferred_slot}) if (force_switch or preferred_supports is False) else set(excluded)
    candidates: list[dict[str, Any]] = []
    for item in slots:
        sid = str(item.get("slot") or "").strip()
        if not sid or sid in blocked:
            continue
        if sid != preferred_slot and not item.get("allow_failover", True):
            continue
        if not item.get("ready"):
            continue
        item_fam = str(item.get("family") or slot_family(sid)).strip().lower()
        if not fam or item_fam != fam:
            continue
        sup: bool | None = True
        if fam == "agy" and model:
            sup = slot_supports_model(sid, model, probe_if_missing=probe_models, slots_snapshot=slots)
            if sup is False:
                continue
        pct = slot_effective_quota_pct(item, model)
        if pct is None and probe_quota and fam == "agy":
            pct = _probe_slot_quota_live(item, model)
        if pct is not None and pct <= 0.0:
            health_tier = 2
        elif pct is not None and pct < low_threshold:
            health_tier = 1
        else:
            health_tier = 0
        score = pct if pct is not None else 50.0
        running = int(counts.get(sid, item.get("running_nodes", 0)) or 0)
        candidates.append({
            "slot": sid,
            "pct": pct,
            "sup": sup,
            "health_tier": health_tier,
            "score": score,
            "running": running,
        })

    if not candidates:
        return {
            "slot": preferred_slot,
            "switched": False,
            "from_slot": preferred_slot,
            "reason": "no_same_family_candidate",
            "preferred_pct": preferred_pct,
            "chosen_pct": preferred_pct,
        }

    candidates.sort(key=lambda x: (
        x["health_tier"],
        0 if x["sup"] is True else 1,
        -x["score"],
        x["running"],
        0 if x["slot"] == preferred_slot else 1,
        x["slot"],
    ))
    best = candidates[0]
    # Avoid switching away from a model-compatible preferred slot onto an equally exhausted (0%) candidate unless forced
    if (
        not force_switch
        and preferred_ready
        and preferred_supports is not False
        and preferred_slot not in excluded
        and best["pct"] is not None
        and best["pct"] <= 0.0
        and (preferred_pct is not None and preferred_pct >= best["pct"])
    ):
        return {
            "slot": preferred_slot,
            "switched": False,
            "from_slot": preferred_slot,
            "reason": "preferred_best_available",
            "preferred_pct": preferred_pct,
            "chosen_pct": preferred_pct,
        }
    switched = best["slot"] != preferred_slot
    if preferred_supports is False and switched:
        reason = f"{preferred_slot} 不支持模型 {model}，自动切换至 {best['slot']}"
    elif force_switch and switched:
        reason = f"{preferred_slot} 模型不可用或额度受限，自动切换至 {best['slot']}"
    elif not preferred_ready:
        reason = f"{preferred_slot} 未就绪，自动切换至 {best['slot']}"
    elif preferred_slot in excluded:
        reason = f"避开不可用槽位 {preferred_slot}，切换至 {best['slot']}"
    elif switched:
        pct_note = f"（{preferred_pct}% -> {best['pct']}%）" if preferred_pct is not None and best["pct"] is not None else ""
        reason = f"启动前低额预检自动切换 {preferred_slot} -> {best['slot']}{pct_note}"
    else:
        reason = "preferred_best_available"
    return {
        "slot": best["slot"],
        "switched": switched,
        "from_slot": preferred_slot,
        "reason": reason,
        "preferred_pct": preferred_pct,
        "chosen_pct": best["pct"],
    }


def is_model_unavailable_error(error_text: str, status: str = "") -> bool:
    if (status or "").upper() == "WAITING":
        return False
    low = (error_text or "").lower()
    if not low:
        return False
    if any(k in low for k in ("denied_actions", "需要审批", "approval", "permission")):
        return False
    markers = (
        "invalid model selection",
        "not recognized as a known model",
        "unknown model",
        "model not found",
        "model is not available",
        "model not available",
        "does not have access to model",
        "not supported for this account",
        "unsupported model",
        "eligibility check failed",
    )
    return any(m in low for m in markers)


# The hex suffix of a slot ID may contain 429.
_HTTP_429 = re.compile(r"(?<![a-z0-9_])(?:http)?429(?![a-z0-9_])", re.IGNORECASE | re.ASCII)


def is_quota_exhausted_error(error_text: str, status: str = "") -> bool:
    if (status or "").upper() == "WAITING":
        return False
    low = (error_text or "").lower()
    if not low:
        return False
    if any(k in low for k in ("denied_actions", "需要审批", "approval", "permission")):
        return False
    markers = (
        "quota",
        "rate limit",
        "rate_limit",
        "resource_exhausted",
        "capacity",
        "exhausted",
        "usage limit",
        "too many requests",
        "overloaded",
        "credits balance",
        "too low to continue",
        "insufficient credits",
        "out of credits",
    )
    return bool(_HTTP_429.search(low)) or any(m in low for m in markers)


def is_failover_eligible_error(error_text: str, status: str = "") -> bool:
    return is_model_unavailable_error(error_text, status) or is_quota_exhausted_error(error_text, status)


def _tag_agy1_conversation(conversation_id: str, session_title: str) -> None:
    if not conversation_id or not session_title:
        return
    try:
        ls_addr = (os.environ.get("AGY_LS_ADDRESS") or os.environ.get("ANTIGRAVITY_LS_ADDRESS") or "").strip()
        csrf_token = (os.environ.get("AGY_CSRF_TOKEN") or os.environ.get("ANTIGRAVITY_CSRF_TOKEN") or "").strip()
        bases = quota_hook.local_ls_bases(ls_addr)
        if not bases or not csrf_token:
            return
        base_url = bases[0]
        url = f"{base_url}/product.v1.ConversationService/UpdateConversation"
        payload = {
            "conversationId": conversation_id,
            "annotations": {
                "title": session_title.strip()[:100],
                "tags": ["agy-circuit"],
            },
        }
        headers = {
            "Content-Type": "application/json",
            "Connect-Protocol-Version": "1",
        }
        headers["x-antigravity-csrf-token"] = csrf_token
        headers["x-codeium-csrf-token"] = csrf_token
        req = urllib.request.Request(
            url,
            data=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
            headers=headers,
            method="POST",
        )
        with quota_hook.open_local_rpc(req, timeout=0.8):
            pass
    except Exception:
        pass


def is_pause_or_limit_error(error_text: str, status: str = "") -> bool:
    if (status or "").upper() == "WAITING":
        return True
    low = (error_text or "").lower()
    markers = (
        "quota", "rate limit", "resource_exhausted", "capacity",
        "exhausted", "approval", "permission", "authentication required", "not authenticated",
        "usage limit", "not logged in", "login required", "401 unauthorized",
        "credits balance", "too low to continue", "insufficient credits",
    )
    return bool(_HTTP_429.search(low)) or any(m in low for m in markers)


def is_transient_eligibility_error(result: dict[str, Any]) -> bool:
    error = str(result.get("error") or "").lower()
    return (
        result.get("status") == "ERROR"
        and "eligibility check failed" in error
        and ": eof" in error
        and not any(result.get(key) for key in ("conversation_id", "response", "usage", "tool_calls"))
    )


_HOST_STREAM_WORKER = r"""
import json, os, re, signal, subprocess, sys, threading, time
from pathlib import Path

_PROXY_ENV_KEYS = (
    "AGY_DOCKER_HTTP_PROXY",
    "HTTP_PROXY",
    "HTTPS_PROXY",
    "ALL_PROXY",
    "FTP_PROXY",
    "http_proxy",
    "https_proxy",
    "all_proxy",
    "ftp_proxy",
)
_URL_SCHEME_PREFIXES = (
    b"http://",
    b"https://",
    b"socks4://",
    b"socks4a://",
    b"socks5://",
    b"socks5h://",
    b"ftp://",
)
_PROXY_KV_KEYS_BYTES = (
    b"AGY_DOCKER_HTTP_PROXY",
    b"HTTP_PROXY",
    b"HTTPS_PROXY",
    b"ALL_PROXY",
    b"NO_PROXY",
    b"FTP_PROXY",
)
_TRUNC_DELIMS = frozenset(b" \t\r\n\x0b\x0c\x22\x27\x5c<>,;{}[]" + bytes(range(0x20)) + b"\x7f")
_SCHEME_URL_CREDS_RE = re.compile(
    rb"([A-Za-z][A-Za-z0-9+.-]*://)([^/@\s\x00-\x1f\x7f\"'\\<>]+)@"
)
_TRUNCATED_URL_CREDS_RE = re.compile(
    rb"([A-Za-z][A-Za-z0-9+.-]*://)([^/@\s\x00-\x1f\x7f\"'\\<>\[\]:]+):([^\s\x00-\x1f\x7f\"'\\<>/@]*)(?=$|[\s\x00-\x1f\x7f\"'\\<>,;{}\[\]])"
)
_PROXY_KV_RE = re.compile(
    rb"\b((?:AGY_DOCKER_HTTP|HTTP|HTTPS|ALL|NO|FTP)_PROXY)\s*=\s*(?:\\\"(?:[^\"\\\r\n\x00-\x1f]|\\[^\"])*\\\"|\"[^\r\n\x00-\x1f\"]*\"|'[^'\r\n\x00-\x1f]*'|[^\s\"'`,;\\{}\[\]\x00-\x1f\x7f]+)",
    re.IGNORECASE,
)
_TAIL_URL_START_RE = re.compile(
    rb"[A-Za-z][A-Za-z0-9+.-]*:(?:/{0,2}|//[^/@\s\x00-\x1f\x7f\"'\\<>]*)$"
)
_TAIL_PROXY_KV_RE = re.compile(
    rb"(?:^|(?<=[^A-Za-z0-9_]))(?:AGY_DOCKER_HTTP|HTTP|HTTPS|ALL|NO|FTP)_PROXY(?:\s*|\s*=\s*(?:\\$|\\\"(?:[^\"\\\r\n\x00-\x1f]|\\[^\"])*\\?$|\"[^\r\n\x00-\x1f\"]*$|'[^'\r\n\x00-\x1f]*$|[^\s\"'`,;\\{}\[\]\x00-\x1f\x7f]*))$",
    re.IGNORECASE,
)


class _StreamRedactor:
    _MAX_HOLD = 2048

    def __init__(self):
        self._pending = b""

    def _secrets(self):
        vals = []
        seen = set()
        for k in _PROXY_ENV_KEYS:
            v = str(os.environ.get(k) or "").strip()
            if v:
                b = v.encode("utf-8", errors="ignore")
                if b and b not in seen:
                    seen.add(b)
                    vals.append(b)
        vals.sort(key=len, reverse=True)
        return vals

    def _redact_truncated(self, data, secrets):
        if not data:
            return b""

        def _redact_trunc_url(match):
            scheme, pw_or_port = match.group(1), match.group(3)
            full = match.group(0)
            is_port_digits = pw_or_port.isdigit() and 1 <= len(pw_or_port) <= 5
            if pw_or_port and is_port_digits:
                full_low = full.lower()
                if not any(
                    sec.lower().startswith(full_low + b"@")
                    or (b"@" not in sec and sec.lower().startswith(full_low))
                    for sec in secrets
                ):
                    return full
            return scheme + b"<redacted>"

        out = _TRUNCATED_URL_CREDS_RE.sub(_redact_trunc_url, data)
        if not secrets or b"://" not in out:
            return out

        for sec in secrets:
            scheme_pos = sec.find(b"://")
            if scheme_pos <= 0:
                continue
            cred_start = scheme_pos + 3
            at_pos = sec.find(b"@", cred_start)
            end_limit = at_pos if at_pos != -1 else len(sec)
            tail_secret = sec[cred_start:end_limit]
            if not tail_secret:
                continue
            scheme_low = sec[:cred_start].lower()
            pos = 0
            low_out = out.lower()
            while True:
                idx = low_out.find(scheme_low, pos)
                if idx < 0:
                    break
                val_start = idx + cred_start
                j = val_start
                n = len(out)
                while j < n and out[j] not in _TRUNC_DELIMS:
                    j += 1
                token = out[val_start:j]
                if token and tail_secret.startswith(token):
                    repl = out[idx:val_start] + b"<redacted>"
                    out = out[:idx] + repl + out[j:]
                    low_out = out.lower()
                    pos = idx + len(repl)
                else:
                    pos = val_start
        return out

    def _redact(self, data, secrets):
        if not data:
            return b""
        out = data
        for sec in secrets:
            if sec in out:
                out = out.replace(sec, b"<redacted>")
        out = _SCHEME_URL_CREDS_RE.sub(rb"\1<redacted>@", out)
        out = _PROXY_KV_RE.sub(rb"\1=<redacted>", out)
        out = self._redact_truncated(out, secrets)
        return out

    def redact_bytes(self, data):
        return self._redact(data, self._secrets())

    def _find_hold(self, buf, secrets):
        hold = len(buf)
        m_url = _TAIL_URL_START_RE.search(buf)
        if m_url:
            hold = min(hold, m_url.start())
        m_kv = _TAIL_PROXY_KV_RE.search(buf)
        if m_kv:
            hold = min(hold, m_kv.start())

        low_tail = buf[-10:].lower()
        for scheme in _URL_SCHEME_PREFIXES:
            max_k = min(len(low_tail), len(scheme) - 1)
            for k in range(max_k, 0, -1):
                if low_tail.endswith(scheme[:k]):
                    hold = min(hold, len(buf) - k)
                    break

        upper_tail = buf[-21:].upper()
        for key in _PROXY_KV_KEYS_BYTES:
            max_k = min(len(upper_tail), len(key))
            for k in range(max_k, 0, -1):
                if upper_tail.endswith(key[:k]):
                    start = len(buf) - k
                    if start == 0 or not (
                        48 <= buf[start - 1] <= 57
                        or 65 <= buf[start - 1] <= 90
                        or 97 <= buf[start - 1] <= 122
                        or buf[start - 1] == 95
                    ):
                        hold = min(hold, start)
                        break

        for sec in secrets:
            max_k = min(len(buf), len(sec) - 1)
            for k in range(max_k, 0, -1):
                if buf.endswith(sec[:k]):
                    hold = min(hold, len(buf) - k)
                    break

        if len(buf) - hold > self._MAX_HOLD:
            hold = len(buf) - self._MAX_HOLD
            for _ in range(3):
                if hold > 0 and hold < len(buf) and (buf[hold] & 0xC0) == 0x80:
                    hold -= 1
                else:
                    break
        return hold

    def feed(self, chunk):
        if not chunk:
            return b""
        buf = self._pending + chunk
        secrets = self._secrets()
        hold = self._find_hold(buf, secrets)
        self._pending = buf[hold:]
        return self._redact(buf[:hold], secrets)

    def flush(self):
        if not self._pending:
            return b""
        buf = self._pending
        self._pending = b""
        return self._redact(buf, self._secrets())


class _JsonlStreamRedactor:
    _MAX_LINE_BYTES = 1048576

    def __init__(self):
        self._line_buf = b""
        self._raw = _StreamRedactor()
        self._deltas = {}

    def _redact_str(self, text):
        if not text:
            return ""
        raw = text.encode("utf-8", errors="replace")
        return self._raw.redact_bytes(raw).decode("utf-8", errors="replace")

    def _redact_value(self, val):
        if isinstance(val, str):
            return self._redact_str(val)
        if isinstance(val, list):
            return [self._redact_value(x) for x in val]
        if isinstance(val, dict):
            return {k: self._redact_value(v) for k, v in val.items()}
        return val

    def _flush_deltas(self):
        out = []
        for stype, red in list(self._deltas.items()):
            tail = red.flush()
            if tail:
                ev = {
                    "event": "step_update",
                    "step_update": {
                        "step_type": stype,
                        "text_delta": tail.decode("utf-8", errors="replace"),
                    },
                }
                out.append((json.dumps(ev, ensure_ascii=False) + "\n").encode("utf-8"))
        return b"".join(out)

    def _flush_raw(self):
        tail = self._raw.flush()
        if tail and not tail.endswith(b"\n"):
            tail += b"\n"
        return tail

    def _process_line(self, raw_line):
        stripped = raw_line.rstrip(b"\r\n")
        if not stripped.strip():
            return self._flush_raw() + raw_line + b"\n"
        try:
            ev = json.loads(stripped.decode("utf-8", errors="replace"))
        except ValueError:
            ev = None
        if not isinstance(ev, dict):
            return self._flush_deltas() + self._raw.feed(raw_line + b"\n")
        prefix = self._flush_raw()
        etype = ev.get("event")
        if etype == "step_update" and isinstance(ev.get("step_update"), dict):
            su = ev["step_update"]
            stype = str(su.get("step_type") or "")
            if isinstance(su.get("text_delta"), str):
                red = self._deltas.get(stype)
                if red is None:
                    red = _StreamRedactor()
                    self._deltas[stype] = red
                cleaned_delta = red.feed(
                    su["text_delta"].encode("utf-8", errors="replace")
                ).decode("utf-8", errors="replace")
                safe_ev = self._redact_value(ev)
                safe_ev["step_update"]["text_delta"] = cleaned_delta
                return prefix + (json.dumps(safe_ev, ensure_ascii=False) + "\n").encode("utf-8")
            if stype == "agent_response" and su.get("text_delta") is None:
                safe_ev = self._redact_value(ev)
                return prefix + (json.dumps(safe_ev, ensure_ascii=False) + "\n").encode("utf-8")
        prefix += self._flush_deltas()
        safe_ev = self._redact_value(ev)
        return prefix + (json.dumps(safe_ev, ensure_ascii=False) + "\n").encode("utf-8")

    def feed(self, chunk):
        if not chunk:
            return b""
        self._line_buf += chunk
        out = []
        while b"\n" in self._line_buf:
            raw_line, self._line_buf = self._line_buf.split(b"\n", 1)
            processed = self._process_line(raw_line)
            if processed:
                out.append(processed)
        if self._line_buf:
            stripped_lead = self._line_buf.lstrip()
            if (stripped_lead and not stripped_lead.startswith(b"{")) or len(self._line_buf) > self._MAX_LINE_BYTES:
                pending = self._line_buf
                self._line_buf = b""
                out.append(self._flush_deltas())
                out.append(self._raw.feed(pending))
        return b"".join(out)

    def flush(self):
        out = []
        if self._line_buf:
            pending = self._line_buf
            self._line_buf = b""
            stripped = pending.rstrip(b"\r\n")
            try:
                ev = json.loads(stripped.decode("utf-8", errors="replace"))
            except ValueError:
                ev = None
            if isinstance(ev, dict):
                out.append(self._process_line(pending))
            else:
                out.append(self._flush_deltas())
                out.append(self._raw.feed(pending))
        tail_raw = self._raw.flush()
        if tail_raw:
            out.append(tail_raw)
        tail_deltas = self._flush_deltas()
        if tail_deltas:
            if tail_raw and not tail_raw.endswith(b"\n"):
                out.append(b"\n")
            out.append(tail_deltas)
        return b"".join(out)


def _pump_stream(pipe_r, sink_fh, redactor):
    try:
        while True:
            try:
                chunk = pipe_r.read(8192)
            except OSError:
                break
            if not chunk:
                break
            cleaned = redactor.feed(chunk)
            if cleaned:
                sink_fh.write(cleaned)
                sink_fh.flush()
    finally:
        tail = redactor.flush()
        if tail:
            try:
                sink_fh.write(tail)
                sink_fh.flush()
            except Exception:
                pass


cmd_file, in_file, out_file, err_file, cancel_file = [Path(p) for p in sys.argv[1:6]]
spec = json.loads(cmd_file.read_text(encoding="utf-8"))
cmd = spec["cmd"]
cwd = spec.get("cwd") or None

popen_kw = {
    "stdin": None,
    "stdout": None,
    "stderr": None,
}
if cwd and os.path.isdir(cwd):
    popen_kw["cwd"] = cwd
if os.name == "nt":
    popen_kw["creationflags"] = (
        getattr(subprocess, "CREATE_NO_WINDOW", 0)
        | getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
    )
else:
    popen_kw["start_new_session"] = True

def _stop_proc(proc):
    if proc.poll() is not None:
        return
    if os.name == "nt":
        try:
            subprocess.run(
                ["taskkill.exe", "/PID", str(proc.pid), "/T", "/F"],
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                timeout=4,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )
        except Exception:
            pass
    else:
        try:
            os.killpg(proc.pid, signal.SIGTERM)
            proc.wait(timeout=0.8)
        except Exception:
            try:
                os.killpg(proc.pid, signal.SIGKILL)
            except OSError:
                pass
    if proc.poll() is None:
        try:
            proc.kill()
        except OSError:
            pass

with cmd_file.open("rb"):
    pass
exit_code = 0
with Path(in_file).open("rb") as stdin, Path(out_file).open("wb") as stdout_fh, Path(err_file).open("wb") as stderr_fh:
    r_out, w_out = os.pipe()
    r_err, w_err = os.pipe()
    out_pipe_r = os.fdopen(r_out, "rb", buffering=0)
    out_pipe_w = os.fdopen(w_out, "wb", buffering=0)
    err_pipe_r = os.fdopen(r_err, "rb", buffering=0)
    err_pipe_w = os.fdopen(w_err, "wb", buffering=0)
    out_thread = threading.Thread(target=_pump_stream, args=(out_pipe_r, stdout_fh, _JsonlStreamRedactor()), daemon=True)
    err_thread = threading.Thread(target=_pump_stream, args=(err_pipe_r, stderr_fh, _StreamRedactor()), daemon=True)
    out_thread.start()
    err_thread.start()
    proc = None
    try:
        popen_kw["stdin"] = stdin
        popen_kw["stdout"] = out_pipe_w
        popen_kw["stderr"] = err_pipe_w
        proc = subprocess.Popen(cmd, **popen_kw)
        cancel_path = Path(cancel_file)
        node_cancel_path = None
        stem = cmd_file.stem.removesuffix(".cmd")
        # If stem ends with _a<attempt>_<ts>, also watch parent/<node>.cancel
        parts = stem.rsplit("_a", 1)
        if len(parts) == 2:
            node_cancel_path = cmd_file.parent / f"{parts[0]}.cancel"
        while proc.poll() is None:
            if cancel_path.is_file() or (node_cancel_path and node_cancel_path.is_file()):
                _stop_proc(proc)
                exit_code = 130
                break
            time.sleep(0.15)
        else:
            exit_code = proc.returncode or 0
    finally:
        if proc is not None and proc.poll() is None:
            _stop_proc(proc)
            try:
                proc.wait(timeout=2)
            except Exception:
                pass
        for w_stream in (out_pipe_w, err_pipe_w):
            try:
                w_stream.close()
            except OSError:
                pass
        out_thread.join(timeout=5.0)
        err_thread.join(timeout=5.0)
        for r_stream in (out_pipe_r, err_pipe_r):
            try:
                r_stream.close()
            except OSError:
                pass
sys.exit(exit_code)
"""


def launch_account_login(slot: str) -> dict[str, Any]:
    """Launch official interactive CLI login for `slot`, even when `ready` is False."""
    clean_slot = (slot or "").strip()
    if not clean_slot:
        raise ValueError("slot 不能为空。")
    if clean_slot == "dsh":
        raise ValueError("DSH 节点无需登录官方 AGY 账号。")
    if clean_slot in ("agy2", "agy3", "agy4") and not platform_paths.legacy_windows_enabled():
        raise ValueError("旧 Windows 账号未启用，请使用已登记的 WSL 实例。")
    if clean_slot == "codex":
        exe = codex_runner.find_codex()
        if not exe:
            raise ValueError("未找到官方 Codex CLI。")
        cmd = [exe, "login"]
        res = native_backend.launch_external_terminal(cmd, title="Codex Login")
        return {**res, "slot": clean_slot, "backend": "native", "pty_supported": True}

    presets = load_presets()
    cfg = presets.get("slots", {}).get(clean_slot)
    backend = _resolve_slot_backend(clean_slot, cfg)

    if backend == "wsl":
        if not platform_paths.is_windows():
            raise ValueError(f"WSL 槽位 {clean_slot} 仅支持 Windows 平台。")
        res = wsl_agy_profiles.launch(
            clean_slot,
            str(platform_paths.safe_inspect_cwd()),
            [],  # AGY 1.5.21 starts sign-in from its interactive entrypoint.
        )
        return {**res, "slot": clean_slot, "backend": "wsl", "no_browser": False, "pty_supported": True}

    if backend == "windows":
        if not platform_paths.is_windows():
            raise ValueError(f"Windows 槽位 {clean_slot} 仅支持 Windows 平台。")
        win_cfg = platform_paths.legacy_windows_slot_config(clean_slot) or {}
        if not platform_paths.resolve_slot_exe(cfg, win_cfg, exists_fn=_safe_is_file):
            raise ValueError(f"未找到 {clean_slot} 对应的官方 agy.exe。")
        cred_file = str((cfg or {}).get("credential_file") or win_cfg.get("credential_file") or "")
        if cred_file and not _is_current_os_slot(clean_slot) and not _safe_is_file(cred_file):
            raise ValueError(f"尚未保存 {clean_slot} 的 Windows 凭据（{cred_file}），无法自动拉起登录。")
        return launch_interactive_takeover(
            clean_slot,
            str(platform_paths.safe_inspect_cwd()),
            extra_args=["login"],
        )

    # Native host slot (`agy1`)
    if clean_slot != "agy1" and cfg is None:
        raise ValueError(f"未知账号槽位：{clean_slot}")
    exe = native_backend.find_exe(clean_slot)
    if not exe:
        raise ValueError("未找到官方 agy CLI 可执行文件。")
    login_args = [] if platform_paths.is_wsl() else ["login"]
    if login_args and platform_paths.is_linux() and not (os.environ.get("DISPLAY") or os.environ.get("WAYLAND_DISPLAY")):
        login_args.append("--no-browser")
    cmd = native_backend.command(exe, login_args)
    res = native_backend.launch_external_terminal(cmd, title=f"Antigravity Login ({clean_slot})")
    safe_cmd = native_backend._public_command(cmd)
    return {
        **res,
        "slot": clean_slot,
        "backend": "native",
        "command": res.get("command", safe_cmd),
        "command_str": res.get("command_str", shlex.join(safe_cmd)),
        "pty_supported": True,
    }


def launch_interactive_takeover(slot: str, workdir: str, conversation_id: str = "", extra_args: list[str] | None = None) -> dict[str, Any]:
    """Open the node's official CLI in an interactive terminal."""
    if slot == "dsh":
        raise RuntimeError("DSH 节点通过 headless 会话运行，可在面板重试该节点。")
    if slot == "codex":
        return codex_runner.launch_takeover(workdir, conversation_id)

    presets = load_presets()
    cfg = presets.get("slots", {}).get(slot)
    backend = _resolve_slot_backend(slot, cfg)
    extra_args = list(extra_args or [])
    if not extra_args:
        extra_args.extend(gemini_session.flags())

    if backend == "wsl":
        if not platform_paths.is_windows():
            raise RuntimeError(f"WSL 槽位 {slot} 仅支持 Windows 平台。")
        args = list(extra_args or [])
        if conversation_id:
            args.extend(["--conversation", conversation_id])
        return wsl_agy_profiles.launch(slot, workdir, args)


    if backend == "native":
        exe = native_backend.find_exe(slot)
        if not exe:
            raise RuntimeError("未找到官方 agy CLI 可执行文件。")
        safe_extra = [a for a in (extra_args or []) if a != "--dangerously-skip-permissions"]
        if conversation_id:
            safe_extra.extend(["--conversation", conversation_id])
        cmd = native_backend.command(exe, safe_extra)
        res = native_backend.launch_external_terminal(cmd, workdir=workdir, title=f"Antigravity ({slot})")
        return {**res, "slot": slot, "backend": "native", "conversation_id": conversation_id, "workdir": workdir}

    if not platform_paths.is_windows():
        raise RuntimeError(f"Windows 槽位 {slot} 仅支持 Windows 平台。")
    runs_root = _runs_root()
    runs_root.mkdir(parents=True, exist_ok=True)
    args_json_path = runs_root / f"takeover_{int(time.time() * 1000)}.args.json"
    args_json_path.write_text(json.dumps(extra_args or [], ensure_ascii=False), encoding="utf-8")

    cmd = [
        find_pwsh(),
        "-NoProfile",
        "-ExecutionPolicy", "Bypass",
        "-File", str(RUN_SLOT_PS1),
        "-Slot", slot,
        "-WorkDir", workdir,
        "-ExtraArgsJson", str(args_json_path),
        "-Interactive",
    ]
    if conversation_id:
        cmd.extend(["-ConversationId", conversation_id])

    proc = subprocess.run(
        cmd,
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=25,
        creationflags=platform_paths.no_window_flags(),
    )
    try:
        args_json_path.unlink(missing_ok=True)
    except OSError:
        pass
    if proc.returncode != 0:
        raise RuntimeError((proc.stderr or proc.stdout or f"exit {proc.returncode}").strip()[:500])
    out = (proc.stdout or "").strip()
    try:
        return json.loads(out.splitlines()[-1]) if out else {"launched": True, "slot": slot}
    except Exception:
        return {"launched": True, "slot": slot, "raw": out[:300]}


def run_node_headless(
    *,
    circuit_id: str,
    node_id: str,
    attempt: int,
    slot: str,
    workdir: str,
    prompt: str,
    model: str = "",
    effort: str = "",
    mode: str = "",
    sandbox: bool = False,
    json_schema: dict[str, Any] | None = None,
    conversation_id: str = "",
    timeout_str: str = "0",
    session_title: str = "",
    cancel_event: threading.Event | None = None,
    on_event: Callable[[dict[str, Any]], None] | None = None,
) -> dict[str, Any]:
    """Run one node via its official CLI and return the shared runner result."""
    if slot == "dsh":
        result = dsh_runner.run_node(
            workdir=workdir, prompt=prompt, model=model, read_only=sandbox, json_schema=json_schema,
            conversation_id=conversation_id, cancel_event=cancel_event, on_event=on_event,
            compute_telemetry=compute_usage_telemetry,
        )
        if result.get("telemetry"):
            save_slot_metrics(slot, result["telemetry"])
        return result
    if slot == "codex":
        return codex_runner.run_node(
            workdir=workdir, prompt=prompt, model=model, effort=effort, read_only=sandbox,
            json_schema=json_schema, cancel_event=cancel_event, on_event=on_event,
            compute_telemetry=compute_usage_telemetry,
        )
    for value in (circuit_id, node_id):
        if not value or not value.isascii() or not value.replace("-", "").replace("_", "").isalnum():
            raise ValueError("流程及节点 ID 只能包含字母、数字、连字符和下划线。")
    run_dir = _runs_root() / circuit_id
    run_dir.mkdir(parents=True, exist_ok=True)

    prefix = f"{node_id}_a{attempt}_{int(time.time())}"
    prompt_file = run_dir / f"{prefix}.in.jsonl"
    stdout_file = run_dir / f"{prefix}.out.jsonl"
    stderr_file = run_dir / f"{prefix}.err.txt"
    args_file = run_dir / f"{prefix}.args.json"
    schema_file = run_dir / f"{prefix}.schema.json"
    cancel_file = run_dir / f"{prefix}.cancel"
    cmd_file = run_dir / f"{prefix}.cmd.json"

    user_event = {"event": "user", "message": {"content": prompt}}
    prompt_file.write_text(json.dumps(user_event, ensure_ascii=False) + "\n", encoding="utf-8")
    stdout_file.write_text("", encoding="utf-8")
    stderr_file.write_text("", encoding="utf-8")

    backend = _resolve_slot_backend(slot)
    extra_args: list[str] = []
    if model:
        extra_args.extend(["--model", model])
    if agy_supports_effort_flag(model, effort) and effort:
        extra_args.extend(["--effort", effort])
    policy = gemini_session.flags(model, mode, read_only=sandbox)
    if policy:
        extra_args.extend(policy)
    elif mode:
        extra_args.extend(["--mode", mode])
    if sandbox:
        extra_args.append("--sandbox")
    if timeout_str:
        extra_args.extend(["--print-timeout", timeout_str])
    if json_schema:
        schema_text = json.dumps(json_schema, ensure_ascii=False)
        schema_file.write_text(schema_text, encoding="utf-8")
        extra_args.extend(["--json-schema", str(schema_file)])

    args_file.write_text(json.dumps(extra_args, ensure_ascii=False), encoding="utf-8")

    if backend == "wsl":
        if not platform_paths.is_windows():
            raise ValueError(f"WSL 槽位 {slot} 仅支持 Windows 平台。")
        cmd = wsl_agy_profiles.streaming_command(slot, workdir, run_dir, prefix, conversation_id)
    elif backend == "native":
        exe = native_backend.find_exe(slot)
        if not exe:
            raise ValueError("未找到官方 agy CLI 可执行文件。")
        native_args = ["--input-format", "stream-json", "--output-format", "stream-json"]
        if conversation_id:
            native_args.extend(["--conversation", conversation_id])
        native_args.extend(extra_args)
        inner_cmd = native_backend.command(exe, native_args)
        cmd_file.write_text(json.dumps({"cmd": inner_cmd, "cwd": workdir}, ensure_ascii=False), encoding="utf-8")
        cmd = [
            platform_paths.find_python(),
            "-c",
            _HOST_STREAM_WORKER,
            str(cmd_file),
            str(prompt_file),
            str(stdout_file),
            str(stderr_file),
            str(cancel_file),
        ]
    else:
        if not platform_paths.is_windows():
            raise ValueError(f"Windows 槽位 {slot} 仅支持 Windows 平台。")
        cmd = windows_backend.headless_command(
            slot=slot,
            workdir=workdir,
            prompt_file=prompt_file,
            stdout_file=stdout_file,
            stderr_file=stderr_file,
            args_file=args_file,
            cancel_file=cancel_file,
            conversation_id=conversation_id,
        )

    start_ts = time.time()
    popen_kw: dict[str, Any] = {
        "stdin": subprocess.DEVNULL,
        "stdout": subprocess.PIPE,
        "stderr": subprocess.PIPE,
        "text": True,
        "encoding": "utf-8",
        "errors": "replace",
        "creationflags": platform_paths.no_window_flags(),
    }
    proc = subprocess.Popen(cmd, **popen_kw)

    state: dict[str, Any] = {
        "conversation_id": conversation_id,
        "status": "ERROR",
        "response": "",
        "structured_output": None,
        "error": "",
        "duration_seconds": 0.0,
        "usage": {},
        "telemetry": {},
        "model": "",
        "tool_calls": 0,
        "text_chunks": [],
    }

    offset = 0
    leftover = ""
    tagged_session = False
    llm_turn_start_ts = start_ts
    cum_output_tokens = 0
    cum_llm_gen_sec = 0.0
    last_step_context_tokens = 0
    last_step_cache_hit_rate = 0.0
    last_step_tok_s = 0.0

    def _update_telemetry(
        usage_obj: dict[str, Any] | None,
        dur: float,
        ev_model: str = "",
        *,
        is_step: bool = False,
        is_result: bool = False,
    ) -> dict[str, Any]:
        nonlocal cum_output_tokens, cum_llm_gen_sec, last_step_context_tokens, last_step_cache_hit_rate, last_step_tok_s
        if ev_model:
            state["model"] = ev_model
        telem = compute_usage_telemetry(usage_obj or state["usage"], dur, state["model"])
        if is_step and usage_obj:
            step_out = int(telem.get("output_tokens") or 0)
            step_ctx = int(telem.get("context_tokens") or 0)
            if step_out > 0:
                step_dur = max(0.15, dur)
                cum_output_tokens += step_out
                cum_llm_gen_sec += step_dur
                last_step_tok_s = round(step_out / step_dur, 1)
            if step_ctx > 0:
                last_step_context_tokens = step_ctx
                last_step_cache_hit_rate = float(telem.get("cache_hit_rate") or 0.0)
            ctx_lim = int(telem.get("context_limit") or estimate_context_limit(state["model"]))
            telem["output_tokens"] = cum_output_tokens or step_out
            if last_step_context_tokens > 0:
                telem["context_tokens"] = last_step_context_tokens
                telem["context_pct"] = round(min(100.0, (last_step_context_tokens / ctx_lim) * 100.0), 1) if ctx_lim > 0 else 0.0
                telem["cache_hit_rate"] = last_step_cache_hit_rate
            if last_step_tok_s > 0:
                telem["tok_per_sec"] = last_step_tok_s
        elif is_result:
            final_out = int(telem.get("output_tokens") or 0) or cum_output_tokens
            gen_sec = cum_llm_gen_sec if cum_llm_gen_sec >= 0.2 else dur
            if final_out > 0 and gen_sec > 0.05:
                telem["tok_per_sec"] = round(final_out / gen_sec, 1)
            elif last_step_tok_s > 0:
                telem["tok_per_sec"] = last_step_tok_s
            if last_step_context_tokens > 0:
                ctx_lim = int(telem.get("context_limit") or estimate_context_limit(state["model"]))
                telem["context_tokens"] = last_step_context_tokens
                telem["context_pct"] = round(min(100.0, (last_step_context_tokens / ctx_lim) * 100.0), 1) if ctx_lim > 0 else 0.0
                telem["cache_hit_rate"] = last_step_cache_hit_rate
        if telem.get("total_tokens") or telem.get("context_tokens") or telem.get("output_tokens"):
            state["telemetry"] = telem
            save_slot_metrics(slot, telem)
        return telem

    delta_redactor = redaction.StreamingByteRedactor()

    def _emit_agent_delta(
        raw_text: str = "",
        *,
        telem: dict[str, Any] | None = None,
        is_flush: bool = False,
    ) -> None:
        delta = delta_redactor.flush_text() if is_flush else delta_redactor.feed_text(raw_text)
        if delta:
            state["text_chunks"].append(delta)
        if on_event and (delta or not is_flush):
            preview = redaction.redact_text("".join(state["text_chunks"])[-600:])
            on_event({
                "kind": "delta",
                "delta": delta,
                "preview": preview,
                "usage": state["usage"],
                "telemetry": state["telemetry"] or (telem or {}),
                "conversation_id": state["conversation_id"],
            })

    def drain_stream(flush: bool = False) -> None:
        nonlocal offset, leftover, tagged_session, llm_turn_start_ts
        if stdout_file.is_file():
            try:
                with stdout_file.open("r", encoding="utf-8", errors="replace") as fh:
                    fh.seek(offset)
                    chunk = fh.read()
                    offset = fh.tell()
            except OSError:
                chunk = ""
        else:
            chunk = ""
        if chunk or (flush and leftover.strip()):
            text = leftover + chunk
            lines = text.splitlines(keepends=True)
            leftover = ""
            for raw in lines:
                if not raw.endswith("\n") and not flush:
                    leftover = raw
                    continue
                line = raw.strip()
                if not line:
                    continue
                try:
                    ev = json.loads(line)
                except ValueError:
                    continue
                now_ev = time.time()
                etype = ev.get("event")
                if etype == "init":
                    llm_turn_start_ts = now_ev
                    cid = ev.get("conversation_id") or ""
                    if cid:
                        state["conversation_id"] = cid
                        if slot == "agy1" and session_title and not tagged_session:
                            tagged_session = True
                            threading.Thread(
                                target=_tag_agy1_conversation,
                                args=(cid, session_title),
                                daemon=True,
                                name="agy1-tag-session",
                            ).start()
                    if ev.get("model"):
                        state["model"] = str(ev["model"])
                    if on_event:
                        on_event({"kind": "init", "conversation_id": cid, "model": state["model"], "summary": f"已连接官方 {slot} 会话"})
                elif etype == "step_update":
                    su = ev.get("step_update") or {}
                    if su.get("conversation_id"):
                        state["conversation_id"] = su["conversation_id"]
                    stype = su.get("step_type", "")
                    sstate = su.get("state", "")
                    ev_model = str(su.get("model") or ev.get("model") or "")
                    telem = state["telemetry"]
                    if su.get("usage"):
                        state["usage"] = su["usage"]
                        step_elapsed = max(0.15, now_ev - llm_turn_start_ts)
                        telem = _update_telemetry(su.get("usage"), step_elapsed, ev_model, is_step=True)
                        llm_turn_start_ts = now_ev
                    elif ev_model:
                        state["model"] = ev_model
                    if stype == "tool":
                        _emit_agent_delta(telem=state["telemetry"] or telem, is_flush=True)
                        tname = redaction.redact_text(
                            su.get("tool_name") or (su.get("tool_info") or {}).get("name") or "tool"
                        )
                        if sstate == "DONE":
                            state["tool_calls"] += 1
                            llm_turn_start_ts = now_ev
                        if on_event:
                            on_event({
                                "kind": "tool",
                                "tool": tname,
                                "state": sstate,
                                "summary": f"调用工具 {tname} ({sstate})",
                                "usage": state["usage"],
                                "telemetry": state["telemetry"] or telem,
                                "conversation_id": state["conversation_id"],
                            })
                    elif stype == "agent_response":
                        _emit_agent_delta(su.get("text_delta") or "", telem=telem)
                elif etype == "result":
                    _emit_agent_delta(is_flush=True)
                    res = ev.get("result") or {}
                    if res.get("conversation_id"):
                        state["conversation_id"] = res["conversation_id"]
                    state["status"] = res.get("status") or "ERROR"
                    state["response"] = redaction.redact_text(res.get("response") or "".join(state["text_chunks"]))
                    state["structured_output"] = res.get("structured_output")
                    state["error"] = redaction.redact_text(res.get("error") or "")
                    if res.get("finished_reason") == "print_timeout" and not state["structured_output"] and not state["response"].strip():
                        state["status"] = "ERROR"
                        state["error"] = state["error"] or "单轮执行超时 (print_timeout)，请重试或继续运行。"
                    if res.get("denied_actions"):
                        state["status"] = "WAITING"
                        state["error"] = "有工具操作需要审批。请打开终端接管，处理后重试节点。"
                    state["duration_seconds"] = float(res.get("duration_seconds") or (now_ev - start_ts))
                    if res.get("usage"):
                        state["usage"] = res["usage"]
                    ev_model = str(res.get("model") or ev.get("model") or "")
                    telem = _update_telemetry(res.get("usage"), state["duration_seconds"], ev_model, is_result=True)
                    if on_event:
                        on_event({
                            "kind": "result",
                            "status": state["status"],
                            "summary": f"完成 ({state['status']}, {state['duration_seconds']:.1f}s)",
                            "usage": state["usage"],
                            "telemetry": state["telemetry"] or telem,
                            "conversation_id": state["conversation_id"],
                        })
        if flush:
            _emit_agent_delta(is_flush=True)

    canceled = False
    idle_timeout = False
    last_activity_at = time.monotonic()
    node_cancel_file = run_dir / f"{node_id}.cancel"
    try:
        while proc.poll() is None:
            previous_offset = offset
            drain_stream()
            now = time.monotonic()
            if offset != previous_offset:
                last_activity_at = now
            canceled = bool((cancel_event and cancel_event.is_set()) or _safe_is_file(node_cancel_file))
            idle_timeout = now - last_activity_at >= AGY_IDLE_TIMEOUT_SECONDS
            if canceled or idle_timeout:
                try:
                    cancel_file.write_text("1", encoding="utf-8")
                except OSError:
                    pass
                deadline = time.monotonic() + 1.6
                while proc.poll() is None and time.monotonic() < deadline:
                    time.sleep(0.1)
                if proc.poll() is None:
                    try:
                        if os.name == "nt":
                            subprocess.run(
                                ["taskkill", "/PID", str(proc.pid), "/T", "/F"],
                                stdin=subprocess.DEVNULL,
                                capture_output=True,
                                timeout=5,
                                creationflags=platform_paths.no_window_flags(),
                            )
                        else:
                            proc.terminate()
                    except Exception:
                        try:
                            proc.terminate()
                        except OSError:
                            pass
                break
            time.sleep(0.25)

        # Final drain after process exits
        try:
            pwsh_out, pwsh_err = proc.communicate(timeout=10)
        except subprocess.TimeoutExpired:
            proc.kill()
            try:
                pwsh_out, pwsh_err = proc.communicate(timeout=5)
            except subprocess.TimeoutExpired:
                pwsh_out, pwsh_err = "", "AGY 退出后的输出管道未关闭"
        drain_stream(flush=True)
    finally:
        for cf in (cancel_file, cmd_file):
            try:
                cf.unlink(missing_ok=True)
            except OSError:
                pass

    if canceled:
        state["status"] = "CANCELED"
        state["error"] = "Canceled by user"
    elif idle_timeout and state["status"] != "SUCCESS":
        state["status"] = "ERROR"
        state["error"] = f"AGY 连续 {AGY_IDLE_TIMEOUT_SECONDS} 秒无输出，已停止该节点。可查看最后一步后重试。"
    elif state["status"] != "SUCCESS":
        err_file_text = ""
        try:
            err_file_text = redaction.redact_text(stderr_file.read_text(encoding="utf-8", errors="replace").strip())
        except OSError:
            pass
        safe_pwsh_err = redaction.redact_text((pwsh_err or "").strip())
        safe_pwsh_out = redaction.redact_text((pwsh_out or "").strip())
        combined_err = "\n".join(x for x in (state["error"], err_file_text, safe_pwsh_err, safe_pwsh_out) if x)
        if proc.returncode == 0 and state["text_chunks"] and not combined_err:
            state["status"] = "SUCCESS"
            state["response"] = redaction.redact_text("".join(state["text_chunks"]))
        else:
            state["error"] = redaction.redact_text(combined_err)[:2000] or f"官方 agy 进程退出码 {proc.returncode}"

    if not state["duration_seconds"]:
        state["duration_seconds"] = round(time.time() - start_ts, 2)

    state.pop("text_chunks", None)
    return state
