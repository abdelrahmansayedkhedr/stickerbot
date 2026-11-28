"""Core conversion logic: any image/video -> WhatsApp-ready WebP, plus .wastickers packs.

No Telegram or Flask code lives here, so everything in this module is unit-testable
on its own (see tests/test_stickers.py).

WhatsApp sticker rules (source: https://github.com/WhatsApp/stickers/blob/main/Android/README.md):
  * sticker image: exactly 512x512, WebP
  * static sticker: <= 100 KB
  * animated sticker: <= 500 KB, frame duration >= 8 ms, total duration <= 10 s
  * pack: 3 to 30 stickers, static or animated but never mixed
  * tray/cover icon: 96x96 PNG, <= 50 KB
"""

from __future__ import annotations

import io
import os
import shutil
import struct
import subprocess
import tempfile
import time
import zipfile

from PIL import Image, ImageFilter, ImageOps

STICKER_SIZE = 512
STATIC_MAX_BYTES = 100 * 1024
ANIMATED_MAX_BYTES = 500 * 1024
COVER_SIZE = 96
COVER_MAX_BYTES = 50 * 1024
MIN_STICKERS = 3
MAX_STICKERS = 30
MAX_ANIM_SECONDS = 10.0
DEFAULT_FPS = 20

# Lower quality is tried in this order until the file fits WhatsApp's size limit.
STATIC_QUALITIES = (95, 90, 85, 80, 70, 60, 50, 40, 30)
ANIM_QUALITIES = (75, 60, 45, 30, 20)


class StickerError(Exception):
    """Raised when an input cannot be turned into a valid sticker."""


# --------------------------------------------------------------------------- ffmpeg


def ffmpeg_bin() -> str:
    """Path to an ffmpeg binary: $FFMPEG_BIN, then PATH, then the imageio-ffmpeg wheel."""
    explicit = os.environ.get("FFMPEG_BIN")
    if explicit and os.path.exists(explicit):
        return explicit
    found = shutil.which("ffmpeg")
    if found:
        return found
    try:
        import imageio_ffmpeg  # bundled static build, installed from requirements.txt

        return imageio_ffmpeg.get_ffmpeg_exe()
    except Exception as exc:  # pragma: no cover - depends on host
        raise StickerError("ffmpeg not available on this server") from exc


# --------------------------------------------------------------------------- images


def _load_rgba(data: bytes) -> Image.Image:
    try:
        im = Image.open(io.BytesIO(data))
        im.load()
    except Exception as exc:
        raise StickerError("unsupported or corrupt image") from exc
    try:
        im = ImageOps.exif_transpose(im)
    except Exception:
        pass
    if getattr(im, "is_animated", False):
        im.seek(0)
    return im.convert("RGBA")


def has_alpha(im: Image.Image) -> bool:
    """True when the image really has transparent pixels (JPEGs converted to RGBA don't)."""
    alpha = im.getchannel("A")
    return alpha.getextrema()[0] < 250


