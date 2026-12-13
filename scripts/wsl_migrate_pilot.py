"""Non-destructive WSL pilot migration assistant for Windows AGY slots (default: `agy4`).

Preserves the legacy Windows account, `.credential` file, `presets.json`, and
`~/.wslconfig` completely untouched. Creates or idempotently reuses an isolated
`agy-wsl-*` profile and records slot mapping suggestions in a standalone pilot
state file inside the plugin data directory.
"""

from __future__ import annotations

import json
import os
import re
import sys
import time
from pathlib import Path
from typing import Any
from uuid import uuid4

_SCRIPTS_DIR = str(Path(__file__).resolve().parent)
if _SCRIPTS_DIR not in sys.path:
    sys.path.insert(0, _SCRIPTS_DIR)
import wsl_agy_profiles  # noqa: E402


ALLOWED_SOURCE_SLOTS = ("agy2", "agy3", "agy4")
DEFAULT_SOURCE_SLOT = "agy4"
DEFAULT_TARGET_NAME = "agy4-wsl"
PILOT_STATE_FILENAME = "wsl_pilot_state.json"

_SENSITIVE_KEY_RE = re.compile(r"(token|secret|password|passwd|credential|oauth|cookie|api[_-]?key|auth)", re.IGNORECASE)


def default_data_dir() -> Path:
    env_dir = str(os.environ.get("AGY_CIRCUIT_DATA_DIR") or "").strip()
    if env_dir:
        return Path(env_dir)
    from platform_paths import data_dir
    return data_dir()


def default_pilot_state_path(data_dir: Path | None = None) -> Path:
    return (data_dir or default_data_dir()) / PILOT_STATE_FILENAME


def _validate_source_slot(source_slot: str) -> str:
    slot = source_slot.strip() if isinstance(source_slot, str) else ""
    if slot not in ALLOWED_SOURCE_SLOTS:
        raise ValueError(f"仅支持迁移 Windows 独立槽位（{', '.join(ALLOWED_SOURCE_SLOTS)}），不支持：{source_slot!r}。")
    return slot


def _validate_target_name(target_name: str) -> str:
    name = target_name.strip() if isinstance(target_name, str) else ""
    if not name or len(name) > 40 or not name.isprintable():
        raise ValueError("请输入 1–40 个可显示字符作为试点 WSL 实例名称。")
    return name


def read_pilot_state(state_file: Path | None = None) -> dict[str, Any]:
    """Read the standalone pilot migration state file without modifying disk."""
    target = state_file or default_pilot_state_path()
    try:
        if not target.is_file():
            return {"version": 1, "migrations": {}}
        data = json.loads(target.read_text(encoding="utf-8", errors="replace"))
    except Exception:
        return {"version": 1, "migrations": {}}
    if not isinstance(data, dict):
        return {"version": 1, "migrations": {}}
    migrations = data.get("migrations")
    return {
        "version": int(data.get("version") or 1),
        "updated_at": data.get("updated_at"),
        "migrations": dict(migrations) if isinstance(migrations, dict) else {},
    }


def _write_pilot_state(state: dict[str, Any], state_file: Path) -> None:
    state_file.parent.mkdir(parents=True, exist_ok=True)
    staged = state_file.with_name(f".{state_file.name}.{uuid4().hex}.tmp")
    try:
        staged.write_text(json.dumps(state, ensure_ascii=False, indent=2), encoding="utf-8")
        os.replace(staged, state_file)
    finally:
        staged.unlink(missing_ok=True)


