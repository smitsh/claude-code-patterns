"""Encrypted payload storage on disk, in memory or in any S3-compatible bucket.

A blob belongs to one scope (a task or a run). Purging the scope on its retention date removes the data.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import os
import shutil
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
        return self.encrypt(json.dumps(value).encode()).decode()

    def open(self, sealed: str | None) -> Any:
        return None if sealed is None else json.loads(self.decrypt(sealed.encode()))

    def mac(self, text: str) -> str:
        return hmac.new(self._mac_key, text.encode(), hashlib.sha256).hexdigest()


class BlobStore:
    def __init__(self, cipher: Cipher):
        self.cipher = cipher

    def put(self, scope: str, name: str, value: Any) -> None:
        self._write(self._path(scope, name), self.cipher.encrypt(json.dumps(value).encode()))

    def get(self, scope: str, name: str) -> Any:
        """Raises KeyError when absent."""
        return json.loads(self.cipher.decrypt(self._read(self._path(scope, name))))

    def purge(self, scope: str) -> None:
        self._purge(self._path(scope, ""))

    def _path(self, scope: str, name: str) -> str:
        hashed = self.cipher.mac("scope:" + scope)[:32]  # ids never appear in object names
        return f"{hashed[:2]}/{hashed}/{name}"

    def _write(self, path: str, data: bytes) -> None: ...
    def _read(self, path: str) -> bytes: ...
    def _purge(self, prefix: str) -> None: ...


class MemoryBlobs(BlobStore):
    def __init__(self, cipher: Cipher):
        super().__init__(cipher)
        self.data: dict[str, bytes] = {}

    def _write(self, path, data):
        self.data[path] = data

    def _read(self, path):
        return self.data[path]

    def _purge(self, prefix):
        for k in [k for k in self.data if k.startswith(prefix)]:
            del self.data[k]


class FileBlobs(BlobStore):
    def __init__(self, cipher: Cipher, root: Path):
        super().__init__(cipher)
        self.root = Path(root)

    def _write(self, path, data):
        target = self.root / path
        target.parent.mkdir(parents=True, exist_ok=True)
        tmp = target.with_name(f".{uuid.uuid4().hex}")
        tmp.write_bytes(data)
        os.replace(tmp, target)

    def _read(self, path):
        try:
            return (self.root / path).read_bytes()
        except FileNotFoundError:
            raise KeyError(path) from None

    def _purge(self, prefix):
        shutil.rmtree(self.root / prefix, ignore_errors=True)


class S3Blobs(BlobStore):
    """Endpoint and credentials come from the usual AWS_* variables (AWS_ENDPOINT_URL for MinIO and others)."""

    def __init__(self, cipher: Cipher, bucket: str, prefix: str = ""):
        super().__init__(cipher)
        import boto3

        self.s3, self.bucket, self.prefix = boto3.client("s3"), bucket, prefix.strip("/")

    def _key(self, path):
        return f"{self.prefix}/{path}" if self.prefix else path

    def _write(self, path, data):
        self.s3.put_object(Bucket=self.bucket, Key=self._key(path), Body=data)

    def _read(self, path):
        try:
            return self.s3.get_object(Bucket=self.bucket, Key=self._key(path))["Body"].read()
        except self.s3.exceptions.NoSuchKey:
            raise KeyError(path) from None

    def _purge(self, prefix):
        for page in self.s3.get_paginator("list_objects_v2").paginate(Bucket=self.bucket, Prefix=self._key(prefix)):
            for item in page.get("Contents", []):
                self.s3.delete_object(Bucket=self.bucket, Key=item["Key"])


def open_blobs(where: str, key: str) -> BlobStore:
    cipher = Cipher(key)
    if where == "memory:":
        return MemoryBlobs(cipher)
    if where.startswith("s3://"):
        bucket, _, prefix = where[5:].partition("/")
        return S3Blobs(cipher, bucket, prefix)
    return FileBlobs(cipher, Path(where))
