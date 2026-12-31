"""Frame logic: which image to serve, when to change it, pre-rendered buffer.

Immich holds the photos; the display counters live in DATA_DIR/stats.json (see stats.py).
The frame itself knows which photo it shows: the ETag we send it holds the asset
id and the start of the photo's period, and the frame sends it back on every
pull in If-None-Match. The files of the cache/ directory are only a disposable
buffer: if they disappear, everything is computed again.

CHANGE_TIME selects between two modes (see config.py):
- unset or invalid (the default): every pull of the frame gets a new photo (the
  least shown ones first, see selector.py), and the server does not tell the frame
  when to come back — no X-OpenPaper-Sleep-Seconds is sent — the wake-up interval
  configured on the frame is the only one that counts. The new photo counts as
  shown; the one left is not penalised. A single-photo album has no other photo
  to serve: the frame keeps the one it shows (304).
- a valid HH:MM: the daily change of 0.4.x. A new photo at that time (a slightly
  early wake-up still counts as the new day, EARLY_TOLERANCE_MIN), and the
  X-OpenPaper-Sleep-Seconds header tells the frame when to come back. The button
  (or new batteries, which the firmware reports the same way) shows the next
  photo; the new photo counts as shown, the one left is not penalised.

Firmware constraint: after 10 s without an answer, or on an HTTP error, it
replaces the photo with an error message. A frame request therefore never waits
more than INLINE_WAIT_SECONDS; when no image is ready by then, the answer is 304
(the frame keeps its photo) and the frame comes back at its next interval (in
daily mode it is asked to come back a bit later).
"""
from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import os
import random
from dataclasses import asdict, dataclass
from datetime import datetime, timedelta, timezone
from email.utils import formatdate

import httpx

from .config import Config
from .immich import REQUIRED_PERMISSIONS, Immich
from .render import DISPLAY_SIZES, RENDER_VERSION, RenderOptions, render
from .selector import Candidate, SelectionParams, choose
from .stats import StatsStore

log = logging.getLogger(__name__)

RETRY_SECONDS = 300          # retry delay when Immich does not answer; sleep asked of the frame (daily mode)
INLINE_WAIT_SECONDS = 6.0    # longest wait for an image during a frame request (its timeout: 10 s)
BAD_ASSET_TTL = timedelta(hours=6)   # an unreadable photo is left out for this long


@dataclass
class Slot:
    asset_id: str
    display: str
    period: int = 0  # start (timestamp) of the photo's display period: when it was switched to
    render_key: str = ""  # how its cached image was rendered (FrameService.render_key)

    def etag(self) -> str:
        return f'"{self.asset_id}@{self.period}"'


@dataclass
class Reply:
    status: int
    body: bytes = b""
    headers: dict | None = None


def parse_etag(value: str | None) -> tuple[str, int] | None:
    if not value:
        return None
    value = value.strip()
    if value.startswith("W/"):
        value = value[2:]
    asset_id, _, period = value.strip('"').partition("@")
    try:
        return (asset_id, int(period)) if asset_id else None
    except ValueError:
        return None


def _asset_specific(exc: BaseException) -> bool:
    """Does the failure come from the photo itself (and not from Immich being unavailable)?"""
    if isinstance(exc, httpx.HTTPStatusError):
        return exc.response.status_code in (400, 404, 415, 422)
    if isinstance(exc, (httpx.HTTPError, asyncio.CancelledError)):
        return False
    return True  # decoding error, corrupt image…


