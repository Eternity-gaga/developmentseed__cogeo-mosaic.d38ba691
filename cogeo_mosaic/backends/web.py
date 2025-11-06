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

    # Because the HttpBackend is a Read-Only backend, there is no need for
    # mosaic_def to be in the init method.
    mosaic_def: MosaicJSON = attr.ib(init=False, default=None)

    _backend_name = "HTTP"

    @cached(  # type: ignore
        TTLCache(maxsize=cache_config.maxsize, ttl=cache_config.ttl),
        key=lambda self: hashkey(self.input),
    )
    def _read(self) -> MosaicJSON:
        """Get mosaicjson document."""
        try:
            response = httpx.get(self.input)
            response.raise_for_status()
        except httpx.HTTPStatusError as exc:
            raise MosaicError(f"HTTP error {exc.response.status_code} for {self.input}") from exc
        except httpx.RequestError as exc:
            raise MosaicError(f"Error requesting {self.input}: {exc}") from exc

        content = response.content
        if response.headers.get("Content-Encoding") == "gzip":
            content = _decompress_gz(content)

        try:
            mosaic_json = json.loads(content)
        except json.JSONDecodeError as exc:
            raise MosaicError(f"Invalid JSON content from {self.input}") from exc

        return MosaicJSON(mosaic_json)

    def write(self, overwrite: bool = True):
        """Write mosaicjson document."""
        raise NotImplementedError

    def update(
        self,
        features: Sequence[Dict],
        add_first: bool = True,
        quiet: bool = False,
        **kwargs,
    ):
        """Update the mosaicjson document."""
        raise NotImplementedError
