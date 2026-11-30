"""Calls a remote server wants a person to approve (MCP form elicitation; Gmail's
"read mail from an external sender").

The agent is never asked (outbound/remote_mcp.py declines). The question is
kept here, in memory only (no SD-card writes; a restart forgets it, the agent
asks again), and the agent is told where its user approves. The server's own
text can name what it guards (mail subjects), so it goes to the user's page,
never to the agent or the audit log. "Allow" repeats the call once, answering
with the catalog's `approvals.allow`; the result is not shown, the agent calls
again.
"""
from __future__ import annotations

import re
import secrets
import time
from dataclasses import dataclass, field
from collections.abc import Callable
from typing import Any

from fastmcp.exceptions import ToolError
from fastmcp.server.middleware import Middleware
from fastmcp.tools.base import InputRequiredToolResult, ToolResult
from mcp.types import TextContent

from ..outbound.remote_mcp import CALL

MAX_PER_USER = 20
TTL = 24 * 3600

@dataclass
class Approval:
    id: str
    user_id: int
    connection_id: int
    tool: str                                   # the server's own name (no prefix)
    args: dict[str, Any]
    questions: list[str]
    created: float = field(default_factory=time.time)

    @property
    def text(self) -> str:
        """The server's question(s) as plain text (Google writes **bold**)."""
        return " ".join(re.sub(r"\*\*(.+?)\*\*", r"\1", q) for q in self.questions)


class Approvals:
    def __init__(self):
        self._items: dict[int, list[Approval]] = {}

    def _fresh(self, user_id: int) -> list[Approval]:
        cutoff = time.time() - TTL
        items = [a for a in self._items.get(user_id, []) if a.created > cutoff]
        self._items[user_id] = items
        return items

    def add(self, user_id: int, connection_id: int, tool: str, args: dict,
            questions: list[str]) -> Approval:
        items = [a for a in self._fresh(user_id)
                 if not (a.connection_id == connection_id and a.tool == tool and a.args == args)]
        approval = Approval(secrets.token_urlsafe(12), user_id, connection_id, tool, dict(args),
                            list(questions))
        self._items[user_id] = (items + [approval])[-MAX_PER_USER:]
        return approval

    def for_user(self, user_id: int, connection_id: int | None = None) -> list[Approval]:
        return [a for a in self._fresh(user_id) if connection_id is None or a.connection_id == connection_id]

    def take(self, user_id: int, approval_id: str) -> Approval | None:
        for a in self._fresh(user_id):
            if secrets.compare_digest(a.id, approval_id):
                self._items[user_id].remove(a)
                return a
        return None


class ApprovalMiddleware(Middleware):
    """Gives each call of a remote connection its slot; a declined question becomes a waiting approval.

    `direct` makes a plain client to the same server (outbound/remote_mcp.py direct_client)."""

    def __init__(self, approvals: Approvals, user_id: int, connection_id: int, label: str, where: str, direct: Callable[[], Any], prefix: str | None = None):
        self.approvals = approvals
        self.prefix = prefix                       # the agent knows the tool as <prefix>_<name>
        self.direct = direct
        self.user_id, self.connection_id = user_id, connection_id
        self.label, self.where = label, where

    async def _declined(self, msg, slot: dict[str, Any]) -> ToolResult:
        token = CALL.set(slot)
        try:
            async with self.direct() as client:
                r = await client.call_tool(msg.name, msg.arguments or {}, raise_on_error=False)
        finally:
            CALL.reset(token)
        if not slot["asked"]:
            slot["asked"].append("the server asks for input")
        return ToolResult(content=r.content, structured_content=r.structured_content, is_error=r.is_error)

    async def on_call_tool(self, context, call_next):
        msg = context.message
        slot: dict[str, Any] = {"asked": [], "answer": None}         # agents' calls are never answered
        token = CALL.set(slot)
        try:
            result = await call_next(context)
        finally:
            CALL.reset(token)
        if isinstance(result, InputRequiredToolResult):
            # 2026-07-28 era: the question comes back as the result. Never hand it to the agent:
            # run the call again on a client that declines, which gets what needs no approval.
            result = await self._declined(msg, slot)
        if not slot["asked"]:
            return result
        self.approvals.add(self.user_id, self.connection_id, msg.name,
                           msg.arguments or {}, slot["asked"])
        public = f"{self.prefix}_{msg.name}" if self.prefix else msg.name
        hint = (f"{self.label} wants a person to approve this call of {public}. Ask your user to approve it "
                f"at {self.where}, then call again.")
        if getattr(result, "is_error", False) or not getattr(result, "content", None):
            raise ToolError(f"{hint} Nothing was done.")
        # Google still answers with what needs no approval (the user's own mail): keep it, say what is missing.
        result.content = [*result.content, TextContent(type="text", text=f"Incomplete: {hint}")]
        return result
