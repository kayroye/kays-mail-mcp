"""verify calendar discovery, retrieval boundaries, recurrence, and tool responses
drive the real client through a scripted CalDAV server so no account is contacted
"""

from __future__ import annotations

import asyncio
import re
from collections.abc import Callable
from typing import Any
from urllib.parse import unquote

import pytest

from imap_mcp.caldav_client import CalDavClient
from imap_mcp.calendar_parser import UnreadableEventError, expand
from imap_mcp.config import Settings, SettingsError, load_settings
from imap_mcp.errors import (
    CalendarAuthenticationError,
    CalendarConnectionError,
    CalendarNotAllowedError,
    EventNotFoundError,
)
from imap_mcp.server import create_server
from imap_mcp.tools.calendars import make_get_event, make_list_calendars, make_list_events

HOME = "https://p42-caldav.icloud.com/123/calendars/"


def settings(**overrides: str) -> Settings:
    """build settings with calendars enabled for an iCloud-style server"""
    return load_settings(
        {
            "IMAP_HOST": "imap.example.test",
            "IMAP_USERNAME": "mail-user",
            "IMAP_PASSWORD": "mail-secret",
            "IMAP_ALLOWED_MAILBOXES": "INBOX",
            "CALDAV_URL": "https://caldav.icloud.com",
            "CALDAV_ALLOWED_CALENDARS": "*",
            "CALDAV_TIMEZONE": "America/New_York",
            **overrides,
        }
    )


def event(*lines: str) -> str:
    """wrap event properties in a component"""
    return "\r\n".join(("BEGIN:VEVENT", "UID:synthetic", *lines, "END:VEVENT", ""))


def ics(*events: str) -> str:
    """wrap event components in one stored calendar resource"""
    return "BEGIN:VCALENDAR\r\nVERSION:2.0\r\nPRODID:test\r\n" + "".join(events) + "END:VCALENDAR"


def found(href: str, prop: str) -> str:
    """build one successful multistatus entry"""
    return (
        f"<response><href>{href}</href><propstat><prop>{prop}</prop>"
        "<status>HTTP/1.1 200 OK</status></propstat></response>"
    )


def multistatus(*responses: str) -> bytes:
    """build a multistatus document"""
    return (
        "<multistatus xmlns='DAV:' xmlns:C='urn:ietf:params:xml:ns:caldav'>"
        + "".join(responses)
        + "</multistatus>"
    ).encode()


def collection(name: str, title: str, component: str = "VEVENT") -> str:
    """build one calendar collection entry"""
    return found(
        f"/123/calendars/{name}/",
        f"<displayname>{title}</displayname><resourcetype><collection/><C:calendar/>"
        "</resourcetype><C:supported-calendar-component-set>"
        f"<C:comp name='{component}'/></C:supported-calendar-component-set>",
    )


class Response:
    """return one scripted status and body"""

    def __init__(self, status: int, body: bytes, location: str | None = None) -> None:
        self.status, self._body, self._location = status, body, location

    def getheader(self, name: str) -> str | None:
        return self._location if name == "Location" else None

    def read(self, amt: int) -> bytes:
        return self._body[:amt]


class FakeServer:
    """serve two calendars, a reminder list, and stored events across two hosts"""

    def __init__(self, events: dict[str, str] | None = None) -> None:
        self.events = events or {}
        self.home = HOME
        self.requests: list[tuple[str, str, str, str, dict[str, str]]] = []
        self.override: Callable[[str, str, str], Response | None] = lambda *_: None
        self.closed = 0

    def connect(self, host: str, port: int, timeout: int) -> FakeConnection:
        return FakeConnection(self, host)

    def client(self, configured: Settings) -> CalDavClient:
        return CalDavClient(configured, self.connect)

    def respond(self, host: str, path: str, body: str) -> Response:
        scripted = self.override(host, path, body)
        if scripted is not None:
            return scripted
        if "current-user-principal" in body:
            prop = "<current-user-principal><href>/123/principal/</href></current-user-principal>"
            return Response(207, multistatus(found("/", prop)))
        if "calendar-home-set" in body:
            prop = f"<C:calendar-home-set><href>{self.home}</href></C:calendar-home-set>"
            return Response(207, multistatus(found(path, prop)))
        if "propfind" in body:
            return Response(
                207,
                multistatus(
                    found(path, "<resourcetype><collection/></resourcetype>"),
                    collection("home", "Home"),
                    collection("work", "Work"),
                    collection("tasks", "Reminders", "VTODO"),
                ),
            )
        hrefs = re.findall(r"<D:href>.*/([^/]+)</D:href>", body)
        return Response(
            207,
            multistatus(
                *(
                    found(
                        f"{path}{name}",
                        "<C:calendar-data>" + data.replace("&", "&amp;") + "</C:calendar-data>",
                    )
                    for name, data in self.events.items()
                    if path.endswith("/home/") and (not hrefs or unquote(hrefs[0]) == unquote(name))
                )
            ),
        )


