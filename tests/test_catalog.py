"""The catalog: the shipped entries load, broken entries are refused with a clear message."""
import pytest

from gateway import catalog
from gateway.settings import REPO_CATALOG


def test_shipped_catalog_loads():
    cat = catalog.load(REPO_CATALOG)
    assert {"icloud-mail", "gmail-mcp", "google-calendar-mcp", "remote-mcp"} <= set(cat.entries)
    assert cat.get("icloud-mail").connector == "mail" and cat.get("gmail-mcp").tag == "mail"
    assert [f.name for f in cat.get("icloud-mail").secret_fields] == ["password"]
    assert [f.name for f in cat.get("ics-subscription").secret_fields] == ["url"]   # links carry tokens


@pytest.mark.parametrize("data, message", [
    ({"id": "x", "label": "X", "kind": "native", "connector": "nope", "backend": "imap"}, "unknown connector"),
    ({"id": "x", "label": "X", "kind": "native", "connector": "mail", "backend": "pop3"}, "backend: one of"),
    ({"id": "x", "label": "X", "kind": "native", "connector": "mail", "backend": "imap",
      "capabilities": {"default": ["send"]}}, r"unknown \['send'\]"),
    ({"id": "x", "label": "X", "kind": "native", "connector": "calendar", "backend": "ics",
      "capabilities": {"default": ["read", "write"]}}, r"unknown \['write'\]"),
    ({"id": "x", "label": "X", "kind": "native", "connector": "mail", "backend": "imap",
      "tools": {"deny": ["*"]}}, "no url, headers, tools, approvals or prefix"),
    ({"id": "x", "label": "X", "kind": "remote", "name": "x"}, "need `url`"),
    ({"id": "x", "label": "X", "kind": "native", "backend": "imap"}, "name their connector"),
    ({"id": "x", "label": "X", "kind": "remote", "connector": "mail", "url": "https://x"}, "no connector"),
    ({"id": "x", "label": "X", "kind": "remote", "name": "x", "url": "https://x",
      "headers": {"Authorization": "Bearer {tok}"}}, "unknown placeholders"),
    ({"id": "x", "label": "X", "kind": "remote", "name": "x", "url": "https://x", "extra": 1},
     "Extra inputs"),
])
def test_broken_entries(data, message):
    with pytest.raises(catalog.CatalogError, match=message):
        catalog.parse_entry(data, "x.yaml")


def test_file_name_must_match_id(tmp_path):
    (tmp_path / "other.yaml").write_text("id: x\nlabel: X\nkind: remote\nname: x\nurl: https://x\n")
    with pytest.raises(catalog.CatalogError, match="must match the file name"):
        catalog.load(tmp_path)


def test_remote_entries_may_not_be_named_like_a_connector(tmp_path):
    (tmp_path / "x.yaml").write_text("id: x\nlabel: X\nkind: remote\nname: mail\nurl: https://x\n")
    with pytest.raises(catalog.CatalogError, match="named like a connector"):
        catalog.load(tmp_path)


def test_defaults_for_new_connections():
    native = catalog.parse_entry({"id": "icloud-mail", "label": "M", "kind": "native", "connector": "mail",
                                  "backend": "imap"}, "x.yaml")
    remote = catalog.parse_entry({"id": "todoist", "label": "T", "kind": "remote", "url": "https://x"}, "x.yaml")
    assert (native.default_name, native.default_tag("icloud")) == ("icloud", "mail")
    assert (remote.default_name, remote.default_tag("work")) == ("todoist", "work")
