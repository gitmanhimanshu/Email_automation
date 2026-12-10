"""Who is calling. Resolves the request's access token to a Google identity.

The OAuth proxy hands us a live token per request; nothing is stored beyond a
short in-process cache, so a revoked token stops working within minutes.
"""
import asyncio
import time

from fastmcp.server.dependencies import get_access_token

from . import gmail, storage

# userinfo costs an HTTP round trip; a short cache keeps it off the hot path
# without letting a revoked token linger.
_IDENTITY_TTL = 300
_MAX_CACHE = 512
_cache = {}


def _prune_cache(now):
    expired = [k for k, v in _cache.items() if v["expires"] <= now]
    for k in expired:
        _cache.pop(k, None)
    while len(_cache) >= _MAX_CACHE:
        oldest_key = next(iter(_cache))
        _cache.pop(oldest_key, None)


def forget_user(sub):
    """Drop cached identities for an account (used after deletion)."""
    for k in [k for k, v in _cache.items() if v["identity"].get("sub") == sub]:
        _cache.pop(k, None)


async def current_user():
    """(access_token, identity) for the signed-in user, upserted into storage."""
    token = get_access_token()
    access_token = token.token
    now = time.monotonic()

    cached = _cache.get(access_token)
    if cached and cached["expires"] > now:
        return access_token, cached["identity"]

    claims = getattr(token, "claims", None) or {}
    if claims.get("sub") and claims.get("email"):
        identity = {
            "sub": claims["sub"],
            "email": claims["email"],
            "name": claims.get("name"),
        }
    else:
        try:
            identity = await gmail.fetch_identity(access_token)
        except Exception:
            await asyncio.sleep(0.3)
            identity = await gmail.fetch_identity(access_token)

    if not identity.get("sub"):
        raise ValueError("Could not identify the signed-in Google account.")

    await asyncio.to_thread(
        storage.upsert_user, identity["sub"], identity["email"], identity.get("name")
    )
    _prune_cache(now)
    _cache[access_token] = {
        "identity": identity,
        "expires": now + _IDENTITY_TTL,
    }
    return access_token, identity