def _inspect_source_settings(source_slot: str, source_home: Path | None = None) -> dict[str, Any]:
    """Read-only inspection of non-sensitive `settings.json` metadata for `source_slot`."""
    home = source_home or Path(f"C:/Users/{source_slot}")
    settings_path = home / ".gemini" / "antigravity-cli" / "settings.json"
    info: dict[str, Any] = {
        "source_path": str(settings_path),
        "target_wsl_path": "~/.gemini/antigravity-cli/settings.json",
        "accessible": False,
        "safe_keys": [],
        "excluded_keys": [],
    }
    try:
        if not settings_path.is_file():
            info["note"] = "未找到或尚未生成 settings.json，新实例将使用默认配置。"
            return info
        raw = json.loads(settings_path.read_text(encoding="utf-8", errors="replace"))
    except OSError:
        info["note"] = "受 Windows 用户目录权限隔离限制不可直读，不影响试点创建。"
        return info
    except ValueError:
        info["note"] = "settings.json 解析失败，已跳过读取。"
        return info

    info["accessible"] = True
    if isinstance(raw, dict):
        safe_keys = []
        excluded_keys = []
        for k in sorted(raw.keys()):
            if _SENSITIVE_KEY_RE.search(str(k)):
                excluded_keys.append(str(k))
            else:
                safe_keys.append(str(k))
        info["safe_keys"] = safe_keys
        info["excluded_keys"] = excluded_keys
        info["note"] = f"检测到 {len(safe_keys)} 项非敏感偏好配置（已过滤 {len(excluded_keys)} 项敏感字段）。"
    return info


def _find_existing_target(profiles: dict[str, str], target_name: str) -> tuple[str, str]:
    target_cf = target_name.casefold()
    for slot, name in profiles.items():
        if isinstance(name, str) and name.strip().casefold() == target_cf:
            return slot, name.strip()
    return "", ""


