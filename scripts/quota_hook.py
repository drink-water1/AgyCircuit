#!/usr/bin/env python3
"""Antigravity lifecycle hook & live telemetry/quota bridge for agy1/agy2/agy3/agy4 CLI.

Registered for SessionStart, PreInvocation, and Stop ONLY (PostInvocation is
intentionally omitted to avoid host post-invocation response type panics).
Always outputs `{}` on stdout and exits 0 when run as a hook.

Writes per-slot telemetry files under the configured shared telemetry directory:
- {slot}_quota.json     : live 5h/7d quota pools (LS RPC + background CLI /usage refresh)
- {slot}_metrics.json   : compact live tokens/context/cache/tok/s summary
- {slot}_telemetry.json : optional telemetry snapshot (context, speedTrend, recentSteps,
                          sessions, 112-day heatmap history, API cost & ROI)
"""
from __future__ import annotations

import getpass
import json
import math
import os
import re
import subprocess
import sys
import time
import urllib.error
import urllib.request
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any
from uuid import uuid4

import platform_paths

_INITIAL_TELEMETRY_DIR = platform_paths.telemetry_dir()
_INITIAL_AGY1_CACHE = platform_paths.agy_telemetry_cache_path()
PUBLIC_TELEMETRY_DIR = _INITIAL_TELEMETRY_DIR
AGY1_TELEMETRY_CACHE = _INITIAL_AGY1_CACHE


def _telemetry_dir() -> Path:
    if PUBLIC_TELEMETRY_DIR != _INITIAL_TELEMETRY_DIR:
        return PUBLIC_TELEMETRY_DIR
    return platform_paths.telemetry_dir()


def _agy1_cache_path() -> Path:
    if AGY1_TELEMETRY_CACHE != _INITIAL_AGY1_CACHE:
        return AGY1_TELEMETRY_CACHE
    return platform_paths.agy_telemetry_cache_path()
_VARIANT_RE = re.compile(r"\s*\((Low|Medium|High|XHigh|Max)\)\s*$", re.IGNORECASE)
_USER_REQ_RE = re.compile(r"<USER_REQUEST>([\s\S]*?)</USER_REQUEST>", re.IGNORECASE)
_META_TAIL_RE = re.compile(r"<(?:ADDITIONAL_METADATA|USER_SETTINGS_CHANGE)>[\s\S]*$", re.IGNORECASE)
_INDEX_CACHE_VERSION = 1

# Reference API pricing table (USD per 1M tokens) for local cost calculation
_PRICING_TABLE: tuple[tuple[tuple[str, ...], float, float, float, int], ...] = (
    (("gemini-4-carbon", "gemini 4 carbon", "orchestrator-carbon", "carbon"), 2.0, 0.2, 12.0, 1_000_000),
    (("gemini-4-neon", "gemini 4 neon", "orchestrator-neon", "neon"), 1.25, 0.125, 10.0, 1_000_000),
    (("gemini-4-hydrogen", "gemini 4 hydrogen", "hydrogen"), 0.5, 0.05, 3.0, 1_000_000),
    (("gemini-4-argon", "gemini 4 argon", "orchestrator-argon", "argon"), 0.3, 0.03, 2.5, 1_000_000),
    (("gemini-3.8-flash", "gemini 3.8 flash", "gemini-3-8-flash", "flash"), 0.3, 0.03, 2.5, 1_000_000),
    (("claude-opus-4-1", "claude-opus-4.1", "claude-opus-4-0", "claude-opus-4.0", "claude-4-opus", "claude-3-opus"), 15.0, 1.5, 75.0, 200_000),
    (("claude-opus", "opus"), 5.0, 0.5, 25.0, 200_000),
    (("claude-sonnet", "sonnet"), 3.0, 0.3, 15.0, 200_000),
    (("claude-haiku", "haiku"), 1.0, 0.1, 5.0, 200_000),
    (("claude",), 3.0, 0.3, 15.0, 200_000),
    (("gpt-oss", "gpt oss"), 0.3, 0.075, 1.0, 128_000),
    (("gpt",), 2.5, 0.625, 10.0, 128_000),
    (("gemini",), 1.25, 0.125, 10.0, 1_000_000),
)


def detect_slot() -> str:
    env_slot = (os.environ.get("AGY_CIRCUIT_SLOT") or "").strip().lower()
    if env_slot and re.fullmatch(r"[a-z0-9][a-z0-9_-]{0,40}", env_slot):
        return env_slot
    user = (getpass.getuser() or "").strip().lower()
    if user in ("agy2", "agy3", "agy4"):
        return user
    home_name = Path.home().name.strip().lower()
    if home_name in ("agy2", "agy3", "agy4"):
        return home_name
    return "agy1"


def classify_window(reset_time: str, label: str, model_id: str) -> str:
    if reset_time:
        try:
            iso = reset_time.strip()
            if iso.endswith("Z"):
                iso = iso[:-1] + "+00:00"
            reset_dt = datetime.fromisoformat(iso)
            if reset_dt.tzinfo is None:
                reset_dt = reset_dt.replace(tzinfo=timezone.utc)
            diff_hours = (reset_dt - datetime.now(timezone.utc)).total_seconds() / 3600.0
            return "7d" if diff_hours > 12.0 else "5h"
        except Exception:
            pass
    lower = f"{label} {model_id}".lower()
    if "argon" in lower or "claude" in lower or "gpt" in lower:
        return "7d"
    return "5h"


def without_ls_credentials(data: dict[str, Any]) -> dict[str, Any]:
    """Discard connection metadata from legacy quota files before merging them."""
    return {k: v for k, v in data.items()
            if k.lower().replace("_", "") not in {"csrftoken", "lsaddress"}}


def local_ls_bases(addr: str) -> list[str]:
    match = re.fullmatch(r"(?:(https?)://)?(localhost|127\.0\.0\.1|\[::1\]):([0-9]{1,5})/?",
                         addr.strip().lower())
    if not match or not 0 < int(match[3]) <= 65535:
        return []
    scheme, host, port = match.groups()
    host = "127.0.0.1" if host == "localhost" else host
    return [f"{s}://{host}:{port}" for s in ([scheme] if scheme else ["http", "https"])]


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None


def open_local_rpc(request: urllib.request.Request, timeout: float):
    # Tokens belong to this local service. Never forward them to proxies or redirects.
    if not local_ls_bases(f"{request.type}://{request.host}"):
        raise ValueError("Expected a loopback service")
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), _NoRedirect())
    return opener.open(request, timeout=timeout)


def post_ls_rpc(addr: str, csrf: str, method: str, payload: dict[str, Any], timeout_sec: float = 1.2) -> dict[str, Any] | None:
    bases = local_ls_bases(addr)
    if not bases or not csrf:
        return None
    body = json.dumps(payload).encode("utf-8")
    headers = {
        "Content-Type": "application/json",
        "Connect-Protocol-Version": "1",
        "x-codeium-csrf-token": csrf,
    }
    for base in bases:
        url = f"{base}/exa.language_server_pb.LanguageServerService/{method}"
        req = urllib.request.Request(url, data=body, headers=headers, method="POST")
        try:
            with open_local_rpc(req, timeout=timeout_sec) as resp:
                raw = resp.read().decode("utf-8", errors="replace")
                data = json.loads(raw)
                if isinstance(data, dict):
                    return data
        except urllib.error.URLError:
            continue
        except Exception:
            continue
    return None


