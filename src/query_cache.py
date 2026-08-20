"""TTL cache for hot read paths; optional Redis backend for multi-worker API."""

from __future__ import annotations

import hashlib
import json
import threading
import time
from typing import Any, Callable, Hashable, TypeVar

from config import get_settings
from logging_setup import get_logger

_LOG = get_logger("query_cache")

T = TypeVar("T")

_lock = threading.Lock()
_memory: dict[str, tuple[float, str]] = {}
_redis_client: Any = None
_redis_checked = False


def _stable_key(key: Hashable) -> str:
    """Deterministic digest of a cache key.

    ``hash()`` was used here, but Python salts string hashing per process
    (PYTHONHASHSEED), so the same logical key produced a different Redis key in
    every worker and after every restart - the shared cache never hit, and a
    64-bit collision could have served one tenant's rows to another.
    """
    return hashlib.sha256(repr(key).encode("utf-8")).hexdigest()[:32]


def _redis_key(key: Hashable) -> str:
    return f"tms:cache:{_stable_key(key)}"


def _get_redis() -> Any | None:
    global _redis_client, _redis_checked
    if _redis_checked:
        return _redis_client
    _redis_checked = True
    url = (get_settings().redis_url or "").strip()
    if not url:
        return None
    try:
        import redis  # type: ignore

        _redis_client = redis.from_url(url, decode_responses=True)
        _redis_client.ping()
        _LOG.info("query cache using Redis at %s", url.split("@")[-1])
    except Exception as exc:
        _LOG.warning("Redis unavailable (%s); using in-process cache", exc)
        _redis_client = None
    return _redis_client


_MAX_MEMORY_ENTRIES = 5000
_key_locks: dict[str, threading.Lock] = {}


def _key_lock(mem_key: str) -> threading.Lock:
    with _lock:
        lk = _key_locks.get(mem_key)
        if lk is None:
            lk = threading.Lock()
            _key_locks[mem_key] = lk
            if len(_key_locks) > _MAX_MEMORY_ENTRIES * 2:
                for k in list(_key_locks)[: _MAX_MEMORY_ENTRIES]:
                    if k not in _memory:
                        _key_locks.pop(k, None)
        return lk


def _evict_locked(now: float, ttl_sec: float) -> None:
    """Drop expired entries; entries were previously never removed."""
    stale = [k for k, (seen, _p) in _memory.items() if now - seen >= ttl_sec]
    for k in stale:
        _memory.pop(k, None)
    if len(_memory) > _MAX_MEMORY_ENTRIES:
        for k in sorted(_memory, key=lambda x: _memory[x][0])[: len(_memory) - _MAX_MEMORY_ENTRIES]:
            _memory.pop(k, None)


def cache_get_or_set(key: Hashable, ttl_sec: float, factory: Callable[[], T]) -> T:
    if ttl_sec <= 0:
        return factory()

    rkey = _redis_key(key)
    client = _get_redis()
    if client is not None:
        try:
            raw = client.get(rkey)
            if raw is not None:
                return json.loads(raw)
        except Exception as exc:
            _LOG.debug("redis get failed: %s", exc)

    now = time.monotonic()
    mem_key = _stable_key(key)
    with _lock:
        entry = _memory.get(mem_key)
        if entry is not None and (now - entry[0]) < ttl_sec:
            return json.loads(entry[1])

    # One builder per key at a time: without this every concurrent miss ran the
    # same query (a cache stampede on the hottest paths).
    build_lock = _key_lock(mem_key)
    with build_lock:
        with _lock:
            entry = _memory.get(mem_key)
            if entry is not None and (time.monotonic() - entry[0]) < ttl_sec:
                return json.loads(entry[1])
        value = factory()
        payload = json.dumps(value, default=str)
    with _lock:
        _memory[mem_key] = (now, payload)
        _evict_locked(now, ttl_sec)
    if client is not None:
        try:
            # setex is deprecated in redis-py >= 8; set(..., ex=) is the successor.
            client.set(rkey, payload, ex=max(1, int(ttl_sec)))
        except Exception as exc:
            _LOG.debug("redis set failed: %s", exc)
    return value


def cache_clear() -> None:
    with _lock:
        _memory.clear()
    client = _get_redis()
    if client is not None:
        try:
            for k in client.scan_iter("tms:cache:*"):
                client.delete(k)
        except Exception as exc:
            _LOG.debug("redis clear failed: %s", exc)


def cache_peek(key: Hashable, ttl_sec: float):
    """Return a cached value or None. Never runs a factory."""
    if ttl_sec <= 0:
        return None
    mem_key = _stable_key(key)
    client = _get_redis()
    if client is not None:
        try:
            raw = client.get(_redis_key(key))
            if raw is not None:
                return json.loads(raw)
        except Exception as exc:
            _LOG.debug("redis peek failed: %s", exc)
    with _lock:
        entry = _memory.get(mem_key)
        if entry is not None and (time.monotonic() - entry[0]) < ttl_sec:
            return json.loads(entry[1])
    return None


def cache_put(key: Hashable, ttl_sec: float, value) -> None:
    """Store a value under the same keying scheme as cache_get_or_set."""
    if ttl_sec <= 0:
        return
    payload = json.dumps(value, default=str)
    now = time.monotonic()
    with _lock:
        _memory[_stable_key(key)] = (now, payload)
        _evict_locked(now, ttl_sec)
    client = _get_redis()
    if client is not None:
        try:
            client.set(_redis_key(key), payload, ex=max(1, int(ttl_sec)))
        except Exception as exc:
            _LOG.debug("redis put failed: %s", exc)
