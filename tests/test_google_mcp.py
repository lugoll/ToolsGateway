"""Google's hosted MCP servers: remote connections signed in with the instance's Google client."""
import base64
import json
import time

import httpx2
import pytest

import fake_remote
from gateway.outbound.oauth import google as google_oauth
from gateway.outbound.oauth.google import GoogleAuthError, GoogleBearerAuth, _id_token_email

INFO = json.dumps({"type": "authorized_user", "client_id": "cid", "client_secret": "cs", "refresh_token": "rt",
                   "token_uri": google_oauth.TOKEN_URL})


def id_token(claims: dict) -> str:
    part = base64.urlsafe_b64encode(json.dumps(claims).encode()).decode().rstrip("=")
    return f"eyJhbGciOiJSUzI1NiJ9.{part}.sig"


@pytest.fixture
def refreshes(monkeypatch):
    """google-auth's refresh, faked: every refresh hands out the next access token."""
    from google.oauth2.credentials import Credentials
    done = []

    def refresh(self, request):
        done.append(request)
        self.token = f"at-{len(done)}"
        self.expiry = google_oauth_expiry()
    monkeypatch.setattr(Credentials, "refresh", refresh)
    return done


def google_oauth_expiry():
    import datetime
    return datetime.datetime.now(datetime.UTC).replace(tzinfo=None) + datetime.timedelta(hours=1)


def test_id_token_email():
    assert _id_token_email(id_token({"email": "l@gmail.com", "email_verified": True})) == "l@gmail.com"
    assert _id_token_email(id_token({"email": "l@gmail.com", "email_verified": False})) is None
    assert _id_token_email("garbage") is None and _id_token_email(None) is None


async def test_bearer_refreshes_and_retries_once_on_401(refreshes):
    seen = []

    def handler(request):
        seen.append(request.headers["authorization"])
        return httpx2.Response(401 if len(seen) == 1 else 200, json={})
    auth = GoogleBearerAuth(INFO)
    async with httpx2.AsyncClient(transport=httpx2.MockTransport(handler), auth=auth) as client:
        r = await client.get("https://gmailmcp.googleapis.com/mcp/v1self")
        assert r.status_code == 200 and seen == ["Bearer at-1", "Bearer at-2"]
        await client.get("https://gmailmcp.googleapis.com/mcp/v1self")      # still valid: no refresh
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
                                  auth=GoogleBearerAuth(INFO)) as client:
        with pytest.raises(GoogleAuthError, match="connect it again"):
            await client.get("https://calendarmcp.googleapis.com/mcp/v1self")


async def test_remote_connection_with_google_sign_in(services, serve, refreshes):
    s = services
    url = serve(fake_remote.app()) + "/mcp"
    lukas = s.users.create("lukas", "lukas-password-1")
    c = s.connections.create(lukas.id, s.catalog.get("fake-google-remote"), "gtasks", "G", {"url": url,
                             "email": "l@gmail.com"}, {}, by="lukas")
    rt = await s.registry.get(lukas)
    assert "not authorised yet" in rt.integrations["gtasks"].reason
    s.connections.set_secret(c, "oauth_token", json.dumps({"refresh_token": "rt", "scopes": ["openid"],
                                                           "email": "l@gmail.com"}), by="lukas")
    rt = await s.registry.get(lukas)
    assert "not authorised yet" in rt.integrations["gtasks"].reason     # no Google client set up yet
    s.secrets.set_instance("google_client_id", "cid.apps.googleusercontent.com", by="admin")
    s.secrets.set_instance("google_client_secret", "csecret", by="admin")
    s.registry.invalidate(lukas.id)
    rt = await s.registry.get(lukas)
    result = await rt.call("gtasks", "hello", {"name": "x"})
    assert "auth=Bearer at-1" in str(result.content)
    tools, _ = await rt.tool_index("gtasks")
    assert sorted(t["name"] for t in tools) == ["delete_task", "hello"]     # send_* forbidden
    await s.registry.close()


def test_sign_in_uses_id_token_not_rest(services, monkeypatch):
    """The MCP entries ask for openid + email: the address comes from the id_token, no REST call."""
    scopes = ["openid", "https://www.googleapis.com/auth/userinfo.email"]
    monkeypatch.setattr(google_oauth.requests, "post", lambda url, data=None, timeout=None: type("R", (), {
        "status_code": 200, "content": b"x", "json": lambda self: {
            "access_token": "at", "refresh_token": "rt", "scope": " ".join(scopes),
            "id_token": id_token({"email": "L@googlemail.com", "email_verified": True})}})())

    def no_rest(*a, **k):
        raise AssertionError("no REST call expected")
    monkeypatch.setattr(google_oauth.requests, "get", no_rest)
    services.secrets.set_instance("google_client_id", "cid", by="admin")
    services.secrets.set_instance("google_client_secret", "cs", by="admin")
    flow = services.google_oauth
    url = flow.start(1, 7, "l@gmail.com", scopes)
    state = url.split("state=")[1].split("&")[0]
    pending, token = flow.finish(1, f"http://localhost/?state={state}&code=c")
    assert pending.connection_id == 7 and json.loads(token)["email"] == "L@googlemail.com"
