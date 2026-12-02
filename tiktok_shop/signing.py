"""TikTok Shop Open API v202309 HMAC-SHA256 request signing (SRP: pure cryptographic helpers)."""

import hashlib
import hmac
import json
import time
from typing import Any, Dict, Optional

OAUTH_STATE_TTL_SECONDS = 600


def create_oauth_state(app_secret: str, nonce: str, *, issued_at: Optional[int] = None) -> str:
    """Create an HMAC-SHA256 signed OAuth2 state token ``<ts>.<nonce>.<mac>``."""
    ts = int(time.time()) if issued_at is None else int(issued_at)
    msg = f"tiktok_oauth_state:{ts}:{nonce}".encode("utf-8")
    mac = hmac.new(app_secret.encode("utf-8"), msg, hashlib.sha256).hexdigest()
    return f"{ts}.{nonce}.{mac}"


def verify_oauth_state(
    app_secret: str,
    state: str,
    *,
    ttl_seconds: int = OAUTH_STATE_TTL_SECONDS,
    now: Optional[int] = None,
) -> Optional[str]:
    """Verify HMAC signature and expiry of an OAuth2 state token; return its nonce or None."""
    if not state or not app_secret:
        return None
    parts = state.split(".")
    if len(parts) != 3:
        return None
    ts_raw, nonce, provided_mac = parts
    if not nonce or not ts_raw.isdigit():
        return None
    ts = int(ts_raw)
    current = int(time.time()) if now is None else int(now)
    if current - ts < 0 or current - ts > ttl_seconds:
        return None
    msg = f"tiktok_oauth_state:{ts}:{nonce}".encode("utf-8")
    expected_mac = hmac.new(app_secret.encode("utf-8"), msg, hashlib.sha256).hexdigest()
    if not hmac.compare_digest(provided_mac, expected_mac):
        return None
    return nonce


def canonical_json(payload: Optional[Dict[str, Any]]) -> str:
    """Serialize a JSON payload without whitespace so the signed string matches the wire body."""
    if payload is None:
        return ""
    return json.dumps(payload, separators=(",", ":"), ensure_ascii=False)


def compute_tiktok_signature(
    app_secret: str,
    api_path: str,
    query_params: Dict[str, Any],
    body_str: str = "",
) -> str:
    """Compute TikTok Shop v202309 HMAC-SHA256 signature.

    1. Drop ``sign`` and ``access_token`` from query parameters.
    2. Sort remaining keys lexicographically and concatenate ``key + str(val)``.
    3. Prepend ``api_path`` and append raw ``body_str`` (for non-GET requests).
    4. Wrap with ``app_secret`` on both sides and compute lowercase hex HMAC-SHA256.
    """
    filtered = {
        k: v
        for k, v in query_params.items()
        if k not in ("sign", "access_token") and v is not None
    }
    sorted_query = "".join(f"{k}{filtered[k]}" for k in sorted(filtered.keys()))
    wrapped = f"{app_secret}{api_path}{sorted_query}{body_str}{app_secret}"
    return hmac.new(
        app_secret.encode("utf-8"),
        wrapped.encode("utf-8"),
        hashlib.sha256,
    ).hexdigest()