class FrameService:
    def __init__(self, cfg: Config, immich: Immich):
        self.cfg = cfg
        self.immich = immich
        self.lock = asyncio.Lock()
        self._render_slot = asyncio.Semaphore(1)   # one render at a time: bounded memory (~60 MB per 13" render)
        self.cache_dir = os.path.join(cfg.data_dir, "cache")
        os.makedirs(self.cache_dir, exist_ok=True)
        self.current: Slot | None = self._load_slot("current")
        self.next: Slot | None = self._load_slot("next")
        self._candidates: list[Candidate] | None = None
        self._bg: asyncio.Task | None = None
        self._bg_display = cfg.default_display
        self._wake = asyncio.Event()
        self.stats = StatsStore(os.path.join(cfg.data_dir, "stats.json"))
        self._checked = False
        self.permission_problems: list[str] = []
        self.stats_error: str | None = None
        self._bad: dict[str, datetime] = {}         # unreadable photos, temporarily left out
        self.telemetry: dict = {}
        self.last_error: str | None = None
        self.rng = random.Random()

    async def close(self) -> None:
        if self._bg and not self._bg.done():
            self._bg.cancel()
            try:
                await self._bg
            except BaseException:
                pass

    # ------------------------------------------------------------------ time

    def now(self) -> datetime:
        return datetime.now(self.cfg.timezone)

    def _daily(self) -> bool:
        """Is the daily change on (CHANGE_TIME set to a valid HH:MM)? Otherwise: a new photo at
        every pull, and no X-OpenPaper-Sleep-Seconds is sent."""
        return self.cfg.change_time is not None

    def period_bounds(self, now: datetime) -> tuple[datetime, datetime]:
        """(start of the current period, start of the next one). Daily mode only."""
        tz = self.cfg.timezone
        today = datetime.combine(now.date(), self.cfg.change_time, tz)
        tolerance = timedelta(minutes=self.cfg.early_tolerance_min)
        start = today if now + tolerance >= today else \
            datetime.combine(now.date() - timedelta(days=1), self.cfg.change_time, tz)
        end = datetime.combine(start.date() + timedelta(days=1), self.cfg.change_time, tz)
        return start, end

    def sleep_seconds(self, now: datetime) -> int | None:
        """Seconds to ask the frame to sleep until the next change; None in every-pull mode."""
        if not self._daily():
            return None
        _, end = self.period_bounds(now)
        # timestamps: subtracting two datetimes of the same zone ignores DST changes
        return int(min(86400, max(60, end.timestamp() - now.timestamp() + 30)))

    # ------------------------------------------------------------------ disk cache

    def _path(self, name: str, ext: str) -> str:
        return os.path.join(self.cache_dir, f"{name}.{ext}")

    def _write(self, path: str, data: bytes) -> None:
        tmp = path + ".tmp"
        with open(tmp, "wb") as f:
            f.write(data)
        os.replace(tmp, path)

    def _remove(self, *paths: str) -> None:
        for p in paths:
            try:
                os.remove(p)
            except OSError:
                pass

    def _load_slot(self, name: str) -> Slot | None:
        try:
            with open(self._path(name, "json")) as f:
                return Slot(**json.load(f))
        except (OSError, ValueError, TypeError):
            return None

    def _save_slot(self, name: str, slot: Slot, bmp: bytes | None = None) -> None:
        """Save the slot; without an image, the old (stale) image is removed."""
        if bmp is not None:
            self._write(self._path(name, "bmp"), bmp)
        else:
            self._remove(self._path(name, "bmp"))
        self._write(self._path(name, "json"), json.dumps(asdict(slot)).encode())

    def _read_bmp(self, name: str) -> bytes | None:
        try:
            with open(self._path(name, "bmp"), "rb") as f:
                return f.read()
        except OSError:
            return None

    # ------------------------------------------------------------------ selection / rendering

    def render_options(self, display: str) -> RenderOptions:
        c = self.cfg
        return RenderOptions(display=display, rotate=c.rotate, max_crop=c.max_crop, palette=c.palette)

    def render_key(self, display: str) -> str:
        """Fingerprint of the rendering for this panel: processing version and settings."""
        settings = {"version": RENDER_VERSION, "faces": self.cfg.use_faces, **asdict(self.render_options(display))}
        return hashlib.sha256(json.dumps(settings, sort_keys=True).encode()).hexdigest()[:12]

    def frame_is_portrait(self, display: str) -> bool:
        w, h = DISPLAY_SIZES[display]
        if self.cfg.rotate in (90, 270):
            w, h = h, w
        return h > w

    def _selectable(self) -> list[Candidate]:
        cands = self._candidates or []
        now = datetime.now(timezone.utc)
        ok = [c for c in cands if not (c.id in self._bad and now - self._bad[c.id] < BAD_ASSET_TTL)]
        return ok or cands

    def _has_alternative(self) -> bool:
        """Is there another photo than the current one? (not in a single-photo album)"""
        return self._candidates is None or len(self._selectable()) > 1

    async def candidates(self, fresh: bool = False) -> list[Candidate]:
        if fresh or self._candidates is None:
            cands = await self.immich.candidates(self.cfg.immich_album)
            if not self.stats.legacy_imported:
                await self._import_legacy_counters(cands)
            for c in cands:
                c.shown, c.last_shown = self.stats.get(c.id)
            self._candidates = cands
            log.info("album: %d photos", len(cands))
        return self._candidates

    async def _import_legacy_counters(self, cands: list[Candidate]) -> None:
        """First start after 0.1.x: take over the counters it stored in the Immich metadata (once)."""
        found = await self.immich.legacy_counters([c.id for c in cands])
        for asset_id, value in found.items():
            self.stats.merge_imported(asset_id, value)
        self.stats.legacy_imported = True
        self.stats.save()
        if found:
            log.info("counters of %d photo(s) imported from the Immich metadata %r", len(found),
                     self.cfg.metadata_key)

    def _count_shown(self, asset_id: str, when: datetime) -> None:
        """Count a display: file, and the copy of the album in memory."""
        self.stats.record(asset_id, shown=1, when=when)
        for c in self._candidates or []:
            if c.id == asset_id:
                c.shown, c.last_shown = self.stats.get(asset_id)
        try:
            self.stats.save()
            self.stats_error = None
        except OSError as exc:  # full or read-only disk: the frame must still get its photo
            self.stats_error = f"cannot save the counters: {exc}"
            log.error("%s", self.stats_error)

    async def pick(self, display: str, exclude: str | None, fresh: bool) -> Candidate:
        c = self.cfg
        params = SelectionParams(
            rotation_window=c.rotation_window,
            recency_half_life_days=c.recency_half_life_days, recency_floor=c.recency_floor,
            orientation_mismatch_weight=c.orientation_mismatch_weight, fresh_days=c.fresh_days,
            frame_is_portrait=self.frame_is_portrait(display),
        )
        await self.candidates(fresh=fresh)
        pool = self._selectable()
        others = [p for p in pool if p.id != exclude] or pool
        chosen = choose(others, datetime.now(timezone.utc), params, rng=self.rng)
        if chosen is None:
            raise RuntimeError("the album is empty")
        return chosen

    async def render_asset(self, asset_id: str, display: str) -> bytes:
        faces = await self.immich.faces(asset_id) if self.cfg.use_faces else []
        data = await self.immich.image(asset_id)
        async with self._render_slot:
            return await asyncio.to_thread(render, data, self.render_options(display), faces)

    # ------------------------------------------------------------------ background task

    def usable_next(self, display: str) -> Slot | None:
        """The buffer, if it is ready for this panel, rendered with the current settings and version,
        and differs from the photo on display."""
        n = self.next
        if n is None or n.display != display or n.render_key != self.render_key(display):
            return None
        if self.current and n.asset_id == self.current.asset_id and self._has_alternative():
            return None
        return n

    def kick(self, display: str) -> None:
        """Start (or wake up) the background task: buffer preparation."""
        self._bg_display = display
        self._wake.set()
        if self._bg is None or self._bg.done():
            self._bg = asyncio.create_task(self._background())

    async def _background(self) -> None:
        while True:
            self._wake.clear()
            errors = []
            if not self._checked:
                await self._self_check()
            display = self._bg_display
            if not self.usable_next(display):
                try:
                    await self._prepare_next(display)
                except Exception as exc:
                    errors.append(f"preparing the buffer: {type(exc).__name__}: {exc}")
                    log.warning("preparing the buffer failed: %s: %s", type(exc).__name__, exc,
                                exc_info=not isinstance(exc, httpx.HTTPError))
            if not errors:
                self.last_error = None
                if self.usable_next(self._bg_display):
                    return
                continue
            self.last_error = "; ".join(errors)
            try:  # retry in 5 minutes, or sooner if the frame shows up
                await asyncio.wait_for(self._wake.wait(), RETRY_SECONDS)
            except TimeoutError:
                pass

    async def _self_check(self) -> None:
        perms = await self.immich.permissions()
        if perms is None:
            return  # Immich unreachable: try again later
        self._checked = True
        problems = []
        if "all" not in perms:
            missing = [p for p in REQUIRED_PERMISSIONS if p not in perms]
            if missing:
                problems.append("missing permissions on the Immich API key: " + ", ".join(missing))
        for p in problems:
            log.error(p)
        self.permission_problems = problems

    async def _prepare_next(self, display: str) -> None:
        current_id = self.current.asset_id if self.current else None
        for attempt in range(3):
            chosen = await self.pick(display, current_id, fresh=attempt == 0)
            try:
                bmp = await self.render_asset(chosen.id, display)
                break
            except Exception as exc:
                if not _asset_specific(exc):
                    raise
                self._bad[chosen.id] = datetime.now(timezone.utc)
                log.warning("photo %s is unusable (%s: %s), picking another one",
                            chosen.id, type(exc).__name__, exc)
        else:
            raise RuntimeError("three unusable photos in a row")
        self.next = Slot(chosen.id, display, render_key=self.render_key(display))
        self._save_slot("next", self.next, bmp)
        log.info("buffer ready: %s (%s)", chosen.id, display)

    async def _wait_for_next(self, display: str, timeout: float) -> bool:
        loop = asyncio.get_running_loop()
        end = loop.time() + timeout
        while loop.time() < end:
            if self.usable_next(display):
                return True
            if self._bg is None or self._bg.done():
                return False
            await asyncio.sleep(0.05)
        return False

    # ------------------------------------------------------------------ frame request

    def _image_reply(self, slot: Slot, bmp: bytes, sleep: int | None) -> Reply:
        headers = {
            "Content-Type": "image/bmp",
            "ETag": slot.etag(),
            # Not a validator here (the ETag is), but the firmware needs it: when its stored
            # validator is empty (after a picture sent over Bluetooth, or an error message), it
            # compares it with this header, takes a missing one for "not modified" and the new
            # photo is never drawn (seen with 0.1.41).
            "Last-Modified": formatdate(slot.period, usegmt=True),
            "Cache-Control": "no-cache",
        }
        if sleep is not None:  # daily mode: when the frame comes back; otherwise its own interval
            headers["X-OpenPaper-Sleep-Seconds"] = str(sleep)
        return Reply(200, bmp, headers)

    @staticmethod
    def _not_modified(etag: str, sleep: int | None) -> Reply:
        headers = {"ETag": etag}
        if sleep is not None:  # daily mode only
            headers["X-OpenPaper-Sleep-Seconds"] = str(sleep)
        return Reply(304, headers=headers)

    def _switch(self, ready: Slot, period: int, now: datetime, button: bool = False) -> Reply | None:
        """The buffer becomes the current photo (synchronous code: atomic for asyncio)."""
        bmp = self._read_bmp("next")
        if bmp is None:  # cache wiped in the meantime
            self.next = None
            return None
        previous = self.current
        new = Slot(ready.asset_id, ready.display, period, ready.render_key)
        self._save_slot("current", new, bmp)
        self._remove(self._path("next", "json"), self._path("next", "bmp"))
        self.current, self.next = new, None
        self._count_shown(new.asset_id, now)
        log.info("%s: %s -> %s", "button" if button else "new photo",
                 previous.asset_id if previous else None, new.asset_id)
        self.kick(new.display)  # the next one, for the next pull
        return self._image_reply(new, bmp, self.sleep_seconds(now))

    async def _resend_current(self, display: str, now: datetime) -> Reply | None:
        """The frame has no image (double press, after an error): send the current photo again.

        None if it is not available in time (render too slow, photo deleted…)."""
        slot = self.current
        key = self.render_key(display)
        bmp = self._read_bmp("current") if (slot.display, slot.render_key) == (display, key) else None
        if bmp is None:
            async def job() -> bytes:
                data = await self.render_asset(slot.asset_id, display)
                if self.current is slot:
                    slot.display, slot.render_key = display, key
                    self._save_slot("current", slot, data)
                return data
            task = asyncio.ensure_future(job())
            task.add_done_callback(lambda t: t.cancelled() or t.exception())  # no "never retrieved" warning
            try:
                bmp = await asyncio.wait_for(asyncio.shield(task), INLINE_WAIT_SECONDS)
            except Exception as exc:
                log.warning("current photo %s not available in time (%s)", slot.asset_id,
                            f"{type(exc).__name__}: {exc}")
                return None
        return self._image_reply(slot, bmp, self.sleep_seconds(now))

    async def handle_frame(self, headers: dict[str, str]) -> Reply:
        h = {k.lower(): v for k, v in headers.items()}
        display = h.get("x-openpaper-display") or self.cfg.default_display
        if display not in DISPLAY_SIZES:
            display = self.cfg.default_display
        wake = h.get("x-openpaper-wakeup", "")
        shown_by_frame = parse_etag(h.get("if-none-match"))
        now = self.now()
        self.telemetry = {k: v for k, v in h.items() if k.startswith("x-openpaper-")}
        self.telemetry["at"] = now.isoformat(timespec="seconds")
        log.info("frame: wakeup=%s battery=%smV rssi=%s etag=%s", wake,
                 h.get("x-openpaper-battery-millivolts"), h.get("x-openpaper-wifi-rssi"), shown_by_frame)

        daily = self._daily()
        period_start, _ = self.period_bounds(now) if daily else (now, now)
        period = int(period_start.timestamp())
        sleep = self.sleep_seconds(now)   # None in every-pull mode

        async with self.lock:
            # The frame is right about what it shows (local cache lost, failed download…)
            if shown_by_frame and (not self.current or (self.current.asset_id, self.current.period) != shown_by_frame):
                self.current = Slot(shown_by_frame[0], display, shown_by_frame[1])
                self._save_slot("current", self.current)  # the cached image is not the right one any more

            skip = due = False
            if daily:
                # Button: next photo, unless the album holds no other one.
                # Due: the photo on display belongs to an earlier period (a new day has begun)
                skip = wake == "button" and self.current is not None and self._has_alternative()
                due = self.current is None or self.current.period < period
                if not skip and not due:
                    if shown_by_frame:
                        return self._not_modified(self.current.etag(), sleep)
                    reply = await self._resend_current(display, now)
                    if reply is not None:
                        return reply
                    # otherwise: better move on to the next photo than show an error
            elif not self._has_alternative():
                # A single-photo album has no other photo to serve: the frame keeps the one it shows
                if shown_by_frame and self.current is not None:
                    return self._not_modified(self.current.etag(), None)
                if self.current is not None:
                    reply = await self._resend_current(display, now)
                    if reply is not None:
                        return reply

            # A new photo: the buffer, if it is ready
            ready = self.usable_next(display)
            if ready is not None:
                reply = self._switch(ready, period, now, skip and not due)
                if reply is not None:
                    return reply

        # No buffer ready (start-up, Immich unavailable…): wait a little for the background task
        self.kick(display)
        if await self._wait_for_next(display, INLINE_WAIT_SECONDS):
            async with self.lock:
                ready = self.usable_next(display)
                if ready is not None:
                    reply = self._switch(ready, period, now, skip and not due)
                    if reply is not None:
                        return reply

        if daily:
            log.warning("no image ready for the frame, it will retry in %d s", RETRY_SECONDS)
        else:
            log.warning("no image ready for the frame, it comes back at its next pull")
        retry_sleep = RETRY_SECONDS if daily else None
        if shown_by_frame:  # it keeps its photo until then
            return self._not_modified(f'"{shown_by_frame[0]}@{shown_by_frame[1]}"', retry_sleep)
        bmp = self._read_bmp("current") if self.current and self.current.display == display else None
        if bmp is not None:  # the current photo is better than an error message
            return self._image_reply(self.current, bmp, retry_sleep)
        return Reply(503, b"image not ready yet", {"Retry-After": str(RETRY_SECONDS)})

    # ------------------------------------------------------------------ status

    def status(self) -> dict:
        now = self.now()
        cands = self._candidates
        warnings = list(self.permission_problems)
        if self.stats_error:
            warnings.append(self.stats_error)
        bad = [k for k, t in self._bad.items() if datetime.now(timezone.utc) - t < BAD_ASSET_TTL]
        if bad:
            warnings.append("unreadable photos left out for 6 h: " + ", ".join(bad))
        data = {
            "now": now.isoformat(timespec="seconds"),
            "current": asdict(self.current) if self.current else None,
            "next": asdict(self.next) if self.next else None,
            "lastError": self.last_error,
            "warnings": warnings,
            "frame": self.telemetry,
            "album": None if cands is None else {
                "photos": len(cands),
                "neverShown": sum(1 for c in cands if c.shown == 0),
            },
        }
        if self._daily():  # when the next change falls
            start, end = self.period_bounds(now)
            data["period"] = [start.isoformat(timespec="minutes"), end.isoformat(timespec="minutes")]
        return data
