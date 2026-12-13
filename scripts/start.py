"""Start AgyCircuit with local state and official CLI sign-in."""
import os
import stat
from pathlib import Path

from platform_paths import installation_data_dir

home = Path.home()
state = installation_data_dir()

for directory in (home / ".gemini", home / ".gemini" / "config", state.parent, state):
    if directory.exists() or directory.is_symlink():
        mode = directory.lstat()
        if not stat.S_ISDIR(mode.st_mode) or directory.is_symlink() or getattr(mode, "st_file_attributes", 0) & 0x400:
            raise RuntimeError("AgyCircuit needs a normal local directory for its data.")
    else:
        directory.mkdir(mode=0o700)

for child in (
    "circuits.sqlite3", "circuits.sqlite3-wal", "circuits.sqlite3-shm", "circuits.sqlite3-journal",
    "shared", "wsl-profiles.json", "accounts.json", "no-external-quota.json", "context",
):
    target = state / child
    if target.exists() or target.is_symlink():
        facts = target.lstat()
        if target.is_symlink() or getattr(facts, "st_file_attributes", 0) & 0x400:
            raise RuntimeError("AgyCircuit cannot use redirected state.")
os.environ.update(
    AGY_CIRCUIT_DATA_DIR=str(state),
    PLUGIN_DATA=str(state),
    AGY_CIRCUIT_SHARED_DIR=str(state / "shared"),
    AGY_ACCOUNTS_REGISTRY=str(state / "accounts.json"),
    AGY_TELEMETRY_CACHE=str(state / "no-external-quota.json"),
    AGY_CIRCUIT_CONTEXT_HOME=str(state / "context"),
    AGY_CIRCUIT_ALLOW_LEGACY_WINDOWS="0"
)
import circuit_mcp
if __name__ == "__main__":
    circuit_mcp.serve(state)
