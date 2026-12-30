"""OAuth 2.1 authorization server for the HTTP transport (MCP spec profile).

When ``GEO_PUBLIC_BASE_URL`` is set, the server becomes an OAuth resource
server plus authorization server:

  /.well-known/oauth-protected-resource    resource metadata (points clients here)
  /.well-known/oauth-authorization-server  AS metadata
  /register                                RFC 7591 dynamic client registration (public clients)
  /authorize                               authorization code + PKCE (S256), with a login form
  /token                                   authorization_code and refresh_token grants
  /revoke                                  RFC 7009 token revocation

Accounts are created with the CLI (``geo-mcp users add``). Each account owns
named *payloads* — prompt sets (a :class:`~geo_mcp.config.Project` preset)
saved server-side so clients do not resend them on every run — and its runs.
The static ``GEO_MCP_TOKEN`` remains valid (CLI/cron/legacy use) and acts as
an unscoped admin.

Security shape: opaque tokens stored SHA-256-hashed; authorization codes are
single-use and live 60s; PKCE S256 is mandatory; refresh tokens rotate on use
and reuse revokes the whole token family; login attempts are throttled
in-memory per email address.
"""

from __future__ import annotations

import base64
import contextvars
import hashlib
import hmac
import json
import secrets
import sqlite3
import threading
import uuid
from collections import deque
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
from urllib.parse import urlencode, urlparse

from starlette.requests import Request
from starlette.responses import HTMLResponse, JSONResponse, RedirectResponse, Response

from .config import Project, slugify

# The signed-in account for the current request (set by the auth middleware).
# None = unscoped: static token, stdio, CLI or cron — full admin access.
_current_user: contextvars.ContextVar[dict[str, Any] | None] = contextvars.ContextVar(
    "geo_mcp_current_user", default=None
)


def current_user() -> dict[str, Any] | None:
    """The authenticated account for this request, or None (unscoped/admin)."""
    return _current_user.get()


def set_current_user(user: dict[str, Any] | None) -> None:
    _current_user.set(user)


def now() -> str:
    return datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def _in(seconds: float) -> str:
    return (datetime.now(UTC) + timedelta(seconds=seconds)).strftime("%Y-%m-%dT%H:%M:%SZ")


def _expired(ts: str | None) -> bool:
    return not ts or ts <= now()


def sha256_hex(value: str) -> str:
    return hashlib.sha256(value.encode()).hexdigest()


def b64url(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).decode().rstrip("=")


# ── password hashing (stdlib scrypt) ───────────────────────────────────────────


def hash_password(password: str) -> str:
    salt = secrets.token_bytes(16)
    out = hashlib.scrypt(password.encode(), salt=salt, n=16384, r=8, p=1, dklen=32)
    return f"scrypt${salt.hex()}${out.hex()}"


def verify_password(password: str, stored: str) -> bool:
    try:
        algo, salt_hex, digest = stored.split("$")
        if algo != "scrypt":
            return False
        calc = hashlib.scrypt(password.encode(), salt=bytes.fromhex(salt_hex), n=16384, r=8, p=1, dklen=32)
        return hmac.compare_digest(calc.hex(), digest)
    except (ValueError, TypeError):
        return False


# ── login throttling (in-memory; single-process server) ────────────────────────

_LOGIN_FAILURES: dict[str, deque[str]] = {}
_LOGIN_LOCK = threading.Lock()
MAX_LOGIN_FAILURES = 10
LOGIN_WINDOW_S = 15 * 60


def _login_throttled(email: str) -> bool:
    with _LOGIN_LOCK:
        dq = _LOGIN_FAILURES.get(email)
        if not dq:
            return False
        cutoff = (datetime.now(UTC) - timedelta(seconds=LOGIN_WINDOW_S)).strftime("%Y-%m-%dT%H:%M:%SZ")
        fresh = deque(t for t in dq if t > cutoff)
        _LOGIN_FAILURES[email] = fresh
        return len(fresh) >= MAX_LOGIN_FAILURES


