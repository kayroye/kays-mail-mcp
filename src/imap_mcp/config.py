"""load and validate runtime settings from environment values
keep safety limits and secret handling consistent for the server and IMAP client
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field
from enum import StrEnum
from pathlib import Path
from urllib.parse import urlsplit
from zoneinfo import ZoneInfo


class SettingsError(ValueError):
    """report invalid or missing server configuration"""


class TlsMode(StrEnum):
    """name the supported TLS connection modes"""

    IMPLICIT_TLS = "implicit_tls"
    STARTTLS = "starttls"


@dataclass(frozen=True, slots=True)
class SafetyLimits:
    """collect server-side limits that tool inputs cannot raise"""

    max_results: int
    max_message_bytes: int
    max_concurrent_operations: int
    max_body_bytes: int
    max_attachment_bytes: int
    max_query_length: int
    timeout_seconds: int


@dataclass(frozen=True, slots=True)
class HttpSettings:
    """hold the MCP service listener address"""

    host: str
    port: int


@dataclass(frozen=True, slots=True)
class CalendarSettings:
    """hold the optional CalDAV account used by the read-only calendar tools"""

    url: str
    username: str
    password: str = field(repr=False)
    allowed_calendars: tuple[str, ...]
    timezone: str
    max_response_bytes: int


@dataclass(frozen=True, slots=True)
class Settings:
    """hold validated settings shared by authentication, server, and IMAP modules"""

    host: str
    port: int
    username: str
    password: str = field(repr=False)
    tls_mode: TlsMode
    allowed_mailboxes: tuple[str, ...]
    limits: SafetyLimits
    http: HttpSettings
    connection_idle_seconds: int = 30
    calendar: CalendarSettings | None = None


def load_settings(environ: Mapping[str, str] | None = None) -> Settings:
    """build validated settings while keeping password values out of errors"""
    if environ is None:
        import os

        environ = os.environ

    host = _required(environ, "IMAP_HOST")
    username = _required(environ, "IMAP_USERNAME")
    password = _load_password(environ)
    mailboxes = _parse_allowlist(
        _required(environ, "IMAP_ALLOWED_MAILBOXES"), "IMAP_ALLOWED_MAILBOXES"
    )

    tls_value = environ.get("IMAP_TLS_MODE", TlsMode.IMPLICIT_TLS.value).strip().lower()
    # convert the configured name once so later connection setup uses a known mode
    try:
        tls_mode = TlsMode(tls_value)
    except ValueError as exc:
        raise SettingsError("IMAP_TLS_MODE must be implicit_tls or starttls") from exc

    return Settings(
        host=host,
        port=_positive_int(environ, "IMAP_PORT", 993, maximum=65535),
        username=username,
        password=password,
        tls_mode=tls_mode,
        allowed_mailboxes=mailboxes,
        limits=SafetyLimits(
            max_message_bytes=_positive_int(
                environ, "IMAP_MAX_MESSAGE_BYTES", 26_214_400, maximum=52_428_800
            ),
            max_concurrent_operations=_positive_int(
                environ, "IMAP_MAX_CONCURRENT_OPERATIONS", 2, maximum=8
            ),
            max_results=_positive_int(environ, "IMAP_MAX_RESULTS", 25, maximum=100),
            max_body_bytes=_positive_int(environ, "IMAP_MAX_BODY_BYTES", 65_536, maximum=1_048_576),
            max_attachment_bytes=_positive_int(
                environ, "IMAP_MAX_ATTACHMENT_BYTES", 5_242_880, maximum=26_214_400
            ),
            max_query_length=_positive_int(environ, "IMAP_MAX_QUERY_LENGTH", 256, maximum=1_024),
            timeout_seconds=_positive_int(environ, "IMAP_TIMEOUT_SECONDS", 20, maximum=120),
        ),
        http=HttpSettings(
            host=environ.get("MCP_HOST", "127.0.0.1").strip() or "127.0.0.1",
            port=_positive_int(environ, "MCP_PORT", 8700, maximum=65535),
        ),
        connection_idle_seconds=_positive_int(
            environ, "IMAP_CONNECTION_IDLE_SECONDS", 30, maximum=300, minimum=0
        ),
        calendar=_load_calendar(environ, username, password),
    )


def _load_calendar(
    environ: Mapping[str, str], imap_username: str, imap_password: str
) -> CalendarSettings | None:
    """enable calendars only when a CalDAV URL is set, sharing the mail login by default"""
    url = environ.get("CALDAV_URL", "").strip()
    if not url:
        return None
    try:
        parsed = urlsplit(url)
        valid = (
            parsed.scheme == "https"
            and parsed.hostname is not None
            and parsed.port != 0
            and not (parsed.username or parsed.password or parsed.query or parsed.fragment)
            and all(32 < ord(c) < 127 for c in url)
        )
    except ValueError:
        valid = False
    if not valid:
        raise SettingsError("CALDAV_URL must be an HTTPS address without credentials or a query")

    timezone = environ.get("CALDAV_TIMEZONE", "").strip() or "UTC"
    try:
        ZoneInfo(timezone)
    except (ValueError, OSError, KeyError) as exc:
        raise SettingsError("CALDAV_TIMEZONE must be an IANA name such as Europe/Paris") from exc

    has_password = environ.get("CALDAV_PASSWORD") or environ.get("CALDAV_PASSWORD_FILE", "").strip()
    return CalendarSettings(
        url=url,
        username=environ.get("CALDAV_USERNAME", "").strip() or imap_username,
        password=_load_password(environ, "CALDAV") if has_password else imap_password,
        allowed_calendars=_parse_allowlist(
            _required(environ, "CALDAV_ALLOWED_CALENDARS"), "CALDAV_ALLOWED_CALENDARS"
        ),
        timezone=timezone,
        max_response_bytes=_positive_int(
            environ, "CALDAV_MAX_RESPONSE_BYTES", 5_242_880, maximum=26_214_400
        ),
    )


def _required(environ: Mapping[str, str], name: str) -> str:
    """read one required value and reject whitespace-only input"""
    value = environ.get(name, "").strip()
    if not value:
        raise SettingsError(f"{name} is required")
    return value


def _load_password(environ: Mapping[str, str], prefix: str = "IMAP") -> str:
    """read exactly one password source and keep filesystem details out of errors"""
    password = environ.get(f"{prefix}_PASSWORD", "")
    password_file = environ.get(f"{prefix}_PASSWORD_FILE", "").strip()
    if bool(password) == bool(password_file):
        raise SettingsError(f"set exactly one of {prefix}_PASSWORD or {prefix}_PASSWORD_FILE")
    if password:
        return password

    # read a mounted secret file only after the mutually exclusive source check
    try:
        value = Path(password_file).read_text(encoding="utf-8").strip()
    except OSError as exc:
        raise SettingsError(f"{prefix}_PASSWORD_FILE could not be read") from exc
    if not value:
        raise SettingsError(f"{prefix}_PASSWORD_FILE is empty")
    return value


def _parse_allowlist(value: str, name: str) -> tuple[str, ...]:
    """trim, deduplicate, and validate a comma-separated mailbox or calendar allowlist"""
    items = tuple(dict.fromkeys(item.strip() for item in value.split(",") if item.strip()))
    if not items:
        raise SettingsError(f"{name} must contain at least one name")
    if any(any(ord(c) < 32 or ord(c) == 127 for c in item) for item in items):
        raise SettingsError(f"{name} must not contain control characters")
    return items


def _positive_int(
    environ: Mapping[str, str], name: str, default: int, *, maximum: int, minimum: int = 1
) -> int:
    """parse one positive bounded integer for server-side settings"""
    raw_value = environ.get(name, str(default)).strip()
    try:
        value = int(raw_value)
    except ValueError as exc:
        raise SettingsError(f"{name} must be an integer") from exc
    if not minimum <= value <= maximum:
        raise SettingsError(f"{name} must be between {minimum} and {maximum}")
    return value
