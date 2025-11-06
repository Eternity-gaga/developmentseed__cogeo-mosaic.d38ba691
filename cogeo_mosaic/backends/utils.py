"""cogeo-mosaic.backends utility functions."""

import hashlib
import json
import zlib
from typing import Any


def _compress_gz_json(data: str) ->bytes:
    """TODO: Implement this function"""
    compressor = zlib.compressobj(level=9, wbits=16 + zlib.MAX_WBITS)
    compressed = compressor.compress(data.encode())
    compressed += compressor.flush()
    return compressed


def _decompress_gz(gzip_buffer: bytes):
    return zlib.decompress(gzip_buffer, zlib.MAX_WBITS | 16).decode()


def get_hash(**kwargs: Any) -> str:
    """Create hash from a dict."""
    return hashlib.sha224(
        json.dumps(kwargs, sort_keys=True, default=str).encode()
    ).hexdigest()
