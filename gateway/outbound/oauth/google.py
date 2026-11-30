"""Connecting a Gmail or Google Calendar account: OAuth with the instance's Google client.

Google accepts redirect URIs only on public domains or loopback addresses, and
the gateway lives at a private name (tools.pi.home). So the flow uses a
"Desktop app" client with the loopback redirect http://localhost and a
paste-back step:

  1. the UI sends the user to Google's consent page (PKCE, login_hint, offline access)
  2. Google redirects the browser to http://localhost/?code=...; that page does
     not load, which is expected
  3. the user pastes that address into the UI; the gateway exchanges the code

Before the token is saved the gateway checks that Google granted exactly the
catalog's scopes, returned a refresh token, and that the signed-in account is
the configured address. Stored per connection (encrypted secret `oauth_token`):
{"refresh_token", "scopes", "email"}. The client id and secret are combined
with it when the connection is built (authorized_user_info), so rotating the
client secret does not invalidate the accounts.
"""
from __future__ import annotations

import asyncio
import base64
import hashlib
import json
import secrets
import time
from dataclasses import dataclass, field
from urllib.parse import parse_qs, urlencode, urlsplit

import httpx2
import requests

from ...connectors.http import without_http3

AUTH_URL = "https://accounts.google.com/o/oauth2/v2/auth"
TOKEN_URL = "https://oauth2.googleapis.com/token"
REDIRECT_URI = "http://localhost"
PENDING_TTL = 15 * 60
TIMEOUT = 20

GMAIL_SCOPE = "https://www.googleapis.com/auth/gmail.modify"
CALENDAR_SCOPE = "https://www.googleapis.com/auth/calendar.events"


class GoogleAuthError(RuntimeError):
    """Shown to the user as is."""


@dataclass
class Pending:
    user_id: int
    connection_id: int
    email: str
    scopes: list[str]
    verifier: str
    created: float = field(default_factory=time.monotonic)


def _id_token_email(id_token: str | None) -> str | None:
    """The verified address from the OpenID id_token (scopes openid + email). It came
    straight from Google's token endpoint over TLS, so its signature need not be checked
    (OpenID Connect Core 3.1.3.7). Used by the MCP entries: no REST call needed."""
    if not id_token or id_token.count(".") != 2:
        return None
    payload = id_token.split(".")[1]
    try:
        claims = json.loads(base64.urlsafe_b64decode(payload + "=" * (-len(payload) % 4)))
    except ValueError:
        return None
    return claims.get("email") if claims.get("email_verified") else None


def _same_address(a: str, b: str) -> bool:
    """Case-insensitive; googlemail.com and gmail.com are the same mailbox."""
    def norm(addr: str) -> str:
        local, _, domain = addr.strip().lower().rpartition("@")
        return f"{local}@{'gmail.com' if domain == 'googlemail.com' else domain}"
    return norm(a) == norm(b)


def authorized_user_info(stored: str, client_id: str, client_secret: str) -> str:
    """The JSON google-auth's Credentials.from_authorized_user_info expects."""
    data = json.loads(stored)
    return json.dumps({"type": "authorized_user", "client_id": client_id, "client_secret": client_secret,
                       "refresh_token": data["refresh_token"], "scopes": data.get("scopes"),
                       "token_uri": TOKEN_URL})


