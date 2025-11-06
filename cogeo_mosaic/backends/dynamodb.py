"""cogeo-mosaic AWS DynamoDB backend."""

import itertools
import json
import os
import re
import warnings
from decimal import Decimal
from typing import Any, Dict, List, Sequence
from urllib.parse import urlparse

import attr
import click
from cachetools import TTLCache, cached
from cachetools.keys import hashkey
from morecantile import Tile
from rio_tiler.constants import WEB_MERCATOR_TMS

from cogeo_mosaic.backends.base import BaseBackend
from cogeo_mosaic.cache import cache_config
from cogeo_mosaic.errors import (
    _HTTP_EXCEPTIONS,
    MosaicError,
    MosaicExistsError,
    MosaicNotFoundError,
)
from cogeo_mosaic.logger import logger
from cogeo_mosaic.mosaic import MosaicJSON
from cogeo_mosaic.utils import bbox_union

try:
    import boto3
    from boto3.dynamodb.conditions import Key
    from botocore.exceptions import ClientError
except ImportError:  # pragma: nocover
    boto3 = None  # type: ignore
    Key = None  # type: ignore
    ClientError = None  # type: ignore


@attr.s
class DynamoDBBackend(BaseBackend):
    """DynamoDB Backend Adapter."""

    client: Any = attr.ib(default=None)
    region: str = attr.ib(default=os.getenv("AWS_REGION", "us-east-1"))

    table_name: str = attr.ib(init=False)
    mosaic_name: str = attr.ib(init=False)
    table: Any = attr.ib(init=False)

    _backend_name = "AWS DynamoDB"
    _metadata_quadkey: str = "-1"

    def __attrs_post_init__(self):
        """Post Init: parse path, create client and connect to Table.

        A path looks like

        dynamodb://{region}/{table_name}:{mosaic_name}
        dynamodb:///{table_name}:{mosaic_name}

        """
        assert boto3 is not None, "'boto3' must be installed to use DynamoDBBackend"

        logger.debug(f"Using DynamoDB backend: {self.input}")

        if not re.match(
            r"^dynamodb://([a-z]{2}\-[a-z]+\-[0-9])?\/[a-zA-Z0-9\_\-\.]+\:[a-zA-Z0-9\_\-\.]+$",
            self.input,
        ):
            raise ValueError(f"Invalid DynamoDB path: {self.input}")

        parsed = urlparse(self.input)

        mosaic_info = parsed.path.lstrip("/").split(":")
        self.table_name = mosaic_info[0]
        self.mosaic_name = mosaic_info[1]

        logger.debug(f"Table: {self.table_name}")
        logger.debug(f"Mosaic: {self.mosaic_name}")

        self.region = parsed.netloc or self.region
        self.client = self.client or boto3.resource("dynamodb", region_name=self.region)
        self.table = self.client.Table(self.table_name)
        super().__attrs_post_init__()

    @cached(  # type: ignore
        TTLCache(maxsize=cache_config.maxsize, ttl=cache_config.ttl),
        key=lambda self: hashkey(self.input),
    )
    def _read(self) -> MosaicJSON:  # type: ignore
        """Get Mosaic definition info."""
        meta = self._fetch_dynamodb(self._metadata_quadkey)
        if not meta:
            raise MosaicNotFoundError(
                f"Mosaic {self.mosaic_name} not found in table {self.table_name}"
            )

        # Numeric values are loaded from DynamoDB as Decimal types
        # Convert maxzoom, minzoom, quadkey_zoom to int
        for key in ["minzoom", "maxzoom", "quadkey_zoom"]:
            if meta.get(key):
                meta[key] = int(meta[key])

        # Convert bounds, center to float
        for key in ["bounds", "center"]:
            if meta.get(key):
                meta[key] = list(map(float, meta[key]))

        # Create pydantic class
        # For now, a tiles key must exist
        meta["tiles"] = {}
        return MosaicJSON(**meta)

    def write(self, overwrite: bool = False, **kwargs: Any):
        """Write mosaicjson document to AWS DynamoDB.

        Args:
            overwrite (bool): delete old mosaic items inthe Table.
            **kwargs (any): Options forwarded to `dynamodb.create_table`

        Raises:
            MosaicExistsError: If mosaic already exists in the Table.

        """
        if not self._table_exists():
            self._create_table(**kwargs)

        if self._mosaic_exists():
            if not overwrite:
                raise MosaicExistsError(
                    f"Mosaic already exists in {self.table_name}, use `overwrite=True`."
                )
            self.delete()

        items: List[Dict[str, Any]] = []

        # Create Metadata item
        # Note: `parse_float=Decimal` is required because DynamoDB requires all numbers to be
        # in Decimal type (ref: https://blog.ruanbekker.com/blog/2019/02/05/convert-float-to-decimal-data-types-for-boto3-dynamodb-using-python/)
        meta = json.loads(
            self.mosaic_def.model_dump_json(exclude={"tiles"}), parse_float=Decimal
        )
        items.append(
            {"quadkey": self._metadata_quadkey, "mosaicId": self.mosaic_name, **meta}
        )

        # Create Tile items
        for quadkey, assets in self.mosaic_def.tiles.items():
            items.append(
                {"mosaicId": self.mosaic_name, "quadkey": quadkey, "assets": assets}
            )

        self._write_items(items)

    def update(self, features: Sequence[Dict], add_first: bool=True, quiet: bool=False, **kwargs):
        """Update existing MosaicJSON on backend."""
        if not features:
            if not quiet:
                logger.info("No features provided for update.")
            return

        # Load existing mosaic metadata and tiles
        try:
            mosaic = self._read()
        except MosaicNotFoundError:
            raise MosaicNotFoundError(
                f"Mosaic {self.mosaic_name} not found in table {self.table_name}"
            )

        # Extract existing tiles dict: quadkey -> assets list
        existing_tiles = dict(mosaic.tiles) if mosaic.tiles else {}

        # Parse features to extract tiles and assets
        # Each feature is expected to have 'properties' with 'quadkey' and 'assets' keys
        # or similar structure. We will try to extract quadkey and assets from each feature.
        new_tiles = {}

        for feature in features:
            # Defensive: feature should be a dict with 'properties'
            props = feature.get("properties", {})
            quadkey = props.get("quadkey")
            assets = props.get("assets", [])

            if not quadkey:
                # Try to infer quadkey from geometry or skip
                # For simplicity, skip features without quadkey
                continue

            # Ensure assets is a list of strings
            if not isinstance(assets, list):
                assets = [assets]

            # Accumulate assets per quadkey
            if quadkey not in new_tiles:
                new_tiles[quadkey] = []
            new_tiles[quadkey].extend(assets)

        # Merge existing and new assets per tile
        updated_tiles = {}

        for quadkey in set(existing_tiles.keys()).union(new_tiles.keys()):
            existing_assets = existing_tiles.get(quadkey, [])
            new_assets = new_tiles.get(quadkey, [])

            if add_first:
                # New assets first, then existing, remove duplicates preserving order
                combined = new_assets + existing_assets
            else:
                # Existing assets first, then new
                combined = existing_assets + new_assets

            # Remove duplicates preserving order
            seen = set()
            combined_unique = []
            for asset in combined:
                if asset not in seen:
                    seen.add(asset)
                    combined_unique.append(asset)

            updated_tiles[quadkey] = combined_unique

        # Update mosaic metadata: bounds, minzoom, maxzoom, center
        # We will update bounds by union of existing bounds and bounds from features
        # minzoom and maxzoom by min and max of existing and features
        # center by recalculating from updated bounds

        # Extract bounds from features if available
        feature_bounds_list = []
        feature_minzoom_list = []
        feature_maxzoom_list = []

        for feature in features:
            props = feature.get("properties", {})
            bounds = props.get("bounds")
            if bounds and isinstance(bounds, (list, tuple)) and len(bounds) == 4:
                feature_bounds_list.append(bounds)
            minzoom = props.get("minzoom")
            if minzoom is not None:
                feature_minzoom_list.append(minzoom)
            maxzoom = props.get("maxzoom")
            if maxzoom is not None:
                feature_maxzoom_list.append(maxzoom)

        # Compute new bounds
        if feature_bounds_list:
            new_bounds = bbox_union([mosaic.bounds] + feature_bounds_list)
        else:
            new_bounds = mosaic.bounds

        # Compute new minzoom and maxzoom
        new_minzoom = mosaic.minzoom
        if feature_minzoom_list:
            new_minzoom = min([mosaic.minzoom] + feature_minzoom_list)

        new_maxzoom = mosaic.maxzoom
        if feature_maxzoom_list:
            new_maxzoom = max([mosaic.maxzoom] + feature_maxzoom_list)

        # Compute new center as midpoint of bounds
        minx, miny, maxx, maxy = new_bounds
        new_center = [(minx + maxx) / 2, (miny + maxy) / 2, new_minzoom]

        # Prepare metadata dict for writing
        meta = {
            "minzoom": Decimal(new_minzoom),
            "maxzoom": Decimal(new_maxzoom),
            "bounds": [Decimal(b) for b in new_bounds],
            "center": [Decimal(c) for c in new_center],
            "quadkey_zoom": mosaic.quadkey_zoom,
            "tiles": {},  # tiles key is required but not stored in DynamoDB metadata item
        }

        # Prepare items to write: metadata + tiles
        items = []
        items.append(
            {"quadkey": self._metadata_quadkey, "mosaicId": self.mosaic_name, **meta}
        )

        for quadkey, assets in updated_tiles.items():
            items.append(
                {"mosaicId": self.mosaic_name, "quadkey": quadkey, "assets": assets}
            )

        # Write items to DynamoDB
        self._write_items(items)

        if not quiet:
            logger.info(
                f"Updated mosaic {self.mosaic_name} in table {self.table_name} with {len(features)} features."
            )

    @cached(  # type: ignore
        TTLCache(maxsize=cache_config.maxsize, ttl=cache_config.ttl),
        key=lambda self, x, y, z: hashkey(self.input, x, y, z, self.mosaicid),
    )
    def get_assets(self, x: int, y: int, z: int) -> List[str]:
        """Find assets."""
        quadkeys = self.find_quadkeys(Tile(x=x, y=y, z=z), self.quadkey_zoom)
        assets = list(
            dict.fromkeys(
                itertools.chain.from_iterable(
                    [self._fetch_dynamodb(qk).get("assets", []) for qk in quadkeys]
                )
            )
        )
        if self.mosaic_def.asset_prefix:
            assets = [self.mosaic_def.asset_prefix + asset for asset in assets]

        return assets

    @property
    def _quadkeys(self) -> List[str]:
        """Return the list of quadkey tiles."""
        resp = self.table.query(
            KeyConditionExpression=Key("mosaicId").eq(self.mosaic_name),
            ProjectionExpression="quadkey",
        )
        return [
            item["quadkey"]
            for item in resp["Items"]
            if item["quadkey"] != self._metadata_quadkey
        ]

    def _create_table(self, billing_mode: str = "PAY_PER_REQUEST", **kwargs: Any):
        """Create DynamoDB Table.

        Args:
            billing_mode (str): DynamoDB billing mode (default set to PER_REQUEST).
            **kwargs (any): Options forwarded to `dynamodb.create_table`

        """
        logger.debug(f"Creating {self.table_name} Table.")

        # Define schema for primary key
        # Non-keys don't need a schema
        attr_defs = [
            {"AttributeName": "mosaicId", "AttributeType": "S"},
            {"AttributeName": "quadkey", "AttributeType": "S"},
        ]
        key_schema = [
            {"AttributeName": "mosaicId", "KeyType": "HASH"},
            {"AttributeName": "quadkey", "KeyType": "RANGE"},
        ]

        # Note: errors if table already exists
        try:
            self.client.create_table(
                AttributeDefinitions=attr_defs,
                TableName=self.table.table_name,
                KeySchema=key_schema,
                BillingMode=billing_mode,
                **kwargs,
            )

            # If outside try/except block, could wait forever if unable to
            # create table
            self.table.wait_until_exists()
        except self.table.meta.client.exceptions.ResourceNotFoundException:
            warnings.warn("Unable to create table.")
            return

    def _write_items(self, items: List[Dict]):
        with self.table.batch_writer() as batch:
            with click.progressbar(
                items,
                length=len(items),
                show_percent=True,
                label=f"Uploading mosaic {self.table_name}:{self.mosaic_name} to DynamoDB",
            ) as progitems:
                for item in progitems:
                    batch.put_item(item)

    def _fetch_dynamodb(self, quadkey: str) -> Dict:
        try:
            return self.table.get_item(
                Key={"mosaicId": self.mosaic_name, "quadkey": quadkey}
            ).get("Item", {})
        except ClientError as e:
            status_code = e.response["ResponseMetadata"]["HTTPStatusCode"]
            exc = _HTTP_EXCEPTIONS.get(status_code, MosaicError)
            raise exc(e.response["Error"]["Message"]) from e

    def _table_exists(self) -> bool:
        """Check if the Table already exists."""
        try:
            _ = self.table.table_status
            return True
        except self.table.meta.client.exceptions.ResourceNotFoundException:
            return False

    def _mosaic_exists(self) -> bool:
        """Check if the mosaic already exists in the Table."""
        item = self.table.get_item(
            Key={"mosaicId": self.mosaic_name, "quadkey": self._metadata_quadkey}
        ).get("Item", {})
        return bool(item)

    def delete(self):
        """Delete all items for a specific mosaic in the dynamoDB Table."""
        logger.debug(f"Deleting all items for mosaic {self.mosaic_name}...")

        quadkey_list = self._quadkeys + [self._metadata_quadkey]
        with self.table.batch_writer() as batch_writer:
            for item in quadkey_list:
                batch_writer.delete_item(
                    Key={"mosaicId": self.mosaic_name, "quadkey": item}
                )
