"""拟人会话持久化：跨命令保持同一"人"的随机状态与疲劳度。"""
from __future__ import annotations

import hashlib
import json
import math
import os
from pathlib import Path

from droidfleet.human import HumanProfile
from droidfleet.storage import atomic_write_text

STATE_DIR = Path.home() / ".droidfleet" / "state"
STATE = STATE_DIR / "human_session.json"


def _state_path() -> Path:
    serial = os.environ.get("ADB_SERIAL") or os.environ.get("ANDROID_SERIAL")
    if not serial:
        return STATE
    key = hashlib.sha256(serial.encode("utf-8")).hexdigest()[:24]
    return STATE_DIR / f"human_session-{key}.json"


def load(app: str | None = None) -> HumanProfile:
    profile = HumanProfile.new(app=app)
    try:
        with _state_path().open(encoding="utf-8") as handle:
            content = handle.read(32_769)
        if len(content) > 32_768:
            return profile
        state = json.loads(content)
        if not isinstance(state, dict) or type(state.get("version")) is not int or state["version"] != 1:
            return profile
        started, liked = state["started"], state["liked_last"]
        version, values, gaussian = state["rng"]
        if (type(started) not in (int, float) or not math.isfinite(started)
                or type(liked) is not bool or (gaussian is not None and (
                    type(gaussian) not in (int, float) or not math.isfinite(gaussian)))):
            return profile
        profile.rng.setstate((version, tuple(values), gaussian))
    except (OSError, ValueError, TypeError, KeyError, OverflowError, RecursionError):
        return profile
    profile.started = started
    profile._liked_last = liked
    return profile


def save(profile: HumanProfile) -> None:
    path = _state_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    blob = {
        "version": 1,
        "started": profile.started,
        "rng": profile.rng.getstate(),
        "liked_last": profile._liked_last,
    }
    atomic_write_text(path, json.dumps(blob, allow_nan=False))


def reset() -> None:
    _state_path().unlink(missing_ok=True)
