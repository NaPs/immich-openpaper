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
    saturation: float = 0.25
    contrast: float = 0.15
    auto_exposure: bool = True
    linear_dither: bool = True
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
        # Crop: a window of the panel's aspect ratio, centred on the faces if there are any
        cw, ch = W / cover, H / cover
        if faces:
            fx = (min(f.x1 for f in faces) + max(f.x2 for f in faces)) / 2 * w
            fy = (min(f.y1 for f in faces) + max(f.y2 for f in faces)) / 2 * h
            # slight upward bias: better cut legs than heads
            fy -= 0.08 * ch
        else:
            fx, fy = w / 2, h / 2
        left = min(max(fx - cw / 2, 0), w - cw)
        top = min(max(fy - ch / 2, 0), h - ch)
        box = (left, top, left + cw, top + ch)
        return img.resize((W, H), Image.Resampling.LANCZOS, box=box, reducing_gap=3.0), (0, 0)

    # Otherwise show the whole photo, with white ("paper") margins
    scale = min(W / w, H / h)
    nw, nh = max(1, round(w * scale)), max(1, round(h * scale))
    photo = img.resize((nw, nh), Image.Resampling.LANCZOS, reducing_gap=3.0)
    return photo, ((W - nw) // 2, (H - nh) // 2)


# ----------------------------------------------------------------------------- tone

def _luma(x: np.ndarray) -> np.ndarray:
    return x[..., 0] * 0.2126 + x[..., 1] * 0.7152 + x[..., 2] * 0.0722


def _tone_map(rgb: np.ndarray, opts: RenderOptions) -> np.ndarray:
    """Adjustments for a reflective, low dynamic range display. rgb: float 0..1."""
    x = rgb
    lum = _luma(x)

    # 1. Levels stretch on percentiles (as epdoptimize does, strength 0.85)
    lo, hi = np.percentile(lum, [0.3, 99.9])
    if hi - lo > 0.05:
        stretched = (x - lo) / (hi - lo)
        x = np.clip(x + 0.85 * (stretched - x), 0, 1)

    # 2. Auto exposure: bring the mean luminance towards 0.5 (gamma on luminance)
    if opts.auto_exposure:
        lum = _luma(x)
        mean = float(np.clip(lum.mean(), 0.05, 0.95))
        gamma = np.log(0.5) / np.log(mean)
        gamma = 1 + (float(np.clip(gamma, 0.7, 1.4)) - 1) * 0.6
        new_lum = np.power(np.clip(lum, 1e-4, 1), gamma)
        x = np.clip(x * (new_lum / np.clip(lum, 1e-4, None))[..., None], 0, 1)

    # 3. S-curve for contrast
    if opts.contrast:
        s = x * x * (3 - 2 * x)
        x = x + opts.contrast * (s - x)

    # 4. Saturation (E Ink pigments are dull)
    if opts.saturation:
        lum = _luma(x)[..., None]
        x = np.clip(lum + (x - lum) * (1 + opts.saturation), 0, 1)

    return x


# ----------------------------------------------------------------------------- dithering

def _srgb_to_linear8(a: np.ndarray) -> np.ndarray:
    """0..255 sRGB -> 0..255 linear light (so that the optical mix of the dots is right)."""
    a = a / 255.0
    lin = np.where(a <= 0.04045, a / 12.92, ((a + 0.055) / 1.055) ** 2.4)
    return lin * 255.0


def _dither(canvas_rgb: np.ndarray, colors: dict, linear: bool, names: list[str] = COLOR_ORDER) -> np.ndarray:
    """Floyd-Steinberg to the measured colours. Returns the panel colour codes (H, W)."""
    pal = np.array([colors[c] for c in names], dtype=np.float64)
    img = canvas_rgb
    if linear:
        img = _srgb_to_linear8(img)
        pal = _srgb_to_linear8(pal)

    pal_img = Image.new("P", (1, 1))
    flat = [int(round(v)) for rgb in pal for v in rgb]
    flat += flat[:3] * (256 - len(names))  # unused entries: copies of black
    pal_img.putpalette(flat)

    src = Image.fromarray(np.clip(np.rint(img), 0, 255).astype(np.uint8), "RGB")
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
    x = np.asarray(photo, dtype=np.float32) / 255.0
    chroma = float((x.max(axis=2) - x.min(axis=2)).mean())
    mono = chroma < opts.mono_threshold
    if mono:
        x = np.repeat(_luma(x)[..., None], 3, axis=2)
    x = _tone_map(x, opts)

    colors = palette_colors(opts.palette)
    black = np.array(colors["black"], dtype=np.float32)
    white = np.array(colors["white"], dtype=np.float32)
    # Compress the range into what the panel can really show (its actual black and "paper" white)
    x = black + x * (white - black)

    canvas = np.empty((canvas_size[1], canvas_size[0], 3), dtype=np.float32)
    canvas[:] = white
    canvas[oy:oy + x.shape[0], ox:ox + x.shape[1]] = x

    codes = _dither(canvas, colors, opts.linear_dither, ["black", "white"] if mono else COLOR_ORDER)
    if opts.rotate:
        # np.rot90 turns counter-clockwise
        codes = np.ascontiguousarray(np.rot90(codes, k=opts.rotate // 90))
    assert codes.shape == (H, W)
    return encode_bmp4(codes)