def _contain(im: Image.Image, size: int, pad: int = 0) -> Image.Image:
    """Fit the image inside a transparent square canvas without cropping it."""
    box = size - 2 * pad
    scale = min(box / im.width, box / im.height)
    w = max(1, round(im.width * scale))
    h = max(1, round(im.height * scale))
    resized = im.resize((w, h), Image.LANCZOS)
    canvas = Image.new("RGBA", (size, size), (0, 0, 0, 0))
    canvas.paste(resized, ((size - w) // 2, (size - h) // 2), resized)
    return canvas


def _with_white_stroke(im: Image.Image, width: int = 8) -> Image.Image:
    """Add the 8 px white outline WhatsApp recommends so art reads on any chat background."""
    alpha = im.getchannel("A")
    grown = alpha.filter(ImageFilter.MaxFilter(width * 2 + 1))
    stroke = Image.new("RGBA", im.size, (255, 255, 255, 0))
    stroke.putalpha(grown)
    stroke.alpha_composite(im)
    return stroke


def _encode_webp(im: Image.Image, max_bytes: int) -> bytes:
    best = b""
    for quality in STATIC_QUALITIES:
        buf = io.BytesIO()
        im.save(buf, format="WEBP", quality=quality, method=6, exact=True)
        best = buf.getvalue()
        if len(best) <= max_bytes:
            return best
    return best  # smallest attempt; caller reports the oversize instead of failing silently


def convert_static(data: bytes, *, stroke: bool = True) -> bytes:
    """Photo or PNG/WebP image -> 512x512 static WebP sticker (<= 100 KB).

    Transparent art is contained and gets a white outline; opaque photos are
    centre-cropped to a square so no white frame appears.
    """
    im = _load_rgba(data)
    if has_alpha(im):
        canvas = _contain(im, STICKER_SIZE, pad=8 if stroke else 0)
        if stroke:
            canvas = _with_white_stroke(canvas, 8)
    else:
        canvas = ImageOps.fit(im, (STICKER_SIZE, STICKER_SIZE), Image.LANCZOS)
    out = _encode_webp(canvas, STATIC_MAX_BYTES)
    if len(out) > STATIC_MAX_BYTES:
        raise StickerError("image could not be compressed under 100 KB")
    return out


def convert_animated(data: bytes, suffix: str = ".mp4", *, fps: int = DEFAULT_FPS) -> bytes:
    """Video / GIF / animated WebP -> animated WebP sticker (<= 500 KB, <= 10 s)."""
    suffix = suffix if suffix.startswith(".") else "." + suffix
    with tempfile.TemporaryDirectory() as td:
        src = os.path.join(td, "input" + suffix)
        with open(src, "wb") as fh:
            fh.write(data)
        vf = (
            f"fps={fps},scale={STICKER_SIZE}:{STICKER_SIZE}:force_original_aspect_ratio=decrease,"
            f"pad={STICKER_SIZE}:{STICKER_SIZE}:(ow-iw)/2:(oh-ih)/2:color=0x00000000"
        )
        last = b""
        for quality in ANIM_QUALITIES:
            out = os.path.join(td, f"out-{quality}.webp")
            cmd = [
                ffmpeg_bin(), "-y", "-v", "error",
                "-i", src,
                "-t", str(MAX_ANIM_SECONDS),
                "-vf", vf,
                "-an",
                "-pix_fmt", "yuva420p",
                "-c:v", "libwebp_anim",
                "-q:v", str(quality),
                "-compression_level", "6",
                "-loop", "0",
                out,
            ]
            proc = subprocess.run(cmd, capture_output=True, timeout=180)
            if proc.returncode != 0:
                raise StickerError(
                    "video conversion failed: " + proc.stderr.decode("utf-8", "replace")[-300:]
                )
            with open(out, "rb") as fh:
                last = fh.read()
            if len(last) <= ANIMATED_MAX_BYTES:
                return last
        if len(last) > ANIMATED_MAX_BYTES:
            raise StickerError("video could not be compressed under 500 KB")
        return last


# --------------------------------------------------------------------------- pack


def make_cover(sticker: bytes, size: int = COVER_SIZE) -> bytes:
    """96x96 PNG tray icon taken from the first sticker."""
    im = _load_rgba(sticker)
    canvas = Image.new("RGBA", (size, size), (0, 0, 0, 0))
    fitted = _contain(im, size)
    canvas.alpha_composite(fitted)
    buf = io.BytesIO()
    canvas.save(buf, format="PNG", optimize=True)
    out = buf.getvalue()
    if len(out) > COVER_MAX_BYTES:  # practically never happens at 96 px
        buf = io.BytesIO()
        canvas.convert("RGB").save(buf, format="PNG", optimize=True)
        out = buf.getvalue()
    return out


def clean_title(title: str, fallback: str = "Stickers") -> str:
    title = " ".join((title or "").split())
    return (title or fallback)[:128]


def build_wastickers(stickers: list[bytes], title: str, author: str = "Instinct") -> bytes:
    """Pack stickers into a .wastickers file (a flat zip Sticker maker can import)."""
    if len(stickers) < MIN_STICKERS:
        raise StickerError(f"a pack needs at least {MIN_STICKERS} stickers")
    if len(stickers) > MAX_STICKERS:
        raise StickerError(f"a pack holds at most {MAX_STICKERS} stickers")
    buf = io.BytesIO()
    base = int(time.time())
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_STORED) as zf:
        zf.writestr("author.txt", (author or "Instinct").strip()[:128])
        zf.writestr("title.txt", clean_title(title))
        zf.writestr("cover.png", make_cover(stickers[0]))
        for i, sticker in enumerate(stickers):
            zf.writestr(f"{base + i}.webp", sticker)
    return buf.getvalue()


def webp_frame_durations(blob: bytes) -> list[int]:
    """Per-frame durations (ms) of an animated WebP, read straight from its ANMF chunks."""
    if len(blob) < 12 or blob[:4] != b"RIFF" or blob[8:12] != b"WEBP":
        return []
    durations: list[int] = []
    pos = 12
    while pos + 8 <= len(blob):
        chunk_id = blob[pos:pos + 4]
        size = struct.unpack("<I", blob[pos + 4:pos + 8])[0]
        if chunk_id == b"ANMF" and size >= 16:
            durations.append(int.from_bytes(blob[pos + 8 + 12:pos + 8 + 15], "little"))
        pos += 8 + size + (size & 1)
    return durations


def validate_wastickers(blob: bytes) -> list[str]:
    """Return a list of problems with a .wastickers blob (empty list == valid)."""
    problems: list[str] = []
    try:
        zf = zipfile.ZipFile(io.BytesIO(blob))
    except Exception:
        return ["not a zip file"]
    names = zf.namelist()
    for required in ("author.txt", "title.txt", "cover.png"):
        if required not in names:
            problems.append(f"missing {required}")
    stickers = [n for n in names if n.lower().endswith(".webp")]
    if not (MIN_STICKERS <= len(stickers) <= MAX_STICKERS):
        problems.append(f"{len(stickers)} stickers (need {MIN_STICKERS}-{MAX_STICKERS})")
    animated_flags = set()
    for name in stickers:
        raw = zf.read(name)
        if len(raw) > ANIMATED_MAX_BYTES:
            problems.append(f"{name} is {len(raw)} bytes")
        try:
            im = Image.open(io.BytesIO(raw))
            if im.size != (STICKER_SIZE, STICKER_SIZE):
                problems.append(f"{name} is {im.size}")
            animated = bool(getattr(im, "is_animated", False))
            animated_flags.add(animated)
            if animated:
                durations = webp_frame_durations(raw)
                if not durations or min(durations) < 8:
                    problems.append(f"{name} has frames shorter than 8 ms")
                elif sum(durations) > MAX_ANIM_SECONDS * 1000 + 50:
                    problems.append(f"{name} runs longer than {MAX_ANIM_SECONDS:g} s")
        except Exception:
            problems.append(f"{name} is not a readable image")
    if len(animated_flags) > 1:
        problems.append("pack mixes static and animated stickers")
    if "cover.png" in names:
        cover = Image.open(io.BytesIO(zf.read("cover.png")))
        if cover.size != (COVER_SIZE, COVER_SIZE):
            problems.append(f"cover is {cover.size}")
    return problems
