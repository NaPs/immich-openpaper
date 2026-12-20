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
from datetime import datetime, timedelta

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

service_module.INLINE_WAIT_SECONDS = 1.5   # faster tests
service_module.RETRY_SECONDS = 2

ENV_KEYS = ("IMMICH_URL", "IMMICH_API_KEY", "IMMICH_ALBUM", "FRAME_USER", "FRAME_PASSWORD",
            "CHANGE_TIME", "TIMEZONE", "DATA_DIR", "DEFAULT_DISPLAY", "PALETTE")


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
                       "DATA_DIR": tmp, "DEFAULT_DISPLAY": "epd13", "CHANGE_TIME": "02:00",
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
    etag = r.headers["ETag"]
    first = parse_etag(etag)[0]
    await settle(svc)
    assert shown(svc, first) == 1
    assert svc.next is not None and svc.next.asset_id != first, "the buffer must be ready and different"
    # 9:40 -> next day 2:00 = 58,800 s (+30 s margin)
    assert r.headers["X-OpenPaper-Sleep-Seconds"] == str(16 * 3600 + 20 * 60 + 30)
    print("1. first display:", first[-4:], "| sleep", r.headers["X-OpenPaper-Sleep-Seconds"], "s")

    # 2. wake-up during the day: nothing changes -> 304
    svc.clock += timedelta(hours=3)
    r = await svc.handle_frame(frame_headers("timer", etag))
    assert r.status == 304 and r.headers["ETag"] == etag
    print("2. same day: 304")

    # 2b. the frame lost its image (error message shown, no If-None-Match): today's photo is sent again
    r = await svc.handle_frame(frame_headers("timer"))
    assert r.status == 200 and r.headers["ETag"] == etag, "without an image, the frame gets today's photo"
    # same thing when the local cache lost the image: rendered on the fly, in time
    os.remove(os.path.join(tmp, "cache", "current.bmp"))
    r = await svc.handle_frame(frame_headers("timer"))
    assert r.status == 200 and r.headers["ETag"] == etag
    print("2b. frame without an image during the day: today's photo sent again (200, same ETag)")

    # 3. next day, wake-up 10 minutes early (clock drift): new photo, served from the buffer
    svc.clock = datetime(2026, 12, 7, 1, 50, tzinfo=svc.cfg.timezone)
    buffered = svc.next.asset_id
    t = time.perf_counter()
    r = await svc.handle_frame(frame_headers("timer", etag))
    dt = (time.perf_counter() - t) * 1000
    assert r.status == 200 and asset_of(r) == buffered
    assert dt < 200, dt
    print(f"3. new day: photo {buffered[-4:]} served from the buffer in {dt:.0f} ms")
    etag = r.headers["ETag"]
    await settle(svc)

    # 4. wake-up at 2:05: the 1:50 photo is today's photo -> 304
    svc.clock = datetime(2026, 12, 7, 2, 5, tzinfo=svc.cfg.timezone)
    r = await svc.handle_frame(frame_headers("timer", etag))
    assert r.status == 304
    print("4. 2:05: 304 (no double change)")

    # 5. button (or new batteries: same wake-up reason): next photo, counted as shown, no penalty
    before = parse_etag(etag)[0]
    r = await svc.handle_frame(frame_headers("button", etag))
    assert r.status == 200 and asset_of(r) != before
    assert shown(svc, asset_of(r)) == 1 and shown(svc, before) == 1
    etag = r.headers["ETag"]
    await settle(svc)
    print("5. button: next photo", asset_of(r)[-4:])

    # 6. cache lost (counters kept): the frame's ETag is the reference
    await svc.close()
    shutil.rmtree(os.path.join(tmp, "cache"))
    svc = build(tmp, fake)
    svc.clock = datetime(2026, 12, 7, 18, 0, tzinfo=svc.cfg.timezone)
    r = await svc.handle_frame(frame_headers("timer", etag))
    assert r.status == 304
    print("6. cache lost, same day: 304 thanks to the frame's ETag")
    svc.kick("epd13")
    await settle(svc)

    # 7. three weeks of rotation
    day = datetime(2026, 12, 8, 2, 1, tzinfo=svc.cfg.timezone)
    order = []
    for i in range(21):
        svc.clock = day + timedelta(days=i)
        r = await svc.handle_frame(frame_headers("timer", etag))
        assert r.status == 200, r.status
        etag = r.headers["ETag"]
        order.append(asset_of(r)[-2:])
        await settle(svc)
    stats = {p[0][-2:]: shown(svc, p[0]) for p in fake.state.photos}
    print("7. order over 21 days:", " ".join(order))
    print("   times shown:", dict(sorted(stats.items())))
    assert max(stats.values()) - min(stats.values()) <= 1, "unbalanced rotation"
    assert all(a != b for a, b in zip(order, order[1:], strict=False)), "the same photo two days in a row"

    codes = decode_bmp4(r.body)
    assert codes.shape == (1600, 1200) and set(codes.flatten().tolist()) <= {0, 1, 2, 3, 5, 6}
    print("8. 1200x1600 BMP (13\"), valid colour codes")
    assert set(fake.state.search_shapes) == {"v3"}, fake.state.search_shapes
    print("9. Immich search in the 3.2+ shape (filter/cursor), previews with size=preview&edited=true")
    assert_read_only(fake)
    print("10. nothing written to Immich: the counters live in stats.json")
    await svc.close()


