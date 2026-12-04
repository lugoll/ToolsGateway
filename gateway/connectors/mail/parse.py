"""RFC 5322 messages in and out: used by the IMAP backend.

Everything an LLM reads goes through here: headers are decoded, HTML bodies are
converted to text, bodies are capped, attachments are described (numbered by
`index`); their bytes come out only through `extract_attachment`, one at a
time and size-capped.
"""
from __future__ import annotations

import email
import email.policy
import email.utils
import posixpath
import re
from datetime import datetime, timezone
from email.header import decode_header, make_header
from email.message import EmailMessage

from inscriptis import get_text

SUBJECT_MAX = 300
# Types whose bytes are also returned as text (decoded, capped like a body).
TEXT_TYPES = {"application/json", "application/xml", "application/csv", "application/x-yaml",
              "application/yaml", "message/rfc822", "text/calendar"}


def decode_words(value) -> str:
    """Decode RFC 2047 encoded words (bytes or str) into one clean line."""
    if value is None:
        return ""
    if isinstance(value, bytes):
        value = value.decode("utf-8", "replace")
    try:
        value = str(make_header(decode_header(value)))
    except Exception:  # noqa: BLE001 - malformed encoded words: keep the raw text
        pass
    return " ".join(value.split())


def clip(value: str, limit: int) -> str:
    return value if len(value) <= limit else value[: limit - 1] + "…"


def iso(dt: datetime | None) -> str:
    """Every mail date in UTC, so list and get agree (the Date header keeps the sender's zone)."""
    if dt is None:
        return ""
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc).isoformat(timespec="seconds")


def addresses(*values: str | None) -> set[str]:
    """Lower-cased bare addresses from any number of address headers."""
    return {addr.lower() for _, addr in email.utils.getaddresses([v for v in values if v]) if addr}


def html_to_text(html: str) -> str:
    try:
        return get_text(html)
    except Exception:  # noqa: BLE001 - broken markup: fall back to the raw source
        return html


def parse_message(raw: bytes, max_chars: int) -> dict:
    """Headers, a text body and attachment metadata of one message."""
    msg = email.message_from_bytes(raw, policy=email.policy.default)
    body_part = msg.get_body(preferencelist=("plain", "html"))
    body, fmt = "", "none"
    if body_part is not None:
        try:
            content = body_part.get_content()
        except Exception:  # noqa: BLE001 - unknown charset etc.
            payload = body_part.get_payload(decode=True) or b""
            content = payload.decode("utf-8", "replace")
        fmt = body_part.get_content_subtype()
        body = html_to_text(content) if fmt == "html" else content
    body = "\n".join(line.rstrip() for line in body.strip().splitlines())
    truncated = len(body) > max_chars
    attachments = [{"index": i, "filename": safe_filename(part.get_filename(), i),
                    "content_type": part.get_content_type(), "size": len(part_bytes(part))}
                   for i, part in enumerate(msg.iter_attachments())]
    date = None
    try:
        date = email.utils.parsedate_to_datetime(str(msg["Date"])) if msg["Date"] else None
    except (TypeError, ValueError):
        pass

    def h(name: str) -> str:
        return decode_words(str(msg[name])) if msg[name] is not None else ""

    return {
        "subject": clip(h("Subject") or "(no subject)", SUBJECT_MAX),
        "from": h("From"), "to": h("To"), "cc": h("Cc"), "reply_to": h("Reply-To"),
        "date": iso(date),
        "message_id": h("Message-ID"), "in_reply_to": h("In-Reply-To"), "references": h("References"),
        "body": body[:max_chars], "body_format": fmt, "truncated": truncated,
        "attachments": attachments,
    }


def part_bytes(part) -> bytes:
    """The decoded bytes of an attachment; an attached mail (message/rfc822) as its source."""
    payload = part.get_payload(decode=True)
    if payload is None and part.get_content_maintype() == "message":
        inner = part.get_payload()
        inner = inner[0] if isinstance(inner, list) and inner else inner
        try:
            payload = inner.as_bytes() if inner is not None else b""
        except Exception:  # noqa: BLE001 - malformed attached mail
            payload = b""
    return payload or b""


def safe_filename(raw, index: int) -> str:
    """A file name a client can save under as is: decoded, no directories, no control
    characters, not hidden, capped. The sender chooses the name, so never trust it raw."""
    name = decode_words(raw).replace("\\", "/")
    name = posixpath.basename(name)
    name = re.sub(r"[\x00-\x1f\x7f]", "", name).strip().lstrip(".")
    if len(name) > 150:
        stem, dot, ext = name.rpartition(".")
        name = (stem[: 150 - len(ext) - 1] + dot + ext) if dot and len(ext) <= 10 else name[:150]
    return name or f"attachment-{index}"


def extract_attachment(raw: bytes, index: int, max_bytes: int, max_chars: int) -> dict:
    """One attachment of a message: metadata, its bytes and, for text-like types, its text.
    Raises LookupError (no such index) or OverflowError (bigger than max_bytes)."""
    msg = email.message_from_bytes(raw, policy=email.policy.default)
    parts = list(msg.iter_attachments())
    if not 0 <= index < len(parts):
        raise LookupError(f"no attachment {index}; this mail has {len(parts)} "
                          f"(indexes 0..{len(parts) - 1})" if parts else "this mail has no attachments")
    part = parts[index]
    data = part_bytes(part)
    ctype = part.get_content_type()
    meta = {"index": index, "filename": safe_filename(part.get_filename(), index),
            "content_type": ctype, "size": len(data)}
    if len(data) > max_bytes:
        raise OverflowError(f"attachment {index} ({meta['filename']}) is {len(data)} bytes; "
                            f"the limit is {max_bytes}")
    text = None
    if part.get_content_maintype() == "text" or ctype in TEXT_TYPES:
        charset = part.get_content_charset() or "utf-8"
        try:
            text = data.decode(charset, "replace")
        except LookupError:                      # unknown charset name
            text = data.decode("utf-8", "replace")
        if ctype == "text/html":
            text = html_to_text(text)
        meta["text_truncated"] = len(text) > max_chars
        text = text[:max_chars]
    return {**meta, "data": data, "text": text}


def build_draft(sender: str, to: list[str], cc: list[str], subject: str, body: str,
                original: dict | None) -> EmailMessage:
    """A draft, threaded under `original` (a parse_message result) when given."""
    msg = EmailMessage()
    msg["From"] = sender
    msg["To"] = ", ".join(to)
    if cc:
        msg["Cc"] = ", ".join(cc)
    if original:
        base = original["subject"]
        subject = subject or (base if base.lower().startswith(("re:", "aw:")) else f"Re: {base}")
        if original.get("message_id"):
            msg["In-Reply-To"] = original["message_id"]
            refs = original.get("references", "").split()
            msg["References"] = " ".join(refs + [original["message_id"]])
    msg["Subject"] = subject or "(no subject)"
    msg["Date"] = email.utils.formatdate(localtime=True)
    domain = sender.rsplit("@", 1)[-1].strip(">") if "@" in sender else None
    msg["Message-ID"] = email.utils.make_msgid(domain=domain)
    msg.set_content(body)
    return msg
