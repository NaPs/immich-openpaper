"""End-to-end scenarios against the fake Immich. Run: python -m tests.test_e2e"""
from __future__ import annotations

import asyncio
import glob
import io
import json
import os
import shutil
import tempfile
import time
from contextlib import asynccontextmanager
from datetime import datetime, timedelta, timezone

import httpx
import numpy as np
from PIL import Image, ImageCms

from app import service as service_module
from app.config import Config
from app.immich import Immich
from app.render import RenderOptions, decode_bmp4, render
from app.service import FrameService, parse_etag
from app.stats import StatsStore
from tests.fake_immich import PARTNER, make_app, sample_photos

service_module.INLINE_WAIT_SECONDS = 3.0   # faster tests (still generous for a cold first render)
service_module.RETRY_SECONDS = 2

ENV_KEYS = ("IMMICH_URL", "IMMICH_API_KEY", "IMMICH_ALBUM", "FRAME_USER", "FRAME_PASSWORD",
            "TIMEZONE", "DATA_DIR", "DEFAULT_DISPLAY", "PALETTE", "CHANGE_TIME", "EARLY_TOLERANCE_MIN")


def samples(n: int = 4) -> list[str]:
    found = sorted(glob.glob(os.environ.get("SAMPLES_GLOB", "")))[:6]
    if found:
        return found
    out, d = [], tempfile.mkdtemp()
    for i in range(n):  # synthetic images: coloured gradients
        y, x = np.mgrid[0:600, 0:900]
        rgb = np.stack([(x * (i + 1)) % 256, y % 256, (x + y + 60 * i) % 256], axis=2).astype("uint8")
        path = os.path.join(d, f"{i}.jpg")
        Image.fromarray(rgb).save(path)
        out.append(path)
    return out


class ClockService(FrameService):
    clock: datetime

    def now(self):
        return self.clock


def build(tmp: str, fake, **env) -> ClockService:
    for k in ENV_KEYS:
        os.environ.pop(k, None)
    os.environ.update({"IMMICH_URL": "http://immich", "IMMICH_API_KEY": "secret", "IMMICH_ALBUM": "Frame",
                       "DATA_DIR": tmp, "DEFAULT_DISPLAY": "epd13",
                       "TIMEZONE": "Europe/Paris", **env})
    cfg = Config()
    assert not cfg.check(), cfg.check()
    im = Immich(cfg.immich_url, cfg.immich_api_key, cfg.metadata_key)
    im.http = httpx.AsyncClient(transport=httpx.ASGITransport(app=fake), base_url="http://immich/api",
                                headers={"x-api-key": "secret"})
    svc = ClockService(cfg, im)
    svc.clock = datetime(2026, 12, 6, 9, 40, tzinfo=cfg.timezone)
    return svc


def frame_headers(wake="timer", etag=None):
    h = {"X-OpenPaper-Display": "epd13", "X-OpenPaper-Wakeup": wake, "X-OpenPaper-Battery-Millivolts": "5100"}
    if etag:
        h["If-None-Match"] = etag
    return h


async def settle(svc):
    for _ in range(100):
        if svc._bg is None or svc._bg.done():
            return
        await asyncio.wait({svc._bg}, timeout=0.2)
    raise AssertionError("the background task does not finish")


def asset_of(reply) -> str:
    return parse_etag(reply.headers["ETag"])[0]


def shown(svc, asset_id: str) -> int:
    """Times shown, as saved on disk."""
    return StatsStore(svc.stats.path).get(asset_id)[0]


def assert_read_only(fake):
    writes = [c for c in fake.state.calls if not c.startswith(("GET ", "POST /api/search/metadata"))]
    assert not writes, f"the app must not write to Immich: {writes}"


# ----------------------------------------------------------------------------- main scenario

