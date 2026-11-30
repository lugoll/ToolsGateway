"""TCP only for long-lived `requests` sessions (shared by the connectors).

niquests (needed by caldav) brings urllib3-future, which takes over the
`urllib3` package, so `requests` runs on it too. A session then switches to
HTTP/3 once a server advertises it (Alt-Svc; Google does), and QUIC from a
container fails with EMSGSIZE ("Message too long"). One-off `requests.get`
calls never reuse the hint; sessions kept across calls must opt out.
"""
from __future__ import annotations

from requests.adapters import HTTPAdapter

try:
    from urllib3 import HttpVersion   # only in urllib3-future
except ImportError:                   # plain urllib3: no HTTP/3 to turn off
    HttpVersion = None


class _NoHttp3(HTTPAdapter):
    def init_poolmanager(self, connections, maxsize, block=False, **pool_kwargs):
        pool_kwargs["disabled_svn"] = {HttpVersion.h3}
        super().init_poolmanager(connections, maxsize, block, **pool_kwargs)


def without_http3(session):
    """Mount an adapter that never upgrades to HTTP/3; returns the session."""
    if HttpVersion is not None:
        session.mount("https://", _NoHttp3())
        session.mount("http://", _NoHttp3())
    return session