class FakeConnection:
    """record requests for one host"""

    def __init__(self, server: FakeServer, host: str) -> None:
        self._server, self._host = server, host
        self._response: Response | None = None

    def request(self, method: str, url: str, body: bytes, headers: dict[str, str]) -> None:
        self._server.requests.append((method, self._host, url, body.decode(), headers))
        self._response = self._server.respond(self._host, url, body.decode())

    def getresponse(self) -> Response:
        assert self._response is not None
        return self._response

    def close(self) -> None:
        self._server.closed += 1


WEEKLY = ics(
    event(
        "SUMMARY:Standup",
        "DTSTART;TZID=America/New_York:20260302T090000",
        "DURATION:PT30M",
        "RRULE:FREQ=WEEKLY",
        "EXDATE;TZID=America/New_York:20260316T090000",
    ),
    event(
        "SUMMARY:Standup moved",
        "RECURRENCE-ID;TZID=America/New_York:20260309T090000",
        "DTSTART;TZID=America/New_York:20260310T110000",
        "DURATION:PT30M",
    ),
)


def test_discovery_follows_icloud_partition_and_filters_reminders() -> None:
    """check discovery, event-only filtering, cleanup, and the read-only method set"""
    server = FakeServer()
    result = make_list_calendars(settings(), server.client)()
    assert result == {
        "calendars": [{"id": "home", "name": "Home"}, {"id": "work", "name": "Work"}],
        "timezone": "America/New_York",
    }
    assert [item[1] for item in server.requests] == [
        "caldav.icloud.com",
        "caldav.icloud.com",
        "p42-caldav.icloud.com",
    ]
    assert {item[0] for item in server.requests} <= {"PROPFIND", "REPORT"}
    assert server.closed == 2


def test_allowlist_hides_calendars_and_blocks_direct_access() -> None:
    """check a caller cannot list or read a calendar outside the configured names"""
    server = FakeServer({"a.ics": WEEKLY})
    configured = settings(CALDAV_ALLOWED_CALENDARS="Work")
    assert make_list_calendars(configured, server.client)()["calendars"] == [
        {"id": "work", "name": "Work"}
    ]
    with pytest.raises(CalendarNotAllowedError):
        make_list_events(configured, server.client)(calendar_id="home")
    with pytest.raises(CalendarNotAllowedError):
        make_get_event(configured, server.client)("home", "a.ics", "2026-03-02T09:00:00-05:00")
    assert not any(item[0] == "REPORT" for item in server.requests)


@pytest.mark.parametrize(
    "address",
    [
        "https://attacker.example/",
        "http://caldav.icloud.com/",
        "https://p42-caldav.icloud.com.attacker.example/",
        "https://evil.icloud.com/",
        "https://p42-caldav.icloud.com:8443/",
        "https://user@caldav.icloud.com/",
    ],
)
@pytest.mark.parametrize("redirect", [False, True])
def test_credentials_never_follow_an_untrusted_address(address: str, redirect: bool) -> None:
    """check neither discovery links nor redirects can send the password elsewhere"""
    server = FakeServer()
    server.home = address
    if redirect:
        server.override = lambda *_: Response(302, b"", address)
    with pytest.raises(CalendarConnectionError, match="untrusted"):
        make_list_calendars(settings(), server.client)()
    assert {item[1] for item in server.requests} == {"caldav.icloud.com"}


def test_partition_hosts_are_trusted_only_for_icloud() -> None:
    """check the iCloud exception does not widen other providers"""
    server = FakeServer()
    with pytest.raises(CalendarConnectionError, match="untrusted"):
        make_list_calendars(settings(CALDAV_URL="https://dav.example.test"), server.client)()


def test_redirect_loop_rejected_login_and_bad_documents_fail_safely() -> None:
    """check transport failures map to safe categories without credentials"""
    server = FakeServer()
    entity = b"<!DOCTYPE x [<!ENTITY a 'b'>]><multistatus xmlns='DAV:'/>"
    for response, error in (
        (Response(302, b"", "/again"), CalendarConnectionError),
        (Response(401, b""), CalendarAuthenticationError),
        (Response(500, b"mail-secret"), CalendarConnectionError),
        (Response(207, entity), CalendarConnectionError),
        (Response(207, b"<broken"), CalendarConnectionError),
    ):
        server.override = lambda *_, reply=response: reply
        with pytest.raises(error) as caught:
            make_list_calendars(settings(), server.client)()
        assert "mail-secret" not in str(caught.value)


