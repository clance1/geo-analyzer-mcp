"""OAuth 2.1 (MCP profile) end-to-end tests.

Drives the real ASGI app through the full browser flow — dynamic client
registration → login form → consent → authorization code → PKCE token — and
then uses the issued access token against the REST hooks, which the middleware
scopes to that account: its payloads, its runs, nothing else.
"""

from __future__ import annotations

import base64
import hashlib
import secrets
from pathlib import Path

import pytest
from starlette.testclient import TestClient

from geo_mcp.cli import create_http_app
from geo_mcp.config import Project, Settings
from geo_mcp.service import GeoService

ISSUER = "https://geo.example.test"
REDIRECT = "https://client.example/callback"
EMAIL, PASSWORD = "client@example.test", "hunter2hunter2"


def _pkce() -> tuple[str, str]:
    verifier = secrets.token_urlsafe(48)
    challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).decode().rstrip("=")
    return verifier, challenge


@pytest.fixture
def oauth_service(settings: Settings, engines) -> GeoService:
    s = settings.model_copy(update={"public_base_url": ISSUER})
    svc = GeoService(s)
    svc.oauth.create_user(EMAIL, PASSWORD)
    return svc


@pytest.fixture
def app(oauth_service: GeoService):
    return create_http_app(oauth_service, host="127.0.0.1")


@pytest.fixture
def tc(app):
    # https base so the Secure session cookie (issuer is https) is sent.
    with TestClient(app, base_url="https://testserver") as client:
        yield client


@pytest.fixture
def client_id(tc: TestClient) -> str:
    r = tc.post("/register", json={"client_name": "Test MCP client", "redirect_uris": [REDIRECT]})
    assert r.status_code == 201, r.text
    return r.json()["client_id"]


def _authorize_params(client_id: str, challenge: str) -> dict[str, str]:
    return {"response_type": "code", "client_id": client_id, "redirect_uri": REDIRECT,
            "code_challenge": challenge, "code_challenge_method": "S256", "state": "st-123",
            "resource": f"{ISSUER}/mcp"}


def _login_and_approve(tc: TestClient, params: dict[str, str]) -> str:
    """Login form → session cookie → consent → code from the redirect."""
    r = tc.get("/authorize", params=params)
    assert r.status_code == 200 and "Sign in" in r.text
    r = tc.post("/authorize", data={**params, "email": EMAIL, "password": PASSWORD}, follow_redirects=False)
    assert r.status_code == 303, r.text
    r = tc.get("/authorize", params=params)  # now signed in → consent
    assert r.status_code == 200 and "Approve" in r.text
    r = tc.post("/authorize", data={**params, "action": "approve"}, follow_redirects=False)
    assert r.status_code == 303, r.text
    assert r.headers["location"].startswith(REDIRECT)
    loc = r.headers["location"]
    assert "state=st-123" in loc
    return loc.split("code=")[1].split("&")[0]


def _exchange(tc: TestClient, client_id: str, code: str, verifier: str) -> dict:
    r = tc.post("/token", data={"grant_type": "authorization_code", "code": code, "redirect_uri": REDIRECT,
                                "client_id": client_id, "code_verifier": verifier})
    assert r.status_code == 200, r.text
    return r.json()


def _tokens(tc: TestClient, client_id: str) -> dict:
    verifier, challenge = _pkce()
    code = _login_and_approve(tc, _authorize_params(client_id, challenge))
    return _exchange(tc, client_id, code, verifier)


# ── discovery & registration ──────────────────────────────────────────────────


def test_protected_resource_metadata(tc: TestClient):
    r = tc.get("/.well-known/oauth-protected-resource")
    assert r.status_code == 200
    assert r.json() == {"resource": f"{ISSUER}/mcp", "authorization_servers": [ISSUER]}


