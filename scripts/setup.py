#!/usr/bin/env python3
"""prepare a private rerunnable deployment from interactive configuration
keep credentials in owner-only files and generated runtime settings outside the checkout
"""

from __future__ import annotations

import argparse
import fcntl
import getpass
import hashlib
import hmac
import ipaddress
import json
import os
import re
import secrets
import shutil
import stat
import subprocess
import sys
import tarfile
import tempfile
import time
import uuid
from http.client import IncompleteRead
from pathlib import Path
from typing import Any
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode, urlsplit
from urllib.request import HTTPRedirectHandler, ProxyHandler, Request, build_opener, urlopen
from zoneinfo import available_timezones

ROOT = Path(__file__).resolve().parents[1]
DEFAULT_REDIRECT_URIS = (
    "http://127.0.0.1:*/callback,http://127.0.0.1:*/callback/*,"
    "http://localhost:*/callback,https://chatgpt.com/connector_platform_oauth_redirect,"
    "https://claude.ai/api/mcp/auth_callback,https://claude.com/api/mcp/auth_callback"
)
RELEASE_REPOSITORY = "kayroye/kays-mail-mcp"
RELEASE_ARCHIVE = "kays-mail-mcp.tar.gz"
RELEASE_MAX_BYTES = 32 * 1024 * 1024
READER_RELEASE_KEY = "KAYS_MAIL_READER_RELEASE"


def _clean(value: str, name: str) -> str:
    """reject missing, oversized, or control-bearing configuration values"""
    if not value or len(value) > 2048 or any(ord(c) < 32 or ord(c) == 127 for c in value):
        raise ValueError(f"{name} is empty, too long or contains control characters")
    return value


def _origin(value: str) -> str:
    """reduce a public URL to a normalized HTTPS origin after strict validation"""
    parsed = urlsplit(value)
    if (
        parsed.scheme != "https"
        or not parsed.hostname
        or parsed.username
        or parsed.password
        or parsed.port not in (None, 443)
        or parsed.path not in ("", "/")
        or parsed.query
        or parsed.fragment
        or not re.fullmatch(r"[a-zA-Z0-9.-]+", parsed.hostname)
    ):
        raise ValueError("Public addresses must be distinct HTTPS hostnames without a path")
    return "https://" + parsed.hostname.lower()


def _write(path: Path, content: str) -> None:
    """create a new owner-only file without following symlinks or overwriting"""
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as stream:
        stream.write(content)


def _env(values: dict[str, str]) -> str:
    """format deployment values for the compose environment file"""
    return "".join(
        name + "='" + value.replace("'", "\\'") + "'\n" for name, value in values.items()
    )


def read_release_images(source: Path) -> dict[str, str]:
    """load optional release images and require immutable GHCR digests"""
    manifest = source / "release-images.json"
    if not manifest.exists():
        return {}
    images = json.loads(manifest.read_text())
    if not isinstance(images, dict) or set(images) != {"mail", "keycloak"}:
        raise ValueError("Release manifest must contain two digest-pinned images")
    for value in images.values():
        if not isinstance(value, str) or not re.fullmatch(
            r"ghcr\.io/[a-z0-9_./-]+@sha256:[a-f0-9]{64}", value
        ):
            raise ValueError("Release images must use a GHCR sha256 digest")
    return {"MAIL_IMAGE": images["mail"], "KEYCLOAK_IMAGE": images["keycloak"]}


def session_policy(maximum: str, idle: str) -> dict[str, int]:
    """require finite whole-day limits and let client sessions inherit the realm limits"""
    if not re.fullmatch(r"[0-9]{1,3}", maximum) or not re.fullmatch(r"[0-9]{1,3}", idle):
        raise ValueError("Session limits must be whole days: 1 <= idle <= maximum <= 365")
    max_days, idle_days = int(maximum), int(idle)
    if not 1 <= idle_days <= max_days <= 365:
        raise ValueError("Session limits must satisfy 1 <= idle <= maximum <= 365 days")
    return {
        "ssoSessionMaxLifespan": max_days * 86400,
        "ssoSessionIdleTimeout": idle_days * 86400,
        "clientSessionMaxLifespan": 0,
        "clientSessionIdleTimeout": 0,
    }