async def scenario_main():
    tmp = tempfile.mkdtemp()
    fake = make_app(sample_photos(samples()))
    svc = build(tmp, fake)

    # 1. first contact: no image anywhere; the start-up buffer is awaited
    svc.kick("epd13")
    r = await svc.handle_frame(frame_headers("reset"))
    assert r.status == 200 and len(r.body) == 960118, r.status
    # Firmware 0.1.41: with its stored validator empty (picture sent over Bluetooth, error message),
    # a 200 without Last-Modified is taken for "not modified" and never drawn
    assert r.headers.get("Last-Modified", "").endswith(" GMT"), r.headers
    # The server does not tell the frame when to come back any more: the wake-up interval
    # configured on the frame is the only one that counts
    assert "X-OpenPaper-Sleep-Seconds" not in r.headers, r.headers
    etag = r.headers["ETag"]
    first = parse_etag(etag)[0]
    await settle(svc)
    assert shown(svc, first) == 1
    assert svc.next is not None and svc.next.asset_id != first, "the buffer must be ready and different"
    print("1. first display:", first[-4:])

    # 2. every pull gets a new photo, whatever the frame sends back (its ETag is only information)
    svc.clock += timedelta(hours=3)
    r = await svc.handle_frame(frame_headers("timer", etag))
    assert r.status == 200 and asset_of(r) != first, r.status
    assert "X-OpenPaper-Sleep-Seconds" not in r.headers, r.headers
    etag = r.headers["ETag"]
    second = asset_of(r)
    await settle(svc)
    assert shown(svc, second) == 1
    print("2. next pull (ETag sent back): a new photo", second[-4:])

    # 2b. the frame lost its image (error message shown, no If-None-Match): a new photo as well
    os.remove(os.path.join(tmp, "cache", "current.bmp"))
    r = await svc.handle_frame(frame_headers("timer"))
    assert r.status == 200 and asset_of(r) != second, r.status
    etag = r.headers["ETag"]
    await settle(svc)
    print("2b. frame without an image: a new photo (200)")

    # 3. rotation over 21 pulls: the least shown photos come first, no photo twice in a row
    order = []
    for _ in range(21):
        r = await svc.handle_frame(frame_headers("timer", etag))
        assert r.status == 200, r.status
        etag = r.headers["ETag"]
        order.append(asset_of(r)[-2:])
        await settle(svc)
    stats = {p[0][-2:]: shown(svc, p[0]) for p in fake.state.photos}
    print("3. order over 21 pulls:", " ".join(order))
    print("   times shown:", dict(sorted(stats.items())))
    assert max(stats.values()) - min(stats.values()) <= 1, "unbalanced rotation"
    assert all(a != b for a, b in zip(order, order[1:], strict=False)), "the same photo twice in a row"

    # 4. cache lost (counters kept): everything is computed again, the frame's ETag is the reference
    await svc.close()
    shutil.rmtree(os.path.join(tmp, "cache"))
    svc = build(tmp, fake)
    r = await svc.handle_frame(frame_headers("timer", etag))
    assert r.status == 200 and asset_of(r) != parse_etag(etag)[0], r.status
    print("4. cache lost: the photo is rendered again (200)")
    await settle(svc)

    codes = decode_bmp4(r.body)
    assert codes.shape == (1600, 1200) and set(codes.flatten().tolist()) <= {0, 1, 2, 3, 5, 6}
    print("4. 1200x1600 BMP (13\"), valid colour codes")
    assert set(fake.state.search_shapes) == {"v3"}, fake.state.search_shapes
    print("5. Immich search in the 3.2+ shape (filter/cursor), previews with size=preview&edited=true")
    assert_read_only(fake)
    print("6. nothing written to Immich: the counters live in stats.json")
    await svc.close()


# ----------------------------------------------------------------------------- regressions

async def scenario_button():
    """Every pull gets a new photo, whatever its wake-up reason: timer, button, new batteries…"""
    fake = make_app(sample_photos(samples()))
    svc = build(tempfile.mkdtemp(), fake)
    svc.kick("epd13")
    r = await svc.handle_frame(frame_headers("reset"))
    etag = r.headers["ETag"]
    seen = [asset_of(r)]
    await settle(svc)
    for _ in range(3):  # presses, each once the buffer is ready
        r = await svc.handle_frame(frame_headers("button", etag))
        assert r.status == 200 and asset_of(r) != parse_etag(etag)[0], r.status
        assert "X-OpenPaper-Sleep-Seconds" not in r.headers, r.headers
        etag = r.headers["ETag"]
        seen.append(asset_of(r))
        await settle(svc)
    assert sorted(seen) == sorted(p[0] for p in fake.state.photos), f"no back and forth between photos: {seen}"
    assert all(shown(svc, a) == 1 for a in seen)

    # two pulls in a row, the second before the buffer is ready: a photo, never an error
    r = await svc.handle_frame(frame_headers("button", etag))
    etag = r.headers["ETag"]
    r = await svc.handle_frame(frame_headers("button", etag))
    assert r.status in (200, 304), r.status
    etag = r.headers["ETag"]
    await settle(svc)
    assert svc.next and svc.next.asset_id != svc.current.asset_id, (svc.next, svc.current)

    # after a power loss the frame may not send its ETag any more: a new photo as well
    r = await svc.handle_frame(frame_headers("button"))
    assert r.status == 200 and asset_of(r) != parse_etag(etag)[0]
    etag = r.headers["ETag"]
    await settle(svc)
    print("R1. every pull (button, new batteries, no ETag): a new photo, counted as shown; "
          "pulls in a row never give an error")
    await svc.close()


async def scenario_single_photo():
    """Single-photo album: there is no new photo to serve, the frame keeps the one it shows."""
    fake = make_app(sample_photos(samples(1))[:1])
    svc = build(tempfile.mkdtemp(), fake)
    svc.kick("epd13")
    r = await svc.handle_frame(frame_headers("reset"))
    assert r.status == 200
    etag = r.headers["ETag"]
    await settle(svc)
    for wake in ("button", "timer"):
        r = await svc.handle_frame(frame_headers(wake, etag))
        assert r.status == 304 and r.headers["ETag"] == etag, f"{wake}: single photo: the frame keeps it"
    # the frame lost its image: it gets the photo back
    r = await svc.handle_frame(frame_headers("timer"))
    assert r.status == 200 and asset_of(r) == parse_etag(etag)[0]
    etag = r.headers["ETag"]
    # days later, same story: there is no daily change any more
    svc.clock += timedelta(days=2)
    r = await svc.handle_frame(frame_headers("timer", etag))
    assert r.status == 304
    print("R2. single-photo album: the frame keeps its photo (304), gets it back when it lost it")
    await svc.close()


