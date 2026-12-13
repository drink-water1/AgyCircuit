"""Dynamic AGY account registry (`wsl`).

Manages dynamic AGY accounts in `accounts.json` with cross-process file locking,
atomic writes, backward-compatible reading/syncing of legacy `wsl-profiles.json`,
and strict separation from static native/Windows/Codex/DSH slots.
"""

from __future__ import annotations

import json
import os
import re
import sys
import threading
import time
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Iterator
from uuid import uuid4

_SCRIPTS_DIR = str(Path(__file__).resolve().parent.parent)
if _SCRIPTS_DIR not in sys.path:
    sys.path.insert(0, _SCRIPTS_DIR)

WSL_SLOT_RE = re.compile(r"agy-wsl-[a-f0-9]{12}\Z")
WSL_PROFILE_ID = WSL_SLOT_RE
DYNAMIC_SLOT_RE = re.compile(r"agy-wsl-[a-f0-9]{12}\Z")
VALID_BACKENDS = ("wsl",)
STATIC_SLOTS = frozenset({"agy1", "agy2", "agy3", "agy4", "agy5", "codex", "dsh"})
LINUX_USERNAME_RE = re.compile(r"^[a-z][a-z0-9_-]{1,31}\Z")

RESERVED_SYSTEM_USERNAMES = frozenset({
    "root", "daemon", "bin", "sys", "sync", "games", "man", "lp", "mail", "news",
    "uucp", "proxy", "www-data", "backup", "list", "irc", "gnats", "nobody",
    "systemd-network", "systemd-resolve", "systemd-timesync", "systemd-coredump",
    "messagebus", "syslog", "_apt", "uuidd", "tcpdump", "tss", "landscape",
    "pollinate", "sshd", "fwupd-refresh", "usbmux", "lxd", "dnsmasq", "ubuntu",
    "admin", "sudo", "docker", "agy", "agy1", "agy2", "agy3", "agy4", "agy5",
    "codex", "dsh", "node", "user",
})

# Optional explicit override for isolated unit tests.
REGISTRY_PATH: Path | None = None

_LOCK = threading.RLock()
_LOCK_DEPTH = 0


def _default_agy_dir() -> Path:
    if os.name == "nt":
        base = os.environ.get("LOCALAPPDATA") or str(Path.home())
        return Path(base) / "agy"
    if sys.platform == "darwin":
        return Path.home() / "Library" / "Application Support" / "agy"
    base = os.environ.get("XDG_CONFIG_HOME") or str(Path.home() / ".config")
    return Path(base) / "agy"


def _wsl_module() -> Any | None:
    mod = sys.modules.get("wsl_agy_profiles")
    if mod is not None:
        return mod
    try:
        import wsl_agy_profiles  # noqa: WPS433

        return wsl_agy_profiles
    except Exception:
        return None


def registry_path() -> Path:
    """Resolve the active unified accounts.json registry file path."""
    if REGISTRY_PATH is not None:
        return Path(REGISTRY_PATH)
    env_path = str(os.environ.get("AGY_ACCOUNTS_REGISTRY") or "").strip()
    if env_path:
        return Path(env_path)
    wsl_mod = _wsl_module()
    if wsl_mod is not None:
        wsl_reg = getattr(wsl_mod, "REGISTRY", None)
        wsl_default = getattr(wsl_mod, "_DEFAULT_REGISTRY", None)
        if wsl_reg is not None and (wsl_default is None or Path(wsl_reg) != Path(wsl_default)):
            return Path(wsl_reg).with_name("accounts.json")
    try:
        import platform_paths  # noqa: WPS433

        return platform_paths.accounts_registry_path()
    except Exception:
        return _default_agy_dir() / "accounts.json"


def legacy_wsl_registry_path() -> Path:
    """Resolve the legacy wsl-profiles.json path paired with `registry_path()`."""
    acc_file = registry_path()
    wsl_mod = _wsl_module()
    if wsl_mod is not None and getattr(wsl_mod, "REGISTRY", None) is not None:
        wsl_reg = Path(wsl_mod.REGISTRY)
        wsl_default = getattr(wsl_mod, "_DEFAULT_REGISTRY", None)
        if wsl_default is None or wsl_reg != Path(wsl_default):
            return wsl_reg
    if REGISTRY_PATH is not None or str(os.environ.get("AGY_ACCOUNTS_REGISTRY") or "").strip():
        return acc_file.with_name("wsl-profiles.json")
    try:
        import platform_paths  # noqa: WPS433

        return platform_paths.legacy_wsl_registry_path()
    except Exception:
        return _default_agy_dir() / "wsl-profiles.json"


