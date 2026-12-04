"""The tool surface and its policies, with a fake backend (no network)."""
import pytest
from fastmcp.exceptions import ToolError

from gateway.connectors import AccountRuntime, ConnectorContext
from gateway.connectors.mail import build, tools
from gateway.connectors.mail.parse import parse_message
import base64
import json

from test_mail_parse import make, with_attachments
from gateway.connectors.mail.parse import extract_attachment

FORBIDDEN = ("send", "forward", "delete", "trash", "expunge", "schedule")


class FakeBackend:
    def __init__(self, acc, *a, **k):
        self.acc = acc
        self.drafts, self.marked = [], []

    def mailboxes(self):
        return [{"name": "INBOX", "special": []}]

    def list(self, mailbox, seen, subject, sender, since, page_size, page):
        return {"mailbox": mailbox, "emails": [{"id": "INBOX|1|7", "seen_arg": seen, "size": page_size}]}

    def search(self, query, mailbox, page_size):
        return {"mailbox": mailbox, "emails": []}

    def get(self, msg_id):
        return {"id": msg_id, **parse_message(make(), 100)}

    original = get

    def attachment(self, msg_id, index):
        try:
            return {"id": msg_id, "mailbox": "INBOX", **extract_attachment(with_attachments(), index, 1000, 1000)}
        except (LookupError, OverflowError) as exc:
            from gateway.connectors.mail.config import MailError
            raise MailError(str(exc)) from None

    def thread(self, msg_id):
        return {"messages": []}

    def mark(self, msg_id, read):
        self.marked.append((msg_id, read))

    def move(self, msg_id, to):
        kind = "trash" if to == "Trash" else None
        return {"from": "INBOX", "to": to, "destination_kind": kind, "subject": "Grüße", "sender": "j@example.org"}

    def save_draft(self, msg, original_id):
        self.drafts.append(msg)
        return {"folder": "Drafts"}


def account(name, caps=("read", "attachments", "mark_read", "draft", "move"), **values):
    return AccountRuntime(name=name, label=name, backend="imap",
                          values={"email": "me@example.com", "host": "h", **values},
                          secrets={"password": "p"}, capabilities=set(caps))


@pytest.fixture
def changes():
    return []


@pytest.fixture
def server(monkeypatch, changes):
    monkeypatch.setattr(tools, "make_backend", lambda acc, cfg, ctx: FakeBackend(acc))
    import logging
    ctx = ConnectorContext("t", logging.getLogger("t"),
                           record_change=lambda acc, action, fields: changes.append((acc, action, fields)))
    return build([account("open"), account("strict", ("read", "draft"), drafts="reply-only"),
                  AccountRuntime(name="nopw", label="x", backend="imap", values={"email": "a@b.c", "host": "h"},
                                 secrets={}, capabilities={"read"})], ctx)


async def call(server, tool, **args):
    return (await server.call_tool(tool, args)).structured_content


async def test_exact_tool_set_nothing_destructive(server):
    names = {t.name for t in await server.list_tools()}
    assert names == set(tools.TOOLS)
    assert not [n for n in names if any(word in n for word in FORBIDDEN)]
    from gateway.connectors.mail.imap import ImapBackend
    # the real backend has no such method either
    assert not [m for m in dir(ImapBackend) if any(word in m.lower() for word in FORBIDDEN)]


async def test_list_passes_gate_arguments(server):
    out = await call(server, "list_emails", account="open", seen=False, pageSize=5)
    assert out["emails"][0]["seen_arg"] is False and out["emails"][0]["size"] == 5


async def test_account_required_when_several(server):
    with pytest.raises(ToolError, match="name the account"):
        await call(server, "list_emails")


async def test_capability_blocks_mark(server):
    with pytest.raises(ToolError, match="does not allow mark read"):
        await call(server, "mark_email", account="strict", id="INBOX|1|7")
    assert (await call(server, "mark_email", account="open", id="INBOX|1|7"))["marked"] == "read"


