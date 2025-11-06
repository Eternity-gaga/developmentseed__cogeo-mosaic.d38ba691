"""cogeo-mosaic Azure Blob Storage backend."""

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
    from azure.core.exceptions import HttpResponseError
    from azure.identity import DefaultAzureCredential
    from azure.storage.blob import BlobServiceClient
except ImportError:
    HttpResponseError = None
    DefaultAzureCredential = None
    BlobServiceClient = None


@attr.s
class ABSBackend(BaseBackend):
    """Azure Blob Storage Backend Adapter"""
    client: Any = attr.ib(default=None)
    account_url: str = attr.ib(init=False)
    container: str = attr.ib(init=False)
    key: str = attr.ib(init=False)
    _backend_name = 'Azure Blob Storage'

    def __attrs_post_init__(self):
        """Post Init: parse path and create client."""
        if self.client is None:
            if BlobServiceClient is None or DefaultAzureCredential is None:
                raise ImportError("Azure SDK packages are required for ABSBackend")
            parsed = urlparse(self.input)
            # parsed.netloc is account.blob.core.windows.net
            self.account_url = f"{parsed.scheme}://{parsed.netloc}"
            # path is /container/key
            path_parts = parsed.path.lstrip('/').split('/', 1)
            if len(path_parts) < 2:
                raise ValueError("Input URL must be in the format: https://<account>.blob.core.windows.net/<container>/<blob>")
            self.container, self.key = path_parts[0], path_parts[1]
            self.client = BlobServiceClient(account_url=self.account_url, credential=DefaultAzureCredential())
        else:
            # If client is provided, parse input similarly
            parsed = urlparse(self.input)
            self.account_url = f"{parsed.scheme}://{parsed.netloc}"
            path_parts = parsed.path.lstrip('/').split('/', 1)
            if len(path_parts) < 2:
                raise ValueError("Input URL must be in the format: https://<account>.blob.core.windows.net/<container>/<blob>")
            self.container, self.key = path_parts[0], path_parts[1]

    def write(self, overwrite: bool=False, **kwargs: Any):
        """Write mosaicjson document to Azure Blob Storage."""
        if self._head_object(self.key, self.container) and not overwrite:
            raise MosaicExistsError(f"MosaicJSON already exists at {self.input}")
        body = _compress_gz_json(self.mosaic.dict())
        self._put_object(self.key, self.container, body, **kwargs)

    @cached(TTLCache(maxsize=cache_config.maxsize, ttl=cache_config.ttl),
        key=lambda self: hashkey(self.input))
    def _read(self) ->MosaicJSON:
        """Get mosaicjson document."""
        try:
            body = self._get_object(self.key, self.container)
            data = _decompress_gz(body)
            return MosaicJSON.parse_raw(data)
        except HttpResponseError as err:
            if err.status_code == 404:
                raise MosaicError(f"MosaicJSON not found at {self.input}")
            raise MosaicError(f"Error reading mosaicjson from {self.input}: {err}")
        except Exception as err:
            raise MosaicError(f"Error reading mosaicjson from {self.input}: {err}")

    def _get_object(self, key: str, container: str) ->bytes:
        """Download blob content as bytes."""
        try:
            container_client = self.client.get_container_client(container)
            blob_client = container_client.get_blob_client(key)
            stream = blob_client.download_blob()
            return stream.readall()
        except HttpResponseError as err:
            if err.status_code == 404:
                raise MosaicError(f"Blob not found: {container}/{key}")
            raise MosaicError(f"Error getting blob {container}/{key}: {err}")

    def _put_object(self, key: str, container: str, body: bytes, **kwargs
        ) ->str:
        """Upload bytes to blob."""
        try:
            container_client = self.client.get_container_client(container)
            blob_client = container_client.get_blob_client(key)
            blob_client.upload_blob(body, overwrite=True, **kwargs)
            return f"{self.account_url}/{container}/{key}"
        except HttpResponseError as err:
            raise MosaicError(f"Error putting blob {container}/{key}: {err}")

    def _head_object(self, key: str, container: str) ->bool:
        """Check if blob exists."""
        try:
            container_client = self.client.get_container_client(container)
            blob_client = container_client.get_blob_client(key)
            blob_client.get_blob_properties()
            return True
        except HttpResponseError as err:
            if err.status_code == 404:
                return False
            raise MosaicError(f"Error checking blob {container}/{key}: {err}")