def _record_login_failure(email: str) -> None:
    with _LOGIN_LOCK:
        _LOGIN_FAILURES.setdefault(email, deque()).append(now())


def _clear_login_failures(email: str) -> None:
    with _LOGIN_LOCK:
        _LOGIN_FAILURES.pop(email, None)


SCHEMA = """
CREATE TABLE IF NOT EXISTS users (
  id TEXT PRIMARY KEY,
  email TEXT NOT NULL UNIQUE,
  password_hash TEXT NOT NULL,
  is_admin INTEGER NOT NULL DEFAULT 0,
  created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS oauth_clients (
  client_id TEXT PRIMARY KEY,
  client_name TEXT NOT NULL,
  redirect_uris TEXT NOT NULL,
  created_at TEXT NOT NULL,
  created_by TEXT
);
CREATE TABLE IF NOT EXISTS oauth_codes (
  code_hash TEXT PRIMARY KEY,
  client_id TEXT NOT NULL,
  user_id TEXT NOT NULL,
  redirect_uri TEXT NOT NULL,
  code_challenge TEXT NOT NULL,
  resource TEXT,
  expires_at TEXT NOT NULL,
  used INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS oauth_tokens (
  token_hash TEXT PRIMARY KEY,
  kind TEXT NOT NULL,
  user_id TEXT NOT NULL,
  client_id TEXT NOT NULL,
  resource TEXT,
  expires_at TEXT NOT NULL,
  revoked INTEGER NOT NULL DEFAULT 0,
  created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_tokens_user ON oauth_tokens(user_id, kind, revoked);
CREATE TABLE IF NOT EXISTS oauth_grants (
  user_id TEXT NOT NULL,
  client_id TEXT NOT NULL,
  created_at TEXT NOT NULL,
  PRIMARY KEY (user_id, client_id)
);
CREATE TABLE IF NOT EXISTS payloads (
  id TEXT PRIMARY KEY,
  user_id TEXT NOT NULL,
  name TEXT NOT NULL,
  project_json TEXT NOT NULL,
  created_at TEXT NOT NULL,
  updated_at TEXT NOT NULL,
  UNIQUE (user_id, name)
);
"""

LOCAL_LOOPBACKS = {"localhost", "127.0.0.1", "::1"}


def valid_redirect_uri(uri: str) -> bool:
    p = urlparse(uri)
    if p.scheme not in ("http", "https") or not p.netloc or p.fragment:
        return False
    if p.scheme == "http" and p.hostname not in LOCAL_LOOPBACKS:
        return False
    return True


