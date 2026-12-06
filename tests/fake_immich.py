"""Minimal fake Immich server, true to the behaviour checked in the Immich 3.4 / 4.0-rc sources."""
from __future__ import annotations

import asyncio
import io
from datetime import datetime, timedelta, timezone

from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import JSONResponse, Response
from PIL import Image

ME = "aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa"
PARTNER = "bbbbbbbb-bbbb-4bbb-8bbb-bbbbbbbbbbbb"
ALBUM_ID = "11111111-1111-4111-8111-111111111111"


def make_app(photos: list[tuple], permissions: list[str] | None = None) -> FastAPI:
    """photos: (id, date taken, JPEG[, owner])."""
    app = FastAPI()
    meta: dict[str, dict[str, dict]] = {}
    st = app.state
    st.meta = meta
    st.photos = list(photos)
    st.calls = []
    st.search_shapes = []
    st.down = False          # Immich unavailable (502)
    st.delay = 0.0           # latency added to every request
    st.permissions = permissions if permissions is not None else ["all"]

    def owner(p):
        return p[3] if len(p) > 3 else ME

    def asset(p):
        pid, taken, data = p[:3]
        try:
            w, h = Image.open(io.BytesIO(data)).size
        except Exception:  # corrupt file: Immich has no dimensions either
            w, h = None, None
        return {"id": pid, "type": "IMAGE", "isTrashed": False, "width": w, "height": h, "ownerId": owner(p),
                "fileCreatedAt": taken.isoformat().replace("+00:00", "Z"),
                "exifInfo": {"dateTimeOriginal": taken.isoformat()}}

    def find(aid):
        for p in st.photos:
            if p[0] == aid:
                return p
        return None

    def no_access(perm):
        return JSONResponse({"message": f"Not found or no {perm} access", "statusCode": 400}, status_code=400)

    @app.middleware("http")
    async def record(request: Request, call_next):
        st.calls.append(f"{request.method} {request.url.path}?{request.url.query}")
        if st.delay:
            await asyncio.sleep(st.delay)
        if st.down:
            return Response(status_code=502)
        if request.headers.get("x-api-key") != "secret":
            return Response(status_code=401)
        return await call_next(request)

    @app.get("/api/api-keys/me")
    def key():
        return {"id": "k", "name": "frame", "permissions": st.permissions}

    @app.get("/api/users/me")
    def me():
        if "all" not in st.permissions and "user.read" not in st.permissions:
            return JSONResponse({"message": "Missing required permission: user.read"}, status_code=403)
        return {"id": ME, "name": "me"}

    @app.get("/api/albums")
    def albums():
        return [{"id": ALBUM_ID, "albumName": "Frame"}]

    @app.post("/api/search/metadata")
    async def search(request: Request):
        body = await request.json()
        st.search_shapes.append("v3" if "filter" in body else "legacy")
        size = body.get("size", 250)
        assert "filter" in body and "page" not in body and "albumIds" not in body, body
        assert body["filter"] == {"albumIds": {"any": [ALBUM_ID]}, "type": {"eq": "IMAGE"}}, body
        page = int(body.get("cursor") or 1)
        items = [asset(p) for p in st.photos][(page - 1) * size: page * size]
        more = str(page + 1) if page * size < len(st.photos) else None
        return {"albums": {"total": 0, "count": 0, "items": [], "facets": []},
                "assets": {"total": len(items), "count": len(items), "items": items, "facets": [],
                           "nextPage": None, "nextCursor": more}}

    @app.get("/api/assets/{aid}/metadata")
    def get_meta(aid: str):
        if not find(aid):
            return no_access("asset.read")
        return [{"key": k, "value": v, "updatedAt": "2026-01-01T00:00:00Z"} for k, v in meta.get(aid, {}).items()]

    @app.put("/api/assets/{aid}/metadata")
    async def put_meta(aid: str, request: Request):
        p = find(aid)
        if not p or owner(p) != ME:  # asset.update: owner only
            return no_access("asset.update")
        for item in (await request.json())["items"]:
            assert isinstance(item["value"], dict)
            meta.setdefault(aid, {})[item["key"]] = item["value"]
        return get_meta(aid)

    @app.get("/api/assets/{aid}/thumbnail")
    def thumb(aid: str, size: str = "thumbnail", edited: str = "false"):
        assert size == "preview" and edited == "true", (size, edited)
        p = find(aid)
        if not p:
            raise HTTPException(400)
        return Response(p[2], media_type="image/jpeg")

    @app.get("/api/faces")
    def faces(id: str):
        return []

    return app


def sample_photos(paths: list[str], start: datetime | None = None) -> list[tuple[str, datetime, bytes]]:
    start = start or datetime(2026, 12, 1, 12, tzinfo=timezone.utc)
    out = []
    for i, p in enumerate(paths):
        img = Image.open(p).convert("RGB")
        img.thumbnail((1920, 1920))
        buf = io.BytesIO()
        img.save(buf, "JPEG", quality=85)
        out.append((f"00000000-0000-4000-8000-{i:012d}", start - timedelta(days=30 * i), buf.getvalue()))
    return out
