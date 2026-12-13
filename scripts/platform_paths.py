"""Cross-platform path resolution and binary discovery for agy-circuit."""

from __future__ import annotations

import getpass
import os
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Any, Callable


def is_windows() -> bool:
    return os.name == "nt"


def is_macos() -> bool:
    return sys.platform == "darwin"


def is_linux() -> bool:
    return sys.platform.startswith("linux")


def is_wsl() -> bool:
    if os.name != "posix" or not is_linux():
        return False
    if os.environ.get("WSL_DISTRO_NAME") or os.environ.get("WSL_INTEROP"):
        return True
    try:
        version = Path("/proc/version").read_text(encoding="utf-8", errors="replace").lower()
        return "microsoft" in version
    except OSError:
        return False


def current_username() -> str:
    try:
        user = (os.environ.get("USERNAME") or os.environ.get("USER") or getpass.getuser() or "").strip()
        if user:
            return user
    except Exception:
        pass
    return Path.home().name


def is_file_safe(path: str | Path | None) -> bool:
    if not path:
        return False
    try:
        return Path(path).is_file()
    except OSError:
        return False


def is_executable_file(path: str | Path | None) -> bool:
    if not path:
        return False
    try:
        p = Path(path)
        return p.is_file() and (os.name == "nt" or os.access(p, os.X_OK))
    except OSError:
        return False


def installation_data_dir() -> Path:
    """Keep existing preview databases, WAL files and WSL registries together in place."""
    root = Path.home() / ".gemini" / "config" / "plugin_data"
    current = root / "agycircuit"
    previous = root / "agy-c4-test"
    markers = ("circuits.sqlite3", "accounts.json", "wsl-profiles.json", "context")
    for directory in (current, previous):
        if any((directory / marker).exists() for marker in markers):
            return directory
    return current


def data_dir() -> Path:
    """Resolve plugin data directory: AGY_CIRCUIT_DATA_DIR > PLUGIN_DATA > installation_data_dir()."""
    for env_key in ("AGY_CIRCUIT_DATA_DIR", "PLUGIN_DATA"):
        raw = str(os.environ.get(env_key) or "").strip()
        if raw:
            return Path(raw).expanduser()
    return installation_data_dir()


def windows_public_agy_root() -> Path:
    public_dir = str(os.environ.get("PUBLIC") or r"C:\Users\Public").strip() or r"C:\Users\Public"
    return Path(public_dir) / "agy"


def shared_root() -> Path:
    """Resolve cross-account shared directory.

    Windows preserves `%PUBLIC%\\agy` (`C:\\Users\\Public\\agy`) by default so
    isolated Windows user slots (`agy2..agy4`) and WSL2 can exchange telemetry,
    run files, and project context. On macOS/Linux (and when explicitly
    overridden by `AGY_CIRCUIT_SHARED_DIR`), uses `data_dir()`.
    """
    explicit = str(os.environ.get("AGY_CIRCUIT_SHARED_DIR") or "").strip()
    if explicit:
        return Path(explicit).expanduser()
    if is_windows():
        return windows_public_agy_root()
    if is_wsl() and not (os.environ.get("AGY_CIRCUIT_DATA_DIR") or os.environ.get("PLUGIN_DATA")):
        wsl_pub = Path("/mnt/c/Users/Public/agy")
        if wsl_pub.is_dir():
            return wsl_pub
    return data_dir()


def telemetry_dir() -> Path:
    return shared_root() / "telemetry"


def runs_dir() -> Path:
    return shared_root() / "circuit_runs"


def project_context_dir() -> Path:
    return shared_root() / "project_context"


def accounts_registry_path() -> Path:
    return data_dir() / "accounts.json"


def legacy_wsl_registry_path() -> Path:
    base = Path(os.environ.get("LOCALAPPDATA") or Path.home())
    return base / "agy" / "wsl-profiles.json"


def agy_home_dir() -> Path:
    raw = str(os.environ.get("AGY_CLI_HOME") or "").strip()
    if raw:
        return Path(raw).expanduser()
    return Path.home() / ".gemini" / "antigravity-cli"


