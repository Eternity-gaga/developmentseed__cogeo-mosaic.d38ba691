"""cogeo-mosaic AWS S3 backend."""

import json
from typing import Any
from urllib.parse import urlparse

import attr
from cachetools import TTLCache, cached
from cachetools.keys import hashkey

from cogeo_mosaic.backends.base import BaseBackend
from cogeo_mosaic.backends.utils import _compress_gz_json, _decompress_gz
from cogeo_mosaic.cache import cache_config
from cogeo_mosaic.errors import _HTTP_EXCEPTIONS, MosaicError, MosaicExistsError
from cogeo_mosaic.mosaic import MosaicJSON

try:
    from boto3.session import Session as boto3_session
    from botocore.exceptions import ClientError
except ImportError:  # pragma: nocover
    boto3_session = None  # type: ignore
    ClientError = None  # type: ignore


@attr.s
@attr.s
class S3Backend(BaseBackend):
    """S3 Backend Adapter"""
    client: Any = attr.ib(default=None)
    bucket: str = attr.ib(init=False)
    key: str = attr.ib(init=False)
    _backend_name = 'AWS S3'

    def __attrs_post_init__(self):
        """Post Init: parse path and create client."""
        parsed = urlparse(self.input)
        if parsed.scheme != "s3":
            raise MosaicError(f"Invalid S3 URL scheme: {parsed.scheme}")
        self.bucket = parsed.netloc
        self.key = parsed.path.lstrip("/")
        if self.client is None:
            if boto3_session is None:
                raise MosaicError("boto3 is required for S3Backend but is not installed")
            session = boto3_session()
            self.client = session.client("s3")

    def write(self, overwrite: bool=False, **kwargs: Any):
        """Write mosaicjson document to AWS S3."""
        if not overwrite and self._head_object(self.key, self.bucket):
            raise MosaicExistsError(f"MosaicJSON already exists at s3://{self.bucket}/{self.key}")
        body = _compress_gz_json(self.mosaic.json())
        self._put_object(self.key, self.bucket, body, **kwargs)

    @cached(TTLCache(maxsize=cache_config.maxsize, ttl=cache_config.ttl),
        key=lambda self: hashkey(self.input))
    def _read(self) -> MosaicJSON:
        """Get mosaicjson document."""
        body = self._get_object(self.key, self.bucket)
        json_data = _decompress_gz(body)
        return MosaicJSON(json.loads(json_data))

    def _get_object(self, key: str, bucket: str) -> bytes:
        """Get object bytes from S3."""
        try:
            response = self.client.get_object(Bucket=bucket, Key=key)
            return response["Body"].read()
        except ClientError as e:
            if e.response["Error"]["Code"] == "NoSuchKey":
                raise MosaicError(f"Object s3://{bucket}/{key} does not exist")
            raise

    def _put_object(self, key: str, bucket: str, body: bytes, **kwargs) -> str:
        """Put object bytes to S3."""
        try:
            self.client.put_object(Bucket=bucket, Key=key, Body=body, **kwargs)
            return f"s3://{bucket}/{key}"
        except ClientError as e:
            raise MosaicError(f"Failed to write object s3://{bucket}/{key}: {e}")

    def _head_object(self, key: str, bucket: str) -> bool:
        """Check if object exists in S3."""
        try:
            self.client.head_object(Bucket=bucket, Key=key)
            return True
        except ClientError as e:
            if e.response["Error"]["Code"] == "404":
                return False
            raise
