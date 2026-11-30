"""The catalog: YAML templates a user instantiates as connections.

One file per entry in the catalog directory (format: catalog/README.md). An
entry is either `native` (one account of a native connector such as mail; a
user's accounts of one connector with the same tag share one tool set) or
`remote` (an MCP server reached over streamable HTTP and proxied as is).
Entries are validated at start against the connectors they name; a broken file
stops the gateway.
"""
from __future__ import annotations

import re
from pathlib import Path
from typing import Literal

import yaml
from pydantic import BaseModel, ConfigDict, Field, ValidationError, model_validator

from ..connectors import CONNECTORS, backend_capabilities, load_connector

SLUG = r"^[a-z][a-z0-9-]{0,31}$"
PLACEHOLDER = re.compile(r"\{([a-z_][a-z0-9_]*)\}")


class CatalogError(ValueError):
    pass


class _Model(BaseModel):
    model_config = ConfigDict(extra="forbid")


class FieldSpec(_Model):
    """One value the UI asks for. `secret` values go to the encrypted store."""
    name: str = Field(pattern=r"^[a-z_][a-z0-9_]*$")
    label: str
    type: Literal["text", "email", "url", "number", "bool", "secret"] = "text"
    required: bool = True
    default: str | int | bool | None = None
    help: str | None = None

    @property
    def secret(self) -> bool:
        return self.type == "secret"


class ToolPolicy(_Model):
    """`deny`: tools hidden by default, the user may enable them.
    `forbid`: tools that are never served (sending, permanent deletion)."""
    deny: list[str] = []
    forbid: list[str] = []


class ApprovalSpec(_Model):
    """The server asks a person to confirm some calls (MCP form elicitation).

    The agent is never asked: the gateway declines, tells the agent where the
    user approves, and keeps the request. "Allow" on the gateway repeats the
    call and answers the server with `allow`. Without this block every such
    request is declined."""
    allow: dict[str, str] = Field(min_length=1)    # e.g. {approval_choice: ALLOW_TOOL_ALWAYS}
    note: str = ""                                  # shown next to Allow ("Google keeps it for 90 days")


class Capabilities(_Model):
    default: list[str]


ACCOUNT_PROVIDERS = ("google",)


class OAuthSpec(_Model):
    """`google`: the user's one Google sign-in (their own client) must allow these scopes.
    `mcp`: the MCP authorization flow of the remote server.

    Entries of an account provider (google) are switched on and off on the
    Accounts page, under their `service` name ("Mail"), not set up one by one."""
    provider: Literal["google", "mcp"]
    scopes: list[str] = []
    service: str | None = None

    @model_validator(mode="after")
    def _check(self) -> OAuthSpec:
        if (self.provider in ACCOUNT_PROVIDERS) != bool(self.service):
            raise ValueError("oauth.service: required for google entries (the name of their switch "
                             "on the Accounts page), not allowed otherwise")
        return self