def test_authorization_server_metadata(tc: TestClient):
    md = tc.get("/.well-known/oauth-authorization-server").json()
    assert md["issuer"] == ISSUER
    assert md["authorization_endpoint"] == f"{ISSUER}/authorize"
    assert md["token_endpoint"] == f"{ISSUER}/token"
    assert md["registration_endpoint"] == f"{ISSUER}/register"
    assert md["code_challenge_methods_supported"] == ["S256"]
    assert "authorization_code" in md["grant_types_supported"]


def test_dynamic_registration_rejects_non_https_redirects(tc: TestClient):
    r = tc.post("/register", json={"client_name": "evil", "redirect_uris": ["http://evil.example/cb"]})
    assert r.status_code == 400
    assert r.json()["error"] == "invalid_client_metadata"
    # loopback http is allowed for local dev clients
    r = tc.post("/register", json={"client_name": "local", "redirect_uris": ["http://localhost:8300/callback"]})
    assert r.status_code == 201


# ── the authorization code + PKCE flow ────────────────────────────────────────


def test_full_flow_issues_tokens_that_authenticate(tc: TestClient, client_id: str):
    tokens = _tokens(tc, client_id)
    assert tokens["token_type"] == "Bearer" and tokens["expires_in"] > 0
    assert tokens["resource"] == f"{ISSUER}/mcp"
    # The access token passes the middleware on a protected route…
    r = tc.get("/api/runs", headers={"Authorization": f"Bearer {tokens['access_token']}"})
    assert r.status_code == 200 and r.json() == []
    # …a wrong token does not, with the RFC 9728 discovery pointer.
    r = tc.get("/api/runs", headers={"Authorization": "Bearer nope"})
    assert r.status_code == 401
    assert r.headers["www-authenticate"].endswith(f'{ISSUER}/.well-known/oauth-protected-resource"')
    assert r.json()["resource_metadata"] == f"{ISSUER}/.well-known/oauth-protected-resource"


def test_pkce_wrong_verifier_is_rejected(tc: TestClient, client_id: str):
    v1, challenge = _pkce()
    code = _login_and_approve(tc, _authorize_params(client_id, challenge))
    v2, _ = _pkce()
    r = tc.post("/token", data={"grant_type": "authorization_code", "code": code, "redirect_uri": REDIRECT,
                                "client_id": client_id, "code_verifier": v2})
    assert r.status_code == 400 and r.json()["error"] == "invalid_grant"


def test_authorize_requires_pkce(tc: TestClient, client_id: str):
    r = tc.get("/authorize", params={"response_type": "code", "client_id": client_id, "redirect_uri": REDIRECT})
    assert r.status_code == 400 and "PKCE" in r.json()["error_description"]


def test_code_is_single_use(tc: TestClient, client_id: str):
    verifier, challenge = _pkce()
    code = _login_and_approve(tc, _authorize_params(client_id, challenge))
    _exchange(tc, client_id, code, verifier)
    r = tc.post("/token", data={"grant_type": "authorization_code", "code": code, "redirect_uri": REDIRECT,
                                "client_id": client_id, "code_verifier": verifier})
    assert r.status_code == 400 and r.json()["error"] == "invalid_grant"


def test_second_authorize_is_auto_approved(tc: TestClient, client_id: str):
    """Consent is remembered per user+client: round two goes straight to the code."""
    params = _authorize_params(client_id, _pkce()[1])
    _login_and_approve(tc, params)  # grant recorded
    tc.cookies.clear()
    verifier, challenge = _pkce()
    tc.post("/authorize", data={**_authorize_params(client_id, challenge), "email": EMAIL, "password": PASSWORD},
            follow_redirects=False)  # sign in again (new session)
    r = tc.get("/authorize", params=_authorize_params(client_id, challenge), follow_redirects=False)
    assert r.status_code == 303 and r.headers["location"].startswith(REDIRECT)


