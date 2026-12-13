"""provide a bounded read-only CalDAV transport for the calendar tools
issue only PROPFIND and REPORT, and return raw calendar data for calendar_parser
"""

from __future__ import annotations

import base64
import re
import ssl
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from functools import lru_cache
from http.client import HTTPException, HTTPSConnection
from threading import BoundedSemaphore
from typing import Literal, Protocol
from urllib.parse import unquote, urljoin, urlsplit
from xml.etree import ElementTree
from xml.sax.saxutils import escape

from .config import CalendarSettings, Settings
from .errors import (
    CalendarAuthenticationError,
    CalendarConnectionError,
    CalendarNotAllowedError,
    EventNotFoundError,
)

DAV = "{DAV:}"
CALDAV = "{urn:ietf:params:xml:ns:caldav}"
MAX_REDIRECTS = 3


class DavResponse(Protocol):
    """describe the HTTP response surface used by the client"""

    status: int

    def getheader(self, name: str) -> str | None:
        """read one response header"""
        ...

    def read(self, amt: int) -> bytes:
        """read at most the requested number of body bytes"""
        ...


class DavConnection(Protocol):
    """describe the HTTP connection surface used by the client"""

    def request(self, method: str, url: str, body: bytes, headers: dict[str, str]) -> None:
        """send one request on this connection"""
        ...

    def getresponse(self) -> DavResponse:
        """read the status and headers for the last request"""
        ...

    def close(self) -> None:
        """close the underlying socket"""
        ...


ConnectionFactory = Callable[[str, int, int], DavConnection]


@dataclass(frozen=True, slots=True)
class CalendarInfo:
    """identify one allowed calendar collection and its private server address"""

    id: str
    name: str
    url: str


@dataclass(frozen=True, slots=True)
class EventResource:
    """hold one stored event, including its recurrence exceptions, as raw iCalendar text"""

    id: str
    data: str


