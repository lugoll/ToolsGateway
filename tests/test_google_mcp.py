"""Google: each user's own OAuth client and one sign-in, used by Google's hosted MCP servers (remote entries)."""
import base64
import datetime
import json
from urllib.parse import parse_qs, urlsplit

import httpx2
import pytest

import fake_remote
from gateway.app import create_app
from gateway.outbound.oauth import google as google_oauth
from gateway.outbound.oauth.google import GoogleAuthError, GoogleBearerAuth, _id_token_email
from test_web import client, csrf, login

INFO = json.dumps({"type": "authorized_user", "client_id": "cid", "client_secret": "cs", "refresh_token": "rt",
                   "token_uri": google_oauth.TOKEN_URL})
IDENTITY = list(google_oauth.IDENTITY_SCOPES)


def id_token(claims: dict) -> str:
    part = base64.urlsafe_b64encode(json.dumps(claims).encode()).decode().rstrip("=")
    return f"eyJhbGciOiJSUzI1NiJ9.{part}.sig"


class FakeResp:
    def __init__(self, status, body):
        self.status_code, self._body = status, body
        self.content = json.dumps(body).encode()

    def json(self):
        return self._body


@pytest.fixture
def fake_google(monkeypatch):
    """Google's token endpoint: grants `scope` (default: everything asked) for a code. No REST call is allowed."""
    calls = {"scope": None, "email": "l@googlemail.com", "refresh_token": "rt-1", "posts": []}

    def post(url, data=None, timeout=None):
        calls["posts"].append(data)
        body = {"access_token": "at", "scope": calls["scope"] or calls["asked"],
                "id_token": id_token({"email": calls["email"], "email_verified": True})}
        if calls["refresh_token"]:
            body["refresh_token"] = calls["refresh_token"]
        return FakeResp(200, body)

    def no_rest(*args, **kwargs):
        raise AssertionError("the sign-in makes no REST call")
    monkeypatch.setattr(google_oauth.requests, "post", post)
    monkeypatch.setattr(google_oauth.requests, "get", no_rest)
    return calls


@pytest.fixture
def refreshes(monkeypatch):
    """google-auth's refresh, faked: every refresh hands out the next access token."""
    from google.oauth2.credentials import Credentials
    done = []

    def refresh(self, request):
        done.append(request)
        self.token = f"at-{len(done)}"
        self.expiry = datetime.datetime.now(datetime.UTC).replace(tzinfo=None) + datetime.timedelta(hours=1)
    monkeypatch.setattr(Credentials, "refresh", refresh)
    return done


def set_client(c, page):
    return c.post("/account/google", data={"csrf": csrf(page), "action": "client",
                                           "client_id": "lukas.apps.googleusercontent.com",
                                           "client_secret": "lukas-secret"})


def sign_in(c, fake_google) -> str:
    """Start the sign-in; returns the state. Records what was asked for in fake_google["asked"]."""
    r = c.get("/oauth/google/start")
    assert r.status_code == 303 and r.headers["location"].startswith(google_oauth.AUTH_URL)
    q = parse_qs(urlsplit(r.headers["location"]).query)
    fake_google["asked"] = q["scope"][0]
    fake_google["query"] = q
    return q["state"][0]


# ------------------------------------------------------------------ the flow
def test_account_page_shows_what_to_enter_at_google(services):
    app = create_app(services)
    with client(app) as c:
        login(c, "admin", "admin-password-1")
        page = c.get("/account").text
        assert services.settings.public_url in page                                    # JavaScript origin
        assert f"{services.settings.public_url}/oauth/google/callback" in page         # redirect URI
        assert google_oauth.DOCS_URL in page
        assert "/oauth/google/start" not in page                                       # no client yet
        r = c.get("/oauth/google/start")
        assert r.status_code == 303 and r.headers["location"] == "/account"
        assert "set up your Google OAuth client first" in c.get("/account").text


