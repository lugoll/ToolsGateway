"""Accounts: services a user signs in to once (Google, for now), and what of each the agent may use.

A Google account is the user's own OAuth client (Google's quick setup for
personal use) plus one sign-in. Each Google catalog entry is a service of it
(Mail, Calendar) that is switched on here: switching on creates the
connection the first time and enables it afterwards, switching off disables
it (its tool choices stay). Such connections are not set up under "Add
connection".
"""
from __future__ import annotations

from urllib.parse import urlsplit

from starlette.exceptions import HTTPException
from starlette.requests import Request
from starlette.routing import Route

from ...outbound.oauth import google
from ...storage.connections import ConnectionSetupError
from ..common import form, page, web


def _google(w, user, integrations: dict) -> dict:
    """What the Accounts page shows about the user's Google client, sign-in and services."""
    flow = w.s.google_oauth
    origin = urlsplit(flow.origin)
    stored = w.s.secrets.describe_user(user.id)
    signed_in = flow.signed_in(user.id)
    granted = set(signed_in["scopes"]) if signed_in else set()
    connections = w.s.connections.for_user(user.id)
    services = []
    for entry in w.s.catalog.services("google"):
        c = next((c for c in connections if c.catalog_id == entry.id), None)
        services.append({"entry": entry, "c": c, "on": bool(c and c.enabled),
                         "waiting": len(w.s.registry.approvals.for_user(user.id, c.id)) if c else 0,
                         "info": integrations.get(c.integration) if c and c.enabled else None,
                         "missing": sorted(set(entry.oauth.scopes) - granted) if signed_in else []})
    return {"origin": f"{origin.scheme}://{origin.netloc}", "redirect_uri": flow.redirect_uri,
            "docs_url": google.DOCS_URL, "stored": stored, "signed_in": signed_in, "services": services,
            "client_set": google.CLIENT_ID in stored}


@page()
async def accounts(request: Request, session):
    w = web(request)
    status = await (await w.s.registry.get(session.user)).status()
    return w.render(request, "accounts.html", google=_google(w, session.user, status["integrations"]))


def _switch_services(w, session, data) -> None:
    """Switch the Google services on and off as the form says."""
    user = session.user
    connections = w.s.connections.for_user(user.id)
    changed = []
    for entry in w.s.catalog.services("google"):
        want = data.get(f"service_{entry.id}") == "on"
        c = next((c for c in connections if c.catalog_id == entry.id), None)
        if c is None and want:
            try:
                c = w.s.connections.create(user.id, entry, entry.integration, entry.label, {}, {}, by=user.name)
            except ConnectionSetupError as exc:
                w.flash(session, f"{entry.oauth.service}: {exc}", "error")
                continue
            w.s.audit.record(user.name, "admin", "connection_created", integration=c.integration,
                             connection=c.name, detail={"catalog": entry.id, "via": "accounts"})
        elif c is not None and c.enabled != want:
            c = w.s.connections.update(c, enabled=want)
            w.s.audit.record(user.name, "admin", "connection_enabled" if want else "connection_disabled",
                             integration=c.integration, connection=c.name, detail={"via": "accounts"})
        else:
            continue
        changed.append(f"{entry.oauth.service} {'on' if want else 'off'}")
    w.flash(session, f"Saved: {', '.join(changed)}." if changed else "Nothing changed.")


@page()
async def account_google(request: Request, session):
    """The user's Google client, their one sign-in, and which services the agent may use."""
    w = web(request)
    data = await form(request)
    user = session.user
    action = data.get("action")
    if action == "services":
        _switch_services(w, session, data)
        return w.redirect("/accounts")
    if action == "client":
        client_id, secret = data.get("client_id", "").strip(), data.get("client_secret", "").strip()
        if not client_id and not secret:
            w.flash(session, "Enter the client ID and/or the client secret.", "error")
            return w.redirect("/accounts")
        if client_id:
            w.s.secrets.set_user(user.id, google.CLIENT_ID, client_id, by=user.name)
        if secret:
            w.s.secrets.set_user(user.id, google.CLIENT_SECRET, secret, by=user.name)
        w.s.audit.record(user.name, "admin", "google_client_changed",
                         detail={"set": [n for n, v in (("client_id", client_id), ("client_secret", secret)) if v]})
        w.flash(session, "Saved. Now connect with Google." if not w.s.google_oauth.signed_in(user.id)
                else "Saved. Reconnect with Google if you changed the client.")
    elif action in ("disconnect", "remove"):
        w.s.secrets.delete_user(user.id, google.TOKEN)
        if action == "remove":
            w.s.secrets.delete_user(user.id, google.CLIENT_ID)
            w.s.secrets.delete_user(user.id, google.CLIENT_SECRET)
        w.s.audit.record(user.name, "admin", "oauth_disconnected" if action == "disconnect" else "google_client_removed",
                         detail={"provider": "google"})
        w.flash(session, "Google disconnected." if action == "disconnect" else "Google client and sign-in removed.")
    else:
        raise HTTPException(400, "unknown action")
    w.s.registry.invalidate(user.id)
    return w.redirect("/accounts")


routes = [
    Route("/accounts", accounts),
    Route("/accounts/google", account_google, methods=["POST"]),
]
