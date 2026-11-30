"""A remote server that asks a person (Gmail's "read external mail?"): the agent is never asked,
the user approves on the gateway."""
import asyncio

import pytest
from fastmcp import Client
from fastmcp.client.elicitation import ElicitResult
from fastmcp.client.transports import StreamableHttpTransport

import fake_remote
from gateway.app import create_app
from gateway.mcp.approvals import Approvals
from test_web import client, csrf, login


@pytest.fixture(params=["auto", "legacy"])
def asking(request, services, serve, monkeypatch):
    """The asking server, reached in the 2026-07-28 era ("auto": an input-required result) and in the
    handshake era ("legacy": a request to the gateway's client, as Google does today)."""
    from gateway.outbound import remote_mcp
    monkeypatch.setattr(remote_mcp, "UPSTREAM_MODE", request.param)
    fake_remote.ALLOWED.clear()
    url = serve(fake_remote.asking_app()) + "/mcp"
    return url


def test_the_agent_is_never_asked_the_user_approves(services, serve, asking):
    app = create_app(services)
    base = serve(app)
    with client(app) as web:
        login(web, "admin", "admin-password-1")
        admin = services.users.by_name("admin")
        c = services.connections.create(admin.id, services.catalog.get("fake-asking-remote"), "asking", "Asking",
                                        {"url": asking}, {}, by="admin")
        token, _ = services.tokens.create(admin.id, "agent")
        agent_asked = []

        async def agent_says_yes(message, response_type, params, context):     # an agent that would allow
            agent_asked.append(message)
            return ElicitResult(action="accept", content={"approval_choice": "ALLOW_TOOL_ALWAYS"})

        async def agent_call():
            transport = StreamableHttpTransport(f"{base}/mcp/admin/asking",
                                                headers={"Authorization": f"Bearer {token}"})
            async with Client(transport, elicitation_handler=agent_says_yes) as agent:
                return await agent.call_tool("read_external", {"id": "m1"}, raise_on_error=False)

        result = asyncio.run(agent_call())
        text = result.content[0].text
        assert result.is_error and agent_asked == [] and not fake_remote.ALLOWED
        assert f"/connections/{c.id}#approvals" in text and "Secret subject" not in text   # nothing leaks
        (waiting,) = services.registry.approvals.for_user(admin.id)
        assert waiting.tool == "read_external" and waiting.args == {"id": "m1"}

        overview = web.get("/").text
        assert f"/connections/{c.id}#approvals" in overview
        page = web.get(f"/connections/{c.id}").text
        assert "Waiting for your approval" in page and "Secret subject m1" in page and "**" not in page

        r = web.post(f"/connections/{c.id}/approval", data={"csrf": csrf(page), "id": waiting.id,
                                                             "choice": "allow"})
        assert r.status_code == 303
        assert fake_remote.ALLOWED == {"read_external"}             # answered "always", by the gateway
        assert services.registry.approvals.for_user(admin.id) == []
        result = asyncio.run(agent_call())
        assert not result.is_error and result.content[0].text == "content of m1"

        audit = services.audit.query(user="admin")
        assert "approval_granted" in [e.action for e in audit]
        assert not any("Secret subject" in str(e.detail) for e in audit)

        # A partial answer (Google's search) reaches the agent, with what is missing.
        async def agent_search():
            transport = StreamableHttpTransport(f"{base}/mcp/admin/asking",
                                                headers={"Authorization": f"Bearer {token}"})
            async with Client(transport) as agent:
                return await agent.call_tool("search_external", {"query": "q"}, raise_on_error=False)
        result = asyncio.run(agent_search())
        texts = [x.text for x in result.content]
        assert not result.is_error and "own items only" in texts[0]
        assert texts[-1].startswith("Incomplete:") and f"/connections/{c.id}#approvals" in texts[-1]
        assert [a.tool for a in services.registry.approvals.for_user(admin.id)] == ["search_external"]

        # A stale or foreign id does nothing; dismissing drops the request.
        r = web.post(f"/connections/{c.id}/approval", data={"csrf": csrf(page), "id": waiting.id,
                                                             "choice": "allow"})
        assert "That request is gone" in web.get(f"/connections/{c.id}").text


def test_dismiss_and_isolation(services, serve, asking):
    app = create_app(services)
    with client(app) as web:
        login(web, "admin", "admin-password-1")
        admin = services.users.by_name("admin")
        masha = services.users.create("masha", "masha-password-1")
        c = services.connections.create(admin.id, services.catalog.get("fake-asking-remote"), "asking", "Asking",
                                        {"url": asking}, {}, by="admin")
        mine = services.registry.approvals.add(admin.id, c.id, "asking", "read_external", {"id": "x"}, ["q?"])
        theirs = services.registry.approvals.add(masha.id, c.id, "asking", "read_external", {"id": "y"}, ["q?"])
        page = web.get(f"/connections/{c.id}").text
        web.post(f"/connections/{c.id}/approval", data={"csrf": csrf(page), "id": theirs.id, "choice": "allow"})
        assert services.registry.approvals.for_user(masha.id) == [theirs]       # not admin's to answer
        web.post(f"/connections/{c.id}/approval", data={"csrf": csrf(page), "id": mine.id, "choice": "dismiss"})
        assert services.registry.approvals.for_user(admin.id) == [] and not fake_remote.ALLOWED


def test_store_is_bounded_and_deduplicated():
    store = Approvals()
    for i in range(30):
        store.add(1, 7, "g", "get_message", {"id": i}, ["q"])
    store.add(1, 7, "g", "get_message", {"id": 29}, ["again"])
    items = store.for_user(1)
    assert len(items) == 20 and items[-1].questions == ["again"]
    assert len([a for a in items if a.args == {"id": 29}]) == 1
    assert store.take(2, items[0].id) is None and store.take(1, items[0].id) is not None