def test_one_sign_in_per_user_with_their_own_client(services, fake_google):
    app = create_app(services)
    with client(app) as c:
        login(c, "admin", "admin-password-1")
        set_client(c, c.get("/account").text)
        assert "/oauth/google/start" in c.get("/account").text
        state = sign_in(c, fake_google)
        q = fake_google["query"]
        assert q["client_id"] == ["lukas.apps.googleusercontent.com"]
        assert q["redirect_uri"] == [f"{services.settings.public_url}/oauth/google/callback"]
        assert q["access_type"] == ["offline"] and q["code_challenge_method"] == ["S256"]
        assert set(q["scope"][0].split()) == set(services.catalog.google_scopes) | set(IDENTITY)
    with client(app) as anonymous:                                   # back from Google: no session cookie
        page = anonymous.get(f"/oauth/google/callback?state={state}&code=4/x")
        assert page.status_code == 200 and "Connected with Google as l@googlemail.com" in page.text
        assert fake_google["posts"][-1]["client_secret"] == "lukas-secret"
        assert fake_google["posts"][-1]["code_verifier"]
        replay = anonymous.get(f"/oauth/google/callback?state={state}&code=4/x")
        assert replay.status_code == 400 and "unknown or expired" in replay.text
    admin = services.users.by_name("admin")
    stored = json.loads(services.secrets.get_user(admin.id, google_oauth.TOKEN))
    assert stored["email"] == "l@googlemail.com" and stored["refresh_token"] == "rt-1"
    actions = [e.action for e in services.audit.query(user="admin")]
    assert "google_client_changed" in actions and "oauth_connected" in actions
    # Another user has their own (missing) client: nothing of admin's is used.
    masha = services.users.create("masha", "masha-password-1")
    assert services.google_oauth.token_info(masha.id) is None
    with pytest.raises(GoogleAuthError, match="set up your Google OAuth client"):
        services.google_oauth.start(masha.id, services.catalog.google_scopes)


def test_sign_in_refusals(services, fake_google):
    app = create_app(services)
    with client(app) as c:
        login(c, "admin", "admin-password-1")
        set_client(c, c.get("/account").text)

        def attempt():
            state = sign_in(c, fake_google)
            return c.get(f"/oauth/google/callback?state={state}&code=4/x")

        fake_google["scope"] = "openid https://mail.google.com/"
        assert "granted more than asked" in attempt().text
        fake_google["scope"] = "https://www.googleapis.com/auth/gmail.modify"
        assert "allow access to your email address" in attempt().text
        fake_google["scope"], fake_google["refresh_token"] = None, None
        assert "no refresh token" in attempt().text
        r = c.get("/oauth/google/callback?state=unknown&error=access_denied")
        assert r.status_code == 400
    admin = services.users.by_name("admin")
    assert services.secrets.get_user(admin.id, google_oauth.TOKEN) is None
    failed = [e for e in services.audit.query(user="admin") if e.action == "oauth_failed"]
    assert len(failed) == 3                                        # the unknown state names no user


def test_disconnect_and_remove(services):
    app = create_app(services)
    with client(app) as c:
        login(c, "admin", "admin-password-1")                        # the admin exists once the app runs
        admin = services.users.by_name("admin")
        services.secrets.set_user(admin.id, google_oauth.TOKEN, json.dumps(
            {"refresh_token": "rt", "scopes": IDENTITY, "email": "l@gmail.com"}), by="admin")
        set_client(c, c.get("/account").text)
        page = c.get("/account").text
        assert "l@gmail.com" in page
        c.post("/account/google", data={"csrf": csrf(page), "action": "disconnect"})
        assert services.secrets.get_user(admin.id, google_oauth.TOKEN) is None
        assert services.secrets.get_user(admin.id, google_oauth.CLIENT_ID)            # the client stays
        c.post("/account/google", data={"csrf": csrf(page), "action": "remove"})
        assert services.secrets.describe_user(admin.id) == {}


# ------------------------------------------------------------- the runtime
async def test_google_connection_uses_the_users_sign_in(services, serve, refreshes):
    s = services
    url = serve(fake_remote.app()) + "/mcp"
    lukas = s.users.create("lukas", "lukas-password-1")
    s.connections.create(lukas.id, s.catalog.get("fake-google-remote"), "gtasks", "G", {"url": url}, {}, by="lukas")
    rt = await s.registry.get(lukas)
    assert "set up and connect Google" in rt.integrations["gtasks"].reason
    s.secrets.set_user(lukas.id, google_oauth.CLIENT_ID, "cid", by="lukas")
    s.secrets.set_user(lukas.id, google_oauth.CLIENT_SECRET, "cs", by="lukas")
    s.secrets.set_user(lukas.id, google_oauth.TOKEN, json.dumps({"refresh_token": "rt", "scopes": ["openid"],
                                                                 "email": "l@gmail.com"}), by="lukas")
    s.registry.invalidate(lukas.id)
    rt = await s.registry.get(lukas)
    assert "does not allow https://www.googleapis.com/auth/userinfo.email" in rt.integrations["gtasks"].reason
    s.secrets.set_user(lukas.id, google_oauth.TOKEN, json.dumps({"refresh_token": "rt", "scopes": IDENTITY,
                                                                 "email": "l@gmail.com"}), by="lukas")
    s.registry.invalidate(lukas.id)
    rt = await s.registry.get(lukas)
    result = await rt.call("gtasks", "hello", {"name": "x"})
    assert "auth=Bearer at-1" in str(result.content)
    tools, _ = await rt.tool_index("gtasks")
    assert sorted(t["name"] for t in tools) == ["delete_task", "hello"]      # send_* forbidden
    await s.registry.close()


