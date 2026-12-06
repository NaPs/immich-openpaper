"""Minimal Immich API client (API key, x-api-key header). Checked against Immich 3.4 and 4.0-rc.

API key permissions: album.read, asset.read, asset.view, asset.update, face.read, and
user.read (optional: used to leave out photos of other users, whose counters cannot be written).
"""
from __future__ import annotations

import asyncio
import logging
import re
from datetime import datetime, timezone

import httpx

from .render import FaceBox
from .selector import Candidate

log = logging.getLogger(__name__)

REQUIRED_PERMISSIONS = ("album.read", "asset.read", "asset.view", "asset.update", "face.read")
OPTIONAL_PERMISSIONS = ("user.read",)
_UUID = re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$", re.I)


class NotWritable(Exception):
    """Immich refuses to write to this asset (not its owner, or deleted asset)."""


def parse_dt(value: str | None) -> datetime | None:
    if not value:
        return None
    try:
        dt = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


def _int(value) -> int:
    try:
        return max(0, int(value))
    except (TypeError, ValueError):
        return 0


def _dimensions(asset: dict) -> tuple[int | None, int | None]:
    w, h = asset.get("width"), asset.get("height")  # already in display orientation
    if w and h:
        return w, h
    exif = asset.get("exifInfo") or {}
    w, h = exif.get("exifImageWidth"), exif.get("exifImageHeight")
    if w and h and str(exif.get("orientation")) in ("5", "6", "7", "8"):
        w, h = h, w
    return w, h


