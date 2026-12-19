import asyncio
from dataclasses import dataclass
import hashlib
import json
from uuid import UUID

from app.models import Resource
from app.storage import IdempotentResponse, Store
from .contracts import APIError


@dataclass(frozen=True, slots=True)
class Accepted:
    body: dict | Resource
    status: int = 200
    value: object = None


class IdempotentWrite:
    def __init__(self, store: Store):
        self.store = store
        self._locks: dict[str, tuple[asyncio.Lock, int]] = {}

    async def run(self, key: str | None, method: str, path: str, body: dict, operation) -> IdempotentResponse:
        try:
            if key is None:
                raise ValueError
            parsed = UUID(key)
            if str(parsed) != key.lower():
                raise ValueError
        except ValueError as exc:
            raise APIError(422, "INVALID_INPUT", "写请求需要 UUID 格式的 Idempotency-Key。") from exc
        key = str(parsed)
        encoded = json.dumps(body, sort_keys=True, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        fingerprint = hashlib.sha256(encoded).hexdigest()
        lock, count = self._locks.get(key, (asyncio.Lock(), 0))
        self._locks[key] = lock, count + 1
        try:
            async with lock:
                previous = self.store.read(lambda reader: reader.idempotency(key))
                if previous is not None:
                    if (previous.method, previous.path, previous.request_hash) != (method, path, fingerprint):
                        raise APIError(409, "KEY_CONFLICT", "幂等键已用于其他请求，请生成新键。")
                    return previous

                async def accept(change):
                    def perform(tx):
                        accepted = change(tx)
                        value = accepted.body
                        if isinstance(value, Resource):
                            value = value.model_dump(mode="json")
                        response = IdempotentResponse(method, path, fingerprint, accepted.status, value)
                        tx.put_idempotency(key, response)
                        return response, accepted.value

                    return await self.store.write(perform)

                return await operation(accept)
        finally:
            _, count = self._locks[key]
            if count <= 1:
                del self._locks[key]
            else:
                self._locks[key] = lock, count - 1
