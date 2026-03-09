"""API key authentication for /api/v1/* and session auth for the web dashboard."""

from __future__ import annotations

import hashlib
import hmac
import secrets
import time

from fastapi import Header, HTTPException

from ..config import load_settings, save_settings

# ── Dashboard session cookie ──────────────────────────────────────────────────

SESSION_COOKIE = "skvil_genesis_session"
_SESSION_TTL = 86400 * 7  # 7 days


def _session_secret(password: str) -> bytes:
    """Derive a stable signing key from the dashboard password."""
    return hashlib.pbkdf2_hmac("sha256", password.encode(), b"skvil-genesis-session-v1", 100_000)


def create_session_token(password: str) -> str:
    """Return a signed cookie value: {nonce}.{ts}.{hmac}."""
    nonce = secrets.token_hex(32)
    ts = str(int(time.time()))
    payload = f"{nonce}.{ts}"
    sig = hmac.new(_session_secret(password), payload.encode(), hashlib.sha256).hexdigest()
    return f"{payload}.{sig}"


def verify_session_token(token: str, password: str) -> bool:
    """Return True if the session token is valid and not expired."""
    try:
        last_dot = token.rfind(".")
        if last_dot == -1:
            return False
        payload = token[:last_dot]
        sig = token[last_dot + 1:]
        expected = hmac.new(_session_secret(password), payload.encode(), hashlib.sha256).hexdigest()
        if not hmac.compare_digest(sig, expected):
            return False
        ts = int(payload.rsplit(".", 1)[1])
        return time.time() - ts <= _SESSION_TTL
    except Exception:
        return False


def validate_api_key(authorization: str | None = Header(default=None)) -> str:
    """FastAPI dependency: validate Bearer token against stored API keys."""
    if not authorization or not authorization.startswith("Bearer "):
        raise HTTPException(
            status_code=401,
            detail="Missing or invalid Authorization header. Use: Authorization: Bearer <key>",
        )
    key = authorization.removeprefix("Bearer ").strip()
    settings = load_settings()
    api_keys: list[str] = settings.get("api_keys", [])
    if not api_keys:
        raise HTTPException(status_code=401, detail="No API keys configured on this server")
    # Constant-time comparison — iterate ALL keys without short-circuiting to
    # prevent timing attacks that could reveal which key matched or its position.
    key_bytes = key.encode()
    valid = False
    for stored_key in api_keys:
        if hmac.compare_digest(key_bytes, stored_key.encode()):
            valid = True
    if not valid:
        raise HTTPException(status_code=401, detail="Invalid API key")
    return key


def generate_api_key() -> str:
    """Generate a new API key in format ef-<48hex>."""
    return f"ef-{secrets.token_hex(24)}"


def add_api_key() -> str:
    """Generate a new key, persist it, and return it."""
    key = generate_api_key()
    settings = load_settings()
    keys: list[str] = settings.get("api_keys", [])
    keys.append(key)
    settings["api_keys"] = keys
    save_settings(settings)
    return key


def revoke_api_key(key: str) -> bool:
    """Remove a key from storage. Returns True if it existed."""
    settings = load_settings()
    keys: list[str] = settings.get("api_keys", [])
    key_bytes = key.encode()
    # Constant-time scan — iterate ALL keys without short-circuiting to avoid timing attacks.
    found = False
    for k in keys:
        if hmac.compare_digest(k.encode(), key_bytes):
            found = True
    if not found:
        return False
    settings["api_keys"] = [k for k in keys if not hmac.compare_digest(k.encode(), key_bytes)]
    save_settings(settings)
    return True