async def test_reply_only_policy(server):
    with pytest.raises(ToolError, match="only allows reply drafts"):
        await call(server, "save_draft", account="strict", to="x@evil.org", body="b")
    with pytest.raises(ToolError, match="x@evil.org"):
        await call(server, "save_draft", account="strict", to=["j@example.org", "x@evil.org"],
                   body="b", in_reply_to="INBOX|1|7")
    out = await call(server, "save_draft", account="strict", to="j@example.org", body="b", in_reply_to="INBOX|1|7")
    assert out["saved"] and out["sent"] is False and out["threaded"] and out["subject"] == "Re: Grüße"


async def test_open_drafts_any_recipient(server):
    out = await call(server, "save_draft", account="open", to="new@example.net", subject="Hi", body="b")
    assert out["saved"] and not out["threaded"]


async def test_move_needs_capability(server):
    with pytest.raises(ToolError, match="does not allow move"):
        await call(server, "move_email", account="strict", id="INBOX|1|7", to="Archive")
    out = await call(server, "move_email", account="open", id="INBOX|1|7", to="Archive")
    assert out["moved"] and out["to"] == "Archive" and out["destination_kind"] is None


async def test_every_change_is_recorded(server, changes):
    await call(server, "move_email", account="open", id="INBOX|1|7", to="Trash")
    await call(server, "mark_email", account="open", id="INBOX|1|7", action="unread")
    await call(server, "save_draft", account="open", to="a@b.org", subject="S", body="secret body text")
    assert [(acc, action) for acc, action, _ in changes] == [("open", "move"), ("open", "mark_unread"),
                                                              ("open", "save_draft")]
    move = changes[0][2]
    assert move["destination_kind"] == "trash" and move["subject"] == "Grüße" and move["to"] == "Trash"
    assert "secret body text" not in str(changes)


async def test_broken_account_is_listed_not_fatal(server):
    accounts = {a["account"]: a for a in (await call(server, "list_accounts"))["accounts"]}
    assert accounts["nopw"]["status"] == "not usable: account nopw: no password set"
    assert accounts["open"]["allows"] == ["attachments", "draft", "mark_read", "move", "read"]
    with pytest.raises(ToolError, match="not usable"):
        await call(server, "list_emails", account="nopw")


async def test_get_attachment_content_blocks(server):
    pdf = (await server.call_tool("get_attachment", {"account": "open", "id": "INBOX|1|7", "index": 0})).content
    header = json.loads(pdf[0].text)
    assert header == {"account": "open", "id": "INBOX|1|7", "mailbox": "INBOX", "index": 0,
                      "filename": "rechnung.pdf", "content_type": "application/pdf", "size": 13}
    assert pdf[1].type == "resource" and pdf[1].resource.mime_type == "application/pdf"
    assert base64.b64decode(pdf[1].resource.blob) == b"%PDF-1.4 data"
    assert str(pdf[1].resource.uri) == "mail-attachment://open/INBOX%7C1%7C7/0/rechnung.pdf"
    assert len(pdf) == 2

    csv = (await server.call_tool("get_attachment", {"account": "open", "id": "INBOX|1|7", "index": 1})).content
    assert csv[1].type == "resource" and csv[2].type == "text" and csv[2].text.startswith("Datum;Betrag")

    png = (await server.call_tool("get_attachment", {"account": "open", "id": "INBOX|1|7", "index": 2})).content
    assert png[1].type == "image" and png[1].mime_type == "image/png"
    assert json.loads(png[0].text)["filename"] == "authorized_keys"

    plain = (await server.call_tool("get_attachment", {"account": "open", "id": "INBOX|1|7", "index": 0,
                                                       "as_base64_text": True})).content
    assert [c.type for c in plain] == ["text", "text"] and json.loads(plain[0].text)["encoding"] == "base64"
    assert base64.b64decode(plain[1].text) == b"%PDF-1.4 data"


async def test_get_attachment_needs_capability_and_valid_index(server):
    with pytest.raises(ToolError, match="does not allow attachments"):
        await server.call_tool("get_attachment", {"account": "strict", "id": "INBOX|1|7"})
    with pytest.raises(ToolError, match="no attachment 9"):
        await server.call_tool("get_attachment", {"account": "open", "id": "INBOX|1|7", "index": 9})
