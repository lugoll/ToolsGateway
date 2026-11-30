"""Login, logout, the user's own password and their Google client and sign-in."""
from __future__ import annotations

import asyncio
from urllib.parse import urlsplit

from starlette.exceptions import HTTPException
from starlette.requests import Request
from starlette.routing import Route

from ...auth.passwords import PasswordPolicyError
from ...outbound.oauth import google
from ..common import Web, form, page, web


def _safe_next(target: str | None) -> str:
    return target if target and target.startswith("/") and not target.startswith("//") else "/"


async def login(request: Request):
    w = web(request)
    if request.method == "GET":
        if w.session(request):
            return Web.redirect("/")
        return w.render(request, "login.html", next=_safe_next(request.query_params.get("next")))
    # No session yet, so no CSRF token: WebSecurity's origin check guards the login form.
    data = await request.form()  # nosemgrep: post-without-csrf
    name = str(data.get("name", "")).strip().lower()
    password = str(data.get("password", ""))
    target = _safe_next(str(data.get("next", "")))
    address = request.client.host if request.client else "?"
    wait = w.limiter.wait(address, name)
    if wait > 0:
        return w.render(request, "login.html", status=429, next=target, name=name,
                        error=f"Too many failed attempts. Try again in {int(wait) + 1} s.")
    user = await asyncio.to_thread(w.s.users.authenticate, name, password)   # argon2 is slow on purpose
    if user is None:
        w.limiter.failed(address, name)
        w.s.audit.record(name or "?", "admin", "login_failed", ok=False, detail={"address": address})
        return w.render(request, "login.html", status=401, next=target, name=name,
                        error="Wrong name or password.")
    w.limiter.succeeded(address, name)
    old = request.cookies.get(w.sessions.cookie_name)
    w.sessions.end(old)                          # never reuse a session id across a login
    response = Web.redirect(target)
    response.set_cookie(value=w.sessions.create(user), **w.sessions.cookie_args())
    w.s.audit.record(user.name, "admin", "login", detail={"address": address})
    return response


async def logout(request: Request):
    w = web(request)
    await form(request)
    w.sessions.end(request.cookies.get(w.sessions.cookie_name))
    response = Web.redirect("/login")
    response.delete_cookie(w.sessions.cookie_name, path="/", secure=w.sessions.secure, httponly=True,
                           samesite="strict")
    return response


def _google(w, user) -> dict:
    """What the account page shows about the user's Google client and sign-in."""
    flow = w.s.google_oauth
    origin = urlsplit(flow.origin)
    signed_in = flow.signed_in(user.id)
    granted = set(signed_in["scopes"]) if signed_in else set()
    connections = []
    for c in w.s.connections.for_user(user.id):
        entry = w.s.catalog.get(c.catalog_id)
        if entry and entry.oauth and entry.oauth.provider == "google":
            connections.append({"c": c, "missing": sorted(set(entry.oauth.scopes) - granted) if signed_in else []})
    return {"origin": f"{origin.scheme}://{origin.netloc}", "redirect_uri": flow.redirect_uri,
            "docs_url": google.DOCS_URL, "stored": w.s.secrets.describe_user(user.id),
            "signed_in": signed_in, "connections": connections,
            "client_set": google.CLIENT_ID in w.s.secrets.describe_user(user.id)}


def _render_account(request: Request, session, status: int = 200, **extra):
    w = web(request)
    return w.render(request, "account.html", status=status, google=_google(w, session.user), **extra)


@page()
async def account(request: Request, session):
    w = web(request)
    if request.method == "GET":
        return _render_account(request, session)
    data = await form(request)
    if not w.s.users.authenticate(session.user.name, data.get("current", "")):
        return _render_account(request, session, 400, error="The current password is wrong.")
    if data.get("new") != data.get("again"):
        return _render_account(request, session, 400, error="The new passwords differ.")
    try:
        w.s.users.set_password(session.user.id, data.get("new", ""))
    except PasswordPolicyError as exc:
        return _render_account(request, session, 400, error=str(exc))
    w.s.audit.record(session.user.name, "admin", "password_changed", detail={"by": session.user.name})
    response = Web.redirect("/login")             # every session ended with the old password
    response.delete_cookie(w.sessions.cookie_name, path="/")
    return response


@page()
async def account_google(request: Request, session):
    """The user's own Google OAuth client (quick setup for personal use) and their one sign-in."""
    w = web(request)
    data = await form(request)
    user = session.user
    action = data.get("action")
    if action == "client":
        client_id, secret = data.get("client_id", "").strip(), data.get("client_secret", "").strip()
        if not client_id and not secret:
            w.flash(session, "Enter the client ID and/or the client secret.", "error")
            return w.redirect("/account")
        if client_id:
            w.s.secrets.set_user(user.id, google.CLIENT_ID, client_id, by=user.name)
        if secret:
            w.s.secrets.set_user(user.id, google.CLIENT_SECRET, secret, by=user.name)
        w.s.audit.record(user.name, "admin", "google_client_changed",
                         detail={"set": [n for n, v in (("client_id", client_id), ("client_secret", secret)) if v]})
        w.flash(session, "Saved. Now connect with Google.")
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
    return w.redirect("/account")


routes = [
    Route("/login", login, methods=["GET", "POST"]),
    Route("/logout", logout, methods=["POST"]),
    Route("/account", account, methods=["GET", "POST"]),
    Route("/account/google", account_google, methods=["POST"]),
]