class OAuthStore:
    """Accounts, OAuth clients/codes/tokens and per-account prompt payloads.

    A single SQLite file (``auth.db``) under the data dir. Codes and tokens
    are stored hashed, so a leaked database yields no usable credentials.
    """

    def __init__(self, data_dir: Path, *, access_ttl_s: int = 3600, refresh_ttl_s: int = 30 * 24 * 3600,
                 code_ttl_s: int = 60):
        self.root = Path(data_dir).expanduser()
        self.root.mkdir(parents=True, exist_ok=True)
        self.db_path = self.root / "auth.db"
        self.access_ttl_s, self.refresh_ttl_s, self.code_ttl_s = access_ttl_s, refresh_ttl_s, code_ttl_s
        self._lock = threading.Lock()
        self.secret = self._load_secret()
        with self._conn() as c:
            c.executescript(SCHEMA)

    def _load_secret(self) -> bytes:
        """Session-cookie signing key. Generated once, stored 0600 in the data dir."""
        p = self.root / "session_secret"
        if p.exists():
            return bytes.fromhex(p.read_text().strip())
        key = secrets.token_hex(32)
        p.write_text(key + "\n", encoding="utf-8")
        try:
            p.chmod(0o600)
        except OSError:  # e.g. a volume mounted without chmod support
            pass
        return bytes.fromhex(key)

    @contextmanager
    def _conn(self):
        c = sqlite3.connect(self.db_path, timeout=30)
        c.row_factory = sqlite3.Row
        try:
            with c:
                yield c
        finally:
            c.close()

    # ── users ────────────────────────────────────────────────────────────────

    def create_user(self, email: str, password: str, *, is_admin: bool = False) -> dict[str, Any]:
        email = email.strip().lower()
        if not email or "@" not in email:
            raise ValueError(f"Invalid email: {email!r}")
        if len(password) < 8:
            raise ValueError("Password must be at least 8 characters")
        user = {"id": uuid.uuid4().hex, "email": email, "is_admin": int(is_admin), "created_at": now()}
        with self._lock, self._conn() as c:
            c.execute("INSERT INTO users(id, email, password_hash, is_admin, created_at) VALUES (?,?,?,?,?)",
                      (user["id"], email, hash_password(password), int(is_admin), user["created_at"]))
        return user

    def set_password(self, email: str, password: str) -> None:
        if len(password) < 8:
            raise ValueError("Password must be at least 8 characters")
        with self._lock, self._conn() as c:
            cur = c.execute("UPDATE users SET password_hash=? WHERE email=?",
                            (hash_password(password), email.strip().lower()))
            if not cur.rowcount:
                raise KeyError(f"No user {email}")

    def get_user_by_email(self, email: str) -> dict[str, Any] | None:
        with self._conn() as c:
            r = c.execute("SELECT * FROM users WHERE email=?", (email.strip().lower(),)).fetchone()
            return dict(r) if r else None

    def get_user(self, user_id: str) -> dict[str, Any] | None:
        with self._conn() as c:
            r = c.execute("SELECT * FROM users WHERE id=?", (user_id,)).fetchone()
            return dict(r) if r else None

    def list_users(self) -> list[dict[str, Any]]:
        with self._conn() as c:
            return [dict(r) for r in c.execute("SELECT id, email, is_admin, created_at FROM users ORDER BY email")]

    def check_password(self, email: str, password: str) -> dict[str, Any] | None:
        """Throttled credential check. Returns the user row or None."""
        email = email.strip().lower()
        if _login_throttled(email):
            raise PermissionError("Too many failed sign-in attempts; try again later")
        u = self.get_user_by_email(email)
        if u and verify_password(password, u["password_hash"]):
            _clear_login_failures(email)
            return u
        _record_login_failure(email)
        return None

    # ── dynamic client registration (RFC 7591) ───────────────────────────────

    def create_client(self, client_name: str, redirect_uris: list[str],
                      created_by: str | None = None) -> dict[str, Any]:
        client_name = (client_name or "MCP client").strip()[:128] or "MCP client"
        if not redirect_uris or not isinstance(redirect_uris, list):
            raise ValueError("redirect_uris (non-empty list) is required")
        for uri in redirect_uris:
            if not isinstance(uri, str) or not valid_redirect_uri(uri):
                raise ValueError(f"Invalid redirect URI: {uri!r} (https, or http on loopback)")
        client_id = secrets.token_urlsafe(16)
        with self._lock, self._conn() as c:
            c.execute("INSERT INTO oauth_clients(client_id, client_name, redirect_uris, created_at, created_by) "
                      "VALUES (?,?,?,?,?)",
                      (client_id, client_name, _json(redirect_uris), now(), created_by))
        return {"client_id": client_id, "client_name": client_name, "redirect_uris": redirect_uris}

    def get_client(self, client_id: str) -> dict[str, Any] | None:
        with self._conn() as c:
            r = c.execute("SELECT * FROM oauth_clients WHERE client_id=?", (client_id,)).fetchone()
            if not r:
                return None
            d = dict(r)
            d["redirect_uris"] = _unjson(d["redirect_uris"], [])
            return d

    def list_clients(self) -> list[dict[str, Any]]:
        with self._conn() as c:
            return [dict(r) for r in c.execute(
                "SELECT client_id, client_name, redirect_uris, created_at, created_by FROM oauth_clients "
                "ORDER BY created_at")]

    # ── authorization codes ──────────────────────────────────────────────────

    def create_code(self, client_id: str, user_id: str, redirect_uri: str, code_challenge: str,
                    resource: str | None) -> str:
        code = secrets.token_urlsafe(32)
        with self._lock, self._conn() as c:
            c.execute("INSERT INTO oauth_codes(code_hash, client_id, user_id, redirect_uri, code_challenge, "
                      "resource, expires_at) VALUES (?,?,?,?,?,?,?)",
                      (sha256_hex(code), client_id, user_id, redirect_uri, code_challenge, resource,
                       _in(self.code_ttl_s)))
        return code

    def take_code(self, code: str) -> dict[str, Any] | None:
        """Atomically consume a code (single use)."""
        with self._lock, self._conn() as c:
            cur = c.execute("UPDATE oauth_codes SET used=1 WHERE code_hash=? AND used=0", (sha256_hex(code),))
            if not cur.rowcount:
                return None
            r = c.execute("SELECT * FROM oauth_codes WHERE code_hash=?", (sha256_hex(code),)).fetchone()
            return dict(r) if r else None

    # ── tokens ───────────────────────────────────────────────────────────────

    def issue_tokens(self, user_id: str, client_id: str, resource: str | None) -> dict[str, Any]:
        access, refresh = secrets.token_urlsafe(32), secrets.token_urlsafe(32)
        rows = [(sha256_hex(access), "access", user_id, client_id, resource, _in(self.access_ttl_s), now()),
                (sha256_hex(refresh), "refresh", user_id, client_id, resource, _in(self.refresh_ttl_s), now())]
        with self._lock, self._conn() as c:
            c.executemany("INSERT INTO oauth_tokens(token_hash, kind, user_id, client_id, resource, expires_at, "
                          "created_at) VALUES (?,?,?,?,?,?,?)", rows)
        return {"access_token": access, "token_type": "Bearer", "expires_in": self.access_ttl_s,
                "refresh_token": refresh, "resource": resource}

    def _token(self, token: str, kind: str) -> dict[str, Any] | None:
        with self._conn() as c:
            r = c.execute("SELECT * FROM oauth_tokens WHERE token_hash=? AND kind=?",
                          (sha256_hex(token), kind)).fetchone()
            return dict(r) if r else None

    def refresh(self, refresh_token: str) -> dict[str, Any]:
        """Rotate a refresh token. Reuse of a rotated token revokes the family."""
        rec = self._token(refresh_token, "refresh")
        if not rec or rec["revoked"] or _expired(rec["expires_at"]):
            if rec and rec["revoked"]:
                self.revoke_family(rec["user_id"], rec["client_id"])
            raise ValueError("invalid_grant")
        with self._lock, self._conn() as c:
            c.execute("UPDATE oauth_tokens SET revoked=1 WHERE token_hash=?", (sha256_hex(refresh_token),))
        return self.issue_tokens(rec["user_id"], rec["client_id"], rec["resource"])

    def user_for_access_token(self, token: str) -> dict[str, Any] | None:
        rec = self._token(token, "access")
        if not rec or rec["revoked"] or _expired(rec["expires_at"]):
            return None
        user = self.get_user(rec["user_id"])
        if not user:
            return None
        return {"id": user["id"], "email": user["email"], "is_admin": bool(user["is_admin"]),
                "client_id": rec["client_id"]}

    def revoke_token(self, token: str) -> None:
        with self._lock, self._conn() as c:
            c.execute("UPDATE oauth_tokens SET revoked=1 WHERE token_hash=?", (sha256_hex(token),))

    def revoke_family(self, user_id: str, client_id: str) -> None:
        with self._lock, self._conn() as c:
            c.execute("UPDATE oauth_tokens SET revoked=1 WHERE user_id=? AND client_id=?",
                      (user_id, client_id))

    # ── grants (remembered consent → auto-approve next time) ──────────────────

    def grant(self, user_id: str, client_id: str) -> None:
        with self._lock, self._conn() as c:
            c.execute("INSERT OR IGNORE INTO oauth_grants(user_id, client_id, created_at) VALUES (?,?,?)",
                      (user_id, client_id, now()))

    def has_grant(self, user_id: str, client_id: str) -> bool:
        with self._conn() as c:
            return bool(c.execute("SELECT 1 FROM oauth_grants WHERE user_id=? AND client_id=?",
                                  (user_id, client_id)).fetchone())

    # ── per-account prompt payloads ──────────────────────────────────────────

    def upsert_payload(self, user_id: str, name: str, project: Project) -> dict[str, Any]:
        name = slugify(name)[:64]
        if not name or name == "project":
            raise ValueError("A payload name is required")
        with self._lock, self._conn() as c:
            existing = c.execute("SELECT id, created_at FROM payloads WHERE user_id=? AND name=?",
                                 (user_id, name)).fetchone()
            pid = existing["id"] if existing else uuid.uuid4().hex
            c.execute("INSERT INTO payloads(id, user_id, name, project_json, created_at, updated_at) "
                      "VALUES (?,?,?,?,?,?) ON CONFLICT(user_id, name) DO UPDATE SET "
                      "project_json=excluded.project_json, updated_at=excluded.updated_at",
                      (pid, user_id, name, _json(project.model_dump(mode="json")),
                       existing["created_at"] if existing else now(), now()))
        return self.get_payload_meta(user_id, name) or {}

    def get_payload(self, user_id: str, name: str) -> Project | None:
        with self._conn() as c:
            r = c.execute("SELECT project_json FROM payloads WHERE user_id=? AND name=?",
                          (user_id, slugify(name)[:64])).fetchone()
            return Project.model_validate(_unjson(r["project_json"], {})) if r else None

    def get_payload_meta(self, user_id: str, name: str) -> dict[str, Any] | None:
        with self._conn() as c:
            r = c.execute("SELECT name, project_json, updated_at FROM payloads WHERE user_id=? AND name=?",
                          (user_id, slugify(name)[:64])).fetchone()
            if not r:
                return None
            p = _unjson(r["project_json"], {})
            return {"name": r["name"], "company": p.get("company"), "website": p.get("website"),
                    "queries": len(p.get("queries") or []), "updated_at": r["updated_at"]}

    def list_payloads(self, user_id: str) -> list[dict[str, Any]]:
        with self._conn() as c:
            rows = c.execute("SELECT name, project_json, updated_at FROM payloads WHERE user_id=? "
                             "ORDER BY name", (user_id,)).fetchall()
        out = []
        for r in rows:
            p = _unjson(r["project_json"], {})
            out.append({"name": r["name"], "company": p.get("company"), "website": p.get("website"),
                        "queries": len(p.get("queries") or []), "updated_at": r["updated_at"]})
        return out

    def delete_payload(self, user_id: str, name: str) -> bool:
        with self._lock, self._conn() as c:
            cur = c.execute("DELETE FROM payloads WHERE user_id=? AND name=?", (user_id, slugify(name)[:64]))
            return bool(cur.rowcount)

    # ── session cookies ──────────────────────────────────────────────────────

    SESSION_TTL_S = 12 * 3600
    COOKIE = "geo_mcp_session"

    def sign_session(self, user_id: str) -> str:
        exp = _in(self.SESSION_TTL_S)
        payload = f"{user_id}.{exp}"
        sig = hmac.new(self.secret, payload.encode(), hashlib.sha256).hexdigest()
        return f"{payload}.{sig}"

    def session_user(self, request: Request) -> dict[str, Any] | None:
        raw = request.cookies.get(self.COOKIE, "")
        user_id, exp, sig = (raw.split(".") + ["", "", ""])[:3]
        if not (user_id and exp and sig):
            return None
        if not hmac.compare_digest(hmac.new(self.secret, f"{user_id}.{exp}".encode(),
                                            hashlib.sha256).hexdigest(), sig):
            return None
        if _expired(exp):
            return None
        return self.get_user(user_id)

    def counts(self) -> dict[str, int]:
        with self._conn() as c:
            return {t: c.execute(f"SELECT COUNT(*) AS n FROM {t}").fetchone()["n"]
                    for t in ("users", "oauth_clients", "payloads")}


