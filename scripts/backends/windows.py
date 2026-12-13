"""Legacy Windows multi-user slot adapter (`agy2`, `agy3`, `agy4`) via `run_slot.ps1`."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import platform_paths

RUN_SLOT_PS1 = Path(__file__).resolve().parents[1] / "run_slot.ps1"


def acp_command(slot: str, workdir: str, *, skip_permissions: bool = False) -> list[str]:
    if not platform_paths.is_windows():
        raise ValueError(f"Windows 独立用户槽位 {slot} 仅支持 Windows 平台。")
    cmd = [
        platform_paths.find_pwsh(),
        "-NoProfile",
        "-NonInteractive",
        "-ExecutionPolicy",
        "Bypass",
        "-File",
        str(RUN_SLOT_PS1),
        "-Slot",
        slot,
        "-WorkDir",
        workdir,
        "-AcpStdio",
    ]
    if skip_permissions:
        cmd.append("-SkipPermissions")
    return cmd


def headless_command(
    *,
    slot: str,
    workdir: str,
    prompt_file: Path,
    stdout_file: Path,
    stderr_file: Path,
    args_file: Path,
    cancel_file: Path,
    conversation_id: str = "",
) -> list[str]:
    if not platform_paths.is_windows():
        raise ValueError(f"Windows 独立用户槽位 {slot} 仅支持 Windows 平台。")
    cmd = [
        platform_paths.find_pwsh(),
        "-NoProfile",
        "-ExecutionPolicy",
        "Bypass",
        "-File",
        str(RUN_SLOT_PS1),
        "-Slot",
        slot,
        "-WorkDir",
        workdir,
        "-PromptFile",
        str(prompt_file),
        "-StdoutFile",
        str(stdout_file),
        "-StderrFile",
        str(stderr_file),
        "-ExtraArgsJson",
        str(args_file),
        "-CancelFile",
        str(cancel_file),
    ]
    if conversation_id:
        cmd.extend(["-ConversationId", conversation_id])
    return cmd