async def scenario_partner_photos():
    """Shared album: the photos of other users take part in the rotation like the others."""
    # Dates relative to now: the "most recent photo" must still be inside the FRESH_DAYS window
    # for the first-pull assertion below — a fixed date would age out of it (it did: 2026-12-31)
    photos = sample_photos(samples(), start=datetime.now(timezone.utc))
    # the most recent one belongs to another user: picked first (new photo rule)
    photos[0] = (*photos[0], PARTNER)
    read_only = ["album.read", "asset.read", "asset.view", "face.read"]
    fake = make_app(photos, permissions=read_only)
    svc = build(tempfile.mkdtemp(), fake)
    svc.kick("epd13")
    r = await svc.handle_frame(frame_headers("reset"))
    etag = r.headers["ETag"]
    seen = [asset_of(r)]
    await settle(svc)
    for _ in range(3):  # the whole album goes by in 3 more pulls (the 4th would be a draw again)
        r = await svc.handle_frame(frame_headers("timer", etag))
        assert r.status == 200
        etag = r.headers["ETag"]
        seen.append(asset_of(r))
        await settle(svc)
    assert seen[0] == photos[0][0], "the most recent photo, of another user, comes first"
    assert sorted(seen) == sorted(p[0] for p in photos), seen
    assert shown(svc, photos[0][0]) == seen.count(photos[0][0])
    assert svc.permission_problems == [] and not svc.status()["warnings"]
    assert_read_only(fake)
    print("R3. shared album: photos of another user in the rotation, read-only API key is enough")
    await svc.close()


async def scenario_favorites():
    """IMMICH_ALBUM=FAVORITES (exact, upper case): only photos marked as favorite are served."""
    photos = sample_photos(samples())
    fake = make_app(photos)
    fake.state.favorites = {photos[0][0], photos[2][0]}
    svc = build(tempfile.mkdtemp(), fake, IMMICH_ALBUM="FAVORITES")
    svc.kick("epd13")
    r = await svc.handle_frame(frame_headers("reset"))
    assert r.status == 200 and asset_of(r) in fake.state.favorites, r.status
    etag = r.headers["ETag"]
    seen = [asset_of(r)]
    await settle(svc)
    for _ in range(3):  # the two favorites go by, the non-favorites never appear
        r = await svc.handle_frame(frame_headers("timer", etag))
        assert r.status == 200 and asset_of(r) in fake.state.favorites, r.status
        etag = r.headers["ETag"]
        seen.append(asset_of(r))
        await settle(svc)
    assert set(seen) == fake.state.favorites, f"the rotation must stay inside the favorites: {seen}"
    assert all(shown(svc, p[0]) == 0 for p in photos if p[0] not in fake.state.favorites), "non-favorite shown"
    # the sentinel is not looked up as an album name
    assert not [c for c in fake.state.calls if "/api/albums" in c], fake.state.calls
    await svc.close()
    print("F1. IMMICH_ALBUM=FAVORITES: only favorites served and counted, no album lookup")

    # case matters: "favorites" (lower case) is an album name, not the sentinel
    fake2 = make_app(photos)
    svc2 = build(tempfile.mkdtemp(), fake2, IMMICH_ALBUM="favorites")
    try:
        await svc2.candidates(fresh=True)
        raise AssertionError("lower case must not be the sentinel")
    except RuntimeError as exc:
        assert "not found" in str(exc), exc
    assert [c for c in fake2.state.calls if "/api/albums" in c], "the album must be looked up"
    await svc2.close()
    print("F2. \"favorites\" (lower case) stays an album name: looked up, not the sentinel")

    # a single favorite behaves like a single-photo album: the frame keeps it (304)
    fake3 = make_app(photos)
    fake3.state.favorites = {photos[1][0]}
    svc3 = build(tempfile.mkdtemp(), fake3, IMMICH_ALBUM="FAVORITES")
    svc3.kick("epd13")
    r = await svc3.handle_frame(frame_headers("reset"))
    assert r.status == 200 and asset_of(r) == photos[1][0], r.status
    etag = r.headers["ETag"]
    await settle(svc3)
    r = await svc3.handle_frame(frame_headers("timer", etag))
    assert r.status == 304 and r.headers["ETag"] == etag, r.status
    await svc3.close()
    print("F3. single favorite: the frame keeps it (304), like a single-photo album")

    # no favorite at all: like an empty album, the frame is not fed an error photo
    fake4 = make_app(photos)
    svc4 = build(tempfile.mkdtemp(), fake4, IMMICH_ALBUM="FAVORITES")
    svc4.kick("epd13")
    r = await svc4.handle_frame(frame_headers("reset"))
    assert r.status == 503 and svc4.last_error and "album is empty" in svc4.last_error, (r.status, svc4.last_error)
    await svc4.close()
    print("F4. no favorite at all: 503 at first contact, the reason in /status")


