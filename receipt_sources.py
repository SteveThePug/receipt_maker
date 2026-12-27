"""Fetching and parsing what scheduled receipts read: calendars (ICS), feeds and JSON."""

from __future__ import annotations

import datetime as dt
import html
import ipaddress
import json
import os
import re
import socket
import threading
import time
from dataclasses import dataclass
from zoneinfo import ZoneInfo

import requests
from requests.adapters import HTTPAdapter
from urllib3.connection import HTTPConnection, HTTPSConnection
from urllib3.connectionpool import HTTPConnectionPool, HTTPSConnectionPool
from urllib3.exceptions import ConnectTimeoutError, NewConnectionError
from urllib3.util.connection import create_connection

import receipt

MAX_SOURCE_BYTES = 5 * 1024 * 1024
USER_AGENT = "stpreceipt/1.0 (thermal receipt printer)"
CALENDAR_MAX_AGE = 15 * 60  # seconds an ICS download is reused
FEED_MAX_AGE = 10 * 60
ALLOW_HOSTS_ENV = "RECEIPT_ALLOW_HOSTS"  # comma-separated private hosts that may be read


class SourceError(Exception):
    """A calendar or feed couldn't be downloaded or read."""


@dataclass(frozen=True)
class Event:
    uid: str
    title: str
    start: dt.datetime  # aware, in the settings timezone; midnight for all-day events
    end: dt.datetime
    all_day: bool
    location: str = ""
    description: str = ""

    @property
    def key(self) -> str:
        """Identifies one occurrence of a (possibly recurring) event."""
        return f"{self.uid}|{self.start.isoformat()}"


@dataclass(frozen=True)
class Item:
    id: str
    title: str
    link: str = ""
    summary: str = ""
    source: str = ""


class SourceCache:
    """Downloads by URL, reused for max_age seconds so previews and ticks don't refetch."""

    def __init__(self):
        self._lock = threading.Lock()
        self._entries: dict[str, tuple[float, bytes]] = {}

    def get(self, url: str, max_age: float) -> bytes:
        with self._lock:
            entry = self._entries.get(url)
        if entry and time.monotonic() - entry[0] < max_age:
            return entry[1]
        data = fetch(url)
        with self._lock:
            self._entries[url] = (time.monotonic(), data)
        return data

    def forget(self, url: str) -> None:
        with self._lock:
            self._entries.pop(url, None)


def _is_public(address: str) -> bool:
    ip = ipaddress.ip_address(address)
    ip = getattr(ip, "ipv4_mapped", None) or ip
    return ip.is_global and not ip.is_multicast  # is_global excludes Tailscale's 100.64.0.0/10


def _allowed_hosts() -> set[str]:
    return {h.strip().lower() for h in os.environ.get(ALLOW_HOSTS_ENV, "").split(",") if h.strip()}


class _PublicOnly:
    """Connects to public addresses only, so a feed URL can't read this machine or its networks.

    The check is on the address connected to, so redirects and changing DNS answers are covered.
    """

    def _new_conn(self) -> socket.socket:
        try:
            found = socket.getaddrinfo(self.host, self.port, type=socket.SOCK_STREAM)
        except (OSError, UnicodeError) as e:
            raise NewConnectionError(self, f"couldn't look up {self.host}: {e}") from e
        addresses = [sockaddr[0] for *_, sockaddr in found]
        if self.host.lower() not in _allowed_hosts():
            addresses = [a for a in addresses if _is_public(a)]
            if not addresses:
                raise SourceError(f"{self.host} is on a private network; to allow it, add it to "
                                  f"{ALLOW_HOSTS_ENV} on the printer's machine")
        error: OSError | None = None
        for address in addresses:
            try:
                return create_connection((address, self.port), self.timeout,
                                         source_address=self.source_address,
                                         socket_options=self.socket_options)
            except OSError as e:
                error = e
        if isinstance(error, socket.timeout):
            raise ConnectTimeoutError(self, f"{self.host} timed out") from error
        raise NewConnectionError(self, f"couldn't connect to {self.host}: {error}") from error


class _PublicHTTPConnection(_PublicOnly, HTTPConnection):
    pass


class _PublicHTTPSConnection(_PublicOnly, HTTPSConnection):
    pass


class _PublicHTTPPool(HTTPConnectionPool):
    ConnectionCls = _PublicHTTPConnection


class _PublicHTTPSPool(HTTPSConnectionPool):
    ConnectionCls = _PublicHTTPSConnection


class _PublicAdapter(HTTPAdapter):
    def init_poolmanager(self, *args, **kwargs) -> None:
        super().init_poolmanager(*args, **kwargs)
        self.poolmanager.pool_classes_by_scheme = {
            "http": _PublicHTTPPool, "https": _PublicHTTPSPool,
        }


