"""Connecting accounts with OAuth: the user's Google sign-in and remote MCP servers (redirect + callback)."""
from __future__ import annotations

from starlette.exceptions import HTTPException
from starlette.requests import Request
from starlette.routing import Route

from ...outbound.oauth.google import TOKEN as GOOGLE_TOKEN
from ...outbound.oauth.google import GoogleAuthError
from ...outbound.oauth.mcp import McpAuthError
from ...outbound.remote_mcp import render_headers
from ..common import page, web


def _mcp_connection(request: Request, session):
    """The session user's connection in the path, if its entry uses MCP OAuth."""
    w = web(request)
    try:
        c = w.s.connections.get(int(request.path_params["cid"]), user_id=session.user.id)
    except ValueError:
        c = None
    entry = w.s.catalog.get(c.catalog_id) if c else None
    if c is None or entry is None or entry.oauth is None or entry.oauth.provider != "mcp":
        raise HTTPException(404, "no such connection")
    return c, entry


@page()
async def google_start(request: Request, session):
    """The user's one Google sign-in, for all of their Google connections."""
    w = web(request)
    try:
        url = w.s.google_oauth.start(session.user.id, w.s.catalog.google_scopes)
    except GoogleAuthError as exc:
        w.flash(session, str(exc), "error")
        return w.redirect("/accounts")
    return w.redirect(url)                          # Google comes back to /oauth/google/callback


async def google_callback(request: Request):
    """Google's redirect. No session here (see outbound/oauth/google.py): the state identifies the attempt."""
    w = web(request)
    try:
        pending, token = w.s.google_oauth.callback(dict(request.query_params))
        user = w.s.users.get(pending.user_id)
        if user is None:
            raise GoogleAuthError("the user is gone")
    except GoogleAuthError as exc:
        failed = w.s.users.get(exc.user_id) if exc.user_id is not None else None
        if failed:
            w.s.audit.record(failed.name, "admin", "oauth_failed", ok=False,
                             detail={"provider": "google", "error": str(exc)})
        return w.render(request, "oauth_done.html", status=400, ok=False, message=str(exc), target="/accounts")
    w.s.secrets.set_user(user.id, GOOGLE_TOKEN, token, by=user.name)
    signed_in = w.s.google_oauth.signed_in(user.id)
    w.s.audit.record(user.name, "admin", "oauth_connected",
                     detail={"provider": "google", "email": signed_in["email"], "scopes": signed_in["scopes"]})
    w.s.registry.invalidate(user.id)                 # every Google connection picks the sign-in up
    return w.render(request, "oauth_done.html", ok=True, target="/accounts",
                    message=f"Connected with Google as {signed_in['email']}. Now choose what the agent may use.")


@page()
async def mcp_start(request: Request, session):
    w = web(request)
    c, entry = _mcp_connection(request, session)
    values = {**entry.settings, **c.settings}
    url = entry.url or values.get("url")
    headers = render_headers(entry, values, w.s.secrets.all(c.id))
    try:
        auth_url = await w.s.mcp_oauth.start(session.user.id, c.id, url, headers, entry.oauth.scopes)
    except McpAuthError as exc:
        w.flash(session, str(exc), "error")
        return w.redirect(f"/connections/{c.id}")
    if auth_url is None:
        w.flash(session, "Already connected; nothing to do.")
        return w.redirect(f"/connections/{c.id}")
    return w.redirect(auth_url)


async def mcp_callback(request: Request):
    """No session here (see outbound/oauth/mcp.py): the state identifies the flow."""
    w = web(request)
    try:
        user_id, cid, n = await w.s.mcp_oauth.finish(dict(request.query_params))
    except McpAuthError as exc:
        return w.render(request, "oauth_done.html", status=400, ok=False, message=str(exc), cid=None)
    user = w.s.users.get(user_id)
    c = w.s.connections.get(cid, user_id=user_id)
    if user and c:
        w.s.registry.invalidate(user.id)            # tokens were stored by the provider directly
        w.s.audit.record(user.name, "admin", "oauth_connected", integration=c.tag, connection=c.name,
                         detail={"provider": "mcp"})
    return w.render(request, "oauth_done.html", ok=True, message=f"Connected, {n} tools available.", cid=cid)


routes = [
    Route("/oauth/google/start", google_start),
    Route("/oauth/google/callback", google_callback),
    Route("/oauth/mcp/start/{cid}", mcp_start),
    Route("/oauth/mcp/callback", mcp_callback),
]