async def scenario_legacy_import():
    """Update from 0.1.x: the counters it stored in the Immich metadata are taken over, once."""
    photos = sample_photos(samples())
    fake = make_app(photos)
    old, recent = photos[0][0], photos[1][0]
    fake.state.meta[old] = {"photoframe": {"shown": 3, "skipped": 1, "lastShown": "2026-11-01T01:00:00+00:00"}}
    fake.state.meta[recent] = {"photoframe": {"shown": 2, "skipped": 0}, "other": {"x": 1}}
    tmp = tempfile.mkdtemp()
    svc = build(tmp, fake)
    # a frame request before the album is loaded must not prevent the import
    svc.stats.record(recent, shown=1)
    svc.stats.save()
    svc.kick("epd13")
    await settle(svc)
    assert shown(svc, old) == 3 and shown(svc, recent) == 3, (shown(svc, old), shown(svc, recent))
    assert "skipped" not in StatsStore(svc.stats.path).assets[old]
    assert StatsStore(svc.stats.path).legacy_imported
    await svc.close()
    fake.state.calls.clear()
    svc = build(tmp, fake)
    svc.next = None
    svc.kick("epd13")
    await settle(svc)
    assert not [c for c in fake.state.calls if "/metadata?" in c and c.startswith("GET")], "imported twice"
    print("R11. update from 0.1: counters imported from the Immich metadata, only once")

    # damaged counters file: kept aside, the app starts again
    with open(svc.stats.path, "w") as f:
        f.write("{not json")
    svc2 = build(tmp, fake)
    assert svc2.stats.assets == {} and glob.glob(svc.stats.path + ".bad-*")
    print("R12. damaged stats.json: moved aside, the app keeps working")
    await svc.close()


async def scenario_immich_down():
    """Immich unavailable: quick answer, the frame keeps its photo."""
    fake = make_app(sample_photos(samples()))
    svc = build(tempfile.mkdtemp(), fake)
    svc.kick("epd13")
    r = await svc.handle_frame(frame_headers("reset"))
    etag = r.headers["ETag"]
    await settle(svc)
    # the buffer is lost and Immich goes down
    svc.next = None
    fake.state.down = True
    svc.clock = datetime(2026, 12, 7, 2, 1, tzinfo=svc.cfg.timezone)
    t = time.perf_counter()
    r = await svc.handle_frame(frame_headers("timer", etag))
    dt = time.perf_counter() - t
    assert r.status == 304, r.status
    assert "X-OpenPaper-Sleep-Seconds" not in r.headers, r.headers
    assert dt < service_module.INLINE_WAIT_SECONDS + 0.5, dt
    assert svc.last_error
    print(f"R4. Immich unavailable: 304 in {dt:.1f} s, the frame comes back at its own interval")
    fake.state.down = False
    r = await svc.handle_frame(frame_headers("timer", etag))
    assert r.status == 200 and asset_of(r) != parse_etag(etag)[0], r.status
    await settle(svc)
    assert svc.last_error is None
    print("    Immich back: the new photo is served at the next pull")

    # Immich very slow at first contact (no image anywhere): quick 503 rather than a timeout
    fake2 = make_app(sample_photos(samples()))
    fake2.state.delay = 3
    svc2 = build(tempfile.mkdtemp(), fake2)
    t = time.perf_counter()
    r = await svc2.handle_frame(frame_headers("reset"))
    dt = time.perf_counter() - t
    assert r.status == 503 and dt < service_module.INLINE_WAIT_SECONDS + 0.5, (r.status, dt)
    print(f"R5. slow Immich at first contact: 503 in {dt:.1f} s (the frame retries), no timeout")
    await svc.close()
    await svc2.close()


async def scenario_bad_asset():
    """Unreadable photo (corrupt file): left out, another one is prepared."""
    photos = sample_photos(samples())
    photos[0] = (photos[0][0], photos[0][1], b"not an image")  # the most recent one: picked first
    fake = make_app(photos)
    svc = build(tempfile.mkdtemp(), fake)
    svc.kick("epd13")
    r = await svc.handle_frame(frame_headers("reset"))
    assert r.status == 200 and asset_of(r) != photos[0][0]
    await settle(svc)
    print("R6. unreadable photo: left out, another one is served")
    await svc.close()


