"""A user's runtime: their integrations (tags) as FastMCP servers, plus the meta server.

Integrations are tags: every enabled connection with the same tag is served
at /mcp/<user>/<tag> as one tool set, built from sources (registry.py builds
them):
    native   the tag's connections of one connector (mail: every mailbox)
             become the accounts of one tool set built by the connector
    remote   one proxy per connection, with the catalog's tool policy and the
             user's toggles applied as a ToolFilter
The tag's server mounts its sources, the others than the unprefixed one as
<prefix>_<tool>. One broken source never takes the others down: it reports
why it is not running and the rest keep serving.

The runtime serves the HTTP apps (one per tag, one for the meta tools), lists
and calls tools for the meta tools and the REST API, and reports status.
"""
from __future__ import annotations

import asyncio
import logging
from contextlib import AsyncExitStack
from dataclasses import dataclass, field
from typing import Any

from fastmcp import FastMCP
from fastmcp.exceptions import NotFoundError, ToolError
from pydantic import ValidationError

from ..auth.users import User
from ..storage.connections import Connection
from .filters import ToolFilter

log = logging.getLogger(__name__)

LIST_TIMEOUT = 45.0
STATUS_TTL = 30.0
TOOLS_TTL = 300.0                               # remote tool lists, see source_tools


def describe(exc: BaseException) -> str:
    text = str(exc) or type(exc).__name__
    return text if len(text) <= 300 else text[:299] + "…"


@dataclass
class Source:
    """One part of an integration: a connector's accounts in the tag, or one remote connection."""
    key: str                                    # native: connector name; remote: connection name
    kind: str                                   # native | remote
    connections: list[Connection]
    prefix: str | None = None                   # tool names in the integration: <prefix>_<tool>
    server: FastMCP | None = None
    reason: str | None = None                   # why server is None
    timeout: float = 60.0
    filter: ToolFilter | None = None            # remote only
    raw: FastMCP | None = None                  # remote only: the proxy before the filter (UI tool list)
    direct: Any = None                          # remote only: () -> Client, for repeating approved calls

    def public(self, tool: str) -> str:
        return f"{self.prefix}_{tool}" if self.prefix else tool


@dataclass
class Integration:
    """A tag: what a client sees at /mcp/<user>/<name>."""
    name: str
    sources: list[Source]
    server: FastMCP | None = None               # mounts every running source
    reason: str | None = None                   # why server is None

    @property
    def connections(self) -> list[Connection]:
        return [c for s in self.sources for c in s.connections]

    @property
    def timeout(self) -> float:
        return max((s.timeout for s in self.sources if s.server is not None), default=60.0)


