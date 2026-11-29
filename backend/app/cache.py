import hashlib
import json
import os
import threading
from typing import Any

from app.config import get_settings

try:
    import redis as redis_lib
except ImportError:  # pragma: no cover
    redis_lib = None


_CLIENT_LOCK = threading.Lock()
_REDIS_CLIENTS: dict[str, Any] = {}


def _candidate_redis_urls(raw_url: str) -> list[str]:
    url = raw_url.strip()
    if not url:
        return []
    # Outside Docker, 'redis' service hostname triggers slow DNS timeouts on Windows;
    # try 127.0.0.1 instead so local/port-mapped Redis works in <2ms without stalling.
    if "://redis:" in url and not os.path.exists("/.dockerenv"):
        return [url.replace("://redis:", "://127.0.0.1:", 1)]
    return [url]


def get_redis_client(redis_url: str | None = None) -> Any:
    """Return a verified Redis client for redis_url, or None if disabled/unreachable."""
    if redis_url == "" or redis_lib is None:
        return None
    effective = (get_settings().redis_url if redis_url is None else redis_url).strip()
    if not effective:
        return None

    with _CLIENT_LOCK:
        cached = _REDIS_CLIENTS.get(effective)
        if cached is not None:
            try:
                cached.ping()
                return cached
            except Exception:
                _REDIS_CLIENTS.pop(effective, None)

        is_local_probe = any(
            h in effective for h in ("://redis:", "://localhost", "://127.0.0.1")
        ) and not os.path.exists("/.dockerenv")
        timeout = 0.2 if is_local_probe else (0.5 if os.path.exists("/.dockerenv") else 2.5)
        for candidate in _candidate_redis_urls(effective):
            try:
                client = redis_lib.Redis.from_url(
                    candidate,
                    socket_connect_timeout=timeout,
                    socket_timeout=timeout,
                    decode_responses=True,
                )
                client.ping()
                _REDIS_CLIENTS[effective] = client
                return client
            except Exception:
                continue
    return None


class RedisCache:
    """Generation-versioned Redis snapshot cache & cross-process sync state store."""

    GEN_KEY = "emds:cache:gen"
    SYNC_KEY = "emds:sync:state"

    def __init__(self, redis_url: str | None = None, ttl_seconds: int | None = None) -> None:
        settings = get_settings()
        self.redis_url = redis_url
        self.ttl_seconds = ttl_seconds if ttl_seconds is not None else settings.cache_ttl_seconds
        self._client = get_redis_client(redis_url)

    def _conn(self) -> Any:
        if self._client is None and self.redis_url != "":
            self._client = get_redis_client(self.redis_url)
        return self._client

    @property
    def connected(self) -> bool:
        client = self._conn()
        if client is None:
            return False
        try:
            client.ping()
            return True
        except Exception:
            self._client = None
            return False

    def _generation(self, client: Any) -> str:
        val = client.get(self.GEN_KEY)
        if val is None:
            client.setnx(self.GEN_KEY, "1")
            return client.get(self.GEN_KEY) or "1"
        return str(val)

    @staticmethod
    def hash_params(payload: Any) -> str:
        raw = json.dumps(payload, sort_keys=True, default=str)
        return hashlib.sha1(raw.encode("utf-8")).hexdigest()[:16]

    def get_json(self, namespace: str, key: str) -> Any | None:
        client = self._conn()
        if client is None:
            return None
        try:
            gen = self._generation(client)
            raw = client.get(f"emds:v{gen}:{namespace}:{key}")
            return json.loads(raw) if raw else None
        except Exception:
            self._client = None
            return None

    def set_json(self, namespace: str, key: str, value: Any) -> None:
        client = self._conn()
        if client is None:
            return
        try:
            gen = self._generation(client)
            client.setex(
                f"emds:v{gen}:{namespace}:{key}",
                self.ttl_seconds,
                json.dumps(value),
            )
        except Exception:
            self._client = None

    def invalidate_all(self) -> None:
        client = self._conn()
        if client is None:
            return
        try:
            client.incr(self.GEN_KEY)
        except Exception:
            self._client = None

    def set_sync_state(self, last_sync_at: str, cached_fallback: bool) -> None:
        client = self._conn()
        if client is None:
            return
        try:
            client.set(
                self.SYNC_KEY,
                json.dumps(
                    {
                        "last_sync_at": last_sync_at,
                        "cached_fallback": bool(cached_fallback),
                    }
                ),
            )
        except Exception:
            self._client = None

    def get_sync_state(self) -> tuple[str | None, bool | None]:
        client = self._conn()
        if client is None:
            return (None, None)
        try:
            raw = client.get(self.SYNC_KEY)
            if not raw:
                return (None, None)
            parsed = json.loads(raw)
            return (parsed.get("last_sync_at"), bool(parsed.get("cached_fallback", False)))
        except Exception:
            self._client = None
            return (None, None)

    def snapshot(self) -> dict:
        client = self._conn()
        is_up = False
        gen = 1
        if client is not None:
            try:
                client.ping()
                is_up = True
                gen = int(self._generation(client))
            except Exception:
                self._client = None
        return {
            "backend": "redis" if is_up else "in_memory_fallback",
            "redis_connected": is_up,
            "ttl_seconds": self.ttl_seconds,
            "generation": gen,
        }
