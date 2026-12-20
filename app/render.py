"""Turn a photo into an image for the Spectra 6 E Ink panel of paperlesspaper OpenPaper frames.

Output: a pre-dithered 4-bit BMP, the exact format produced by the "BMP herunterladen" button
of the offline firmware web UI. The frame shows it as is, without any processing on the
ESP32 (fast, hence battery friendly).

Format expected by the firmware (src/main.cpp, convertBmp):
  - 4 bits per pixel, uncompressed, stored top-down (negative height)
  - exactly the panel size: 800x480 (7.3") or 1200x1600 (13.3", portrait)
  - each pixel holds the panel colour code directly:
      0 black, 1 blue, 2 green, 3 red, 5 yellow, 6 white
"""
from __future__ import annotations

import io
import struct
from dataclasses import dataclass

import numpy as np
from PIL import Image, ImageCms, ImageOps

# Version of the processing: bump it when the output changes, so that the images prepared by
# the previous version are rendered again (see FrameService.render_key)
RENDER_VERSION = 2

# Image size expected by the firmware, per panel type (X-OpenPaper-Display request header)
DISPLAY_SIZES = {
    "epd7": (800, 480),
    "epd13": (1200, 1600),
}

# Colours measured on the panel, from the calibrated profile of the offline firmware
# (web/src/profiles/new.json, palette "Spectra 6 Profil (kalibriert)", the default one).
# The "measured" values are corrected by the lighting matrix of the profile,
# as GeneratePicture.buildPaletteFromProfile() does.
_MEASURED = {
    "black": (21, 19, 32),
    "white": (140, 150, 152),
    "blue": (39, 72, 125),
    "green": (51, 66, 59),
    "red": (87, 24, 17),
    "yellow": (147, 132, 49),
}
_LIGHTING_GAIN = (1.5757471560789704, 1.462321708089455, 1.3800690943975873)

# "Spectra 6 Custom" palette of the web UI (more saturated, less realistic)
_CUSTOM = {
    "black": (0x1F, 0x22, 0x26),
    "white": (0xD6, 0xD6, 0xD6),
    "blue": (0x41, 0x6C, 0xE1),
    "green": (0x06, 0x74, 0x06),
    "red": (0xEA, 0x48, 0x43),
    "yellow": (0xDB, 0xD5, 0x29),
}

DEVICE_CODES = {"black": 0, "blue": 1, "green": 2, "red": 3, "yellow": 5, "white": 6}
COLOR_ORDER = ["black", "white", "blue", "green", "red", "yellow"]


def palette_colors(name: str) -> dict[str, tuple[int, int, int]]:
    if name == "custom":
        return dict(_CUSTOM)
    return {
        k: tuple(int(round(min(255.0, c * g))) for c, g in zip(v, _LIGHTING_GAIN, strict=True))
        for k, v in _MEASURED.items()
    }


@dataclass
class RenderOptions:
    display: str = "epd13"
    rotate: int = 0
    max_crop: float = 0.40
    palette: str = "calibrated"
    # Black and white photo (mean chroma below the threshold): dither to black and white only,
    # otherwise green and blue end up used as "dark greys" and tint the picture.
    # Real black and white photos are close to 0; indoor colour photos (white walls, a little
    # colour) go down to 0.04, so the threshold must stay well below that.
    mono_threshold: float = 0.02


@dataclass
class FaceBox:
    """Face bounding box, in normalised 0..1 coordinates."""
    x1: float
    y1: float
    x2: float
    y2: float


# ----------------------------------------------------------------------------- colour

_SRGB = ImageCms.createProfile("sRGB")


def _open_srgb(image_bytes: bytes, max_side: int) -> Image.Image:
    """Open the photo, apply the EXIF orientation and convert it to sRGB using its ICC profile.

    Immich previews of smartphone photos are often Display P3 (embedded profile): read as
    sRGB, their colours would be wrong (oversaturated).
    """
    img = Image.open(io.BytesIO(image_bytes))
    icc = img.info.get("icc_profile")
    # Decode JPEGs directly at a reduced resolution (much faster, less memory)
    img.draft("RGB", (max_side * 2, max_side * 2))
    img = ImageOps.exif_transpose(img)
    if icc and img.mode in ("RGB", "CMYK", "L"):
        try:
            src = ImageCms.ImageCmsProfile(io.BytesIO(icc))
            return ImageCms.profileToProfile(img, src, _SRGB, outputMode="RGB")
        except Exception:  # unreadable profile: assume sRGB
            pass
    return img.convert("RGB")