class CalDavClient:
    """manage one bounded session limited to discovering calendars and reading events"""

    def __init__(
        self, settings: Settings, connection_factory: ConnectionFactory | None = None
    ) -> None:
        """bind validated settings and a testable connection factory to this session"""
        if settings.calendar is None:
            raise CalendarConnectionError("calendar access is not configured")
        self._settings: CalendarSettings = settings.calendar
        self._timeout = settings.limits.timeout_seconds
        self._connection_factory = connection_factory or _open_connection
        self._connections: dict[tuple[str, int], DavConnection] = {}
        self._remaining = self._settings.max_response_bytes
        self._gate = _operation_gate(settings.limits.max_concurrent_operations)

    def __enter__(self) -> CalDavClient:
        """acquire an operation slot; connections open on first use"""
        if not self._gate.acquire(timeout=self._timeout):
            raise CalendarConnectionError("calendar operation limit reached; retry later")
        return self

    def __exit__(self, *_: object) -> None:
        """close every connection and release the operation slot"""
        try:
            for connection in self._connections.values():
                connection.close()
        finally:
            self._connections.clear()
            self._gate.release()

    def list_calendars(self) -> tuple[CalendarInfo, ...]:
        """discover event calendars and return only those on the configured allowlist"""
        principal = self._discover(self._settings.url, f"{DAV}current-user-principal")
        home = self._discover(principal, f"{CALDAV}calendar-home-set")
        url, root = self._request(
            "PROPFIND",
            home,
            "<D:propfind xmlns:D='DAV:' xmlns:C='urn:ietf:params:xml:ns:caldav'><D:prop>"
            "<D:displayname/><D:resourcetype/><C:supported-calendar-component-set/>"
            "</D:prop></D:propfind>",
            depth="1",
        )
        allowed = self._settings.allowed_calendars
        calendars: dict[str, CalendarInfo] = {}
        for href, prop in _properties(root):
            if prop.find(f"{DAV}resourcetype/{CALDAV}calendar") is None:
                continue
            # reminder lists are also calendar collections, but hold no events
            components = prop.find(f"{CALDAV}supported-calendar-component-set")
            if components is not None and len(components):
                if "VEVENT" not in {item.get("name", "").upper() for item in components}:
                    continue
            calendar_id = _last_segment(href)
            name = (prop.findtext(f"{DAV}displayname") or "").strip() or unquote(calendar_id)
            if "*" in allowed or name in allowed or calendar_id in allowed:
                address = self._checked(urljoin(url, href)).rstrip("/") + "/"
                calendars.setdefault(calendar_id, CalendarInfo(calendar_id, name, address))
        return tuple(calendars.values())

    def get_calendar(self, calendar_id: str) -> CalendarInfo:
        """resolve an identifier through the allowlist so callers cannot supply an address"""
        for calendar in self.list_calendars():
            if calendar.id == calendar_id:
                return calendar
        raise CalendarNotAllowedError("calendar was not found or is not allowed")

    def fetch_events(
        self, calendar: CalendarInfo, start: datetime, end: datetime
    ) -> tuple[EventResource, ...]:
        """fetch stored events that the server reports as overlapping an aware time range"""
        _, root = self._request(
            "REPORT",
            calendar.url,
            "<C:calendar-query xmlns:D='DAV:' xmlns:C='urn:ietf:params:xml:ns:caldav'>"
            "<D:prop><C:calendar-data/></D:prop><C:filter><C:comp-filter name='VCALENDAR'>"
            f"<C:comp-filter name='VEVENT'><C:time-range start='{_utc(start)}' end='{_utc(end)}'/>"
            "</C:comp-filter></C:comp-filter></C:filter></C:calendar-query>",
            depth="1",
        )
        return _events(root)

    def fetch_event(self, calendar: CalendarInfo, event_id: str) -> EventResource:
        """fetch one stored event by the resource name returned from fetch_events"""
        # keep the name inside this calendar: one encoded path segment and nothing else
        if (
            not re.fullmatch(r"[A-Za-z0-9%._~!$&'()*+,;=:@-]{1,1024}", event_id)
            or re.search(r"[/\\]", unquote(event_id))
            or unquote(event_id) in (".", "..")
        ):
            raise EventNotFoundError("event was not found")
        href = urlsplit(calendar.url).path + event_id
        _, root = self._request(
            "REPORT",
            calendar.url,
            "<C:calendar-multiget xmlns:D='DAV:' xmlns:C='urn:ietf:params:xml:ns:caldav'>"
            f"<D:prop><C:calendar-data/></D:prop><D:href>{escape(href)}</D:href>"
            "</C:calendar-multiget>",
            depth="1",
        )
        events = _events(root)
        if len(events) != 1:
            raise EventNotFoundError("event was not found")
        return events[0]

    def _discover(self, url: str, name: str) -> str:
        """follow one standard discovery property to its address"""
        namespace, _, local = name[1:].partition("}")
        final, root = self._request(
            "PROPFIND",
            url,
            f"<D:propfind xmlns:D='DAV:'><D:prop><X:{local} xmlns:X='{namespace}'/>"
            "</D:prop></D:propfind>",
            depth="0",
        )
        for _, prop in _properties(root):
            href = (prop.findtext(f"{name}/{DAV}href") or "").strip()
            if href:
                return self._checked(urljoin(final, href))
        raise CalendarConnectionError("calendar discovery failed; check CALDAV_URL")

    def _checked(self, url: str) -> str:
        """allow credentials to reach only the configured host or its iCloud partitions"""
        try:
            target, configured = urlsplit(url), urlsplit(self._settings.url)
            host, port = target.hostname or "", target.port or 443
            same = (host, port) == (configured.hostname, configured.port or 443)
            partition = (
                configured.hostname == "caldav.icloud.com"
                and port == 443
                and re.fullmatch(r"p[0-9]+-caldav\.icloud\.com", host) is not None
            )
        except ValueError:
            raise CalendarConnectionError("calendar server returned an invalid address") from None
        if (
            target.scheme != "https"
            or target.username
            or target.password
            or not (same or partition)
            or not all(32 < ord(c) < 127 for c in url)
        ):
            raise CalendarConnectionError("calendar server referred to an untrusted address")
        return url

    def _request(
        self, method: Literal["PROPFIND", "REPORT"], url: str, body: str, *, depth: str
    ) -> tuple[str, ElementTree.Element]:
        """send one read-only request and return its final address and parsed multistatus"""
        credentials = f"{self._settings.username}:{self._settings.password}".encode()
        headers = {
            "Authorization": "Basic " + base64.b64encode(credentials).decode("ascii"),
            "Content-Type": "application/xml; charset=utf-8",
            "Depth": depth,
            "User-Agent": "kays-mail-mcp",
        }
        for _ in range(MAX_REDIRECTS + 1):
            target = urlsplit(self._checked(url))
            key = (target.hostname or "", target.port or 443)
            try:
                if key not in self._connections:
                    self._connections[key] = self._connection_factory(*key, self._timeout)
                connection = self._connections[key]
                path = (target.path or "/") + (f"?{target.query}" if target.query else "")
                connection.request(method, path, body.encode("utf-8"), headers)
                response = connection.getresponse()
                # one budget covers the whole operation, however many calendars it reads
                data = response.read(self._remaining + 1)
            except (OSError, HTTPException):
                raise CalendarConnectionError("verified CalDAV connection failed") from None
            if len(data) > self._remaining:
                raise ValueError("calendar response exceeds the size limit; use a shorter range")
            self._remaining -= len(data)
            if response.status in (301, 302, 307, 308):
                url = urljoin(url, response.getheader("Location") or "")
                continue
            if response.status in (401, 403):
                raise CalendarAuthenticationError("CalDAV access was rejected")
            if response.status != 207:
                raise CalendarConnectionError("calendar server returned an unexpected response")
            return url, _parse_xml(data)
        raise CalendarConnectionError("calendar server redirected too many times")


