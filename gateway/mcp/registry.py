"""Builds and keeps every user's runtime (runtime.py).

A runtime is built on the first request for that user and rebuilt after any
change to their connections (the UI calls Connections.*, which notifies
`invalidate`). The new runtime is started and swapped in; the old one keeps
serving requests already in flight and is stopped after a grace period. The
endpoints are stateless (no MCP session ids), so a rebuild never strands a
client.

Building groups the enabled connections by tag into sources and gives each
source its prefix: one source per tag is unprefixed (a native one first); the
others get the catalog's prefix (e.g. `google`, always kept, so its tool names
do not depend on what shares the tag), else their connector or connection
name. It also holds what the web UI asks of a runtime: testing a connection,
a remote server's full tool list, and approving a waiting call.
"""
from __future__ import annotations

import asyncio
import logging

from fastmcp import FastMCP

from ..auth.users import User
from ..catalog import Catalog
from ..connectors import AccountRuntime, ConnectorContext, load_connector
from ..outbound.oauth.google import GoogleBearerAuth, GoogleOAuth
from ..outbound.oauth.mcp import McpOAuth
from ..outbound.remote_mcp import CALL, build_proxy, direct_client, render_headers
from ..storage.audit import AuditLog
from ..storage.connections import Connection, Connections
from ..storage.crypto import CryptoError
from .approvals import Approval, ApprovalMiddleware, Approvals
from .audit import AuditMiddleware
from .filters import ToolFilter
from .runtime import LIST_TIMEOUT, Integration, Source, UserRuntime, describe

log = logging.getLogger(__name__)

GRACE = 30.0


