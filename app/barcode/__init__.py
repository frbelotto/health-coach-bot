"""Barcode decoding and Open Food Facts HTTP client package (Layer 1 public facade)."""

from __future__ import annotations

from app.barcode.client import (
    OPENFOODFACTS_API_URL,
    OPENFOODFACTS_CONTRIBUTE_URL,
    OPENFOODFACTS_FIELDS,
    OPENFOODFACTS_PRODUCT_URL,
    BarcodeLookupResult,
    BarcodeLookupStatus,
    BarcodeProduct,
    fetch_openfoodfacts_product,
)
from app.barcode.decoder import decode_barcode_async, decode_barcode_from_image

__all__ = [
    "OPENFOODFACTS_API_URL",
    "OPENFOODFACTS_CONTRIBUTE_URL",
    "OPENFOODFACTS_FIELDS",
    "OPENFOODFACTS_PRODUCT_URL",
    "BarcodeLookupResult",
    "BarcodeLookupStatus",
    "BarcodeProduct",
    "decode_barcode_async",
    "decode_barcode_from_image",
    "fetch_openfoodfacts_product",
]