# ----------------------------------------------------------------------------- regressions

async def scenario_button():
    """Button (or new batteries, same wake-up reason): a new photo at every press, counted as shown."""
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
        assert parse_etag(r.headers["ETag"])[1] == parse_etag(etag)[1], "a press must not move the daily change"
        assert r.headers["X-OpenPaper-Sleep-Seconds"] == str(16 * 3600 + 20 * 60 + 30)
        etag = r.headers["ETag"]
        seen.append(asset_of(r))
        await settle(svc)
    assert sorted(seen) == sorted(p[0] for p in fake.state.photos), f"no back and forth between photos: {seen}"
    assert all(shown(svc, a) == 1 for a in seen)

    # two presses in a row, the second before the buffer is ready: a photo, never an error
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

    svc.clock = datetime(2026, 12, 7, 2, 1, tzinfo=svc.cfg.timezone)
    r = await svc.handle_frame(frame_headers("timer", etag))
    assert r.status == 200 and asset_of(r) != parse_etag(etag)[0]
    print("R1. button / new batteries: next photo at every press, counted as shown; "
          "presses in a row never give an error; the daily change still happens")
    await svc.close()


async def scenario_single_photo():
    """Single-photo album: the daily change must not loop on 304 answers."""
    fake = make_app(sample_photos(samples(1))[:1])
    svc = build(tempfile.mkdtemp(), fake)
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
        assert int(r.headers["X-OpenPaper-Sleep-Seconds"]) > 80000
        etag = r.headers["ETag"]
        await settle(svc)
    print("R2. single-photo album: one change a day, no 304 loop; the button keeps the photo")
    await svc.close()


async def scenario_partner_photos():
    """Shared album: the photos of other users take part in the rotation like the others."""
    photos = sample_photos(samples())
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
    for d in range(4):
        svc.clock = datetime(2026, 12, 7 + d, 2, 1, tzinfo=svc.cfg.timezone)
        r = await svc.handle_frame(frame_headers("timer", etag))
        assert r.status == 200
        etag = r.headers["ETag"]
        seen.append(asset_of(r))
        await settle(svc)
    assert seen[0] == photos[0][0], "the most recent photo, of another user, comes first"
    # the whole album goes by in 4 days (the 5th day is a draw among all the photos again)
    assert sorted(seen[:4]) == sorted(p[0] for p in photos), seen
    assert shown(svc, photos[0][0]) == seen.count(photos[0][0])
    assert svc.permission_problems == [] and not svc.status()["warnings"]
    assert_read_only(fake)
    print("R3. shared album: photos of another user in the rotation, read-only API key is enough")
    await svc.close()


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
    """Immich unavailable at change time: quick answer, the frame keeps its photo."""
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
    assert r.status == 304 and r.headers["X-OpenPaper-Sleep-Seconds"] == str(service_module.RETRY_SECONDS)
    assert dt < service_module.INLINE_WAIT_SECONDS + 0.5, dt
    assert svc.last_error
    print(f"R4. Immich unavailable: 304 in {dt:.1f} s, retry in {service_module.RETRY_SECONDS} s")
    fake.state.down = False
    r = await svc.handle_frame(frame_headers("timer", etag))
    assert r.status == 200 and asset_of(r) != parse_etag(etag)[0], r.status
    await settle(svc)
    assert svc.last_error is None
    print("    Immich back: the new photo is served at the next wake-up")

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
    """HTTP layer: authentication, 304 without a body, /status, /preview."""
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
            r2 = await c.get("/frame.bmp", headers=frame_headers("timer", r.headers["etag"]), auth=auth)
            assert r2.status_code == 304 and r2.content == b"" and "x-openpaper-sleep-seconds" in r2.headers
            s = (await c.get("/status", auth=auth)).json()
            assert s["current"]["asset_id"] == parse_etag(r.headers["etag"])[0]
            png = await c.get("/preview/current.png", auth=auth)
            assert png.status_code == 200 and png.content[:4] == b"\x89PNG"
    print("R7. HTTP: Basic auth, 200 BMP, 304 without a body, /status, /preview")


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
    svc.clock = datetime(2026, 12, 7, 2, 1, tzinfo=svc.cfg.timezone)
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
    svc.clock = datetime(2026, 12, 8, 2, 1, tzinfo=svc.cfg.timezone)
    r = await svc.handle_frame(frame_headers("timer", etag))
    assert r.status == 200 and svc.current.render_key == svc.render_key("epd13")
    print("R13. render settings or version changed: the prepared photo is rendered again")
    await svc.close()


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
    assert cfg.change_time.hour == 2 and any("CHANGE_TIME" in p for p in cfg.check()), cfg.check()
    assert str(cfg.timezone) == "UTC"
    os.environ.pop("IMMICH_ALBUM")
    print("R8. env file: CRLF, quotes, '=' in a value, last line without newline, invalid value reported")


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
    print("R10. DST changes: exact sleep duration (summer and winter)")


async def main():
    await scenario_main()
    await scenario_button()
    await scenario_single_photo()
    await scenario_partner_photos()
    await scenario_legacy_import()
    await scenario_immich_down()
    await scenario_bad_asset()
    await scenario_http_layer()
    await scenario_render_change()
    scenario_config()
    scenario_icc()
    scenario_dst()
    scenario_mono()
    scenario_tone()
    scenario_crop_rounding()
    print("OK")


if __name__ == "__main__":
    asyncio.run(main())