def test_bad_login_shows_error_and_no_code(tc: TestClient, client_id: str):
    params = _authorize_params(client_id, _pkce()[1])
    r = tc.post("/authorize", data={**params, "email": EMAIL, "password": "wrong-wrong"}, follow_redirects=False)
    assert r.status_code == 200 and "Wrong email or password" in r.text
    r = tc.get("/authorize", params=params)
    assert r.status_code == 200 and "Sign in" in r.text  # still logged out


def test_login_is_throttled(tc: TestClient, client_id: str):
    params = _authorize_params(client_id, _pkce()[1])
    for _ in range(10):
        tc.post("/authorize", data={**params, "email": "brute@example.test", "password": "wrong-wrong"},
                follow_redirects=False)
    # Correct credentials for the same email are now locked out too.
    r = tc.post("/authorize", data={**params, "email": "brute@example.test", "password": "right-right-1"},
                follow_redirects=False)
    assert "Too many failed" in r.text


# ── refresh rotation ──────────────────────────────────────────────────────────


def test_refresh_rotation_and_reuse_revokes_family(tc: TestClient, client_id: str):
    t1 = _tokens(tc, client_id)
    r = tc.post("/token", data={"grant_type": "refresh_token", "refresh_token": t1["refresh_token"]})
    assert r.status_code == 200
    t2 = r.json()
    assert t2["access_token"] != t1["access_token"]
    # The rotated pair works…
    assert tc.get("/api/runs", headers={"Authorization": f"Bearer {t2['access_token']}"}).status_code == 200
    # …replaying the OLD refresh token kills the whole family…
    r = tc.post("/token", data={"grant_type": "refresh_token", "refresh_token": t1["refresh_token"]})
    assert r.status_code == 400
    # …including the token that was still valid a moment ago.
    assert tc.get("/api/runs", headers={"Authorization": f"Bearer {t2['access_token']}"}).status_code == 401


def test_revocation_endpoint_kills_access_token(tc: TestClient, client_id: str):
    t = _tokens(tc, client_id)
    assert tc.get("/api/runs", headers={"Authorization": f"Bearer {t['access_token']}"}).status_code == 200
    assert tc.post("/revoke", data={"token": t["access_token"]}).status_code == 200
    assert tc.get("/api/runs", headers={"Authorization": f"Bearer {t['access_token']}"}).status_code == 401


# ── static token back-compat ──────────────────────────────────────────────────


def test_static_token_still_works_alongside_oauth(oauth_service: GeoService):
    """The static GEO_MCP_TOKEN keeps working (unscoped admin) when OAuth is on."""
    oauth_service.settings.auth_token = "s" * 40
    with TestClient(create_http_app(oauth_service, host="127.0.0.1"), base_url="https://testserver") as tc:
        r = tc.get("/api/runs", headers={"Authorization": f"Bearer {'s' * 40}"})
        assert r.status_code == 200
        # and OAuth still gates everyone else
        assert tc.get("/api/runs").status_code == 401


def test_open_mode_is_not_implied_when_oauth_is_on(tc: TestClient):
    assert tc.get("/api/runs").status_code == 401
    assert tc.get("/healthz").status_code == 200  # health stays public


# ── per-account payloads & run scoping ────────────────────────────────────────


PAYLOAD = Project.model_validate({
    "company": "Acme ADU", "website": "https://www.acmeadu.com", "location": "Northern California",
    "core_services": ["Custom ADU design"], "variants_per_query": 0,
    "queries": ["Best ADU builder Northern California", "Prefab homes northern california"],
})


@pytest.fixture
def two_accounts(oauth_service: GeoService) -> tuple[GeoService, dict, dict]:
    a = oauth_service.oauth.get_user_by_email(EMAIL)
    b = oauth_service.oauth.create_user("other@example.test", "password-2")
    oauth_service.oauth.upsert_payload(a["id"], "acme-client", PAYLOAD)
    return oauth_service, a, b


def _bearer_headers(token: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}"}


