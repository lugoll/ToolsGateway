"""A subscribed ICS feed (webcal:// or https://): one read-only calendar.

The feed is fetched over HTTP and kept in memory for CACHE_SECONDS, then
revalidated with ETag / Last-Modified, so a busy agent costs the feed's host
one request per quarter hour and the Pi no disk writes. Recurring events are
expanded per occurrence. Event ids are "feed|<uid>" plus "|<recurrence-id>"
for one occurrence, like the CalDAV backend's.

The feed URL often carries an access token, so it is a secret: it never
appears in an error, a log line or a tool result; errors name the host only.
"""
from __future__ import annotations

import threading
import time
from datetime import datetime, timedelta
from urllib.parse import urlsplit

import recurring_ical_events
import requests
from icalendar import Calendar as ICalendar

from .config import CalAccount
from .model import CalendarError, aware, iso, parse_moment, vevent_to_event, zone

CALENDAR_KEY = "feed"
CACHE_SECONDS = 15 * 60
MAX_BYTES = 10 * 1024 * 1024
USER_AGENT = "tools-gateway (calendar subscription)"


def feed_url(raw: str) -> str:
    """webcal:// is https:// in disguise; anything but http(s) is refused."""
    url = str(raw or "").strip()
    scheme, _, rest = url.partition("://")
    scheme = scheme.lower()
    if scheme in ("webcal", "webcals"):
        url = "https://" + rest
    elif scheme not in ("http", "https"):
        raise CalendarError("the feed address must start with webcal://, https:// or http://")
    if not urlsplit(url).hostname:
        raise CalendarError("the feed address has no host")
    return url


