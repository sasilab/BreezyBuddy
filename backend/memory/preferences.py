"""
Tiny JSON-file "database" for user preferences and interaction history.

We deliberately avoid SQLite/Postgres here. This is a teaching project and
one JSON blob is plenty for a single-user app. We use a thread/async lock
so concurrent /api/settings writes don't clobber each other.

The default structure is documented at the bottom of this file and is
recreated automatically if data/user_preferences.json is missing or
corrupt.
"""

import asyncio
import json
import os
from copy import deepcopy
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

# Resolve data/user_preferences.json relative to the project root.
# This file lives at: backend/memory/preferences.py
# Project root is two parents up.
_PROJECT_ROOT = Path(__file__).resolve().parents[2]
_DATA_PATH = _PROJECT_ROOT / "data" / "user_preferences.json"

# One lock for all writes — prevents two concurrent saves from corrupting JSON.
_lock = asyncio.Lock()

# History capped to keep the file small and the LLM context tight.
_HISTORY_MAX = 50


DEFAULT_PREFERENCES: dict = {
    "city": "",
    "coordinates": {"lat": None, "lon": None},
    "language": "English",
    "personality": "friendly_friend",
    "provider": "groq",
    "model": "llama-3.1-8b-instant",
    "api_key": "",
    "base_url": "",
    "preferences": {
        "walk_time": "evening",
        "wake_up": "07:00",
        "interests": [],
        "notifications_enabled": True,
        "nudge_interval_minutes": 15,
        # Background Mode: when True the frontend collapses to a tiny
        # floating pill and nudges are notification-only (no chat bubble).
        "background_mode": False,
    },
    "history": [],
    # Proactive-nudge bookkeeping. Used by the cooldown rule that prevents
    # repeating the same nudge type within an hour.
    "last_nudge_type": "",
    "last_nudge_time": None,            # ISO timestamp string
    "nudge_history": [],                # list of {type, message, timestamp}
}

# Keep this many entries in nudge_history. The LLM only ever sees the last 10.
NUDGE_HISTORY_MAX = 10

# A type can't be reused within this many minutes.
NUDGE_TYPE_COOLDOWN_MINUTES = 60


# ----- Internal helpers ----------------------------------------------------

def _ensure_file() -> None:
    """Create the data file with defaults if it doesn't exist yet."""
    if not _DATA_PATH.exists():
        _DATA_PATH.parent.mkdir(parents=True, exist_ok=True)
        with open(_DATA_PATH, "w", encoding="utf-8") as f:
            json.dump(DEFAULT_PREFERENCES, f, indent=2)


def _read_sync() -> dict:
    _ensure_file()
    try:
        with open(_DATA_PATH, "r", encoding="utf-8") as f:
            data = json.load(f)
    except (json.JSONDecodeError, OSError):
        # File is corrupt — recreate it with defaults rather than crashing.
        data = deepcopy(DEFAULT_PREFERENCES)
        _write_sync(data)

    # Merge in any keys that might be missing from older files.
    merged = deepcopy(DEFAULT_PREFERENCES)
    merged.update({k: v for k, v in data.items() if k in DEFAULT_PREFERENCES})
    # Deep-merge the nested "preferences" object.
    merged["preferences"] = {**DEFAULT_PREFERENCES["preferences"], **(data.get("preferences") or {})}
    return merged


def _write_sync(data: dict) -> None:
    _DATA_PATH.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = _DATA_PATH.with_suffix(".json.tmp")
    with open(tmp_path, "w", encoding="utf-8") as f:
        json.dump(data, f, indent=2, ensure_ascii=False)
    os.replace(tmp_path, _DATA_PATH)  # atomic on POSIX, near-atomic on NTFS


# ----- Public API ----------------------------------------------------------

async def load_preferences() -> dict:
    """Read the current preferences dict."""
    async with _lock:
        return _read_sync()


