"""HTTP endpoints.

  GET /frame.bmp              image for the frame (its "Download URL")
  GET /status                 status: current photo, buffer, frame telemetry
  GET /preview/current.png    simulated preview (real colours of the panel)
  GET /preview/next.png
  GET /preview/asset/{id}.png on-the-fly render of any photo (for tuning)
  GET /healthz                health check (no authentication)
"""
from __future__ import annotations

import logging
import os
import re
import secrets
import time
from contextlib import asynccontextmanager

import httpx
from fastapi import Depends, FastAPI, HTTPException, Request, Response
from fastapi.security import HTTPBasic, HTTPBasicCredentials

from .config import Config
from .immich import FAVORITES, Immich
from .render import DISPLAY_SIZES, simulate_png
from .service import FrameService

cfg = Config()
os.environ["TZ"] = str(cfg.timezone)  # local time in the logs
time.tzset()
logging.basicConfig(level=cfg.log_level if cfg.log_level in logging.getLevelNamesMapping() else "INFO",
                    format="%(asctime)s %(levelname)s %(name)s: %(message)s")
logging.getLogger("httpx").setLevel(logging.WARNING)  # otherwise one line per Immich request
log = logging.getLogger("immich-openpaper")
for message in cfg.ignored:  # invalid but not fatal (e.g. CHANGE_TIME=25:00): logged, never a 503
    log.warning(message)
UUID = re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$", re.I)
# Public URL of the app: set by Cloudron, or by hand elsewhere (only used in messages)
PUBLIC_URL = (os.environ.get("PUBLIC_URL") or os.environ.get("CLOUDRON_APP_ORIGIN") or "").rstrip("/")


@asynccontextmanager
async def lifespan(app: FastAPI):
    problems = cfg.check()
    if problems:
        # Start anyway (health check OK) so that the configuration can be fixed from the platform
        log.error("incomplete configuration: %s", "; ".join(problems))
        app.state.service = None
        yield
        return
    if not cfg.frame_user:
        log.warning("FRAME_USER/FRAME_PASSWORD not set: access is not protected")
    immich = Immich(cfg.immich_url, cfg.immich_api_key, cfg.metadata_key)
    svc = app.state.service = FrameService(cfg, immich)
    if cfg.immich_album == FAVORITES:
        log.info("serving: the photos marked as favorite in Immich")
    else:
        log.info("serving: album %r", cfg.immich_album)
    if cfg.change_time is not None:
        log.info("photo changes every day at %s (%s)", cfg.change_time.strftime("%H:%M"), cfg.timezone)
    else:
        log.info("a new photo at every pull of the frame (time zone %s)", cfg.timezone)
    if PUBLIC_URL:
        log.info("frame download URL: %s/frame.bmp", PUBLIC_URL)
    svc.kick(svc.current.display if svc.current else cfg.default_display)
    yield
    await svc.close()
    await immich.close()


app = FastAPI(title="immich-openpaper", lifespan=lifespan, docs_url=None, redoc_url=None, openapi_url=None)
basic = HTTPBasic(auto_error=False)


def auth(credentials: HTTPBasicCredentials | None = Depends(basic)) -> None:
    if not cfg.frame_user:
        return
    ok = credentials is not None and \
        secrets.compare_digest(credentials.username.encode(), cfg.frame_user.encode()) and \
        secrets.compare_digest(credentials.password.encode(), cfg.frame_password.encode())
    if not ok:
        if credentials is not None:
            log.warning("credentials rejected (user %r)", credentials.username)
        raise HTTPException(401, headers={"WWW-Authenticate": 'Basic realm="immich-openpaper"'})


def service(request: Request) -> FrameService:
    svc = request.app.state.service
    if svc is None:
        raise HTTPException(503, "incomplete configuration: " + "; ".join(cfg.check()))
    return svc


@app.get("/healthz")
async def healthz():
    return {"ok": True}


@app.get("/frame.bmp", dependencies=[Depends(auth)])
async def frame(request: Request):
    reply = await service(request).handle_frame(dict(request.headers))
    return Response(reply.body, status_code=reply.status, headers=reply.headers or {},
                    media_type="image/bmp" if reply.status == 200 else None)


@app.get("/status", dependencies=[Depends(auth)])
async def status(request: Request):
    data = service(request).status()
    if PUBLIC_URL:
        data["frameUrl"] = f"{PUBLIC_URL}/frame.bmp"
    return data


@app.get("/preview/{which}.png", dependencies=[Depends(auth)])
async def preview(which: str, request: Request):
    svc = service(request)
    if which not in ("current", "next"):
        raise HTTPException(404)
    bmp = svc._read_bmp(which)
    if bmp is None:
        raise HTTPException(404, "no image yet")
    return Response(simulate_png(bmp, cfg.palette), media_type="image/png")


@app.get("/preview/asset/{asset_id}.png", dependencies=[Depends(auth)])
async def preview_asset(asset_id: str, request: Request, display: str | None = None, format: str = "png"):
    display = display or cfg.default_display
    if display not in DISPLAY_SIZES:
        raise HTTPException(400, "display must be epd7 or epd13")
    if not UUID.match(asset_id):
        raise HTTPException(404, "invalid asset id")
    try:
        bmp = await service(request).render_asset(asset_id, display)
    except httpx.HTTPStatusError as exc:
        raise HTTPException(502, f"Immich: HTTP {exc.response.status_code} {exc.response.text[:200]}") from exc
    if format == "bmp":
        return Response(bmp, media_type="image/bmp")
    return Response(simulate_png(bmp, cfg.palette), media_type="image/png")