def test_response_budget_covers_the_whole_operation() -> None:
    """check many individually acceptable responses cannot exceed the configured limit"""
    server = FakeServer()
    with pytest.raises(ValueError, match="size limit"):
        make_list_calendars(settings(CALDAV_MAX_RESPONSE_BYTES="900"), server.client)()
    assert len(server.requests) == 3


def test_recurring_events_expand_with_exceptions_across_daylight_saving() -> None:
    """check moved and removed occurrences and a constant local start time"""
    server = FakeServer({"a.ics": WEEKLY})
    result = make_list_events(settings(), server.client)("2026-03-01", "2026-03-25")
    assert [(item["title"], item["start"]) for item in result["events"]] == [
        ("Standup", "2026-03-02T09:00:00-05:00"),
        ("Standup moved", "2026-03-10T11:00:00-04:00"),
        ("Standup", "2026-03-23T09:00:00-04:00"),
    ]
    assert all(item["is_recurring"] for item in result["events"])
    assert result["next_offset"] is None and result["skipped_events"] == 0
    assert "start='20260228T050000Z' end='20260326T040000Z'" in server.requests[-1][3]


def test_day_boundaries_for_all_day_floating_and_utc_events() -> None:
    """check neighbors returned by the padded server query are excluded locally"""
    server = FakeServer(
        {
            "before.ics": ics(event("SUMMARY:before", "DTSTART;VALUE=DATE:20260304")),
            "day.ics": ics(event("SUMMARY:day", "DTSTART;VALUE=DATE:20260305")),
            "after.ics": ics(event("SUMMARY:after", "DTSTART;VALUE=DATE:20260306")),
            "float.ics": ics(event("SUMMARY:float", "DTSTART:20260305T080000", "DURATION:PT1H")),
            "utc.ics": ics(event("SUMMARY:utc", "DTSTART:20260306T030000Z", "DURATION:PT1H")),
        }
    )
    listed = make_list_events(settings(), server.client)("2026-03-05", "2026-03-06")["events"]
    assert [(item["title"], item["start"], item["all_day"]) for item in listed] == [
        ("day", "2026-03-05", True),
        ("float", "2026-03-05T08:00:00", False),
        ("utc", "2026-03-05T22:00:00-05:00", False),
    ]
    read = make_get_event(settings(), server.client)
    for item in listed:
        assert read("home", item["event_id"], item["start"])["title"] == item["title"]


def test_query_and_offset_paging_are_stable() -> None:
    """check literal filtering includes notes and pages neither repeat nor omit events"""
    server = FakeServer(
        {
            f"{index}.ics": ics(
                event(f"SUMMARY:E{index}", "DESCRIPTION:Budget", "DTSTART:20260305T150000Z")
            )
            for index in range(5)
        }
        | {"x.ics": ics(event("SUMMARY:other", "DTSTART:20260305T150000Z"))}
    )
    list_events = make_list_events(settings(IMAP_MAX_RESULTS="2"), server.client)
    titles: list[str] = []
    offset: int | None = 0
    while offset is not None:
        page = list_events("2026-03-05", query="budget", limit=100, offset=offset)
        assert len(page["events"]) <= 2
        titles.extend(item["title"] for item in page["events"])
        offset = page["next_offset"]
    assert titles == ["E0", "E1", "E2", "E3", "E4"]


def test_get_event_selects_occurrence_and_bounds_notes() -> None:
    """check details, truncation, and rejection of an occurrence that does not exist"""
    data = ics(
        event(
            "SUMMARY:Review",
            "DTSTART:20260302T150000Z",
            "DURATION:PT1H",
            "RRULE:FREQ=DAILY",
            "DESCRIPTION:abcdef",
            "ORGANIZER:mailto:lead@example.test",
            "ATTENDEE;CN=Sam;PARTSTAT=ACCEPTED:mailto:sam@example.test",
        )
    )
    server = FakeServer({"a%20b.ics": data})
    read = make_get_event(settings(), server.client)
    result = read("home", "a%20b.ics", "2026-03-04T10:00:00-05:00", notes_limit=3)
    assert (result["start"], result["notes"], result["notes_truncated"]) == (
        "2026-03-04T10:00:00-05:00",
        "abc",
        True,
    )
    assert result["organizer"] == "lead@example.test"
    assert result["attendees"] == [
        {"name": "Sam", "email": "sam@example.test", "response": "accepted"}
    ]
    with pytest.raises(EventNotFoundError):
        read("home", "a%20b.ics", "2026-03-04T11:00:00-05:00")


def test_get_event_matches_both_repeated_daylight_saving_hours() -> None:
    """check the ambiguous hour resolves, which plain cross-zone equality cannot do"""
    data = ics(event("SUMMARY:fold", "DTSTART;TZID=America/New_York:20261101T013000"))
    server = FakeServer({"a.ics": data})
    start = make_list_events(settings(), server.client)("2026-11-01")["events"][0]["start"]
    assert make_get_event(settings(), server.client)("home", "a.ics", start)["title"] == "fold"