def _public_session() -> requests.Session:
    session = requests.Session()
    session.trust_env = False  # a proxy from the environment would connect for us, unchecked
    session.mount("http://", _PublicAdapter())
    session.mount("https://", _PublicAdapter())
    return session


def fetch(url: str) -> bytes:
    try:
        with _public_session() as session:
            data = receipt.fetch_capped(url, MAX_SOURCE_BYTES, headers={"User-Agent": USER_AGENT},
                                        session=session)
    except requests.RequestException as e:
        raise SourceError(_short_error(e)) from e
    if data is None:
        raise SourceError(f"over the {MAX_SOURCE_BYTES // 1024 // 1024} MB limit")
    return data


def _short_error(e: requests.RequestException) -> str:
    response = getattr(e, "response", None)
    if response is not None and response.status_code:
        return f"HTTP {response.status_code}"
    if isinstance(e, requests.Timeout):
        return "timed out"
    if isinstance(e, requests.ConnectionError):
        return "couldn't connect"
    return type(e).__name__


def _local(value: dt.date | dt.datetime, tz: ZoneInfo) -> tuple[dt.datetime, bool]:
    """An ICS start/end as an aware local datetime, and whether it was a whole day."""
    if not isinstance(value, dt.datetime):
        return dt.datetime.combine(value, dt.time(), tz), True
    if value.tzinfo is None:  # "floating" time: the calendar's local time
        return value.replace(tzinfo=tz), False
    return value.astimezone(tz), False


def parse_events(data: bytes, start: dt.datetime, end: dt.datetime, tz: ZoneInfo) -> list[Event]:
    """Occurrences overlapping [start, end), recurring events expanded, sorted by start."""
    import icalendar
    import recurring_ical_events

    try:
        calendar = icalendar.Calendar.from_ical(data)
        occurrences = recurring_ical_events.of(calendar, skip_bad_series=True).between(start, end)
    except Exception as e:  # icalendar raises ValueError, KeyError and its own errors
        raise SourceError(f"not a readable calendar ({type(e).__name__})") from e
    events = []
    for component in occurrences:
        if str(component.get("STATUS", "")).upper() == "CANCELLED":
            continue
        raw_start = component.get("DTSTART")
        if raw_start is None:
            continue
        event_start, all_day = _local(raw_start.dt, tz)
        raw_end = component.get("DTEND")
        event_end = _local(raw_end.dt, tz)[0] if raw_end is not None else event_start
        events.append(
            Event(
                uid=str(component.get("UID", "")) or f"{component.get('SUMMARY', '')}",
                title=str(component.get("SUMMARY", "")).strip() or "(no title)",
                start=event_start,
                end=event_end,
                all_day=all_day,
                location=str(component.get("LOCATION", "")).strip(),
                description=str(component.get("DESCRIPTION", "")).strip(),
            )
        )
    events.sort(key=lambda e: (e.start, not e.all_day, e.title))
    return events


def parse_items(data: bytes, source: str = "") -> list[Item]:
    """Feed entries, newest first as the feed lists them."""
    import feedparser

    feed = feedparser.parse(data)
    if feed.bozo and not feed.entries:
        raise SourceError("not a readable RSS/Atom feed")
    items = []
    for entry in feed.entries:
        title = " ".join(str(entry.get("title", "")).split()) or "(untitled)"
        link = str(entry.get("link", ""))
        items.append(
            Item(
                id=str(entry.get("id") or link or title),
                title=title,
                link=link,
                summary=_plain(str(entry.get("summary", ""))),
                source=source or str(feed.feed.get("title", "")),
            )
        )
    return items


def _plain(markup: str) -> str:
    """Feed summaries are HTML; the printer wants text."""
    return " ".join(html.unescape(re.sub(r"<[^>]+>", " ", markup)).split())


def json_value(data: bytes, path: str):
    """The value at a dotted path ("data.items.0.price") in a JSON document."""
    try:
        value = json.loads(data)
    except ValueError as e:
        raise SourceError("not valid JSON") from e
    for part in (p for p in path.split(".") if p):
        if isinstance(value, list) and part.lstrip("-").isdigit():
            index = int(part)
            if not -len(value) <= index < len(value):
                raise SourceError(f"{path}: index {index} is out of range")
            value = value[index]
        elif isinstance(value, dict) and part in value:
            value = value[part]
        else:
            raise SourceError(f"{path}: no {part!r} there")
    if isinstance(value, (dict, list)):
        raise SourceError(f"{path} is a {type(value).__name__}, not a single value")
    return value
