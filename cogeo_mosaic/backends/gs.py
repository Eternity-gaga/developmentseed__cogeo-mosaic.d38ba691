"""cogeo-mosaic Google Cloud Storage backend."""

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
    from google.auth.exceptions import GoogleAuthError
    from google.cloud.storage import Client as gcp_session
except ImportError:  # pragma: nocover
    gcp_session = None  # type: ignore
    GoogleAuthError = None  # type: ignore


@attr.s
class GCSBackend(BaseBackend):
    """GCS Backend Adapter"""
    client: Any = attr.ib(default=None)
    bucket: str = attr.ib(init=False)
    key: str = attr.ib(init=False)
    _backend_name = 'Google Cloud Storage'

    def __attrs_post_init__(self):
        """Post Init: parse path and create client."""
        # Parse input URL to get bucket and key
        parsed = urlparse(self.input)
        if parsed.scheme != "gs":
            raise MosaicError(f"Invalid scheme for GCS URL: {parsed.scheme}")
        self.bucket = parsed.netloc
        self.key = parsed.path.lstrip("/")

        # Create client if not provided
        if self.client is None:
            if gcp_session is None:
                raise MosaicError("google-cloud-storage package is required for GCSBackend")
            self.client = gcp_session()

    def write(self, overwrite: bool=False, **kwargs: Any):
        """Write mosaicjson document to Google Cloud Storage."""
        # Check if object exists and overwrite is False
        if not overwrite and self._head_object(self.key, self.bucket):
            raise MosaicExistsError(f"Object gs://{self.bucket}/{self.key} already exists")

        # Serialize and compress mosaicjson
        body = _compress_gz_json(self.mosaic.dict())

        # Upload object
        self._put_object(self.key, self.bucket, body, **kwargs)

    @cached(TTLCache(maxsize=cache_config.maxsize, ttl=cache_config.ttl),
        key=lambda self: hashkey(self.input))
    def _read(self) ->MosaicJSON:
        """Get mosaicjson document."""
        body = self._get_object(self.key, self.bucket)
        data = _decompress_gz(body)
        mosaicjson = json.loads(data)
        return MosaicJSON.parse_obj(mosaicjson)

    def _get_object(self, key: str, bucket: str) ->bytes:
        """Download object bytes from GCS."""
        try:
            bucket_obj = self.client.bucket(bucket)
            blob = bucket_obj.blob(key)
            data = blob.download_as_bytes()
            return data
        except GoogleAuthError as e:
            raise MosaicError(f"Authentication error: {e}")
        except Exception as e:
            if any(isinstance(e, exc) for exc in _HTTP_EXCEPTIONS):
                raise MosaicError(f"HTTP error: {e}")
            raise

    def _put_object(self, key: str, bucket: str, body: bytes, **kwargs) ->str:
        """Upload bytes to GCS."""
        try:
            bucket_obj = self.client.bucket(bucket)
            blob = bucket_obj.blob(key)
            blob.upload_from_string(body, **kwargs)
            return f"gs://{bucket}/{key}"
        except GoogleAuthError as e:
            raise MosaicError(f"Authentication error: {e}")
        except Exception as e:
            if any(isinstance(e, exc) for exc in _HTTP_EXCEPTIONS):
                raise MosaicError(f"HTTP error: {e}")
            raise

    def _head_object(self, key: str, bucket: str) ->bool:
        """Check if object exists in GCS."""
        try:
            bucket_obj = self.client.bucket(bucket)
            blob = bucket_obj.blob(key)
            return blob.exists()
        except GoogleAuthError as e:
            raise MosaicError(f"Authentication error: {e}")
        except Exception as e:
            if any(isinstance(e, exc) for exc in _HTTP_EXCEPTIONS):
                raise MosaicError(f"HTTP error: {e}")
            raise