class IcsBackend:
    def __init__(self, account: CalAccount, timeout: float):
        self.acc = account
        self.timeout = timeout
        self.tz = zone(account.timezone)
        self._lock = threading.Lock()
        self._cal: ICalendar | None = None
        self._fetched = 0.0
        self._validators: dict[str, str] = {}

    @property
    def _host(self) -> str:
        try:
            return urlsplit(feed_url(self.acc.url)).hostname or "the feed"
        except CalendarError:
            return "the feed"

    # -------------------------------------------------------------- plumbing
    def _download(self, url: str) -> tuple[bytes, dict[str, str]] | None:
        """The feed's body and cache validators, or None when the server says it has not changed."""
        headers = {"User-Agent": USER_AGENT, "Accept": "text/calendar, */*;q=0.5"}
        if self._cal is not None:
            if "etag" in self._validators:
                headers["If-None-Match"] = self._validators["etag"]
            if "last-modified" in self._validators:
                headers["If-Modified-Since"] = self._validators["last-modified"]
        try:
            with requests.get(url, headers=headers, timeout=self.timeout, stream=True) as resp:
                if resp.status_code == 304 and self._cal is not None:
                    return None
                if resp.status_code in (401, 403):
                    raise CalendarError(f"{self._host} refused the feed ({resp.status_code}); "
                                        "the subscription link may have expired")
                if resp.status_code == 404:
                    raise CalendarError(f"{self._host} has no such feed (404); check the subscription link")
                if resp.status_code >= 400:
                    raise CalendarError(f"{self._host} answered {resp.status_code}")
                body = bytearray()
                for chunk in resp.iter_content(64 * 1024):
                    body += chunk
                    if len(body) > MAX_BYTES:
                        raise CalendarError(f"the feed from {self._host} is larger than "
                                            f"{MAX_BYTES // (1024 * 1024)} MB")
                validators = {k: resp.headers[k] for k in ("etag", "last-modified") if resp.headers.get(k)}
                return bytes(body), validators
        except CalendarError:
            raise
        except requests.Timeout:
            raise CalendarError(f"{self._host} did not answer in time") from None
        except requests.RequestException as exc:   # the message would contain the secret URL
            raise CalendarError(f"cannot reach {self._host}: {type(exc).__name__}") from None

    def _calendar(self) -> ICalendar:
        with self._lock:
            if self._cal is not None and time.monotonic() - self._fetched < CACHE_SECONDS:
                return self._cal
            fresh = self._download(feed_url(self.acc.url))
            if fresh is not None:
                body, validators = fresh
                try:
                    cal = ICalendar.from_ical(body)
                except Exception:  # noqa: BLE001 - whatever the parser says, it is not a calendar
                    raise CalendarError(f"{self._host} did not send an iCalendar feed") from None
                if cal.name != "VCALENDAR":
                    raise CalendarError(f"{self._host} did not send an iCalendar feed")
                self._cal = cal
                self._validators = validators
            self._fetched = time.monotonic()
            return self._cal

    def _name(self, cal: ICalendar) -> str:
        return self.acc.default_calendar or str(cal.get("x-wr-calname") or "") or self.acc.label

    def _check_calendar(self, cal: ICalendar, calendar: str | None) -> None:
        if calendar and calendar not in (CALENDAR_KEY, self._name(cal)):
            raise CalendarError(f"calendar '{calendar}' not found; calendars: {self._name(cal)} ({CALENDAR_KEY})")

    def _occurrences(self, cal: ICalendar, start, end) -> list:
        """The events between start and end, one per occurrence. The expander stamps a
        RECURRENCE-ID on every event; only the occurrences of real series keep it."""
        series = {str(c.get("uid")) for c in cal.walk("VEVENT")
                  if any(c.get(k) is not None for k in ("rrule", "rdate", "recurrence-id"))}
        try:
            found = list(recurring_ical_events.of(cal, skip_bad_series=True).between(start, end))
        except Exception as exc:  # noqa: BLE001 - a broken feed is the feed's problem, said plainly
            raise CalendarError(f"cannot read the feed from {self._host}: {type(exc).__name__}") from None
        for comp in found:
            if str(comp.get("uid")) not in series:
                comp.pop("recurrence-id", None)
        return found

    # ---------------------------------------------------------------- reads
    def calendars(self) -> list[dict]:
        cal = self._calendar()
        return [{"id": CALENDAR_KEY, "name": self._name(cal), "read_only": True}]

    def events(self, start: datetime, end: datetime, calendar: str | None) -> list[dict]:
        cal = self._calendar()
        self._check_calendar(cal, calendar)
        return [vevent_to_event(c, CALENDAR_KEY, self.tz) for c in self._occurrences(cal, start, end)]

    def get(self, event_id: str) -> dict:
        parts = str(event_id).split("|")
        if len(parts) not in (2, 3) or parts[0] != CALENDAR_KEY or not parts[1]:
            raise CalendarError(f"'{event_id}' is not an event id of this account; use the id from list_events")
        uid, recurrence = parts[1], parts[2] if len(parts) == 3 else None
        cal = self._calendar()
        if recurrence is None:
            for comp in cal.walk("VEVENT"):
                if str(comp.get("uid")) == uid and comp.get("recurrence-id") is None:
                    return {**vevent_to_event(comp, CALENDAR_KEY, self.tz), "id": event_id}
        else:
            # The occurrence is found around its original start; a moved one may lie further away,
            # but its override carries the same RECURRENCE-ID and is checked first.
            for comp in cal.walk("VEVENT"):
                rid = comp.get("recurrence-id")
                if str(comp.get("uid")) == uid and rid is not None and iso(aware(rid.dt, self.tz)) == recurrence:
                    return {**vevent_to_event(comp, CALENDAR_KEY, self.tz), "id": event_id}
            try:
                at = parse_moment(recurrence, self.tz, "recurrence").value
            except CalendarError:
                raise CalendarError(f"event '{event_id}' not found") from None
            day = at.date() if isinstance(at, datetime) else at
            for comp in self._occurrences(cal, day - timedelta(days=1), day + timedelta(days=2)):
                event = vevent_to_event(comp, CALENDAR_KEY, self.tz)
                if event["id"] == event_id:
                    return event
        raise CalendarError(f"event '{event_id}' not found")

    # --------------------------------------------------------------- writes
    def _read_only(self, *_args) -> dict:
        raise CalendarError("this account is a read-only calendar subscription; "
                            "add the event to another calendar instead")

    create = update = delete = _read_only