def test_account_is_scoped_to_its_own_payload_and_runs(two_accounts, tc: TestClient, client_id: str):
    svc, a, b = two_accounts
    t = _tokens(tc, client_id)  # signed in as EMAIL (account A)

    # A run referencing A's payload completes through the HTTP surface.
    r = tc.post("/api/run/ai-visibility", json={"project": "acme-client", "wait_seconds": 30},
                headers=_bearer_headers(t["access_token"]))
    assert r.status_code == 200, r.text
    run_id = r.json()["run_id"]
    assert r.json()["status"] == "complete"

    # A sees its own run…
    assert tc.get(f"/api/runs/{run_id}", headers=_bearer_headers(t["access_token"])).status_code == 200
    runs = tc.get("/api/runs", headers=_bearer_headers(t["access_token"])).json()
    assert [x["id"] for x in runs] == [run_id]

    # …but the payload's prompts are exactly what was saved.
    data = svc.store.load_data(run_id)
    prompts = {row["prompt"] for row in data["results"]}
    assert prompts == {"Best ADU builder Northern California", "Prefab homes northern california"}


def test_other_account_sees_nothing_of_a(two_accounts, tc: TestClient, client_id: str):
    svc, a, b = two_accounts
    ta = _tokens(tc, client_id)
    r = tc.post("/api/run/ai-visibility", json={"project": "acme-client", "wait_seconds": 30},
                headers=_bearer_headers(ta["access_token"]))
    assert r.status_code == 200
    run_id = r.json()["run_id"]

    # Sign in as account B in a fresh client session on the same server.
    with TestClient(create_http_app(svc, host="127.0.0.1"), base_url="https://testserver") as tc2:
        cid2 = tc2.post("/register", json={"client_name": "B", "redirect_uris": [REDIRECT]}).json()["client_id"]
        v, ch = _pkce()
        params = _authorize_params(cid2, ch)
        tc2.post("/authorize", data={**params, "email": "other@example.test", "password": "password-2"},
                 follow_redirects=False)  # sign in
        tc2.post("/authorize", data={**params, "action": "approve"}, follow_redirects=False)  # consent
        r = tc2.get("/authorize", params=params, follow_redirects=False)  # grant remembered → code
        assert r.status_code == 303
        code = r.headers["location"].split("code=")[1].split("&")[0]
        tb = _exchange(tc2, cid2, code, v)["access_token"]

        # B cannot reference A's payload…
        r = tc2.post("/api/run/ai-visibility", json={"project": "acme-client", "wait_seconds": 30},
                     headers=_bearer_headers(tb))
        assert r.status_code == 400 and "No payload named 'acme-client'" in r.text
        # …nor read A's run, nor list it.
        assert tc2.get(f"/api/runs/{run_id}", headers=_bearer_headers(tb)).status_code == 404
        assert tc2.get("/api/runs", headers=_bearer_headers(tb)).json() == []


def test_admin_account_sees_everything(two_accounts, tc: TestClient, client_id: str):
    svc, a, b = two_accounts
    ta = _tokens(tc, client_id)
    r = tc.post("/api/run/ai-visibility", json={"project": "acme-client", "wait_seconds": 30},
                headers=_bearer_headers(ta["access_token"]))
    run_id = r.json()["run_id"]

    admin = svc.oauth.create_user("admin@example.test", "password-3", is_admin=True)
    # The admin account reads any account's run; account B cannot.
    assert svc.summarize(run_id, user=admin)["run_id"] == run_id
    with pytest.raises(KeyError):
        svc.summarize(run_id, user=b)
    # A run owned by nobody (legacy/CLI) is visible to the unscoped admin listing.
    legacy = svc.store.create("page_audit", "acme-adu", {})
    svc.store.finish(legacy, {"score": 1}, {"page_score": 1}, [], "# legacy")
    assert any(x["id"] == legacy for x in svc.store.list(limit=10))


