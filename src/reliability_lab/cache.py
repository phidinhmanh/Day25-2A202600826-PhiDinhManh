from __future__ import annotations

import hashlib
import re
import time
from dataclasses import dataclass
from typing import Any

import math
from collections import Counter

# ---------------------------------------------------------------------------
# Shared utilities — use these in both ResponseCache and SharedRedisCache
# ---------------------------------------------------------------------------

PRIVACY_PATTERNS = re.compile(
    r"\b(balance|password|credit.card|ssn|social.security|user.\d+|account.\d+)\b",
    re.IGNORECASE,
)


def _is_uncacheable(query: str) -> bool:
    """Return True if query contains privacy-sensitive keywords."""
    return bool(PRIVACY_PATTERNS.search(query))


def _looks_like_false_hit(query: str, cached_key: str) -> bool:
    """Return True if query and cached key contain different 4-digit numbers (years, IDs)."""
    nums_q = set(re.findall(r"\b\d{4}\b", query))
    nums_c = set(re.findall(r"\b\d{4}\b", cached_key))
    return bool(nums_q and nums_c and nums_q != nums_c)


# ---------------------------------------------------------------------------
# In-memory cache (existing)
# ---------------------------------------------------------------------------


@dataclass(slots=True)
class CacheEntry:
    key: str
    value: str
    created_at: float
    metadata: dict[str, str]


class ResponseCache:
    """Simple in-memory cache skeleton.

    TODO(student): Add a better semantic similarity function and false-hit guardrails.
    Use the module-level _is_uncacheable() and _looks_like_false_hit() helpers in your
    get() and set() methods.  For production, replace with SharedRedisCache.
    """

    def __init__(self, ttl_seconds: int, similarity_threshold: float):
        self.ttl_seconds = ttl_seconds
        self.similarity_threshold = similarity_threshold
        self._entries: list[CacheEntry] = []
        self.false_hit_log: list[dict[str, Any]] = []

    def get(self, query: str) -> tuple[str | None, float]:
        """Look up a cached response by semantic similarity."""
        if _is_uncacheable(query):
            return None, 0.0

        now = time.time()
        # Evict expired entries
        self._entries = [
            entry for entry in self._entries
            if (now - entry.created_at) <= self.ttl_seconds
        ]

        if not self._entries:
            return None, 0.0

        best_entry = None
        best_score = -1.0

        for entry in self._entries:
            score = self.similarity(query, entry.key)
            if score > best_score:
                best_score = score
                best_entry = entry

        if best_entry is not None and best_score >= self.similarity_threshold:
            if _looks_like_false_hit(query, best_entry.key):
                self.false_hit_log.append({
                    "query": query,
                    "cached_key": best_entry.key,
                    "reason": "date_or_number_mismatch",
                    "ts": time.time()
                })
                return None, best_score
            return best_entry.value, best_score

        return None, max(0.0, best_score)

    def set(self, query: str, value: str, metadata: dict[str, str] | None = None) -> None:
        """Store a response in cache."""
        if _is_uncacheable(query):
            return
        entry = CacheEntry(
            key=query,
            value=value,
            created_at=time.time(),
            metadata=metadata or {}
        )
        self._entries.append(entry)

    @staticmethod
    def similarity(a: str, b: str) -> float:
        """Compute semantic similarity between two strings."""
        if a == b:
            return 1.0

        # Tokenize both strings into lowercase words + character 3-grams
        def _get_tokens(text: str) -> list[str]:
            cleaned = re.sub(r"[^\w\s]", "", text.lower())
            words = cleaned.split()
            tokens = []
            for w in words:
                tokens.append(w)
                if len(w) >= 3:
                    for i in range(len(w) - 2):
                        tokens.append(w[i:i+3])
            return tokens

        tokens_a = _get_tokens(a)
        tokens_b = _get_tokens(b)

        if not tokens_a or not tokens_b:
            return 0.0

        v1 = Counter(tokens_a)
        v2 = Counter(tokens_b)

        dot = sum(v1[k] * v2[k] for k in v1 if k in v2)
        mag1 = math.sqrt(sum(val ** 2 for val in v1.values()))
        mag2 = math.sqrt(sum(val ** 2 for val in v2.values()))

        return dot / (mag1 * mag2)


