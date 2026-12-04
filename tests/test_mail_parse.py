from email.message import EmailMessage

import pytest

from gateway.connectors.mail.parse import (addresses, build_draft, decode_words, extract_attachment,
                                         parse_message, safe_filename)


def make(html=False, attach=False) -> bytes:
    m = EmailMessage()
    m["From"] = "=?utf-8?q?J=C3=BCrgen?= <j@example.org>"
    m["To"] = "me@example.com"
    m["Subject"] = "=?utf-8?b?R3LDvMOfZQ==?="
    m["Date"] = "Sat, 17 Oct 2026 10:00:00 +0200"
    m["Message-ID"] = "<orig@example.org>"
    m["References"] = "<root@example.org>"
    if html:
        m.set_content("<html><body><p>Hallo <b>Welt</b></p><script>x()</script></body></html>", subtype="html")
    else:
        m.set_content("Hallo Welt\n" + "x" * 50)
    if attach:
        m.add_attachment(b"%PDF-1.4 data", maintype="application", subtype="pdf", filename="rechnung.pdf")
    return m.as_bytes()


def test_headers_decoded_and_text_body():
    out = parse_message(make(), 1000)
    assert out["from"] == "Jürgen <j@example.org>" and out["subject"] == "Grüße"
    assert out["date"] == "2026-10-17T08:00:00+00:00"          # UTC, like the list tools
    assert out["body"].startswith("Hallo Welt") and out["body_format"] == "plain" and not out["truncated"]


def test_html_to_text_cap_and_attachments():
    out = parse_message(make(html=True, attach=True), 1000)
    assert "Hallo Welt" in out["body"] and "<b>" not in out["body"]
    assert out["attachments"] == [{"index": 0, "filename": "rechnung.pdf",
                                   "content_type": "application/pdf", "size": 13}]
    assert parse_message(make(), 5)["truncated"] is True


def test_reply_draft_threads():
    orig = parse_message(make(), 1000)
    d = build_draft("me@example.com", ["j@example.org"], [], "", "Danke!", orig)
    assert d["Subject"] == "Re: Grüße" and d["In-Reply-To"] == "<orig@example.org>"
    assert d["References"] == "<root@example.org> <orig@example.org>"
    assert d["Message-ID"].endswith("@example.com>")


def test_addresses_and_words():
    assert addresses("A <A@x.org>, b@y.org", None, "") == {"a@x.org", "b@y.org"}
    assert decode_words(b"=?iso-8859-1?q?M=FCller?=") == "Müller"


def with_attachments() -> bytes:
    m = EmailMessage()
    m["From"], m["To"], m["Subject"] = "j@example.org", "me@example.com", "Anhänge"
    m.set_content("siehe Anhang")
    m.add_attachment(b"%PDF-1.4 data", maintype="application", subtype="pdf", filename="rechnung.pdf")
    m.add_attachment("Datum;Betrag\n1.10.;12,50 €\n", subtype="csv", charset="utf-8", filename="liste.csv")
    m.add_attachment(b"\x89PNG....", maintype="image", subtype="png", filename="../../.ssh/authorized_keys")
    inner = EmailMessage()
    inner["Subject"] = "weitergeleitet"
    inner.set_content("innen")
    m.add_attachment(inner)
    return m.as_bytes()


def test_attachments_are_indexed_and_extracted():
    raw = with_attachments()
    listed = parse_message(raw, 1000)["attachments"]
    assert [a["index"] for a in listed] == [0, 1, 2, 3]
    assert listed[2]["filename"] == "authorized_keys"                  # no path from the sender
    assert listed[3]["content_type"] == "message/rfc822" and listed[3]["size"] > 0

    pdf = extract_attachment(raw, 0, 1000, 1000)
    assert pdf["data"] == b"%PDF-1.4 data" and pdf["text"] is None and pdf["size"] == 13
    csv = extract_attachment(raw, 1, 1000, 10)
    assert csv["text"] == "Datum;Betr" and csv["text_truncated"] is True
    assert csv["data"].decode() == "Datum;Betrag\n1.10.;12,50 €\n"
    assert "weitergeleitet" in extract_attachment(raw, 3, 1000, 1000)["text"]


def test_attachment_limits():
    raw = with_attachments()
    with pytest.raises(LookupError, match="indexes 0..3"):
        extract_attachment(raw, 4, 1000, 1000)
    with pytest.raises(LookupError, match="no attachments"):
        extract_attachment(make(), 0, 1000, 1000)
    with pytest.raises(OverflowError, match="limit is 5"):
        extract_attachment(raw, 0, 5, 1000)


def test_safe_filename():
    assert safe_filename("C:\\Users\\x\\evil.exe", 0) == "evil.exe"
    assert safe_filename("..", 3) == "attachment-3"
    assert safe_filename(None, 1) == "attachment-1"
    assert safe_filename("a\x00b\x1b.txt", 0) == "ab.txt"
    assert safe_filename(".bashrc", 0) == "bashrc"
    long = safe_filename("x" * 300 + ".pdf", 0)
    assert len(long) == 150 and long.endswith(".pdf")
    assert safe_filename("=?utf-8?q?Gr=C3=BC=C3=9Fe.txt?=", 0) == "Grüße.txt"
