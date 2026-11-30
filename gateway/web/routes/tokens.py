"""Tokens: the user's bearer tokens for MCP clients (each shown once), and revoking them."""
from __future__ import annotations

from starlette.exceptions import HTTPException
from starlette.requests import Request
from starlette.routing import Route

from ..common import form, page, web


@page()
async def tokens(request: Request, session):
    w = web(request)
    user = session.user
    created = None
    if request.method == "POST":
        data = await form(request)
        if data.get("action") == "create":
            created, row = w.s.tokens.create(user.id, data.get("label", ""))
            w.s.audit.record(user.name, "admin", "token_created", detail={"label": row.label, "prefix": row.prefix})
        elif data.get("action") == "revoke":
            try:
                token_id = int(data.get("id", ""))
            except ValueError:
                raise HTTPException(400, "bad token id") from None
            if w.s.tokens.revoke(user.id, token_id):
                w.s.audit.record(user.name, "admin", "token_revoked", detail={"id": token_id})
                w.flash(session, "Token revoked.")
            return w.redirect("/tokens")
    return w.render(request, "tokens.html", tokens=w.s.tokens.for_user(user.id), created=created,
                    base=f"{w.s.settings.public_url}/mcp/{user.name}")


routes = [Route("/tokens", tokens, methods=["GET", "POST"])]
