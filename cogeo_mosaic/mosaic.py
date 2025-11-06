"""cogeo_mosaic.mosaic MosaicJSON models and helper functions."""

import os
import re
import sys
import warnings
from contextlib import ExitStack
from typing import Any, Callable, Dict, List, Optional, Sequence, Tuple

import click
import morecantile
from pydantic import BaseModel, Field, field_validator, model_validator
from shapely import linearrings, polygons, total_bounds
from shapely.strtree import STRtree
from supermorecado import burnTiles

from cogeo_mosaic.errors import MosaicError, MultipleDataTypeError
from cogeo_mosaic.utils import _intersect_percent, get_footprints

WEB_MERCATOR_TMS = morecantile.tms.get("WebMercatorQuad")


def default_accessor(feature: Dict) -> str:
    """Return specific feature identifier."""
    return feature["properties"]["path"]


def default_filter(
    tile: morecantile.Tile,
    dataset: Sequence[Dict],
    geoms: Sequence[polygons],
    minimum_tile_cover: float = None,
    tile_cover_sort: bool = False,
    maximum_items_per_tile: Optional[int] = None,
) -> List:
    """Filter and/or sort dataset per intersection coverage."""
    indices = list(range(len(dataset)))

    if minimum_tile_cover or tile_cover_sort:
        tile_geom = polygons(
            WEB_MERCATOR_TMS.feature(tile)["geometry"]["coordinates"][0]
        )
        int_pcts = _intersect_percent(tile_geom, geoms)

        if minimum_tile_cover:
            if minimum_tile_cover > 1.0:
                raise MosaicError("`minimum_tile_cover` HAS TO be between 0 and 1.")

            indices = [ind for ind in indices if int_pcts[ind] > minimum_tile_cover]

        if tile_cover_sort:
            # https://stackoverflow.com/a/9764364
            _, indices = zip(*sorted(zip(int_pcts, indices), reverse=True))

    if maximum_items_per_tile:
        indices = indices[:maximum_items_per_tile]

    return [dataset[ind] for ind in indices]


