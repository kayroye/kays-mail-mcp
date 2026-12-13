"""define safe domain errors shared by transport and MCP tools
keep failure categories useful without exposing mailbox content or credentials
"""

from __future__ import annotations


class ImapMcpError(RuntimeError):
    """provide the common base for safe IMAP service failures"""


class ImapConnectionError(ImapMcpError):
    """report an unavailable or unverified IMAP connection"""


class ImapAuthenticationError(ImapMcpError):
    """report rejected IMAP credentials"""


class MailboxNotAllowedError(ImapMcpError):
    """report a mailbox outside the configured allowlist"""


class MailboxNotFoundError(ImapMcpError):
    """report an allowlisted mailbox that the server could not select"""


class MessageNotFoundError(ImapMcpError):
    """report a missing message UID in the selected mailbox"""


class CalendarConnectionError(ImapMcpError):
    """report an unavailable, unverified, or unexpected CalDAV response"""


class CalendarAuthenticationError(ImapMcpError):
    """report rejected CalDAV credentials"""


class CalendarNotAllowedError(ImapMcpError):
    """report a calendar that is missing or outside the configured allowlist"""


class EventNotFoundError(ImapMcpError):
    """report an event or occurrence that no longer exists in its calendar"""