def agy_telemetry_cache_path() -> Path:
    """Optional external agy-telemetry quota cache (never a hard dependency)."""
    raw = str(os.environ.get("AGY_TELEMETRY_CACHE") or "").strip()
    if raw:
        return Path(raw).expanduser()
    candidates = [
        data_dir().parent.parent / "plugin-data" / "agy-telemetry" / "quota-cache.json",
        Path.home() / ".gemini" / "config" / "plugin-data" / "agy-telemetry" / "quota-cache.json",
        Path.home() / ".gemini" / "config" / "plugin_data" / "agy-telemetry" / "quota-cache.json",
    ]
    for cand in candidates:
        if is_file_safe(cand):
            return cand
    return candidates[1]


def safe_inspect_cwd() -> Path:
    if is_windows():
        pub = Path(str(os.environ.get("PUBLIC") or r"C:\Users\Public"))
        if pub.is_dir():
            return pub
    home = Path.home()
    if home.is_dir():
        return home
    return Path("/tmp") if os.name != "nt" else Path.cwd()


def no_window_flags() -> int:
    return int(getattr(subprocess, "CREATE_NO_WINDOW", 0)) if is_windows() else 0


def new_process_group_flags() -> int:
    return int(getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)) if is_windows() else 0


def find_python() -> str:
    env_py = str(os.environ.get("AGY_CIRCUIT_PYTHON") or "").strip()
    if env_py and is_executable_file(env_py):
        return env_py
    if sys.executable and is_executable_file(sys.executable):
        return sys.executable
    for name in ("python3", "python"):
        found = shutil.which(name)
        if found and is_executable_file(found):
            return found
    return sys.executable or "python3"


def find_pwsh() -> str:
    if not is_windows():
        return shutil.which("pwsh") or ""
    found = shutil.which("pwsh")
    if found:
        return found
    pf = os.environ.get("ProgramFiles") or r"C:\Program Files"
    for cand in (
        Path(pf) / "PowerShell" / "7" / "pwsh.exe",
        Path.home() / r"AppData\Local\Microsoft\WindowsApps\Microsoft.PowerShell_8wekyb3d8bbwe\pwsh.exe",
        Path(os.environ.get("LOCALAPPDATA") or (Path.home() / "AppData" / "Local"))
        / "Microsoft" / "WindowsApps" / "pwsh.exe",
    ):
        if is_file_safe(cand):
            return str(cand)
    win_ps = shutil.which("powershell.exe")
    if win_ps:
        return win_ps
    return "pwsh.exe"


def find_windows_terminal() -> str:
    if not is_windows():
        return ""
    pf = os.environ.get("ProgramFiles") or r"C:\Program Files"
    local_app = os.environ.get("LOCALAPPDATA") or str(Path.home() / "AppData" / "Local")
    candidates = [
        Path(pf) / "AGY Windows Terminal" / "1.25.3131.0" / "WindowsTerminal.exe",
        Path(local_app) / "Microsoft" / "WindowsApps" / "wt.exe",
    ]
    for cand in candidates:
        if is_file_safe(cand):
            return str(cand)
    return shutil.which("wt.exe") or ""


def _native_agy_candidates(slot: str = "agy1") -> list[Path]:
    cands: list[Path] = []
    env_bin = str(os.environ.get("AGY_BIN") or "").strip()
    if env_bin:
        cands.append(Path(env_bin).expanduser())
    if is_windows():
        pf = Path(os.environ.get("ProgramFiles") or r"C:\Program Files")
        local_app = Path(os.environ.get("LOCALAPPDATA") or (Path.home() / "AppData" / "Local"))
        pub_agy = windows_public_agy_root() / "agy.exe"
        if slot in ("agy2", "agy3", "agy4"):
            cands.append(pf / f"Antigravity CLI ({slot})" / "agy.exe")
            cands.append(pub_agy)
        else:
            cands.append(local_app / "agy" / "bin" / "agy.exe")
            which_agy = shutil.which("agy.exe") or shutil.which("agy")
            if which_agy:
                cands.append(Path(which_agy))
            cands.append(pub_agy)
    else:
        which_agy = shutil.which("agy")
        if which_agy:
            cands.append(Path(which_agy))
        cands.extend([
            Path.home() / ".local" / "bin" / "agy",
            Path.home() / ".gemini" / "antigravity-cli" / "bin" / "agy",
            Path.home() / ".antigravity" / "bin" / "agy",
            Path("/opt/homebrew/bin/agy"),
            Path("/usr/local/bin/agy"),
            Path("/usr/bin/agy"),
        ])
        if is_macos():
            cands.extend([
                Path.home() / "Library" / "Application Support" / "agy" / "bin" / "agy",
                Path("/Applications/Antigravity.app/Contents/Resources/app/bin/agy"),
                Path("/Applications/Antigravity.app/Contents/Resources/bin/agy"),
                Path.home() / "Applications" / "Antigravity.app" / "Contents" / "Resources" / "app" / "bin" / "agy",
            ])
    return cands