def prepare(config: Path, answers: dict[str, str], imap_password: str, login_password: str) -> None:
    """write a new private deployment once and preserve any complete installation"""
    if os.getuid() == 0:
        raise ValueError("Run setup as a non-root user with Docker access")
    if config.is_symlink():
        raise ValueError("Configuration directory must not be a symlink")
    config = config.absolute()
    if config.resolve().is_relative_to(ROOT):
        raise ValueError("Choose a configuration directory outside the checkout")
    if (config / "settings.json").exists():
        validate_existing(config)
        return
    data = {name: _clean(value.strip(), name) for name, value in answers.items()}
    maximum = data.setdefault("session_max_days", "180")
    idle = data.setdefault("session_idle_days", "90")
    policy = session_policy(maximum, idle)
    # validate both public origins and every callback before creating private state
    mcp_url, login_url = _origin(data["mcp_url"]), _origin(data["login_url"])
    if mcp_url == login_url:
        raise ValueError("MCP and login hostnames must differ")
    if not re.fullmatch(r"[A-Za-z0-9.-]+", data["imap_host"]):
        raise ValueError("IMAP host must be a hostname")
    if not re.fullmatch(r"[^\s<>@]+@[^\s<>@]+\.[^\s<>@]+", data["login_email"]):
        raise ValueError("Login email must be a valid email address")
    if "caldav_url" in data:
        calendar_url = urlsplit(data["caldav_url"])
        if (
            calendar_url.scheme != "https"
            or not calendar_url.hostname
            or calendar_url.username
            or calendar_url.password
            or calendar_url.query
            or calendar_url.fragment
        ):
            raise ValueError("Calendar server must be an HTTPS address without credentials")
        # minimal hosts may have no zone database; the reader still validates at startup
        zones = available_timezones()
        if zones and data["calendar_timezone"] not in zones:
            raise ValueError("Calendar time zone must be an IANA name such as Europe/Paris")
    for uri in data["redirect_uris"].split(","):
        parsed = urlsplit(uri.strip())
        if (
            not parsed.hostname
            or parsed.username
            or parsed.password
            or parsed.fragment
            or parsed.scheme not in ("https", "http")
            or "*" in parsed.hostname
            or (parsed.scheme == "http" and parsed.hostname not in ("127.0.0.1", "localhost"))
        ):
            raise ValueError("Client callbacks must use HTTPS or loopback HTTP")
    _clean(imap_password, "IMAP password")
    _clean(login_password, "login password")
    if len(login_password) < 12:
        raise ValueError("Use at least 12 characters for the login password")
    config.mkdir(parents=True, exist_ok=True, mode=0o700)
    if any(config.iterdir()):
        raise ValueError("Incomplete/nonempty configuration: inspect it before trying again")
    config.chmod(0o700)
    # keep mutable service state separate from source and restrict every directory
    for directory in ("secrets", "bootstrap", "keycloak-data", "auth-state"):
        (config / directory).mkdir(mode=0o700)
    images = read_release_images(ROOT)
    private = {
        name: secrets.token_urlsafe(48)
        for name in ("signing_key", "oidc_client_secret", "db_password", "admin_password")
    }
    # generate independent credentials, then add the two passwords collected interactively
    private["imap_password"] = imap_password
    for name, value in private.items():
        _write(config / "secrets" / name, value)
    subject = str(uuid.uuid4())
    # bootstrap Keycloak with one owner and a confidential OIDC client
    realm = {
        "realm": "mail",
        "enabled": True,
        "registrationAllowed": False,
        "loginWithEmailAllowed": True,
        "duplicateEmailsAllowed": False,
        "resetPasswordAllowed": False,
        "bruteForceProtected": True,
        "failureFactor": 5,
        "waitIncrementSeconds": 60,
        "maxFailureWaitSeconds": 900,
        "accessTokenLifespan": 300,
        **policy,
        "revokeRefreshToken": True,
        "refreshTokenMaxReuse": 0,
        "sslRequired": "external",
        "users": [
            {
                "id": subject,
                "username": data["login_email"].lower(),
                "email": data["login_email"].lower(),
                "emailVerified": True,
                "enabled": True,
                "firstName": "Mailbox",
                "lastName": "Owner",
                "requiredActions": [],
                "credentials": [{"type": "password", "value": login_password, "temporary": False}],
            }
        ],
        "clients": [
            {
                "clientId": "mail-mcp",
                "enabled": True,
                "protocol": "openid-connect",
                "publicClient": False,
                "secret": private["oidc_client_secret"],
                "standardFlowEnabled": True,
                "implicitFlowEnabled": False,
                "directAccessGrantsEnabled": False,
                "serviceAccountsEnabled": False,
                "redirectUris": [mcp_url + "/auth/callback"],
                "defaultClientScopes": ["basic", "email", "profile"],
                "attributes": {"pkce.code.challenge.method": "S256"},
                "protocolMappers": [
                    {
                        "name": "mail-mcp-audience",
                        "protocol": "openid-connect",
                        "protocolMapper": "oidc-audience-mapper",
                        "consentRequired": False,
                        "config": {
                            "included.client.audience": "mail-mcp",
                            "access.token.claim": "true",
                            "id.token.claim": "false",
                        },
                    }
                ],
            }
        ],
    }
    _write(config / "bootstrap/mail-realm.json", json.dumps(realm))
    (config / "compose.yaml").write_bytes((ROOT / "deploy/compose.yaml").read_bytes())
    (config / "compose.yaml").chmod(0o600)
    _write(
        config / "compose.env",
        _env(
            {
                "CONFIG_DIR": str(config),
                "SOURCE_DIR": str(ROOT),
                "PUID": str(os.getuid()),
                "PGID": str(os.getgid()),
                "INSTANCE_ID": subject[:8],
                "LOGIN_PUBLIC_URL": login_url,
                "ADMIN_PORT": "8870",
                **images,
            }
        ),
    )
    _write(
        config / "mail.env",
        _env(
            {
                "IMAP_HOST": data["imap_host"],
                "IMAP_PORT": "993",
                "IMAP_USERNAME": data["imap_username"],
                "IMAP_ALLOWED_MAILBOXES": data["mailboxes"],
                "MCP_PUBLIC_URL": mcp_url,
                "OIDC_ISSUER": login_url + "/realms/mail",
                "OIDC_CLIENT_ID": "mail-mcp",
                "MCP_OWNER_SUBJECT": subject,
                "MCP_ALLOWED_REDIRECT_URIS": data["redirect_uris"],
                **(
                    {
                        "CALDAV_URL": data["caldav_url"],
                        "CALDAV_USERNAME": data["caldav_username"],
                        "CALDAV_ALLOWED_CALENDARS": data["calendars"],
                        "CALDAV_TIMEZONE": data["calendar_timezone"],
                    }
                    if "caldav_url" in data
                    else {}
                ),
            }
        ),
    )
    nginx = (ROOT / "deploy/nginx.conf.template").read_text()
    nginx = nginx.replace("@MCP_HOST@", urlsplit(mcp_url).hostname or "")
    nginx = nginx.replace("@LOGIN_HOST@", urlsplit(login_url).hostname or "")
    _write(config / "nginx.conf", nginx)
    _write(
        config / "tunnel.yml",
        json.dumps(
            {
                "ingress": [
                    {"hostname": urlsplit(mcp_url).hostname, "service": "http://gateway:8080"},
                    {"hostname": urlsplit(login_url).hostname, "service": "http://gateway:8080"},
                    {"service": "http_status:404"},
                ]
            },
            indent=2,
        ),
    )
    # write the completion marker last so interrupted setup never looks complete
    _write(
        config / "settings.json",
        json.dumps(
            {**data, "mcp_url": mcp_url, "login_url": login_url, "owner_subject": subject}, indent=2
        ),
    )