class Registry:
    def __init__(self, connections: Connections, catalog: Catalog, audit: AuditLog,
                 public_url: str = "", google_oauth: GoogleOAuth | None = None, mcp_oauth: McpOAuth | None = None):
        self.connections = connections
        self.catalog = catalog
        self.audit = audit
        self.public_url = public_url
        self.google_oauth = google_oauth
        self.mcp_oauth = mcp_oauth
        self._runtimes: dict[int, UserRuntime] = {}
        self._stale: set[int] = set()
        self._locks: dict[int, asyncio.Lock] = {}
        self._retiring: set[asyncio.Task] = set()
        self.approvals = Approvals()                 # calls waiting for the user's approval, in memory
        connections.on_change(self.invalidate)

    def invalidate(self, user_id: int) -> None:
        self._stale.add(user_id)

    async def get(self, user: User) -> UserRuntime:
        current = self._runtimes.get(user.id)
        if current is not None and user.id not in self._stale and current.user == user:
            return current
        lock = self._locks.setdefault(user.id, asyncio.Lock())
        async with lock:
            current = self._runtimes.get(user.id)
            if current is not None and user.id not in self._stale and current.user == user:
                return current
            self._stale.discard(user.id)
            runtime = self.build(user)
            await runtime.start()
            self._runtimes[user.id] = runtime
            if current is not None:
                self._retire(current)
            return runtime

    def _retire(self, runtime: UserRuntime) -> None:
        async def later():
            await asyncio.sleep(GRACE)
            await runtime.stop()
        task = asyncio.create_task(later())
        self._retiring.add(task)
        task.add_done_callback(self._retiring.discard)

    async def close(self) -> None:
        for task in list(self._retiring):
            task.cancel()
        for runtime in self._runtimes.values():
            await runtime.stop()
        self._runtimes.clear()

    # ------------------------------------------------------------ web UI
    async def test_connection(self, user: User, c: Connection) -> tuple[bool, str]:
        """What "Test connection" shows: a real round trip to the provider."""
        runtime = await self.get(user)
        src = runtime.source_of(c.id)
        if src is None:
            return False, "the connection is disabled"
        if src.server is None:
            return False, src.reason or "not running"
        try:
            if src.kind == "remote":
                n = len(await runtime.source_tools(src, fresh=True))
                return True, f"connected, {n} tools served"
            tool, key = load_connector(c.connector).CHECK
            result = await asyncio.wait_for(
                src.server.call_tool(tool, {"account": c.name}, run_middleware=False), src.timeout)
            items = (result.structured_content or {}).get(key, [])
            return True, f"connected, {len(items)} {key}"
        except Exception as exc:  # noqa: BLE001 - shown to the user
            return False, describe(exc)

    async def approve(self, user: User, approval: Approval) -> tuple[bool, str]:
        """Repeat a waiting call, answering the server's question with the catalog's `allow`."""
        c = self.connections.get(approval.connection_id, user_id=user.id)
        entry = self.catalog.get(c.catalog_id) if c else None
        if entry is None or entry.approvals is None:
            return False, "this connection takes no approvals"
        runtime = await self.get(user)
        src = runtime.source_of(approval.connection_id)
        if src is None or src.direct is None or src.filter is None:
            return False, (src.reason if src and src.reason else "the connection is not running")
        if not src.filter.permits(approval.tool):
            return False, f"{approval.tool} is switched off for this connection"
        slot = {"asked": [], "answer": entry.approvals.allow}
        token = CALL.set(slot)
        try:
            async with src.direct() as client:
                result = await asyncio.wait_for(
                    client.call_tool(approval.tool, approval.args, raise_on_error=False), src.timeout)
        except Exception as exc:  # noqa: BLE001 - shown to the user
            return False, describe(exc)
        finally:
            CALL.reset(token)
        if not slot["asked"]:
            return True, "the server did not ask again"
        if result.is_error:
            return False, " ".join(getattr(x, "text", "") for x in result.content)[:300]
        return True, "allowed"

    async def remote_tools(self, user: User, c: Connection) -> tuple[list[dict], str | None]:
        """Every upstream tool with its state (on / off / forbidden), for the toggles."""
        runtime = await self.get(user)
        src = runtime.source_of(c.id)
        if src is None or src.raw is None:
            return [], (src.reason if src else "the connection is disabled")
        try:
            listed = await asyncio.wait_for(src.raw.list_tools(), LIST_TIMEOUT)
        except Exception as exc:  # noqa: BLE001
            return [], describe(exc)
        return [{"name": t.name, "description": (t.description or "").strip(), "state": src.filter.state(t.name)}
                for t in sorted(listed, key=lambda t: t.name)], None

    # ------------------------------------------------------------- building
    def build(self, user: User) -> UserRuntime:
        by_tag: dict[str, list[Connection]] = {}
        for c in self.connections.for_user(user.id):
            if c.enabled:
                by_tag.setdefault(c.tag, []).append(c)
        integrations = {tag: self._build_tag(user, tag, conns) for tag, conns in sorted(by_tag.items())}
        runtime = UserRuntime(user=user, integrations=integrations)
        from .meta import build_meta
        runtime.meta = build_meta(runtime)
        return runtime

    def _build_tag(self, user: User, tag: str, conns: list[Connection]) -> Integration:
        natives: dict[str, Source] = {}
        remotes: list[Source] = []
        for c in conns:
            if c.connector:
                natives.setdefault(c.connector, Source(c.connector, "native", [])).connections.append(c)
            else:
                remotes.append(Source(c.name, "remote", [c]))
        sources = [natives[k] for k in sorted(natives)] + sorted(remotes, key=lambda s: s.key)
        self._assign_prefixes(sources)
        integ = Integration(tag, sources)
        server = FastMCP(f"{user.name}-{tag}")
        for src in sources:
            try:
                if src.kind == "native":
                    self._build_native(user, tag, src)
                else:
                    self._build_remote(user, tag, src)
            except Exception as exc:  # noqa: BLE001 - one broken source must not stop the others
                log.error("%s/%s/%s failed to build: %s", user.name, tag, src.key, describe(exc))
                src.server, src.reason = None, f"failed to start: {describe(exc)}"
            if src.server is not None:
                server.mount(src.server, namespace=src.prefix)
        if any(src.server is not None for src in sources):
            # The sources raise on a dead upstream (status shows it); the tag only leaves it out,
            # so one broken source does not hide the others' tools.
            integ.server = server
        else:
            integ.reason = "; ".join(f"{src.key}: {src.reason}" for src in sources)
        return integ

    def _assign_prefixes(self, sources: list[Source]) -> None:
        """One unprefixed source per tag, the first without a catalog prefix (natives come first);
        a catalog prefix is always kept; the others get their connector or connection name.
        Prefixes are unique in the tag."""
        used: set[str] = set()
        unprefixed = False
        for src in sources:
            entry = self.catalog.get(src.connections[0].catalog_id)
            wanted = entry.prefix if entry is not None and src.kind == "remote" else None
            if wanted is None and not unprefixed:
                unprefixed = True
                continue
            base = wanted or src.key.replace("-", "")
            prefix, n = base, 2
            while prefix in used:
                prefix, n = f"{base}{n}", n + 1
            used.add(prefix)
            src.prefix = prefix

    def _secrets(self, c: Connection) -> dict[str, str]:
        try:
            return self.connections.secrets.all(c.id)
        except CryptoError as exc:
            raise RuntimeError(f"secrets of '{c.name}' cannot be decrypted: {exc}") from None

    def _google_auth(self, user: User, scopes: list[str]) -> tuple[GoogleBearerAuth | None, str | None]:
        """The user's one Google sign-in for a Google connection, or why there is none."""
        where = f"{self.public_url}/accounts" if self.public_url else "the Accounts page"
        info = self.google_oauth.token_info(user.id) if self.google_oauth else None
        if info is None:
            return None, f"not authorised yet: set up and connect Google on {where}"
        missing = set(scopes) - set(self.google_oauth.signed_in(user.id)["scopes"])
        if missing:
            return None, (f"your Google sign-in does not allow {', '.join(sorted(missing))}: connect Google "
                          f"again on {where} and allow every requested access")
        return GoogleBearerAuth(info), None

    def _build_native(self, user: User, tag: str, src: Source) -> None:
        connector = load_connector(src.key)
        accounts = []
        for c in src.connections:
            entry = self.catalog.get(c.catalog_id)
            if entry is None:
                log.error("%s/%s: catalog entry %s is gone", user.name, c.name, c.catalog_id)
                continue
            accounts.append(AccountRuntime(
                name=c.name, label=c.label, backend=entry.backend, values={**entry.settings, **c.settings},
                secrets=self._secrets(c), capabilities=self.connections.effective_capabilities(c)))
        if not accounts:
            src.reason = "no usable account"
            return
        ctx = ConnectorContext(
            user=user.name, log=logging.getLogger(f"gateway.{user.name}.{src.key}"),
            record_change=lambda account, action, fields: self.audit.record(
                user.name, "change", action, integration=tag, connection=account, detail=fields))
        server = connector.build(accounts, ctx)
        server.add_middleware(AuditMiddleware(self.audit, user.name, tag))
        src.server = server

    def _build_remote(self, user: User, tag: str, src: Source) -> None:
        (c,) = src.connections
        entry = self.catalog.get(c.catalog_id)
        if entry is None:
            src.reason = f"catalog entry '{c.catalog_id}' no longer exists"
            return
        values = {**entry.settings, **c.settings}
        secrets = self._secrets(c)
        url = entry.url or values.get("url")
        auth = None
        if entry.oauth is not None and entry.oauth.provider == "google":
            # Google's own MCP servers: the user's client and their one Google sign-in.
            auth, src.reason = self._google_auth(user, entry.oauth.scopes)
            if auth is None:
                return
        elif entry.oauth is not None:
            if self.mcp_oauth is None:
                src.reason = "OAuth for remote servers is not configured"
                return
            auth = self.mcp_oauth.runtime_auth(url, c.id, entry.oauth.scopes)
            if auth is None:
                where = f"{self.public_url}/connections/{c.id}" if self.public_url else "its connection page"
                src.reason = f"not authorised yet: connect it on {where}"
                return
        src.timeout = entry.timeout
        src.filter = ToolFilter(entry.tools.forbid, entry.tools.deny, c.enabled_tools, c.disabled_tools)
        headers = render_headers(entry, values, secrets)
        src.raw = build_proxy(f"{user.name}-{c.name}-upstream", url, headers, entry.timeout, auth)
        src.direct = lambda: direct_client(url, headers, entry.timeout, auth)
        server = FastMCP(f"{user.name}-{c.name}")
        server.provider_error_strategy = "raise"      # a dead upstream is an error, not 0 tools
        server.mount(src.raw)
        server.add_transform(src.filter)
        server.add_middleware(AuditMiddleware(self.audit, user.name, tag, c.name))
        where = f"{self.public_url}/connections/{c.id}#approvals" if self.public_url else "the gateway"
        server.add_middleware(ApprovalMiddleware(self.approvals, user.id, c.id, entry.label, where,
                                                 src.direct, src.prefix))
        src.server = server