class GoogleOAuth:
    def __init__(self, secrets_store):
        self.secrets = secrets_store
        self._pending: dict[str, Pending] = {}

    def client(self) -> tuple[str, str]:
        cid = self.secrets.get_instance("google_client_id")
        secret = self.secrets.get_instance("google_client_secret")
        if not cid or not secret:
            raise GoogleAuthError("the admin has not set up the Google OAuth client yet (Settings)")
        return cid, secret

    def _expire(self) -> None:
        now = time.monotonic()
        self._pending = {k: p for k, p in self._pending.items() if now - p.created < PENDING_TTL}

    def start(self, user_id: int, connection_id: int, email: str, scopes: list[str]) -> str:
        """The consent URL for this connection."""
        client_id, _ = self.client()
        self._expire()
        state = secrets.token_urlsafe(24)
        verifier = secrets.token_urlsafe(64)
        challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).decode().rstrip("=")
        self._pending[state] = Pending(user_id, connection_id, email, list(scopes), verifier)
        params = {"client_id": client_id, "redirect_uri": REDIRECT_URI, "response_type": "code",
                  "scope": " ".join(scopes), "access_type": "offline", "prompt": "consent",
                  "state": state, "code_challenge": challenge, "code_challenge_method": "S256"}
        if email:
            params["login_hint"] = email
        return f"{AUTH_URL}?{urlencode(params)}"

    def finish(self, user_id: int, pasted: str) -> tuple[Pending, str]:
        """Exchange the code from the pasted redirect address; returns (pending, stored token JSON)."""
        query = parse_qs(urlsplit(pasted.strip()).query)
        state = (query.get("state") or [""])[0]
        if query.get("error"):
            raise GoogleAuthError(f"Google refused: {query['error'][0]}")
        self._expire()
        pending = self._pending.get(state)
        if pending is None or pending.user_id != user_id:
            raise GoogleAuthError("this address does not belong to a running connection attempt; start again")
        code = (query.get("code") or [""])[0]
        if not code:
            raise GoogleAuthError("no code in the address; paste the whole address from the browser's address bar")
        del self._pending[state]
        client_id, client_secret = self.client()
        try:
            resp = requests.post(TOKEN_URL, timeout=TIMEOUT, data={
                "code": code, "client_id": client_id, "client_secret": client_secret,
                "redirect_uri": REDIRECT_URI, "grant_type": "authorization_code", "code_verifier": pending.verifier})
        except requests.RequestException as exc:
            raise GoogleAuthError(f"Google unreachable: {exc}") from None
        body = resp.json() if resp.content else {}
        if resp.status_code != 200:
            raise GoogleAuthError(f"Google refused the code: {body.get('error_description') or body.get('error')}")
        granted = set(body.get("scope", "").split())
        if granted != set(pending.scopes):
            raise GoogleAuthError(f"refusing to save: Google granted {sorted(granted)}, expected exactly "
                                  f"{sorted(pending.scopes)} (tick every box on the consent page)")
        if not body.get("refresh_token"):
            raise GoogleAuthError("refusing to save: no refresh token (remove the app's access in "
                                  "myaccount.google.com → Security → Third-party access, then retry)")
        signed_in = _id_token_email(body.get("id_token")) or self._account_of(body["access_token"], granted)
        if not signed_in:
            raise GoogleAuthError("refusing to save: could not check which account signed in; try again")
        if pending.email and not _same_address(signed_in, pending.email):
            raise GoogleAuthError(f"refusing to save: signed in as {signed_in}, but the connection is "
                                  f"for {pending.email}")
        return pending, json.dumps({"refresh_token": body["refresh_token"], "scopes": sorted(granted),
                                    "email": signed_in or pending.email})

    @staticmethod
    def _account_of(access_token: str, scopes: set[str]) -> str | None:
        """Which mailbox / calendar owner the token belongs to (from the API the scope opens)."""
        headers = {"Authorization": f"Bearer {access_token}"}
        try:
            if GMAIL_SCOPE in scopes:
                r = requests.get("https://gmail.googleapis.com/gmail/v1/users/me/profile", headers=headers,
                                 timeout=TIMEOUT)
                return r.json().get("emailAddress") if r.ok else None
            if CALENDAR_SCOPE in scopes:
                # calendarList (calendarlist.readonly), not calendars/primary: calendar.events does not
                # cover calendar metadata, so that one answers 403. The primary calendar's id is the address.
                r = requests.get("https://www.googleapis.com/calendar/v3/users/me/calendarList/primary",
                                 headers=headers, timeout=TIMEOUT)
                return r.json().get("id") if r.ok else None
        except requests.RequestException:
            return None
        return None


class GoogleBearerAuth(httpx2.Auth):
    """Remote MCP servers of Google (gmailmcp.googleapis.com, ...): the stored refresh
    token as a Bearer access token, refreshed when it expires or on a 401. The
    refresh is blocking (google-auth), so it runs in a thread, over TCP only."""

    def __init__(self, info: str):
        from google.oauth2.credentials import Credentials
        self.creds = Credentials.from_authorized_user_info(json.loads(info))
        self._lock = asyncio.Lock()

    async def _refresh(self, force: bool = False) -> None:
        from google.auth.exceptions import RefreshError
        from google.auth.transport.requests import Request
        async with self._lock:
            if not force and self.creds.valid:
                return
            try:
                await asyncio.to_thread(self.creds.refresh, Request(session=without_http3(requests.Session())))
            except RefreshError as exc:
                raise GoogleAuthError(f"Google refused the stored sign-in ({exc}); connect it again") from None

    async def async_auth_flow(self, request):
        await self._refresh()
        request.headers["Authorization"] = f"Bearer {self.creds.token}"
        response = yield request
        if response.status_code == 401:
            await self._refresh(force=True)
            request.headers["Authorization"] = f"Bearer {self.creds.token}"
            yield request

    def sync_auth_flow(self, request):
        raise RuntimeError("GoogleBearerAuth is async only")