def validate_existing(config: Path) -> None:
    """verify that generated configuration and every private directory remain owner-only"""
    for path in [
        config,
        config / "secrets",
        config / "bootstrap",
        config / "auth-state",
        config / "keycloak-data",
        config / "settings.json",
        config / "compose.env",
        config / "mail.env",
        config / "nginx.conf",
        config / "compose.yaml",
        *sorted((config / "secrets").glob("*")),
    ]:
        info = path.lstat()
        if (
            stat.S_ISLNK(info.st_mode)
            or info.st_uid != os.getuid()
            or info.st_mode & 0o077
            or not (stat.S_ISDIR(info.st_mode) or stat.S_ISREG(info.st_mode))
        ):
            raise ValueError("Configuration must contain owner-only regular files/directories")
    for name in (
        "imap_password",
        "signing_key",
        "oidc_client_secret",
        "db_password",
        "admin_password",
    ):
        if not (config / "secrets" / name).is_file():
            raise ValueError("A required secret file is missing; restore it from backup")


def prerequisites() -> None:
    """check Docker Compose and daemon access before creating or starting services"""
    if shutil.which("docker") is None:
        raise ValueError("Docker is required. Install Docker Engine and the Compose plugin first.")
    result = subprocess.run(
        ["docker", "compose", "version", "--short"], capture_output=True, text=True, check=False
    )
    version = re.match(r"v?([0-9]+)\.[0-9]+\.", result.stdout.strip())
    if result.returncode or not version or int(version[1]) < 2:
        raise ValueError("The Docker Compose plugin (v2 or newer) is required.")
    if subprocess.run(
        ["docker", "info"], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, check=False
    ).returncode:
        raise ValueError("Docker is not accessible. Start Docker and check your user permissions.")


def compose(config: Path, arguments: list[str]) -> None:
    """run one Compose command with the selected private environment and file"""
    result = subprocess.run(
        _compose_arguments(config, arguments),
        check=False,
    )
    if result.returncode:
        raise ValueError(
            "Service startup failed. Inspect local container status; configuration is preserved."
        )


def _compose_arguments(
    config: Path, arguments: list[str], *, env_file: Path | None = None
) -> list[str]:
    command = [
        "docker",
        "compose",
        "--env-file",
        str(env_file or config / "compose.env"),
        "-f",
        str(config / "compose.yaml"),
    ]
    security_override = config / "compose.security.yaml"
    if security_override.exists():
        info = security_override.lstat()
        if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077:
            raise ValueError("Security override must be an owner-only regular file")
        command.extend(["-f", str(security_override)])
    return [*command, *arguments]


def _capture(command: list[str]) -> str:
    """capture private diagnostic output without echoing it or subprocess errors"""
    result = subprocess.run(command, capture_output=True, text=True, check=False, timeout=30)
    if result.returncode:
        raise ValueError("Service command failed; inspect container status locally")
    return result.stdout.strip()


