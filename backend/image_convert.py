"""iPhone photos (HEIC / HEIF) -> JPEG on upload (2026-12-09, per Shruti:
"my phone gives photos in heic format, it's not uploading on the website").

Browsers other than Safari can't show HEIC, and our uploads only accepted
JPG / PNG / WEBP. Every photo upload passes through to_jpeg_if_heic(): HEIC
comes out as a JPEG (turned the right way up, longest side 2400 px), anything
else is returned unchanged.
"""
import io
import logging

logger = logging.getLogger(__name__)

HEIC_BRANDS = (b"heic", b"heix", b"hevc", b"hevx", b"heim", b"heis", b"hevm", b"hevs", b"mif1", b"msf1")
HEIC_MIMES = ("image/heic", "image/heif", "image/heic-sequence", "image/heif-sequence")


def is_heic(raw: bytes, mime: str = "", filename: str = "") -> bool:
    if raw[4:8] == b"ftyp" and raw[8:12] in HEIC_BRANDS:
        return True
    if (mime or "").lower() in HEIC_MIMES:
        return True
    return (filename or "").lower().endswith((".heic", ".heif"))


def to_jpeg_if_heic(raw: bytes, mime: str = "", filename: str = ""):
    """Returns (bytes, mime). Unchanged unless it's a HEIC / HEIF photo."""
    if not raw or not is_heic(raw, mime, filename):
        return raw, mime
    try:
        import pillow_heif
        from PIL import Image, ImageOps
        pillow_heif.register_heif_opener()
        im = Image.open(io.BytesIO(raw))
        im = ImageOps.exif_transpose(im).convert("RGB")
        im.thumbnail((2400, 2400))
        out = io.BytesIO()
        im.save(out, "JPEG", quality=85, optimize=True)
        return out.getvalue(), "image/jpeg"
    except Exception:
        logger.exception("Couldn't convert a HEIC photo to JPEG")
        return raw, mime
