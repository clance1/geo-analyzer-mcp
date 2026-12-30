"""Bearer-token ASGI middleware for the HTTP transport.

Accepts ``Authorization: Bearer ***`` or ``X-API-Key: ***`` headers. With an
:class:`~geo_mcp.oauth.OAuthStore` attached (OAuth mode, enabled by
``GEO_PUBLIC_BASE_URL``), the bearer value is first looked up as an OAuth
access token; a match signs the request in as that account. The static
``GEO_MCP_TOKEN`` remains valid and acts as an unscoped admin (CLI/cron/
legacy clients).

``/healthz`` and the OAuth endpoints are public. HTML report links may also
use ``?token=`` (static token only) so they open in a browser.
"""

from __future__ import annotations

import hmac
import json
from urllib.parse import parse_qs, unquote

PUBLIC_PATHS = {"/healthz"}
OAUTH_PUBLIC_PATHS = {"/.well-known/oauth-protected-resource", "/.well-known/oauth-authorization-server",
                      "/register", "/authorize", "/token", "/revoke"}


def _strip_token_param(scope) -> None:
    """Remove the ``token`` query parameter from the request scope.

    The bearer token is accepted in the query string so a report link opens
    in a plain browser. The access log, however, records the full request
    line -- query string included -- so a token in the URL would be written
    to the server log in clear text, and from there into whatever ships that
    log. Once the token has been read for authentication it is dropped from
    the scope, so it reaches neither the access log nor anything downstream
    that reads the query string.

    Other parameters are left byte-for-byte untouched.
    """
    raw = scope.get("query_string") or b""
    if b"token" not in raw:
        return
    kept = []
    for part in raw.split(b"&"):
        key = unquote(part.split(b"=", 1)[0].decode("latin-1"))
        if key == "token":
            continue
        kept.append(part)
    scope["query_string"] = b"&".join(kept)


class BearerAuth:
    def __init__(self, app, token: str | None, oauth=None, issuer: str | None = None,
                 cf=None, admin_emails: set[str] | None = None):
        self.app = app
        self.token = token
        self.oauth = oauth
        self.issuer = (issuer or "").rstrip("/")
        self.cf = cf
        self.admin_emails = admin_emails or set()
        self.public = set(PUBLIC_PATHS) | (OAUTH_PUBLIC_PATHS if oauth else set())

    def _authenticate(self, scope) -> tuple[bool, dict | None]:
        """Returns (ok, signed-in-account-or-None).

        A signed-in account (OAuth or Cloudflare Access) scopes every tool
        call to that user's payloads and runs; None means static-token/legacy
        access, which is unscoped (admin).
        """
        headers = {k.decode().lower(): v.decode() for k, v in scope.get("headers", [])}
        cand = headers.get("x-api-key", "")
        auth = headers.get("authorization", "")
        if auth.lower().startswith("bearer "):
            cand = auth[7:].strip()
        if not cand and scope.get("path", "").startswith("/reports/"):
            cand = (parse_qs(scope.get("query_string", b"").decode()).get("token") or [""])[0]
        if not cand:
            # Open mode only when no gate at all is configured.
            return (self.token is None and self.oauth is None), None
        if self.oauth is not None:
            user = self.oauth.user_for_access_token(cand)
            if user:
                return True, user
        if self.cf is not None:
            # A Cloudflare Access token (JWT): Cloudflare validates it and
            # returns the identity; the account is auto-provisioned on first
            # sight. Payloads/runs stay scoped exactly like native OAuth.
            from .cf_access import account_for_identity

            identity = self.cf.identity(cand)
            if identity is not None:
                account = account_for_identity(self.oauth, identity, self.admin_emails)
                if account is not None:
                    return True, account
        if self.token and hmac.compare_digest(cand.encode(), self.token.encode()):
            return True, None
        return False, None

    async def __call__(self, scope, receive, send):
        from .oauth import set_current_user

        if scope["type"] != "http" or scope.get("path") in self.public or scope.get("method") == "OPTIONS":
            return await self.app(scope, receive, send)
        ok, user = self._authenticate(scope)
        # The token has been read for authentication; drop it from the scope
        # so the access log (and anything downstream) never sees it.
        _strip_token_param(scope)
        if not ok:
            headers = [(b"content-type", b"application/json")]
            if self.oauth is not None:
                meta = f"{self.issuer}/.well-known/oauth-protected-resource".encode()
                headers.append((b"www-authenticate", b'Bearer realm="geo-mcp", resource_metadata="' + meta + b'"'))
                body = json.dumps({"error": "unauthorized", "resource_metadata": meta.decode()}).encode()
            else:
                headers.append((b"www-authenticate", b'Bearer realm="geo-mcp"'))
                body = json.dumps({"error": "unauthorized",
                                   "hint": "Send Authorization: Bearer <GEO_MCP_TOKEN>"}).encode()
            await send({"type": "http.response.start", "status": 401, "headers": headers})
            await send({"type": "http.response.body", "body": body})
            return
        if user:
            set_current_user(user)
        return await self.app(scope, receive, send)