def upgrade(config: Path) -> None:
    """update only a source-built reader, retaining and restoring the running image on failure"""
    validate_existing(config)
    if _has_managed_release(config):
        raise ValueError("This reader is managed by release tag; use --upgrade-release TAG")
    deployment = json.loads(_capture(_compose_arguments(config, ["config", "--format", "json"])))
    mail = deployment.get("services", {}).get("mail", {})
    context = mail.get("build", {}).get("context", "")
    image = mail.get("image", "")
    if not context or Path(context).resolve() != ROOT:
        raise ValueError("SOURCE_DIR must point to this checkout before upgrading")
    if not image or "@" in image:
        raise ValueError(
            "Reader-only upgrades require a source-built image; see full release upgrades"
        )
    container = _capture(_compose_arguments(config, ["ps", "-q", "mail"]))
    if not container or len(container.splitlines()) != 1:
        raise ValueError("One running reader is required; run --doctor before upgrading")
    running_image = _capture(["docker", "inspect", "--format", "{{.Image}}", container])
    rollback = "kays-mail-mcp:reader-rollback"
    _capture(["docker", "tag", running_image, rollback])
    # building first leaves the running reader available if the build fails
    compose(config, ["build", "mail"])
    start = ["up", "-d", "--no-deps", "--wait", "--wait-timeout", "60", "mail"]
    reload_gateway = ["exec", "-T", "gateway", "nginx", "-s", "reload"]
    try:
        compose(config, start)
        compose(config, reload_gateway)
    except (ValueError, OSError, subprocess.TimeoutExpired):
        try:
            _capture(["docker", "tag", rollback, image])
            compose(config, start)
            compose(config, reload_gateway)
        except (ValueError, OSError, subprocess.TimeoutExpired):
            raise ValueError(
                "Reader update failed and automatic rollback could not finish. "
                "The previous image is retained as kays-mail-mcp:reader-rollback; "
                "see docs/operations.md."
            ) from None
        raise ValueError("Reader update failed; rolled back to the previous image") from None
    print("Reader upgraded; previous image retained as kays-mail-mcp:reader-rollback.")
    print("Run ./setup.sh --doctor and refresh client tool discovery if schemas changed.")


def _download_release_asset(version: str, asset: str, limit: int) -> bytes:
    url = f"https://github.com/{RELEASE_REPOSITORY}/releases/download/{version}/{asset}"
    try:
        with urlopen(url, timeout=30) as response:
            data: bytes = response.read(limit + 1)
    except (OSError, IncompleteRead) as exc:
        raise ValueError(
            f"Could not download {asset} for {version}; check the release tag"
        ) from exc
    if len(data) > limit:
        raise ValueError(f"Release asset {asset} exceeds its size limit")
    return data


def _has_managed_release(config: Path) -> bool:
    return any(
        line.startswith(f"{READER_RELEASE_KEY}=")
        for line in (config / "compose.env").read_text().splitlines()
    )


def _stage_release_image(version: str, workspace: Path) -> str:
    """verify the published bundle and make its reader image available locally"""
    sums = _download_release_asset(version, "SHA256SUMS", 4096)
    expected = re.fullmatch(rb"([a-f0-9]{64})  kays-mail-mcp\.tar\.gz\n?", sums)
    if expected is None:
        raise ValueError("Release checksum file does not describe the expected archive")
    data = _download_release_asset(version, RELEASE_ARCHIVE, RELEASE_MAX_BYTES)
    if not hmac.compare_digest(hashlib.sha256(data).hexdigest().encode(), expected[1]):
        raise ValueError("Release checksum did not match; the installation was not changed")
    archive = workspace / RELEASE_ARCHIVE
    archive.write_bytes(data)
    source = workspace / "kays-mail-mcp"
    try:
        with tarfile.open(archive, "r:gz") as bundle:
            remaining = RELEASE_MAX_BYTES
            for entry in bundle:
                path = Path(entry.name)
                remaining -= entry.size + 512
                if (
                    remaining < 0
                    or not path.parts
                    or path.parts[0] != source.name
                    or ".." in path.parts
                    or not (entry.isdir() or entry.isfile())
                ):
                    raise ValueError("Unexpected path, entry type or size in release archive")
                bundle.extract(entry, workspace, filter="data")
    except (tarfile.TarError, EOFError) as exc:
        raise ValueError("Release archive could not be extracted") from exc
    images = read_release_images(source)
    if images:
        image = images["MAIL_IMAGE"]
        if not image.startswith(f"ghcr.io/{RELEASE_REPOSITORY}@sha256:"):
            raise ValueError("Release image does not belong to this project's GHCR repository")
        command = ["docker", "pull", image]
    else:
        # A retry must never overwrite the tag used by the running reader.
        image = f"kays-mail-mcp:release-{expected[1].decode()[:12]}-{uuid.uuid4().hex}"
        command = ["docker", "build", "--tag", image, str(source)]
    if subprocess.run(command, check=False, timeout=900).returncode:
        raise ValueError(f"Could not prepare the reader image for {version}")
    return image


