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
    region: str = attr.ib(default=os.getenv('AWS_REGION', 'us-east-1'))
    table_name: str = attr.ib(init=False)
    mosaic_name: str = attr.ib(init=False)
    table: Any = attr.ib(init=False)
    _backend_name = 'AWS DynamoDB'
    _metadata_quadkey: str = '-1'

    def __attrs_post_init__(self):
        """Post Init: parse path, create client and connect to Table.

        A path looks like

        dynamodb://{region}/{table_name}:{mosaic_name}
        dynamodb:///{table_name}:{mosaic_name}

        """
        if boto3 is None:
            raise ImportError("boto3 is required for DynamoDBBackend")

        # Parse the input URL
        parsed = urlparse(self.input)

        # Extract region from netloc or use default
        region = parsed.netloc or self.region

        # The path is expected to be /{table_name}:{mosaic_name}
        # Remove leading slash
        path = parsed.path.lstrip('/')

        # Split table_name and mosaic_name by colon
        if ':' not in path:
            raise ValueError(
                "Input path must be in the format 'dynamodb://{region}/{table_name}:{mosaic_name}' or 'dynamodb:///{table_name}:{mosaic_name}'"
            )
        table_name, mosaic_name = path.split(':', 1)

        self.region = region
        self.table_name = table_name
        self.mosaic_name = mosaic_name

        # Create boto3 client and resource
        self.client = boto3.client('dynamodb', region_name=self.region)
        dynamodb_resource = boto3.resource('dynamodb', region_name=self.region)

        # Connect to the table
        self.table = dynamodb_resource.Table(self.table_name)