def test_shipped_google_entries():
    """Google's MCP servers on /mcp/v1self; sending, forwarding and deleting are forbidden."""
    from gateway.catalog import load
    from gateway.mcp.filters import ToolFilter
    from gateway.settings import REPO_CATALOG
    cat = load(REPO_CATALOG)
    gmail, gcal = cat.get("gmail-mcp"), cat.get("google-calendar-mcp")
    assert gmail.url.endswith("/mcp/v1self") and gcal.url.endswith("/mcp/v1self")
    mail = ToolFilter(gmail.tools.forbid, gmail.tools.deny)
    for name in ("send_message", "reply", "forward", "apply_sensitive_message_label", "create_filter"):
        assert mail.state(name) == "forbidden"
    assert mail.state("trash_message") == "off" and mail.state("create_draft") == "on"
    cal = ToolFilter(gcal.tools.forbid, gcal.tools.deny)
    assert cal.state("delete_event") == "forbidden" and cal.state("create_event") == "off"
    assert set(IDENTITY) <= set(cat.google_scopes)


# ------------------------------------------------------------------- pieces
def test_id_token_email():
    assert _id_token_email(id_token({"email": "l@gmail.com", "email_verified": True})) == "l@gmail.com"
    assert _id_token_email(id_token({"email": "l@gmail.com", "email_verified": False})) is None
    assert _id_token_email("garbage") is None and _id_token_email(None) is None


async def test_bearer_refreshes_and_retries_once_on_401(refreshes):
    seen = []

    def handler(request):
        seen.append(request.headers["authorization"])
        return httpx2.Response(401 if len(seen) == 1 else 200, json={})
    async with httpx2.AsyncClient(transport=httpx2.MockTransport(handler), auth=GoogleBearerAuth(INFO)) as client_:
        r = await client_.get("https://gmailmcp.googleapis.com/mcp/v1self")
        assert r.status_code == 200 and seen == ["Bearer at-1", "Bearer at-2"]
        await client_.get("https://gmailmcp.googleapis.com/mcp/v1self")      # still valid: no refresh
    assert len(refreshes) == 2 and seen[-1] == "Bearer at-2"
    # The refresh goes over a TCP-only session (urllib3-future would otherwise try QUIC).
    assert refreshes[0].session.get_adapter("https://oauth2.googleapis.com").__class__.__name__ == "_NoHttp3"


async def test_refused_refresh_says_connect_again(monkeypatch):
    from google.auth.exceptions import RefreshError
    from google.oauth2.credentials import Credentials

    def refuse(self, request):
        raise RefreshError("invalid_grant: Token has been expired or revoked.")
    monkeypatch.setattr(Credentials, "refresh", refuse)
    async with httpx2.AsyncClient(transport=httpx2.MockTransport(lambda r: httpx2.Response(200)),
                                  auth=GoogleBearerAuth(INFO)) as client_:
        with pytest.raises(GoogleAuthError, match="connect Google again"):
            await client_.get("https://calendarmcp.googleapis.com/mcp/v1self")


def test_kept_sessions_never_use_http3():
    """urllib3-future (via niquests) would switch kept sessions to QUIC after Alt-Svc; it fails from a container."""
    import requests
    from gateway.outbound.http import HttpVersion, without_http3
    s = without_http3(requests.Session())
    if HttpVersion is None:
        return
    pm = s.get_adapter("https://oauth2.googleapis.com/").poolmanager
    assert HttpVersion.h3 in pm.connection_pool_kw["disabled_svn"]