def _extract_quota_models_recursive(obj: Any, results: list[dict[str, Any]], seen: set[int]) -> None:
    if not obj or not isinstance(obj, (dict, list)):
        return
    oid = id(obj)
    if oid in seen:
        return
    seen.add(oid)

    if isinstance(obj, list):
        for item in obj:
            _extract_quota_models_recursive(item, results, seen)
        return

    qi = obj.get("quotaInfo") or obj.get("quota_info")
    if isinstance(qi, dict):
        raw_frac = qi.get("remainingFraction")
        if raw_frac is None:
            raw_frac = qi.get("remaining_fraction")
        if raw_frac is None and isinstance(qi.get("remainingPercentage"), (int, float)):
            raw_frac = float(qi["remainingPercentage"]) / 100.0
        if isinstance(raw_frac, (int, float)):
            frac = max(0.0, min(1.0, float(raw_frac)))
            moa = obj.get("modelOrAlias") if isinstance(obj.get("modelOrAlias"), dict) else {}
            model_id = str(moa.get("model") or obj.get("model") or "").strip()
            label = str(
                obj.get("label")
                or obj.get("displayName")
                or model_id
                or moa.get("alias")
                or obj.get("name")
                or "Model Pool"
            ).strip()
            results.append(
                {
                    "label": label,
                    "modelId": model_id or label,
                    "remainingFraction": round(frac, 8),
                    "remainingPercent": round(frac * 100.0, 1),
                    "resetTime": str(qi.get("resetTime") or qi.get("reset_time") or "").strip() or None,
                }
            )
    elif isinstance(obj.get("remainingFraction") or obj.get("remaining_fraction"), (int, float)):
        raw_frac = obj.get("remainingFraction") if isinstance(obj.get("remainingFraction"), (int, float)) else obj.get("remaining_fraction")
        frac = max(0.0, min(1.0, float(raw_frac)))
        model_id = str(obj.get("model") or "").strip()
        label = str(obj.get("label") or model_id or obj.get("name") or "Quota Pool").strip()
        results.append(
            {
                "label": label,
                "modelId": model_id or label,
                "remainingFraction": round(frac, 8),
                "remainingPercent": round(frac * 100.0, 1),
                "resetTime": str(obj.get("resetTime") or obj.get("reset_time") or "").strip() or None,
            }
        )

    for val in obj.values():
        if isinstance(val, (dict, list)):
            _extract_quota_models_recursive(val, results, seen)


def normalize_quota_models(raw_models: list[dict[str, Any]]) -> list[dict[str, Any]]:
    named = [m for m in raw_models if m.get("label") and m["label"] not in ("Quota Pool", "Model Pool")]
    source = named if named else raw_models

    by_label: dict[str, dict[str, Any]] = {}
    for m in source:
        if m["label"] not in by_label:
            by_label[m["label"]] = m

    by_family: dict[str, dict[str, Any]] = {}
    for m in by_label.values():
        base_label = _VARIANT_RE.sub("", m["label"]).strip() or m["label"]
        reset_time = m.get("resetTime") or ""
        win = classify_window(reset_time, base_label, m.get("modelId", ""))
        pool_key = f"{base_label}|{win}|{m['remainingPercent']}|{reset_time}"
        if pool_key not in by_family:
            item = dict(m)
            item["label"] = base_label
            item["window"] = win
            item["variants"] = [m["label"]]
            by_family[pool_key] = item
        else:
            if m["label"] not in by_family[pool_key]["variants"]:
                by_family[pool_key]["variants"].append(m["label"])
    return list(by_family.values())


def parse_user_status(raw: dict[str, Any]) -> dict[str, Any] | None:
    us = raw.get("userStatus") if isinstance(raw.get("userStatus"), dict) else (raw.get("user_status") if isinstance(raw.get("user_status"), dict) else raw)
    if not isinstance(us, dict):
        return None
    plan_status = us.get("planStatus") if isinstance(us.get("planStatus"), dict) else (us.get("plan_status") if isinstance(us.get("plan_status"), dict) else {})
    plan_info = plan_status.get("planInfo") if isinstance(plan_status.get("planInfo"), dict) else (plan_status.get("plan_info") if isinstance(plan_status.get("plan_info"), dict) else {})
    user_tier = us.get("userTier") if isinstance(us.get("userTier"), dict) else {}
    tier_name = str(
        plan_info.get("planName")
        or plan_info.get("teamsTier")
        or user_tier.get("name")
        or user_tier.get("id")
        or ""
    ).strip()

    raw_models: list[dict[str, Any]] = []
    _extract_quota_models_recursive(us, raw_models, set())
    models = normalize_quota_models(raw_models)

    prompt_credits = plan_status.get("availablePromptCredits")
    if prompt_credits is None:
        prompt_credits = plan_status.get("available_prompt_credits")
    monthly_prompt_credits = plan_info.get("monthlyPromptCredits")
    if monthly_prompt_credits is None:
        monthly_prompt_credits = plan_info.get("monthly_prompt_credits")
    flow_credits = plan_status.get("availableFlowCredits")
    if flow_credits is None:
        flow_credits = plan_status.get("available_flow_credits")

    account_name = str(us.get("name") or "").strip()
    account_email = str(us.get("email") or "").strip()

    if not models and not tier_name and prompt_credits is None and flow_credits is None:
        return None

    now_ms = int(time.time() * 1000)
    return {
        "available": True,
        "reason": "ok",
        "accountName": account_name,
        "accountEmail": account_email,
        "tierName": tier_name,
        "promptCredits": int(prompt_credits) if prompt_credits is not None else None,
        "monthlyPromptCredits": int(monthly_prompt_credits) if monthly_prompt_credits is not None else None,
        "flowCredits": int(flow_credits) if flow_credits is not None else None,
        "models": models,
        "checkedAt": datetime.now(timezone.utc).isoformat(),
        "checkedAtMs": now_ms,
    }


def fetch_quota_from_ls(addr: str = "", csrf: str = "", timeout_sec: float = 1.2) -> dict[str, Any] | None:
    ls_addr = (addr or os.environ.get("ANTIGRAVITY_LS_ADDRESS", "")).strip()
    ls_csrf = (csrf or os.environ.get("ANTIGRAVITY_CSRF_TOKEN", "")).strip()
    if not ls_addr or not ls_csrf:
        return None

    payload = {"metadata": {"ideName": "antigravity", "extensionName": "antigravity", "locale": "en"}}
    for method in ("GetUserStatus", "RetrieveUserQuotaSummary"):
        resp = post_ls_rpc(ls_addr, ls_csrf, method, payload, timeout_sec=timeout_sec)
        if not resp:
            continue
        parsed = parse_user_status(resp)
        if parsed and (parsed.get("models") or parsed.get("tierName")):
            return parsed
    return None


