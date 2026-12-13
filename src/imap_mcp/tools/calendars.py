"""expose allowed calendars and their events through read-only MCP tools
use CalDavClient for retrieval and calendar_parser for recurrence and time handling
"""

from __future__ import annotations

from collections.abc import Callable
from datetime import UTC, date, datetime, time, timedelta
from typing import Annotated, Protocol, TypedDict
from zoneinfo import ZoneInfo

from pydantic import Field

from ..caldav_client import CalDavClient, CalendarInfo, EventResource
from ..calendar_parser import Occurrence, UnreadableEventError, expand, format_time, sort_time
from ..config import Settings
from ..errors import EventNotFoundError

MAX_RANGE_DAYS = 366
MAX_ATTENDEES = 100


class Calendar(TypedDict):
    """describe one allowed calendar"""

    id: str
    name: str


class ListCalendarsResult(TypedDict):
    """describe the calendar inventory and the default time zone for its events"""

    calendars: list[Calendar]
    timezone: str


class EventSummary(TypedDict):
    """describe one compact occurrence and the identity needed to read it"""

    calendar_id: str
    calendar: str
    event_id: str
    title: str
    start: str
    end: str
    all_day: bool
    location: str
    status: str
    is_recurring: bool


class ListEventsResult(TypedDict):
    """describe one bounded page of occurrences and anything left out of it"""

    events: list[EventSummary]
    next_offset: int | None
    skipped_events: int
    timezone: str


class EventAttendee(TypedDict):
    """describe one invited person"""

    name: str
    email: str
    response: str


class GetEventResult(EventSummary):
    """extend the compact occurrence with bounded notes and attendees"""

    notes: str
    notes_truncated: bool
    url: str
    organizer: str
    attendees: list[EventAttendee]
    attendee_count: int


class CalendarSession(Protocol):
    """describe the session behavior needed by the calendar tools"""

    def __enter__(self) -> CalendarSession:
        """open a session for one tool call"""
        ...

    def __exit__(self, *_: object) -> None:
        """close the session after the tool call"""
        ...

    def list_calendars(self) -> tuple[CalendarInfo, ...]:
        """return calendars that pass the server allowlist"""
        ...

    def get_calendar(self, calendar_id: str) -> CalendarInfo:
        """resolve one allowed calendar"""
        ...

    def fetch_events(
        self, calendar: CalendarInfo, start: datetime, end: datetime
    ) -> tuple[EventResource, ...]:
        """fetch stored events overlapping a range"""
        ...

    def fetch_event(self, calendar: CalendarInfo, event_id: str) -> EventResource:
        """fetch one stored event"""
        ...


CalendarClientFactory = Callable[[Settings], CalendarSession]

Timezone = Annotated[
    str | None,
    Field(
        description=(
            "IANA time zone for day boundaries and returned times, e.g. America/New_York. "
            "Defaults to the server's configured zone."
        )
    ),
]


def make_list_calendars(
    settings: Settings, client_factory: CalendarClientFactory = CalDavClient
) -> Callable[[], ListCalendarsResult]:
    """create a zero-input tool bound to server configuration and client factory"""

    def list_calendars() -> ListCalendarsResult:
        """return configured calendars that currently exist on the CalDAV server"""
        with client_factory(settings) as client:
            return {
                "calendars": [
                    {"id": item.id, "name": item.name} for item in client.list_calendars()
                ],
                "timezone": _zone(settings, None).key,
            }

    return list_calendars


def make_list_events(
    settings: Settings, client_factory: CalendarClientFactory = CalDavClient
) -> Callable[..., ListEventsResult]:
    """create an event listing tool whose caller input cannot raise configured limits"""

    def list_events(
        start_date: Annotated[
            str | None, Field(description="First day to include, YYYY-MM-DD. Defaults to today.")
        ] = None,
        end_date: Annotated[
            str | None,
            Field(
                description=(
                    "Day to stop before (exclusive), YYYY-MM-DD, at most 366 days after "
                    "start_date. Defaults to 7 days after start_date."
                )
            ),
        ] = None,
        calendar_id: Annotated[
            str | None,
            Field(description="Restrict to one id from list_calendars; omit for all calendars."),
        ] = None,
        query: Annotated[
            str | None,
            Field(description="Literal text in the title, location or notes; ignores case."),
        ] = None,
        timezone: Timezone = None,
        limit: Annotated[
            int,
            Field(description="Page size, default 25; clamped to 1 through the server result cap."),
        ] = 25,
        offset: Annotated[
            int,
            Field(description="Use next_offset from the last page; keep other arguments the same."),
        ] = 0,
    ) -> ListEventsResult:
        """list occurrences overlapping a date range in chronological order"""
        zone = _zone(settings, timezone)
        text = (query or "").strip().casefold()
        if len(text) > settings.limits.max_query_length:
            raise ValueError("query exceeds the configured query length limit")
        if offset < 0:
            raise ValueError("offset must not be negative")
        first = _parse_date(start_date, "start_date") or datetime.now(zone).date()
        try:
            last = _parse_date(end_date, "end_date") or first + timedelta(days=7)
            start = datetime.combine(first, time.min, zone)
            end = datetime.combine(last, time.min, zone)
            # servers place all-day and floating events in their own zone, so ask for a day
            # more on each side and let the exact local expansion decide
            padded = start - timedelta(days=1), end + timedelta(days=1)
        except OverflowError as exc:
            raise ValueError("dates are outside the supported range") from exc
        if not 0 < (last - first).days <= MAX_RANGE_DAYS:
            raise ValueError("end_date must be 1 to 366 days after start_date")

        found: list[tuple[CalendarInfo, str, Occurrence]] = []
        skipped = 0
        with client_factory(settings) as client:
            calendars = (
                client.list_calendars()
                if calendar_id is None
                else (client.get_calendar(calendar_id),)
            )
            for calendar in calendars:
                for resource in client.fetch_events(calendar, *padded):
                    try:
                        occurrences = expand(resource.data, start, end)
                    except UnreadableEventError:
                        skipped += 1
                        continue
                    found.extend(
                        (calendar, resource.id, item)
                        for item in occurrences
                        if not text
                        or any(
                            text in value.casefold()
                            for value in (item.title, item.location, item.notes)
                        )
                    )
        # break ties by identity so offsets stay stable between pages
        found.sort(key=lambda item: (sort_time(item[2].start, zone), item[0].id, item[1]))
        stop = offset + min(max(limit, 1), settings.limits.max_results)
        return {
            "events": [_summary(*item, zone) for item in found[offset:stop]],
            "next_offset": stop if stop < len(found) else None,
            "skipped_events": skipped,
            "timezone": zone.key,
        }

    return list_events


