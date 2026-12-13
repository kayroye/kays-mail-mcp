"""verify interactive setup creates and preserves private deployment state
cover input validation, filesystem protections, and pinned image handling
"""

from __future__ import annotations

import importlib.util
import json
import os
import shutil
import stat
import sys
from pathlib import Path

import pytest

SPEC = importlib.util.spec_from_file_location(
    "mail_setup", Path(__file__).parents[1] / "scripts/setup.py"
)
assert SPEC is not None and SPEC.loader is not None
setup = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(setup)


def test_default_redirects_allow_claude_hosted_connectors() -> None:
    """Catch claude.ai custom connectors failing DCR with invalid_redirect_uri on fresh setups."""
    defaults = setup.DEFAULT_REDIRECT_URIS.split(",")
    assert "https://claude.ai/api/mcp/auth_callback" in defaults
    assert "https://claude.com/api/mcp/auth_callback" in defaults


@pytest.mark.skipif(shutil.which("docker") is None, reason="Docker Compose is required")
def test_regenerated_compose_retains_readonly_security_mount(tmp_path: Path) -> None:
    """Catch management commands silently dropping trust mounts after base regeneration."""
    import subprocess

    (tmp_path / "compose.env").write_text("")
    (tmp_path / "compose.yaml").write_text(
        json.dumps({"services": {"mail": {"image": "busybox:1.37"}}})
    )
    source = tmp_path / "trusted-cas"
    source.mkdir()
    override = tmp_path / "compose.security.yaml"
    override.write_text(
        json.dumps({"services": {"mail": {"volumes": [f"{source}:/etc/ssl/certs:ro"]}}})
    )
    override.chmod(0o600)
    result = subprocess.run(
        setup._compose_arguments(tmp_path, ["config", "--format", "json"]),
        capture_output=True,
        text=True,
        check=True,
    )
    mounts = json.loads(result.stdout)["services"]["mail"]["volumes"]
    assert len(mounts) == 1
    assert mounts[0]["source"] == str(source)
    assert mounts[0]["target"] == "/etc/ssl/certs"
    assert mounts[0]["read_only"] is True


def test_security_override_rejects_symlink(tmp_path: Path) -> None:
    """Prevent an indirect override from bypassing the private configuration boundary."""
    target = tmp_path / "elsewhere.yaml"
    target.write_text("services: {}\n")
    target.chmod(0o600)
    (tmp_path / "compose.security.yaml").symlink_to(target)
    with pytest.raises(ValueError, match="owner-only regular file"):
        setup._compose_arguments(tmp_path, ["up", "-d"])


def answers() -> dict[str, str]:
    """return one valid baseline of interactive setup answers"""
    return {
        "mcp_url": "https://mail.example.test",
        "login_url": "https://login.example.test",
        "login_email": "owner@example.test",
        "imap_host": "imap.mail.me.com",
        "imap_username": "owner@icloud.com",
        "mailboxes": "INBOX,Archive",
        "redirect_uris": "http://127.0.0.1:*/callback/*",
    }


def test_setup_rerun_preserves_credentials_and_builds_valid_private_configuration(
    tmp_path: Path,
) -> None:
    """check first setup creates private files and reruns preserve generated credentials"""
    config = tmp_path / "private"
    setup.prepare(config, answers(), "mail-secret", "owner-login-secret")
    before = (config / "secrets/signing_key").read_bytes()
    settings = json.loads((config / "settings.json").read_text())
    assert settings["owner_subject"]
    realm = json.loads((config / "bootstrap/mail-realm.json").read_text())
    assert realm["registrationAllowed"] is False
    assert realm["users"][0]["id"] == settings["owner_subject"]
    assert realm["users"][0]["credentials"][0]["value"] == "owner-login-secret"
    assert realm["clients"][0]["redirectUris"] == ["https://mail.example.test/auth/callback"]
    assert "basic" in realm["clients"][0]["defaultClientScopes"]
    assert realm["clients"][0]["directAccessGrantsEnabled"] is False
    assert stat.S_IMODE(config.stat().st_mode) == 0o700
    assert stat.S_IMODE((config / "secrets/signing_key").stat().st_mode) == 0o600
    setup.prepare(config, answers(), "replacement", "replacement")
    assert (config / "secrets/signing_key").read_bytes() == before
    assert (config / "secrets/imap_password").read_text() == "mail-secret"
    assert (
        json.loads((config / "settings.json").read_text())["owner_subject"]
        == settings["owner_subject"]
    )


@pytest.mark.parametrize(
    "field,value",
    [
        ("mcp_url", "http://mail.test"),
        ("imap_host", "host\nINJECT=1"),
        ("login_email", "bad\nmail@example.test"),
        ("mailboxes", "INBOX\nArchive"),
    ],
)
def test_invalid_input_does_not_write_configuration(tmp_path: Path, field: str, value: str) -> None:
    """check rejected answers leave no completion marker behind"""
    data = answers()
    data[field] = value
    with pytest.raises(ValueError):
        setup.prepare(tmp_path / "private", data, "secret", "long-login-password")
    assert not (tmp_path / "private/settings.json").exists()


def calendar_answers() -> dict[str, str]:
    """return the additional answers collected when calendars are enabled"""
    return {
        "caldav_url": "https://caldav.icloud.com",
        "caldav_username": "owner@example.test",
        "calendars": "*",
        "calendar_timezone": "America/New_York",
    }


