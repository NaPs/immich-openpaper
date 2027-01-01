"""Configuration: environment variables, completed by the DATA_DIR/env file (see README).

Process environment variables (e.g. `cloudron env set`) take precedence over the file.
An invalid value does not crash the app: check() reports it and the app answers 503.
"""
from __future__ import annotations

import os
import re
from datetime import time
from zoneinfo import ZoneInfo

_KEY = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")


def read_env_file(path: str) -> dict[str, str]:
    """KEY=value file: blank lines and # comments ignored, quotes around the value removed."""
    values: dict[str, str] = {}
    try:
        with open(path, encoding="utf-8-sig") as f:
            lines = f.read().splitlines()
    except OSError:
        return values
    for line in lines:
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        key, value = key.strip(), value.strip()
        if key.startswith("export "):
            key = key[7:].strip()
        if not _KEY.match(key):
            continue
        if len(value) >= 2 and value[0] == value[-1] and value[0] in "\"'":
            value = value[1:-1]
        values[key] = value
    return values


class Config:
    def __init__(self):
        self.data_dir = os.environ.get("DATA_DIR") or "/app/data"
        self._file = read_env_file(os.path.join(self.data_dir, "env"))
        self._problems: list[str] = []
        # Values that are invalid but not fatal: reported in the log by main.py, never a 503
        self.ignored: list[str] = []
        get, c = self._get, self._conv

        # --- Immich ---
        self.immich_url = (get("IMMICH_URL") or "").rstrip("/")
        if self.immich_url.endswith("/api"):
            self.immich_url = self.immich_url[:-4]
        self.immich_api_key = get("IMMICH_API_KEY") or ""
        # Album name or id
        self.immich_album = get("IMMICH_ALBUM") or ""
        # Asset metadata key where 0.1.x stored the counters (imported once, see stats.py)
        self.metadata_key = get("METADATA_KEY") or "photoframe"

        # --- Frame access (HTTP Basic Auth) ---
        self.frame_user = get("FRAME_USER") or ""
        self.frame_password = get("FRAME_PASSWORD") or ""

        # --- Time ---
        # TIMEZONE rather than TZ: the platform may set TZ in the container
        self.timezone = c("TIMEZONE", "UTC", ZoneInfo)
        # CHANGE_TIME=HH:MM selects the daily change (the original behaviour, with the
        # X-OpenPaper-Sleep-Seconds header). Unset or invalid: a new photo at every pull.
        self.change_time = self._optional_time("CHANGE_TIME")
        # A slightly early wake-up (the ESP32 clock drifts) still counts as the new day
        self.early_tolerance_min = c("EARLY_TOLERANCE_MIN", "20", int)

        # --- Selection ---
        # Never shown photos taken less than N days ago come first, most recent first
        self.fresh_days = c("FRESH_DAYS", "30", float)
        # Half-life (days) of the recency bonus: a photo this old weighs half as much as today's
        self.recency_half_life_days = c("RECENCY_HALF_LIFE_DAYS", "60", float)
        # Minimum weight of old photos (0..1) so that they keep a chance
        self.recency_floor = c("RECENCY_FLOOR", "0.05", float)
        # Rotation window: the pick is made among photos shown fewer times than minimum + window
        self.rotation_window = c("ROTATION_WINDOW", "1.0", float)
        # Weight of a photo whose orientation does not match the frame
        self.orientation_mismatch_weight = c("ORIENTATION_MISMATCH_WEIGHT", "0.3", float)

        # --- Rendering ---
        # Panel assumed when the frame does not send X-OpenPaper-Display (previews): epd7 or epd13
        self.default_display = get("DEFAULT_DISPLAY") or "epd13"
        # Rotation (degrees, counter-clockwise) when the frame hangs the other way round
        self.rotate = c("ROTATE", "0", int)
        # Maximum share of the photo lost to cropping before switching to "contain" (margins)
        self.max_crop = c("MAX_CROP", "0.40", float)
        self.palette = get("PALETTE") or "calibrated"
        self.use_faces = c("USE_FACES", "true", _bool)

        # --- Misc ---
        self.log_level = (get("LOG_LEVEL") or "INFO").upper()

    def _get(self, name: str) -> str | None:
        value = os.environ.get(name)
        if value in (None, ""):
            value = self._file.get(name)
        return value if value not in (None, "") else None

    def _conv(self, name: str, default: str, conv):
        raw = self._get(name)
        if raw is not None:
            try:
                return conv(raw)
            except Exception:
                self._problems.append(f"invalid {name}={raw!r}")
        return conv(default)

    def _optional_time(self, name: str) -> time | None:
        """An HH:MM setting, or None when unset or invalid: an invalid value is collected in
        self.ignored (logged by main.py once logging is configured) and must not stop the app —
        an invalid CHANGE_TIME simply means "a new photo at every pull"."""
        raw = self._get(name)
        if raw is None:
            return None
        try:
            return time.fromisoformat(raw)
        except ValueError:
            self.ignored.append(f"invalid {name}={raw!r}: ignored")
            return None

    def check(self) -> list[str]:
        problems = list(self._problems)
        if not self.immich_url:
            problems.append("IMMICH_URL is missing")
        elif not self.immich_url.startswith(("http://", "https://")):
            problems.append("IMMICH_URL must start with https://")
        if not self.immich_api_key:
            problems.append("IMMICH_API_KEY is missing")
        if not self.immich_album:
            problems.append("IMMICH_ALBUM is missing")
        if self.frame_user and not self.frame_password:
            problems.append("FRAME_PASSWORD is missing (FRAME_USER is set)")
        if self.rotate not in (0, 90, 180, 270):
            problems.append("ROTATE must be 0, 90, 180 or 270")
        if self.default_display not in ("epd7", "epd13"):
            problems.append("DEFAULT_DISPLAY must be epd7 or epd13")
        if self.palette not in ("calibrated", "custom"):
            problems.append("PALETTE must be calibrated or custom")
        return problems


def _bool(value: str) -> bool:
    v = value.strip().lower()
    if v in ("1", "true", "yes", "on"):
        return True
    if v in ("0", "false", "no", "off"):
        return False
    raise ValueError(value)
