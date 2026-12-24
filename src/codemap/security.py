"""Optional deployment hardening, configured entirely through environment variables.

CODEMAP_PASSWORD     enable HTTP basic auth (user: CODEMAP_USER, default "codemap")
CODEMAP_ALLOW_LOCAL  "0" disables analyzing server-side local paths (default "1")
CODEMAP_LOCAL_ROOT   if set, local paths must resolve inside this directory
CODEMAP_RATE_LIMIT   requests/minute/client for expensive endpoints (default 30; 0 = off)
"""

from __future__ import annotations

import base64
import binascii
import os
import secrets
import time
from collections import defaultdict, deque
from pathlib import Path
from threading import Lock

from fastapi import HTTPException, Request
from fastapi.responses import JSONResponse, Response

HEALTH_PATHS = {"/api/health"}
LIMITED_PREFIXES = (
    "/api/analyze",
    "/api/jobs",
    "/api/chat",
    "/api/explain",
    "/api/github",
)
SECURITY_HEADERS = {
    "X-Content-Type-Options": "nosniff",
    "X-Frame-Options": "DENY",
    "Referrer-Policy": "no-referrer",
    "Content-Security-Policy": (
        "default-src 'self'; img-src 'self' data:; style-src 'self' 'unsafe-inline'; "
        "frame-ancestors 'none'; base-uri 'none'; form-action 'self'"
    ),
}

_hits: dict[str, deque[float]] = defaultdict(deque)
_hits_lock = Lock()


def _authorized(header: str | None) -> bool:
    password = os.environ.get("CODEMAP_PASSWORD")
    if not password:
        return True
    if not header or not header.lower().startswith("basic "):
        return False
    try:
        user, _, supplied = (
            base64.b64decode(header[6:].strip(), validate=True).decode().partition(":")
        )
    except (binascii.Error, UnicodeDecodeError):
        return False
    expected_user = os.environ.get("CODEMAP_USER", "codemap")
    # Evaluate both comparisons so timing does not reveal which one failed.
    user_ok = secrets.compare_digest(user.encode(), expected_user.encode())
    pass_ok = secrets.compare_digest(supplied.encode(), password.encode())
    return user_ok and pass_ok


def _rate_limited(client: str) -> bool:
    limit = int(os.environ.get("CODEMAP_RATE_LIMIT", "30") or 0)
    if limit <= 0:
        return False
    now = time.monotonic()
    with _hits_lock:
        window = _hits[client]
        while window and now - window[0] > 60:
            window.popleft()
        if len(window) >= limit:
            return True
        window.append(now)
        if len(_hits) > 10_000:  # bound memory under address churn
            for key in [k for k, v in _hits.items() if not v][:5_000]:
                del _hits[key]
    return False


async def guard(request: Request, call_next) -> Response:
    path = request.url.path
    if path not in HEALTH_PATHS and not _authorized(
        request.headers.get("authorization")
    ):
        response: Response = JSONResponse(
            {"detail": "Authentication required."},
            status_code=401,
            headers={"WWW-Authenticate": 'Basic realm="Codebase Cartographer"'},
        )
    elif (
        (request.method == "POST" or path.startswith("/api/github"))
        and path.startswith(LIMITED_PREFIXES)
        and _rate_limited(request.client.host if request.client else "unknown")
    ):
        response = JSONResponse(
            {"detail": "Too many requests. Try again in a minute."},
            status_code=429,
            headers={"Retry-After": "60"},
        )
    else:
        response = await call_next(request)
    for name, value in SECURITY_HEADERS.items():
        response.headers.setdefault(name, value)
    return response


def check_local_path(root: Path) -> None:
    """Raise 403 if server-side local analysis is disabled or outside the allowlist."""
    if os.environ.get("CODEMAP_ALLOW_LOCAL", "1") == "0":
        raise HTTPException(
            403, "Analyzing local paths is disabled on this server. Use a GitHub URL."
        )
    allowed = os.environ.get("CODEMAP_LOCAL_ROOT")
    if allowed:
        base = Path(allowed).expanduser().resolve()
        resolved = root.resolve()
        if resolved != base and base not in resolved.parents:
            raise HTTPException(403, "Path is outside the allowed repository root.")
