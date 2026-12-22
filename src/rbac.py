"""
rbac.py

Who is calling, and are they allowed to do this?

resolve_identity() accepts three kinds of proof:
  1. Authorization: Bearer <INTERNAL_ADMIN_SECRET> + X-User-Id
     Our own Next.js server speaking for the user who is logged in there.
  2. Authorization: Bearer <signed JWT>
     An API client with a short-lived token (see jwt_auth.py).
  3. X-Widget-Key
     An API key, used by the embeddable widget.

A user id in the query string or request body is never proof of anything:
the caller can type any id there.  Roles are always read from the database,
so deleting or demoting a user takes effect on the next request.

Role hierarchy (most to least privileged):
  owner  — full control over the organisation
  admin  — manage users, documents, settings
  member — chat + read documents
  viewer — read-only access
"""

import asyncio
import hmac
import os
from dataclasses import dataclass
from typing import Literal

from fastapi import HTTPException, Request

from db import get_user_by_id, verify_api_key
# Imported at module level so a missing JWT_SECRET is reported at startup.
from jwt_auth import decode_access_token


# Ordered from most to least privileged for reference.
ROLE_HIERARCHY = ["owner", "admin", "member", "viewer"]


@dataclass(frozen=True)
class Identity:
    """The verified caller of a request."""

    kind: Literal["user", "api_key"]
    id: str  # users.id or api_keys.id, depending on kind
    role: str
    tier: str = "FREE_USER"
    organization_id: str | None = None

    @property
    def owner_id(self) -> str:
        """The value stored in sessions.user_id for this caller."""
        return self.id if self.kind == "user" else f"widget:{self.id}"


def secrets_match(given: str, expected: str) -> bool:
    """Compare secrets in constant time.  An empty expected value never matches."""
    return bool(expected) and hmac.compare_digest(given.encode(), expected.encode())


def _identity_for_user(user_id: str) -> Identity | None:
    user = get_user_by_id(user_id)
    if not user:
        return None
    return Identity(
        kind="user",
        id=user["id"],
        role=user["role"],
        tier=user["tier"],
        organization_id=user["organization_id"],
    )


def _identity_for_key(raw_key: str) -> Identity | None:
    key = verify_api_key(raw_key)
    if key:
        return Identity(
            kind="api_key",
            id=key["id"],
            role=key["role"],
            organization_id=key["organization_id"],
        )
    # Deployments that still use the single key from the environment.
    if secrets_match(raw_key, os.getenv("WIDGET_API_KEY", "")):
        return Identity(kind="api_key", id="legacy", role="member")
    return None


async def resolve_identity(request: Request) -> Identity | None:
    """Return the verified caller, or None if the request proves nothing."""
    auth_header = request.headers.get("Authorization", "")
    if auth_header.startswith("Bearer "):
        token = auth_header[7:]
        if secrets_match(token, os.getenv("INTERNAL_ADMIN_SECRET", "")):
            user_id = request.headers.get("X-User-Id", "")
            return await asyncio.to_thread(_identity_for_user, user_id) if user_id else None
        payload = decode_access_token(token)
        if payload is not None:
            return await asyncio.to_thread(_identity_for_user, payload["sub"])

    raw_key = request.headers.get("X-Widget-Key", "")
    if raw_key:
        return await asyncio.to_thread(_identity_for_key, raw_key)

    return None


def require_role(allowed_roles: list[str]):
    """Factory that returns a FastAPI dependency enforcing RBAC.

    Usage:
        async def upload(identity: Identity = Depends(require_role(["owner", "admin"]))):

    Raises HTTP 403 for anonymous callers and for roles not in the list.
    """
    async def _check_role(request: Request) -> Identity:
        identity = await resolve_identity(request)
        if identity is None or identity.role not in allowed_roles:
            role = identity.role if identity else None
            raise HTTPException(
                status_code=403,
                detail=f"Forbidden: requires one of {allowed_roles}, got '{role}'.",
            )
        return identity

    return _check_role


async def require_user(request: Request) -> Identity:
    """Dependency for data that belongs to one person, such as chat history.

    API keys are refused: a widget key is visible in the page source, so
    everyone who visits the page has the same one.
    """
    identity = await resolve_identity(request)
    if identity is None or identity.kind != "user":
        raise HTTPException(status_code=403, detail="Forbidden: login required.")
    return identity