def _json(v: Any) -> str:
    return json.dumps(v)


def _unjson(v: str | None, default: Any) -> Any:
    try:
        return json.loads(v) if v else default
    except (TypeError, ValueError):
        return default


# ── HTML pages ─────────────────────────────────────────────────────────────────

PAGE_CSP = {"Content-Security-Policy": "default-src 'none'; style-src 'unsafe-inline'; form-action 'self'; "
                                       "base-uri 'none'; frame-ancestors 'none'", "Referrer-Policy": "no-referrer"}

_STYLE = ("body{font:15px/1.5 -apple-system,system-ui,sans-serif;max-width:420px;margin:48px auto;"
          "padding:0 16px;color:#1a1a1a}h1{font-size:20px}label{display:block;margin:14px 0 4px;"
          "font-weight:600}input{width:100%;padding:9px;box-sizing:border-box;border:1px solid #ccc;"
          "border-radius:6px}button{margin-top:18px;padding:10px 18px;border:0;border-radius:6px;"
          "background:#1a6feb;color:#fff;font-weight:600;cursor:pointer}.deny{background:#888;margin-left:8px}"
          ".err{color:#b00;margin-top:12px}small{color:#666}")


def _hidden(fields: dict[str, str]) -> str:
    import html as h

    return "".join(f'<input type="hidden" name="{h.escape(k)}" value="{h.escape(v)}">'
                   for k, v in fields.items() if v)


