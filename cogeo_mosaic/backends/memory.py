"""cogeo-mosaic In-Memory backend."""


import attr

from cogeo_mosaic.backends.base import BaseBackend
from cogeo_mosaic.mosaic import MosaicJSON


@attr.s
@attr.s
class MemoryBackend(BaseBackend):
    """InMemory Backend Adapter

    Examples:
        >>> with MemoryBackend(mosaicJSON) as mosaic:
                mosaic.tile(0, 0, 0)
    """
    input: str = attr.ib(init=False, default=':memory:')
    _backend_name = 'MEM'
    _mosaicjson: MosaicJSON = attr.ib(init=False, default=None)

    def write(self, overwrite: bool=True):
        """Write mosaicjson document."""
        # Store the current mosaicjson in memory
        if self._mosaicjson is not None and not overwrite:
            raise RuntimeError("MosaicJSON already exists in memory and overwrite is False")
        self._mosaicjson = self.mosaicjson

    def _read(self) -> MosaicJSON:
        """Read the mosaicjson document from memory."""
        if self._mosaicjson is None:
            raise RuntimeError("No MosaicJSON data in memory")
        return self._mosaicjson
