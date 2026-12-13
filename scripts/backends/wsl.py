"""WSL backend adapter routing through `wsl_agy_profiles.command(slot, workdir, args)`."""

from __future__ import annotations

from typing import Any

import wsl_agy_profiles


def command(
    slot: str,
    workdir: str | None,
    args: list[str],
    *,
    distro: str | None = None,
) -> list[str]:
    if distro:
        try:
            return wsl_agy_profiles.command(slot, workdir, args, distro=distro)
        except TypeError:
            pass
    return wsl_agy_profiles.command(slot, workdir, args)


def acp_command(
    slot: str,
    workdir: str | None,
    *,
    skip_permissions: bool = False,
    distro: str | None = None,
) -> list[str]:
    extra = ["--dangerously-skip-permissions"] if skip_permissions else []
    return command(slot, workdir, [wsl_agy_profiles.SHARED_AGY, "acp", "--stdio", *extra], distro=distro)


def login_command(slot: str, *, distro: str | None = None) -> list[str]:
    return command(slot, None, [wsl_agy_profiles.SHARED_AGY], distro=distro)