def login_page(fields: dict[str, str], client_name: str, error: str | None = None) -> HTMLResponse:
    import html as h

    body = f"""<!doctype html><html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1"><title>Sign in — GEO Analyzer</title>
<style>{_STYLE}</style></head><body><h1>GEO Analyzer</h1>
<p>Sign in to authorize <b>{h.escape(client_name)}</b> to run AI visibility analyses.</p>
<form method="post" action="/authorize">{_hidden(fields)}
<label>Email<input name="email" type="email" autocomplete="username" required autofocus></label>
<label>Password<input name="password" type="password" autocomplete="current-password" required></label>
<button type="submit">Sign in</button>
<p class="err">{h.escape(error) if error else ""}</p>
</form></body></html>"""
    return HTMLResponse(body, headers=PAGE_CSP)


def consent_page(fields: dict[str, str], client_name: str, email: str) -> HTMLResponse:
    import html as h

    body = f"""<!doctype html><html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1"><title>Authorize — GEO Analyzer</title>
<style>{_STYLE}</style></head><body><h1>GEO Analyzer</h1>
<p>Signed in as <b>{h.escape(email)}</b>.</p>
<p><b>{h.escape(client_name)}</b> wants to connect and run AI visibility analyses for your account's
saved prompt payloads.</p>
<form method="post" action="/authorize">{_hidden(fields)}
<input type="hidden" name="action" value="approve">
<button type="submit">Approve</button></form>
<form method="post" action="/authorize" style="display:inline">{_hidden(fields)}
<input type="hidden" name="action" value="deny">
<button type="submit" class="deny">Deny</button></form>
<small>You can revoke access at any time.</small></body></html>"""
    return HTMLResponse(body, headers=PAGE_CSP)