async def scenario_http_layer():
    """HTTP layer: authentication, 200 BMP with a new photo at every pull, /status, /preview."""
    import importlib
    tmp = tempfile.mkdtemp()
    fake = make_app(sample_photos(samples()))
    build(tmp, fake, FRAME_USER="frame", FRAME_PASSWORD="pw")
    import app.main as main_module
    main_module = importlib.reload(main_module)

    async def patched_lifespan(app):
        svc = build(tmp, fake, FRAME_USER="frame", FRAME_PASSWORD="pw")
        app.state.service = svc
        svc.kick("epd13")
        yield
        await svc.close()
    main_module.app.router.lifespan_context = asynccontextmanager(patched_lifespan)
    async with main_module.app.router.lifespan_context(main_module.app):
        transport = httpx.ASGITransport(app=main_module.app)
        async with httpx.AsyncClient(transport=transport, base_url="http://frame") as c:
            assert (await c.get("/healthz")).status_code == 200
            assert (await c.get("/frame.bmp", headers=frame_headers("reset"))).status_code == 401
            auth = ("frame", "pw")
            r = await c.get("/frame.bmp", headers=frame_headers("reset"), auth=auth)
            assert r.status_code == 200 and r.headers["content-type"] == "image/bmp" and len(r.content) == 960118
            assert "x-openpaper-sleep-seconds" not in r.headers, r.headers
            await settle(main_module.app.state.service)
            r2 = await c.get("/frame.bmp", headers=frame_headers("timer", r.headers["etag"]), auth=auth)
            assert r2.status_code == 200 and r2.content != r.content, "every pull serves a new photo"
            assert parse_etag(r2.headers["etag"])[0] != parse_etag(r.headers["etag"])[0]
            assert "x-openpaper-sleep-seconds" not in r2.headers, r2.headers
            s = (await c.get("/status", auth=auth)).json()
            assert s["current"]["asset_id"] == parse_etag(r2.headers["etag"])[0]
            png = await c.get("/preview/current.png", auth=auth)
            assert png.status_code == 200 and png.content[:4] == b"\x89PNG"

    # daily mode (CHANGE_TIME set): the sleep header goes out over HTTP as well
    daily = build(tempfile.mkdtemp(), fake, FRAME_USER="frame", FRAME_PASSWORD="pw", CHANGE_TIME="02:00")

    async def daily_lifespan(app):
        app.state.service = daily
        daily.kick("epd13")
        yield
        await daily.close()
    main_module.app.router.lifespan_context = asynccontextmanager(daily_lifespan)
    async with main_module.app.router.lifespan_context(main_module.app):
        transport = httpx.ASGITransport(app=main_module.app)
        async with httpx.AsyncClient(transport=transport, base_url="http://frame") as c:
            r = await c.get("/frame.bmp", headers=frame_headers("reset"), auth=("frame", "pw"))
            assert r.status_code == 200 and "x-openpaper-sleep-seconds" in r.headers, r.headers
            assert r.headers["x-openpaper-sleep-seconds"] == str(16 * 3600 + 20 * 60 + 30), r.headers
            s = (await c.get("/status", auth=("frame", "pw"))).json()
            assert "period" in s, s
    print("R7. HTTP: Basic auth, 200 BMP with a new photo at every pull, no sleep header, /status, /preview; "
          "CHANGE_TIME set: sleep header + period in /status")


async def scenario_render_change():
    """A buffer rendered with other settings, or by an older version, is rendered again."""
    tmp = tempfile.mkdtemp()
    fake = make_app(sample_photos(samples()))
    svc = build(tmp, fake)
    svc.kick("epd13")
    r = await svc.handle_frame(frame_headers("reset"))
    etag = r.headers["ETag"]
    await settle(svc)
    assert svc.next.render_key == svc.render_key("epd13") and svc.usable_next("epd13")
    with open(os.path.join(tmp, "cache", "next.bmp"), "rb") as f:
        old_bmp = f.read()
    await svc.close()

    # Restart with another palette: the buffer on disk is not served, a new one is rendered
    svc = build(tmp, fake, PALETTE="custom")
    assert svc.next is not None and svc.usable_next("epd13") is None, "buffer rendered with other settings"
    r = await svc.handle_frame(frame_headers("timer", etag))
    assert r.status == 200 and r.body != old_bmp
    assert svc.current.render_key == svc.render_key("epd13")
    etag = r.headers["ETag"]
    await settle(svc)
    await svc.close()

    # Buffer of 0.3.0 (no render key): rendered by an older processing, not served either
    with open(os.path.join(tmp, "cache", "next.json")) as f:
        slot = json.load(f)
    del slot["render_key"]
    with open(os.path.join(tmp, "cache", "next.json"), "w") as f:
        json.dump(slot, f)
    svc = build(tmp, fake, PALETTE="custom")
    assert svc.next.render_key == "" and svc.usable_next("epd13") is None
    r = await svc.handle_frame(frame_headers("timer", etag))
    assert r.status == 200 and svc.current.render_key == svc.render_key("epd13")
    print("R13. render settings or version changed: the prepared photo is rendered again")
    await svc.close()


# ----------------------------------------------------------------------------- CHANGE_TIME (daily change)