# ---------------------------------------------------------------------------
# Redis shared cache (new)
# ---------------------------------------------------------------------------


class SharedRedisCache:
    """Redis-backed shared cache for multi-instance deployments.

    TODO(student): Implement the get() and set() methods using Redis commands
    so that cache state is shared across multiple gateway instances.

    Data model (suggested):
        Key    = "{prefix}{query_hash}"   (Redis String namespace)
        Value  = Redis Hash with fields:  "query", "response"
        TTL    = Redis EXPIRE (automatic cleanup — no manual eviction)

    For similarity lookup: SCAN all keys with self.prefix, HGET each entry's
    "query" field, compute similarity locally via ResponseCache.similarity().

    Provided helpers:
        _is_uncacheable(query)          — True if privacy-sensitive
        _looks_like_false_hit(q, key)   — True if 4-digit numbers differ
        self._query_hash(query)         — deterministic short hash for Redis key
        ResponseCache.similarity(a, b)  — reuse your improved similarity function
    """

    def __init__(
        self,
        redis_url: str,
        ttl_seconds: int,
        similarity_threshold: float,
        prefix: str = "rl:cache:",
    ):
        import redis as redis_lib

        self.ttl_seconds = ttl_seconds
        self.similarity_threshold = similarity_threshold
        self.prefix = prefix
        self.false_hit_log: list[dict[str, object]] = []
        self._redis: Any = redis_lib.Redis.from_url(redis_url, decode_responses=True)

    def ping(self) -> bool:
        """Check Redis connectivity."""
        try:
            return bool(self._redis.ping())
        except Exception:
            return False

    def get(self, query: str) -> tuple[str | None, float]:
        """Look up a cached response from Redis."""
        if _is_uncacheable(query):
            return None, 0.0
            
        exact_key = f"{self.prefix}{self._query_hash(query)}"
        exact_response = self._redis.hget(exact_key, "response")
        if exact_response is not None:
            return exact_response, 1.0
            
        best_score = -1.0
        best_cached_query = None
        best_response = None
        
        for key in self._redis.scan_iter(f"{self.prefix}*"):
            entry = self._redis.hgetall(key)
            cached_query = entry.get("query")
            cached_response = entry.get("response")
            if cached_query is not None and cached_response is not None:
                score = ResponseCache.similarity(query, cached_query)
                if score > best_score:
                    best_score = score
                    best_cached_query = cached_query
                    best_response = cached_response
                    
        if best_cached_query is not None and best_score >= self.similarity_threshold:
            if _looks_like_false_hit(query, best_cached_query):
                self.false_hit_log.append({
                    "query": query,
                    "cached_key": best_cached_query,
                    "reason": "date_or_number_mismatch",
                    "ts": time.time()
                })
                return None, best_score
            return best_response, best_score
            
        return None, max(0.0, best_score)

    def set(self, query: str, value: str, metadata: dict[str, str] | None = None) -> None:
        """Store a response in Redis with TTL."""
        if _is_uncacheable(query):
            return
        key = f"{self.prefix}{self._query_hash(query)}"
        self._redis.hset(key, mapping={"query": query, "response": value})
        self._redis.expire(key, self.ttl_seconds)

    def flush(self) -> None:
        """Remove all entries with this cache prefix (for testing)."""
        for key in self._redis.scan_iter(f"{self.prefix}*"):
            self._redis.delete(key)

    def close(self) -> None:
        """Close Redis connection."""
        if self._redis is not None:
            self._redis.close()

    @staticmethod
    def _query_hash(query: str) -> str:
        """Deterministic short hash for a query string."""
        return hashlib.md5(query.lower().strip().encode()).hexdigest()[:12]