def read_json_safe(path: Path) -> dict[str, Any]:
    try:
        if not path.is_file():
            return {}
        data = json.loads(path.read_text(encoding="utf-8", errors="replace"))
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def write_json_atomic(path: Path, data: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.{os.getpid()}.{uuid4().hex[:6]}.tmp")
    try:
        tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
        for i in range(3):
            try:
                os.replace(tmp, path)
                return
            except PermissionError:
                time.sleep(0.02 * (i + 1))
        os.replace(tmp, path)
    finally:
        try:
            if tmp.exists():
                tmp.unlink()
        except OSError:
            pass


def _parse_iso_ts(value: Any) -> float:
    if not value or isinstance(value, bool):
        return 0.0
    if isinstance(value, (int, float)):
        v = float(value)
        if not math.isfinite(v) or v <= 0:
            return 0.0
        return v / 1000.0 if v > 1e12 else v
    try:
        text = str(value).strip()
        if not text:
            return 0.0
        dt = datetime.fromisoformat(text.replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.timestamp()
    except Exception:
        return 0.0


def _quota_groups_to_models(quota_obj: dict[str, Any]) -> list[dict[str, Any]]:
    """Convert CLI /usage quota_groups format into agy-telemetry flat `models` list."""
    groups = quota_obj.get("quota_groups")
    if not isinstance(groups, list) or not groups:
        return []
    out: list[dict[str, Any]] = []
    for g in groups:
        if not isinstance(g, dict):
            continue
        gname = str(g.get("name") or "Antigravity").strip()
        members = [str(m).strip() for m in (g.get("models") or []) if str(m).strip()]
        windows = g.get("windows") if isinstance(g.get("windows"), dict) else {}
        for win in ("5h", "7d"):
            w = windows.get(win)
            if not isinstance(w, dict):
                continue
            pct = w.get("percent")
            if not isinstance(pct, (int, float)) or not math.isfinite(pct):
                continue
            pct_f = round(max(0.0, min(100.0, float(pct))), 1)
            rt = str(w.get("reset_time") or w.get("resetTime") or "").strip() or None
            out.append({
                "label": gname,
                "groupName": gname,
                "modelId": f"{gname}:{win}",
                "window": win,
                "remainingFraction": round(pct_f / 100.0, 4),
                "remainingPercent": pct_f,
                "resetTime": rt,
                "models": members or [gname],
                "variants": members or [gname],
                "source": "cli",
            })
    return out


def _quota_needs_cli_probe(existing: dict[str, Any], now_ts: float) -> bool:
    if not existing:
        return True
    groups = existing.get("quota_groups")
    if not isinstance(groups, list) or not groups:
        return True
    checked_ts = _parse_iso_ts(existing.get("checkedAtMs") or existing.get("checkedAt"))
    if checked_ts <= 0 or (now_ts - checked_ts) > 240.0:
        return True
    for g in groups:
        if not isinstance(g, dict):
            continue
        for w in (g.get("windows") or {}).values():
            if isinstance(w, dict):
                rt = _parse_iso_ts(w.get("reset_time") or w.get("resetTime"))
                if rt > 0 and rt <= now_ts:
                    return True
    return False


def _resolve_self_agy_exe(slot: str) -> str:
    return platform_paths.find_native_agy(slot)


def _parse_cli_usage_groups(payload: dict[str, Any]) -> list[dict[str, Any]]:
    if not isinstance(payload, dict) or payload.get("status") != "SUCCESS":
        return []
    command = payload.get("command") or {}
    if command.get("name") != "usage":
        return []
    rows: list[dict[str, Any]] = []
    for group in (command.get("data") or {}).get("groups", []):
        if not isinstance(group, dict):
            continue
        windows: dict[str, dict[str, Any]] = {}
        for bucket in group.get("buckets", []):
            if not isinstance(bucket, dict):
                continue
            win = {"5h": "5h", "weekly": "7d", "7d": "7d"}.get(str(bucket.get("window") or "").lower())
            frac = bucket.get("remaining_fraction")
            if win and isinstance(frac, (int, float)) and math.isfinite(frac):
                pct = round(max(0.0, min(100.0, float(frac) * 100.0)), 1)
                rt = str(bucket.get("reset_time") or "").strip()
                windows[win] = {"percent": pct, "reset_time": rt}
        if not windows:
            continue
        reported = group.get("models")
        names: list[str] = []
        if isinstance(reported, list):
            for m in reported:
                if isinstance(m, str) and m.strip():
                    names.append(m.strip())
                elif isinstance(m, dict):
                    nm = str(m.get("name") or m.get("display_name") or m.get("id") or "").strip()
                    if nm:
                        names.append(nm)
        elif isinstance(group.get("description"), str):
            m = re.search(r"Models within this group\s*:\s*(.+)$", group["description"], re.IGNORECASE)
            if m:
                names = [x.strip() for x in m.group(1).split(",") if x.strip()]
        rows.append({
            "name": str(group.get("name") or "Antigravity").strip(),
            "models": list(dict.fromkeys(names)),
            "windows": windows,
        })
    return rows


def _run_background_cli_usage_probe(slot: str) -> None:
    """Invoked out-of-band via `--probe-cli-usage <slot>` to refresh `{slot}_quota.json`."""
    exe = _resolve_self_agy_exe(slot)
    if not exe:
        return
    env = dict(os.environ)
    env["AGY_QUOTA_PROBE_CHILD"] = "1"
    env["AGY_TELEMETRY_HUD"] = "0"
    try:
        completed = subprocess.run(
            [exe, "--print", "/usage", "--output-format", "json", "--print-timeout", "12s"],
            cwd=str(platform_paths.safe_inspect_cwd()),
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=16,
            env=env,
            creationflags=platform_paths.no_window_flags(),
        )
        if completed.returncode != 0 or not completed.stdout.strip():
            return
        payload = json.loads(completed.stdout.strip())
        groups = _parse_cli_usage_groups(payload)
        if not groups:
            return
        telem_dir = _telemetry_dir()
        target = telem_dir / f"{slot}_quota.json"
        existing = without_ls_credentials(read_json_safe(target))
        now_iso = datetime.now(timezone.utc).isoformat()
        now_ms = int(time.time() * 1000)
        merged = dict(existing)
        merged.update({
            "available": True,
            "reason": "ok",
            "slot": slot,
            "source": "cli_usage",
            "quota_groups": groups,
            "checkedAt": now_iso,
            "checkedAtMs": now_ms,
            "updatedAt": time.time(),
        })
        write_json_atomic(target, merged)
        # Also mirror into {slot}_telemetry.json quota section if present
        telem_path = telem_dir / f"{slot}_telemetry.json"
        telem = read_json_safe(telem_path)
        if telem:
            telem["quota"] = {
                "available": True,
                "reason": "ok",
                "source": "cli_usage",
                "tierName": merged.get("tierName") or "Pro",
                "models": _quota_groups_to_models(merged),
                "checkedAt": now_iso,
                "checkedAtMs": now_ms,
            }
            telem["generatedAt"] = now_iso
            write_json_atomic(telem_path, telem)
    except Exception:
        pass


def _maybe_spawn_cli_usage_probe(slot: str, existing: dict[str, Any]) -> None:
    if os.environ.get("AGY_QUOTA_PROBE_CHILD") == "1":
        return
    now_ts = time.time()
    if not _quota_needs_cli_probe(existing, now_ts):
        return
    lock_path = _telemetry_dir() / f".{slot}_quota_probe.lock"
    try:
        if lock_path.is_file() and (now_ts - lock_path.stat().st_mtime) < 120.0:
            return
        lock_path.parent.mkdir(parents=True, exist_ok=True)
        lock_path.write_text(f"{os.getpid()} {now_ts}\n", encoding="utf-8")
        env = dict(os.environ)
        env["AGY_QUOTA_PROBE_CHILD"] = "1"
        popen_kwargs: dict[str, Any] = {
            "stdin": subprocess.DEVNULL,
            "stdout": subprocess.DEVNULL,
            "stderr": subprocess.DEVNULL,
            "env": env,
            "close_fds": True,
        }
        if platform_paths.is_windows():
            popen_kwargs["creationflags"] = (
                getattr(subprocess, "CREATE_NO_WINDOW", 0)
                | getattr(subprocess, "DETACHED_PROCESS", 0)
                | getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
            )
        else:
            popen_kwargs["start_new_session"] = True
        subprocess.Popen(
            [sys.executable, "-X", "utf8", str(Path(__file__).resolve()), "--probe-cli-usage", slot],
            **popen_kwargs,
        )
    except Exception:
        pass


_CLI_LOG_EMAIL_RE = re.compile(
    r"(?:authenticated successfully as |applyAuthResult:\s*email=)([A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,})"
)


def _detect_local_cli_email() -> str:
    log_dir = Path.home() / ".gemini" / "antigravity-cli" / "log"
    if not log_dir.is_dir():
        return ""
    try:
        logs = sorted(log_dir.glob("cli-*.log"), key=lambda p: p.stat().st_mtime, reverse=True)
    except OSError:
        return ""
    for lp in logs[:3]:
        try:
            text = lp.read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        matches = _CLI_LOG_EMAIL_RE.findall(text)
        if matches:
            return matches[-1].strip()[:120]
    return ""


def refresh_slot_quota(slot: str, event_name: str = "live", model_name: str = "", min_interval_sec: float = 15.0) -> dict[str, Any]:
    """Use the current process's service credentials only, never cached credentials."""
    target = _telemetry_dir() / f"{slot}_quota.json"
    cached = read_json_safe(target)
    existing = without_ls_credentials(cached)

    now_ms = int(time.time() * 1000)
    prev_ms = int(existing.get("checkedAtMs") or 0)
    stale = (now_ms - prev_ms) > int(min_interval_sec * 1000)

    current = slot == detect_slot()
    ls_addr = os.environ.get("ANTIGRAVITY_LS_ADDRESS", "").strip() if current else ""
    ls_csrf = os.environ.get("ANTIGRAVITY_CSRF_TOKEN", "").strip() if current else ""

    quota_data: dict[str, Any] | None = None
    if (stale or not existing.get("models")) and ls_addr and ls_csrf:
        quota_data = fetch_quota_from_ls(ls_addr, ls_csrf, timeout_sec=1.0)
        if quota_data:
            quota_data["source"] = f"{event_name}"

    if quota_data:
        out = without_ls_credentials(quota_data)
        # Preserve fresh authoritative CLI quota_groups if LS returned partial windows
        if existing.get("quota_groups") and not out.get("quota_groups"):
            out["quota_groups"] = existing["quota_groups"]
        if not out.get("accountEmail"):
            out["accountEmail"] = existing.get("accountEmail") or _detect_local_cli_email()
        out["slot"] = slot
        out["activeModel"] = model_name or existing.get("activeModel", "")
        out["updatedAt"] = time.time()
        write_json_atomic(target, out)
        # Keep agy-telemetry cache in sync for agy1 only when it doesn't have fresher cli /usage data
        if slot == "agy1":
            try:
                agy1_cache_file = _agy1_cache_path()
                cur_cache = read_json_safe(agy1_cache_file)
                cur_is_fresh_cli = (
                    cur_cache.get("source") in ("cli", "cli+ls")
                    and cur_cache.get("cacheVersion") == 3
                    and (now_ms - int(cur_cache.get("checkedAtMs") or 0)) < 300_000
                )
                if not cur_is_fresh_cli:
                    sync_cache = {
                        k: out[k]
                        for k in (
                            "available",
                            "reason",
                            "tierName",
                            "promptCredits",
                            "monthlyPromptCredits",
                            "flowCredits",
                            "models",
                            "checkedAt",
                            "checkedAtMs",
                        )
                        if k in out
                    }
                    write_json_atomic(agy1_cache_file, sync_cache)
            except Exception:
                pass
        return out

    # Fallback mirror from agy-telemetry cache only when target is missing/cache-sourced and cache is fresher
    if slot == "agy1":
        agy1_cache = read_json_safe(_agy1_cache_path())
        cache_ms = int(agy1_cache.get("checkedAtMs") or 0)
        existing_src = str(existing.get("source") or "").strip().lower()
        existing_is_live = bool(existing.get("models") or existing.get("quota_groups")) and existing_src not in ("", "agy-telemetry-cache", "cache")
        cache_fresh = cache_ms > 0 and (now_ms - cache_ms) <= 1800 * 1000
        if (agy1_cache.get("models") or agy1_cache.get("tierName")) and cache_fresh and (
            not (existing.get("models") or existing.get("quota_groups")) or (not existing_is_live and cache_ms > prev_ms)
        ):
            out = {
                "available": True,
                "reason": agy1_cache.get("reason", "cache"),
                "accountName": existing.get("accountName", ""),
                "accountEmail": existing.get("accountEmail", ""),
                "tierName": agy1_cache.get("tierName", ""),
                "promptCredits": agy1_cache.get("promptCredits"),
                "monthlyPromptCredits": agy1_cache.get("monthlyPromptCredits"),
                "flowCredits": agy1_cache.get("flowCredits"),
                "models": agy1_cache.get("models", []),
                "checkedAt": agy1_cache.get("checkedAt") or datetime.now(timezone.utc).isoformat(),
                "checkedAtMs": cache_ms or now_ms,
                "source": "agy-telemetry-cache",
                "slot": slot,
                "activeModel": model_name or existing.get("activeModel", ""),
                "updatedAt": time.time(),
            }
            write_json_atomic(target, out)
            return out

    local_email = existing.get("accountEmail") or _detect_local_cli_email()
    if existing and ((model_name and model_name != existing.get("activeModel")) or (local_email and not existing.get("accountEmail"))):
        if model_name:
            existing["activeModel"] = model_name
        if local_email and not existing.get("accountEmail"):
            existing["accountEmail"] = local_email
        existing["updatedAt"] = time.time()
        write_json_atomic(target, existing)
    elif existing != cached:
        write_json_atomic(target, existing)
    return existing


# ---------------- Cross-Account CLI Live Telemetry Bridge ----------------

def _pricing_for_model(model: str) -> tuple[float, float, float, int]:
    low = (model or "").strip().lower()
    for patterns, p_in, p_cache, p_out, ctx_lim in _PRICING_TABLE:
        if any(pat in low for pat in patterns):
            return p_in, p_cache, p_out, ctx_lim
    return 1.25, 0.125, 10.0, 1_000_000


def _step_cost(model: str, in_tok: int, cache_tok: int, out_tok: int) -> tuple[float, float, float, float]:
    p_in, p_cache, p_out, _ = _pricing_for_model(model)
    c_in = (in_tok / 1_000_000.0) * p_in
    c_cache = (cache_tok / 1_000_000.0) * p_cache
    c_out = (out_tok / 1_000_000.0) * p_out
    saved = (cache_tok / 1_000_000.0) * max(0.0, p_in - p_cache)
    return c_in, c_cache, c_out, saved


def _extract_title(content: Any) -> str:
    if not isinstance(content, str) or not content.strip():
        return ""
    m = _USER_REQ_RE.search(content)
    text = m.group(1) if m else _META_TAIL_RE.sub("", content)
    text = re.sub(r"</?USER_REQUEST>", "", text, flags=re.IGNORECASE)
    text = " ".join(text.split()).strip()
    if not text:
        return ""
    return (text[:44].strip() + "…") if len(text) > 44 else text


def _parse_transcript_steps(tp: Path, conv_id: str) -> tuple[str, list[dict[str, Any]]]:
    entries: list[dict[str, Any]] = []
    try:
        with tp.open("r", encoding="utf-8", errors="replace") as fh:
            for line in fh:
                s = line.strip()
                if not s:
                    continue
                try:
                    obj = json.loads(s)
                    if isinstance(obj, dict):
                        entries.append(obj)
                except ValueError:
                    continue
    except OSError:
        return "", []

    title = ""
    for e in entries:
        if e.get("type") == "USER_INPUT" and e.get("content"):
            title = _extract_title(e.get("content"))
            if title:
                break

    steps: list[dict[str, Any]] = []
    last_model = "unknown"
    for i, e in enumerate(entries):
        if e.get("type") != "PLANNER_RESPONSE":
            continue
        model = str(e.get("model") or e.get("model_name") or "").strip()
        if model and model.lower() not in ("unknown", "auto", "default", "none"):
            last_model = model
        else:
            model = last_model

        in_tok = max(0, int(e.get("input_tokens") or 0))
        cache_tok = max(0, int(e.get("cache_read_tokens") or 0))
        out_tok = max(0, int(e.get("output_tokens") or 0))
        total_in = in_tok + cache_tok

        created_at = str(e.get("created_at") or "").strip() or None
        created_ts = _parse_iso_ts(created_at) if created_at else 0.0
        duration_ms: float | None = None
        if created_ts > 0 and i + 1 < len(entries):
            nxt = entries[i + 1]
            if nxt.get("source") == "MODEL" and nxt.get("created_at"):
                nxt_ts = _parse_iso_ts(nxt.get("created_at"))
                if nxt_ts > created_ts and (nxt_ts - created_ts) < 600.0:
                    duration_ms = round((nxt_ts - created_ts) * 1000.0, 1)

        tc = e.get("tool_calls")
        tool_names = [
            str(item.get("name"))
            for item in (tc if isinstance(tc, list) else [])
            if isinstance(item, dict) and item.get("name")
        ]
        step_idx = int(e["step_index"]) if isinstance(e.get("step_index"), (int, float)) else i
        hit_rate = round((cache_tok / total_in) * 100.0, 1) if total_in > 0 else 0.0
        tps = round(out_tok / (duration_ms / 1000.0), 1) if (duration_ms and duration_ms > 0 and out_tok > 0) else None
        steps.append({
            "key": f"{conv_id}:{step_idx}",
            "conversationId": conv_id,
            "sessionTitle": title or None,
            "stepIndex": step_idx,
            "createdAt": created_at,
            "createdMs": int(created_ts * 1000) if created_ts > 0 else None,
            "model": model,
            "inputTokens": in_tok,
            "freshInputTokens": in_tok,
            "cacheReadTokens": cache_tok,
            "totalInputTokens": total_in,
            "outputTokens": out_tok,
            "cacheHitRate": hit_rate,
            "hasToolCalls": bool(tool_names),
            "toolNames": tool_names,
            "durationMs": duration_ms,
            "tokPerSec": tps,
            "timingSource": "transcript_s" if duration_ms else "none",
        })
    return title, steps


def _discover_user_cli_transcripts(extra_path: str = "", max_files: int = 40) -> list[tuple[float, int, str, Path]]:
    found: dict[str, tuple[float, int, str, Path]] = {}
    brain = Path.home() / ".gemini" / "antigravity-cli" / "brain"
    if brain.is_dir():
        try:
            for conv_dir in brain.iterdir():
                if not conv_dir.is_dir():
                    continue
                tp = conv_dir / ".system_generated" / "logs" / "transcript.jsonl"
                try:
                    st = tp.stat()
                    if st.st_size > 0:
                        found[conv_dir.name] = (st.st_mtime, st.st_size, conv_dir.name, tp)
                except OSError:
                    continue
        except OSError:
            pass

    if extra_path:
        ep = Path(extra_path)
        try:
            st = ep.stat()
            if ep.is_file() and st.st_size > 0:
                norm = str(ep).replace("\\", "/")
                m = re.search(r"/brain/([^/]+)/", norm)
                cid = m.group(1) if m else ep.parent.name
                prev = found.get(cid)
                if not prev or st.st_mtime >= prev[0]:
                    found[cid] = (st.st_mtime, st.st_size, cid, ep)
        except OSError:
            pass

    ordered = sorted(found.values(), key=lambda x: x[0], reverse=True)
    return ordered[:max_files]


def _summarize_for_history(tp: Path, conv_id: str, mtime: float, size: int) -> dict[str, Any]:
    title, steps = _parse_transcript_steps(tp, conv_id)
    daily: dict[str, dict[str, Any]] = {}
    last_ts = mtime
    last_model = "unknown"
    for st in steps:
        ts_sec = (st["createdMs"] / 1000.0) if st.get("createdMs") else mtime
        if ts_sec > last_ts:
            last_ts = ts_sec
        if st.get("model") and st["model"] != "unknown":
            last_model = st["model"]
        dt_local = datetime.fromtimestamp(ts_sec).astimezone()
        dk = dt_local.strftime("%Y-%m-%d")
        bucket = daily.setdefault(dk, {
            "freshInputTokens": 0,
            "cacheReadTokens": 0,
            "outputTokens": 0,
            "steps": 0,
            "byModel": {},
        })
        in_t = st["inputTokens"]
        ca_t = st["cacheReadTokens"]
        out_t = st["outputTokens"]
        bucket["freshInputTokens"] += in_t
        bucket["cacheReadTokens"] += ca_t
        bucket["outputTokens"] += out_t
        bucket["steps"] += 1
        m_name = st.get("model") or "unknown"
        mb = bucket["byModel"].setdefault(m_name, {"in": 0, "cache": 0, "out": 0})
        mb["in"] += in_t
        mb["cache"] += ca_t
        mb["out"] += out_t
    return {
        "conversationId": conv_id,
        "title": title,
        "mtime": mtime,
        "size": size,
        "stepCount": len(steps),
        "lastActiveTs": last_ts,
        "latestModel": last_model,
        "daily": daily,
    }


def _build_history_and_cost(
    slot: str,
    discovered: list[tuple[float, int, str, Path]],
    active_steps: list[dict[str, Any]],
) -> tuple[dict[str, Any], dict[str, Any], list[dict[str, Any]]]:
    idx_path = _telemetry_dir() / f"{slot}_index_cache.json"
    idx_raw = read_json_safe(idx_path)
    files_cache: dict[str, dict[str, Any]] = (
        dict(idx_raw.get("files") or {})
        if idx_raw.get("version") == _INDEX_CACHE_VERSION and isinstance(idx_raw.get("files"), dict)
        else {}
    )
    dirty = False
    for mtime, size, cid, tp in discovered:
        entry = files_cache.get(cid)
        if not entry or entry.get("mtime") != mtime or entry.get("size") != size:
            files_cache[cid] = _summarize_for_history(tp, cid, mtime, size)
            dirty = True
    if dirty:
        write_json_atomic(idx_path, {"version": _INDEX_CACHE_VERSION, "files": files_cache})

    today_local = datetime.now().astimezone().date()
    c7 = today_local - timedelta(days=6)
    c30 = today_local - timedelta(days=29)
    today_key = today_local.strftime("%Y-%m-%d")

    day_agg: dict[str, dict[str, Any]] = {}
    model_totals_30d: dict[str, list[float]] = {}  # model -> [in, cache, out, cost, saved]
    all_model_totals: dict[str, list[float]] = {}

    def _new_period() -> dict[str, Any]:
        return {
            "freshInputTokens": 0,
            "cacheReadTokens": 0,
            "outputTokens": 0,
            "totalTokens": 0,
            "stepsCount": 0,
            "sessions": set(),
            "activeDays": set(),
            "inputCostUsd": 0.0,
            "cacheReadCostUsd": 0.0,
            "outputCostUsd": 0.0,
            "totalCostUsd": 0.0,
            "cacheSavedUsd": 0.0,
        }

    periods_raw = {k: _new_period() for k in ("today", "last7d", "last30d", "all")}

    for cid, meta in files_cache.items():
        daily = meta.get("daily") or {}
        for dk, b in daily.items():
            try:
                d_date = datetime.strptime(dk, "%Y-%m-%d").date()
            except ValueError:
                continue
            in_t = int(b.get("freshInputTokens") or 0)
            ca_t = int(b.get("cacheReadTokens") or 0)
            out_t = int(b.get("outputTokens") or 0)
            tot_t = in_t + ca_t + out_t
            st_cnt = int(b.get("steps") or 0)
            c_in = c_ca = c_out = c_sav = 0.0
            for m_name, mb in (b.get("byModel") or {}).items():
                mi, mc, mo = int(mb.get("in") or 0), int(mb.get("cache") or 0), int(mb.get("out") or 0)
                ci, cca, co, sv = _step_cost(m_name, mi, mc, mo)
                c_in += ci
                c_ca += cca
                c_out += co
                c_sav += sv
                am = all_model_totals.setdefault(m_name, [0.0, 0.0, 0.0, 0.0, 0.0])
                am[0] += mi; am[1] += mc; am[2] += mo; am[3] += (ci + cca + co); am[4] += sv
                if d_date >= c30:
                    m30 = model_totals_30d.setdefault(m_name, [0.0, 0.0, 0.0, 0.0, 0.0])
                    m30[0] += mi; m30[1] += mc; m30[2] += mo; m30[3] += (ci + cca + co); m30[4] += sv
            c_tot = c_in + c_ca + c_out

            da = day_agg.setdefault(dk, {
                "freshInputTokens": 0, "cacheReadTokens": 0, "outputTokens": 0,
                "totalTokens": 0, "stepsCount": 0, "sessions": set(), "costUsd": 0.0,
            })
            da["freshInputTokens"] += in_t
            da["cacheReadTokens"] += ca_t
            da["outputTokens"] += out_t
            da["totalTokens"] += tot_t
            da["stepsCount"] += st_cnt
            da["sessions"].add(cid)
            da["costUsd"] += c_tot

            targets = ["all"]
            if d_date >= c30:
                targets.append("last30d")
            if d_date >= c7:
                targets.append("last7d")
            if dk == today_key:
                targets.append("today")
            for tk in targets:
                pr = periods_raw[tk]
                pr["freshInputTokens"] += in_t
                pr["cacheReadTokens"] += ca_t
                pr["outputTokens"] += out_t
                pr["totalTokens"] += tot_t
                pr["stepsCount"] += st_cnt
                pr["sessions"].add(cid)
                if tot_t > 0:
                    pr["activeDays"].add(dk)
                pr["inputCostUsd"] += c_in
                pr["cacheReadCostUsd"] += c_ca
                pr["outputCostUsd"] += c_out
                pr["totalCostUsd"] += c_tot
                pr["cacheSavedUsd"] += c_sav

    days_list: list[dict[str, Any]] = []
    non_zero: list[int] = []
    for offset in range(111, -1, -1):
        dt = today_local - timedelta(days=offset)
        dk = dt.strftime("%Y-%m-%d")
        da = day_agg.get(dk)
        tot = int(da["totalTokens"]) if da else 0
        if tot > 0:
            non_zero.append(tot)
        days_list.append({
            "date": dk,
            "freshInputTokens": int(da["freshInputTokens"]) if da else 0,
            "cacheReadTokens": int(da["cacheReadTokens"]) if da else 0,
            "outputTokens": int(da["outputTokens"]) if da else 0,
            "totalTokens": tot,
            "sessionsCount": len(da["sessions"]) if da else 0,
            "stepsCount": int(da["stepsCount"]) if da else 0,
            "costUsd": round(float(da["costUsd"]), 4) if da else 0.0,
            "isToday": offset == 0,
            "level": 0,
        })
    non_zero.sort()
    q25 = non_zero[int(len(non_zero) * 0.25)] if non_zero else 0
    q50 = non_zero[int(len(non_zero) * 0.50)] if non_zero else 0
    q75 = non_zero[int(len(non_zero) * 0.75)] if non_zero else 0
    for d in days_list:
        t = d["totalTokens"]
        d["level"] = 0 if t <= 0 else (1 if t <= q25 else (2 if t <= q50 else (3 if t <= q75 else 4)))

    max_streak = run = 0
    for d in days_list:
        if d["totalTokens"] > 0:
            run += 1
            if run > max_streak:
                max_streak = run
        else:
            run = 0
    cur_streak = 0
    idx = len(days_list) - 1
    if idx >= 0 and days_list[idx]["totalTokens"] == 0:
        idx -= 1
    while idx >= 0 and days_list[idx]["totalTokens"] > 0:
        cur_streak += 1
        idx -= 1

    def _finish_period(p: dict[str, Any]) -> dict[str, Any]:
        return {
            "freshInputTokens": p["freshInputTokens"],
            "cacheReadTokens": p["cacheReadTokens"],
            "outputTokens": p["outputTokens"],
            "totalTokens": p["totalTokens"],
            "sessionsCount": len(p["sessions"]),
            "stepsCount": p["stepsCount"],
            "activeDays": len(p["activeDays"]),
            "inputCostUsd": round(p["inputCostUsd"], 4),
            "cacheReadCostUsd": round(p["cacheReadCostUsd"], 4),
            "outputCostUsd": round(p["outputCostUsd"], 4),
            "totalCostUsd": round(p["totalCostUsd"], 4),
            "cacheSavedUsd": round(p["cacheSavedUsd"], 4),
            "withoutCacheCostUsd": round(p["totalCostUsd"] + p["cacheSavedUsd"], 4),
        }

    periods_out = {k: _finish_period(v) for k, v in periods_raw.items()}
    grand_tok = sum(int(v[0] + v[1] + v[2]) for v in all_model_totals.values())
    by_model = []
    for m_name, vals in sorted(all_model_totals.items(), key=lambda kv: kv[1][0] + kv[1][1] + kv[1][2], reverse=True)[:6]:
        mtok = int(vals[0] + vals[1] + vals[2])
        by_model.append({
            "model": m_name,
            "totalTokens": mtok,
            "totalCostUsd": round(vals[3], 4),
            "sharePercent": round((mtok / grand_tok) * 100.0, 1) if grand_tok > 0 else 0.0,
        })

    history = {
        "currentStreakDays": cur_streak,
        "longestStreakDays": max_streak,
        "activeDays112d": sum(1 for d in days_list if d["totalTokens"] > 0),
        "days": days_list,
        "periods": periods_out,
        "byModel": by_model,
    }

    p30 = periods_out["last30d"]
    basis_usd = p30["totalCostUsd"]
    cost = {
        "currency": "USD",
        "basisPeriod": "last30d",
        "scopeLabel": f"近 30 天 ({slot.upper()} CLI)",
        "inputCostUsd": p30["inputCostUsd"],
        "cacheReadCostUsd": p30["cacheReadCostUsd"],
        "outputCostUsd": p30["outputCostUsd"],
        "totalCostUsd": basis_usd,
        "cacheSavedUsd": p30["cacheSavedUsd"],
        "withoutCacheCostUsd": p30["withoutCacheCostUsd"],
        "periods": periods_out,
        "subscriptions": [
            {
                "id": "pro",
                "name": "Pro",
                "monthlyPriceUsd": 20,
                "utilizationPercent": round(min(999.9, (basis_usd / 20.0) * 100.0), 1),
                "roiRatio": round(basis_usd / 20.0, 2),
            },
            {
                "id": "ultra",
                "name": "Ultra",
                "monthlyPriceUsd": 200,
                "utilizationPercent": round(min(999.9, (basis_usd / 200.0) * 100.0), 1),
                "roiRatio": round(basis_usd / 200.0, 2),
            },
        ],
    }

    sessions_out = []
    for cid, meta in sorted(files_cache.items(), key=lambda kv: float(kv[1].get("lastActiveTs") or 0), reverse=True)[:12]:
        ts_val = float(meta.get("lastActiveTs") or 0)
        sessions_out.append({
            "conversationId": cid,
            "shortId": cid[:8],
            "title": meta.get("title") or None,
            "lastActiveAt": datetime.fromtimestamp(ts_val, timezone.utc).isoformat() if ts_val > 0 else None,
            "stepCount": int(meta.get("stepCount") or 0),
            "latestModel": meta.get("latestModel") or "unknown",
            "appSurface": "cli",
        })
    return history, cost, sessions_out


def publish_cli_telemetry(slot: str, hook_in: dict[str, Any], quota_obj: dict[str, Any]) -> None:
    """Publish live per-slot CLI telemetry snapshot to the shared telemetry directory."""
    now_ms = int(time.time() * 1000)
    event_name = str(hook_in.get("hookEventName") or "").strip()
    conv_id = str(hook_in.get("conversationId") or "").strip()
    transcript_path = str(hook_in.get("transcriptPath") or "").strip()
    model_hint = str(hook_in.get("modelName") or "").strip()
    if model_hint.lower() in ("auto", "default", "unknown", "none"):
        model_hint = ""

    telem_dir = _telemetry_dir()
    state_path = telem_dir / f"{slot}_hook_state.json"
    prev_state = read_json_safe(state_path)

    elapsed_ms: float | None = None
    if event_name == "PreInvocation":
        write_json_atomic(state_path, {
            "conversationId": conv_id or prev_state.get("conversationId", ""),
            "transcriptPath": transcript_path or prev_state.get("transcriptPath", ""),
            "modelName": model_hint or prev_state.get("modelName", ""),
            "invocationStartMs": now_ms,
            "updatedAtMs": now_ms,
        })
    elif event_name == "Stop":
        start_ms = prev_state.get("invocationStartMs")
        if isinstance(start_ms, (int, float)) and (not conv_id or conv_id == prev_state.get("conversationId")):
            diff = now_ms - float(start_ms)
            if 50.0 <= diff <= 600_000.0:
                elapsed_ms = round(diff, 1)

    effective_tp = transcript_path or str(prev_state.get("transcriptPath") or "")
    discovered = _discover_user_cli_transcripts(extra_path=effective_tp, max_files=40)
    if not discovered:
        return

    target_item = None
    if conv_id:
        for item in discovered:
            if item[2] == conv_id:
                target_item = item
                break
    if target_item is None:
        target_item = discovered[0]

    _, _, active_cid, active_tp = target_item
    title, steps = _parse_transcript_steps(active_tp, active_cid)

    # Apply hook_ms precision on Stop for the final pure-reply step
    if steps and event_name == "Stop" and elapsed_ms is not None:
        last_st = steps[-1]
        if (not last_st["hasToolCalls"] or last_st["durationMs"] is None) and last_st["outputTokens"] > 0:
            last_st["durationMs"] = elapsed_ms
            last_st["tokPerSec"] = round(last_st["outputTokens"] / (elapsed_ms / 1000.0), 1)
            last_st["timingSource"] = "hook_ms" if not last_st["hasToolCalls"] else "hook_turn_ms"

    total_uncached = sum(s["inputTokens"] for s in steps)
    total_cache = sum(s["cacheReadTokens"] for s in steps)
    total_in = total_uncached + total_cache
    total_out = sum(s["outputTokens"] for s in steps)
    peak_ctx = max((s["totalInputTokens"] for s in steps), default=0)
    reply_steps = sum(1 for s in steps if not s["hasToolCalls"])
    tool_steps = sum(1 for s in steps if s["hasToolCalls"])

    timed_out = 0
    timed_ms = 0.0
    speed_trend: list[dict[str, Any]] = []
    peak_tps: float | None = None
    for s in steps:
        if s.get("durationMs") and s["durationMs"] > 0 and s["outputTokens"] > 0:
            timed_out += s["outputTokens"]
            timed_ms += float(s["durationMs"])
        if s.get("tokPerSec") and s["tokPerSec"] > 0:
            tps_val = float(s["tokPerSec"])
            if peak_tps is None or tps_val > peak_tps:
                peak_tps = tps_val
            speed_trend.append({
                "stepIndex": s["stepIndex"],
                "tokPerSec": tps_val,
                "outputTokens": s["outputTokens"],
                "durationMs": s["durationMs"],
                "timingSource": s["timingSource"],
                "hasToolCalls": s["hasToolCalls"],
                "model": s["model"],
                "timestamp": s["createdAt"],
            })
    speed_trend = speed_trend[-16:]

    latest = steps[-1] if steps else None
    latest_timed = next((s for s in reversed(steps) if s.get("tokPerSec")), None)
    active_model = (
        (latest["model"] if latest and latest.get("model") and latest["model"] != "unknown" else "")
        or model_hint
        or str(quota_obj.get("activeModel") or "")
        or "unknown"
    )
    _, _, _, ctx_limit = _pricing_for_model(active_model)
    latest_ctx = latest["totalInputTokens"] if latest else 0
    ctx_pct = round(min(100.0, (latest_ctx / ctx_limit) * 100.0), 1) if ctx_limit > 0 else 0.0
    overall_cache_rate = round((total_cache / total_in) * 100.0, 1) if total_in > 0 else 0.0
    avg_tps = round(timed_out / (timed_ms / 1000.0), 1) if timed_ms > 0 else None

    quota_models = _quota_groups_to_models(quota_obj) or (
        quota_obj.get("models") if isinstance(quota_obj.get("models"), list) else []
    )
    quota_block = {
        "available": bool(quota_obj.get("available") and quota_models),
        "reason": quota_obj.get("reason") or ("ok" if quota_models else "unavailable"),
        "source": quota_obj.get("source") or "cli",
        "tierName": quota_obj.get("tierName") or None,
        "models": quota_models,
        "checkedAt": quota_obj.get("checkedAt") or datetime.now(timezone.utc).isoformat(),
        "checkedAtMs": int(quota_obj.get("checkedAtMs") or now_ms),
    }

    history, cost, sessions_out = _build_history_and_cost(slot, discovered, steps)
    now_iso = datetime.now(timezone.utc).isoformat()

    snapshot = {
        "schemaVersion": 2,
        "generatedAt": now_iso,
        "slot": slot,
        "appSurface": "cli",
        "selectedSessionId": active_cid,
        "summary": {
            "activeModel": active_model,
            "stepCount": len(steps),
            "replyStepCount": reply_steps,
            "toolStepCount": tool_steps,
            "latestTokPerSec": latest_timed["tokPerSec"] if latest_timed else None,
            "latestTimingSource": latest_timed["timingSource"] if latest_timed else "none",
            "avgTokPerSec": avg_tps,
            "peakTokPerSec": round(peak_tps, 1) if peak_tps is not None else None,
            "speedTrend": speed_trend,
            "overallCacheHitRate": overall_cache_rate,
            "latestCacheHitRate": latest["cacheHitRate"] if latest else 0.0,
            "latestContextTokens": latest_ctx,
            "peakContextTokens": peak_ctx,
            "contextWindowLimit": ctx_limit,
            "contextUsagePercent": ctx_pct,
            "remainingContextTokens": max(0, ctx_limit - latest_ctx),
            "totalInputTokens": total_in,
            "totalUncachedInputTokens": total_uncached,
            "totalCacheReadTokens": total_cache,
            "totalOutputTokens": total_out,
        },
        "sessions": sessions_out,
        "steps": list(reversed(steps[-20:])),
        "recentSteps": list(reversed(steps[-20:])),
        "quota": quota_block,
        "history": history,
        "cost": cost,
    }
    write_json_atomic(_telemetry_dir() / f"{slot}_telemetry.json", snapshot)

    # Also refresh compact {slot}_metrics.json for agy-circuit board parity
    write_json_atomic(_telemetry_dir() / f"{slot}_metrics.json", {
        "input_tokens": total_uncached,
        "cache_read_tokens": total_cache,
        "cache_creation_tokens": 0,
        "output_tokens": total_out,
        "total_tokens": total_uncached + total_out,
        "context_tokens": latest_ctx,
        "context_limit": ctx_limit,
        "context_pct": ctx_pct,
        "cache_hit_rate": overall_cache_rate,
        "tok_per_sec": (latest_timed["tokPerSec"] if latest_timed else avg_tps) or 0.0,
        "model": active_model,
        "conversation_id": active_cid,
        "session_title": title,
        "slot": slot,
        "surface": "cli",
        "updated_at": time.time(),
    })


def main() -> None:
    if len(sys.argv) >= 3 and sys.argv[1] == "--probe-cli-usage":
        _run_background_cli_usage_probe(sys.argv[2].strip().lower())
        return

    if os.environ.get("AGY_QUOTA_PROBE_CHILD") == "1":
        return

    raw_in = ""
    try:
        if not sys.stdin.isatty():
            raw_in = sys.stdin.read()
    except Exception:
        pass

    hook_in: dict[str, Any] = {}
    if raw_in.strip():
        try:
            parsed = json.loads(raw_in)
            if isinstance(parsed, dict):
                hook_in = parsed
        except Exception:
            pass

    slot = detect_slot()
    event_name = str(hook_in.get("hookEventName") or "").strip()
    model_name = str(hook_in.get("modelName") or "").strip()
    if model_name.lower() == "auto":
        model_name = ""

    min_interval = 0.0 if event_name in ("SessionStart", "Stop", "") else 15.0
    quota_obj = refresh_slot_quota(
        slot,
        event_name=f"hook:{event_name or 'manual'}",
        model_name=model_name,
        min_interval_sec=min_interval,
    )

    try:
        publish_cli_telemetry(slot, hook_in, quota_obj or {})
    except Exception:
        pass

    if event_name in ("SessionStart", "Stop", ""):
        _maybe_spawn_cli_usage_probe(slot, quota_obj or {})


if __name__ == "__main__":
    try:
        main()
    except Exception:
        pass
    if not (len(sys.argv) >= 2 and sys.argv[1] == "--probe-cli-usage"):
        sys.stdout.write("{}\n")
        sys.stdout.flush()