async def scenario_daily():
    """CHANGE_TIME set: the original behaviour — one change a day, the sleep header, the button."""
    tmp = tempfile.mkdtemp()
    fake = make_app(sample_photos(samples()))
    svc = build(tmp, fake, CHANGE_TIME="02:00")
    assert svc.cfg.change_time is not None and svc.cfg.early_tolerance_min == 20

    # 1. first contact: no image anywhere; the start-up buffer is awaited
    svc.kick("epd13")
    r = await svc.handle_frame(frame_headers("reset"))
    assert r.status == 200 and len(r.body) == 960118, r.status
    assert r.headers.get("Last-Modified", "").endswith(" GMT"), r.headers
    etag = r.headers["ETag"]
    first = parse_etag(etag)[0]
    await settle(svc)
    assert shown(svc, first) == 1
    # 9:40 -> next day 2:00 = 16 h 20 min (+30 s margin)
    assert r.headers["X-OpenPaper-Sleep-Seconds"] == str(16 * 3600 + 20 * 60 + 30), r.headers
    print("D1. first display:", first[-4:], "| sleep", r.headers["X-OpenPaper-Sleep-Seconds"], "s")

    # 2. wake-up during the day: nothing changes -> 304 with the sleep header
    svc.clock += timedelta(hours=3)
    r = await svc.handle_frame(frame_headers("timer", etag))
    assert r.status == 304 and r.headers["ETag"] == etag, r.status
    assert "X-OpenPaper-Sleep-Seconds" in r.headers, r.headers
    print("D2. same day: 304")

    # 2b. the frame lost its image (no If-None-Match): today's photo is sent again
    r = await svc.handle_frame(frame_headers("timer"))
    assert r.status == 200 and r.headers["ETag"] == etag, "without an image, the frame gets today's photo"
    # same thing when the local cache lost the image: rendered on the fly, in time
    os.remove(os.path.join(tmp, "cache", "current.bmp"))
    r = await svc.handle_frame(frame_headers("timer"))
    assert r.status == 200 and r.headers["ETag"] == etag
    print("D2b. frame without an image during the day: today's photo sent again (200, same ETag)")

    # 3. next day, wake-up 10 minutes early (clock drift, within the tolerance): new photo from the buffer
    svc.clock = datetime(2026, 12, 7, 1, 50, tzinfo=svc.cfg.timezone)
    buffered = svc.next.asset_id
    r = await svc.handle_frame(frame_headers("timer", etag))
    assert r.status == 200 and asset_of(r) == buffered, r.status
    etag = r.headers["ETag"]
    await settle(svc)
    print("D3. new day (early wake-up): the buffered photo is served")

    # 4. wake-up at 2:05: the 1:50 photo is today's photo -> 304 (no double change)
    svc.clock = datetime(2026, 12, 7, 2, 5, tzinfo=svc.cfg.timezone)
    r = await svc.handle_frame(frame_headers("timer", etag))
    assert r.status == 304, r.status
    print("D4. 2:05: 304 (no double change)")

    # 5. button (or new batteries: same wake-up reason): next photo, counted as shown, no penalty
    before = parse_etag(etag)[0]
    r = await svc.handle_frame(frame_headers("button", etag))
    assert r.status == 200 and asset_of(r) != before, r.status
    assert shown(svc, asset_of(r)) == 1 and shown(svc, before) == 1
    assert "X-OpenPaper-Sleep-Seconds" in r.headers, r.headers
    etag = r.headers["ETag"]
    await settle(svc)
    print("D5. button: next photo", asset_of(r)[-4:])

    # 6. cache lost (counters kept), same day: 304 thanks to the frame's ETag
    await svc.close()
    shutil.rmtree(os.path.join(tmp, "cache"))
    svc = build(tmp, fake, CHANGE_TIME="02:00")
    svc.clock = datetime(2026, 12, 7, 18, 0, tzinfo=svc.cfg.timezone)
    r = await svc.handle_frame(frame_headers("timer", etag))
    assert r.status == 304, r.status
    print("D6. cache lost, same day: 304 thanks to the frame's ETag")
    await svc.close()


async def scenario_daily_single_photo():
    """CHANGE_TIME set, single-photo album: one change a day (200, same photo), no 304 loop."""
    fake = make_app(sample_photos(samples(1))[:1])
    svc = build(tempfile.mkdtemp(), fake, CHANGE_TIME="02:00")
    svc.kick("epd13")
    r = await svc.handle_frame(frame_headers("reset"))
    assert r.status == 200
    etag = r.headers["ETag"]
    await settle(svc)
    r = await svc.handle_frame(frame_headers("button", etag))
    assert r.status == 304 and r.headers["ETag"] == etag, "single photo: the button keeps it"
    for d in range(2):
        svc.clock = datetime(2026, 12, 7 + d, 2, 1, tzinfo=svc.cfg.timezone)
        r = await svc.handle_frame(frame_headers("timer", etag))
        assert r.status == 200, f"day {d}: {r.status}"
        assert int(r.headers["X-OpenPaper-Sleep-Seconds"]) > 80000, r.headers
        etag = r.headers["ETag"]
        await settle(svc)
    print("D7. single-photo album with CHANGE_TIME: one change a day (200), the button keeps the photo")
    await svc.close()


async def scenario_daily_immich_down():
    """CHANGE_TIME set, Immich down at change time: 304 and the frame is asked to retry."""
    fake = make_app(sample_photos(samples()))
    svc = build(tempfile.mkdtemp(), fake, CHANGE_TIME="02:00")
    svc.kick("epd13")
    r = await svc.handle_frame(frame_headers("reset"))
    etag = r.headers["ETag"]
    await settle(svc)
    svc.next = None
    fake.state.down = True
    svc.clock = datetime(2026, 12, 8, 1, 55, tzinfo=svc.cfg.timezone)  # due, but nothing can be rendered
    r = await svc.handle_frame(frame_headers("timer", etag))
    assert r.status == 304, r.status
    assert r.headers["X-OpenPaper-Sleep-Seconds"] == str(service_module.RETRY_SECONDS), r.headers
    fake.state.down = False
    await svc.close()
    print("D8. Immich down at change time: 304 + retry in", service_module.RETRY_SECONDS, "s")


