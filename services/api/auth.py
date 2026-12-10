"""API-key authentication for the test users.

Users are configured in the API_KEYS environment variable as
"user_id:api_key,user_id:api_key". Clients send their key in the X-API-Key header.
There is no sign-up: the users exist only in configuration.
"""

import hmac

from fastapi import Depends, HTTPException, Request, status
from fastapi.security import APIKeyHeader

api_key_header = APIKeyHeader(name="X-API-Key", auto_error=False)


def parse_api_keys(raw: str) -> dict[str, str]:
    """Return {api_key: user_id}. Raises ValueError on a malformed or duplicate entry."""
    keys: dict[str, str] = {}
    for entry in filter(None, (part.strip() for part in raw.split(","))):
        user_id, sep, key = entry.partition(":")
        if not sep or not user_id.strip() or len(key.strip()) < 16:
            # Do not echo the entry: it contains a key.
            raise ValueError("API_KEYS entries must look like user_id:key (key at least 16 characters)")
        if key.strip() in keys:
            raise ValueError("API_KEYS contains the same key twice")
        keys[key.strip()] = user_id.strip()
    if not keys:
        raise ValueError("API_KEYS is empty")
    return keys


def current_user(request: Request, api_key: str | None = Depends(api_key_header)) -> str:
    """Return the user id for the X-API-Key header, or answer 401."""
    if api_key:
        # Compare every key in constant time so timing does not reveal a valid key.
        match = None
        for known_key, user_id in request.app.state.api_keys.items():
            if hmac.compare_digest(api_key.encode(), known_key.encode()):
                match = user_id
        if match:
            return match
    raise HTTPException(
        status_code=status.HTTP_401_UNAUTHORIZED,
        detail="missing or invalid X-API-Key header",
        headers={"WWW-Authenticate": "API-Key"},
    )