class Immich:
    def __init__(self, base_url: str, api_key: str, metadata_key: str):
        self.metadata_key = metadata_key
        self.http = httpx.AsyncClient(
            base_url=f"{base_url}/api",
            headers={"x-api-key": api_key, "Accept": "application/json"},
            timeout=httpx.Timeout(30.0, connect=10.0),
            follow_redirects=True,
        )

    async def close(self):
        await self.http.aclose()

    # ------------------------------------------------------------------ account

    async def permissions(self) -> list[str] | None:
        """Permissions of the API key (None if unknown)."""
        try:
            r = await self.http.get("/api-keys/me")
            r.raise_for_status()
            return list(r.json().get("permissions") or [])
        except Exception as exc:
            log.warning("cannot read the API key permissions: %s", exc)
            return None

    async def my_user_id(self) -> str | None:
        """User of the API key (None without the user.read permission)."""
        try:
            r = await self.http.get("/users/me")
            r.raise_for_status()
            return r.json()["id"]
        except Exception as exc:
            log.info("API key user unknown (%s): photos are not filtered by owner", exc)
            return None

    # ------------------------------------------------------------------ album

    async def album_id(self, name_or_id: str) -> str:
        if _UUID.match(name_or_id):
            return name_or_id
        r = await self.http.get("/albums")
        r.raise_for_status()
        for album in r.json():
            if name_or_id in (album["id"], album.get("albumName")):
                return album["id"]
        raise RuntimeError(f"Immich album not found: {name_or_id!r}")

    async def album_assets(self, album_id: str) -> list[dict]:
        """Photos of the album (no videos, nothing from the trash)."""
        try:
            assets = await self._search(album_id)
        except httpx.HTTPStatusError as exc:
            if exc.response.status_code != 400:
                raise
            # Immich < 3.2 rejects the "filter/cursor" shape
            log.info("Immich 3.2+ search rejected (%s), using the legacy shape", exc.response.text[:200])
            assets = await self._search_legacy(album_id)
        return [a for a in assets if a.get("type") == "IMAGE" and not a.get("isTrashed")]

    async def _search(self, album_id: str) -> list[dict]:
        """POST /search/metadata with filter/cursor (Immich 3.2 and later)."""
        assets, cursor = [], None
        while True:
            body = {"filter": {"albumIds": {"any": [album_id]}, "type": {"eq": "IMAGE"}},
                    "withExif": True, "size": 1000}
            if cursor:
                body["cursor"] = cursor
            r = await self.http.post("/search/metadata", json=body)
            r.raise_for_status()
            block = r.json()["assets"]
            assets += block["items"]
            cursor = block.get("nextCursor")
            if not cursor:
                return assets

    async def _search_legacy(self, album_id: str) -> list[dict]:
        """Immich < 3.2: flat fields and page-based pagination."""
        assets, page = [], 1
        while page:
            r = await self.http.post("/search/metadata", json={
                "albumIds": [album_id], "type": "IMAGE", "withExif": True, "page": page, "size": 1000,
            })
            r.raise_for_status()
            block = r.json()["assets"]
            assets += block["items"]
            page = int(block["nextPage"]) if block.get("nextPage") else None
        return assets

    # ------------------------------------------------------------------ counters

    async def get_stats(self, asset_id: str) -> dict:
        r = await self.http.get(f"/assets/{asset_id}/metadata")
        r.raise_for_status()
        for item in r.json():
            if item.get("key") == self.metadata_key and isinstance(item.get("value"), dict):
                return item["value"]
        return {}

    async def put_stats(self, asset_id: str, value: dict) -> None:
        r = await self.http.put(f"/assets/{asset_id}/metadata",
                                json={"items": [{"key": self.metadata_key, "value": value}]})
        if r.status_code == 400 and "access" in r.text:
            # "Not found or no asset.update access": photo of another user, or deleted
            raise NotWritable(r.text[:200])
        r.raise_for_status()

    async def bump(self, asset_id: str, *, shown: int = 0, skipped: int = 0,
                   when: datetime | None = None) -> dict:
        stats = dict(await self.get_stats(asset_id))
        stats["shown"] = _int(stats.get("shown")) + shown
        stats["skipped"] = _int(stats.get("skipped")) + skipped
        if when is not None:
            stats["lastShown"] = when.astimezone(timezone.utc).isoformat(timespec="seconds")
        await self.put_stats(asset_id, stats)
        return stats

    async def candidates(self, album: str) -> list[Candidate]:
        album_id = await self.album_id(album)
        assets = await self.album_assets(album_id)
        sem = asyncio.Semaphore(8)

        async def one(a: dict) -> Candidate:
            async with sem:
                stats = await self.get_stats(a["id"])
            w, h = _dimensions(a)
            taken = (parse_dt((a.get("exifInfo") or {}).get("dateTimeOriginal"))
                     or parse_dt(a.get("fileCreatedAt"))
                     or datetime.now(timezone.utc))
            return Candidate(
                id=a["id"], taken_at=taken, owner_id=a.get("ownerId"),
                shown=_int(stats.get("shown")), skipped=_int(stats.get("skipped")),
                last_shown=parse_dt(stats.get("lastShown")), width=w, height=h,
            )

        return list(await asyncio.gather(*(one(a) for a in assets)))

    # ------------------------------------------------------------------ images

    async def image(self, asset_id: str) -> bytes:
        """Immich preview JPEG, including edits made in Immich.

        "preview" is 1440 px on its shorter side (Immich default): enough for both panels.
        "fullsize" would return the original (unedited, often HEIC or very large, needs
        asset.download) or, when not generated, this same preview.
        """
        r = await self.http.get(f"/assets/{asset_id}/thumbnail", params={"size": "preview", "edited": "true"})
        r.raise_for_status()
        return r.content

    async def faces(self, asset_id: str) -> list[FaceBox]:
        """Faces, in the coordinates of the edited image (same as the preview)."""
        try:
            r = await self.http.get("/faces", params={"id": asset_id})
            r.raise_for_status()
            boxes = []
            for f in r.json():
                iw, ih = f.get("imageWidth") or 0, f.get("imageHeight") or 0
                if iw and ih:
                    boxes.append(FaceBox(f["boundingBoxX1"] / iw, f["boundingBoxY1"] / ih,
                                         f["boundingBoxX2"] / iw, f["boundingBoxY2"] / ih))
            return boxes
        except Exception as exc:  # face-aware cropping is a bonus
            log.debug("no faces for %s: %s", asset_id, exc)
            return []
