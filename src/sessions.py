"""Conversation memory keyed to the OWNER of the conversation.

Two defects drove this module out of `api.py`:

* history was keyed on the client-supplied ``session_id`` alone, so two users
  quoting the same id shared a conversation (a user read back another tenant's
  question verbatim);
* the store never evicted, so it grew without bound and any client could create
  entries at will.

Sessions are identified by ``(user_id, session_id)``, capped in number, and
expired on idle.

Backends
--------
``RedisSessionStore``  - shared across processes. Required before running more
                         than one gunicorn worker, otherwise each worker holds a
                         different slice of the conversation and history appears
                         to come and go depending on which one answers.
``MemorySessionStore`` - in-process fallback for single-worker and local use.

``build_session_store()`` picks Redis when ``REDIS_URL`` is set and reachable,
and falls back to memory with a warning rather than failing to start.
"""

from __future__ import annotations

import json
import threading
import time
from collections import OrderedDict, deque
from typing import Deque, List, Optional, Tuple

from logging_setup import get_logger
from session_memory import ChatTurn

_LOG = get_logger("sessions")

SessionKey = Tuple[int, str]


class MemorySessionStore:
    """Bounded, idle-expiring conversation store keyed by (user_id, session_id)."""

    backend = "memory"
    shared_across_workers = False

    def __init__(self, max_turns: int = 15, max_sessions: int = 1000, ttl_sec: int = 3600):
        self._max_turns = max_turns
        self._max_sessions = max_sessions
        self._ttl = ttl_sec
        self._lock = threading.Lock()
        # OrderedDict gives LRU ordering for free.
        self._data: "OrderedDict[SessionKey, Tuple[float, Deque[ChatTurn]]]" = OrderedDict()

    def _purge_locked(self, now: float) -> None:
        expired = [k for k, (seen, _m) in self._data.items() if now - seen > self._ttl]
        for k in expired:
            self._data.pop(k, None)
        while len(self._data) > self._max_sessions:
            evicted, _ = self._data.popitem(last=False)  # oldest
            _LOG.info("session evicted under pressure user_id=%s", evicted[0])

    def history(self, user_id: int, session_id: str) -> List[ChatTurn]:
        """Turns this user has had in this session. Never another user's."""
        if not session_id:
            return []
        now = time.monotonic()
        with self._lock:
            self._purge_locked(now)
            entry = self._data.get((user_id, session_id))
            if entry is None:
                return []
            self._data.move_to_end((user_id, session_id))
            return list(entry[1])

    def append(self, user_id: int, session_id: str, question: str, answer: str) -> None:
        if not session_id:
            return
        now = time.monotonic()
        key = (user_id, session_id)
        with self._lock:
            entry = self._data.get(key)
            if entry is None:
                entry = (now, deque(maxlen=self._max_turns))
                self._data[key] = entry
            entry[1].append((question, answer))
            self._data[key] = (now, entry[1])
            self._data.move_to_end(key)
            self._purge_locked(now)

    def reset(self, user_id: int, session_id: str) -> bool:
        """Clear one session. Returns True if this user actually had one."""
        with self._lock:
            return self._data.pop((user_id, session_id), None) is not None

    def stats(self) -> dict:
        with self._lock:
            return {"backend": self.backend, "shared": self.shared_across_workers,
                    "sessions": len(self._data), "max_sessions": self._max_sessions,
                    "ttl_sec": self._ttl, "max_turns": self._max_turns}

    def clear(self) -> None:
        with self._lock:
            self._data.clear()


class RedisSessionStore:
    """Same contract, backed by Redis so every worker sees one conversation.

    One key per (user_id, session_id) holding a JSON list of turns, trimmed to
    ``max_turns`` and given an idle TTL that is refreshed on every write. Redis
    expiry replaces the LRU cap: there is no global sweep to run.

    A Redis failure degrades to "no history" rather than raising - losing context
    is a worse answer, but a failed one is worse still.
    """

    backend = "redis"
    shared_across_workers = True

    def __init__(self, client, max_turns: int = 15, ttl_sec: int = 3600,
                 prefix: str = "tms:sess"):
        self._r = client
        self._max_turns = max_turns
        self._ttl = ttl_sec
        self._prefix = prefix

    def _key(self, user_id: int, session_id: str) -> str:
        # user_id is part of the key, so a guessed session id grants nothing.
        return f"{self._prefix}:{int(user_id)}:{session_id}"

    def history(self, user_id: int, session_id: str) -> List[ChatTurn]:
        if not session_id:
            return []
        try:
            raw = self._r.get(self._key(user_id, session_id))
            if not raw:
                return []
            self._r.expire(self._key(user_id, session_id), self._ttl)
            return [(t[0], t[1]) for t in json.loads(raw)]
        except Exception as exc:
            _LOG.warning("redis session read failed user_id=%s: %s", user_id, exc)
            return []

    def append(self, user_id: int, session_id: str, question: str, answer: str) -> None:
        if not session_id:
            return
        key = self._key(user_id, session_id)
        try:
            raw = self._r.get(key)
            turns = json.loads(raw) if raw else []
            turns.append([question, answer])
            if len(turns) > self._max_turns:
                turns = turns[-self._max_turns:]
            self._r.set(key, json.dumps(turns), ex=self._ttl)
        except Exception as exc:
            _LOG.warning("redis session write failed user_id=%s: %s", user_id, exc)

    def reset(self, user_id: int, session_id: str) -> bool:
        try:
            return bool(self._r.delete(self._key(user_id, session_id)))
        except Exception as exc:
            _LOG.warning("redis session delete failed user_id=%s: %s", user_id, exc)
            return False

    def stats(self) -> dict:
        out = {"backend": self.backend, "shared": self.shared_across_workers,
               "ttl_sec": self._ttl, "max_turns": self._max_turns}
        try:
            out["sessions"] = len(list(self._r.scan_iter(f"{self._prefix}:*", count=500)))
        except Exception:
            out["sessions"] = None
        return out

    def clear(self) -> None:
        try:
            for k in self._r.scan_iter(f"{self._prefix}:*", count=500):
                self._r.delete(k)
        except Exception as exc:
            _LOG.warning("redis session clear failed: %s", exc)


def build_session_store(max_turns: int = 15, max_sessions: int = 1000,
                        ttl_sec: int = 3600, redis_url: Optional[str] = None):
    """Redis when configured and reachable, otherwise in-process."""
    url = (redis_url or "").strip()
    if url:
        try:
            import redis  # type: ignore

            client = redis.from_url(url, decode_responses=True,
                                    socket_connect_timeout=3, socket_timeout=3)
            client.ping()
            _LOG.info("session store: redis at %s", url.split("@")[-1])
            return RedisSessionStore(client, max_turns=max_turns, ttl_sec=ttl_sec)
        except Exception as exc:
            _LOG.warning(
                "REDIS_URL is set but unreachable (%s); falling back to in-process "
                "sessions. Do NOT run more than one worker in this state.", exc,
            )
    return MemorySessionStore(max_turns=max_turns, max_sessions=max_sessions, ttl_sec=ttl_sec)


# Back-compat: `SessionStore` was the in-process class before Redis was added.
SessionStore = MemorySessionStore
