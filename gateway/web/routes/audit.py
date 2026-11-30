"""Activity: the audit log, the user's own; admins see everyone's and can filter by user."""
from __future__ import annotations

from starlette.requests import Request
from starlette.routing import Route

from ..common import page, web


@page()
async def audit(request: Request, session):
    w = web(request)
    me = session.user
    who = request.query_params.get("user") if me.is_admin else me.name
    try:
        before = int(request.query_params.get("before") or 0) or None
    except ValueError:
        before = None
    entries = w.s.audit.query(user=who or None, kind=request.query_params.get("kind") or None,
                              integration=request.query_params.get("integration") or None,
                              before=before, limit=100)
    return w.render(request, "audit.html", entries=entries, who=who or "",
                    kind=request.query_params.get("kind") or "",
                    integration=request.query_params.get("integration") or "",
                    users=[u.name for u in w.s.users.all()] if me.is_admin else [],
                    next_before=entries[-1].id if len(entries) == 100 else None)


routes = [Route("/audit", audit)]
