Your agents can now read your calendar as well as your mail. Calendar access is
read-only, optional, and off until you enable it.

### What's new

**Calendar tools.** These work with iCloud and are built on the CalDAV standard:

- `list_calendars` lists the calendars you have allowed.
- `list_events` lists events in a date range, the next seven days by default. It can
  search titles, locations and notes, and it expands recurring events.
- `get_event` reads one event's notes, organizer and attendees.

The server cannot create, change, delete or reply to events. Reminders and subscribed
calendars are not included.

**Claude connectors.** New installations allow the sign-in callbacks for Claude custom
connectors by default. Existing installations keep their current list; see
[client setup](https://github.com/kayroye/kays-mail-mcp/blob/v0.1.0-alpha.3/docs/quickstart.md#connect-a-client)
to add them.

**Setup and checks.** `./setup.sh` offers calendar setup on new installations, and
`./setup.sh --doctor` checks calendar access when it is enabled.

### Upgrade from an earlier alpha

Download `kays-mail-mcp.tar.gz` and `SHA256SUMS` from this release into a new
directory. Leave your existing installation directory in place. In the directory with
both new downloads, run:

```bash
sha256sum -c SHA256SUMS &&
  tar -xzf kays-mail-mcp.tar.gz &&
  cd kays-mail-mcp &&
  ./setup.sh --upgrade-release v0.1.0-alpha.3 &&
  ./setup.sh --doctor
```

If you used a custom configuration directory, pass `--config-dir` to both `setup.sh`
commands. The updater keeps your settings and login, and restores the previous reader
if the new one fails to start. Upgrading does not turn calendars on or change the mail
tools.

If you are upgrading from alpha.1, also read the
[alpha.2 notes](https://github.com/kayroye/kays-mail-mcp/releases/tag/v0.1.0-alpha.2).
Message bodies are now previews by default, and longer sessions are a separate step.

For a fresh install, run `./setup.sh` after extracting. Linux x86-64, Docker Engine,
the Compose plugin and Python 3.11+ are required.

### Enable calendars

After upgrading, follow
[Enable calendars](https://github.com/kayroye/kays-mail-mcp/blob/v0.1.0-alpha.3/docs/operations.md#enable-calendars).
You add a few settings and recreate the reader. For iCloud, your existing mail
app-specific password also works for calendars. Then refresh the tools in your client
so the new ones appear.

### Good to know

- Event details an agent requests are sent to that agent's provider, as with mail.
- Invitations are written by other people, so treat event text as untrusted.
- Events that repeat every minute or second are skipped. `skipped_events` in the
  results tells you when a list may be incomplete.
- Calendars have been checked with one iCloud account and a Radicale test server. Other
  providers may work but are untested.

This is a pre-release and has not been independently audited. See
[SECURITY.md](https://github.com/kayroye/kays-mail-mcp/blob/v0.1.0-alpha.3/SECURITY.md)
for the security boundaries.
