"""The Overview: waiting approvals, the endpoint for all tools, and one card per tag with its
endpoint and connections (status and an on/off switch each)."""
from __future__ import annotations

from starlette.requests import Request
from starlette.routing import Route

from ..common import page, web


@page()
async def dashboard(request: Request, session):
    """One card per tag with its endpoint and connections (each with a switch); waiting approvals on top."""
    w = web(request)
    user = session.user
    status = await (await w.s.registry.get(user)).status()
    tags: dict[str, list] = {}
    for c in w.s.connections.for_user(user.id):
        tags.setdefault(c.tag, []).append(c)
    connections = {c.id: c for group in tags.values() for c in group}
    waiting: dict[int, int] = {}
    for a in w.s.registry.approvals.for_user(user.id):
        waiting[a.connection_id] = waiting.get(a.connection_id, 0) + 1
    base = f"{w.s.settings.public_url}/mcp/{user.name}"
    return w.render(request, "dashboard.html", base=base, catalog=w.s.catalog,
                    tags=sorted(tags.items()), integrations=status["integrations"],
                    states=status["connections"],
                    waiting=[(connections[cid], n) for cid, n in waiting.items() if cid in connections])


routes = [Route("/", dashboard)]
