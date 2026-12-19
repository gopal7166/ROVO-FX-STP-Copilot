import hashlib
import json
import re
from functools import lru_cache
from typing import Any

import redis

from fx_stp_api.graph import TriageGraphResult
from fx_stp_api.synthesizer import PROMPT_HASH, PROMPT_VERSION
from rovo_shared.config import settings
from rovo_shared.guardrails import redact_pii


def _normalize_query_for_key(query: str) -> str:
    """Redacts PII and normalizes case/whitespace so equivalent queries hit the same cache key."""
    redacted, _ = redact_pii(query)
    return re.sub(r"\s+", " ", redacted.strip()).lower()


def build_cache_key(
    query: str,
    *,
    explicit_ref: str | None = None,
    prompt_version: str = PROMPT_VERSION,
    prompt_hash: str = PROMPT_HASH,
    namespace: str = "rovo:triage",
) -> str:
    """Deterministic, prompt-versioned cache key that auto-invalidates on prompt edits."""
    norm_query = _normalize_query_for_key(query)
    norm_ref = explicit_ref.strip().upper() if explicit_ref and explicit_ref.strip() else ""

    canonical = json.dumps(
        {
            "q": norm_query,
            "ref": norm_ref,
            "pv": prompt_version,
            "ph": prompt_hash,
        },
        sort_keys=True,
        separators=(",", ":"),
    )
    digest = hashlib.sha256(canonical.encode("utf-8")).hexdigest()[:24]
    return f"{namespace}:{prompt_version}:{prompt_hash}:{digest}"


def is_cacheable(result: TriageGraphResult) -> bool:
    """Admits only verified, non-blocked, non-fallback, non-quarantined triage results."""
    if result.blocked_by_gate1:
        return False
    if result.served_synthesizer_model in (None, "", "deterministic-fallback"):
        return False
    if result.diagnosis.confidence_score <= 0.0:
        return False
    if result.indirect_injection_alerts:
        return False
    return True


@lru_cache(maxsize=1)
def _get_default_redis_client() -> redis.Redis:
    url = getattr(settings, "redis_url", None)
    if url:
        return redis.Redis.from_url(
            url,
            decode_responses=True,
            socket_connect_timeout=1.5,
            socket_timeout=1.5,
        )

    host = getattr(settings, "redis_host", "localhost")
    port = int(getattr(settings, "redis_port", 6379))
    db = int(getattr(settings, "redis_db", 0))
    return redis.Redis(
        host=host,
        port=port,
        db=db,
        decode_responses=True,
        socket_connect_timeout=1.5,
        socket_timeout=1.5,
    )


class TriageCache:
    """Fail-open Redis cache for verified TriageGraphResult payloads."""

    def __init__(
        self,
        *,
        client: Any | None = None,
        default_ttl_seconds: int = 300,
        namespace: str = "rovo:triage",
    ) -> None:
        self._client = client if client is not None else _get_default_redis_client()
        self.default_ttl_seconds = default_ttl_seconds
        self.namespace = namespace

    def make_key(
        self,
        query: str,
        *,
        explicit_ref: str | None = None,
        prompt_version: str = PROMPT_VERSION,
        prompt_hash: str = PROMPT_HASH,
    ) -> str:
        return build_cache_key(
            query,
            explicit_ref=explicit_ref,
            prompt_version=prompt_version,
            prompt_hash=prompt_hash,
            namespace=self.namespace,
        )

    def ping(self) -> bool:
        try:
            return bool(self._client.ping())
        except Exception:
            return False

    def get(self, key: str) -> TriageGraphResult | None:
        """Returns cached result or None on miss, corrupt payload, or Redis outage."""
        try:
            raw = self._client.get(key)
            if not raw:
                return None
            return TriageGraphResult.model_validate_json(raw)
        except Exception:
            return None

    def set(
        self,
        key: str,
        result: TriageGraphResult,
        *,
        ttl_seconds: int | None = None,
    ) -> bool:
        """Stores cacheable results with TTL; fails open silently on Redis errors."""
        if not is_cacheable(result):
            return False

        ttl = self.default_ttl_seconds if ttl_seconds is None else ttl_seconds
        try:
            self._client.setex(key, ttl, result.model_dump_json())
            return True
        except Exception:
            return False

    def delete(self, key: str) -> bool:
        try:
            return bool(self._client.delete(key))
        except Exception:
            return False