def scenario_dst():
    """DST changes: the requested sleep is the real duration until the next change."""
    for change, now, expected_h in (
        ("02:00", datetime(2027, 3, 27, 22, 0), 4),   # night of the switch to summer time (2:00 does not exist)
        ("04:00", datetime(2027, 3, 27, 22, 0), 5),   # 22:00 CET -> 4:00 CEST: 5 real hours
        ("04:00", datetime(2027, 10, 30, 22, 0), 7),  # 22:00 CEST -> 4:00 CET: 7 real hours
    ):
        svc = build(tempfile.mkdtemp(), make_app([]), CHANGE_TIME=change)
        got = svc.sleep_seconds(now.replace(tzinfo=svc.cfg.timezone))
        assert got == expected_h * 3600 + 30, (change, now, got)
    # without CHANGE_TIME there is no sleep to ask for
    svc = build(tempfile.mkdtemp(), make_app([]))
    assert svc.sleep_seconds(datetime(2026, 12, 6, 9, 40, tzinfo=svc.cfg.timezone)) is None
    print("D9. DST changes: exact sleep duration (summer and winter); every-pull mode: no sleep")


def scenario_config():
    tmp = tempfile.mkdtemp()
    with open(os.path.join(tmp, "env"), "w", newline="") as f:
        f.write("# comment\r\nIMMICH_URL=https://photos.example.org/api/\r\n"
                "IMMICH_API_KEY = abc=def= \r\nIMMICH_ALBUM=\"Photo frame\"\r\n"
                "export FRAME_USER=frame\r\nrandom garbage\r\nCHANGE_TIME=25:00\r\nFRAME_PASSWORD=x")  # no final \n
    for k in ENV_KEYS:
        os.environ.pop(k, None)
    os.environ["DATA_DIR"] = tmp
    os.environ["IMMICH_ALBUM"] = "Takes precedence"
    cfg = Config()
    assert cfg.immich_url == "https://photos.example.org", cfg.immich_url
    assert cfg.immich_api_key == "abc=def=", cfg.immich_api_key
    assert cfg.immich_album == "Takes precedence"
    assert cfg.frame_user == "frame" and cfg.frame_password == "x"
    # CHANGE_TIME=25:00 is invalid: it is ignored (a new photo at every pull), not an error
    assert cfg.change_time is None
    assert cfg.ignored == ["invalid CHANGE_TIME='25:00': ignored"], cfg.ignored
    assert not any("CHANGE_TIME" in p for p in cfg.check()), cfg.check()
    assert str(cfg.timezone) == "UTC"
    # a valid CHANGE_TIME selects the daily change
    os.environ["CHANGE_TIME"] = "07:30"
    cfg = Config()
    assert cfg.change_time is not None and cfg.change_time.hour == 7 and cfg.change_time.minute == 30
    os.environ.pop("CHANGE_TIME")
    os.environ.pop("IMMICH_ALBUM")
    print("R8. env file: CRLF, quotes, '=' in a value, last line without newline; "
          "invalid CHANGE_TIME ignored, valid one selects the daily change")


def scenario_icc():
    """A Display P3 photo (embedded profile, as from smartphones) is converted to sRGB before dithering."""
    from app.render import _open_srgb
    rgb = np.zeros((480, 800, 3), dtype=np.uint8)
    rgb[:] = (200, 40, 40)
    img = Image.fromarray(rgb)
    with open(os.path.join(os.path.dirname(__file__), "data", "DisplayP3-v2-micro.icc"), "rb") as f:
        icc = f.read()
    plain, p3, srgb = io.BytesIO(), io.BytesIO(), io.BytesIO()
    img.save(plain, "PNG")
    img.save(p3, "PNG", icc_profile=icc)
    img.save(srgb, "PNG", icc_profile=ImageCms.ImageCmsProfile(ImageCms.createProfile("sRGB")).tobytes())
    r0, g0, b0 = _open_srgb(plain.getvalue(), 800).getpixel((10, 10))
    r1, g1, b1 = _open_srgb(p3.getvalue(), 800).getpixel((10, 10))
    r2, g2, b2 = _open_srgb(srgb.getvalue(), 800).getpixel((10, 10))
    assert (r0, g0, b0) == (200, 40, 40)
    assert abs(r2 - 200) <= 1 and abs(g2 - 40) <= 1, (r2, g2, b2)
    assert r1 > 205 and g1 < 35, (r1, g1, b1)   # P3 red is more saturated than sRGB red
    bad = io.BytesIO()
    img.save(bad, "PNG", icc_profile=b"garbage")
    assert _open_srgb(bad.getvalue(), 800).getpixel((10, 10)) == (200, 40, 40)
    assert render(p3.getvalue(), RenderOptions(display="epd7"))  # the whole pipeline accepts it
    print(f"R9. ICC profile: P3 (200,40,40) -> sRGB ({r1},{g1},{b1}); embedded sRGB unchanged; bad profile ignored")