@dataclass
class UserRuntime:
    user: User
    integrations: dict[str, Integration]
    path_prefix: str = "/mcp"
    meta: FastMCP | None = None
    apps: dict[str, Any] = field(default_factory=dict)      # "" = meta, else the tag
    _stop: asyncio.Event | None = None
    _task: asyncio.Task | None = None
    _status: tuple[float, dict] | None = None
    _tools: dict[str, tuple[float, list]] = field(default_factory=dict)   # remote source key -> (time, tools)

    # ------------------------------------------------------------ lifecycle
    def _build_apps(self) -> None:
        base = f"{self.path_prefix}/{self.user.name}"
        if self.meta is not None:
            self.apps[""] = self.meta.http_app(path=base, stateless_http=True, json_response=True)
        for name, integ in self.integrations.items():
            if integ.server is not None:
                self.apps[name] = integ.server.http_app(path=f"{base}/{name}", stateless_http=True,
                                                        json_response=True)

    async def start(self) -> None:
        """Enter every app's lifespan in one long-lived task (anyio cancel scopes
        must be entered and left by the same task)."""
        self._build_apps()
        started, self._stop = asyncio.Event(), asyncio.Event()
        failure: list[BaseException] = []

        async def run():
            try:
                async with AsyncExitStack() as stack:
                    for app in self.apps.values():
                        await stack.enter_async_context(app.router.lifespan_context(app))
                    started.set()
                    await self._stop.wait()
            except BaseException as exc:  # noqa: BLE001 - surfaced to start()
                failure.append(exc)
                started.set()
                raise

        self._task = asyncio.create_task(run(), name=f"runtime-{self.user.name}")
        await started.wait()
        if failure:
            raise failure[0]

    async def stop(self) -> None:
        if self._stop is not None:
            self._stop.set()
        if self._task is not None:
            try:
                await self._task
            except Exception as exc:  # noqa: BLE001
                log.warning("runtime %s stopped with %s", self.user.name, describe(exc))

    # ---------------------------------------------------------------- tools
    async def source_tools(self, src: Source, fresh: bool = False) -> list:
        """The source's visible tools (own names). A remote server's list is kept for TOOLS_TTL:
        every meta call needs it and each fetch is a round trip upstream. Any change to
        the user's connections or toggles builds a new runtime, so the cache never
        outlives a configuration; the TTL only covers upstream adding or removing tools."""
        if src.kind != "remote":
            return list(await asyncio.wait_for(src.server.list_tools(), LIST_TIMEOUT))
        now = asyncio.get_running_loop().time()
        cached = self._tools.get(src.key)
        if not fresh and cached and now - cached[0] < TOOLS_TTL:
            return cached[1]
        listed = list(await asyncio.wait_for(src.server.list_tools(), LIST_TIMEOUT))
        self._tools[src.key] = (now, listed)
        return listed

    async def tool_index(self, integration: str | None = None) -> tuple[list[dict], dict[str, str]]:
        """Every visible tool, plus errors of integrations (or their sources) that could not be listed."""
        tools, errors = [], {}
        for integ in self.integrations.values():
            if integration and integ.name != integration:
                continue
            problems = []
            for src in integ.sources:
                if src.server is None:
                    problems.append(f"{src.key}: {src.reason or 'not running'}")
                    continue
                try:
                    listed = await self.source_tools(src)
                except Exception as exc:  # noqa: BLE001 - report, keep listing the others
                    problems.append(f"{src.key}: {describe(exc)}")
                    continue
                for t in listed:
                    tools.append({"integration": integ.name, "name": src.public(t.name),
                                  "description": (t.description or "").strip(), "input_schema": t.parameters})
            if problems:
                errors[integ.name] = "; ".join(problems)
        return tools, errors

    async def call(self, integration: str, tool: str, args: dict[str, Any]):
        """Call a tool; raises ToolError with a message fit for the agent."""
        integ = self.integrations.get(integration)
        if integ is None:
            raise ToolError(f"unknown integration '{integration}' (known: {', '.join(sorted(self.integrations))})")
        if integ.server is None:
            raise ToolError(f"{integration} is not connected: {integ.reason}")
        try:
            return await asyncio.wait_for(integ.server.call_tool(tool, args), integ.timeout)
        except NotFoundError:
            raise ToolError(f"tool not found: {integration}/{tool}") from None
        except TimeoutError:
            raise ToolError(f"{integration}/{tool}: no answer within {integ.timeout:g}s") from None

    async def invoke(self, integration: str, tool: str, args: dict[str, Any]) -> tuple[int, dict]:
        """REST shape of `call`: (status, body)."""
        integ = self.integrations.get(integration)
        if integ is None:
            return 404, {"error": f"unknown integration '{integration}' "
                                  f"(known: {', '.join(sorted(self.integrations))})"}
        if integ.server is None:
            return 409, {"error": f"not connected: {integration}: {integ.reason}"}
        try:
            result = await asyncio.wait_for(integ.server.call_tool(tool, args), integ.timeout)
        except NotFoundError:
            return 404, {"error": f"tool not found: {integration}/{tool}"}
        except (ToolError, ValidationError) as exc:
            return 200, {"result": {"content": [{"type": "text", "text": str(exc)}], "isError": True}}
        except TimeoutError:
            return 504, {"error": f"{integration}/{tool}: no answer within {integ.timeout:g}s"}
        except Exception as exc:  # noqa: BLE001 - backend failure, not a gateway bug
            log.warning("%s/%s/%s failed: %s", self.user.name, integration, tool, describe(exc))
            return 502, {"error": f"{integration}/{tool}: {describe(exc)}"}
        body: dict[str, Any] = {
            "content": [c.model_dump(mode="json", by_alias=True, exclude_none=True) for c in result.content],
            "isError": bool(getattr(result, "is_error", False)),
        }
        if result.structured_content is not None:
            body["structuredContent"] = result.structured_content
        return 200, {"result": body}

    async def status(self, fresh: bool = False) -> dict:
        """Per integration (tag) and per connection: running with n tools, off (why) or error.
        Cached briefly."""
        now = asyncio.get_running_loop().time()
        if not fresh and self._status and now - self._status[0] < STATUS_TTL:
            return self._status[1]
        out, connections = {}, {}
        for integ in self.integrations.values():
            sources = {}
            for src in integ.sources:
                if src.server is None:
                    info = {"status": "off", "reason": src.reason}
                else:
                    try:
                        info = {"status": "ok", "tools": len(await self.source_tools(src, fresh))}
                    except Exception as exc:  # noqa: BLE001
                        info = {"status": "error", "error": describe(exc)}
                sources[src.key] = {"kind": src.kind, "prefix": src.prefix,
                                    "accounts": [c.name for c in src.connections], **info}
                for c in src.connections:
                    connections[str(c.id)] = {"integration": integ.name, "prefix": src.prefix, **info}
            states = {v["status"] for v in sources.values()}
            entry = {"accounts": [c.name for c in integ.connections], "sources": sources,
                     "status": "ok" if "ok" in states else ("error" if "error" in states else "off")}
            if entry["status"] == "ok":
                entry["tools"] = sum(v.get("tools", 0) for v in sources.values())
            elif entry["status"] == "error":
                entry["error"] = "; ".join(f"{k}: {v['error']}" for k, v in sources.items() if "error" in v)
            else:
                entry["reason"] = integ.reason or "; ".join(f"{k}: {v['reason']}" for k, v in sources.items())
            out[integ.name] = entry
        result = {"user": self.user.name, "ready": all(v["status"] != "error" for c in out.values()
                                                       for v in c["sources"].values()),
                  "integrations": out, "connections": connections}
        self._status = (now, result)
        return result

    def source_of(self, connection_id: int) -> Source | None:
        """The source serving a connection (None: disabled or unknown)."""
        for integ in self.integrations.values():
            for src in integ.sources:
                if any(c.id == connection_id for c in src.connections):
                    return src
        return None