def make_get_event(
    settings: Settings, client_factory: CalendarClientFactory = CalDavClient
) -> Callable[..., GetEventResult]:
    """create an event detail tool with bounded notes and attendees"""

    def get_event(
        calendar_id: Annotated[str, Field(description="calendar_id returned by list_events.")],
        event_id: Annotated[str, Field(description="event_id returned by list_events.")],
        start: Annotated[
            str,
            Field(
                description=(
                    "start returned by list_events, unchanged; selects the occurrence of a "
                    "recurring event."
                )
            ),
        ],
        timezone: Timezone = None,
        notes_limit: Annotated[
            int,
            Field(
                description=(
                    "Maximum note characters to return. If notes_truncated is true, repeat "
                    "with a larger limit to read more."
                ),
                ge=1,
            ),
        ] = 4000,
    ) -> GetEventResult:
        """retrieve one occurrence with its notes and attendees"""
        if notes_limit < 1:
            raise ValueError("notes_limit must be a positive character count")
        zone = _zone(settings, timezone)
        wanted = _parse_start(start)
        try:
            # a wide enough window to contain the start in any time zone
            middle = sort_time(wanted, zone)
            window = middle - timedelta(days=1), middle + timedelta(days=2)
        except OverflowError as exc:
            raise ValueError("start is outside the supported range") from exc
        with client_factory(settings) as client:
            calendar = client.get_calendar(calendar_id)
            resource = client.fetch_event(calendar, event_id)
        for item in expand(resource.data, *window):
            if _same_start(item.start, wanted):
                return {
                    **_summary(calendar, resource.id, item, zone),
                    "notes": item.notes[:notes_limit],
                    "notes_truncated": len(item.notes) > notes_limit,
                    "url": item.url,
                    "organizer": item.organizer,
                    "attendees": [
                        {"name": who.name, "email": who.email, "response": who.response}
                        for who in item.attendees[:MAX_ATTENDEES]
                    ],
                    "attendee_count": len(item.attendees),
                }
        raise EventNotFoundError("event occurrence was not found; list events again")

    return get_event


def _summary(
    calendar: CalendarInfo, event_id: str, item: Occurrence, zone: ZoneInfo
) -> EventSummary:
    """shape one occurrence for the compact listing"""
    return {
        "calendar_id": calendar.id,
        "calendar": calendar.name,
        "event_id": event_id,
        "title": item.title,
        "start": format_time(item.start, zone),
        "end": format_time(item.end, zone),
        "all_day": item.is_all_day,
        "location": item.location,
        "status": item.status,
        "is_recurring": item.is_recurring,
    }


def _zone(settings: Settings, name: str | None) -> ZoneInfo:
    """load the caller's time zone or the validated server default"""
    default = settings.calendar.timezone if settings.calendar is not None else "UTC"
    try:
        return ZoneInfo((name or "").strip() or default)
    except (ValueError, OSError, KeyError) as exc:
        raise ValueError("timezone must be an IANA name such as America/New_York") from exc


def _parse_date(value: str | None, name: str) -> date | None:
    """parse an ISO date or return nothing when the caller omitted it"""
    if value is None:
        return None
    try:
        return date.fromisoformat(value)
    except ValueError as exc:
        raise ValueError(f"{name} must use YYYY-MM-DD format") from exc


def _parse_start(value: str) -> date:
    """restore a listed start as a date, floating time, or zoned time"""
    try:
        return datetime.fromisoformat(value) if "T" in value else date.fromisoformat(value)
    except ValueError as exc:
        raise ValueError("start must be copied from list_events") from exc


def _same_start(actual: date, wanted: date) -> bool:
    """compare starts without confusing all-day, floating, and zoned events"""
    if isinstance(actual, datetime) and isinstance(wanted, datetime):
        if actual.tzinfo is not None and wanted.tzinfo is not None:
            # Python never treats times in a repeated daylight-saving hour as equal across zones
            return actual.astimezone(UTC) == wanted.astimezone(UTC)
        return actual.tzinfo is wanted.tzinfo and actual == wanted
    return type(actual) is type(wanted) and actual == wanted
