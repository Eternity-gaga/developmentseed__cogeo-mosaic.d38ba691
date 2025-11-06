"""cogeo-mosaic SQLite backend."""

import itertools
import json
import re
import sqlite3
import warnings
from pathlib import Path
from typing import Dict, List, Sequence
from urllib.parse import urlparse

import attr
import morecantile
from cachetools import TTLCache, cached
from cachetools.keys import hashkey

from cogeo_mosaic import __version__ as cogeo_mosaic_version
from cogeo_mosaic.backends.base import BaseBackend
from cogeo_mosaic.cache import cache_config
from cogeo_mosaic.errors import MosaicExistsError, MosaicNotFoundError
from cogeo_mosaic.logger import logger
from cogeo_mosaic.mosaic import MosaicJSON
from cogeo_mosaic.utils import bbox_union

sqlite3.register_adapter(dict, json.dumps)
sqlite3.register_adapter(tuple, json.dumps)
sqlite3.register_adapter(list, json.dumps)
sqlite3.register_converter("JSON", json.loads)


MOSAIC_JSON_VERSION = 3


@attr.s
class SQLiteBackend(BaseBackend):
    """SQLite Backend Adapter."""
    db_path: str = attr.ib(init=False)
    mosaic_name: str = attr.ib(init=False)
    db: sqlite3.Connection = attr.ib(init=False)
    _backend_name = 'SQLite'
    _metadata_table: str = 'mosaicjson_metadata'

    def __attrs_post_init__(self):
        """Post Init: parse path connect to Table.

        A path looks like

        sqlite:///{db_path}:{mosaic_name}

        """
        # Parse self.input to extract db_path and mosaic_name
        # self.input is expected to be the connection string
        if not hasattr(self, 'input'):
            raise ValueError("Missing 'input' attribute for SQLiteBackend")
        parsed = urlparse(self.input)
        if parsed.scheme != 'sqlite':
            raise ValueError(f"Invalid scheme '{parsed.scheme}', expected 'sqlite'")
        # The path is like /path/to/db:mosaic_name
        # Remove leading slash from path
        path = parsed.path
        if path.startswith('/'):
            path = path[1:]
        # Split on last colon to separate db_path and mosaic_name
        if ':' not in path:
            raise ValueError("Input must be in format sqlite:///{db_path}:{mosaic_name}")
        db_path, mosaic_name = path.rsplit(':', 1)
        self.db_path = db_path
        self.mosaic_name = mosaic_name

        # Connect to the SQLite database
        self.db = sqlite3.connect(self.db_path, detect_types=sqlite3.PARSE_DECLTYPES)
        self.db.row_factory = sqlite3.Row

        # Ensure metadata table exists
        with self.db:
            self.db.execute(
                f"""CREATE TABLE IF NOT EXISTS {self._metadata_table} (
                    mosaic_name TEXT PRIMARY KEY,
                    version INTEGER,
                    mosaicjson TEXT,
                    created TEXT,
                    updated TEXT,
                    cogeo_mosaic_version TEXT
                )"""
            )

    def close(self):
        """Close SQLite connection."""
        if hasattr(self, 'db') and self.db:
            self.db.close()
            self.db = None

    def __exit__(self, exc_type, exc_value, traceback):
        """Support using with Context Managers."""
        self.close()

    @cached(TTLCache(maxsize=cache_config.maxsize, ttl=cache_config.ttl),
        key=lambda self: hashkey(self.input))
    def _read(self) ->MosaicJSON:
        """Get Mosaic definition info."""
        if not self._mosaic_exists():
            raise MosaicNotFoundError(f"Mosaic '{self.mosaic_name}' not found in database '{self.db_path}'")
        metadata = self._fetch_metadata()
        mosaicjson_str = metadata.get('mosaicjson')
        if mosaicjson_str is None:
            raise MosaicNotFoundError(f"No mosaicjson found for '{self.mosaic_name}'")
        mosaicjson = json.loads(mosaicjson_str)
        return MosaicJSON(mosaicjson)

    def write(self, overwrite: bool=False):
        """Write mosaicjson document to an SQLite database.

        Args:
            overwrite (bool): delete old mosaic items in the Table.

        Raises:
            MosaicExistsError: If mosaic already exists in the Table.

        """
        if self._mosaic_exists():
            if not overwrite:
                raise MosaicExistsError(f"Mosaic '{self.mosaic_name}' already exists in database '{self.db_path}'")
            else:
                self.delete()

        # Create mosaic table
        with self.db:
            self.db.execute(
                f"""CREATE TABLE IF NOT EXISTS {self.mosaic_name} (
                    quadkey TEXT PRIMARY KEY,
                    assets JSON
                )"""
            )

        # Insert mosaicjson metadata
        mosaicjson_str = json.dumps(self.mosaic)
        now = self._now_isoformat()
        with self.db:
            self.db.execute(
                f"""INSERT INTO {self._metadata_table} 
                (mosaic_name, version, mosaicjson, created, updated, cogeo_mosaic_version)
                VALUES (?, ?, ?, ?, ?, ?)""",
                (
                    self.mosaic_name,
                    MOSAIC_JSON_VERSION,
                    mosaicjson_str,
                    now,
                    now,
                    cogeo_mosaic_version,
                )
            )

        # Insert features into mosaic table
        features = self.mosaic.get('tiles', [])
        # The mosaicjson spec uses 'tiles' as list of quadkeys, but assets are in 'tiles' or 'features'?
        # Actually, mosaicjson v3 uses 'tiles' as list of quadkeys, and 'tiles' property in mosaicjson is a dict of quadkey to assets
        # But in cogeo-mosaic, features is a list of dicts with 'quadkey' and 'assets'
        # So we use self.mosaic['tiles'] or self.mosaic['features']? The BaseBackend has self.mosaic as MosaicJSON object
        # We can get features from self.mosaic.features (list of dicts with quadkey and assets)
        features = getattr(self.mosaic, 'features', None)
        if features is None:
            # fallback: try to get from mosaicjson dict
            features = self.mosaic.get('features', [])
        with self.db:
            for feature in features:
                quadkey = feature['quadkey']
                assets = feature['assets']
                self.db.execute(
                    f"INSERT INTO {self.mosaic_name} (quadkey, assets) VALUES (?, ?)",
                    (quadkey, json.dumps(assets))
                )

    def update(self, features: Sequence[Dict], add_first: bool=True, quiet: bool=False, **kwargs):
        """Update existing MosaicJSON on backend."""
        if not self._mosaic_exists():
            raise MosaicNotFoundError(f"Mosaic '{self.mosaic_name}' not found in database '{self.db_path}'")

        # If add_first is True, prepend new features, else append
        # We will update the mosaic table with new features
        # For each feature, if quadkey exists, update assets, else insert
        with self.db:
            for feature in features:
                quadkey = feature['quadkey']
                assets = feature['assets']
                cur = self.db.execute(
                    f"SELECT assets FROM {self.mosaic_name} WHERE quadkey = ?",
                    (quadkey,)
                )
                row = cur.fetchone()
                if row is None:
                    # Insert new
                    self.db.execute(
                        f"INSERT INTO {self.mosaic_name} (quadkey, assets) VALUES (?, ?)",
                        (quadkey, json.dumps(assets))
                    )
                else:
                    # Update existing assets
                    existing_assets = json.loads(row['assets'])
                    if add_first:
                        # prepend new assets to existing assets, avoiding duplicates
                        new_assets = assets + [a for a in existing_assets if a not in assets]
                    else:
                        # append new assets to existing assets, avoiding duplicates
                        new_assets = existing_assets + [a for a in assets if a not in existing_assets]
                    self.db.execute(
                        f"UPDATE {self.mosaic_name} SET assets = ? WHERE quadkey = ?",
                        (json.dumps(new_assets), quadkey)
                    )

        # Update metadata mosaicjson and updated timestamp
        metadata = self._fetch_metadata()
        mosaicjson = json.loads(metadata.get('mosaicjson', '{}'))
        # Update features in mosaicjson
        # We merge features by quadkey
        features_dict = {f['quadkey']: f['assets'] for f in mosaicjson.get('features', [])}
        for feature in features:
            qk = feature['quadkey']
            if add_first:
                # prepend new assets
                old_assets = features_dict.get(qk, [])
                features_dict[qk] = feature['assets'] + [a for a in old_assets if a not in feature['assets']]
            else:
                # append new assets
                old_assets = features_dict.get(qk, [])
                features_dict[qk] = old_assets + [a for a in feature['assets'] if a not in old_assets]
        # Rebuild features list
        mosaicjson['features'] = [{'quadkey': k, 'assets': v} for k, v in features_dict.items()]
        now = self._now_isoformat()
        mosaicjson_str = json.dumps(mosaicjson)
        with self.db:
            self.db.execute(
                f"""UPDATE {self._metadata_table} SET mosaicjson = ?, updated = ? WHERE mosaic_name = ?""",
                (mosaicjson_str, now, self.mosaic_name)
            )

    @cached(TTLCache(maxsize=cache_config.maxsize, ttl=cache_config.ttl),
        key=lambda self, x, y, z: hashkey(self.input, x, y, z, self.mosaicid))
    def get_assets(self, x: int, y: int, z: int) ->List[str]:
        """Find assets."""
        # Convert x,y,z to quadkey
        quadkey = morecantile.quadkey(x, y, z)
        assets = self._fetch(quadkey)
        return assets

    @property
    def _quadkeys(self) ->List[str]:
        """Return the list of quadkey tiles."""
        if not self._mosaic_exists():
            return []
        cur = self.db.execute(f"SELECT quadkey FROM {self.mosaic_name}")
        return [row['quadkey'] for row in cur.fetchall()]

    def _fetch_metadata(self) ->Dict:
        """Fetch metadata for the mosaic."""
        cur = self.db.execute(
            f"SELECT * FROM {self._metadata_table} WHERE mosaic_name = ?",
            (self.mosaic_name,)
        )
        row = cur.fetchone()
        if row is None:
            return {}
        return dict(row)

    def _fetch(self, quadkey: str) ->List:
        """Fetch assets for a given quadkey."""
        cur = self.db.execute(
            f"SELECT assets FROM {self.mosaic_name} WHERE quadkey = ?",
            (quadkey,)
        )
        row = cur.fetchone()
        if row is None:
            return []
        assets = json.loads(row['assets'])
        return assets

    def _mosaic_exists(self) ->bool:
        """Check if the mosaic Table already exists."""
        # Check if mosaic table exists
        cur = self.db.execute(
            "SELECT name FROM sqlite_master WHERE type='table' AND name=?",
            (self.mosaic_name,)
        )
        table_exists = cur.fetchone() is not None
        # Also check if metadata exists
        cur = self.db.execute(
            f"SELECT mosaic_name FROM {self._metadata_table} WHERE mosaic_name = ?",
            (self.mosaic_name,)
        )
        metadata_exists = cur.fetchone() is not None
        return table_exists and metadata_exists

    def delete(self):
        """Delete a mosaic."""
        if not self._mosaic_exists():
            raise MosaicNotFoundError(f"Mosaic '{self.mosaic_name}' not found in database '{self.db_path}'")
        with self.db:
            self.db.execute(f"DROP TABLE IF EXISTS {self.mosaic_name}")
            self.db.execute(
                f"DELETE FROM {self._metadata_table} WHERE mosaic_name = ?",
                (self.mosaic_name,)
            )

    @classmethod
    def list_mosaics_in_db(cls, db_path: str) ->List[str]:
        """List Mosaic tables in SQLite database.

        Args:
            db_path (str): SQLite file.

        Returns:
            list: list of mosaic names in database.

        Raises:
            ValueError: if file does NOT exists.

        Examples:
            >>> SQLiteBackend.list_mosaics_in_db("mosaics.db")
            ["test"]

        """
        path = Path(db_path)
        if not path.exists():
            raise ValueError(f"File '{db_path}' does not exist")
        db = sqlite3.connect(db_path)
        db.row_factory = sqlite3.Row
        # Get mosaic names from metadata table
        try:
            cur = db.execute(f"SELECT mosaic_name FROM {cls._metadata_table}")
            mosaics = [row['mosaic_name'] for row in cur.fetchall()]
        except sqlite3.OperationalError:
            # metadata table does not exist, no mosaics
            mosaics = []
        db.close()
        return mosaics

    def _now_isoformat(self) -> str:
        """Return current UTC time in ISO format."""
        from datetime import datetime, timezone
        return datetime.now(timezone.utc).isoformat()