@contextmanager
def registry_lock() -> Iterator[None]:
    """Reentrant thread + cross-process lock protecting account registry mutations."""
    global _LOCK_DEPTH
    with _LOCK:
        if _LOCK_DEPTH > 0:
            _LOCK_DEPTH += 1
            try:
                yield
            finally:
                _LOCK_DEPTH -= 1
            return

        target = registry_path()
        target.parent.mkdir(parents=True, exist_ok=True)
        lock_file = target.with_name(".accounts.lock")

        if os.name == "nt":
            import msvcrt

            with lock_file.open("a+b") as fh:
                fh.seek(0, os.SEEK_END)
                if fh.tell() == 0:
                    fh.write(b"\x00")
                    fh.flush()
                deadline = time.monotonic() + 30.0
                while True:
                    try:
                        fh.seek(0)
                        msvcrt.locking(fh.fileno(), msvcrt.LK_NBLCK, 1)
                        break
                    except OSError:
                        if time.monotonic() >= deadline:
                            raise TimeoutError("获取账号注册表锁超时。")
                        time.sleep(0.02)
                _LOCK_DEPTH += 1
                try:
                    yield
                finally:
                    _LOCK_DEPTH -= 1
                    try:
                        fh.seek(0)
                        msvcrt.locking(fh.fileno(), msvcrt.LK_UNLCK, 1)
                    except OSError:
                        pass
            return

        import fcntl

        with lock_file.open("a+b") as fh:
            fcntl.flock(fh.fileno(), fcntl.LOCK_EX)
            _LOCK_DEPTH += 1
            try:
                yield
            finally:
                _LOCK_DEPTH -= 1
                try:
                    fcntl.flock(fh.fileno(), fcntl.LOCK_UN)
                except OSError:
                    pass


def _retry_permission_error(action: Any) -> None:
    for idx in range(4):
        try:
            action()
            return
        except PermissionError:
            if idx == 3:
                raise
            time.sleep(0.02 * (idx + 1))


