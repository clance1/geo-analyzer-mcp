"""Cloudflare Access token validation (origin side).

When the MCP endpoint is published behind a Cloudflare Access application,
clients authenticate with the standard MCP OAuth dance against Cloudflare
(the edge serves ``/.well-known/oauth-protected-resource`` and runs the
authorization-code flow itself) and then present the resulting Access token
as ``Authorization: Bearer <jwt>``.

This module validates such a token the way Cloudflare documents for origins:
call ``https://<team-domain>/cdn-cgi/access/get-identity`` with the presented
token. Cloudflare verifies the signature, expiry and audience server-side and
returns the identity JSON — so geo-mcp needs no key management, no rotation
handling and no crypto dependencies. Results are cached by token hash for a
few minutes to keep the hot path off the network.

A valid identity maps to a geo-mcp account (auto-provisioned on first sight,
admin when the email is listed in ``GEO_MCP_ADMIN_EMAILS``): the account's
saved prompt payloads and run history — exactly like the native OAuth flow.
"""

from __future__ import annotations

import hashlib
import secrets
import threading
import time
from typing import Any

import httpx

IDENTITY_PATH = "/cdn-cgi/access/get-identity"


class CFAccess:
    """Origin-side validator for Cloudflare Access tokens."""

    def __init__(self, team_domain: str, *, timeout_s: float = 5.0, cache_ttl_s: float = 300.0,
                 max_cached: int = 512):
        self.team = team_domain.strip().lower().removesuffix("/")
        self.identity_url = f"https://{self.team}{IDENTITY_PATH}"
        self.timeout_s, self.cache_ttl_s, self.max_cached = timeout_s, cache_ttl_s, max_cached
        self._cache: dict[str, tuple[float, dict[str, Any] | None]] = {}
        self._lock = threading.Lock()

    def identity(self, token: str) -> dict[str, Any] | None:
        """The Access identity behind this token, or None when Cloudflare rejects it.

        Fail-closed: network errors count as a rejection.
        """
        key = hashlib.sha256(token.encode()).hexdigest()
        with self._lock:
            hit = self._cache.get(key)
            if hit and hit[0] > time.monotonic():
                return hit[1]
        ident = self._fetch(token)
        with self._lock:
            if len(self._cache) >= self.max_cached:  # cheap bound; tokens rotate slowly
                self._cache.clear()
            self._cache[key] = (time.monotonic() + self.cache_ttl_s, ident)
        return ident

    def _fetch(self, token: str) -> dict[str, Any] | None:
        try:
            r = httpx.get(self.identity_url, headers={"Authorization": f"Bearer {token}",
                                                      "Accept": "application/json"},
                          timeout=self.timeout_s, follow_redirects=False)
        except httpx.HTTPError:
            return None
        if r.status_code != 200:
            return None
        try:
            body = r.json()
        except ValueError:
            return None
        email = (body.get("email") or "").strip().lower()
        if "@" not in email:
            return None
        return {"email": email, "name": body.get("name") or "", "id": body.get("id") or email,
                "exp": body.get("exp")}


def account_for_identity(oauth_store, identity: dict[str, Any], admin_emails: set[str]) -> dict[str, Any] | None:
    """Map an Access identity to a geo-mcp account, auto-provisioning on first sight.

    The generated password is unguessable and never communicated — the account
    only ever signs in via Access tokens.
    """
    if oauth_store is None:
        return None
    email = identity["email"]
    user = oauth_store.get_user_by_email(email)
    if user is None:
        try:
            user = oauth_store.create_user(email, secrets.token_urlsafe(24), is_admin=email in admin_emails)
        except (ValueError, KeyError):
            return None
    return {"id": user["id"], "email": user["email"], "is_admin": bool(user["is_admin"]) or email in admin_emails}
