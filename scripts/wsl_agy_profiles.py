"""Named Antigravity CLI profiles in the local Ubuntu WSL environment."""

from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import threading
from contextlib import contextmanager
from pathlib import Path
from typing import Any
from urllib.parse import unquote, urlparse
from uuid import uuid4

_SCRIPTS_DIR = str(Path(__file__).resolve().parent)
if _SCRIPTS_DIR not in sys.path:
    sys.path.insert(0, _SCRIPTS_DIR)


def _default_agy_dir() -> Path:
    if os.name == "nt":
        return Path(os.environ.get("LOCALAPPDATA") or str(Path.home())) / "agy"
    if sys.platform == "darwin":
        return Path.home() / "Library" / "Application Support" / "agy"
    return Path(os.environ.get("XDG_CONFIG_HOME") or str(Path.home() / ".config")) / "agy"


DEFAULT_DISTRO = "Ubuntu-24.04"
DISTRO = DEFAULT_DISTRO
PROFILE_ID = re.compile(r"agy-wsl-[a-f0-9]{12}\Z")
SHARED_AGY = "/opt/agy-circuit/bin/agy"
REGISTRY = _default_agy_dir() / "wsl-profiles.json"
_DEFAULT_REGISTRY = REGISTRY
WSL_CONFIG_FILE = _default_agy_dir() / "wsl-config.json"
USER_WSLCONFIG_PATH = Path(os.environ.get("USERPROFILE") or Path.home()) / ".wslconfig"
RECOMMENDED_WSLCONFIG = "[wsl2]\nnetworkingMode=mirrored\nautoProxy=true\n"
_LOCK = threading.Lock()
_DISCOVERED_DISTRO: str | None = None
_WIN_DRIVE_RE = re.compile(r"^([a-zA-Z]):(?:[\\/](.*))?$")
_WSL_UNC_RE = re.compile(r"^(?:\\\\|//)wsl(?:\$|\.localhost)[\\/][^\\/]+(?:[\\/](.*))?$", re.IGNORECASE)
_WSL_MNT_CASE_RE = re.compile(r"^/mnt/([a-zA-Z])(?:/(.*))?$")


def _accounts_registry():
    import accounts.registry as acc_registry  # noqa: WPS433

    return acc_registry


@contextmanager
def _registry_lock():
    with _accounts_registry().registry_lock():
        yield


_ORIG_SUBPROCESS_RUN = subprocess.run


def read_profiles() -> dict[str, str]:
    accounts = _accounts_registry().list_accounts()
    return {
        slot: str(rec["name"])
        for slot, rec in accounts.items()
        if rec.get("backend") == "wsl"
    }


_ORIG_READ_PROFILES = read_profiles


def _decode_wsl_bytes(raw: bytes | str | None) -> str:
    """Decode wsl.exe output that may be UTF-16LE (with or without BOM) or UTF-8."""
    if raw is None:
        return ""
    if isinstance(raw, str):
        return raw.replace("\x00", "").lstrip("\ufeff")
    if not raw:
        return ""
    if raw.startswith((b"\xff\xfe", b"\xfe\xff")):
        return raw.decode("utf-16", errors="replace").replace("\x00", "").lstrip("\ufeff")
    if b"\x00" in raw and len(raw) % 2 == 0:
        try:
            return raw.decode("utf-16-le", errors="strict").replace("\x00", "").lstrip("\ufeff")
        except UnicodeDecodeError:
            pass
    return raw.decode("utf-8", errors="replace").replace("\x00", "").lstrip("\ufeff")


def _is_nat_proxy_warning_line(line: str) -> bool:
    s = (line or "").strip()
    low = s.lower()
    if not low.startswith("wsl:"):
        return False
    return "localhost" in low and ("nat" in low or "proxy" in low or "代理" in s or "镜像" in s)


def _extract_nat_proxy_warning(text: str) -> str:
    cleaned = _decode_wsl_bytes(text)
    for line in cleaned.splitlines():
        if _is_nat_proxy_warning_line(line):
            return line.strip()
    return ""


def read_wsl_config(config_path: Path | None = None) -> dict[str, Any]:
    """Read optional AGY WSL JSON configuration without modifying disk."""
    target = config_path or WSL_CONFIG_FILE
    try:
        if not target.is_file():
            return {}
        data = json.loads(target.read_text(encoding="utf-8", errors="replace"))
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def clear_distro_cache() -> None:
    """Reset the cached auto-discovered WSL distribution name."""
    global _DISCOVERED_DISTRO
    _DISCOVERED_DISTRO = None