def _open_connection(host: str, port: int, timeout: int) -> DavConnection:
    """open a certificate-verified connection that ignores proxy environment variables"""
    return HTTPSConnection(host, port, timeout=timeout, context=ssl.create_default_context())


@lru_cache(maxsize=8)
def _operation_gate(maximum: int) -> BoundedSemaphore:
    """reuse one process-wide semaphore, separate from the IMAP operation limit"""
    return BoundedSemaphore(maximum)


def _parse_xml(data: bytes) -> ElementTree.Element:
    """parse a server document, refusing the declarations used for entity expansion"""
    if b"<!DOCTYPE" in data or b"<!ENTITY" in data:
        raise CalendarConnectionError("calendar server returned an unsupported document")
    try:
        return ElementTree.fromstring(data)
    except (ElementTree.ParseError, ValueError, LookupError):
        raise CalendarConnectionError("calendar server returned an invalid document") from None


def _properties(root: ElementTree.Element) -> list[tuple[str, ElementTree.Element]]:
    """pair each resource address with the properties the server returned successfully"""
    return [
        (href, prop)
        for response in root.iter(f"{DAV}response")
        if (href := (response.findtext(f"{DAV}href") or "").strip())
        for propstat in response.iter(f"{DAV}propstat")
        if " 200" in (propstat.findtext(f"{DAV}status") or "")
        and (prop := propstat.find(f"{DAV}prop")) is not None
    ]


def _events(root: ElementTree.Element) -> tuple[EventResource, ...]:
    """collect returned calendar data keyed by its resource name"""
    return tuple(
        EventResource(_last_segment(href), data)
        for href, prop in _properties(root)
        if (data := prop.findtext(f"{CALDAV}calendar-data"))
    )


def _last_segment(href: str) -> str:
    """reduce an address to its still-encoded resource name"""
    return urlsplit(href).path.rstrip("/").rsplit("/", 1)[-1]


def _utc(value: datetime) -> str:
    """format an aware time as the UTC form required by CalDAV time ranges"""
    return value.astimezone(UTC).strftime("%Y%m%dT%H%M%SZ")