def build_pilot_migration_plan(
    source_slot: str = DEFAULT_SOURCE_SLOT,
    target_name: str = DEFAULT_TARGET_NAME,
    *,
    distro: str | None = None,
    env_diag: dict[str, Any] | None = None,
    state_file: Path | None = None,
    source_home: Path | None = None,
) -> dict[str, Any]:
    """Build a read-only non-destructive WSL pilot migration plan for a Windows slot."""
    clean_slot = _validate_source_slot(source_slot)
    clean_name = _validate_target_name(target_name)
    diag = env_diag if env_diag is not None else wsl_agy_profiles.diagnose_wsl_environment(distro=distro)
    profiles = wsl_agy_profiles.read_profiles()
    existing_slot, existing_name = _find_existing_target(profiles, clean_name)

    resolved_state_file = state_file or default_pilot_state_path()
    pilot_state = read_pilot_state(resolved_state_file)
    existing_record = pilot_state.get("migrations", {}).get(clean_slot)

    settings_info = _inspect_source_settings(clean_slot, source_home=source_home)
    display_target_slot = existing_slot or "<将生成 agy-wsl-xxxxxxxxxxxx>"
    resolved_distro = str(diag.get("selected_distro") or wsl_agy_profiles.DEFAULT_DISTRO)

    safe_migratable_items = [
        {
            "id": "cli_settings",
            "label": "CLI 非敏感偏好配置 (settings.json)",
            "source": settings_info["source_path"],
            "target": settings_info["target_wsl_path"],
            "mode": "reference_or_copy_non_sensitive",
            "accessible": settings_info["accessible"],
            "safe_keys": settings_info["safe_keys"],
            "detail": settings_info.get("note") or "仅同步非敏感 CLI 偏好字段。",
        },
        {
            "id": "slot_mapping_state",
            "label": "试点槽位映射建议",
            "source": clean_slot,
            "target": display_target_slot,
            "mode": "plugin_pilot_state_file",
            "state_file": str(resolved_state_file),
            "detail": "记录于插件数据目录独立状态文件 wsl_pilot_state.json，不改写 presets.json。",
        },
        {
            "id": "project_context",
            "label": "跨账号共享项目上下文",
            "source": r"C:\Users\Public\agy\project_context",
            "target": "/mnt/c/Users/Public/agy/project_context",
            "mode": "shared_mount_auto",
            "detail": "项目上下文已位于公共目录，WSL 实例通过 /mnt/c 自动共享，无需搬迁。",
        },
        {
            "id": "workdir_mapping",
            "label": "工作区路径映射",
            "source": r"D:\<workspace>",
            "target": "/mnt/d/<workspace>",
            "mode": "pure_path_mapping",
            "detail": "通过 windows_to_wsl_path() 自动映射为 /mnt/<drive>/...，零文件复制。",
        },
    ]

    excluded_sensitive_items = [
        {
            "id": "windows_dpapi_credential",
            "label": f"{clean_slot}.credential（Windows DPAPI 加密登录凭据）",
            "path": rf"%LOCALAPPDATA%\agy\{clean_slot}.credential",
            "reason": "绑定 Windows 用户与本机 DPAPI 密钥，绝不读取、解密或搬迁。",
        },
        {
            "id": "oauth_tokens_and_cookies",
            "label": "OAuth Token / Refresh Token / 浏览器会话",
            "path": rf"C:\Users\{clean_slot}\AppData / .gemini 认证状态",
            "reason": "跨 OS/用户搬运令牌既不安全也易触发风控，改为在试点 WSL 实例内一次性浏览器 OAuth 登录。",
        },
        {
            "id": "local_history_db",
            "label": "conversation_summaries.db / jetski_state.pbtxt / installation_id",
            "path": rf"C:\Users\{clean_slot}\.gemini\antigravity-cli",
            "reason": "包含 Windows 本地路径索引与设备标识，原位保留在 Windows 旧槽位中供回退查询。",
        },
    ]

    legacy_slot_policy = {
        "source_slot": clean_slot,
        "preserve_windows_account": True,
        "preserve_credential_file": True,
        "modify_presets_json": False,
        "modify_wslconfig": False,
        "strategy": "non_destructive_parallel_pilot",
        "summary": (
            f"全程保留 Windows 原槽位 `{clean_slot}`（系统账号、{clean_slot}.credential、presets.json 及历史会话零修改），"
            f"新建隔离 WSL 实例 `{existing_name or clean_name}` 并行运行与验证。"
        ),
    }

    login_handoff_steps = [
        f"1. 确认试点 WSL 实例 `{existing_name or clean_name}` 已创建（实例 ID：`{display_target_slot}`，发行版：`{resolved_distro}`）。",
        f"2. 在插件面板点击「打开官方登录」或调用 `agycircuit_login_account(slot=\"{display_target_slot}\")` 打开独立 WSL 登录终端。",
        "3. 在打开的官方 `agy` 终端中按提示完成一次性浏览器 OAuth 登录（与 Windows 旧账号完全隔离）。",
        "4. 登录完成后，即可在看板对话标签页或编排节点中选用该 WSL 实例。",
    ]

    rollback_steps = [
        f"1. 如需回退，只需在面板或调用 `agycircuit_delete_account(slot=\"{display_target_slot}\", confirm=True)` 删除试点 WSL 实例。",
        f"2. 如需清理映射记录，可删除独立试点状态文件 `{resolved_state_file}`。",
        f"3. 原 Windows `{clean_slot}` 账号、凭据与全部历史记录自始至终未受任何改动，可立即继续使用。",
    ]

    ready = bool(diag.get("ready"))
    if not ready:
        summary = f"WSL 环境未就绪，暂不能执行 `{clean_slot}` → `{clean_name}` 迁移：{diag.get('summary') or '请先修复 WSL 环境'}。"
    elif existing_slot:
        summary = f"已检测到同名试点实例 `{existing_name}`（{existing_slot}），执行时将幂等复用并更新状态映射；原 Windows `{clean_slot}` 保持不变。"
    else:
        summary = f"WSL 环境就绪（{resolved_distro}），可安全创建隔离试点实例 `{clean_name}`，全程不修改原 Windows `{clean_slot}` 或 `.wslconfig`。"

    return {
        "source_slot": clean_slot,
        "target_name": existing_name or clean_name,
        "target_slot": existing_slot,
        "target_already_exists": bool(existing_slot),
        "distribution": resolved_distro,
        "ready": ready,
        "environment": diag,
        "state_file": str(resolved_state_file),
        "existing_state_record": existing_record,
        "safe_migratable_items": safe_migratable_items,
        "excluded_sensitive_items": excluded_sensitive_items,
        "legacy_slot_policy": legacy_slot_policy,
        "login_handoff_steps": login_handoff_steps,
        "rollback_steps": rollback_steps,
        "summary": summary,
    }


