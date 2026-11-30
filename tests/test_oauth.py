"""Upstream OAuth of remote MCP servers end to end (FastMCP's in-memory server). Google: test_google_mcp.py."""
import json
import time

import httpx
import pytest
from fastmcp import FastMCP
from fastmcp.server.auth.auth import ClientRegistrationOptions
from fastmcp.server.auth.providers.in_memory import InMemoryOAuthProvider

from conftest import free_port
from gateway.app import Services, create_app
from test_web import client, login


@pytest.fixture
def oauth_server(serve):
    """Server and authorization server under /auth, as with Todoist (token endpoint
    https://todoist.com/oauth/access_token): nothing answers at <origin>/token, so
    a refresh that guesses the endpoint instead of using the discovered one fails."""
    port = free_port()
    origin = f"http://127.0.0.1:{port}"
    base = f"{origin}/auth"
    provider = InMemoryOAuthProvider(base_url=base,
                                     client_registration_options=ClientRegistrationOptions(enabled=True))
    mcp = FastMCP("secured", auth=provider)

    @mcp.tool
    def secret_hello() -> str:
        return "hello from behind OAuth"

    inner = mcp.http_app(path="/mcp", stateless_http=True, json_response=True)

    async def under_auth(scope, receive, send):
        # FastMCP serves its routes at the root; publish them under /auth only.
        if scope["type"] == "http":
            path = scope["path"]
            if path == "/.well-known/oauth-authorization-server/auth":
                path = "/.well-known/oauth-authorization-server"
            elif path.startswith("/auth/"):
                path = path.removeprefix("/auth")
            elif not path.startswith("/.well-known/oauth-protected-resource/"):
                await send({"type": "http.response.start", "status": 404, "headers": []})
                await send({"type": "http.response.body", "body": b""})
                return
            scope = {**scope, "path": path, "raw_path": path.encode()}
        await inner(scope, receive, send)

    serve(under_auth, port=port)
    return base, provider


def test_mcp_oauth_end_to_end(settings, oauth_server):
    base, provider = oauth_server
    services = Services.open(settings)
    app = create_app(services)
    with client(app) as c:
        login(c, "admin", "admin-password-1")
        user = services.users.by_name("admin")
        conn = services.connections.create(user.id, services.catalog.get("fake-oauth"), "secured", "Secured",
                                           {"url": f"{base}/mcp"}, {}, by="admin")
        token, _ = services.tokens.create(user.id, "test")
        api = {"Authorization": f"Bearer {token}"}
        status = c.get("/api/v1/admin/status", headers=api).json()
        assert "not authorised yet" in status["integrations"]["secured"]["reason"]

        r = c.get(f"/oauth/mcp/start/{conn.id}")
        assert r.status_code == 303 and r.headers["location"].startswith(f"{base}/authorize?")
        # The (auto-approving) authorization server sends the browser back to the gateway.
        back = httpx.get(r.headers["location"], follow_redirects=False)
        callback = back.headers["location"]
        assert callback.startswith("https://tools.test/oauth/mcp/callback?")
        c.cookies.clear()                                     # no session cookie, as after a cross-site redirect
        done = c.get(callback.removeprefix("https://tools.test"))
        assert done.status_code == 200 and "Connected, 1 tools available." in done.text
        assert services.secrets.get(conn.id, "oauth_client") and services.secrets.get(conn.id, "oauth_token")
        server = json.loads(services.secrets.get(conn.id, "oauth_token"))["server"]
        assert server["oauth_metadata"]["token_endpoint"] == f"{base}/token"

        r = c.post("/api/v1/admin/tool-invocations", headers=api, json={"tool": "secured/secret_hello"})
        assert r.json()["result"]["content"][0]["text"] == "hello from behind OAuth"
        assert c.get(callback.removeprefix("https://tools.test")).status_code == 400       # state is single-use

    # After a restart, with the access token expired: the provider refreshes instead of asking again.
    stored = json.loads(services.secrets.get(conn.id, "oauth_token"))
    stored["expires_at"] = time.time() - 10
    services.secrets.set(conn.id, "oauth_token", json.dumps(stored), "test")
    services.db.close()
    services = Services.open(settings)
    app = create_app(services)
    with client(app) as c:
        r = c.post("/api/v1/admin/tool-invocations", headers=api, json={"tool": "secured/secret_hello"})
        assert r.status_code == 200 and r.json()["result"]["content"][0]["text"] == "hello from behind OAuth"
    refreshed = json.loads(services.secrets.get(conn.id, "oauth_token"))
    assert refreshed["access_token"] != stored["access_token"] and refreshed["expires_at"] > time.time()
    services.db.close()