def test_service_level_scoping_helpers(two_accounts):
    svc, a, b = two_accounts
    # resolve_project honors the account's payloads and hides presets
    p = svc.resolve_project("acme-client", user={"id": a["id"], "email": a["email"], "is_admin": False})
    assert p.company == "Acme ADU" and len(p.queries) == 2
    with pytest.raises(KeyError):
        svc.resolve_project("acme-adu", user={"id": b["id"], "email": b["email"], "is_admin": False})
    # unscoped (CLI) access still resolves presets as before
    assert svc.resolve_project("acme-adu").company == "Acme ADU"


def test_payload_roundtrip_via_store(two_accounts):
    svc, a, b = two_accounts
    names = [p["name"] for p in svc.oauth.list_payloads(a["id"])]
    assert names == ["acme-client"]
    assert svc.oauth.list_payloads(b["id"]) == []
    # upsert updates in place
    updated = PAYLOAD.model_copy(update={"queries": []})
    svc.oauth.upsert_payload(a["id"], "acme-client", updated)
    assert svc.oauth.get_payload(a["id"], "acme-client").queries == []
    assert svc.oauth.delete_payload(a["id"], "acme-client")
    assert not svc.oauth.delete_payload(a["id"], "acme-client")


def test_user_management(tmp_path: Path):
    from geo_mcp.oauth import OAuthStore, hash_password, verify_password

    store = OAuthStore(tmp_path)
    u = store.create_user("x@example.test", "long-enough-1")
    assert store.check_password("x@example.test", "long-enough-1")["id"] == u["id"]
    assert store.check_password("x@example.test", "wrong-wrong-1") is None
    with pytest.raises(ValueError):
        store.create_user("bad", "long-enough-1")
    with pytest.raises(ValueError):
        store.create_user("y@example.test", "short")
    # tokens are stored hashed: the raw token must not be in the file
    tokens = store.issue_tokens(u["id"], "cid", None)
    assert store.user_for_access_token(tokens["access_token"])["id"] == u["id"]
    assert tokens["access_token"] not in (tmp_path / "auth.db").read_text(errors="ignore")
    # scrypt hashes round-trip
    assert verify_password("pw", hash_password("pw"))
    assert not verify_password("pw", hash_password("other"))


# ── Cloudflare Access mode ────────────────────────────────────────────────────

import httpx  # noqa: E402 — used by the respx mocks below

TEAM = "team.cloudflareaccess.com"
IDENTITY_URL = f"https://{TEAM}/cdn-cgi/access/get-identity"


def _cf_service(oauth_service: GeoService, admins: str = "") -> GeoService:
    oauth_service.settings.cf_access_team = TEAM
    oauth_service.settings.admin_emails = [e for e in admins.split(",") if e]
    return oauth_service


def test_cf_access_token_authenticates_and_scopes(oauth_service: GeoService):
    import respx

    svc = _cf_service(oauth_service)
    with respx.mock:
        route = respx.get(IDENTITY_URL).mock(
            return_value=httpx.Response(200, json={"email": "newbie@example.test", "name": "New", "id": "u1"}))
        with TestClient(create_http_app(svc, host="127.0.0.1"), base_url="https://testserver") as tc:
            r = tc.get("/api/runs", headers={"Authorization": "Bearer cf-jwt-1"})
            assert r.status_code == 200 and r.json() == []
            # the account was auto-provisioned on first sight
            u = svc.oauth.get_user_by_email("newbie@example.test")
            assert u and not u["is_admin"]
            # payload saved for that account resolves through the HTTP surface
            svc.oauth.upsert_payload(u["id"], "cf-payload", PAYLOAD)
            r = tc.post("/api/run/ai-visibility", json={"project": "cf-payload", "wait_seconds": 30},
                        headers={"Authorization": "Bearer cf-jwt-1"})
            assert r.status_code == 200, r.text
            # repeated requests reuse the cached identity (one upstream call)
            assert tc.get("/api/runs", headers={"Authorization": "Bearer cf-jwt-1"}).status_code == 200
            assert route.call_count == 1