def find_native_agy(slot: str = "agy1") -> str:
    for cand in _native_agy_candidates(slot):
        if is_executable_file(cand):
            return str(cand)
    return ""


def legacy_credential_path(slot: str) -> Path:
    local_app = Path(os.environ.get("LOCALAPPDATA") or (Path.home() / "AppData" / "Local"))
    return local_app / "agy" / f"{slot}.credential"


def legacy_windows_enabled() -> bool:
    """Old per-Windows-user slots are opt-in, not a side effect of old files."""
    return is_windows() and os.environ.get("AGY_CIRCUIT_ALLOW_LEGACY_WINDOWS") == "1"


def is_legacy_windows_slot_configured(slot: str) -> bool:
    """Return True only on Windows when legacy Win slot `agy2..agy4` is genuinely configured."""
    if not legacy_windows_enabled() or slot not in ("agy2", "agy3", "agy4"):
        return False
    cur_user = (os.environ.get("USERNAME") or "").strip().lower()
    if cur_user == slot:
        return True
    if is_file_safe(legacy_credential_path(slot)):
        return True
    pf = Path(os.environ.get("ProgramFiles") or r"C:\Program Files")
    if is_file_safe(pf / f"Antigravity CLI ({slot})" / "agy.exe"):
        return True
    return False


def collect_exe_candidates(*sources: dict[str, Any] | None) -> list[str]:
    """Collect deduplicated executable candidate paths from slot config dicts."""
    cands: list[str] = []
    seen: set[str] = set()
    for src in sources:
        if not isinstance(src, dict):
            continue
        raw_list = src.get("exe_candidates")
        extra = list(raw_list) if isinstance(raw_list, (list, tuple)) else []
        for item in [src.get("exe"), *extra]:
            s = str(item or "").strip()
            if s and s not in seen:
                seen.add(s)
                cands.append(s)
    return cands


def resolve_exe_from_candidates(
    candidates: list[Any] | tuple[Any, ...],
    *,
    exists_fn: Callable[[str | Path | None], bool] | None = None,
) -> str:
    """Return the first existing executable file path from `candidates`, or empty string."""
    check = exists_fn or is_file_safe
    for cand in candidates:
        s = str(cand or "").strip()
        if s and check(s):
            return s
    return ""


def resolve_slot_exe(
    *sources: dict[str, Any] | None,
    exists_fn: Callable[[str | Path | None], bool] | None = None,
) -> str:
    """Resolve the first existing executable path across one or more slot config dicts."""
    return resolve_exe_from_candidates(collect_exe_candidates(*sources), exists_fn=exists_fn)


def legacy_windows_slot_config(slot: str, base_meta: dict[str, Any] | None = None) -> dict[str, Any] | None:
    if not is_legacy_windows_slot_configured(slot):
        return None
    meta = dict(base_meta or {})
    pf = Path(os.environ.get("ProgramFiles") or r"C:\Program Files")
    pub_agy = windows_public_agy_root() / "agy.exe"
    idx = slot.replace("agy", "")
    defaults = {
        "label": f"独立订阅号 {idx} ({slot})",
        "short": f"AGY-{idx}",
        "color": {"agy2": "#34d399", "agy3": "#c084fc", "agy4": "#f59e0b"}.get(slot, "#38bdf8"),
    }
    exe_candidates = [
        str(pf / f"Antigravity CLI ({slot})" / "agy.exe"),
        str(pub_agy),
    ]
    exe = resolve_exe_from_candidates(exe_candidates)
    return {
        "label": meta.get("label") or defaults["label"],
        "short": meta.get("short") or defaults["short"],
        "color": meta.get("color") or defaults["color"],
        "family": "agy",
        "backend": "windows",
        "win_user": slot,
        "exe": exe,
        "exe_candidates": exe_candidates,
        "credential_file": str(legacy_credential_path(slot)),
    }