# ----------------------------------------------------------------------------- framing

def _fit(img: Image.Image, size: tuple[int, int], max_crop: float, faces: list[FaceBox]):
    """Return (resized photo, position on the canvas)."""
    W, H = size
    w, h = img.size
    cover = max(W / w, H / h)
    lost = 1.0 - (W * H) / (w * h * cover * cover)

    if lost <= max_crop:
        # Crop: a window of the panel's aspect ratio, centred on the faces if there are any.
        # Rounding can make it larger than the photo by a hair: Pillow rejects a box past the photo.
        cw, ch = min(W / cover, w), min(H / cover, h)
        if faces:
            fx = (min(f.x1 for f in faces) + max(f.x2 for f in faces)) / 2 * w
            fy = (min(f.y1 for f in faces) + max(f.y2 for f in faces)) / 2 * h
            # slight upward bias: better cut legs than heads
            fy -= 0.08 * ch
        else:
            fx, fy = w / 2, h / 2
        left = max(0.0, min(fx - cw / 2, w - cw))
        top = max(0.0, min(fy - ch / 2, h - ch))
        box = (left, top, left + cw, top + ch)
        return img.resize((W, H), Image.Resampling.LANCZOS, box=box, reducing_gap=3.0), (0, 0)

    # Otherwise show the whole photo, with white ("paper") margins
    scale = min(W / w, H / h)
    nw, nh = max(1, round(w * scale)), max(1, round(h * scale))
    photo = img.resize((nw, nh), Image.Resampling.LANCZOS, reducing_gap=3.0)
    return photo, ((W - nw) // 2, (H - nh) // 2)


# ----------------------------------------------------------------------------- tone
#
# The processing of the image tool of the offline firmware web UI, with its default settings
# (palette "Spectra 6 Profil (kalibriert)", automatic settings, Floyd-Steinberg): the settings of
# GeneratePicture.computeProfileAwareDitherOptions(), applied as epdoptimize 1.2.0 does
# (applyToneMapping, applyDynamicRangeCompression). Side by side on the panel, its output looks
# better than our earlier processing (levels stretch, gamma exposure, dithering in linear light).
#
# Quirks of the tool, kept since they are part of what was compared:
#  - the colours of its profile have no id, so the settings computed from the measured white,
#    black and saturation of the panel always get their default value (highlight compression
#    -0.5, no extra saturation for the dull pigments);
#  - it asks for a "percentile" levels stretch, a mode unknown to epdoptimize: the source range
#    is taken as L* 0..100.
# One difference: the automatic settings are measured on the photo only, without the margins.

# S-curve: shadows unchanged, highlights compressed (strength 0.9, highlightCompress -0.5)
_HIGHLIGHT_EXPONENT = 1 - 0.9 * -0.5
# Share of the way to the panel's black..white range (less for saturated colours, see below)
_RANGE_STRENGTH = 0.85

# sRGB -> linear light, per 8-bit value
_LINEAR = np.where(np.arange(256) / 255 > 0.04045, ((np.arange(256) / 255 + 0.055) / 1.055) ** 2.4,
                   np.arange(256) / 255 / 12.92)


def _byte(x) -> np.ndarray:
    """Math.round(clamp(x, 0, 255)): epdoptimize works on 8-bit values between the steps."""
    return np.floor(np.clip(x, 0, 255) + 0.5)


def _luma(x: np.ndarray) -> np.ndarray:
    return x[..., 0] * 0.2126 + x[..., 1] * 0.7152 + x[..., 2] * 0.0722


def _hsv_saturation(rgb: np.ndarray) -> np.ndarray:
    mx = rgb.max(axis=-1)
    return np.where(mx > 0, (mx - rgb.min(axis=-1)) / np.maximum(mx, 1e-9), 0.0)


def _auto_adjust(photo: np.ndarray) -> tuple[float, float]:
    """(exposure in stops, saturation boost) picked for the photo, as the tool does (one pixel in 16)."""
    x = photo.reshape(-1, 3)[::16].astype(np.float64) / 255
    lum = float((x[:, 0] * 0.299 + x[:, 1] * 0.587 + x[:, 2] * 0.114).mean())
    sat = float(_hsv_saturation(x).mean())
    exposure = min(0.4, max(-0.2, (0.55 - lum) * 0.5))
    saturation = 0.15 + ((0.4 - sat) * 0.5 if sat < 0.4 else 0.0)
    return exposure, saturation


def _saturate(rgb: np.ndarray, factor: float) -> np.ndarray:
    """Multiply the HSL saturation (epdoptimize applySaturation). Greys are left unchanged."""
    out = rgb.copy()
    x = rgb.reshape(-1, 3) / 255
    mx, mn = x.max(axis=1), x.min(axis=1)
    colour = mx > mn
    x, mx, mn = x[colour], mx[colour], mn[colour]
    light = (mx + mn) / 2
    delta = mx - mn
    sat = np.where(light > 0.5, delta / (2 - mx - mn), delta / np.maximum(mx + mn, 1e-6))
    r, g, b = x[:, 0], x[:, 1], x[:, 2]
    hue = np.select([mx == r, mx == g],
                    [((g - b) / delta + np.where(g < b, 6, 0)) / 6, ((b - r) / delta + 2) / 6],
                    ((r - g) / delta + 4) / 6)
    c = (1 - np.abs(2 * light - 1)) * np.clip(sat * factor, 0, 1)
    k = c * (1 - np.abs((hue * 6) % 2 - 1))
    z = np.zeros_like(c)
    sector = np.minimum(np.floor(hue * 6), 5).astype(np.intp)
    choices = [(c, k, z), (k, c, z), (z, c, k), (z, k, c), (k, z, c), (c, z, k)]
    new = np.stack([np.choose(sector, [ch[i] for ch in choices]) for i in range(3)], axis=1)
    out.reshape(-1, 3)[colour] = _byte((new + (light - c / 2)[:, None]) * 255)
    return out


def _tone_curve() -> np.ndarray:
    v = np.arange(256) / 255
    high = 0.5 + ((np.maximum(v, 0.5) - 0.5) / 0.5) ** _HIGHLIGHT_EXPONENT * 0.5
    return _byte(np.where(v <= 0.5, v, high) * 255)


_TONE_CURVE = _tone_curve()


def _tone_map(rgb: np.ndarray, exposure: float, saturation: float) -> np.ndarray:
    """Exposure, saturation, S-curve (epdoptimize applyToneMapping). rgb: 8-bit values, float."""
    x = _byte(np.arange(256) * 2.0 ** exposure)[rgb.astype(np.intp)]
    if saturation:
        x = _saturate(x, max(0.0, 1 + saturation))
    return _TONE_CURVE[x.astype(np.intp)]


def _rgb_to_lab(rgb: np.ndarray) -> np.ndarray:
    lin = _LINEAR[rgb.astype(np.intp)]
    r, g, b = lin[..., 0], lin[..., 1], lin[..., 2]
    xyz = (r * 0.4124564 + g * 0.3575761 + b * 0.1804375,
           r * 0.2126729 + g * 0.7151522 + b * 0.072175,
           r * 0.0193339 + g * 0.119192 + b * 0.9503041)
    fx, fy, fz = (np.where(t > 0.008856, np.cbrt(t), 7.787 * t + 16 / 116)
                  for t in (xyz[0] / 0.95047, xyz[1], xyz[2] / 1.08883))
    return np.stack([116 * fy - 16, 500 * (fx - fy), 200 * (fy - fz)], axis=-1)


def _lab_to_rgb(l: np.ndarray, a: np.ndarray, b: np.ndarray) -> np.ndarray:  # noqa: E741
    fy = (l + 16) / 116
    x, y, z = (np.where(t > 0.206897, t ** 3, (t - 16 / 116) / 7.787) for t in (a / 500 + fy, fy, fy - b / 200))
    x, z = x * 0.95047, z * 1.08883
    lin = np.stack([x * 3.2404542 + y * -1.5371385 + z * -0.4985314,
                    x * -0.969266 + y * 1.8760108 + z * 0.041556,
                    x * 0.0556434 + y * -0.2040259 + z * 1.0572252], axis=-1)
    srgb = np.where(lin > 0.0031308, 1.055 * np.maximum(lin, 0.0031308) ** (1 / 2.4) - 0.055, 12.92 * lin)
    return _byte(srgb * 255)


def _compress_range(rgb: np.ndarray, black, white) -> np.ndarray:
    """Bring the lightness (L*) into the panel's black..white range (epdoptimize
    applyDynamicRangeCompression, with its chroma guard). rgb: 8-bit values, float."""
    black_l = _rgb_to_lab(np.array(black, dtype=np.float64))[0]
    white_l = _rgb_to_lab(np.array(white, dtype=np.float64))[0]
    lab = _rgb_to_lab(rgb)
    l, a, b = lab[..., 0], lab[..., 1], lab[..., 2]  # noqa: E741
    target = black_l + np.clip(l / 100, 0, 1) * (white_l - black_l)
    sat = _hsv_saturation(rgb / 255)
    t = np.clip((sat - 0.18) / 0.5, 0, 1)
    amount = _RANGE_STRENGTH * (1 - t * t * (3 - 2 * t) * 0.85)   # saturated colours move less
    out = _lab_to_rgb(l + (target - l) * amount, a, b)

    # Chroma guard: a saturated colour that is lightened must not fade (keep 72 % of its saturation)
    def fits(res, src_sat, src_luma):
        return (_hsv_saturation(res / 255) >= np.maximum(0.12, src_sat * 0.72)) | (_luma(res) <= src_luma + 4)

    bad = (target > l) & (sat >= 0.16)
    bad[bad] = ~fits(out[bad], sat[bad], _luma(rgb[bad]))
    if bad.any():
        lb, tb, ab, bb = l[bad], target[bad], a[bad], b[bad]
        src_sat, src_luma = sat[bad], _luma(rgb[bad])
        low, high = np.zeros_like(lb), amount[bad]
        best = rgb[bad].copy()
        for _ in range(5):  # bisection on the amount, as epdoptimize does
            mid = (low + high) / 2
            cand = _lab_to_rgb(lb + (tb - lb) * mid, ab, bb)
            ok = fits(cand, src_sat, src_luma)
            low, high = np.where(ok, mid, low), np.where(ok, high, mid)
            best[ok] = cand[ok]
        out[bad] = best
    return out


def _process(photo: np.ndarray, colors: dict) -> np.ndarray:
    """Whole tone processing of a uint8 photo. Every step works pixel by pixel: computed once per
    distinct colour (a fraction of the pixels), which keeps the memory of a 13" render low."""
    exposure, saturation = _auto_adjust(photo)
    key = (photo[..., 0].astype(np.int32) << 16) | (photo[..., 1].astype(np.int32) << 8) | photo[..., 2]
    uniq, inverse = np.unique(key.ravel(), return_inverse=True)
    rgb = np.stack([uniq >> 16, (uniq >> 8) & 255, uniq & 255], axis=-1).astype(np.float64)
    out = _compress_range(_tone_map(rgb, exposure, saturation), colors["black"], colors["white"])
    return out.astype(np.uint8)[inverse].reshape(photo.shape)


# ----------------------------------------------------------------------------- dithering

def _dither(canvas_rgb: np.ndarray, colors: dict, names: list[str] = COLOR_ORDER) -> np.ndarray:
    """Floyd-Steinberg to the measured colours, on the sRGB values as the tool does. (In linear
    light, which assumes an ideal mix of the dots, the photos had fewer white dots and looked too
    dark on the panel.) canvas_rgb: uint8. Returns the panel colour codes (H, W)."""
    pal = np.array([colors[c] for c in names], dtype=np.float64)

    pal_img = Image.new("P", (1, 1))
    flat = [int(round(v)) for rgb in pal for v in rgb]
    flat += flat[:3] * (256 - len(names))  # unused entries: copies of black
    pal_img.putpalette(flat)

    src = Image.fromarray(canvas_rgb, "RGB")
    q = src.quantize(palette=pal_img, dither=Image.Dither.FLOYDSTEINBERG)
    idx = np.asarray(q, dtype=np.uint8)

    lut = np.full(256, DEVICE_CODES["black"], dtype=np.uint8)
    for i, name in enumerate(names):
        lut[i] = DEVICE_CODES[name]
    return lut[idx]


# ----------------------------------------------------------------------------- output

def encode_bmp4(codes: np.ndarray) -> bytes:
    """Top-down 4-bit BMP, identical to buildBmp() in the firmware web UI."""
    h, w = codes.shape
    assert w % 8 == 0, "width must be a multiple of 8 (no row padding)"
    pixels = ((codes[:, 0::2] << 4) | codes[:, 1::2]).astype(np.uint8).tobytes()
    header_size = 14 + 40 + 16 * 4
    file_header = struct.pack("<2sIHHI", b"BM", header_size + len(pixels), 0, 0, header_size)
    info = struct.pack("<IiiHHIIiiII", 40, w, -h, 1, 4, 0, len(pixels), 2835, 2835, 16, 16)
    table = bytearray()
    for i in range(16):
        r = 255 if i in (3, 5, 6) else 0
        g = 255 if i in (2, 5, 6) else 0
        b = 255 if i in (1, 6) else 0
        table += bytes((b, g, r, 0))
    return file_header + info + bytes(table) + pixels


def decode_bmp4(data: bytes) -> np.ndarray:
    """Read back the colour codes of a BMP produced by encode_bmp4 (previews, tests)."""
    offset = struct.unpack_from("<I", data, 10)[0]
    w, h = struct.unpack_from("<ii", data, 18)
    h = abs(h)
    raw = np.frombuffer(data, dtype=np.uint8, offset=offset, count=w * h // 2).reshape(h, w // 2)
    codes = np.empty((h, w), dtype=np.uint8)
    codes[:, 0::2] = raw >> 4
    codes[:, 1::2] = raw & 0x0F
    return codes


def simulate_png(bmp: bytes, palette: str = "calibrated") -> bytes:
    """PNG preview using the real (measured) colours of the panel."""
    codes = decode_bmp4(bmp)
    colors = palette_colors(palette)
    lut = np.zeros((256, 3), dtype=np.uint8)
    for name, code in DEVICE_CODES.items():
        lut[code] = colors[name]
    buf = io.BytesIO()
    Image.fromarray(lut[codes], "RGB").save(buf, "PNG", optimize=True)
    return buf.getvalue()


# ----------------------------------------------------------------------------- entry point

def render(image_bytes: bytes, opts: RenderOptions, faces: list[FaceBox] | None = None) -> bytes:
    """Photo (JPEG, PNG, WebP…) -> 4-bit BMP ready for the frame."""
    W, H = DISPLAY_SIZES[opts.display]
    canvas_size = (W, H) if opts.rotate in (0, 180) else (H, W)

    img = _open_srgb(image_bytes, max(W, H))

    photo, (ox, oy) = _fit(img, canvas_size, opts.max_crop, faces or [])
    x = np.asarray(photo, dtype=np.uint8)
    chroma = float((x.max(axis=2) - x.min(axis=2)).mean()) / 255
    mono = chroma < opts.mono_threshold
    if mono:
        x = np.repeat(_byte(_luma(x.astype(np.float32))).astype(np.uint8)[..., None], 3, axis=2)

    colors = palette_colors(opts.palette)
    x = _process(x, colors)

    # Margins: the panel's white, as is
    canvas = np.empty((canvas_size[1], canvas_size[0], 3), dtype=np.uint8)
    canvas[:] = colors["white"]
    canvas[oy:oy + x.shape[0], ox:ox + x.shape[1]] = x

    codes = _dither(canvas, colors, ["black", "white"] if mono else COLOR_ORDER)
    if opts.rotate:
        # np.rot90 turns counter-clockwise
        codes = np.ascontiguousarray(np.rot90(codes, k=opts.rotate // 90))
    assert codes.shape == (H, W)
    return encode_bmp4(codes)
