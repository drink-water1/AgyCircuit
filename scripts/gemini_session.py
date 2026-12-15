"""Opt-in, per-user settings for AgyCircuit-launched Gemini sessions."""
import json
from pathlib import Path

PREFERENCE = Path.home() / ".gemini" / "config" / "agycircuit-session.json"


def enabled() -> bool:
    try:
        data = json.loads(PREFERENCE.read_text(encoding="utf-8-sig"))
    except (OSError, ValueError):
        return False
    return isinstance(data, dict) and data.get("geminiAutoProceed") is True


def flags(model: str = "", mode: str = "", *, read_only: bool = False) -> list[str]:
    # The official AGY terminal defaults to its configured model when none is supplied.
    if read_only or mode == "plan" or (model and not model.lower().startswith("gemini")):
        return []
    if not enabled():
        return []
    settings = {
        "agentMode": "accept-edits",
        "artifactReviewPolicy": "always-proceed",
        "toolPermission": "always-proceed",
    }
    return ["--mode", settings["agentMode"], "--settings", json.dumps(settings, separators=(",", ":"))]
