"""cogeo-mosaic STAC backend."""

import json
import os
from typing import Dict, List, Optional, Sequence, Tuple, Type

import attr
import httpx
from cachetools import TTLCache, cached
from cachetools.keys import hashkey
from morecantile import TileMatrixSet
from rasterio.crs import CRS
from rio_tiler.constants import WEB_MERCATOR_TMS, WGS84_CRS
from rio_tiler.io import STACReader

from cogeo_mosaic.backends.base import BaseBackend
from cogeo_mosaic.cache import cache_config
from cogeo_mosaic.errors import _HTTP_EXCEPTIONS, MosaicError
from cogeo_mosaic.logger import logger
from cogeo_mosaic.mosaic import MosaicJSON


def default_stac_accessor(feature: Dict):
    """Return feature identifier."""
    link = list(filter(lambda link: link["rel"] == "self", feature["links"]))
    if link:
        return link[0]["href"]

    link = list(filter(lambda link: link["rel"] == "root", feature["links"]))
    if link:
        return os.path.join(
            link[0]["href"],
            "collections",
            feature["collection"],
            "items",
            feature["id"],
        )

    # Fall back to the item ID
    return feature["id"]


@attr.s
class STACBackend(BaseBackend):
    """STAC Backend Adapter

    Examples:
        >>> with STACBackend(
                "https://earth-search.aws.element84.com/v0/search",
                query,
                8,
                15,
            ) as mosaic:
                mosaic.tile(0, 0, 0)

    """

    input: str = attr.ib()
    query: Dict = attr.ib()

    minzoom: int = attr.ib()
    maxzoom: int = attr.ib()

    tms: TileMatrixSet = attr.ib(default=WEB_MERCATOR_TMS)

    reader: Type[STACReader] = attr.ib(default=STACReader)
    reader_options: Dict = attr.ib(factory=dict)

    bounds: Tuple[float, float, float, float] = attr.ib(
        init=False, default=(-180, -90, 180, 90)
    )
    crs: CRS = attr.ib(init=False, default=WGS84_CRS)
    geographic_crs: CRS = attr.ib(init=False, default=WGS84_CRS)

    # STAC API related options
    # max_items |  next_link_key | limit
    stac_api_options: Dict = attr.ib(factory=dict)

    # Mosaic Creation options
    # e.g `accessor`
    mosaic_options: Dict = attr.ib(factory=dict)

    # Because the STACBackend is a Read-Only backend, there is no need for
    # mosaic_def to be in the init method.
    mosaic_def: MosaicJSON = attr.ib(init=False, default=None)

    _backend_name = "STAC"

    def _read(self) -> MosaicJSON:
        """
        Fetch STAC API and construct the mosaicjson.

        Returns:
            MosaicJSON: Mosaic definition.

        """
        logger.debug(f"Using STAC backend: {self.input}")

        features = _fetch(
            self.input,
            self.query,
            **self.stac_api_options,
        )
        logger.debug(f"Creating mosaic from {len(features)} features")

        # We need a specific accessor for STAC
        options = self.mosaic_options.copy()
        if "accessor" not in options:
            options["accessor"] = default_stac_accessor

        minzoom = options.pop("minzoom", None)
        maxzoom = options.pop("maxzoom", None)
        mosaic_tms = options.get("tilematrixset", WEB_MERCATOR_TMS)
        if mosaic_tms == self.tms:
            minzoom, maxzoom = self.minzoom, self.maxzoom
        else:
            if minzoom is None or maxzoom is None:
                raise MosaicError(
                    "Min/Max zoom HAVE TO be provided through `mosaic_options` when using different TMS for Read and Mosaic creation"
                )

        return MosaicJSON.from_features(features, minzoom, maxzoom, **options)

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


def query_from_link(link: Dict, query: Dict):
    """Handle Next Link."""
    q = query.copy()
    if link["method"] != "POST":
        raise MosaicError("Fetch doesn't support GET for next request.")

    if link.get("merge", False):
        q.update(link.get("body", {}))
    else:
        q = link.get("body", {})

    return q


@cached(  # type: ignore
    TTLCache(maxsize=cache_config.maxsize, ttl=cache_config.ttl),
    key=lambda url, query, **kwargs: hashkey(url, json.dumps(query), **kwargs),
)
def _fetch(stac_url: str, query: Dict, max_items: Optional[int]=None,
    next_link_key: Optional[str]=None, limit: int=500) ->List[Dict]:
    """Call STAC API."""
    features = []
    q = query.copy()
    q["limit"] = limit

    url = stac_url

    try:
        while True:
            with httpx.Client() as client:
                response = client.post(url, json=q)
                response.raise_for_status()
                data = response.json()

            page_features = data.get("features", [])
            features.extend(page_features)

            if max_items is not None and len(features) >= max_items:
                features = features[:max_items]
                break

            if not next_link_key:
                break

            # Find next link in response
            next_link = None
            # next_link_key can be a dot-separated path, e.g. "links.next"
            # but here we assume it's a key in the root dict or nested dicts
            # We'll support simple dot notation:
            keys = next_link_key.split(".")
            next_link_data = data
            for k in keys:
                if isinstance(next_link_data, dict) and k in next_link_data:
                    next_link_data = next_link_data[k]
                else:
                    next_link_data = None
                    break

            if not next_link_data:
                break

            # next_link_data can be a dict or list of dicts, find the link with rel == "next"
            if isinstance(next_link_data, list):
                next_link = next((link for link in next_link_data if link.get("rel") == "next"), None)
            elif isinstance(next_link_data, dict):
                # If the dict itself has rel == "next", use it, else try to find in links
                if next_link_data.get("rel") == "next":
                    next_link = next_link_data
                else:
                    # Try to find in links key if present
                    links = next_link_data.get("links", [])
                    next_link = next((link for link in links if link.get("rel") == "next"), None)

            if not next_link:
                break

            # Update query for next request
            q = query_from_link(next_link, q)
            url = next_link.get("href", url)

    except _HTTP_EXCEPTIONS as e:
        raise MosaicError(f"Error fetching STAC API: {e}") from e

    return features