def test_calendar_answers_are_optional_and_reach_the_reader(tmp_path: Path) -> None:
    """check mail-only setup stays unchanged and calendar settings are written together"""
    setup.prepare(tmp_path / "mail", answers(), "mail-secret", "owner-login-secret")
    assert "CALDAV_" not in (tmp_path / "mail/mail.env").read_text()
    both = answers() | calendar_answers()
    setup.prepare(tmp_path / "both", both, "mail-secret", "owner-login-secret")
    written = (tmp_path / "both/mail.env").read_text()
    assert "CALDAV_URL='https://caldav.icloud.com'\n" in written
    assert "CALDAV_USERNAME='owner@example.test'\n" in written
    assert "CALDAV_ALLOWED_CALENDARS='*'\n" in written
    assert "CALDAV_TIMEZONE='America/New_York'\n" in written
    assert "mail-secret" not in written


@pytest.mark.parametrize(
    "field,value",
    [("caldav_url", "http://caldav.icloud.com"), ("calendar_timezone", "Not/AZone")],
)
def test_invalid_calendar_answers_leave_no_private_state(
    tmp_path: Path, field: str, value: str
) -> None:
    """check mistakes are caught during setup instead of stopping the reader later"""
    with pytest.raises(ValueError, match="Calendar"):
        data = answers() | calendar_answers() | {field: value}
        setup.prepare(tmp_path / "private", data, "secret", "long-login-password")
    assert not (tmp_path / "private").exists()


def test_setup_refuses_symlink_destination(tmp_path: Path) -> None:
    """check setup does not follow a linked configuration directory"""
    target = tmp_path / "target"
    target.mkdir()
    link = tmp_path / "link"
    link.symlink_to(target)
    with pytest.raises(ValueError):
        setup.prepare(link, answers(), "secret", "long-login-password")
    assert list(target.iterdir()) == []


def test_check_has_no_side_effect_and_missing_prerequisite_is_actionable(tmp_path: Path) -> None:
    """check prerequisite reporting is useful and does not create the config path"""
    import subprocess

    result = subprocess.run(
        [
            sys.executable,
            str(Path(setup.__file__ or "")),
            "--check",
            "--config-dir",
            str(tmp_path / "new"),
        ],
        env={**os.environ, "PATH": ""},
        capture_output=True,
        text=True,
    )
    assert result.returncode != 0
    assert "Docker" in result.stdout + result.stderr
    assert not (tmp_path / "new").exists()


def test_check_accepts_current_compose_plugin(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Catch setup rejecting Compose v5 even when Docker is accessible."""
    docker = tmp_path / "docker"
    docker.write_text(
        '#!/bin/sh\ncase "$1" in\ncompose) printf "5.1.0\\n";;\ninfo) exit 0;;\n*) exit 1;;\nesac\n'
    )
    docker.chmod(0o700)
    monkeypatch.setenv("PATH", str(tmp_path))
    assert setup.main(["--check", "--config-dir", str(tmp_path / "private")]) == 0
    assert not (tmp_path / "private").exists()


def test_release_requires_digest_pinned_images(tmp_path: Path) -> None:
    """check release images reject mutable tags and accept pinned digests"""
    manifest = tmp_path / "release-images.json"
    manifest.write_text(
        json.dumps(
            {"mail": "ghcr.io/example/mail:latest", "keycloak": "ghcr.io/example/login:latest"}
        )
    )
    with pytest.raises(ValueError, match="digest"):
        setup.read_release_images(tmp_path)
    manifest.write_text(
        json.dumps(
            {
                "mail": "ghcr.io/example/mail@sha256:" + "a" * 64,
                "keycloak": "ghcr.io/example/login@sha256:" + "b" * 64,
            }
        )
    )
    assert setup.read_release_images(tmp_path)["MAIL_IMAGE"].endswith("@sha256:" + "a" * 64)


def test_root_setup_is_rejected_instead_of_running_application_containers_as_root(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """check root setup is rejected before any private files are created"""
    monkeypatch.setattr(setup.os, "getuid", lambda: 0)
    with pytest.raises(ValueError, match="non-root"):
        setup.prepare(tmp_path / "private", answers(), "secret", "owner-login-secret")


def test_existing_configuration_rejects_symlinked_secret_directory(tmp_path: Path) -> None:
    """check reruns detect a secrets directory replaced by a symlink"""
    config = tmp_path / "private"
    setup.prepare(config, answers(), "secret", "owner-login-secret")
    (config / "secrets").rename(tmp_path / "elsewhere")
    (config / "secrets").symlink_to(tmp_path / "elsewhere")
    with pytest.raises(ValueError):
        setup.prepare(config, answers(), "secret", "owner-login-secret")


@pytest.mark.parametrize(
    "maximum,idle",
    [("0", "0"), ("-1", "1"), ("180", "181"), ("366", "90"), ("1.5", "1"), ("many", "90")],
)
def test_invalid_session_limits_leave_no_private_state(
    tmp_path: Path,
    maximum: str,
    idle: str,
) -> None:
    """Prevent unlimited, malformed or inverted lifetime policies reaching Keycloak."""
    data = {**answers(), "session_max_days": maximum, "session_idle_days": idle}
    with pytest.raises(ValueError, match="Session"):
        setup.prepare(tmp_path / "private", data, "secret", "long-login-password")
    assert not (tmp_path / "private").exists()