@pytest.mark.parametrize("event_id", ["../work/a.ics", "..", "%2e%2e", "a%2Fb", "a<b", "a b", ""])
def test_event_id_cannot_leave_its_calendar(event_id: str) -> None:
    """check identifiers stay one encoded path segment and never reach the server otherwise"""
    server = FakeServer({"a.ics": WEEKLY})
    with pytest.raises(EventNotFoundError):
        make_get_event(settings(), server.client)("home", event_id, "2026-03-02")
    assert not any(item[0] == "REPORT" for item in server.requests)


@pytest.mark.parametrize(
    "data",
    [
        "not a calendar",
        ics(event("SUMMARY:no start")),
        ics(event("DTSTART:20260305T000000Z", "RRULE:FREQ=SECONDLY")),
        ics(event("DTSTART:20260305T000000Z", "RRULE:FREQ=MINUTELY")),
        ics(event("DTSTART:20260305T000000Z", "RRULE:FREQ=DAILY;BYSECOND=1,2,3")),
    ],
)
def test_unreadable_or_expensive_events_are_counted_not_hidden(data: str) -> None:
    """check one hostile event neither blocks the calendar nor disappears silently"""
    good = ics(event("SUMMARY:good", "DTSTART:20260305T150000Z"))
    server = FakeServer({"bad.ics": data, "good.ics": good})
    result = make_list_events(settings(), server.client)("2026-03-05")
    assert [item["title"] for item in result["events"]] == ["good"]
    assert result["skipped_events"] == 1


def test_expand_wraps_parser_failures() -> None:
    """check callers see one safe error type for malformed data"""
    from datetime import UTC, datetime

    with pytest.raises(UnreadableEventError):
        start, end = datetime(2026, 1, 1, tzinfo=UTC), datetime(2026, 1, 2, tzinfo=UTC)
        expand("BEGIN:VCALENDAR", start, end)


@pytest.mark.parametrize(
    "arguments",
    [
        {"start_date": "05/03/2026"},
        {"start_date": "2026-03-05", "end_date": "2026-03-05"},
        {"start_date": "2026-03-05", "end_date": "2027-03-08"},
        {"start_date": "9999-12-31"},
        {"start_date": "0001-01-01"},
        {"timezone": "Not/AZone"},
        {"timezone": "../etc/passwd"},
        {"query": "x" * 257},
        {"offset": -1},
    ],
)
def test_invalid_input_never_contacts_the_server(arguments: dict[str, Any]) -> None:
    """check caller mistakes are rejected before credentials are used"""
    server = FakeServer()
    with pytest.raises(ValueError):
        make_list_events(settings(), server.client)(**arguments)
    assert server.requests == []


def test_calendar_settings_share_or_replace_the_mail_login() -> None:
    """check credential defaults, overrides, and redaction"""
    shared = settings().calendar
    assert shared is not None
    assert (shared.username, shared.password) == ("mail-user", "mail-secret")
    assert "mail-secret" not in repr(settings())
    separate = settings(CALDAV_USERNAME="other", CALDAV_PASSWORD="other-secret").calendar
    assert separate is not None
    assert (separate.username, separate.password) == ("other", "other-secret")
    assert settings(CALDAV_URL="").calendar is None


@pytest.mark.parametrize(
    "overrides",
    [
        {"CALDAV_URL": "http://caldav.icloud.com"},
        {"CALDAV_URL": "https://user:pass@caldav.icloud.com"},
        {"CALDAV_URL": "https://caldav.icloud.com:bad"},
        {"CALDAV_ALLOWED_CALENDARS": ""},
        {"CALDAV_TIMEZONE": "Not/AZone"},
        {"CALDAV_PASSWORD": "a", "CALDAV_PASSWORD_FILE": "/b"},
    ],
)
def test_unsafe_calendar_configuration_is_rejected(overrides: dict[str, str]) -> None:
    """check incomplete or plaintext configuration stops startup"""
    with pytest.raises(SettingsError, match="CALDAV_"):
        settings(**overrides)


def test_calendar_tools_are_registered_only_when_configured() -> None:
    """check mail-only servers keep their tool list and new tools stay read-only"""
    from fastmcp.server.auth.providers.jwt import StaticTokenVerifier

    def tools(configured: Settings) -> dict[str, Any]:
        server = create_server(configured, auth=StaticTokenVerifier(tokens={}))
        return {tool.name: tool for tool in asyncio.run(server.list_tools())}

    added = tools(settings()).keys() - tools(settings(CALDAV_URL="")).keys()
    assert added == {"list_calendars", "list_events", "get_event"}
    for name in added:
        annotations = tools(settings())[name].annotations
        assert annotations.read_only_hint is True
        assert annotations.destructive_hint is False
