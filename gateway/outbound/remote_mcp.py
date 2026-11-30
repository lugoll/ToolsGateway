"""Remote MCP servers, proxied as they are: one FastMCP proxy per connection.

Streamable HTTP only; the gateway runs no child processes. `auth` is an httpx
Auth (the MCP OAuth provider, outbound/oauth/mcp.py) or None when the server
takes static headers or nothing.

A server that asks a person to confirm a call (MCP form elicitation) is never
forwarded to the agent, which could simply say yes. In the handshake era the
question is a request to the proxy's client: `ask` declines it and notes it in
the call's slot. In the 2026-07-28 era it is an input-required result, which
mcp/approvals.py stops before it reaches the agent. "Allow" repeats the call
through `direct_client`, whose `ask` answers with the catalog's `allow`.
"""
from __future__ import annotations

import contextvars
import re
from typing import Any

import httpx2
from fastmcp import Client, FastMCP
from fastmcp.client.elicitation import ElicitResult
from fastmcp.client.transports import StreamableHttpTransport
from fastmcp.server import create_proxy
from fastmcp.server.providers.proxy import ProxyClient

from ..catalog import PLACEHOLDER, CatalogEntry


def render_headers(entry: CatalogEntry, values: dict, secrets: dict[str, str]) -> dict[str, str]:
    """Fill {field} placeholders in the catalog's headers. A header whose
    placeholder has no value is left out (e.g. an optional token)."""
    known = {**{k: str(v) for k, v in values.items()}, **secrets}
    out = {}
    for header, template in entry.headers.items():
        names = PLACEHOLDER.findall(template)
        if any(not known.get(n) for n in names):
            continue
        out[header] = re.sub(PLACEHOLDER, lambda m: known[m.group(1)], template)
    return out


# How upstream sessions negotiate the protocol era. "auto": the newest the server
# speaks. (ProxyClient's own default, "legacy", pins an old handshake in which
# Google withholds instead of asking.) Tests switch it to cover both eras.
UPSTREAM_MODE = "auto"

# Per tool call: {"asked": [questions], "answer": dict | None}. The proxy opens its
# upstream session inside the call, so the session's tasks see the call's slot.
CALL: contextvars.ContextVar[dict[str, Any] | None] = contextvars.ContextVar("remote_call", default=None)


async def ask(message: str, response_type: type, params: Any, context: Any) -> ElicitResult:
    slot = CALL.get()
    if slot is None:
        return ElicitResult(action="decline")
    slot["asked"].append(message)
    if slot.get("answer"):
        return ElicitResult(action="accept", content=dict(slot["answer"]))
    return ElicitResult(action="decline")


def direct_client(url: str, headers: dict[str, str], timeout: float, auth: httpx2.Auth | None = None) -> Client:
    """A plain client for repeating an approved call. Unlike the proxy it answers the server's
    questions itself in both protocol eras (a request to it, or an input-required result),
    through `ask` and the current call's slot."""
    return Client(StreamableHttpTransport(url, headers=headers or None, auth=auth), timeout=timeout,
                  elicitation_handler=ask, mode=UPSTREAM_MODE)


def build_proxy(name: str, url: str, headers: dict[str, str], timeout: float,
                auth: httpx2.Auth | None = None) -> FastMCP:
    transport = StreamableHttpTransport(url, headers=headers or None, auth=auth)
    # forward_incoming_headers=False: nothing of the agent's request goes upstream (FastMCP
    # forwards "eligible" headers by default); a connection sends only what its entry says.
    client = ProxyClient(transport, timeout=timeout, elicitation_handler=ask, mode=UPSTREAM_MODE,
                         forward_incoming_headers=False)
    # "raise": a backend that cannot list its tools is an error here, not an
    # empty list ("warn", FastMCP's default, makes a dead server look healthy
    # with 0 tools).
    return create_proxy(client, name=name, provider_error_strategy="raise")
