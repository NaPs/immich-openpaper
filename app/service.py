"""Frame logic: which image to serve, when to change it, pre-rendered buffer.

Immich is the only source of truth (counters live in the asset metadata).
The frame itself knows which photo it shows: the ETag we send it holds the asset
id and the start of the photo's period, and the frame sends it back on every
wake-up in If-None-Match. The files of the cache/ directory are only a disposable
buffer: if they disappear, everything is computed again.

Firmware constraint: after 10 s without an answer, or on an HTTP error, it
replaces the photo with an error message. A frame request therefore never waits
more than INLINE_WAIT_SECONDS; when no image is ready by then, the answer is 304
(the frame keeps its photo) and the frame is asked to come back a bit later.
"""
from __future__ import annotations

import asyncio
import json
import logging
import os
import random
from dataclasses import asdict, dataclass
from datetime import datetime, timedelta, timezone

import httpx

from .config import Config
from .immich import OPTIONAL_PERMISSIONS, REQUIRED_PERMISSIONS, Immich, NotWritable
from .render import DISPLAY_SIZES, RenderOptions, render
from .selector import Candidate, SelectionParams, choose

log = logging.getLogger(__name__)

RETRY_SECONDS = 300          # sleep asked from the frame, and retry delay, when Immich does not answer
INLINE_WAIT_SECONDS = 6.0    # longest wait for an image during a frame request (its timeout: 10 s)
BAD_ASSET_TTL = timedelta(hours=6)   # an unreadable photo is left out for this long


