"""Minimal Immich API client (API key, x-api-key header). Checked against Immich 3.4 and 4.0-rc.

API key permissions (read only): album.read, asset.read, asset.view, face.read.

IMMICH_ALBUM=FAVORITES (the sentinel below, exact and upper case) serves only the photos
marked as favorite in Immich: the search asks for the favorites, and isFavorite is checked
again in the answer — the filter alone is an optimisation, the check is the guarantee.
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

REQUIRED_PERMISSIONS = ("album.read", "asset.read", "asset.view", "face.read")
# IMMICH_ALBUM sentinel: only photos marked as favorite (exact, upper case — an album
# named "favorites" keeps working, and an album named "FAVORITES" can be picked by its id)
FAVORITES = "FAVORITES"
_UUID = re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$", re.I)


def parse_dt(value: str | None) -> datetime | None:
    if not value:
        return None
    try:
        dt = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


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
            assets = await self._search({"albumIds": {"any": [album_id]}})
        except httpx.HTTPStatusError as exc:
            if exc.response.status_code != 400:
                raise
            # Immich < 3.2 rejects the "filter/cursor" shape
            log.info("Immich 3.2+ search rejected (%s), using the legacy shape", exc.response.text[:200])
            assets = await self._search_legacy({"albumIds": [album_id]})
        return [a for a in assets if a.get("type") == "IMAGE" and not a.get("isTrashed")]

    async def favorite_assets(self) -> list[dict]:
        """Photos marked as favorite in Immich (IMMICH_ALBUM=FAVORITES): no videos, nothing from
        the trash. The favorites filter is asked of the server — an optimisation, a server that
        ignores it only costs a longer search; isFavorite is checked again in the answer, which
        is the guarantee."""
        try:
            assets = await self._search({"isFavorite": {"eq": True}})
        except httpx.HTTPStatusError as exc:
            if exc.response.status_code != 400:
                raise
            # Immich < 3.2 rejects the "filter/cursor" shape
            log.info("Immich 3.2+ search rejected (%s), using the legacy shape", exc.response.text[:200])
            try:
                assets = await self._search_legacy({"isFavorite": True})
            except httpx.HTTPStatusError as exc:
                if exc.response.status_code != 400:
                    raise
                # neither shape knows the favorites filter: search the library, the check below
                # keeps only the favorites
                log.info("the favorites filter is rejected (%s), searching the whole library",
                         exc.response.text[:200])
                assets = await self._search_legacy({})
        return [a for a in assets if a.get("type") == "IMAGE" and not a.get("isTrashed")
                and a.get("isFavorite")]

    async def _search(self, filters: dict) -> list[dict]:
        """POST /search/metadata with filter/cursor (Immich 3.2 and later)."""
        assets, cursor = [], None
        while True:
            body = {"filter": {"type": {"eq": "IMAGE"}, **filters}, "withExif": True, "size": 1000}
            if cursor:
                body["cursor"] = cursor
            r = await self.http.post("/search/metadata", json=body)
            r.raise_for_status()
            block = r.json()["assets"]
            assets += block["items"]
            cursor = block.get("nextCursor")
            if not cursor:
                return assets

    async def _search_legacy(self, extra: dict) -> list[dict]:
        """Immich < 3.2: flat fields and page-based pagination."""
        assets, page = [], 1
        while page:
            r = await self.http.post("/search/metadata", json={
                "type": "IMAGE", "withExif": True, "page": page, "size": 1000, **extra,
            })
            r.raise_for_status()
            block = r.json()["assets"]
            assets += block["items"]
            page = int(block["nextPage"]) if block.get("nextPage") else None
        return assets

    # ------------------------------------------------------------------ candidates

    async def candidates(self, album: str) -> list[Candidate]:
        """Photos of the album — or of the favorites, for the FAVORITES sentinel — without their
        counters (kept locally, see stats.py)."""
        if album == FAVORITES:
            assets = await self.favorite_assets()
            if not assets:
                log.warning("IMMICH_ALBUM=FAVORITES: no photo is marked as favorite in Immich")
        else:
            album_id = await self.album_id(album)
            assets = await self.album_assets(album_id)
        out = []
        for a in assets:
            w, h = _dimensions(a)
            taken = (parse_dt((a.get("exifInfo") or {}).get("dateTimeOriginal"))
                     or parse_dt(a.get("fileCreatedAt"))
                     or datetime.now(timezone.utc))
            out.append(Candidate(id=a["id"], taken_at=taken, width=w, height=h))
        return out

    async def legacy_counters(self, asset_ids: list[str]) -> dict[str, dict]:
        """Counters stored in the asset metadata by 0.1.x (read once, at the first start of 0.2)."""
        sem = asyncio.Semaphore(8)

        async def one(asset_id: str) -> tuple[str, dict | None]:
            async with sem:
                r = await self.http.get(f"/assets/{asset_id}/metadata")
            if r.status_code in (400, 404):  # deleted in the meantime
                return asset_id, None
            r.raise_for_status()
            for item in r.json():
                if item.get("key") == self.metadata_key and isinstance(item.get("value"), dict):
                    return asset_id, item["value"]
            return asset_id, None

        found = await asyncio.gather(*(one(i) for i in asset_ids))
        return {i: v for i, v in found if v}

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