async def save_preferences(data: dict) -> dict:
    """Overwrite the preferences file with `data` (after light validation)."""
    async with _lock:
        # Start from defaults so unknown keys are dropped silently.
        merged = deepcopy(DEFAULT_PREFERENCES)
        for key in DEFAULT_PREFERENCES:
            if key in data:
                merged[key] = data[key]
        # Deep-merge the nested "preferences" sub-object.
        if isinstance(data.get("preferences"), dict):
            merged["preferences"] = {**DEFAULT_PREFERENCES["preferences"], **data["preferences"]}
        _write_sync(merged)
        return merged


async def update_preference(key: str, value: Any) -> dict:
    """
    Update a single top-level key (e.g. 'personality', 'language', 'provider').
    For nested keys inside 'preferences', use dot syntax: 'preferences.walk_time'.
    """
    async with _lock:
        data = _read_sync()
        if "." in key:
            top, sub = key.split(".", 1)
            data.setdefault(top, {})[sub] = value
        else:
            data[key] = value
        _write_sync(data)
        return data


async def add_history_entry(entry_type: str, message: str, accepted: bool | None = None) -> None:
    """
    Append an interaction record. `entry_type` is one of:
      - 'user'      (the user sent a message)
      - 'agent'     (the agent replied)
      - 'nudge'     (a proactive nudge fired)
      - 'safety'    (a safety alert fired)
    """
    async with _lock:
        data = _read_sync()
        entry = {
            "type": entry_type,
            "message": message,
            "accepted": accepted,
            "timestamp": datetime.now().isoformat(timespec="minutes"),
        }
        history = data.get("history") or []
        history.append(entry)
        # Cap history length.
        if len(history) > _HISTORY_MAX:
            history = history[-_HISTORY_MAX:]
        data["history"] = history
        _write_sync(data)


async def get_recent_history(n: int = 5) -> list:
    """Last N history entries, oldest first."""
    async with _lock:
        data = _read_sync()
        return (data.get("history") or [])[-n:]


# ----- Nudge bookkeeping ---------------------------------------------------

async def record_nudge(nudge_type: str, message: str) -> None:
    """
    Record that a proactive nudge fired. Updates `last_nudge_type`,
    `last_nudge_time`, and appends to `nudge_history` (capped at
    NUDGE_HISTORY_MAX).
    """
    async with _lock:
        data = _read_sync()
        now_iso = datetime.now().isoformat(timespec="minutes")
        data["last_nudge_type"] = nudge_type or "general"
        data["last_nudge_time"] = now_iso
        entry = {"type": nudge_type or "general", "message": message, "timestamp": now_iso}
        nh = data.get("nudge_history") or []
        nh.append(entry)
        if len(nh) > NUDGE_HISTORY_MAX:
            nh = nh[-NUDGE_HISTORY_MAX:]
        data["nudge_history"] = nh
        _write_sync(data)


async def get_recent_nudges(n: int = NUDGE_HISTORY_MAX) -> list:
    """Return the last N proactive nudges, oldest first."""
    async with _lock:
        data = _read_sync()
        return (data.get("nudge_history") or [])[-n:]


async def get_nudge_types_on_cooldown(
    cooldown_minutes: int = NUDGE_TYPE_COOLDOWN_MINUTES,
) -> set:
    """
    Return the set of nudge types that were used within the last
    `cooldown_minutes`. The agent must avoid reusing those.
    """
    async with _lock:
        data = _read_sync()
        nh = data.get("nudge_history") or []
    if not nh:
        return set()
    cutoff = datetime.now() - timedelta(minutes=cooldown_minutes)
    types_on_cooldown: set = set()
    for entry in nh:
        ts = entry.get("timestamp")
        t = entry.get("type")
        if not ts or not t:
            continue
        try:
            when = datetime.fromisoformat(ts)
        except ValueError:
            continue
        if when >= cutoff:
            types_on_cooldown.add(t)
    return types_on_cooldown
