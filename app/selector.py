"""Choice of the next photo.

How it works:
  1. Rotation: each photo has a wear score = times shown + SKIP_PENALTY x times skipped.
     The pick is made among the least worn photos only (score < minimum + ROTATION_WINDOW).
     A photo just added to the album (score 0) therefore jumps the queue,
     and a photo that is often skipped comes back less often.
  2. New photos: if that group holds never shown photos taken less than FRESH_DAYS days ago,
     the most recent one wins. A photo taken yesterday and added to the album shows up at
     the next change.
  3. Recency: otherwise, a weighted draw; the weight decreases with the age of the photo
     (half-life RECENCY_HALF_LIFE_DAYS, floor RECENCY_FLOOR). Recent photos come first:
     a "photo of the day" feeling.
  4. Orientation: a photo whose orientation does not match the frame is less likely
     (it would be heavily cropped or shown with margins).
"""
from __future__ import annotations

import random
from dataclasses import dataclass
from datetime import datetime


@dataclass
class Candidate:
    id: str
    taken_at: datetime
    shown: int = 0
    skipped: int = 0
    last_shown: datetime | None = None
    width: int | None = None
    height: int | None = None
    owner_id: str | None = None

    def wear(self, skip_penalty: float) -> float:
        return self.shown + skip_penalty * self.skipped


@dataclass
class SelectionParams:
    skip_penalty: float = 1.0
    rotation_window: float = 1.0
    recency_half_life_days: float = 60.0
    recency_floor: float = 0.05
    orientation_mismatch_weight: float = 0.3
    fresh_days: float = 30.0
    frame_is_portrait: bool | None = None


def weight(c: Candidate, now: datetime, p: SelectionParams) -> float:
    age_days = max(0.0, (now - c.taken_at).total_seconds() / 86400)
    recency = 0.5 ** (age_days / p.recency_half_life_days) if p.recency_half_life_days > 0 else 1.0
    w = p.recency_floor + (1 - p.recency_floor) * recency
    if p.frame_is_portrait is not None and c.width and c.height and c.width != c.height:
        if (c.height > c.width) != p.frame_is_portrait:
            w *= p.orientation_mismatch_weight
    return max(w, 1e-9)


def choose(candidates: list[Candidate], now: datetime, p: SelectionParams,
           exclude: set[str] = frozenset(), rng: random.Random | None = None) -> Candidate | None:
    rng = rng or random.Random()
    pool = [c for c in candidates if c.id not in exclude] or list(candidates)
    if not pool:
        return None
    floor = min(c.wear(p.skip_penalty) for c in pool)
    pool = [c for c in pool if c.wear(p.skip_penalty) < floor + p.rotation_window]
    fresh = [c for c in pool if c.shown == 0 and c.skipped == 0
             and (now - c.taken_at).total_seconds() <= p.fresh_days * 86400]
    if fresh:
        return max(fresh, key=lambda c: c.taken_at)
    weights = [weight(c, now, p) for c in pool]
    return rng.choices(pool, weights=weights, k=1)[0]
