"""Local EAN/UPC retail barcode decoding backed by Pillow and zxing-cpp."""

import asyncio
import io
import logging
from weakref import WeakKeyDictionary

lazy import zxingcpp
lazy from PIL import Image, ImageOps

logger = logging.getLogger(__name__)

_MAX_BARCODE_IMAGE_PIXELS = 25_000_000
_MAX_BARCODE_DIM = 2400
_BARCODE_DECODE_CONCURRENCY = 2
_BARCODE_DECODE_TIMEOUT_SECONDS = 15.0
_BARCODE_SEMAPHORES: WeakKeyDictionary[asyncio.AbstractEventLoop, asyncio.Semaphore] = (
    WeakKeyDictionary()
)


def _retail_formats() -> tuple[zxingcpp.BarcodeFormat, ...]:
    """Return supported retail barcode formats without eagerly importing zxingcpp."""
    return (
        zxingcpp.BarcodeFormat.EAN13,
        zxingcpp.BarcodeFormat.EAN8,
        zxingcpp.BarcodeFormat.UPCA,
        zxingcpp.BarcodeFormat.UPCE,
    )


def _get_barcode_semaphore() -> asyncio.Semaphore:
    """Return a lazily initialized barcode decode semaphore scoped to the running event loop."""
    loop = asyncio.get_running_loop()
    sem = _BARCODE_SEMAPHORES.get(loop)
    if sem is None:
        sem = asyncio.Semaphore(_BARCODE_DECODE_CONCURRENCY)
        _BARCODE_SEMAPHORES[loop] = sem
    return sem


def _extract_digits_from_results(results: list[zxingcpp.Result]) -> str | None:
    """Return the first valid numeric retail barcode string from zxing-cpp results."""
    for res in results:
        digits = "".join(ch for ch in (res.text or "") if ch.isdigit())
        if len(digits) in (8, 12, 13, 14):
            return digits
    return None


def decode_barcode_from_image(raw_bytes: bytes) -> str | None:
    """Decode an EAN/UPC retail barcode from raw image bytes using Pillow and zxing-cpp.

    Intent:
        Extract retail barcodes locally without LLM calls while bounding memory
        usage and pixel work on untrusted image uploads.

    Constraints:
        - Rejects images exceeding ``_MAX_BARCODE_IMAGE_PIXELS`` before decoding pixels.
        - Downscales images larger than ``_MAX_BARCODE_DIM`` before running zxing-cpp.
    """
    try:
        with Image.open(io.BytesIO(raw_bytes)) as img:
            if img.width * img.height > _MAX_BARCODE_IMAGE_PIXELS:
                logger.warning(
                    "Skipping barcode decode for oversized image (%dx%d pixels)",
                    img.width,
                    img.height,
                )
                return None

            transposed = ImageOps.exif_transpose(img)
            try:
                if max(transposed.size) > _MAX_BARCODE_DIM:
                    transposed.thumbnail((_MAX_BARCODE_DIM, _MAX_BARCODE_DIM))
                if transposed.mode not in ("RGB", "L"):
                    normalized = transposed.convert("RGB")
                else:
                    normalized = transposed

                try:
                    retail_formats = _retail_formats()
                    results = zxingcpp.read_barcodes(normalized, formats=retail_formats)
                    code = _extract_digits_from_results(results)
                    if code:
                        return code

                    # Fallback pass with grayscale + autocontrast for dim or low-contrast photos
                    with (
                        normalized.convert("L") as gray_base,
                        ImageOps.autocontrast(gray_base) as gray,
                    ):
                        results = zxingcpp.read_barcodes(gray, formats=retail_formats)
                        return _extract_digits_from_results(results)
                finally:
                    if normalized is not transposed:
                        normalized.close()
            finally:
                if transposed is not img:
                    transposed.close()
    except Image.DecompressionBombError, OSError, ValueError:
        logger.warning("Failed to decode barcode from invalid or oversized image bytes")
        return None
    except RuntimeError:
        logger.exception("Unexpected runtime error decoding barcode from image bytes")
        return None


async def decode_barcode_async(raw_bytes: bytes) -> str | None:
    """Run local barcode decoding in a bounded worker thread with a timeout."""
    async with _get_barcode_semaphore():
        try:
            return await asyncio.wait_for(
                asyncio.to_thread(decode_barcode_from_image, raw_bytes),
                timeout=_BARCODE_DECODE_TIMEOUT_SECONDS,
            )
        except TimeoutError:
            logger.warning(
                "Local barcode decode timed out after %.1fs",
                _BARCODE_DECODE_TIMEOUT_SECONDS,
            )
            return None