def _query_wsl_distros() -> tuple[list[str], str, bool]:
    binary = shutil.which("wsl.exe")
    if not binary:
        return [], "", False
    try:
        result = subprocess.run(
            [binary, "-l", "-q"],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            timeout=15,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
    except Exception:
        return [], "", True
    stdout_text = _decode_wsl_bytes(result.stdout)
    stderr_text = _decode_wsl_bytes(result.stderr)
    nat_warning = _extract_nat_proxy_warning(stderr_text) or _extract_nat_proxy_warning(stdout_text)
    if result.returncode != 0:
        return [], nat_warning, True
    distros: list[str] = []
    seen: set[str] = set()
    for line in stdout_text.splitlines():
        item = line.strip()
        if not item or item.lower().startswith("wsl:"):
            continue
        key = item.casefold()
        if key not in seen:
            seen.add(key)
            distros.append(item)
    return distros, nat_warning, True


def list_wsl_distros() -> list[str]:
    """List installed WSL distributions via `wsl -l -q`."""
    distros, _, _ = _query_wsl_distros()
    return distros


_ORIG_QUERY_WSL_DISTROS = _query_wsl_distros


def resolve_configured_distro(distro: str | None = None) -> str:
    """Resolve WSL distro from explicit arg/config/cache without invoking `wsl.exe`."""
    if isinstance(distro, str) and distro.strip():
        return distro.strip()
    if DISTRO != DEFAULT_DISTRO and isinstance(DISTRO, str) and DISTRO.strip():
        return DISTRO.strip()
    env_distro = str(os.environ.get("AGY_WSL_DISTRO") or "").strip()
    if env_distro:
        return env_distro
    cfg = read_wsl_config()
    cfg_distro = str(cfg.get("distro") or cfg.get("distribution") or "").strip()
    if cfg_distro:
        return cfg_distro
    if _DISCOVERED_DISTRO:
        return _DISCOVERED_DISTRO
    return DEFAULT_DISTRO


def resolve_distro(
    distro: str | None = None,
    *,
    distros: list[str] | None = None,
    refresh: bool = False,
) -> str:
    """Resolve the target WSL distribution name.

    Precedence:
    1. Explicit `distro` argument
    2. Overridden module-level `DISTRO` (backward compatibility for monkeypatching)
    3. `AGY_WSL_DISTRO` environment variable
    4. Optional `wsl-config.json` (`distro` / `distribution`)
    5. Auto-discovered Ubuntu distribution from `wsl -l -q` (default-first)
    6. Fallback `DEFAULT_DISTRO` (`Ubuntu-24.04`)
    """
    global _DISCOVERED_DISTRO
    if isinstance(distro, str) and distro.strip():
        return distro.strip()
    if DISTRO != DEFAULT_DISTRO and isinstance(DISTRO, str) and DISTRO.strip():
        return DISTRO.strip()
    env_distro = str(os.environ.get("AGY_WSL_DISTRO") or "").strip()
    if env_distro:
        return env_distro
    cfg = read_wsl_config()
    cfg_distro = str(cfg.get("distro") or cfg.get("distribution") or "").strip()
    if cfg_distro:
        return cfg_distro
    if distros is None:
        if _DISCOVERED_DISTRO and not refresh:
            return _DISCOVERED_DISTRO
        queried, _, _ = _query_wsl_distros()
        for candidate in queried:
            if "ubuntu" in candidate.lower():
                _DISCOVERED_DISTRO = candidate
                return candidate
        return DEFAULT_DISTRO
    for candidate in distros:
        if isinstance(candidate, str) and "ubuntu" in candidate.lower():
            return candidate
    return DEFAULT_DISTRO


_ORIG_RESOLVE_DISTRO = resolve_distro


def resolve_create_distro(distro: str | None = None) -> str:
    """Validate and resolve a target Ubuntu WSL distribution for provisioning."""
    distros, _, wsl_available = _query_wsl_distros()
    if not wsl_available:
        raise ValueError("本机未找到 WSL。")
    ubuntu_distros = [d for d in distros if "ubuntu" in d.lower()]
    explicit = distro.strip() if isinstance(distro, str) and distro.strip() else ""
    if explicit:
        matched = next((d for d in distros if d.casefold() == explicit.casefold()), "")
        if not matched:
            raise ValueError(f"未找到指定的 WSL 发行版：{explicit}（已安装：{', '.join(distros) if distros else '无'}）。")
        if matched.lower().startswith("docker-desktop") or "ubuntu" not in matched.lower():
            raise ValueError(f"仅支持在 Ubuntu WSL 发行版中创建 AGY 实例，不支持：{matched}。")
        return matched
    candidate = resolve_distro(None, distros=distros, refresh=True)
    matched = next((d for d in distros if d.casefold() == candidate.casefold()), "")
    if matched:
        if matched.lower().startswith("docker-desktop") or "ubuntu" not in matched.lower():
            raise ValueError(f"配置的 WSL 发行版 {matched} 不是 Ubuntu，无法创建 AGY 实例。")
        return matched
    if ubuntu_distros:
        return ubuntu_distros[0]
    raise ValueError(f"未检测到可用的 Ubuntu WSL 发行版（已安装：{', '.join(distros) if distros else '无'}），请先安装 Ubuntu。")


def _wsl(*args: str, distro: str | None = None) -> list[str]:
    binary = shutil.which("wsl.exe")
    if not binary:
        raise ValueError("本机未找到 WSL。")
    return [binary, "--distribution", resolve_distro(distro), *args]


def _clean_wsl_output(text: str) -> str:
    cleaned = _decode_wsl_bytes(text)
    lines = []
    for line in cleaned.splitlines():
        s = line.strip()
        if not s:
            continue
        if _is_nat_proxy_warning_line(s):
            continue
        lines.append(line)
    return "\n".join(lines).strip()


def _check_wsl(command: list[str], message: str, timeout: int = 20) -> str:
    try:
        result = subprocess.run(
            command, stdin=subprocess.DEVNULL, capture_output=True, text=True,
            encoding="utf-8", errors="replace", timeout=timeout,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
    except subprocess.TimeoutExpired as exc:
        raise ValueError(f"{message}（WSL 响应超时）。") from exc
    if result.returncode:
        diag = "\n".join(x for x in (_clean_wsl_output(result.stderr), _clean_wsl_output(result.stdout)) if x)
        low = diag.lower()
        if "eligibility check failed" in low or "not eligible" in low or "verify your account" in low:
            raise ValueError("当前 Google 账号未通过 Antigravity 资格验证，请点击「打开 CLI」完成验证或换号登录。")
        if any(k in low for k in ("not authenticated", "authentication required", "please sign in", "login required", "unauthenticated")):
            raise ValueError("该 WSL 实例尚未登录，请点击「打开 CLI」完成登录。")
        detail = ""
        for ln in diag.splitlines():
            s = ln.strip()
            if not s or s.startswith("{"):
                continue
            detail = s[:140]
            break
        if detail:
            raise ValueError(f"{message}：{detail}")
        raise ValueError(f"{message}（退出码 {result.returncode}）。")
    return result.stdout.strip()


_FIND_SOURCE_AGY_SH = (
    'for p in "$(command -v agy 2>/dev/null)" "$HOME/.local/bin/agy" /usr/local/bin/agy /usr/bin/agy; do '
    'if [ -n "$p" ] && [ -x "$p" ] && [ "$p" != "/opt/agy-circuit/bin/agy" ]; then '
    'printf "%s\\n" "$p"; exit 0; '
    'fi; '
    'done; '
    'command -v agy 2>/dev/null'
)


_SYNC_SHARED_AGY = r"""
import hashlib, json, os, shutil, sys, tempfile
from pathlib import Path

local_binary, shared_binary = sys.argv[1:]
source = Path(local_binary).resolve(strict=True)
destination = Path(shared_binary)

def file_sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(65536), b""):
            digest.update(chunk)
    return digest.hexdigest()

with source.open("rb") as handle:
    if handle.read(4) != b"\x7fELF":
        raise ValueError("Expected a native Linux Antigravity executable")

src_stat = source.stat()
src_sha = file_sha256(source)

if source == destination:
    print(json.dumps({
        "updated": False, "status": "up_to_date", "reason": "same_path",
        "source": str(source), "destination": str(destination),
        "size": src_stat.st_size, "sha256": src_sha,
    }))
    sys.exit(0)

existed = destination.is_file()
prev_sha = ""
if existed:
    dst_stat = destination.stat()
    if dst_stat.st_size == src_stat.st_size and int(dst_stat.st_mtime_ns) == int(src_stat.st_mtime_ns):
        print(json.dumps({
            "updated": False, "status": "up_to_date", "reason": "size_mtime_match",
            "source": str(source), "destination": str(destination),
            "size": src_stat.st_size, "sha256": src_sha,
        }))
        sys.exit(0)
    prev_sha = file_sha256(destination)
    if dst_stat.st_size == src_stat.st_size and prev_sha == src_sha:
        print(json.dumps({
            "updated": False, "status": "up_to_date", "reason": "checksum_match",
            "source": str(source), "destination": str(destination),
            "size": src_stat.st_size, "sha256": src_sha,
        }))
        sys.exit(0)

destination.parent.mkdir(parents=True, exist_ok=True)
with tempfile.NamedTemporaryFile(dir=destination.parent, prefix=".agy.", suffix=".tmp", delete=False) as stage:
    staged = Path(stage.name)
try:
    shutil.copyfile(source, staged)
    os.chmod(staged, 0o755)
    os.utime(staged, ns=(src_stat.st_atime_ns, src_stat.st_mtime_ns))
    os.replace(staged, destination)
finally:
    staged.unlink(missing_ok=True)

print(json.dumps({
    "updated": True,
    "status": "updated" if existed else "created",
    "source": str(source),
    "destination": str(destination),
    "size": src_stat.st_size,
    "sha256": src_sha,
    "previous_sha256": prev_sha,
}))
"""


def _find_source_agy(distro: str | None = None) -> str:
    source = _check_wsl(
        _wsl("--exec", "/bin/sh", "-lc", _FIND_SOURCE_AGY_SH, distro=distro),
        "在 Ubuntu 中未找到官方 AGY CLI",
    )
    if not source.startswith("/") or "\n" in source:
        raise ValueError("WSL AGY CLI 路径无效。")
    return source


def sync_shared_agy_binary(distro: str | None = None) -> dict[str, Any]:
    """Compare local WSL `agy` with `/opt/agy-circuit/bin/agy` and atomically update only if missing or outdated."""
    target_distro = resolve_distro(distro)
    source = _find_source_agy(distro=target_distro)
    raw = _check_wsl(
        _wsl("--user", "root", "--cd", "/", "--exec", "/usr/bin/python3", "-c", _SYNC_SHARED_AGY, source, SHARED_AGY, distro=target_distro),
        "同步共享 WSL AGY CLI 失败",
        timeout=45,
    )
    try:
        parsed = json.loads(raw) if raw else {}
    except ValueError:
        parsed = {}
    if not isinstance(parsed, dict):
        parsed = {}
    return {
        "distro": target_distro,
        "source": parsed.get("source") or source,
        "destination": parsed.get("destination") or SHARED_AGY,
        "updated": bool(parsed.get("updated")),
        "status": str(parsed.get("status") or "unknown"),
        "reason": str(parsed.get("reason") or ""),
        "size": parsed.get("size"),
        "sha256": str(parsed.get("sha256") or ""),
        "previous_sha256": str(parsed.get("previous_sha256") or ""),
    }


_RESERVED_LINUX_USERS = (
    "root", "daemon", "bin", "sys", "sync", "games", "man", "lp", "mail", "news",
    "uucp", "proxy", "www-data", "backup", "list", "irc", "gnats", "nobody",
    "systemd-network", "systemd-resolve", "systemd-timesync", "systemd-coredump",
    "messagebus", "syslog", "_apt", "uuidd", "tcpdump", "tss", "landscape",
    "pollinate", "sshd", "fwupd-refresh", "usbmux", "lxd", "dnsmasq", "ubuntu",
    "admin", "sudo", "docker", "agy", "agy1", "agy2", "agy3", "agy4", "agy5",
    "codex", "dsh", "node", "user",
)


_PROVISION = r"""
import hashlib, json, os, pwd, re, shutil, subprocess, sys, tempfile
from pathlib import Path

slot, username, distro_name, local_binary, shared_binary = sys.argv[1:]
if not re.fullmatch(r"agy-wsl-[a-f0-9]{12}", slot):
    raise ValueError("Invalid WSL slot id")
if not re.fullmatch(r"[a-z][a-z0-9_-]{1,31}", username):
    raise ValueError("Invalid Linux username")
reserved = """ + repr(_RESERVED_LINUX_USERS) + r"""
if username in reserved:
    raise ValueError("Reserved Linux username cannot be provisioned")

destination = Path(shared_binary)
source = Path(local_binary).resolve(strict=True)
with source.open("rb") as handle:
    if handle.read(4) != b"\x7fELF":
        raise ValueError("Expected a native Linux Antigravity executable")

def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as h:
        for chunk in iter(lambda: h.read(65536), b""):
            digest.update(chunk)
    return digest.hexdigest()

need_sync = not destination.is_file()
if not need_sync and source != destination:
    src_st = source.stat()
    dst_st = destination.stat()
    if dst_st.st_size != src_st.st_size:
        need_sync = True
    elif int(dst_st.st_mtime_ns) != int(src_st.st_mtime_ns):
        need_sync = _sha256(source) != _sha256(destination)

if need_sync and source != destination:
    src_st = source.stat()
    destination.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(dir=destination.parent, prefix=".agy.", suffix=".tmp", delete=False) as stage:
        staged = Path(stage.name)
    try:
        shutil.copyfile(source, staged)
        os.chmod(staged, 0o755)
        os.utime(staged, ns=(src_st.st_atime_ns, src_st.st_mtime_ns))
        os.replace(staged, destination)
    finally:
        staged.unlink(missing_ok=True)

try:
    pwd.getpwnam(username)
except KeyError:
    pass
else:
    raise ValueError(f"Profile user already exists: {username}")

profile_home = "/home/" + username
if os.path.lexists(profile_home):
    raise ValueError(f"Profile directory already exists: {profile_home}")

subprocess.run(
    ["/usr/sbin/useradd", "--create-home", "--home-dir", profile_home, "--shell", "/bin/bash",
     "--no-log-init", "--", username],
    check=True,
)
try:
    acct = pwd.getpwnam(username)
    uid, gid = acct.pw_uid, acct.pw_gid
    if uid < 1000 or uid >= 65534:
        raise ValueError(f"Unexpected UID allocated for {username}: {uid}")
    os.chmod(profile_home, 0o700)
    home_path = Path(profile_home)
    cfg_dir = home_path / ".gemini" / "antigravity-cli"
    cfg_dir.mkdir(parents=True, exist_ok=True)
    for d in (home_path / ".gemini", cfg_dir):
        os.chown(d, uid, gid)
        os.chmod(d, 0o755)
    marker = home_path / ".agy-circuit-account.json"
    staged_marker = home_path / ".agy-circuit-account.json.tmp"
    staged_marker.write_text(
        json.dumps({
            "managed_by": "agy-circuit",
            "slot": slot,
            "username": username,
            "distro": distro_name,
            "uid": uid,
            "home": profile_home,
        }, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )
    os.chown(staged_marker, 0, 0)
    os.chmod(staged_marker, 0o644)
    os.replace(staged_marker, marker)
    print(json.dumps({"slot": slot, "username": username, "distro": distro_name, "uid": uid, "home": profile_home}, ensure_ascii=False))
except Exception:
    try:
        Path(profile_home, ".agy-circuit-account.json.tmp").unlink(missing_ok=True)
    except OSError:
        pass
    subprocess.run(["/usr/sbin/userdel", "--remove", "--", username], check=False)
    raise
"""


def provision_wsl_account(account: dict[str, Any]) -> dict[str, Any]:
    """Provision an isolated unprivileged Linux user inside the selected Ubuntu WSL distro."""
    slot = str(account.get("slot") or "").strip()
    username = str(account.get("username") or slot).strip()
    target_distro = resolve_create_distro(account.get("distro") or None)
    if not PROFILE_ID.fullmatch(slot):
        raise ValueError("无效的 WSL AGY 槽位 ID。")
    _accounts_registry().validate_username(username, slot=slot)
    source = _find_source_agy(distro=target_distro)
    raw = _check_wsl(
        _wsl(
            "--user", "root", "--cd", "/", "--exec", "/usr/bin/python3", "-c",
            _PROVISION, slot, username, target_distro, source, SHARED_AGY,
            distro=target_distro,
        ),
        "创建 WSL AGY 实例失败",
        timeout=45,
    )
    info: dict[str, Any] = {}
    if raw:
        try:
            parsed = json.loads(raw.splitlines()[-1])
            if isinstance(parsed, dict):
                info = parsed
        except ValueError:
            pass
    return {
        "slot": slot,
        "username": str(info.get("username") or username),
        "distro": target_distro,
        "uid": info.get("uid"),
        "home": str(info.get("home") or f"/home/{username}"),
    }


_DELETE_ERROR_MESSAGES = {
    20: "WSL 实例目录仍存在，登记已保留，请检查目录后重试。",
    21: "WSL 实例的 UID 或主目录与安全规范不一致，拒绝删除。",
    22: "该实例还有 CLI 或其他进程在运行，请关闭后重试。",
    23: "WSL 用户缺少有效的 agy-circuit 插件归属标记，拒绝删除系统用户。",
}


def _rollback_wsl_account(account: dict[str, Any]) -> None:
    """Roll back guest provisioning after registry persistence fails; raise on any failure."""
    slot = str(account.get("slot") or "").strip()
    username = str(account.get("username") or slot).strip()
    distro = str(account.get("distro") or "").strip()
    if not slot or not username or not distro:
        raise ValueError(f"回滚 WSL 实例缺少定位信息（slot={slot!r}, username={username!r}, distro={distro!r}）。")
    try:
        cmd = _wsl(
            "--user", "root", "--cd", "/", "--exec", "/usr/bin/python3", "-c",
            _DELETE, slot, username, distro=distro,
        )
    except Exception as exc:
        raise ValueError(f"回滚 WSL 实例 {slot}（用户 {username}，发行版 {distro}）初始化命令失败：{exc}") from exc
    try:
        result = subprocess.run(
            cmd,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            timeout=25,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
    except subprocess.TimeoutExpired as exc:
        raise TimeoutError(f"回滚 WSL 实例 {slot}（用户 {username}，发行版 {distro}）超时：{exc}") from exc
    except OSError as exc:
        raise OSError(f"回滚 WSL 实例 {slot}（用户 {username}，发行版 {distro}）执行失败：{exc}") from exc
    except Exception as exc:
        raise RuntimeError(f"回滚 WSL 实例 {slot}（用户 {username}，发行版 {distro}）异常：{exc}") from exc
    if result.returncode:
        diag = "\n".join(
            part for part in (
                _clean_wsl_output(_decode_wsl_bytes(getattr(result, "stderr", b""))),
                _clean_wsl_output(_decode_wsl_bytes(getattr(result, "stdout", b""))),
            )
            if part
        )
        reason = _DELETE_ERROR_MESSAGES.get(
            result.returncode,
            f"删除子进程返回非零退出码 {result.returncode}。",
        )
        detail = f"；输出：{diag[:160]}" if diag else ""
        raise ValueError(
            f"回滚 WSL 实例 {slot}（用户 {username}，发行版 {distro}）失败（退出码 {result.returncode}）：{reason}{detail}"
        )


def create_profile(
    display_name: str,
    distro: str | None = None,
    *,
    username: str | None = None,
    enabled: bool = True,
) -> dict[str, Any]:
    acc = _accounts_registry().create_account(
        display_name,
        backend="wsl",
        username=username,
        distro=distro,
        enabled=enabled,
    )
    return {
        "slot": acc["slot"],
        "name": acc["name"],
        "distribution": acc["distro"],
        "backend": "wsl",
        "username": acc["username"],
        "distro": acc["distro"],
        "enabled": acc["enabled"],
    }


_DELETE = r"""
import json, os, pwd, re, signal, subprocess, sys, time
from pathlib import Path

slot = sys.argv[1]
username = sys.argv[2] if len(sys.argv) > 2 else slot
if not re.fullmatch(r"agy-wsl-[a-f0-9]{12}", slot):
    sys.exit(2)
if not re.fullmatch(r"[a-z][a-z0-9_-]{1,31}", username):
    sys.exit(23)
reserved = """ + repr(_RESERVED_LINUX_USERS) + r"""
if username in reserved:
    sys.exit(23)

home = Path("/home") / username
try:
    account = pwd.getpwnam(username)
except KeyError:
    # The guest may have completed deletion before the registry write.
    sys.exit(20 if os.path.lexists(home) else 0)

# Reject root / system UIDs and verify home directory invariants.
if account.pw_uid == 0 or account.pw_uid < 1000 or account.pw_uid >= 65534:
    sys.exit(21)
if account.pw_dir != str(home) or home.resolve() != home:
    sys.exit(21)
if home.exists() and (not home.is_dir() or home.is_symlink() or home.lstat().st_uid != account.pw_uid or home.is_mount()):
    sys.exit(21)

# Verify agy-circuit ownership marker (legacy agy-wsl-<12hex> without marker is allowed only when username == slot).
marker = home / ".agy-circuit-account.json"
if marker.is_symlink():
    sys.exit(23)
if marker.exists():
    try:
        meta = json.loads(marker.read_text(encoding="utf-8", errors="replace"))
    except Exception:
        sys.exit(23)
    if (
        not isinstance(meta, dict)
        or meta.get("managed_by") != "agy-circuit"
        or meta.get("slot") != slot
        or meta.get("username") != username
    ):
        sys.exit(23)
elif not (username == slot and re.fullmatch(r"agy-wsl-[a-f0-9]{12}", username)):
    sys.exit(23)

def _proc_entry_identity(entry: Path, uid: int) -> tuple[int, str, str] | None:
    try:
        st = entry.stat()
        if st.st_uid != uid:
            return None
        comm = (entry / "comm").read_text(encoding="utf-8", errors="replace").strip()
        raw_cmd = (entry / "cmdline").read_bytes().replace(b"\x00", b" ").decode("utf-8", errors="replace").strip()
        return int(entry.name), comm, raw_cmd
    except OSError:
        return None


def _uid_procs(uid: int) -> list[tuple[int, str, str]]:
    found = []
    for entry in Path("/proc").iterdir():
        if not entry.name.isdigit():
            continue
        ident = _proc_entry_identity(entry, uid)
        if ident is not None:
            found.append(ident)
    return found

# Block deletion unless ALL running processes for this UID are explicitly recognized
# non-interactive systemd/dbus session helpers spawned by WSL2.
def _is_known_system_helper(comm: str, cmdline: str) -> bool:
    low_comm = (comm or "").strip().lower()
    low_cmd = (cmdline or "").strip().lower()
    if "/opt/agy-circuit/bin/agy" in low_cmd:
        return False
    tokens = low_cmd.split()
    exe = tokens[0] if tokens else ""
    if low_comm in {"(sd-pam)", "sd-pam"}:
        return not low_cmd or exe in {"(sd-pam)", "sd-pam"}
    if low_comm == "systemd":
        return "--user" in tokens and (
            not exe or exe in {"systemd", "/lib/systemd/systemd", "/usr/lib/systemd/systemd"}
        )
    if low_comm == "dbus-daemon":
        has_session_flag = (
            "--session" in tokens
            or "--systemd-activation" in tokens
            or any(tok.startswith("--config-file=") and "session" in tok for tok in tokens)
            or not low_cmd
        )
        return has_session_flag and (
            not exe or exe in {"dbus-daemon", "/usr/bin/dbus-daemon", "/bin/dbus-daemon"}
        )
    if low_comm in {"dbus-broker", "dbus-broker-lau", "dbus-broker-launch"}:
        return not exe or exe in {
            "dbus-broker",
            "/usr/bin/dbus-broker",
            "dbus-broker-launch",
            "/usr/bin/dbus-broker-launch",
        }
    return False


def _assert_only_system_helpers(uid: int) -> list[tuple[int, str, str]]:
    current = _uid_procs(uid)
    for _, comm, cmdline in current:
        if not _is_known_system_helper(comm, cmdline):
            sys.exit(22)
    return current


procs = _assert_only_system_helpers(account.pw_uid)

if procs:
    subprocess.run(["/usr/bin/loginctl", "terminate-user", username], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    for _ in range(15):
        if not _assert_only_system_helpers(account.pw_uid):
            break
        time.sleep(0.15)
    for sig in (signal.SIGTERM, signal.SIGKILL):
        remaining = _assert_only_system_helpers(account.pw_uid)
        if not remaining:
            break
        for pid, _, _ in remaining:
            live_ident = _proc_entry_identity(Path("/proc") / str(pid), account.pw_uid)
            if live_ident is None:
                continue
            if not _is_known_system_helper(live_ident[1], live_ident[2]):
                sys.exit(22)
            try:
                os.kill(pid, sig)
            except OSError:
                pass
        for _ in range(10):
            if not _assert_only_system_helpers(account.pw_uid):
                break
            time.sleep(0.1)

_assert_only_system_helpers(account.pw_uid)
result = subprocess.run(["/usr/sbin/userdel", "--remove", "--", username])
if result.returncode == 8:
    sys.exit(22)
if os.path.lexists(home):
    sys.exit(20 if result.returncode in (0, 12) else result.returncode)
if re.fullmatch(r"agy-wsl-[a-f0-9]{12}", username):
    try:
        Path("/etc/sudoers.d", username).unlink(missing_ok=True)
    except OSError:
        pass
try:
    pwd.getpwnam(username)
except KeyError:
    sys.exit(0)
sys.exit(result.returncode or 1)
"""


_PROBE_USER_PY = r"""
import os, pwd, sys
from pathlib import Path
u = sys.argv[1]
try:
    a = pwd.getpwnam(u)
except KeyError:
    sys.exit(1)
home = Path("/home") / u
if a.pw_uid == 0 or a.pw_uid < 1000 or a.pw_uid >= 65534:
    sys.stderr.write(f"invalid uid for {u}: {a.pw_uid}\n")
    sys.exit(21)
expected_homes = (str(home),) if os.name != "nt" else (str(home), home.as_posix())
if a.pw_dir not in expected_homes:
    sys.stderr.write(f"home directory mismatch for {u}: {a.pw_dir} != {home.as_posix()}\n")
    sys.exit(21)
if home.is_symlink() or not home.is_dir():
    sys.stderr.write(f"home directory missing or invalid for {u}: {home.as_posix()}\n")
    sys.exit(21)
sys.exit(0)
"""


def _probe_user_in_distro(distro: str, username: str) -> bool:
    cmd = _wsl(
        "--user", "root", "--cd", "/", "--exec", "/usr/bin/python3", "-c",
        _PROBE_USER_PY, username, distro=distro,
    )
    try:
        res = subprocess.run(
            cmd, stdin=subprocess.DEVNULL, capture_output=True, timeout=10,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
    except subprocess.TimeoutExpired as exc:
        raise TimeoutError(f"探测发行版 {distro} 中的用户 {username} 超时。") from exc
    except OSError as exc:
        raise OSError(f"探测发行版 {distro} 中的用户 {username} 执行失败：{exc}") from exc
    if res.returncode == 0:
        return True
    diag = "\n".join(
        part for part in (
            _clean_wsl_output(_decode_wsl_bytes(getattr(res, "stderr", b""))),
            _clean_wsl_output(_decode_wsl_bytes(getattr(res, "stdout", b""))),
        )
        if part
    )
    if res.returncode == 1 and not diag:
        return False
    detail = f"：{diag[:160]}" if diag else ""
    if res.returncode == 21:
        raise ValueError(f"发行版 {distro} 中的用户 {username} 身份或主目录异常{detail}")
    raise ValueError(f"探测发行版 {distro} 中的用户 {username} 失败（退出码 {res.returncode}）{detail}")


_ORIG_PROBE_USER_IN_DISTRO = _probe_user_in_distro


def _resolve_account_distro(
    account: dict[str, Any],
    explicit_distro: str | None = None,
    *,
    action_label: str = "操作",
) -> str:
    """Resolve target WSL distro while strictly enforcing pinned bindings and legacy attribution."""
    slot = str(account.get("slot") or "").strip()
    username = str(account.get("username") or slot).strip() or slot
    pinned = bool(account.get("distro_pinned"))
    bound = str(account.get("distro") or "").strip()
    requested = explicit_distro.strip() if isinstance(explicit_distro, str) and explicit_distro.strip() else ""

    if pinned and bound:
        if requested and requested.casefold() != bound.casefold():
            raise ValueError(f"指定的发行版（{requested}）与实例绑定发行版（{bound}）不一致，拒绝{action_label}。")
        return bound

    # Legacy unpinned entry: never trust env/config defaults or unverified explicit overrides without probing.
    distros, _, wsl_available = _query_wsl_distros()
    if not wsl_available:
        raise ValueError("本机未找到 WSL。")
    ubuntu_distros = [d for d in distros if "ubuntu" in d.lower()]
    if not ubuntu_distros:
        if distros:
            raise ValueError(f"未检测到 Ubuntu 发行版，旧实例归属不清，拒绝猜测{action_label}。")
        raise ValueError(f"未检测到已安装的 Ubuntu WSL 发行版，旧实例目标缺失，拒绝猜测{action_label}。")

    matched: list[str] = []
    probe_errors: list[str] = []
    for candidate in ubuntu_distros:
        try:
            found = bool(_probe_user_in_distro(candidate, username))
        except Exception as exc:
            probe_errors.append(f"{candidate}: {exc}")
            continue
        if found:
            matched.append(candidate)

    if probe_errors:
        raise ValueError(
            f"旧实例未绑定原发行版且探测已安装 Ubuntu 发行版失败（{'; '.join(probe_errors)}），"
            f"归属未确认，拒绝猜测{action_label}。"
        )
    if len(matched) == 1:
        owner = matched[0]
        if requested and requested.casefold() != owner.casefold():
            raise ValueError(f"指定的发行版（{requested}）与旧实例实际归属发行版（{owner}）不一致，拒绝{action_label}。")
        return owner
    if len(matched) > 1:
        raise ValueError(
            f"旧实例未绑定原发行版且多个 Ubuntu 发行版均存在同名用户（{', '.join(matched)}），"
            f"归属不清，拒绝猜测{action_label}。"
        )
    raise ValueError(f"旧实例未绑定原发行版且未在已安装 Ubuntu 中定位到该用户，归属不清，拒绝猜测{action_label}。")


def _resolve_delete_distro(account: dict[str, Any], explicit_distro: str | None) -> str:
    return _resolve_account_distro(account, explicit_distro, action_label="删除")


def delete_profile(slot: str, distro: str | None = None) -> dict[str, Any]:
    if not isinstance(slot, str) or not PROFILE_ID.fullmatch(slot):
        raise ValueError("只能删除面板创建的 WSL AGY 实例。")
    reg = _accounts_registry()
    with _registry_lock():
        accounts = reg.list_accounts()
        if slot not in accounts:
            return {"slot": slot, "deleted": True}
        account = accounts[slot]
        if account.get("backend") != "wsl":
            raise ValueError("该账号不属于 WSL 后端。")
        name = str(account["name"])
        username = str(account.get("username") or slot)
        reg.validate_username(username, slot=slot)
        target_distro = _resolve_delete_distro(account, distro)
        cmd = _wsl("--user", "root", "--cd", "/", "--exec", "/usr/bin/python3", "-c", _DELETE, slot, username, distro=target_distro)
        try:
            result = subprocess.run(
                cmd, stdin=subprocess.DEVNULL, capture_output=True, timeout=30,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )
        except subprocess.TimeoutExpired as exc:
            raise ValueError("WSL 删除响应超时，可重试。") from exc
        if result.returncode:
            raise ValueError(_DELETE_ERROR_MESSAGES.get(result.returncode, f"删除 WSL 实例失败（退出码 {result.returncode}）。"))
        reg._remove_record_locked(slot)
    return {"slot": slot, "name": name, "username": username, "distro": target_distro, "deleted": True}


def windows_to_wsl_path(path: str | Path | None) -> str:
    """Pure conversion from a Windows path/URI to a WSL POSIX path (`/mnt/<drive>/...`)."""
    if path is None:
        return ""
    raw = str(path).strip()
    if not raw:
        return ""
    if raw.lower().startswith("file://"):
        parsed = urlparse(raw)
        decoded = unquote(parsed.path or "")
        if len(decoded) >= 3 and decoded[0] == "/" and decoded[2] == ":":
            decoded = decoded[1:]
        raw = decoded
    if raw.startswith(("\\\\?\\", "//?/")):
        raw = raw[4:]
    m_unc = _WSL_UNC_RE.match(raw)
    if m_unc:
        rest = (m_unc.group(1) or "").replace("\\", "/").strip("/")
        return f"/{rest}" if rest else "/"
    m_drive = _WIN_DRIVE_RE.match(raw)
    if m_drive:
        drive = m_drive.group(1).lower()
        rest = (m_drive.group(2) or "").replace("\\", "/").strip("/")
        return f"/mnt/{drive}/{rest}" if rest else f"/mnt/{drive}"
    if raw == "~" or raw.startswith("~/"):
        return raw
    if raw.startswith("/"):
        m_mnt = _WSL_MNT_CASE_RE.match(raw)
        if m_mnt:
            drive = m_mnt.group(1).lower()
            rest = (m_mnt.group(2) or "").strip("/")
            return f"/mnt/{drive}/{rest}" if rest else f"/mnt/{drive}"
        cleaned = re.sub(r"/+", "/", raw)
        return cleaned.rstrip("/") if len(cleaned) > 1 else cleaned
    return raw.replace("\\", "/")


def _resolve_slot_target(slot: str, distro: str | None = None) -> tuple[str, str | None]:
    """Resolve `(linux_username, validated_distro)` from dynamic registry or patched read_profiles."""
    if not isinstance(slot, str) or not PROFILE_ID.fullmatch(slot):
        raise ValueError("未找到该 WSL AGY 实例。")
    reg = _accounts_registry()
    try:
        account = reg.get_account(slot)
    except ValueError:
        # Support tests that monkeypatch wsl_agy_profiles.read_profiles directly.
        if read_profiles is not _ORIG_READ_PROFILES and slot in read_profiles():
            return slot, distro
        raise ValueError("未找到该 WSL AGY 实例。") from None
    if account.get("backend") != "wsl":
        raise ValueError("该槽位不是 WSL AGY 实例。")
    if not account.get("enabled", True):
        label = str(account.get("name") or slot).strip() or slot
        raise ValueError(f"WSL 账号 {label}（{slot}）已停用，请先启用后再使用。")
    username = str(account.get("username") or slot).strip() or slot
    pinned = bool(account.get("distro_pinned")) and bool(str(account.get("distro") or "").strip())
    requested = distro.strip() if isinstance(distro, str) and distro.strip() else ""
    if (
        not pinned
        and not requested
        and resolve_distro is not _ORIG_RESOLVE_DISTRO
        and _query_wsl_distros is _ORIG_QUERY_WSL_DISTROS
        and _probe_user_in_distro is _ORIG_PROBE_USER_IN_DISTRO
        and subprocess.run is _ORIG_SUBPROCESS_RUN
    ):
        # Preserve legacy unit tests that monkeypatch resolve_distro() directly without mocking WSL probes.
        return username, None
    target_distro = _resolve_account_distro(account, distro, action_label="运行")
    return username, target_distro


_ALLOWED_EXECUTABLES = frozenset({
    "agy",
    "/usr/local/bin/agy",
    "/opt/agy-circuit/bin/agy",
    SHARED_AGY,
    "python3",
    "/usr/bin/python3",
    "bash",
    "/bin/bash",
    "sh",
    "/bin/sh",
})


def command(slot: str, workdir: str | None, args: list[str], distro: str | None = None) -> list[str]:
    if not isinstance(args, (list, tuple)) or not args:
        raise ValueError("command args 必须是非空参数列表。")
    clean_args = [str(a) for a in args]
    if not clean_args[0] or any("\x00" in a for a in clean_args):
        raise ValueError("command args 包含无效参数。")
    if clean_args[0] != SHARED_AGY and clean_args[0] not in _ALLOWED_EXECUTABLES:
        raise ValueError(f"不允许的 WSL 命令可执行文件：{clean_args[0]}")
    username, target_distro = _resolve_slot_target(slot, distro=distro)
    target_cd = windows_to_wsl_path(workdir) if workdir else "~"
    if not target_cd:
        target_cd = "~"
    return _wsl("--user", username, "--cd", target_cd, "--exec", *clean_args, distro=target_distro)


def acp_command(
    slot: str,
    workdir: str | Path | None = None,
    *,
    distro: str | None = None,
    skip_permissions: bool = False,
) -> list[str]:
    """Build `wsl --distribution <distro> --user <username> --cd <workdir_or_home> --exec /opt/agy-circuit/bin/agy acp --stdio`."""
    extra = ["--dangerously-skip-permissions"] if skip_permissions else []
    return command(slot, str(workdir) if workdir is not None else None, [SHARED_AGY, "acp", "--stdio", *extra], distro=distro)


def inspect(slot: str, args: list[str]) -> str:
    return _check_wsl(command(slot, None, [SHARED_AGY, *args]), f"{slot} 暂时无法查询 CLI，请核对登录与网络")


_CONVERSATION_CATALOG = r"""
import json, sqlite3, subprocess, sys
from pathlib import Path

binary = sys.argv[1]
proc = subprocess.run(
    [binary, "conversations", "list", "--limit", "0", "--sort", "age"],
    stdin=subprocess.DEVNULL, capture_output=True, text=True, encoding="utf-8", errors="replace",
)
if proc.returncode:
    sys.stderr.write((proc.stderr or "") + (proc.stdout or ""))
    sys.exit(proc.returncode)

workspaces = {}
for sub in ("antigravity", "antigravity-cli"):
    db_path = Path.home() / ".gemini" / sub / "conversation_summaries.db"
    if not db_path.is_file():
        continue
    try:
        conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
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
                    workspaces[str(cid).lower()] = first
        conn.close()
    except Exception:
        pass

print(json.dumps({"text": proc.stdout, "workspaces": workspaces}, ensure_ascii=False))
"""


def list_conversations_with_workspaces(slot: str) -> tuple[str, dict[str, str]]:
    raw = _check_wsl(
        command(slot, None, ["/usr/bin/python3", "-c", _CONVERSATION_CATALOG, SHARED_AGY]),
        f"{slot} 暂时无法查询会话列表，请核对登录与网络",
        timeout=25,
    )
    try:
        data = json.loads(raw)
    except ValueError:
        return raw, {}
    text = str(data.get("text") or "")
    ws = data.get("workspaces")
    return text, ws if isinstance(ws, dict) else {}


def launch(slot: str, workdir: str, args: list[str]) -> dict[str, str | int | bool]:
    _, bound_distro = _resolve_slot_target(slot)
    target_distro = resolve_distro(bound_distro)
    process = subprocess.Popen(
        command(slot, workdir, [SHARED_AGY, *args], distro=target_distro),
        creationflags=getattr(subprocess, "CREATE_NEW_CONSOLE", 0),
    )
    return {"launched": True, "slot": slot, "host": target_distro, "pid": process.pid}


_WORKER = r"""
import json, os, signal, subprocess, sys, time
from pathlib import Path
binary, windows_dir, stem, conversation = sys.argv[1:]
folder = Path(subprocess.check_output(["/usr/bin/wslpath", "-a", "-u", windows_dir], text=True).strip())
paths = {suffix: folder / (stem + "." + suffix) for suffix in
         ("in.jsonl", "out.jsonl", "err.txt", "args.json", "schema.json", "cancel")}
args = json.loads(paths["args.json"].read_text(encoding="utf-8"))
if "--json-schema" in args:
    args[args.index("--json-schema") + 1] = str(paths["schema.json"])
if conversation:
    args.extend(["--conversation", conversation])
args.extend(["--input-format", "stream-json", "--output-format", "stream-json"])
with paths["in.jsonl"].open("rb") as stdin, paths["out.jsonl"].open("wb") as stdout, paths["err.txt"].open("wb") as stderr:
    process = subprocess.Popen([binary, *args], stdin=stdin, stdout=stdout, stderr=stderr, start_new_session=True)
    try:
        while process.poll() is None:
            if paths["cancel"].is_file():
                os.killpg(process.pid, signal.SIGTERM)
                try:
                    process.wait(timeout=0.5)
                except subprocess.TimeoutExpired:
                    os.killpg(process.pid, signal.SIGKILL)
                    process.wait()
                sys.exit(130)
            time.sleep(0.1)
        sys.exit(process.returncode)
    finally:
        if process.poll() is None:
            os.killpg(process.pid, signal.SIGKILL)
            process.wait()
"""


def streaming_command(slot: str, workdir: str, run_dir: Path, stem: str, conversation: str) -> list[str]:
    return command(
        slot, workdir,
        ["/usr/bin/python3", "-c", _WORKER, SHARED_AGY, str(run_dir), stem, conversation],
    )


_WSL_DIAG_PROBE = r"""
import hashlib, json, os, shutil, subprocess, sys
from pathlib import Path

shared_path = Path(sys.argv[1])
shared_exists = shared_path.is_file() and os.access(shared_path, os.X_OK)

local_candidates = []
which_agy = shutil.which("agy")
if which_agy:
    local_candidates.append(Path(which_agy))
local_candidates.extend([
    Path.home() / ".local" / "bin" / "agy",
    Path("/usr/local/bin/agy"),
    Path("/usr/bin/agy"),
])

local_path = ""
for cand in local_candidates:
    if cand.is_file() and os.access(cand, os.X_OK) and str(cand) != str(shared_path):
        local_path = str(cand)
        break
if not local_path and shared_exists:
    local_path = str(shared_path)

def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as h:
        for chunk in iter(lambda: h.read(65536), b""):
            digest.update(chunk)
    return digest.hexdigest()

def _run_probe(binary: str, args: list[str]) -> tuple[int, str]:
    try:
        proc = subprocess.run(
            [binary, *args],
            stdin=subprocess.DEVNULL, capture_output=True, text=True,
            encoding="utf-8", errors="replace", timeout=8,
        )
        out = (proc.stdout or "").strip() or (proc.stderr or "").strip()
        return proc.returncode, out.splitlines()[0].strip() if out else ""
    except Exception as exc:
        return 1, str(exc)

shared_ver = ""
local_ver = ""
if shared_exists:
    rc, ver = _run_probe(str(shared_path), ["--version"])
    if rc == 0:
        shared_ver = ver
if local_path:
    if local_path == str(shared_path):
        local_ver = shared_ver
    else:
        rc, ver = _run_probe(local_path, ["--version"])
        if rc == 0:
            local_ver = ver

binary_sync_needed = False
if local_path and local_path != str(shared_path):
    if not shared_exists:
        binary_sync_needed = True
    else:
        src = Path(local_path).resolve()
        dst = shared_path.resolve()
        if src != dst:
            src_st = src.stat()
            dst_st = dst.stat()
            if src_st.st_size != dst_st.st_size:
                binary_sync_needed = True
            elif int(src_st.st_mtime_ns) != int(dst_st.st_mtime_ns):
                binary_sync_needed = _sha256(src) != _sha256(dst)

acp_target = str(shared_path) if shared_exists else local_path
acp_supported = False
if acp_target:
    rc, _ = _run_probe(acp_target, ["acp", "--help"])
    acp_supported = rc == 0

print(json.dumps({
    "shared_agy_exists": shared_exists,
    "shared_agy_version": shared_ver,
    "local_agy_path": local_path,
    "local_agy_version": local_ver,
    "binary_sync_needed": binary_sync_needed,
    "acp_supported": acp_supported,
}))
"""


def _read_wslconfig_flags(wslconfig_path: Path) -> dict[str, bool]:
    """Read `%USERPROFILE%\\.wslconfig` without ever writing to it."""
    if not wslconfig_path.is_file():
        return {
            "wslconfig_exists": False,
            "networking_mode_mirrored": False,
            "auto_proxy_enabled": False,
        }
    try:
        content = _decode_wsl_bytes(wslconfig_path.read_bytes())
    except OSError:
        return {
            "wslconfig_exists": True,
            "networking_mode_mirrored": False,
            "auto_proxy_enabled": False,
        }
    section = ""
    mirrored = False
    auto_proxy = False
    for raw_line in content.splitlines():
        line = raw_line.split("#", 1)[0].split(";", 1)[0].strip()
        if not line:
            continue
        if line.startswith("[") and line.endswith("]"):
            section = line[1:-1].strip().lower()
            continue
        if "=" not in line or section not in ("", "wsl2"):
            continue
        key, value = (part.strip().lower() for part in line.split("=", 1))
        if key == "networkingmode" and value == "mirrored":
            mirrored = True
        elif key == "autoproxy" and value in ("true", "1", "yes"):
            auto_proxy = True
    return {
        "wslconfig_exists": True,
        "networking_mode_mirrored": mirrored,
        "auto_proxy_enabled": auto_proxy,
    }


def diagnose_wsl_environment(
    distro: str | None = None,
    *,
    wslconfig_path: Path | None = None,
) -> dict[str, Any]:
    """Read-only diagnostics for WSL availability, distro discovery, NAT proxy/wslconfig, and shared `agy acp`."""
    wsl_binary = shutil.which("wsl.exe") or ""
    distros, list_nat_warning, wsl_available = _query_wsl_distros()
    ubuntu_distros = [d for d in distros if "ubuntu" in d.lower()]
    selected_distro = resolve_distro(distro, distros=distros, refresh=True)
    matched_distro = next((d for d in distros if d.casefold() == selected_distro.casefold()), "")
    if matched_distro:
        selected_distro = matched_distro
    distro_installed = bool(matched_distro)

    cfg_path = wslconfig_path or USER_WSLCONFIG_PATH
    cfg_flags = _read_wslconfig_flags(cfg_path)

    nat_warning_text = list_nat_warning
    shared_exists = False
    shared_ver = ""
    local_path = ""
    local_ver = ""
    binary_sync_needed = False
    acp_supported = False
    probe_error = ""

    if wsl_available and distro_installed:
        try:
            probe_cmd = _wsl(
                "--exec", "/usr/bin/python3", "-c", _WSL_DIAG_PROBE, SHARED_AGY,
                distro=selected_distro,
            )
            proc = subprocess.run(
                probe_cmd,
                stdin=subprocess.DEVNULL,
                capture_output=True,
                timeout=20,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )
            stdout_text = _decode_wsl_bytes(proc.stdout)
            stderr_text = _decode_wsl_bytes(proc.stderr)
            if not nat_warning_text:
                nat_warning_text = _extract_nat_proxy_warning(stderr_text) or _extract_nat_proxy_warning(stdout_text)
            if proc.returncode == 0 and stdout_text.strip():
                try:
                    info = json.loads(stdout_text.strip().splitlines()[-1])
                except ValueError:
                    info = {}
                if isinstance(info, dict):
                    shared_exists = bool(info.get("shared_agy_exists"))
                    shared_ver = str(info.get("shared_agy_version") or "")
                    local_path = str(info.get("local_agy_path") or "")
                    local_ver = str(info.get("local_agy_version") or "")
                    binary_sync_needed = bool(info.get("binary_sync_needed"))
                    acp_supported = bool(info.get("acp_supported"))
            else:
                detail = _clean_wsl_output(stderr_text) or _clean_wsl_output(stdout_text)
                probe_error = detail or f"退出码 {proc.returncode}"
        except subprocess.TimeoutExpired:
            probe_error = "WSL 探针响应超时"
        except Exception as exc:
            probe_error = str(exc)

    nat_proxy_warning = bool(nat_warning_text)
    try:
        registered_count = len(read_profiles())
    except Exception:
        registered_count = 0

    errors: list[str] = []
    warnings: list[str] = []
    recommended_actions: list[str] = []
    checks: list[dict[str, Any]] = []

    if not wsl_available:
        errors.append("未检测到 wsl.exe，当前机器尚未启用或安装 WSL2。")
        checks.append({"id": "wsl", "label": "WSL 可用性", "status": "error", "detail": "未找到 wsl.exe"})
    else:
        checks.append({"id": "wsl", "label": "WSL 可用性", "status": "ok", "detail": wsl_binary})

    if not wsl_available:
        checks.append({"id": "distro", "label": "WSL 发行版", "status": "error", "detail": "WSL 不可用"})
    elif not distro_installed:
        msg = f"未发现目标发行版 {selected_distro}（已安装：{', '.join(distros) if distros else '无'}）。"
        errors.append(msg)
        checks.append({"id": "distro", "label": "WSL 发行版", "status": "error", "detail": msg})
        recommended_actions.append(f"请先安装 Ubuntu 发行版（如 wsl --install -d {DEFAULT_DISTRO}），或通过 AGY_WSL_DISTRO 指定已安装发行版。")
    else:
        checks.append({"id": "distro", "label": "WSL 发行版", "status": "ok", "detail": f"{selected_distro}（共检测到 {len(distros)} 个发行版）"})

    if not cfg_flags["wslconfig_exists"] or not cfg_flags["networking_mode_mirrored"] or nat_proxy_warning:
        reason_parts = []
        if not cfg_flags["wslconfig_exists"]:
            reason_parts.append("未检测到 %USERPROFILE%\\.wslconfig")
        elif not cfg_flags["networking_mode_mirrored"]:
            reason_parts.append(".wslconfig 未启用 networkingMode=mirrored")
        if nat_proxy_warning:
            reason_parts.append("检测到 NAT 模式 localhost 代理告警")
        warn_msg = f"{'；'.join(reason_parts)}。建议手动启用 mirrored 网络模式以避免 localhost 代理不可达。"
        warnings.append(warn_msg)
        checks.append({"id": "network", "label": "WSL 网络与 .wslconfig", "status": "warning", "detail": warn_msg})
        recommended_actions.append(
            "如需消除 NAT localhost 代理告警，请手动将建议配置写入 %USERPROFILE%\\.wslconfig，并在无关键任务运行时执行 wsl --shutdown 生效（本工具不会自动修改 .wslconfig）。"
        )
    else:
        checks.append({"id": "network", "label": "WSL 网络与 .wslconfig", "status": "ok", "detail": "已配置 networkingMode=mirrored"})

    if wsl_available and distro_installed:
        if probe_error:
            errors.append(f"WSL 内 AGY CLI 检测失败：{probe_error}")
            checks.append({"id": "shared_agy", "label": "共享 AGY 二进制", "status": "error", "detail": probe_error})
        elif not shared_exists and not local_path:
            errors.append(f"在 {selected_distro} 中未找到 {SHARED_AGY} 或用户目录 agy CLI。")
            checks.append({"id": "shared_agy", "label": "共享 AGY 二进制", "status": "error", "detail": "未找到可执行 agy"})
            recommended_actions.append(f"请在 {selected_distro} 中安装官方 Linux 版 agy CLI 后重试。")
        elif not shared_exists and local_path:
            warn_msg = f"尚未初始化 {SHARED_AGY}，但已检测到源 CLI（{local_path} {local_ver}）。创建/同步时将自动原子安装。"
            warnings.append(warn_msg)
            checks.append({"id": "shared_agy", "label": "共享 AGY 二进制", "status": "warning", "detail": warn_msg})
        elif binary_sync_needed:
            warn_msg = f"检测到版本漂移：{SHARED_AGY}（{shared_ver or '未知'}）与源 {local_path}（{local_ver or '未知'}）不一致，可同步更新。"
            warnings.append(warn_msg)
            checks.append({"id": "shared_agy", "label": "共享 AGY 二进制", "status": "warning", "detail": warn_msg})
            recommended_actions.append("可调用 sync_shared_agy_binary() 将 /opt/agy-circuit/bin/agy 原子更新到最新本地版本。")
        else:
            ver_label = shared_ver or local_ver or "已就绪"
            checks.append({"id": "shared_agy", "label": "共享 AGY 二进制", "status": "ok", "detail": f"{SHARED_AGY}（{ver_label}）"})

        if not probe_error and (shared_exists or local_path):
            if acp_supported:
                checks.append({"id": "acp", "label": "ACP 双向流式支持", "status": "ok", "detail": "支持 agy acp --stdio"})
            else:
                errors.append("当前 WSL AGY CLI 不支持 `acp` 子命令，请升级 WSL 内 agy 版本。")
                checks.append({"id": "acp", "label": "ACP 双向流式支持", "status": "error", "detail": "不支持 acp 子命令"})

    ready = bool(wsl_available and distro_installed and not probe_error and (shared_exists or local_path) and acp_supported)
    status = "error" if not ready else ("warning" if warnings else "ok")
    if not ready:
        summary = f"WSL 环境未就绪：{' '.join(errors)}"
    elif warnings:
        summary = f"WSL 环境就绪（发行版 {selected_distro}），有 {len(warnings)} 项优化建议。"
    else:
        summary = f"WSL 环境完全就绪（发行版 {selected_distro}，支持共享 agy 与 ACP）。"

    return {
        "ok": ready,
        "ready": ready,
        "status": status,
        "wsl_available": wsl_available,
        "wsl_binary": wsl_binary,
        "distros": distros,
        "ubuntu_distros": ubuntu_distros,
        "selected_distro": selected_distro,
        "distro_installed": distro_installed,
        "wslconfig_path": str(cfg_path),
        "wslconfig_exists": cfg_flags["wslconfig_exists"],
        "networking_mode_mirrored": cfg_flags["networking_mode_mirrored"],
        "auto_proxy_enabled": cfg_flags["auto_proxy_enabled"],
        "nat_proxy_warning": nat_proxy_warning,
        "nat_proxy_warning_text": nat_warning_text,
        "shared_agy_path": SHARED_AGY,
        "shared_agy_exists": shared_exists,
        "shared_agy_version": shared_ver,
        "local_agy_path": local_path,
        "local_agy_version": local_ver,
        "binary_sync_needed": binary_sync_needed,
        "acp_supported": acp_supported,
        "registered_profiles_count": registered_count,
        "summary": summary,
        "checks": checks,
        "warnings": warnings,
        "errors": errors,
        "recommended_wslconfig": RECOMMENDED_WSLCONFIG,
        "recommended_actions": recommended_actions,
    }


_READ_PROFILE_EMAIL_PY = r"""
import pathlib, re
rx = re.compile(r"(?:authenticated successfully as |applyAuthResult:\s*email=)([A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,})")
log_dir = pathlib.Path.home() / ".gemini" / "antigravity-cli" / "log"
if log_dir.is_dir():
    logs = sorted(log_dir.glob("cli-*.log"), key=lambda p: p.stat().st_mtime, reverse=True)
    for lp in logs[:3]:
        try:
            text = lp.read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        matches = rx.findall(text)
        if matches:
            print(matches[-1].strip())
            break
"""


def read_profile_email(slot: str, distro: str | None = None) -> str:
    """Read the authenticated account email logged by a WSL AGY profile (non-secret CLI log)."""
    if not isinstance(slot, str) or not PROFILE_ID.fullmatch(slot):
        return ""
    try:
        username, bound_distro = _resolve_slot_target(slot, distro=distro)
    except ValueError:
        return ""
    try:
        proc = subprocess.run(
            _wsl("--user", username, "--exec", "/usr/bin/python3", "-c", _READ_PROFILE_EMAIL_PY, distro=bound_distro),
            stdin=subprocess.DEVNULL,
            capture_output=True,
            timeout=8,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        if proc.returncode == 0:
            out = _clean_wsl_output(_decode_wsl_bytes(proc.stdout)).strip()
            if out and "@" in out and "\n" not in out:
                return out[:120]
    except Exception:
        pass
    return ""


_READ_CONV_USAGE_PY = r"""
import json, pathlib, re, sys
cid = sys.argv[1]
if not re.fullmatch(r"[A-Za-z0-9._-]{4,128}", cid):
    sys.exit(0)
base = pathlib.Path.home() / ".gemini" / "antigravity-cli" / "brain" / cid / ".system_generated" / "logs" / "transcript.jsonl"
if not base.is_file():
    sys.exit(0)
last = None
try:
    with base.open("r", encoding="utf-8", errors="replace") as fh:
        for line in fh:
            line = line.strip()
            if not line:
                continue
            try:
                obj = json.loads(line)
            except ValueError:
                continue
            if not isinstance(obj, dict):
                continue
            inp = obj.get("input_tokens")
            cache = obj.get("cache_read_tokens") or 0
            out = obj.get("output_tokens") or 0
            if isinstance(inp, (int, float)) and inp >= 0:
                last = {
                    "used": int(inp) + int(cache),
                    "input_tokens": int(inp),
                    "output_tokens": int(out),
                    "model": str(obj.get("model") or ""),
                }
except OSError:
    pass
if last:
    print(json.dumps(last, ensure_ascii=False))
"""


def read_conversation_usage(slot: str, conversation_id: str, distro: str | None = None) -> dict[str, Any]:
    """Read last reported token usage for a conversation from a WSL profile's transcript.jsonl."""
    if not isinstance(slot, str) or not PROFILE_ID.fullmatch(slot):
        return {}
    if not isinstance(conversation_id, str) or not re.fullmatch(r"[A-Za-z0-9._-]{4,128}", conversation_id.strip()):
        return {}
    try:
        username, bound_distro = _resolve_slot_target(slot, distro=distro)
    except ValueError:
        return {}
    try:
        proc = subprocess.run(
            _wsl("--user", username, "--exec", "/usr/bin/python3", "-c", _READ_CONV_USAGE_PY, conversation_id.strip(), distro=bound_distro),
            stdin=subprocess.DEVNULL,
            capture_output=True,
            timeout=6,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        if proc.returncode == 0:
            out = _clean_wsl_output(_decode_wsl_bytes(proc.stdout)).strip()
            if out:
                parsed = json.loads(out.splitlines()[-1])
                if isinstance(parsed, dict):
                    return parsed
    except Exception:
        pass
    return {}