def execute_pilot_migration(
    source_slot: str = DEFAULT_SOURCE_SLOT,
    target_name: str = DEFAULT_TARGET_NAME,
    *,
    distro: str | None = None,
    dry_run: bool = True,
    state_file: Path | None = None,
    data_dir: Path | None = None,
    sync_binary: bool = False,
) -> dict[str, Any]:
    """Execute or dry-run the non-destructive WSL pilot migration for a Windows slot."""
    explicit_distro = distro.strip() if isinstance(distro, str) and distro.strip() else None
    resolved_state_file = state_file or default_pilot_state_path(data_dir)
    plan = build_pilot_migration_plan(
        source_slot=source_slot,
        target_name=target_name,
        distro=explicit_distro,
        state_file=resolved_state_file,
    )

    if dry_run:
        would_create = bool(plan["ready"] and not plan["target_already_exists"])
        return {
            "mode": "dry_run",
            "dry_run": True,
            "executed": False,
            "ready": plan["ready"],
            "status": "dry_run_ready" if plan["ready"] else "dry_run_blocked",
            "source_slot": plan["source_slot"],
            "target_name": plan["target_name"],
            "target_slot": plan["target_slot"],
            "target_already_exists": plan["target_already_exists"],
            "would_create_profile": would_create,
            "legacy_slot_preserved": True,
            "state_file": str(resolved_state_file),
            "plan": plan,
            "login_handoff_steps": plan["login_handoff_steps"],
            "rollback_steps": plan["rollback_steps"],
            "summary": f"[演练模式] {plan['summary']}",
        }

    if not plan["ready"]:
        raise ValueError(
            f"WSL 环境未就绪，无法执行 `{plan['source_slot']}` 试点迁移：{plan['environment'].get('summary') or '请先完成 WSL 自检'}。"
        )

    profiles = wsl_agy_profiles.read_profiles()
    existing_slot, existing_name = _find_existing_target(profiles, plan["target_name"])
    distro = plan["distribution"]

    if existing_slot:
        reused = True
        target_slot = existing_slot
        final_name = existing_name
    else:
        reused = False
        created = (
            wsl_agy_profiles.create_profile(plan["target_name"], distro=explicit_distro)
            if explicit_distro
            else wsl_agy_profiles.create_profile(plan["target_name"])
        )
        target_slot = str(created["slot"])
        final_name = str(created.get("name") or plan["target_name"])
        distro = str(created.get("distribution") or distro)

    binary_sync = wsl_agy_profiles.sync_shared_agy_binary(distro=distro) if sync_binary else None

    now = time.time()
    state = read_pilot_state(resolved_state_file)
    record = {
        "source_slot": plan["source_slot"],
        "target_name": final_name,
        "target_slot": target_slot,
        "distribution": distro,
        "status": "reused_pending_login" if reused else "provisioned_pending_login",
        "reused_existing": reused,
        "legacy_slot_preserved": True,
        "suggested_mapping": {
            "from_slot": plan["source_slot"],
            "to_slot": target_slot,
            "target_name": final_name,
            "mode": "parallel_pilot",
            "keep_legacy_fallback": True,
        },
        "updated_at": now,
    }
    state["version"] = 1
    state["updated_at"] = now
    state["migrations"][plan["source_slot"]] = record
    _write_pilot_state(state, resolved_state_file)

    refreshed_plan = build_pilot_migration_plan(
        source_slot=plan["source_slot"],
        target_name=final_name,
        env_diag=plan["environment"],
        state_file=resolved_state_file,
    )
    action_label = "幂等复用已有" if reused else "已创建隔离"
    summary = (
        f"{action_label} WSL 试点实例 `{final_name}`（{target_slot}，发行版 {distro}），"
        f"映射建议已写入 `{resolved_state_file}`；原 Windows `{plan['source_slot']}` 保持完好。"
    )

    return {
        "mode": "execute",
        "dry_run": False,
        "executed": True,
        "ready": True,
        "status": "reused" if reused else "created",
        "reused_existing": reused,
        "source_slot": plan["source_slot"],
        "target_name": final_name,
        "target_slot": target_slot,
        "distribution": distro,
        "legacy_slot_preserved": True,
        "binary_sync": binary_sync,
        "state_file": str(resolved_state_file),
        "state_record": record,
        "plan": refreshed_plan,
        "login_handoff_steps": refreshed_plan["login_handoff_steps"],
        "rollback_steps": refreshed_plan["rollback_steps"],
        "summary": summary,
    }
