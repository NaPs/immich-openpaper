"""Display counters of the photos, kept in DATA_DIR/stats.json.

Immich only lets the owner of a photo write its metadata, so the counters of the photos
of other album members (shared album, partner sharing) cannot live in Immich. They are
all kept here instead, for every photo, in one small JSON file:

  {"version": 1, "legacyImported": true,
   "assets": {"<asset id>": {"shown": 3, "skipped": 1, "lastShown": "<ISO 8601>"}}}

Unlike cache/, this file is state: it is part of the app backups. Losing it is not
fatal, the rotation simply starts again from zero.
"""
from __future__ import annotations

import json
import logging
import os
import time
from datetime import datetime, timezone

log = logging.getLogger(__name__)


def _count(value) -> int:
    try:
        return max(0, int(value))
    except (TypeError, ValueError):
        return 0


class StatsStore:
    def __init__(self, path: str):
        self.path = path
        self.assets: dict[str, dict] = {}
        # Have the counters stored in the Immich metadata by 0.1.x been taken over?
        self.legacy_imported = False
        self._load()

    def _load(self) -> None:
        try:
            with open(self.path, encoding="utf-8") as f:
                data = json.load(f)
            assets = data["assets"]
            if not isinstance(assets, dict):
                raise ValueError("'assets' is not an object")
        except FileNotFoundError:
            return
        except (OSError, ValueError, KeyError, TypeError) as exc:
            # Keep the damaged file for a human, and start again from zero
            bad = f"{self.path}.bad-{int(time.time())}"
            log.error("unreadable counters file %s (%s): moved to %s, counters start again from zero",
                      self.path, exc, bad)
            try:
                os.replace(self.path, bad)
            except OSError:
                pass
            return
        self.assets = {k: v for k, v in assets.items() if isinstance(k, str) and isinstance(v, dict)}
        self.legacy_imported = bool(data.get("legacyImported"))

    def save(self) -> None:
        """Atomic write (temporary file + rename), flushed to disk: the frame runs for months."""
        data = json.dumps({"version": 1, "legacyImported": self.legacy_imported, "assets": self.assets},
                          separators=(",", ":"), sort_keys=True)
        tmp = self.path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            f.write(data)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, self.path)

    def get(self, asset_id: str) -> tuple[int, int, datetime | None]:
        """(shown, skipped, last shown)."""
        s = self.assets.get(asset_id) or {}
        last = None
        if s.get("lastShown"):
            try:
                last = datetime.fromisoformat(s["lastShown"])
                if last.tzinfo is None:
                    last = last.replace(tzinfo=timezone.utc)
            except (TypeError, ValueError):
                pass
        return _count(s.get("shown")), _count(s.get("skipped")), last

    def record(self, asset_id: str, *, shown: int = 0, skipped: int = 0, when: datetime | None = None) -> None:
        s = self.assets.setdefault(asset_id, {})
        s["shown"] = _count(s.get("shown")) + shown
        s["skipped"] = _count(s.get("skipped")) + skipped
        if when is not None:
            s["lastShown"] = when.astimezone(timezone.utc).isoformat(timespec="seconds")

    def merge_imported(self, asset_id: str, value: dict) -> None:
        """Add the counters read from the Immich metadata of 0.1.x (to those recorded since the update)."""
        when = None
        if isinstance(value.get("lastShown"), str):
            try:
                when = datetime.fromisoformat(value["lastShown"].replace("Z", "+00:00"))
            except ValueError:
                pass
        if when is not None and when.tzinfo is None:
            when = when.replace(tzinfo=timezone.utc)
        _, _, last = self.get(asset_id)
        if last is not None and when is not None and last > when:
            when = None  # keep the more recent date already recorded
        self.record(asset_id, shown=_count(value.get("shown")), skipped=_count(value.get("skipped")), when=when)