def scenario_mono():
    """Only real black and white photos are dithered to black and white only."""
    # Indoor photo: white walls and grey sheets, a little colour (mean chroma ~0.045)
    y, x = np.mgrid[0:480, 0:800]
    rgb = np.repeat((90 + (x + y) * 140 // 1280)[..., None], 3, axis=2).astype(np.uint8)
    rgb[200:296, 300:500] = (40, 80, 200)     # 5 % blue
    rgb[100:155, 100:240] = (230, 140, 40)    # 2 % orange
    chroma = float((rgb.max(axis=2) - rgb.min(axis=2)).mean()) / 255
    assert 0.04 < chroma < 0.05, chroma
    colour, grey = io.BytesIO(), io.BytesIO()
    Image.fromarray(rgb).save(colour, "PNG")
    Image.fromarray(rgb).convert("L").convert("RGB").save(grey, "JPEG", quality=90)
    codes = set(np.unique(decode_bmp4(render(colour.getvalue(), RenderOptions(display="epd7")))).tolist())
    assert codes - {0, 6}, f"colour photo rendered in black and white: {codes}"
    codes = set(np.unique(decode_bmp4(render(grey.getvalue(), RenderOptions(display="epd7")))).tolist())
    assert codes == {0, 6}, f"black and white photo got colours: {codes}"
    print(f"R11. black and white: a photo with little colour (chroma {chroma:.3f}) stays in colour, "
          "a grey JPEG uses black and white only")


def scenario_tone():
    """Tone processing of the image tool of the offline firmware (calibrated palette, automatic settings)."""
    from app.render import _auto_adjust, _compress_range, _tone_map, palette_colors

    def grey(v):
        return np.full((40, 40, 3), v, dtype=np.uint8)

    # Exposure: half way to a mean luma of 0.55, at most -0.2 stop; saturation +0.15, more for dull photos
    assert np.allclose(_auto_adjust(grey(140)), (0.5 * (0.55 - 140 / 255), 0.35))
    assert np.allclose(_auto_adjust(grey(250)), (-0.2, 0.35))
    red = grey(0)
    red[..., 0] = 220
    assert np.isclose(_auto_adjust(red)[1], 0.15)

    # Shadows unchanged, highlights compressed (exponent 1.45), exposure in stops
    ramp = np.arange(256, dtype=np.float64)[:, None].repeat(3, axis=1)[None]
    out = _tone_map(ramp, 0.0, 0.0)[0, :, 0]
    assert (out[:128] == np.arange(128)).all()
    assert out[191] == np.floor(255 * (0.5 + ((191 / 255 - 0.5) / 0.5) ** 1.45 * 0.5) + 0.5) and out[255] == 255
    assert _tone_map(np.array([[[100, 100, 100]]], float), -0.07, 0.0)[0, 0, 0] == 95

    # Whole processing, against the output of the firmware image tool (port checked on a real photo)
    colors = palette_colors("calibrated")
    src = np.array([[[0, 0, 0], [255, 255, 255], [128, 128, 128], [200, 180, 160], [30, 60, 230],
                     [220, 40, 40], [90, 140, 60], [240, 200, 170], [60, 50, 45]]], dtype=np.float64)
    expected = [[27, 27, 27], [211, 211, 211], [120, 120, 120], [170, 145, 126], [9, 38, 246],
                [230, 11, 11], [83, 135, 45], [221, 163, 129], [70, 58, 51]]
    got = _compress_range(_tone_map(src, -0.07, 0.31), colors["black"], colors["white"])
    diff = np.abs(got[0] - np.array(expected)).max()
    assert diff <= 1, (got[0].astype(int).tolist(), expected)

    # Mid-tones are not darkened: a mid grey gets about half white dots (30 % when dithered in linear light)
    buf = io.BytesIO()
    Image.fromarray(grey(128).repeat(12, axis=0).repeat(20, axis=1)).save(buf, "PNG")
    codes = decode_bmp4(render(buf.getvalue(), RenderOptions(display="epd7")))
    white = float((codes == 6).mean())
    assert 0.42 < white < 0.58, white
    print(f"R12. tone processing of the firmware image tool; mid grey: {white:.0%} white dots")


def scenario_crop_rounding():
    """Photo sizes where the crop window, by rounding, went past the photo by a hair (Pillow: "box offset
    can't be negative"): photos cropped in Immich have any size."""
    from app.render import FaceBox, _fit
    for size, panel in (((1440, 1476), (1200, 1600)), ((1476, 1440), (1600, 1200)),
                        ((1476, 1440), (800, 480)), ((1440, 1476), (480, 800))):
        for faces in ([], [FaceBox(0.0, 0.0, 0.05, 0.05)], [FaceBox(0.95, 0.95, 1.0, 1.0)]):
            photo, offset = _fit(Image.new("RGB", size), panel, 0.40, faces)
            assert photo.size == panel and offset == (0, 0), (size, panel, photo.size, offset)
    print("R14. crop window kept inside the photo despite rounding (1440x1476 on 1200x1600…)")


async def main():
    await scenario_main()
    await scenario_button()
    await scenario_single_photo()
    await scenario_partner_photos()
    await scenario_favorites()
    await scenario_legacy_import()
    await scenario_immich_down()
    await scenario_bad_asset()
    await scenario_http_layer()
    await scenario_render_change()
    await scenario_daily()
    await scenario_daily_single_photo()
    await scenario_daily_immich_down()
    scenario_dst()
    scenario_config()
    scenario_icc()
    scenario_mono()
    scenario_tone()
    scenario_crop_rounding()
    print("OK")


if __name__ == "__main__":
    asyncio.run(main())
