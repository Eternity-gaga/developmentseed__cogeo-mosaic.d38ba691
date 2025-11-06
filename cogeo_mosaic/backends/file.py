"""cogeo-mosaic File backend."""

import json
import pathlib

import attr
from cachetools import TTLCache, cached
from cachetools.keys import hashkey

from cogeo_mosaic.backends.base import BaseBackend
from cogeo_mosaic.backends.utils import _compress_gz_json, _decompress_gz
from cogeo_mosaic.cache import cache_config
from cogeo_mosaic.errors import _FILE_EXCEPTIONS, MosaicError, MosaicExistsError
from cogeo_mosaic.mosaic import MosaicJSON


@attr.s
@attr.s
class FileBackend(BaseBackend):
    """Local File Backend Adapter"""
    _backend_name = 'File'

    def write(self, overwrite: bool=False):
        """Write mosaicjson document to a file."""
        path = pathlib.Path(self.input)
        if path.exists() and not overwrite:
            raise MosaicExistsError(f"File {self.input} already exists and overwrite is False")
        data = _compress_gz_json(self.mosaic.json)
        path.write_bytes(data)

    @cached(TTLCache(maxsize=cache_config.maxsize, ttl=cache_config.ttl),
        key=lambda self: hashkey(self.input))
    def _read(self) ->MosaicJSON:
        """Get mosaicjson document."""
        path = pathlib.Path(self.input)
        try:
            data = path.read_bytes()
        except Exception as e:
            if isinstance(e, _FILE_EXCEPTIONS):
                raise MosaicError(f"Error reading file {self.input}: {e}") from e
            else:
                raise
        json_data = _decompress_gz(data)
        return MosaicJSON(json_data)