def _atomic_write_bytes(path: Path, raw: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    staged = path.with_name(f".{path.name}.{os.getpid()}.{uuid4().hex}.tmp")
    try:
        with staged.open("wb") as fh:
            fh.write(raw)
            fh.flush()
            try:
                os.fsync(fh.fileno())
            except OSError:
                pass
        _retry_permission_error(lambda: os.replace(staged, path))
    finally:
        try:
            staged.unlink(missing_ok=True)
        except OSError:
            pass


def _atomic_write_json(path: Path, payload: Any) -> None:
    raw = (json.dumps(payload, ensure_ascii=False, indent=2) + "\n").encode("utf-8")
    _atomic_write_bytes(path, raw)


def _unlink_with_retry(path: Path) -> None:
    _retry_permission_error(lambda: path.unlink(missing_ok=True))


def _snapshot_file(path: Path) -> tuple[bool, bytes | None]:
    try:
        return True, path.read_bytes()
    except FileNotFoundError:
        return False, None


def _restore_file_snapshot(path: Path, existed: bool, orig_bytes: bytes | None) -> None:
    if existed:
        _atomic_write_bytes(path, orig_bytes if orig_bytes is not None else b"")
    else:
        _unlink_with_retry(path)


def is_dynamic_slot(slot: Any) -> bool:
    return isinstance(slot, str) and bool(DYNAMIC_SLOT_RE.fullmatch(slot))


def slot_backend(slot: str) -> str:
    if WSL_SLOT_RE.fullmatch(slot):
        return "wsl"
    raise ValueError(f"无效的动态账号槽位 ID：{slot!r}")


def validate_slot(slot: Any) -> str:
    if not isinstance(slot, str) or not DYNAMIC_SLOT_RE.fullmatch(slot.strip()):
        raise ValueError("仅支持有效的动态账号槽位（agy-wsl-*）。")
    return slot.strip()


def validate_backend(backend: Any) -> str:
    val = str(backend or "").strip().lower()
    if val not in VALID_BACKENDS:
        raise ValueError(f"不支持的账号后端：{backend!r}（仅支持 wsl）。")
    return val


def validate_display_name(name: Any) -> str:
    cleaned = name.strip() if isinstance(name, str) else ""
    if not cleaned or len(cleaned) > 40 or not cleaned.isprintable() or any(ch in cleaned for ch in ("\r", "\n", "\t", "\x00")):
        raise ValueError("请输入 1–40 个可显示字符作为账号名称。")
    return cleaned


def validate_username(username: Any, *, slot: str = "") -> str:
    if username is None:
        return slot
    if not isinstance(username, str):
        raise ValueError("用户名必须是字符串。")
    raw = username.strip()
    if not raw:
        return slot
    if raw != username:
        raise ValueError("用户名不能包含首尾空白字符。")
    if not LINUX_USERNAME_RE.fullmatch(raw):
        raise ValueError("用户名须为 2–32 位小写字母开头的 ASCII 字符（仅允许 a-z、0-9、_、-）。")
    if raw in RESERVED_SYSTEM_USERNAMES:
        raise ValueError(f"禁止使用系统保留用户名：{raw}。")
    if raw.startswith("agy-wsl-") and slot and raw != slot:
        raise ValueError("自定义用户名不得伪造其他槽位 ID。")
    return raw


def _legacy_default_distro() -> str:
    wsl_mod = _wsl_module()
    if wsl_mod is not None:
        cfg_fn = getattr(wsl_mod, "resolve_configured_distro", None)
        if callable(cfg_fn):
            try:
                val = str(cfg_fn() or "").strip()
                if val:
                    return val
            except Exception:
                pass
        dist = getattr(wsl_mod, "DISTRO", None)
        if isinstance(dist, str) and dist.strip():
            return dist.strip()
        return str(getattr(wsl_mod, "DEFAULT_DISTRO", "Ubuntu-24.04"))
    return "Ubuntu-24.04"


def _normalize_record(slot: str, raw: dict[str, Any], *, fallback_order: int = 0) -> dict[str, Any]:
    backend = str(raw.get("backend") or slot_backend(slot)).strip().lower()
    if backend not in VALID_BACKENDS or backend != slot_backend(slot):
        raise ValueError(f"账号 {slot} 的后端类型无效：{backend!r}")
    name = validate_display_name(raw.get("name") or slot)
    raw_user = raw.get("username")
    if isinstance(raw_user, str) and raw_user.strip():
        username = validate_username(raw_user.strip(), slot=slot)
    else:
        username = slot
    distro = str(raw.get("distro") or raw.get("distribution") or "").strip()
    distro_pinned = bool(raw.get("distro_pinned")) if "distro_pinned" in raw else bool(distro)
    if backend == "wsl" and not distro:
        distro = _legacy_default_distro()
    enabled = bool(raw.get("enabled", True))
    order_raw = raw.get("order", fallback_order)
    order = int(order_raw) if isinstance(order_raw, int) and not isinstance(order_raw, bool) else fallback_order
    record = dict(raw)
    record.update({
        "slot": slot,
        "name": name,
        "backend": backend,
        "username": username,
        "distro": distro,
        "distro_pinned": distro_pinned,
        "enabled": enabled,
        "order": order,
        "legacy": bool(raw.get("legacy", False)),
    })
    return record


def _read_legacy_wsl_profiles() -> dict[str, str]:
    path = legacy_wsl_registry_path()
    try:
        if not path.is_file():
            return {}
        data = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return {}
    except Exception as exc:
        raise ValueError("WSL AGY 实例登记文件格式无效。") from exc
    if not isinstance(data, dict) or any(
        not WSL_SLOT_RE.fullmatch(str(key)) or not isinstance(val, str) for key, val in data.items()
    ):
        raise ValueError("WSL AGY 实例登记文件格式无效。")
    return {str(k): str(v) for k, v in data.items()}


def _retired_slot(slot: str) -> bool:
    # Keep past installations readable without offering retired accounts for dispatch.
    return bool(re.fullmatch(r"agy-docker-[a-f0-9]{12}", slot))


def _read_accounts_raw() -> dict[str, dict[str, Any]]:
    path = registry_path()
    records: dict[str, dict[str, Any]] = {}
    if path.is_file():
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except Exception as exc:
            raise ValueError("动态账号注册表文件格式无效。") from exc
        if not isinstance(data, dict):
            raise ValueError("动态账号注册表文件格式无效。")
        raw_accounts = data.get("accounts") if "accounts" in data else data
        if not isinstance(raw_accounts, dict):
            raise ValueError("动态账号注册表 accounts 字段格式无效。")
        for idx, (slot, item) in enumerate(raw_accounts.items()):
            if _retired_slot(slot):
                continue
            if not is_dynamic_slot(slot):
                raise ValueError(f"注册表包含非动态槽位：{slot!r}")
            if not isinstance(item, dict):
                raise ValueError(f"注册表条目 {slot!r} 格式无效。")
            records[slot] = _normalize_record(slot, item, fallback_order=idx)

    # Merge any legacy entries from wsl-profiles.json not yet materialized in accounts.json.
    legacy = _read_legacy_wsl_profiles()
    next_order = max((r["order"] for r in records.values()), default=-1) + 1
    for slot, name in legacy.items():
        if slot in records:
            continue
        records[slot] = _normalize_record(
            slot,
            {
                "slot": slot,
                "name": name,
                "backend": "wsl",
                "username": slot,
                "distro": "",
                "distro_pinned": False,
                "enabled": True,
                "legacy": True,
                "order": next_order,
            },
            fallback_order=next_order,
        )
        next_order += 1

    ordered = sorted(records.values(), key=lambda r: (int(r.get("order", 0)), str(r["slot"])))
    return {r["slot"]: r for r in ordered}


def _write_accounts_locked(accounts: dict[str, dict[str, Any]]) -> None:
    ordered = sorted(accounts.values(), key=lambda r: (int(r.get("order", 0)), str(r["slot"])))
    normalized: dict[str, dict[str, Any]] = {}
    for idx, rec in enumerate(ordered):
        copy = dict(rec)
        copy["order"] = idx
        normalized[copy["slot"]] = copy

    payload = {
        "version": 1,
        "updated_at": time.time(),
        "accounts": normalized,
    }
    primary_path = registry_path()
    legacy_path = legacy_wsl_registry_path()
    wsl_map = {
        slot: rec["name"]
        for slot, rec in normalized.items()
        if rec.get("backend") == "wsl"
    }
    primary_existed, primary_orig_bytes = _snapshot_file(primary_path)
    if primary_existed:
        previous = json.loads(primary_orig_bytes.decode("utf-8"))
        for key, value in previous.get("accounts", previous).items():
            if _retired_slot(key):
                normalized[key] = value
    # Pre-serialize both payloads so encoding errors fail before any disk mutation.
    json.dumps(payload, ensure_ascii=False, indent=2)
    json.dumps(wsl_map, ensure_ascii=False, indent=2)

    need_legacy = legacy_path.exists() or bool(wsl_map)
    if need_legacy and legacy_path.exists():
        _snapshot_file(legacy_path)

    primary_committed = False
    try:
        _atomic_write_json(primary_path, payload)
        primary_committed = True
        # Sync WSL entries to sibling/legacy wsl-profiles.json for backward compatibility.
        if need_legacy:
            _atomic_write_json(legacy_path, wsl_map)
    except Exception as exc:
        if primary_committed:
            try:
                _restore_file_snapshot(primary_path, primary_existed, primary_orig_bytes)
            except Exception as rb_exc:
                err_msg = (
                    f"同步账号注册表失败，且恢复原注册表 {primary_path} 失败"
                    f"（可能存在状态不一致）：写入错误={exc}；恢复错误={rb_exc}"
                )
                if isinstance(exc, OSError) or isinstance(rb_exc, OSError):
                    raise OSError(err_msg) from exc
                raise RuntimeError(err_msg) from exc
        raise


def list_accounts() -> dict[str, dict[str, Any]]:
    """Return all registered dynamic accounts (`wsl`) keyed by slot.

    Never returns static accounts (`agy1`, `agy2`..`agy5`, `codex`, `dsh`).
    """
    raw = _read_accounts_raw()
    return {slot: dict(rec) for slot, rec in raw.items() if is_dynamic_slot(slot)}


def get_account(slot: str) -> dict[str, Any]:
    """Return one dynamic account record by slot ID or raise ValueError."""
    clean_slot = validate_slot(slot)
    accounts = list_accounts()
    if clean_slot not in accounts:
        raise ValueError(f"未找到动态账号实例：{clean_slot}。")
    return dict(accounts[clean_slot])


def _resolve_wsl_create_distro(distro: str | None) -> str:
    wsl_mod = _wsl_module()
    if wsl_mod is not None:
        fn = getattr(wsl_mod, "resolve_create_distro", None)
        if callable(fn):
            return str(fn(distro))
        res_fn = getattr(wsl_mod, "resolve_distro", None)
        if callable(res_fn):
            return str(res_fn(distro, refresh=True))
    return str(distro or "Ubuntu-24.04").strip()


def _provision_created_resource(prov: Any) -> bool:
    """Interpret backend provision() result and roll back only newly created resources."""
    if not isinstance(prov, dict):
        return True if prov is None else bool(prov)
    for key in ("volume_created", "created", "created_volume", "provisioned"):
        if key in prov and prov[key] is not None:
            return bool(prov[key])
    if "created_resources" in prov and prov["created_resources"] is not None:
        res = prov["created_resources"]
        if isinstance(res, dict):
            return any(bool(val) for val in res.values())
        return bool(res)
    for key in ("reused", "reused_existing", "volume_reused", "volume_existed", "existed", "existing_volume"):
        if key in prov and prov[key] is not None:
            return not bool(prov[key])
    return True


def create_account(
    name: str,
    *,
    backend: str | None = None,
    username: str | None = None,
    distro: str | None = None,
    enabled: bool = True,
    provision: bool = True,
) -> dict[str, Any]:
    """Validate, provision, and atomically register a new dynamic WSL account."""
    clean_name = validate_display_name(name)
    resolved_backend = validate_backend(backend or "wsl")
    if not isinstance(enabled, bool):
        raise ValueError("enabled 必须是布尔值。")

    with registry_lock():
        accounts = _read_accounts_raw()
        if any(rec["name"].casefold() == clean_name.casefold() for rec in accounts.values()):
            raise ValueError(f"已有同名账号实例：{clean_name}。")

        for _ in range(16):
            slot = f"agy-{resolved_backend}-{uuid4().hex[:12]}"
            if slot not in accounts:
                break
        else:
            raise ValueError("生成唯一槽位 ID 失败，请重试。")

        resolved_user = validate_username(username, slot=slot) or slot
        target_distro = str(distro or "").strip()
        if resolved_backend == "wsl":
            target_distro = _resolve_wsl_create_distro(target_distro or None) if provision else (
                target_distro or _legacy_default_distro()
            )

        for existing in accounts.values():
            if existing["backend"] != resolved_backend:
                continue
            if resolved_backend == "wsl":
                same_distro = existing["distro"].casefold() == target_distro.casefold()
                if same_distro and existing["username"].casefold() == resolved_user.casefold():
                    raise ValueError(f"发行版 {target_distro} 中已登记用户名 {resolved_user}，请更换用户名。")

        now = time.time()
        next_order = max((int(r.get("order", 0)) for r in accounts.values()), default=-1) + 1
        account: dict[str, Any] = {
            "slot": slot,
            "name": clean_name,
            "backend": resolved_backend,
            "username": resolved_user,
            "distro": target_distro,
            "distro_pinned": bool(target_distro),
            "enabled": bool(enabled),
            "order": next_order,
            "legacy": False,
            "created_at": now,
            "updated_at": now,
        }

        provisioned = False
        if provision:
            if resolved_backend == "wsl":
                wsl_mod = _wsl_module()
                if wsl_mod is None:
                    raise ValueError("WSL 管理模块不可用。")
                prov = wsl_mod.provision_wsl_account(dict(account))
                if isinstance(prov, dict):
                    if prov.get("distro"):
                        account["distro"] = str(prov["distro"]).strip()
                        account["distro_pinned"] = True
                    if prov.get("username"):
                        account["username"] = str(prov["username"]).strip()
                    if prov.get("uid") is not None:
                        account["uid"] = int(prov["uid"])
                    if prov.get("home"):
                        account["home"] = str(prov["home"])
                provisioned = _provision_created_resource(prov)

        accounts[slot] = account
        try:
            _write_accounts_locked(accounts)
        except Exception as write_exc:
            if provisioned:
                try:
                    if resolved_backend == "wsl":
                        wsl_mod = _wsl_module()
                        if wsl_mod is not None and hasattr(wsl_mod, "_rollback_wsl_account"):
                            wsl_mod._rollback_wsl_account(account)
                except Exception as rb_exc:
                    loc_parts = [slot, str(account.get("username") or "").strip()]
                    if account.get("distro"):
                        loc_parts.append(str(account["distro"]).strip())
                    locator = "/".join(part for part in loc_parts if part)
                    err_msg = (
                        f"保存账号注册表失败且回滚新建 {resolved_backend} 资源"
                        f"（{locator}）失败："
                        f"写入错误={write_exc}；回滚错误={rb_exc}"
                    )
                    if isinstance(write_exc, OSError) or isinstance(rb_exc, OSError):
                        raise OSError(err_msg) from write_exc
                    raise RuntimeError(err_msg) from write_exc
            raise
        return dict(account)


def create_accounts_batch(
    items: list[dict[str, Any]] | None = None,
    *,
    count: int | None = None,
    name_prefix: str = "",
    backend: str | None = None,
    distro: str | None = None,
    username_prefix: str = "",
    enabled: bool = True,
    provision: bool = True,
) -> dict[str, Any]:
    """Create multiple dynamic accounts sequentially, reporting per-item results."""
    if type(enabled) is not bool:
        raise ValueError("enabled 必须是布尔值。")
    specs: list[dict[str, Any]] = []
    if items is not None:
        if not isinstance(items, list) or not items:
            raise ValueError("批量创建列表不能为空。")
        if len(items) > 20:
            raise ValueError("单次最多批量创建 20 个账号。")
        for idx, item in enumerate(items, 1):
            if not isinstance(item, dict):
                raise ValueError(f"第 {idx} 项必须是对象。")
            item_enabled = item["enabled"] if "enabled" in item else enabled
            if type(item_enabled) is not bool:
                raise ValueError(f"第 {idx} 项的 enabled 必须是布尔值。")
            specs.append({
                "name": validate_display_name(item.get("name")),
                "backend": validate_backend(item.get("backend") or backend or "wsl"),
                "username": item.get("username"),
                "distro": item.get("distro") if item.get("distro") is not None else distro,
                "enabled": item_enabled,
            })
    else:
        if type(count) is not int or not 1 <= count <= 20:
            raise ValueError("批量创建数量 count 必须是 1 到 20 之间的整数。")
        clean_prefix = validate_display_name(name_prefix)
        resolved_backend = validate_backend(backend or "wsl")
        u_prefix = str(username_prefix or "").strip()
        if u_prefix:
            validate_username(f"{u_prefix}1")
        for idx in range(1, count + 1):
            item_name = clean_prefix if count == 1 else f"{clean_prefix} {idx}"
            if len(item_name) > 40:
                raise ValueError("批量生成的账号名称超过 40 个字符，请缩短前缀。")
            item_user = f"{u_prefix}{idx}" if u_prefix else ""
            if item_user:
                validate_username(item_user)
            specs.append({
                "name": item_name,
                "backend": resolved_backend,
                "username": item_user or None,
                "distro": distro,
                "enabled": enabled,
            })

    # Pre-check intra-batch duplicate display names before provisioning anything.
    seen_names: set[str] = set()
    for spec in specs:
        cf = spec["name"].casefold()
        if cf in seen_names:
            raise ValueError(f"批量列表中存在重复名称：{spec['name']}。")
        seen_names.add(cf)

    created: list[dict[str, Any]] = []
    failed: list[dict[str, Any]] = []
    for spec in specs:
        try:
            acc = create_account(
                spec["name"],
                backend=spec["backend"],
                username=spec["username"],
                distro=spec["distro"],
                enabled=spec["enabled"],
                provision=provision,
            )
            created.append(acc)
        except Exception as exc:
            failed.append({"name": spec["name"], "backend": spec["backend"], "error": str(exc)})

    return {
        "ok": len(failed) == 0,
        "created": created,
        "failed": failed,
        "created_count": len(created),
        "failed_count": len(failed),
    }


def update_account(
    slot: str,
    *,
    name: str | None = None,
    enabled: bool | None = None,
    order: int | None = None,
) -> dict[str, Any]:
    """Update mutable properties (`name`, `enabled`, `order`) of a dynamic account."""
    clean_slot = validate_slot(slot)
    if name is None and enabled is None and order is None:
        raise ValueError("请至少提供 name、enabled 或 order 之一进行更新。")
    clean_name = validate_display_name(name) if name is not None else None
    if enabled is not None and type(enabled) is not bool:
        raise ValueError("enabled 必须是布尔值。")
    if order is not None and (type(order) is not int or order < 0):
        raise ValueError("order 必须是非负整数。")

    with registry_lock():
        accounts = _read_accounts_raw()
        if clean_slot not in accounts:
            raise ValueError(f"未找到动态账号实例：{clean_slot}。")
        target = dict(accounts[clean_slot])
        if clean_name is not None:
            for other_slot, other in accounts.items():
                if other_slot != clean_slot and other["name"].casefold() == clean_name.casefold():
                    raise ValueError(f"已有同名账号实例：{clean_name}。")
            target["name"] = clean_name
        if enabled is not None:
            target["enabled"] = enabled
        if order is not None:
            ordered_slots = [s for s in accounts if s != clean_slot]
            insert_idx = min(order, len(ordered_slots))
            ordered_slots.insert(insert_idx, clean_slot)
            for idx, sid in enumerate(ordered_slots):
                accounts[sid]["order"] = idx
            target["order"] = insert_idx
        target["updated_at"] = time.time()
        accounts[clean_slot] = target
        _write_accounts_locked(accounts)
        return dict(accounts[clean_slot])


def reorder_accounts(ordered_slots: list[str]) -> dict[str, dict[str, Any]]:
    """Persist an explicit sort order for dynamic accounts."""
    if not isinstance(ordered_slots, list) or not ordered_slots:
        raise ValueError("ordered_slots 必须是非空槽位数组。")
    cleaned: list[str] = []
    seen: set[str] = set()
    for raw in ordered_slots:
        sid = validate_slot(raw)
        if sid in seen:
            raise ValueError(f"排序列表包含重复槽位：{sid}。")
        seen.add(sid)
        cleaned.append(sid)

    with registry_lock():
        accounts = _read_accounts_raw()
        missing = [sid for sid in cleaned if sid not in accounts]
        if missing:
            raise ValueError(f"排序列表包含不存在的账号槽位：{', '.join(missing)}。")
        remaining = [sid for sid in accounts if sid not in seen]
        now = time.time()
        for idx, sid in enumerate([*cleaned, *remaining]):
            accounts[sid]["order"] = idx
            if sid in seen:
                accounts[sid]["updated_at"] = now
        _write_accounts_locked(accounts)
        return list_accounts()


def _remove_record_locked(slot: str) -> dict[str, Any] | None:
    accounts = _read_accounts_raw()
    removed = accounts.pop(slot, None)
    if removed is not None:
        _write_accounts_locked(accounts)
    return removed


def delete_account(
    slot: str,
    *,
    confirm: bool = False,
    distro: str | None = None,
    remove_backend: bool = True,
) -> dict[str, Any]:
    """Delete a dynamic account after explicit confirmation and backend safety checks."""
    if confirm is not True:
        raise ValueError("删除账号需要显式传入 confirm=true 二次确认。")
    clean_slot = validate_slot(slot)

    with registry_lock():
        accounts = _read_accounts_raw()
        if clean_slot not in accounts:
            return {"slot": clean_slot, "deleted": True}
        account = dict(accounts[clean_slot])
        backend = account["backend"]

        if remove_backend:
            if backend == "wsl":
                wsl_mod = _wsl_module()
                if wsl_mod is None:
                    raise ValueError("WSL 管理模块不可用。")
                # Calls public delete_profile so existing mocks on wsl_agy_profiles.delete_profile work cleanly.
                if distro is not None:
                    res = wsl_mod.delete_profile(clean_slot, distro=distro)
                else:
                    res = wsl_mod.delete_profile(clean_slot)
                _remove_record_locked(clean_slot)
                return {
                    "slot": clean_slot,
                    "name": account["name"],
                    "backend": "wsl",
                    "deleted": True,
                    **(res if isinstance(res, dict) else {}),
                }

        _remove_record_locked(clean_slot)
        return {
            "slot": clean_slot,
            "name": account["name"],
            "backend": backend,
            "deleted": True,
        }
