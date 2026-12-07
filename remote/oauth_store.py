"""Postgres/SQLite-backed AsyncKeyValue store for FastMCP OAuth persistence.

Keeps OAuth DCR client registrations, auth codes, and upstream token state
across Render container restarts/sleep cycles without needing Redis.
"""
import asyncio
import base64
import hashlib
from collections.abc import Mapping, Sequence
from typing import Any

from . import config, storage

_DEFAULT_COLLECTION = "default"


class DatabaseKVStore:
    """Implements py-key-value-aio's AsyncKeyValue protocol on top of storage.oauth_kv."""

    def _col(self, collection: str | None) -> str:
        return (collection or _DEFAULT_COLLECTION).strip() or _DEFAULT_COLLECTION

    async def get(self, key: str, *, collection: str | None = None) -> dict[str, Any] | None:
        val, _ = await asyncio.to_thread(storage.kv_get, self._col(collection), key)
        return val

    async def get_many(
        self, keys: Sequence[str], *, collection: str | None = None
    ) -> list[dict[str, Any] | None]:
        col = self._col(collection)
        return [
            (await asyncio.to_thread(storage.kv_get, col, k))[0]
            for k in keys
        ]

    async def ttl(
        self, key: str, *, collection: str | None = None
    ) -> tuple[dict[str, Any] | None, float | None]:
        return await asyncio.to_thread(storage.kv_get, self._col(collection), key)

    async def put(
        self,
        key: str,
        value: Mapping[str, Any],
        *,
        collection: str | None = None,
        ttl: float | None = None,
    ) -> None:
        await asyncio.to_thread(storage.kv_put, self._col(collection), key, dict(value), ttl)

    async def put_many(
        self,
        keys: Sequence[str],
        values: Sequence[Mapping[str, Any]],
        *,
        collection: str | None = None,
        ttl: float | None = None,
    ) -> None:
        col = self._col(collection)
        for k, v in zip(keys, values):
            await asyncio.to_thread(storage.kv_put, col, k, dict(v), ttl)

    async def delete(self, key: str, *, collection: str | None = None) -> bool:
        return await asyncio.to_thread(storage.kv_delete, self._col(collection), key)

    async def delete_many(self, keys: Sequence[str], *, collection: str | None = None) -> int:
        col = self._col(collection)
        count = 0
        for k in keys:
            if await asyncio.to_thread(storage.kv_delete, col, k):
                count += 1
        return count


def build_oauth_storage():
    """Return an encrypted AsyncKeyValue store when Fernet is available, else raw DB store."""
    raw_store = DatabaseKVStore()
    seed = config.JWT_SIGNING_KEY or "setu-fallback-storage-key"
    try:
        from cryptography.fernet import Fernet
        from key_value.aio.wrappers.encryption import FernetEncryptionWrapper

        fernet_key = base64.urlsafe_b64encode(hashlib.sha256(seed.encode("utf-8")).digest())
        return FernetEncryptionWrapper(key_value=raw_store, fernet=Fernet(fernet_key))
    except Exception:
        return raw_store