class CatalogEntry(_Model):
    id: str = Field(pattern=SLUG)
    label: str
    description: str = ""
    kind: Literal["native", "remote"]
    connector: str | None = None            # native: the connector (mail, calendar)
    name: str | None = Field(default=None, pattern=SLUG)      # default connection name; see default_name
    tag: str | None = Field(default=None, pattern=SLUG)       # default tag; see default_tag
    prefix: str | None = Field(default=None, pattern=r"^[a-z][a-z0-9]{0,15}$")   # remote: tool name prefix
    backend: str | None = None              # native: connector backend (imap, caldav, ...)
    settings: dict[str, str | int | bool] = {}   # fixed values (host, port, base URL)
    fields: list[FieldSpec] = []
    capabilities: Capabilities | None = None
    oauth: OAuthSpec | None = None
    url: str | None = None                  # remote: fixed URL, else a field named `url`
    headers: dict[str, str] = {}            # remote: values may use {field} placeholders
    tools: ToolPolicy = ToolPolicy()
    approvals: ApprovalSpec | None = None   # remote: what "Allow" answers when the server asks a person
    timeout: float = 60.0
    help: str | None = None

    @model_validator(mode="after")
    def _check(self) -> CatalogEntry:
        names = [f.name for f in self.fields]
        if len(names) != len(set(names)):
            raise ValueError("field names must be unique")
        if set(names) & set(self.settings):
            raise ValueError("a name is both a fixed setting and a field")
        if self.kind == "remote":
            if self.backend or self.capabilities or self.connector:
                raise ValueError("remote entries have no connector, backend or capabilities")
            if not self.url and "url" not in names:
                raise ValueError("remote entries need `url` or a field named url")
            known = set(names) | set(self.settings)
            for header, template in self.headers.items():
                unknown = set(PLACEHOLDER.findall(template)) - known
                if unknown:
                    raise ValueError(f"headers.{header}: unknown placeholders {sorted(unknown)}")
        else:
            if not self.connector:
                raise ValueError("native entries name their connector")
            if self.headers or self.url or self.tools.deny or self.tools.forbid or self.approvals or self.prefix:
                raise ValueError("native entries have no url, headers, tools, approvals or prefix (capabilities instead)")
            if self.oauth:
                raise ValueError("native entries have no oauth (Google is connected through its MCP servers)")
        return self

    @property
    def default_name(self) -> str:
        """A new connection's name: `name`, else native: the id's first part (icloud-mail: icloud),
        remote: the id."""
        return self.name or (self.id.split("-")[0] if self.kind == "native" else self.id)

    def default_tag(self, name: str) -> str:
        """A new connection's tag (the user may change it): `tag`, else native: the connector,
        remote: the connection's name."""
        return self.tag or (self.connector if self.kind == "native" else name)

    @property
    def account(self) -> str | None:
        """The account provider whose page switches this entry on (google), if any."""
        return self.oauth.provider if self.oauth and self.oauth.provider in ACCOUNT_PROVIDERS else None

    def field(self, name: str) -> FieldSpec | None:
        return next((f for f in self.fields if f.name == name), None)

    @property
    def secret_fields(self) -> list[FieldSpec]:
        return [f for f in self.fields if f.secret]


class Catalog:
    def __init__(self, entries: dict[str, CatalogEntry]):
        self.entries = entries

    def get(self, entry_id: str) -> CatalogEntry | None:
        return self.entries.get(entry_id)

    def __iter__(self):
        return iter(sorted(self.entries.values(), key=lambda e: (e.kind, e.connector or "", e.label)))

    def services(self, provider: str) -> list[CatalogEntry]:
        """The entries an account of `provider` can switch on, in catalog order."""
        return [e for e in self if e.account == provider]

    @property
    def google_scopes(self) -> list[str]:
        """What the user's one Google sign-in asks for: the scopes of every Google entry."""
        return sorted({s for e in self.services("google") for s in e.oauth.scopes})



def _validate_native(entry: CatalogEntry) -> None:
    if entry.connector not in CONNECTORS:
        raise CatalogError(f"unknown connector '{entry.connector}' (known: {', '.join(sorted(CONNECTORS))})")
    connector = load_connector(entry.connector)
    if entry.backend not in connector.BACKENDS:
        raise CatalogError(f"backend: one of {', '.join(sorted(connector.BACKENDS))}")
    if entry.capabilities:
        known = backend_capabilities(connector, entry.backend)
        unknown = set(entry.capabilities.default) - set(known)
        if unknown:
            raise CatalogError(f"capabilities: unknown {sorted(unknown)} (known: {', '.join(known)})")


def parse_entry(data: object, where: str) -> CatalogEntry:
    try:
        entry = CatalogEntry.model_validate(data)
    except ValidationError as exc:
        raise CatalogError(f"{where}: {exc}") from None
    if entry.kind == "native":
        try:
            _validate_native(entry)
        except CatalogError as exc:
            raise CatalogError(f"{where}: {exc}") from None
    return entry


def load(directory: Path) -> Catalog:
    if not directory.is_dir():
        raise CatalogError(f"catalog directory {directory} does not exist")
    entries: dict[str, CatalogEntry] = {}
    for path in sorted(directory.glob("*.yaml")):
        try:
            data = yaml.safe_load(path.read_text(encoding="utf-8"))
        except yaml.YAMLError as exc:
            raise CatalogError(f"{path.name}: {exc}") from None
        entry = parse_entry(data, path.name)
        if entry.id != path.stem:
            raise CatalogError(f"{path.name}: id '{entry.id}' must match the file name")
        entries[entry.id] = entry
    clash = {e.default_name for e in entries.values() if e.kind == "remote"} & set(CONNECTORS)
    if clash:
        raise CatalogError(f"remote entries named like a connector: {sorted(clash)} (a remote connection "
                           f"may not take a connector's name)")
    return Catalog(entries)
