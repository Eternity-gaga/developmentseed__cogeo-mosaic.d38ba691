"""cogeo_mosaic.backends."""

from typing import Any
from urllib.parse import urlparse

from cogeo_mosaic.backends.az import ABSBackend
from cogeo_mosaic.backends.base import BaseBackend
from cogeo_mosaic.backends.dynamodb import DynamoDBBackend
from cogeo_mosaic.backends.file import FileBackend
from cogeo_mosaic.backends.gs import GCSBackend
from cogeo_mosaic.backends.memory import MemoryBackend
from cogeo_mosaic.backends.s3 import S3Backend
from cogeo_mosaic.backends.sqlite import SQLiteBackend
from cogeo_mosaic.backends.stac import STACBackend
from cogeo_mosaic.backends.web import HttpBackend


def MosaicBackend(input: str, *args: Any, **kwargs: Any) ->BaseBackend:
    """Select mosaic backend for input."""
    parsed = urlparse(input)
    scheme = parsed.scheme.lower()

    if scheme in ("s3",):
        return S3Backend(input, *args, **kwargs)
    elif scheme in ("gs",):
        return GCSBackend(input, *args, **kwargs)
    elif scheme in ("az", "abs"):
        return ABSBackend(input, *args, **kwargs)
    elif scheme == "dynamodb":
        return DynamoDBBackend(input, *args, **kwargs)
    elif scheme == "memory":
        return MemoryBackend(input, *args, **kwargs)
    elif scheme == "sqlite":
        return SQLiteBackend(input, *args, **kwargs)
    elif scheme in ("http", "https"):
        return HttpBackend(input, *args, **kwargs)
    elif scheme == "file" or scheme == "":
        # If no scheme or file scheme, use FileBackend
        return FileBackend(input, *args, **kwargs)
    else:
        # Fallback to STACBackend if input looks like a STAC catalog or JSON
        # Here we can do a simple heuristic: if input ends with .json or .geojson or .stac
        # or if scheme is unknown, try STACBackend
        if input.lower().endswith((".json", ".geojson", ".stac")):
            return STACBackend(input, *args, **kwargs)
        # Otherwise fallback to FileBackend
        return FileBackend(input, *args, **kwargs)
