"""cogeo-mosaic HTTP backend.

This file is named web.py instead of http.py because http is a Python standard
lib module
"""

import json
from typing import Dict, Sequence

import attr
import httpx
from cachetools import TTLCache, cached
from cachetools.keys import hashkey

from cogeo_mosaic.backends.base import BaseBackend
from cogeo_mosaic.backends.utils import _decompress_gz
from cogeo_mosaic.cache import cache_config
from cogeo_mosaic.errors import _HTTP_EXCEPTIONS, MosaicError
from cogeo_mosaic.mosaic import MosaicJSON


@attr.s
class HttpBackend(BaseBackend):
    """Http/Https Backend Adapter"""
    mosaic_def: MosaicJSON = attr.ib(init=False, default=None)
    _backend_name = 'HTTP'

    @cached(TTLCache(maxsize=cache_config.maxsize, ttl=cache_config.ttl),
        key=lambda self: hashkey(self.input))
    def _read(self) -> MosaicJSON:
        """Get mosaicjson document."""
        try:
            with httpx.Client() as client:
                response = client.get(self.input)
                response.raise_for_status()
                content = response.content
                # Decompress if gzipped
                content = _decompress_gz(content)
                data = json.loads(content)
                self.mosaic_def = MosaicJSON(data)
                return self.mosaic_def
        except Exception as e:
            # Map HTTP exceptions to MosaicError if possible
            for exc_type in _HTTP_EXCEPTIONS:
                if isinstance(e, exc_type):
                    raise MosaicError(f"HTTP error: {e}") from e
            raise

    def write(self, overwrite: bool = True):
        """Write mosaicjson document."""
        raise MosaicError("HttpBackend does not support writing.")

    def update(self, features: Sequence[Dict], add_first: bool = True, quiet: bool = False, **kwargs):
        """Update the mosaicjson document."""
        raise MosaicError("HttpBackend does not support updating.")