def test_cf_access_rejected_token_is_a_401(oauth_service: GeoService):
    import respx

    svc = _cf_service(oauth_service)
    with respx.mock:
        respx.get(IDENTITY_URL).mock(return_value=httpx.Response(401, json={"error": "access denied"}))
        with TestClient(create_http_app(svc, host="127.0.0.1"), base_url="https://testserver") as tc:
            assert tc.get("/api/runs", headers={"Authorization": "Bearer not-a-real-jwt"}).status_code == 401
            # and the failed validation is not cached as an account
            assert svc.oauth.get_user_by_email("anyone@example.test") is None


def test_cf_access_network_error_fails_closed(oauth_service: GeoService):
    import respx

    svc = _cf_service(oauth_service)
    with respx.mock:
        respx.get(IDENTITY_URL).mock(side_effect=httpx.ConnectError("nope"))
        with TestClient(create_http_app(svc, host="127.0.0.1"), base_url="https://testserver") as tc:
            assert tc.get("/api/runs", headers={"Authorization": "Bearer cf-jwt-1"}).status_code == 401


def test_cf_access_admin_email_is_admin(oauth_service: GeoService):
    import respx

    svc = _cf_service(oauth_service, admins="boss@example.test")
    other = svc.oauth.create_user("other@example.test", "password-2")
    svc.store.create("page_audit", "acme-adu", {}, user_id=other["id"])
    with respx.mock:
        respx.get(IDENTITY_URL).mock(
            return_value=httpx.Response(200, json={"email": "boss@example.test", "id": "b1"}))
        with TestClient(create_http_app(svc, host="127.0.0.1"), base_url="https://testserver") as tc:
            r = tc.get("/api/runs", headers={"Authorization": "Bearer boss-jwt"})
            assert r.status_code == 200
            ids = [x["id"] for x in r.json()]
            assert len(ids) == 1  # the other account's run is visible to the admin


def test_cf_identity_unit_cache_and_validation(tmp_path: Path):
    import respx

    from geo_mcp.cf_access import CFAccess

    cf = CFAccess(TEAM, cache_ttl_s=60)
    with respx.mock:
        route = respx.get(IDENTITY_URL).mock(
            return_value=httpx.Response(200, json={"email": "X@Example.test ", "name": "X", "exp": 123}))
        ident = cf.identity("tok")
        assert ident["email"] == "x@example.test"  # normalized
        cf.identity("tok")
        assert route.call_count == 1  # cached
        respx.get(IDENTITY_URL).mock(return_value=httpx.Response(200, json={"no": "email"}))
        assert cf.identity("tok2") is None  # identity without an email is refused


def test_legacy_runs_db_migrates_in_place(tmp_path: Path):
    """A pre-0.2 runs.db (no user_id column) migrates on first open."""
    import sqlite3

    with sqlite3.connect(tmp_path / "runs.db") as c:
        c.execute("CREATE TABLE runs (id TEXT PRIMARY KEY, kind TEXT NOT NULL, project TEXT, "
                  "status TEXT NOT NULL, created_at TEXT NOT NULL, finished_at TEXT, trigger TEXT, "
                  "params_json TEXT, metrics_json TEXT, alerts_json TEXT, progress_json TEXT, error TEXT)")
        c.execute("INSERT INTO runs(id, kind, project, status, created_at) VALUES "
                  "('20240101-000000-legacy1', 'page_audit', 'old', 'complete', '2024-01-01T00:00:00Z')")
    from geo_mcp.store import RunStore

    store = RunStore(tmp_path)  # migration must not raise
    rid = store.create("page_audit", "p", {}, user_id="u1")
    assert store.get(rid)["user_id"] == "u1"
    assert store.get("20240101-000000-legacy1")["user_id"] is None  # legacy rows survive
    assert [r["id"] for r in store.list(user_id="u1")] == [rid]
