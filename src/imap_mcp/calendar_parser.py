"""expand untrusted iCalendar data into bounded, normalized event occurrences
keep recurrence and time zone handling independent of transport and tool responses
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime, time
from typing import Any
from zoneinfo import ZoneInfo

import icalendar
import recurring_ical_events


class UnreadableEventError(ValueError):
    """report event data that cannot be parsed or is too expensive to expand"""


@dataclass(frozen=True, slots=True)
class Attendee:
    """hold one invited person's name, address, and reply"""

    name: str
    email: str
    response: str


@dataclass(frozen=True, slots=True)
class Occurrence:
    """hold one event occurrence; start and end are dates when the event is all-day"""

    title: str
    start: date
    end: date
    location: str
    status: str
    is_recurring: bool
    notes: str
    url: str
    organizer: str
    attendees: tuple[Attendee, ...]

    @property
    def is_all_day(self) -> bool:
        """distinguish a plain date from a datetime, which is also a date"""
        return not isinstance(self.start, datetime)


def expand(data: str, start: datetime, end: datetime) -> tuple[Occurrence, ...]:
    """return every occurrence of one stored event that overlaps an aware time range"""
    # third-party parsers raise many types on malformed input; one bad event must stay isolated
    try:
        calendar = icalendar.Calendar.from_ical(data)
        events = calendar.walk("VEVENT")
        for event in events:
            _reject_expensive_rules(event)
        recurring = any(
            name in event for event in events for name in ("RRULE", "RDATE", "RECURRENCE-ID")
        )
        return tuple(
            _occurrence(event, recurring)
            for event in recurring_ical_events.of(calendar).between(start, end)
        )
    except Exception as exc:
        raise UnreadableEventError("event could not be read") from exc


def format_time(value: date, zone: ZoneInfo) -> str:
    """format a date, a zoned time in the display zone, or a floating time without an offset"""
    if isinstance(value, datetime) and value.tzinfo is not None:
        value = value.astimezone(zone)
    return value.isoformat()


def sort_time(value: date, zone: ZoneInfo) -> datetime:
    """order dates, floating times, and zoned times on one timeline"""
    if not isinstance(value, datetime):
        return datetime.combine(value, time.min, zone)
    return value if value.tzinfo is not None else value.replace(tzinfo=zone)


def _reject_expensive_rules(event: Any) -> None:
    """refuse rules that repeat within an hour; an invitation could expand to millions"""
    rules = event.get("RRULE", [])
    for rule in rules if isinstance(rules, list) else [rules]:
        frequency = {str(value).upper() for value in rule.get("FREQ", [])}
        if frequency & {"SECONDLY", "MINUTELY"} or any(
            len(rule.get(name, [])) > 1 for name in ("BYMINUTE", "BYSECOND")
        ):
            raise UnreadableEventError("event repeats too often to expand")


def _occurrence(event: Any, recurring: bool) -> Occurrence:
    """copy the supported fields from one expanded event component"""
    attendees = event.get("ATTENDEE", [])
    return Occurrence(
        title=_text(event.get("SUMMARY")),
        start=event.start,
        end=event.end,
        location=_text(event.get("LOCATION")),
        status=_text(event.get("STATUS")).lower() or "confirmed",
        is_recurring=recurring,
        notes=_text(event.get("DESCRIPTION")),
        url=_text(event.get("URL")),
        organizer=_email(event.get("ORGANIZER")),
        attendees=tuple(
            Attendee(
                name=_text(attendee.params.get("CN")),
                email=_email(attendee),
                response=_text(attendee.params.get("PARTSTAT")).lower() or "needs-action",
            )
            for attendee in (attendees if isinstance(attendees, list) else [attendees])
        ),
    )


def _text(value: object) -> str:
    """convert an optional property, taking the first when a sender repeated it"""
    if isinstance(value, list):
        value = value[0] if value else None
    return "" if value is None else str(value).strip()


def _email(value: object) -> str:
    """drop the mailto scheme from a calendar user address"""
    text = _text(value)
    return text[7:] if text.lower().startswith("mailto:") else text