def _activate_release_reader(config: Path, env_file: Path, hostname: str) -> None:
    command = _compose_arguments(config, [], env_file=env_file)
    started = subprocess.run(
        [
            *command, "up", "-d", "--no-deps", "--no-build", "--pull", "never",
            "--wait", "--wait-timeout", "60", "mail",
        ],
        check=False,
        timeout=90,
    )
    if started.returncode:
        raise ValueError("The reader did not become healthy")
    _capture([*command, "exec", "-T", "gateway", "nginx", "-s", "reload"])
    # Reload is asynchronous. Verify nginx can actually reach the reader through its OAuth route.
    probe = [
        *command, "exec", "-T", "gateway", "wget", "-q", "-T", "3", "-O", "/dev/null",
        "--header", f"Host: {hostname}",
        "http://127.0.0.1:8080/.well-known/oauth-protected-resource/mcp",
    ]
    for _ in range(5):
        if subprocess.run(probe, check=False, timeout=8).returncode == 0:
            return
        time.sleep(1)
    raise ValueError("The gateway could not reach the reader's OAuth discovery endpoint")


def upgrade_release(config: Path, version: str) -> None:
    """replace the reader from a specific release and commit its image only after checking it"""
    if len(version) > 100 or not re.fullmatch(
        r"v[0-9]+\.[0-9]+\.[0-9]+(?:-[a-zA-Z0-9]+(?:[.-][a-zA-Z0-9]+)*)?", version
    ):
        raise ValueError("Specify an exact release tag such as v0.1.0-alpha.2")
    validate_existing(config)
    env_file = config / "compose.env"
    lock_fd = os.open(
        config / ".release-update.lock", os.O_CREAT | os.O_NOFOLLOW | os.O_RDWR, 0o600
    )
    with os.fdopen(lock_fd, "w"), tempfile.TemporaryDirectory(dir=config) as directory:
        try:
            fcntl.flock(lock_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise ValueError("Another release upgrade is already running") from None
        workspace = Path(directory)
        original = env_file.read_text()
        compose_config = ["config", "--format", "json"]
        deployment = json.loads(_capture(_compose_arguments(config, compose_config)))
        mail = deployment.get("services", {}).get("mail", {})
        previous = mail.get("image")
        if not isinstance(previous, str) or not previous:
            raise ValueError("The existing Compose configuration does not select a reader image")
        container = _capture(_compose_arguments(config, ["ps", "-q", "mail"]))
        if len(container.splitlines()) != 1:
            raise ValueError("One running reader is required; run --doctor before upgrading")
        running_id = _capture(["docker", "inspect", "--format", "{{.Image}}", container])
        selected_id = _capture(["docker", "image", "inspect", "--format", "{{.Id}}", previous])
        if running_id != selected_id:
            raise ValueError("The running reader does not match compose.env; reconcile it first")
        settings = json.loads((config / "settings.json").read_text())
        hostname = urlsplit(_origin(settings.get("mcp_url", ""))).netloc
        image = _stage_release_image(version, workspace)
        staged = workspace / "compose.env"
        retained = re.sub(
            rf"(?m)^[ \t]*(?:export[ \t]+)?(?:MAIL_IMAGE|{READER_RELEASE_KEY})[ \t]*=.*\n?",
            "",
            original,
        )
        _write(
            staged,
            retained + ("\n" if retained and not retained.endswith("\n") else "")
            + _env({"MAIL_IMAGE": image, READER_RELEASE_KEY: version}),
        )
        mail["image"] = image
        candidate = json.loads(
            _capture(_compose_arguments(config, compose_config, env_file=staged))
        )
        if candidate != deployment:
            raise ValueError(
                "Release update must change only the reader image; check Compose overrides"
            )
        try:
            _activate_release_reader(config, staged, hostname)
            staged.replace(env_file)
        except (ValueError, OSError, subprocess.SubprocessError, KeyboardInterrupt):
            try:
                _activate_release_reader(config, env_file, hostname)
            except (ValueError, OSError, subprocess.SubprocessError, KeyboardInterrupt):
                raise ValueError(
                    "Release upgrade failed and rollback could not finish. "
                    "The previous image remains configured; see docs/operations.md."
                ) from None
            raise ValueError("Release upgrade failed; rolled back to the previous reader") from None
    print(f"Reader upgraded to {version}. Run ./setup.sh --doctor and verify a client connection.")


class _NoRedirect(HTTPRedirectHandler):
    """never forward administrative credentials to a redirected endpoint"""

    def redirect_request(self, *args: object, **kwargs: object) -> None:
        return None


def admin_address(config: Path) -> str:
    """prefer loopback; internal-only Docker networks may suppress published ports"""
    container = _capture(_compose_arguments(config, ["ps", "-q", "keycloak"]))
    if len(container.splitlines()) != 1:
        raise ValueError("One running Keycloak is required")
    details = json.loads(
        _capture(
            [
                "docker",
                "inspect",
                "--format",
                '{"project":{{json (index .Config.Labels "com.docker.compose.project")}},'
                '"ports":{{json .NetworkSettings.Ports}},'
                '"networks":{{json .NetworkSettings.Networks}}}',
                container,
            ]
        )
    )
    bindings = (details["ports"] or {}).get("8080/tcp") or []
    if bindings:
        port: str = bindings[0]["HostPort"]
        if (
            len(bindings) != 1
            or bindings[0]["HostIp"] != "127.0.0.1"
            or not re.fullmatch(r"[0-9]{1,5}", port)
            or not 0 < int(port) <= 65535
        ):
            raise ValueError("Keycloak administration requires a loopback port")
        return "127.0.0.1:" + port

    network = details["project"] + "_identity"
    internal = _capture(["docker", "network", "inspect", "--format", "{{.Internal}}", network])
    if internal != "true":
        raise ValueError("Identity administration requires an internal Docker network")
    address_ip = ipaddress.IPv4Address(details["networks"].get(network, {}).get("IPAddress", ""))
    if not address_ip.is_private:
        raise ValueError("Identity administration requires a private Docker address")
    return str(address_ip) + ":8080"


def configure_sessions(config: Path, maximum: str, idle: str) -> None:
    """apply a finite policy through local administration, preserving all identities and keys"""
    policy = session_policy(maximum, idle)
    validate_existing(config)
    address = admin_address(config)
    # Ignore proxy environment variables, and never follow redirects carrying admin credentials.
    opener = build_opener(ProxyHandler({}), _NoRedirect())
    base = "http://" + address
    password = (config / "secrets/admin_password").read_text().strip()
    token = ""

    def request(
        path: str, *, method: str = "GET", data: bytes | None = None, form: bool = False
    ) -> dict[str, Any]:
        headers = {
            "Content-Type": "application/x-www-form-urlencoded" if form else "application/json"
        }
        if token:
            headers["Authorization"] = "Bearer " + token
        req = Request(base + path, data=data, headers=headers, method=method)
        with opener.open(req, timeout=15) as response:
            body = response.read()
        result: dict[str, Any] = json.loads(body) if body else {}
        return result

    try:
        credentials = request(
            "/realms/master/protocol/openid-connect/token",
            method="POST",
            form=True,
            data=urlencode(
                {
                    "client_id": "admin-cli",
                    "grant_type": "password",
                    "username": "bootstrap-admin",
                    "password": password,
                }
            ).encode(),
        )
        token = credentials["access_token"]
        current = request("/admin/realms/mail")
        # Retain a private rollback record of policy fields only, never tokens or the full realm.
        previous = {name: current.get(name, 0) for name in policy}
        backup = config / "session-policy-backup.json"
        if not backup.exists():
            _write(backup, json.dumps(previous, indent=2) + "\n")
        try:
            request("/admin/realms/mail", method="PUT", data=json.dumps(policy).encode())
            actual = request("/admin/realms/mail")
            if any(actual.get(name, 0) != value for name, value in policy.items()):
                raise ValueError("Session policy readback did not match")
            settings = json.loads((config / "settings.json").read_text())
            settings.update(session_max_days=maximum, session_idle_days=idle)
            with tempfile.NamedTemporaryFile(mode="w", dir=config, delete=False) as stream:
                temporary = Path(stream.name)
                try:
                    json.dump(settings, stream, indent=2)
                    stream.flush()
                    os.fsync(stream.fileno())
                    os.replace(temporary, config / "settings.json")
                finally:
                    temporary.unlink(missing_ok=True)
        except (OSError, ValueError, URLError):
            request("/admin/realms/mail", method="PUT", data=json.dumps(previous).encode())
            raise
    except (OSError, ValueError, KeyError, URLError):
        raise ValueError(
            "Session configuration failed; check local identity administration. "
            "Original limits are in session-policy-backup.json if the realm was reached."
        ) from None
    finally:
        if token:
            try:
                request(
                    "/realms/master/protocol/openid-connect/logout",
                    method="POST",
                    form=True,
                    data=urlencode(
                        {"client_id": "admin-cli", "refresh_token": credentials["refresh_token"]}
                    ).encode(),
                )
            except (OSError, ValueError, KeyError, URLError):
                pass  # best effort; no administrator credentials are persisted
    print(f"Session policy applied: {maximum} days maximum, {idle} days without refresh.")
    print("Existing tokens retain their expiry; reconnect clients once for the new lifetime.")


def _http_probe(url: str, expected_status: int, issuer: str | None = None) -> bool:
    """check verified HTTPS status and optional issuer without displaying response contents"""
    headers = {"Accept": "application/json"}
    data = None
    if expected_status == 401:
        # stateless MCP returns 405 for GET before auth; initialize exercises the POST path
        headers.update(
            {"Content-Type": "application/json", "Accept": "application/json, text/event-stream"}
        )
        data = json.dumps(
            {
                "jsonrpc": "2.0",
                "id": 1,
                "method": "initialize",
                "params": {
                    "protocolVersion": "2025-03-26",
                    "capabilities": {},
                    "clientInfo": {"name": "kays-mail-doctor", "version": "0.1.0"},
                },
            }
        ).encode()
    try:
        with urlopen(Request(url, data=data, headers=headers), timeout=8) as response:
            if response.status != expected_status:
                return False
            if issuer is not None:
                metadata = json.loads(response.read(65536))
                return isinstance(metadata, dict) and metadata.get("issuer") == issuer
            return True
    except HTTPError as error:
        error.close()
        return error.code == expected_status and issuer is None
    except (OSError, URLError, ValueError):
        return False


def doctor(config: Path) -> bool:
    """diagnose containers, public routing, OAuth discovery and read-only mailbox access"""
    validate_existing(config)
    settings = json.loads((config / "settings.json").read_text())
    mcp_url, login_url = _origin(settings["mcp_url"]), _origin(settings["login_url"])
    passed = True

    def report(name: str, ok: bool, recovery: str) -> None:
        nonlocal passed
        passed = passed and ok
        print(("PASS " if ok else "FAIL ") + name)
        if not ok:
            print("  " + recovery)

    try:
        output = _capture(_compose_arguments(config, ["ps", "--all", "--format", "json"]))
        # Compose versions emit either an array or one JSON object per line
        rows = (
            json.loads(output)
            if output.startswith("[")
            else [json.loads(line) for line in output.splitlines() if line.strip()]
        )
        services = {row["Service"]: row for row in rows}
        required = {"mail", "gateway", "keycloak", "db"}
        healthy = required <= services.keys() and all(
            row.get("State") == "running" and row.get("Health") in (None, "", "healthy")
            for row in services.values()
        )
    except (ValueError, OSError, KeyError, TypeError, subprocess.TimeoutExpired):
        healthy = False
    report("Services", healthy, "Inspect Compose service status and restart the failing service.")
    report(
        "Public MCP authentication",
        _http_probe(mcp_url + "/mcp", 401),
        "Check the MCP hostname, tunnel routing and OAuth configuration; "
        "anonymous access must return 401.",
    )
    report(
        "MCP discovery",
        _http_probe(mcp_url + "/.well-known/oauth-authorization-server", 200, mcp_url + "/"),
        "Route the MCP hostname through the gateway and check its public HTTPS certificate.",
    )
    issuer = login_url + "/realms/mail"
    report(
        "Login discovery",
        _http_probe(issuer + "/.well-known/openid-configuration", 200, issuer),
        "Check the login hostname route, Keycloak readiness and its configured issuer.",
    )
    probe = (
        "from imap_mcp.config import load_settings\n"
        "from imap_mcp.imap_client import ImapClient\n"
        "with ImapClient(load_settings()) as client:\n"
        "    if not client.list_mailboxes():\n"
        "        raise SystemExit(1)\n"
    )
    try:
        _capture(_compose_arguments(config, ["exec", "-T", "mail", "python", "-c", probe]))
        mailbox_ok = True
    except (ValueError, OSError, subprocess.TimeoutExpired):
        mailbox_ok = False
    report(
        "Mailbox access",
        mailbox_ok,
        "Check the IMAP host, app-specific password, allowed folders "
        "and outbound TLS connectivity.",
    )
    # calendars are optional; inspect only the setting's presence, never print private values
    if re.search(r"(?m)^[ \t]*CALDAV_URL=['\"]?[^'\"\s]", (config / "mail.env").read_text()):
        probe = (
            "from imap_mcp.config import load_settings\n"
            "from imap_mcp.caldav_client import CalDavClient\n"
            "with CalDavClient(load_settings()) as client:\n"
            "    if not client.list_calendars():\n"
            "        raise SystemExit(1)\n"
        )
        try:
            _capture(_compose_arguments(config, ["exec", "-T", "mail", "python", "-c", probe]))
            calendar_ok = True
        except (ValueError, OSError, subprocess.TimeoutExpired):
            calendar_ok = False
        report(
            "Calendar access",
            calendar_ok,
            "Check the CALDAV_ settings in mail.env, then recreate the reader. iCloud needs the "
            "Apple Account email as CALDAV_USERNAME.",
        )
    print("Client OAuth login and search/read still need a check from your connected client.")
    return passed


def main(argv: list[str] | None = None) -> int:
    """parse setup options, collect secrets when needed, and optionally start services"""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--config-dir",
        type=Path,
        default=Path(os.environ.get("XDG_CONFIG_HOME", Path.home() / ".config")) / "kays-mail-mcp",
    )
    modes = parser.add_mutually_exclusive_group()
    modes.add_argument("--check", action="store_true", help="check prerequisites without changes")
    modes.add_argument("--no-start", action="store_true", help="prepare configuration only")
    modes.add_argument(
        "--upgrade", action="store_true", help="upgrade only the source-built reader"
    )
    modes.add_argument("--upgrade-release", metavar="TAG", help="upgrade the reader to a release")
    modes.add_argument(
        "--doctor", action="store_true", help="diagnose services, HTTPS, OAuth and IMAP"
    )
    modes.add_argument(
        "--configure-sessions",
        action="store_true",
        help="apply session limits to an existing realm",
    )
    parser.add_argument("--session-max-days", help="maximum connection lifetime in days [180]")
    parser.add_argument(
        "--session-idle-days", help="days without a token refresh before expiry [90]"
    )
    parser.add_argument(
        "--public", action="store_true", help="enable a separately configured Cloudflare Tunnel"
    )
    args = parser.parse_args(argv)
    managing = (
        args.upgrade or args.upgrade_release is not None or args.doctor or args.configure_sessions
    )
    if args.public and managing:
        parser.error("--public cannot be combined with a management operation")
    try:
        # a check-only invocation validates available tooling and existing files without setup
        prerequisites()
        config = args.config_dir.absolute()
        if (
            (args.session_max_days or args.session_idle_days)
            and not args.configure_sessions
            and (managing or args.check or (config / "settings.json").exists())
        ):
            raise ValueError("Use --configure-sessions to change an existing installation's limits")
        if managing:
            if not (config / "settings.json").exists():
                raise ValueError("No installation found; run ./setup.sh first")
            if args.configure_sessions:
                configure_sessions(
                    config, args.session_max_days or "180", args.session_idle_days or "90"
                )
                return 0
            if args.doctor:
                return 0 if doctor(config) else 1
            if args.upgrade_release is not None:
                upgrade_release(config, args.upgrade_release)
            else:
                upgrade(config)
            return 0
        if args.check:
            if (config / "settings.json").exists():
                validate_existing(config)
            print("Prerequisites checked. No services or configuration changed.")
            return 0
        if not (config / "settings.json").exists():
            # prompt only on a terminal so secret entry stays hidden and intentional
            if not sys.stdin.isatty():
                raise ValueError(
                    "Initial setup needs an interactive terminal for hidden password entry"
                )
            print(
                "Private setup: passwords stay on this server. Use a dedicated mail app password."
            )
            data = {
                "session_max_days": args.session_max_days or "180",
                "session_idle_days": args.session_idle_days or "90",
                "mcp_url": input("MCP HTTPS URL: ").strip(),
                "login_url": input("Login HTTPS URL (different hostname): ").strip(),
                "login_email": input("Login email: ").strip(),
                "imap_host": input("IMAP host [imap.mail.me.com]: ").strip() or "imap.mail.me.com",
                "imap_username": input(
                    "IMAP username (underlying iCloud address for iCloud): "
                ).strip(),
                "mailboxes": input("Mailboxes [INBOX]: ").strip() or "INBOX",
                "redirect_uris": input(
                    "Allowed client callback URLs, comma-separated "
                    "[local Codex + ChatGPT web + Claude]:"
                ).strip()
                or DEFAULT_REDIRECT_URIS,
            }
            calendar_url = input("CalDAV URL for calendars (iCloud: https://caldav.icloud.com) "
                                 "[skip]: ").strip()
            if calendar_url:
                print("Calendars sign in with the same app-specific password as mail.")
                data["caldav_url"] = calendar_url
                data["caldav_username"] = (
                    input("Calendar username (Apple Account email for iCloud) "
                          "[same as IMAP]: ").strip()
                    or data["imap_username"]
                )
                data["calendars"] = input("Calendar names, or * for all [*]: ").strip() or "*"
                data["calendar_timezone"] = (
                    input("Your time zone, e.g. America/New_York [UTC]: ").strip() or "UTC"
                )
            password = getpass.getpass("Mail app-specific password: ")
            login_password = getpass.getpass("New MCP login password (12+ characters): ")
            if login_password != getpass.getpass("Confirm MCP login password: "):
                raise ValueError("Login passwords did not match")
            prepare(config, data, password, login_password)
        validate_existing(config)
        if args.no_start:
            print(f"Private configuration prepared at {config}. Services were not started.")
            return 0
        prebuilt = _has_managed_release(config) or bool(read_release_images(ROOT))
        build_mode = "--no-build" if prebuilt else "--build"
        # wait for health checks before deleting the one-time plaintext Keycloak import
        compose(config, ["up", "-d", build_mode, "--wait", "--wait-timeout", "240"])
        # remove the plaintext bootstrap credential after Keycloak imports and hashes it
        (config / "bootstrap/mail-realm.json").unlink(missing_ok=True)
        if args.public:
            token_file = config / "secrets/tunnel_token"
            if not token_file.exists():
                print(
                    "First create a Cloudflare Tunnel and route BOTH hostnames to http://gateway:8080."
                )
                print("See docs/quickstart.md. The gateway blocks identity administration paths.")
                _write(
                    token_file, _clean(getpass.getpass("Cloudflare tunnel token: "), "tunnel token")
                )
            compose(config, ["--profile", "public", "up", "-d", "tunnel"])
        print("Services started. Public connectivity and client login still need verification.")
        return 0
    except ValueError as exc:
        print(str(exc), file=sys.stderr)
        return 1
    except (OSError, EOFError, KeyboardInterrupt, subprocess.TimeoutExpired):
        print(
            "Setup could not finish. Check prerequisites and inputs; existing state is preserved.",
            file=sys.stderr,
        )
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