# ── route registration ─────────────────────────────────────────────────────────


class AuthorizeError(Exception):
    """A request /authorize must reject; message is safe to show."""


def _validate_authorize(store: OAuthStore, q: dict[str, str]) -> tuple[dict[str, Any], dict[str, str]]:
    """Shared GET/POST validation. Returns (client, safe_hidden_fields)."""
    client_id, redirect_uri = q.get("client_id", ""), q.get("redirect_uri", "")
    client = store.get_client(client_id) if client_id else None
    if not client:
        raise AuthorizeError("Unknown client_id")
    if redirect_uri not in client["redirect_uris"]:
        raise AuthorizeError("redirect_uri is not registered for this client")
    if q.get("response_type") != "code":
        raise AuthorizeError("Only response_type=code is supported")
    if not q.get("code_challenge"):
        raise AuthorizeError("PKCE is required: pass code_challenge (S256)")
    if (q.get("code_challenge_method") or "S256") != "S256":
        raise AuthorizeError("Only code_challenge_method=S256 is supported")
    fields = {k: q.get(k, "") for k in ("response_type", "client_id", "redirect_uri", "code_challenge",
                                        "code_challenge_method", "resource", "state", "scope")}
    return client, fields


def register_oauth_routes(mcp, store: OAuthStore, issuer: str) -> None:
    """Attach the OAuth endpoints to the MCP server's HTTP app.

    Paths are absolute (served next to ``/mcp``), so a reverse proxy can
    forward ``/.well-known/*`` and ``/authorize|/token|/register|/revoke``
    to this container unchanged.
    """
    issuer = issuer.rstrip("/")
    mcp_url = f"{issuer}/mcp"

    @mcp.custom_route("/.well-known/oauth-protected-resource", methods=["GET"])
    async def well_known_resource(_: Request) -> JSONResponse:
        return JSONResponse({"resource": mcp_url, "authorization_servers": [issuer]})

    @mcp.custom_route("/.well-known/oauth-authorization-server", methods=["GET"])
    async def well_known_as(_: Request) -> JSONResponse:
        return JSONResponse({
            "issuer": issuer,
            "authorization_endpoint": f"{issuer}/authorize",
            "token_endpoint": f"{issuer}/token",
            "registration_endpoint": f"{issuer}/register",
            "revocation_endpoint": f"{issuer}/revoke",
            "response_types_supported": ["code"],
            "grant_types_supported": ["authorization_code", "refresh_token"],
            "code_challenge_methods_supported": ["S256"],
            "token_endpoint_auth_methods_supported": ["none"],
            "scopes_supported": ["read", "write"],
            "service_documentation": "https://github.com/clance1/geo-analyzer-mcp",
        })

    @mcp.custom_route("/register", methods=["POST"])
    async def register(request: Request) -> JSONResponse:
        try:
            body = await request.json() if await request.body() else {}
        except ValueError:
            return JSONResponse({"error": "invalid_client_metadata", "error_description": "invalid JSON"}, 400)
        try:
            client = store.create_client(str(body.get("client_name") or ""), list(body.get("redirect_uris") or []))
        except (ValueError, TypeError) as e:
            return JSONResponse({"error": "invalid_client_metadata", "error_description": str(e)}, 400)
        return JSONResponse({**client, "token_endpoint_auth_method": "none"}, 201)

    @mcp.custom_route("/authorize", methods=["GET", "POST"])
    async def authorize(request: Request) -> Response:
        if request.method == "POST":
            form = dict(await request.form())
        else:
            form = dict(request.query_params)
        try:
            client, fields = _validate_authorize(store, form)
        except AuthorizeError as e:
            return JSONResponse({"error": "invalid_request", "error_description": str(e)}, 400)

        def redirect(err: str, desc: str = "") -> Response:
            sep = "&" if "?" in fields["redirect_uri"] else "?"
            url = (f"{fields['redirect_uri']}{sep}error={err}"
                   + (f"&error_description={desc}" if desc else "")
                   + (f"&state={fields['state']}" if fields["state"] else ""))
            return RedirectResponse(url, status_code=303)

        # 1) login (email+password posted) — happens before any session exists
        if "email" in form and "password" in form:
            try:
                user = store.check_password(form.get("email", ""), form.get("password", ""))
            except PermissionError:
                return login_page(fields, client["client_name"], "Too many failed attempts — wait 15 minutes.")
            if not user:
                return login_page(fields, client["client_name"], "Wrong email or password.")
            # The OAuth params live in the form body; rebuild the query for the
            # follow-up GET so the browser lands back on a clean /authorize.
            qs = urlencode({k: v for k, v in fields.items() if v})
            resp = RedirectResponse(f"/authorize?{qs}", status_code=303)
            resp.set_cookie(store.COOKIE, store.sign_session(user["id"]), max_age=store.SESSION_TTL_S,
                            httponly=True, samesite="lax", secure=issuer.startswith("https://"), path="/")
            return resp

        # 2) consent decision (session required)
        user = store.session_user(request)
        if form.get("action") == "deny":
            return redirect("access_denied")
        if form.get("action") == "approve":
            if not user:
                return login_page(fields, client["client_name"], None)
        elif not user:
            return login_page(fields, client["client_name"], None)
        elif not store.has_grant(user["id"], client["client_id"]):
            return consent_page(fields, client["client_name"], user["email"])

        # 3) issue the code
        assert user is not None
        store.grant(user["id"], client["client_id"])
        code = store.create_code(client["client_id"], user["id"], fields["redirect_uri"],
                                 fields["code_challenge"], fields["resource"] or None)
        sep = "&" if "?" in fields["redirect_uri"] else "?"
        url = (f"{fields['redirect_uri']}{sep}code={code}"
               + (f"&state={fields['state']}" if fields["state"] else ""))
        return RedirectResponse(url, status_code=303)

    @mcp.custom_route("/token", methods=["POST"])
    async def token(request: Request) -> JSONResponse:
        form = dict(await request.form())
        grant = form.get("grant_type", "")
        if grant == "authorization_code":
            rec = store.take_code(form.get("code", ""))
            if not rec:
                return _token_error("invalid_grant", "unknown, expired or already-used code")
            if form.get("client_id", "") != rec["client_id"] or form.get("redirect_uri", "") != rec["redirect_uri"]:
                return _token_error("invalid_grant", "client_id/redirect_uri mismatch")
            if _expired(rec["expires_at"]):
                return _token_error("invalid_grant", "code expired")
            verifier = form.get("code_verifier", "")
            if not verifier or not hmac.compare_digest(b64url(hashlib.sha256(verifier.encode()).digest()),
                                                       rec["code_challenge"]):
                return _token_error("invalid_grant", "PKCE verification failed")
            resource = form.get("resource") or rec["resource"]
            if form.get("resource") and rec["resource"] and form["resource"] != rec["resource"]:
                return _token_error("invalid_grant", "resource mismatch")
            out = store.issue_tokens(rec["user_id"], rec["client_id"], resource)
            return JSONResponse({**out, "scope": form.get("scope", "")} if form.get("scope") else out)
        if grant == "refresh_token":
            try:
                return JSONResponse(store.refresh(form.get("refresh_token", "")))
            except ValueError:
                return _token_error("invalid_grant", "unknown, expired or reused refresh token")
        return _token_error("unsupported_grant_type", "use authorization_code or refresh_token")

    @mcp.custom_route("/revoke", methods=["POST"])
    async def revoke(request: Request) -> Response:
        form = dict(await request.form())
        if form.get("token"):
            store.revoke_token(form["token"])
        return Response(status_code=200)


def _token_error(err: str, desc: str) -> JSONResponse:
    return JSONResponse({"error": err, "error_description": desc},
                        status_code=400, headers={"Cache-Control": "no-store"})
