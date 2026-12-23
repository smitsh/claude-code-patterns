"""Encrypted payload storage.

Blobs are deduplicated by content *within a scope* (one task or one claim), never across scopes, so
purging a scope on its deletion date really removes the data.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import os
import shutil
import threading
import uuid
import zlib
from pathlib import Path
from typing import Any

from cryptography.fernet import Fernet


class Cipher:
    def __init__(self, key: str):
        self._fernet = Fernet(key.encode())
        self._mac_key = hashlib.sha256(b"mac:" + key.encode()).digest()

    def encrypt(self, raw: bytes) -> bytes:
        return self._fernet.encrypt(zlib.compress(raw, 1))

    def decrypt(self, token: bytes) -> bytes:
        return zlib.decompress(self._fernet.decrypt(token))

    def seal(self, value: Any) -> str:
        """Encrypt a JSON value for a database column."""
        return self.encrypt(json.dumps(value).encode()).decode()

    def open(self, sealed: str | None) -> Any:
        return None if sealed is None else json.loads(self.decrypt(sealed.encode()))

    def mac(self, text: str) -> str:
        return hmac.new(self._mac_key, text.encode(), hashlib.sha256).hexdigest()


class BlobStore:
    """put/get/purge over some object store. Subclasses move opaque, already-encrypted bytes."""

    def __init__(self, cipher: Cipher):
        self.cipher = cipher

    def put(self, scope: str, value: Any) -> str:
        raw = json.dumps(value, sort_keys=True).encode()
        ref = self.cipher.mac(raw.decode())[:32]
        if not self._exists(self._scope(scope), ref):
            self._write(self._scope(scope), ref, self.cipher.encrypt(raw))
        return ref

    def get(self, scope: str, ref: str) -> Any:
        return json.loads(self.cipher.decrypt(self._read(self._scope(scope), ref)))

    def purge(self, scope: str) -> None:
        self._purge(self._scope(scope))

    def _scope(self, scope: str) -> str:
        return self.cipher.mac("scope:" + scope)[:32]  # ids never appear in object names

    def _exists(self, scope: str, ref: str) -> bool: ...
    def _write(self, scope: str, ref: str, data: bytes) -> None: ...
    def _read(self, scope: str, ref: str) -> bytes: ...
    def _purge(self, scope: str) -> None: ...


class FileBlobStore(BlobStore):
    def __init__(self, cipher: Cipher, root: Path):
        super().__init__(cipher)
        self.root = Path(root)

    def _path(self, scope: str, ref: str) -> Path:
        return self.root / scope[:2] / scope / ref

    def _exists(self, scope, ref):
        return self._path(scope, ref).exists()

    def _write(self, scope, ref, data):
        path = self._path(scope, ref)
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_name(f".{ref}.{uuid.uuid4().hex}")
        tmp.write_bytes(data)
        os.replace(tmp, path)

    def _read(self, scope, ref):
        try:
            return self._path(scope, ref).read_bytes()
        except FileNotFoundError:
            raise KeyError(ref) from None

    def _purge(self, scope):
        shutil.rmtree(self.root / scope[:2] / scope, ignore_errors=True)


class MemoryBlobStore(BlobStore):
    """For tests and the in-process demo."""

    def __init__(self, cipher: Cipher):
        super().__init__(cipher)
        self._data: dict[str, dict[str, bytes]] = {}
        self._lock = threading.Lock()

    def _exists(self, scope, ref):
        return ref in self._data.get(scope, {})

    def _write(self, scope, ref, data):
        with self._lock:
            self._data.setdefault(scope, {})[ref] = data

    def _read(self, scope, ref):
        return self._data[scope][ref]

    def _purge(self, scope):
        with self._lock:
            self._data.pop(scope, None)
