"""A remote MCP server for the proxy tests (streamable HTTP, served by the `serve` fixture)."""
from dataclasses import dataclass
from typing import Literal

from fastmcp import Context, FastMCP
from fastmcp.exceptions import ToolError
from mcp_types import ElicitRequest, ElicitRequestFormParams, InputRequiredResult
from fastmcp.server.dependencies import get_http_headers

mcp = FastMCP("fake-remote")


@mcp.tool
def hello(name: str) -> str:
    """Say hello to someone."""
    auth = get_http_headers(include={"authorization"}).get("authorization", "")
    return f"hi {name} auth={auth}"


@mcp.tool
def delete_task(id: str) -> str:
    """Delete a task (off by default in the catalog)."""
    return f"deleted {id}"


@mcp.tool
def send_message(to: str) -> str:
    """Forbidden by the catalog: never served."""
    return "SENT"


def app():
    return mcp.http_app(path="/mcp", stateless_http=True, json_response=True)


# ------------------------------------------------- a server that asks a person
# Like Gmail's /mcp/v1: reading external mail needs an approval; "always" is remembered.
asking = FastMCP("fake-asking")
ALLOWED: set[str] = set()


SCHEMA = {"type": "object", "required": ["approval_choice"], "properties": {"approval_choice": {
    "type": "string", "enum": ["ALLOW_ONCE", "ALLOW_TOOL_ALWAYS", "DENY_ONCE"]}}}


@dataclass
class Approval:
    approval_choice: Literal["ALLOW_ONCE", "ALLOW_TOOL_ALWAYS", "DENY_ONCE"]


async def ask(ctx: Context, tool: str, message: str):
    """Ask as the connection's protocol allows: a request to the client (handshake era, as Google
    does today) or an InputRequiredResult the client answers by calling again (2026-07-28).
    Returns the choice (None: declined) or the InputRequiredResult to return."""
    if tool in ALLOWED:
        return "ALLOW_ONCE"
    if ctx._is_modern_protocol():
        responses = ctx.input_responses
        if not responses:
            return InputRequiredResult(input_requests={"approval": ElicitRequest(params=ElicitRequestFormParams(
                mode="form", message=message, requested_schema=SCHEMA))})
        answer = responses["approval"]
        choice = (answer.content or {}).get("approval_choice") if answer.action == "accept" else None
    else:
        answer = await ctx.elicit(message, Approval)
        choice = answer.data.approval_choice if answer.action == "accept" else None
    if choice == "ALLOW_TOOL_ALWAYS":
        ALLOWED.add(tool)
    return None if choice in (None, "DENY_ONCE") else choice


@asking.tool
async def read_external(id: str, ctx: Context):
    """Read a message from an external sender."""
    choice = await ask(ctx, "read_external", f"This agent wants to read **Secret subject {id}** from an "
                                            "external user. Do you want to allow this?")
    if isinstance(choice, InputRequiredResult):
        return choice
    if choice is None:
        raise ToolError("Action canceled. The user declined the confirmation request.")   # like get_message
    return f"content of {id}"


@asking.tool
async def search_external(query: str, ctx: Context):
    """Like search_threads: without approval, only what needs none."""
    choice = await ask(ctx, "search_external", "This agent needs permission to read **2 external items**.")
    if isinstance(choice, InputRequiredResult):
        return choice
    return "all items" if choice else "own items only; 2 omitted (DATA_PROTECTION_POLICY)"


def asking_app():
    return asking.http_app(path="/mcp", stateless_http=False)          # elicitation needs the session