class MosaicJSON(BaseModel, validate_assignment=True):
    """MosaicJSON model.

    Based on https://github.com/developmentseed/mosaicjson-spec

    """

    mosaicjson: str
    name: Optional[str] = None
    description: Optional[str] = None
    version: str = "1.0.0"
    attribution: Optional[str] = None
    minzoom: int = Field(0, ge=0, le=30)
    maxzoom: int = Field(30, ge=0, le=30)
    quadkey_zoom: Optional[int] = None
    bounds: Tuple[float, float, float, float] = Field(default=(-180, -90, 180, 90))
    center: Optional[Tuple[float, float, int]] = None
    tiles: Dict[str, List[str]]
    tilematrixset: Optional[morecantile.TileMatrixSet] = None
    asset_type: Optional[str] = None
    asset_prefix: Optional[str] = None
    data_type: Optional[str] = None
    colormap: Optional[Dict[int, Tuple[int, int, int, int]]] = None
    layers: Optional[Dict] = None

    @field_validator("tilematrixset")
    def parse_tms(cls, value) -> Optional[morecantile.TileMatrixSet]:
        """Parse TMS."""
        if value:
            value = morecantile.TileMatrixSet.model_validate(value)
            assert value.is_quadtree, f"{value.id} TMS does not support quadtree."

        return value

    @model_validator(mode="after")
    def compute_center(self):
        """Compute center if it does not exist."""
        bounds = self.bounds
        if not self.center:
            self.center = (
                (bounds[0] + bounds[2]) / 2,
                (bounds[1] + bounds[3]) / 2,
                self.minzoom,
            )
        return self

    def _increase_version(self):
        """Increment mosaicjson document version."""
        version = list(map(int, self.version.split(".")))
        version[-1] += 1
        new_version = ".".join(map(str, version))
        self.version = new_version

    @classmethod
    def _create_mosaic(cls, features: Sequence[Dict], minzoom: int, maxzoom:
        int, quadkey_zoom: Optional[int]=None, accessor: Callable[[Dict], str]=
        default_accessor, asset_filter: Callable=default_filter, version: str=
        '0.0.3', tilematrixset: Optional[morecantile.TileMatrixSet]=None,
        asset_type: Optional[str]=None, asset_prefix: Optional[str]=None,
        data_type: Optional[str]=None, colormap: Optional[Dict[int, Tuple[int,
        int, int, int]]]=None, layers: Optional[Dict]=None, quiet: bool=True,
        **kwargs):
        """Create mosaic definition content.

        Attributes:
            features (list): List of GeoJSON features.
            minzoom (int): Force mosaic min-zoom.
            maxzoom (int): Force mosaic max-zoom.
            quadkey_zoom (int): Force mosaic quadkey zoom (optional).
            accessor (callable): Function called on each feature to get its identifier (default is feature["properties"]["path"]).
            asset_filter (callable):  Function to filter features.
            version (str): mosaicJSON definition version (default: 0.0.2).
            quiet (bool): Mask processing steps (default is True).
            kwargs (any): Options forwarded to `asset_filter`

        Returns:
            mosaic_definition (MosaicJSON): Mosaic definition.

        Examples:
            >>> MosaicJSON._create_mosaic([], 12, 14)

        """
        # Determine zoom level for tiling
        zoom = quadkey_zoom if quadkey_zoom is not None else maxzoom

        # Use WebMercatorQuad TMS if none provided
        tms = tilematrixset or WEB_MERCATOR_TMS

        # Extract geometries from features
        geoms = [polygons(feature["geometry"]["coordinates"][0]) if feature["geometry"]["type"] == "Polygon"
                 else polygons(feature["geometry"]["coordinates"][0][0]) if feature["geometry"]["type"] == "MultiPolygon"
                 else None
                 for feature in features]

        # Filter out None geometries (if any)
        valid = [g is not None for g in geoms]
        features = [f for f, v in zip(features, valid) if v]
        geoms = [g for g in geoms if g is not None]

        if not features:
            # No valid features, return empty mosaic
            return cls(
                mosaicjson="0.0.3",
                version=version,
                minzoom=minzoom,
                maxzoom=maxzoom,
                quadkey_zoom=quadkey_zoom,
                bounds=(-180, -90, 180, 90),
                tiles={},
                tilematrixset=tilematrixset,
                asset_type=asset_type,
                asset_prefix=asset_prefix,
                data_type=data_type,
                colormap=colormap,
                layers=layers,
            )

        # Build spatial index for geometries
        tree = STRtree(geoms)

        # Compute overall bounds of all features
        bounds = total_bounds(geoms)

        # Determine tiles covering all features at zoom level
        # Get tile bounds covering the total bounds
        min_tile = tms.tile(*bounds[:2], zoom)
        max_tile = tms.tile(*bounds[2:], zoom)

        tiles = {}
        # Iterate over tiles covering the bounding box
        for x in range(min_tile.x, max_tile.x + 1):
            for y in range(min_tile.y, max_tile.y + 1):
                tile = morecantile.Tile(x=x, y=y, z=zoom)
                # Get tile polygon geometry
                tile_geom = polygons(tms.feature(tile)["geometry"]["coordinates"][0])

                # Query spatial index for features intersecting tile
                candidate_geoms = tree.query(tile_geom)
                if not candidate_geoms:
                    continue

                # Get indices of candidate geometries
                candidate_indices = [geoms.index(g) for g in candidate_geoms]

                # Filter features intersecting tile
                candidate_features = [features[i] for i in candidate_indices]
                candidate_geoms_for_filter = [geoms[i] for i in candidate_indices]

                # Use asset_filter to filter and sort features for this tile
                filtered_features = asset_filter(
                    tile,
                    candidate_features,
                    candidate_geoms_for_filter,
                    **kwargs,
                )

                if not filtered_features:
                    continue

                # Get asset identifiers using accessor
                assets = [accessor(f) for f in filtered_features]

                # Add asset_prefix if provided
                if asset_prefix:
                    assets = [os.path.join(asset_prefix, a) for a in assets]

                # Store assets keyed by quadkey
                quadkey = tms.quadkey(tile)
                tiles[quadkey] = assets

        # Compute center
        center = (
            (bounds[0] + bounds[2]) / 2,
            (bounds[1] + bounds[3]) / 2,
            minzoom,
        )

        # Create and return MosaicJSON instance
        return cls(
            mosaicjson="0.0.3",
            version=version,
            minzoom=minzoom,
            maxzoom=maxzoom,
            quadkey_zoom=quadkey_zoom,
            bounds=bounds,
            center=center,
            tiles=tiles,
            tilematrixset=tilematrixset,
            asset_type=asset_type,
            asset_prefix=asset_prefix,
            data_type=data_type,
            colormap=colormap,
            layers=layers,
        )

    @classmethod
    def from_urls(
        cls,
        urls: Sequence[str],
        minzoom: Optional[int] = None,
        maxzoom: Optional[int] = None,
        max_threads: int = 20,
        quiet: bool = True,
        **kwargs,
    ):
        """Create mosaicjson from COG urls.

        Attributes:
            urls (list): List of COGs.
            minzoom (int): Force mosaic min-zoom.
            maxzoom (int): Force mosaic max-zoom.
            max_threads (int): Max threads to use (default: 20).
            quiet (bool): Mask processing steps (default is True).
            kwargs (any): Options forwarded to `MosaicJSON._create_mosaic`

        Returns:
            mosaic_definition (MosaicJSON): Mosaic definition.


        Raises:
            Exception: If COGs don't have the same datatype

        Examples:
            >>> MosaicJSON.from_urls(["1.tif", "2.tif"])

        """
        features = get_footprints(urls, max_threads=max_threads, quiet=quiet)

        if minzoom is None:
            data_minzoom = {feat["properties"]["minzoom"] for feat in features}
            if len(data_minzoom) > 1:
                warnings.warn(
                    "Multiple MinZoom, Assets different minzoom values", UserWarning
                )

            minzoom = max(data_minzoom)

        if maxzoom is None:
            data_maxzoom = {feat["properties"]["maxzoom"] for feat in features}
            if len(data_maxzoom) > 1:
                warnings.warn(
                    "Multiple MaxZoom, Assets have multiple resolution values",
                    UserWarning,
                )

            maxzoom = max(data_maxzoom)

        datatype = {feat["properties"]["datatype"] for feat in features}
        if len(datatype) > 1:
            raise MultipleDataTypeError("Dataset should have the same data type")

        return cls._create_mosaic(
            features, minzoom=minzoom, maxzoom=maxzoom, quiet=quiet, **kwargs
        )

    @classmethod
    def from_features(
        cls, features: Sequence[Dict], minzoom: int, maxzoom: int, **kwargs
    ):
        """Create mosaicjson from a set of GeoJSON Features.

        Attributes:
            features (list): List of GeoJSON features.
            minzoom (int): Force mosaic min-zoom.
            maxzoom (int): Force mosaic max-zoom.
            kwargs (any): Options forwarded to `MosaicJSON._create_mosaic`

        Returns:
            mosaic_definition (MosaicJSON): Mosaic definition.

        Examples:
            >>> MosaicJSON.from_features([{}, {}], 12, 14)

        """
        return cls._create_mosaic(features, minzoom, maxzoom, **kwargs)
