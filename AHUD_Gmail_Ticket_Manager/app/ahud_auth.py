from __future__ import annotations

import base64
from dataclasses import dataclass
import json
import time
from typing import Any

from fastapi import Depends, Header, HTTPException
import httpx

from .settings import settings

ADMIN_ROLES = {"admin", "l1_admin", "l2_admin"}
_TOKEN_CACHE: dict[str, tuple[float, "AhudUser"]] = {}
_CACHE_TTL_SECONDS = 45.0


@dataclass(frozen=True)
class AhudUser:
    username: str
    email: str
    role: str
    is_admin: bool
    assignee_ids: tuple[str, ...]


def _decode_jwt_payload(token: str) -> dict[str, Any]:
    """Decode the unverified JWT payload segment (signature is verified via TASK-MANAGER-HIS)."""
    parts = token.split(".")
    if len(parts) != 3:
        raise HTTPException(status_code=401, detail="Invalid AHUD token format.")
    payload_b64 = parts[1]
    padded = payload_b64 + "=" * (-len(payload_b64) % 4)
    try:
        raw = base64.urlsafe_b64decode(padded.encode("ascii"))
        data = json.loads(raw.decode("utf-8"))
        return data if isinstance(data, dict) else {}
    except Exception as exc:
        raise HTTPException(status_code=401, detail="Malformed AHUD token.") from exc


def verify_ahud_token(token: str) -> AhudUser:
    """Validate an AHUD Bearer token against TASK-MANAGER-HIS and resolve user identity + role."""
    now = time.time()
    cached = _TOKEN_CACHE.get(token)
    if cached and now < cached[0]:
        return cached[1]

    claims = _decode_jwt_payload(token)
    sub_email = str(claims.get("sub") or "").strip().lower()
    if not sub_email:
        raise HTTPException(status_code=401, detail="Invalid AHUD token subject.")

    base_url = settings.ahud_api_base_url.rstrip("/")
    try:
        resp = httpx.get(
            f"{base_url}/auth/users",
            headers={"Authorization": f"Bearer {token}"},
            timeout=5.0,
        )
    except httpx.HTTPError as exc:
        raise HTTPException(
            status_code=503,
            detail=f"AHUD authentication service unavailable: {exc}",
        ) from exc

    if resp.status_code in (401, 403):
        _TOKEN_CACHE.pop(token, None)
        raise HTTPException(
            status_code=401,
            detail="AHUD session expired or invalid. Please log in via TASK-MANAGER-HIS.",
        )
    if resp.status_code >= 400:
        raise HTTPException(
            status_code=502,
            detail=f"AHUD auth verification failed ({resp.status_code}).",
        )

    users = resp.json()
    matched = None
    if isinstance(users, list):
        for u in users:
            if isinstance(u, dict) and str(u.get("email") or "").strip().lower() == sub_email:
                matched = u
                break

    if not matched or matched.get("is_active") is False:
        raise HTTPException(status_code=401, detail="AHUD user account not active.")

    username = str(matched.get("username") or "").strip()
    email = str(matched.get("email") or sub_email).strip()
    role = str(matched.get("role") or claims.get("role") or "user").strip().lower()
    is_admin = role in ADMIN_ROLES

    id_candidates: list[str] = []
    for candidate in (username[:80], email[:80]):
        if candidate and candidate not in id_candidates:
            id_candidates.append(candidate)

    user = AhudUser(
        username=username or email,
        email=email,
        role=role,
        is_admin=is_admin,
        assignee_ids=tuple(id_candidates),
    )

    exp_ts = float(claims.get("exp") or (now + _CACHE_TTL_SECONDS))
    _TOKEN_CACHE[token] = (min(now + _CACHE_TTL_SECONDS, exp_ts), user)
    return user


def get_current_ahud_user(authorization: str = Header(default="")) -> AhudUser:
    """FastAPI dependency requiring a valid TASK-MANAGER-HIS Bearer token."""
    scheme, _, token = authorization.partition(" ")
    if scheme.lower() != "bearer" or not token.strip():
        raise HTTPException(
            status_code=401,
            detail="Please open Ticket Manager from TASK-MANAGER-HIS after logging in.",
        )
    return verify_ahud_token(token.strip())


def require_ahud_admin(current_user: AhudUser = Depends(get_current_ahud_user)) -> AhudUser:
    """Restrict admin-only actions to L1/L2 admins."""
    if not current_user.is_admin:
        raise HTTPException(
            status_code=403,
            detail="Admin privileges required for this action.",
        )
    return current_user
