"""Google for one user: their own OAuth client and one sign-in for all their Google connections.

Google's quick setup for personal use creates an OAuth client that works only
for its owner's account, so every user brings their own (Accounts page, user
secrets `google_client_id` / `google_client_secret`). "Connect with Google"
asks once for the scopes of every Google catalog entry (remote entries with
`oauth.provider: google`, i.e. Google's MCP servers) plus openid + email. The
result is the user secret `google_token`: {"refresh_token", "scopes", "email"}.
A Google connection runs when its entry's scopes were granted; the client id
and secret are combined with the token when it is built (token_info), so a new
client secret does not end the sign-in.

  1. start(): Google's consent page (PKCE, offline access, a one-time `state`)
  2. Google sends the browser to <GATEWAY_PUBLIC_URL>/oauth/google/callback.
     The browser comes from Google, so the SameSite=Strict session cookie is not
     sent; the unguessable `state`, bound to the user who started, identifies
     the attempt (once).
  3. callback(): exchanges the code. Saved only if Google granted no more than
     was asked (a user may untick a box; the connections needing it then say
     so), returned a refresh token, and named the account in the id_token.
"""
from __future__ import annotations

import asyncio
import base64
import hashlib
import json
import secrets
import time
from dataclasses import dataclass, field
from urllib.parse import urlencode

import httpx2
import requests

from ..http import without_http3

AUTH_URL = "https://accounts.google.com/o/oauth2/v2/auth"
TOKEN_URL = "https://oauth2.googleapis.com/token"
CALLBACK_PATH = "/oauth/google/callback"
DOCS_URL = "https://developers.google.com/workspace/guides/configure-mcp-servers#quick-setup"
PENDING_TTL = 15 * 60
TIMEOUT = 20

CLIENT_ID = "google_client_id"
CLIENT_SECRET = "google_client_secret"
TOKEN = "google_token"
# The address of the signed-in account, from the id_token: no REST call needed.
IDENTITY_SCOPES = ("openid", "https://www.googleapis.com/auth/userinfo.email")


class GoogleAuthError(RuntimeError):
    """Shown to the user as is. `user_id`: whose attempt failed, when known (for the audit log)."""

    def __init__(self, message: str, user_id: int | None = None):
        super().__init__(message)
        self.user_id = user_id


@dataclass
class Pending:
    user_id: int
    scopes: list[str]
    verifier: str
    created: float = field(default_factory=time.monotonic)


def _id_token_email(id_token: str | None) -> str | None:
    """The verified address from the OpenID id_token. It came straight from Google's
    token endpoint over TLS, so its signature need not be checked (OpenID Connect Core 3.1.3.7)."""
    if not id_token or id_token.count(".") != 2:
        return None
    payload = id_token.split(".")[1]
    try:
        claims = json.loads(base64.urlsafe_b64decode(payload + "=" * (-len(payload) % 4)))
    except ValueError:
        return None
    return claims.get("email") if claims.get("email_verified") else None