@dataclass
class Slot:
    asset_id: str
    display: str
    period: int = 0  # start (timestamp) of the photo's display period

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
        self._render_slot = asyncio.Semaphore(1)   # one render at a time: bounded memory (~150 MB per 13" render)
        self.cache_dir = os.path.join(cfg.data_dir, "cache")
        os.makedirs(self.cache_dir, exist_ok=True)
        self.current: Slot | None = self._load_slot("current")
        self.next: Slot | None = self._load_slot("next")
        self._candidates: list[Candidate] | None = None
        self._bg: asyncio.Task | None = None
        self._bg_display = cfg.default_display
        self._wake = asyncio.Event()
        self._pending: list[dict] = self._load_pending()
        self._checked = False
        self.my_user_id: str | None = None
        self.permission_problems: list[str] = []
        self._not_writable: set[str] = set()       # Immich refused the write (photo of another user)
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

    def period_bounds(self, now: datetime) -> tuple[datetime, datetime]:
        """(start of the current period, start of the next one)."""
        tz = self.cfg.timezone
        today = datetime.combine(now.date(), self.cfg.change_time, tz)
        tolerance = timedelta(minutes=self.cfg.early_tolerance_min)
        start = today if now + tolerance >= today else \
            datetime.combine(now.date() - timedelta(days=1), self.cfg.change_time, tz)
        end = datetime.combine(start.date() + timedelta(days=1), self.cfg.change_time, tz)
        return start, end

    def sleep_seconds(self, now: datetime) -> int:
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

    def _load_pending(self) -> list[dict]:
        try:
            with open(self._path("pending", "json")) as f:
                return [u for u in json.load(f) if isinstance(u, dict) and u.get("asset_id")]
        except (OSError, ValueError, TypeError):
            return []

    def _save_pending(self) -> None:
        self._write(self._path("pending", "json"), json.dumps(self._pending).encode())

    # ------------------------------------------------------------------ selection / rendering

    def render_options(self, display: str) -> RenderOptions:
        c = self.cfg
        return RenderOptions(display=display, rotate=c.rotate, max_crop=c.max_crop, palette=c.palette,
                             saturation=c.saturation, contrast=c.contrast, auto_exposure=c.auto_exposure)

    def frame_is_portrait(self, display: str) -> bool:
        w, h = DISPLAY_SIZES[display]
        if self.cfg.rotate in (90, 270):
            w, h = h, w
        return h > w

    def _readonly(self, c: Candidate) -> bool:
        """Counters cannot be written: the photo cannot take part in the rotation."""
        if c.id in self._not_writable:
            return True
        return bool(self.my_user_id and c.owner_id and c.owner_id != self.my_user_id)

    def _selectable(self) -> list[Candidate]:
        cands = self._candidates or []
        now = datetime.now(timezone.utc)
        ok = [c for c in cands if not self._readonly(c)
              and not (c.id in self._bad and now - self._bad[c.id] < BAD_ASSET_TTL)]
        return ok or cands

    def _has_alternative(self) -> bool:
        """Is there another photo than the current one? (not in a single-photo album)"""
        return self._candidates is None or len(self._selectable()) > 1

    async def candidates(self, fresh: bool = False) -> list[Candidate]:
        if fresh or self._candidates is None:
            self._candidates = await self.immich.candidates(self.cfg.immich_album)
            readonly = sum(1 for c in self._candidates if self._readonly(c))
            log.info("album: %d photos%s", len(self._candidates),
                     f", {readonly} of other users (left out)" if readonly else "")
        return self._candidates

    async def pick(self, display: str, exclude: str | None, fresh: bool) -> Candidate:
        c = self.cfg
        params = SelectionParams(
            skip_penalty=c.skip_penalty, rotation_window=c.rotation_window,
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
        """The buffer, if it is ready for this panel and differs from the photo on display."""
        n = self.next
        if n is None or n.display != display:
            return None
        if self.current and n.asset_id == self.current.asset_id and self._has_alternative():
            return None
        return n

    def kick(self, display: str) -> None:
        """Start (or wake up) the background task: Immich writes, then buffer preparation."""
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
            try:
                await self._flush_updates()
            except Exception as exc:
                errors.append(f"writing counters: {type(exc).__name__}: {exc}")
                log.warning("writing counters to Immich failed: %s", exc)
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
                if not self._pending and self.usable_next(self._bg_display):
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
            if any(p not in perms for p in OPTIONAL_PERMISSIONS):
                log.info("no user.read permission: photos of other users are only left out after a first "
                         "failed write of their counters")
        for p in problems:
            log.error(p)
        self.permission_problems = problems
        self.my_user_id = await self.immich.my_user_id()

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
        self.next = Slot(chosen.id, display)
        self._save_slot("next", self.next, bmp)
        log.info("buffer ready: %s (%s)", chosen.id, display)

    async def _flush_updates(self) -> None:
        while self._pending:
            u = self._pending[0]
            try:
                await self.immich.bump(u["asset_id"], shown=u.get("shown", 0), skipped=u.get("skipped", 0),
                                       when=datetime.fromisoformat(u["when"]) if u.get("when") else None)
                for c in self._candidates or []:  # keep the local copy consistent without reloading
                    if c.id == u["asset_id"]:
                        c.shown += u.get("shown", 0)
                        c.skipped += u.get("skipped", 0)
            except NotWritable as exc:
                self._not_writable.add(u["asset_id"])
                log.warning("Immich refuses to store the counters of %s (%s): photo of another user, or "
                            "deleted. It is left out of the rotation.", u["asset_id"], exc)
            except httpx.HTTPStatusError as exc:
                if exc.response.status_code not in (400, 404, 422):
                    raise  # 401/403 (API key), 5xx…: keep the update for later
                log.error("update dropped for %s: HTTP %s %s", u["asset_id"],
                          exc.response.status_code, exc.response.text[:200])
            self._pending.pop(0)
            self._save_pending()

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

    def _image_reply(self, slot: Slot, bmp: bytes, sleep: int) -> Reply:
        return Reply(200, bmp, {
            "Content-Type": "image/bmp",
            "ETag": slot.etag(),
            "Cache-Control": "no-cache",
            "X-OpenPaper-Sleep-Seconds": str(sleep),
        })

    @staticmethod
    def _not_modified(etag: str, sleep: int) -> Reply:
        return Reply(304, headers={"ETag": etag, "X-OpenPaper-Sleep-Seconds": str(sleep)})

    def _switch(self, ready: Slot, period: int, skip: bool, now: datetime) -> Reply | None:
        """The buffer becomes the current photo (synchronous code: atomic for asyncio)."""
        bmp = self._read_bmp("next")
        if bmp is None:  # cache wiped in the meantime
            self.next = None
            return None
        previous = self.current
        new = Slot(ready.asset_id, ready.display, period)
        self._save_slot("current", new, bmp)
        self._remove(self._path("next", "json"), self._path("next", "bmp"))
        self.current, self.next = new, None
        self._pending.append({"asset_id": new.asset_id, "shown": 1, "when": now.isoformat()})
        if skip and previous and previous.asset_id != new.asset_id:
            self._pending.append({"asset_id": previous.asset_id, "skipped": 1})
        self._save_pending()
        log.info("%s: %s -> %s", "skip" if skip else "new photo",
                 previous.asset_id if previous else None, new.asset_id)
        self.kick(new.display)
        return self._image_reply(new, bmp, self.sleep_seconds(now))

    async def _resend_current(self, display: str, now: datetime) -> Reply | None:
        """The frame has no image (double press, after an error): send today's photo again.

        None if it is not available in time (render too slow, photo deleted…)."""
        slot = self.current
        bmp = self._read_bmp("current") if slot.display == display else None
        if bmp is None:
            async def job() -> bytes:
                data = await self.render_asset(slot.asset_id, display)
                if self.current is slot:
                    slot.display = display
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

        period_start, _ = self.period_bounds(now)
        period = int(period_start.timestamp())

        async with self.lock:
            # The frame is right about what it shows (local cache lost, failed download…)
            if shown_by_frame and (not self.current or (self.current.asset_id, self.current.period) != shown_by_frame):
                self.current = Slot(shown_by_frame[0], display, shown_by_frame[1])
                self._save_slot("current", self.current)  # the cached image is not the right one any more

            skip = wake == "button" and self.current is not None
            due = self.current is None or self.current.period < period

            if not skip and not due:
                if shown_by_frame:
                    return self._not_modified(self.current.etag(), self.sleep_seconds(now))
                reply = await self._resend_current(display, now)
                if reply is not None:
                    return reply
                # otherwise: better move on to the next photo than show an error

            ready = self.usable_next(display)
            if ready is not None:
                reply = self._switch(ready, period, skip, now)
                if reply is not None:
                    return reply

        # No buffer ready (start-up, Immich unavailable…): wait a little for the background task
        self.kick(display)
        if await self._wait_for_next(display, INLINE_WAIT_SECONDS):
            async with self.lock:
                ready = self.usable_next(display)
                if ready is not None:
                    reply = self._switch(ready, period, skip, now)
                    if reply is not None:
                        return reply

        log.warning("no image ready for the frame, it will retry in %d s", RETRY_SECONDS)
        if shown_by_frame:  # it keeps its photo and comes back later
            return self._not_modified(f'"{shown_by_frame[0]}@{shown_by_frame[1]}"', RETRY_SECONDS)
        bmp = self._read_bmp("current") if self.current and self.current.display == display else None
        if bmp is not None:  # yesterday's photo is better than an error message
            return self._image_reply(self.current, bmp, RETRY_SECONDS)
        return Reply(503, b"image not ready yet", {"Retry-After": str(RETRY_SECONDS)})

    # ------------------------------------------------------------------ status

    def status(self) -> dict:
        now = self.now()
        start, end = self.period_bounds(now)
        cands = self._candidates
        warnings = list(self.permission_problems)
        if cands is not None:
            readonly = sum(1 for c in cands if self._readonly(c))
            if readonly:
                warnings.append(f"{readonly} photo(s) of other users left out (counters cannot be written)")
        bad = [k for k, t in self._bad.items() if datetime.now(timezone.utc) - t < BAD_ASSET_TTL]
        if bad:
            warnings.append("unreadable photos left out for 6 h: " + ", ".join(bad))
        return {
            "now": now.isoformat(timespec="seconds"),
            "period": [start.isoformat(timespec="minutes"), end.isoformat(timespec="minutes")],
            "current": asdict(self.current) if self.current else None,
            "next": asdict(self.next) if self.next else None,
            "pendingImmichUpdates": len(self._pending),
            "lastError": self.last_error,
            "warnings": warnings,
            "frame": self.telemetry,
            "album": None if cands is None else {
                "photos": len(cands),
                "neverShown": sum(1 for c in cands if c.shown == 0 and not self._readonly(c)),
            },
        }