class GoogleOAuth:
    def __init__(self, secrets_store, public_url: str):
        self.secrets = secrets_store
        self.redirect_uri = f"{public_url}{CALLBACK_PATH}"
        self.origin = public_url
        self._pending: dict[str, Pending] = {}

    # ------------------------------------------------------------ per user
    def client(self, user_id: int) -> tuple[str, str]:
        cid = self.secrets.get_user(user_id, CLIENT_ID)
        secret = self.secrets.get_user(user_id, CLIENT_SECRET)
        if not cid or not secret:
            raise GoogleAuthError("set up your Google OAuth client first (Accounts → Google)", user_id)
        return cid, secret

    def signed_in(self, user_id: int) -> dict | None:
        """The stored sign-in without its refresh token: {"scopes", "email"}, or None."""
        raw = self.secrets.get_user(user_id, TOKEN)
        if not raw:
            return None
        data = json.loads(raw)
        return {"scopes": data.get("scopes", []), "email": data.get("email", "")}

    def token_info(self, user_id: int) -> str | None:
        """The JSON google-auth's Credentials.from_authorized_user_info expects: the user's
        sign-in plus their current client. None while either is missing."""
        raw = self.secrets.get_user(user_id, TOKEN)
        try:
            client_id, client_secret = self.client(user_id)
        except GoogleAuthError:
            return None
        if not raw:
            return None
        data = json.loads(raw)
        return json.dumps({"type": "authorized_user", "client_id": client_id, "client_secret": client_secret,
                           "refresh_token": data["refresh_token"], "scopes": data.get("scopes"),
                           "token_uri": TOKEN_URL})

    # ---------------------------------------------------------------- flow
    def _expire(self) -> None:
        now = time.monotonic()
        self._pending = {k: p for k, p in self._pending.items() if now - p.created < PENDING_TTL}

    def start(self, user_id: int, scopes: list[str]) -> str:
        """The consent URL asking for `scopes` (plus the identity scopes)."""
        client_id, _ = self.client(user_id)
        self._expire()
        wanted = sorted(set(scopes) | set(IDENTITY_SCOPES))
        state = secrets.token_urlsafe(24)
        verifier = secrets.token_urlsafe(64)
        challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).decode().rstrip("=")
        self._pending[state] = Pending(user_id, wanted, verifier)
        params = {"client_id": client_id, "redirect_uri": self.redirect_uri, "response_type": "code",
                  "scope": " ".join(wanted), "access_type": "offline", "prompt": "consent",
                  "state": state, "code_challenge": challenge, "code_challenge_method": "S256"}
        return f"{AUTH_URL}?{urlencode(params)}"

    def callback(self, query: dict[str, str]) -> tuple[Pending, str]:
        """Google's redirect; returns (pending, the token JSON to store as the user's `google_token`)."""
        state = query.get("state", "")
        self._expire()
        pending = self._pending.pop(state, None) if state else None   # one attempt per state
        if pending is None:
            if query.get("error"):
                raise GoogleAuthError(f"Google refused: {query['error']}")
            raise GoogleAuthError("this sign-in is unknown or expired; start again from your account page")
        try:
            return pending, self._exchange(query, pending)
        except GoogleAuthError as exc:
            exc.user_id = pending.user_id
            raise

    def _exchange(self, query: dict[str, str], pending: Pending) -> str:
        if query.get("error"):
            raise GoogleAuthError(f"Google refused: {query['error']}")
        if not query.get("code"):
            raise GoogleAuthError("Google sent no code; start again")
        client_id, client_secret = self.client(pending.user_id)
        try:
            resp = requests.post(TOKEN_URL, timeout=TIMEOUT, data={
                "code": query["code"], "client_id": client_id, "client_secret": client_secret,
                "redirect_uri": self.redirect_uri, "grant_type": "authorization_code",
                "code_verifier": pending.verifier})
        except requests.RequestException as exc:
            raise GoogleAuthError(f"Google unreachable: {exc}") from None
        body = resp.json() if resp.content else {}
        if resp.status_code != 200:
            raise GoogleAuthError(f"Google refused the code: {body.get('error_description') or body.get('error')}")
        granted = set(body.get("scope", "").split())
        if granted - set(pending.scopes):
            raise GoogleAuthError(f"refusing to save: Google granted more than asked: "
                                  f"{sorted(granted - set(pending.scopes))}")
        if not set(IDENTITY_SCOPES) <= granted:
            raise GoogleAuthError("refusing to save: allow access to your email address, so the gateway "
                                  "can tell which account signed in")
        if not body.get("refresh_token"):
            raise GoogleAuthError("refusing to save: no refresh token (remove the app's access in "
                                  "myaccount.google.com → Security → Third-party access, then retry)")
        email = _id_token_email(body.get("id_token"))
        if not email:
            raise GoogleAuthError("refusing to save: Google did not say which account signed in; try again")
        return json.dumps({"refresh_token": body["refresh_token"], "scopes": sorted(granted), "email": email})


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
                raise GoogleAuthError(f"Google refused the stored sign-in ({exc}); connect Google again "
                                      f"on your account page") from None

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
