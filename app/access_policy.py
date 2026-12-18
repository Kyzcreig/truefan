"""Who may reach the dashboard and whether a write needs the UI token.

Two settings, both read from the environment at import time (a change is a container recreate, not a code change):

TRUEFAN_ALLOWED_SOURCES
    Comma- or space-separated client networks in canonical CIDR form (``10.37.10.0/24``). When set, every request
    whose TCP peer is in none of them is refused with 403 before any route runs, the read-only pages included.
    Loopback (127.0.0.0/8, ::1) is always admitted so the container's own healthcheck keeps working. The peer is
    ``request.remote_addr`` as gunicorn reports it; ``X-Forwarded-For`` and friends are never read, so a client
    cannot claim an allowed address in a header. Empty or unset = no source restriction (the behaviour before this
    setting existed). An entry that is not a canonical CIDR stops the process at start-up: a typo must not quietly
    open or close the site.

TRUEFAN_UI_WRITE_TOKEN_REQUIRED
    ``true`` (default) or ``false``. ``false`` lets the browser write endpoints run without the bearer token, but
    only while TRUEFAN_ALLOWED_SOURCES is set: with no source allowlist the token stays required, so turning the
    token off can never leave control open to every address. Any other value is a start-up error.

The control agent's own token (core -> control) is not touched by either setting.
"""

from __future__ import annotations

import ipaddress
import os
import re

ALLOWED_SOURCES_ENV = "TRUEFAN_ALLOWED_SOURCES"
TOKEN_REQUIRED_ENV = "TRUEFAN_UI_WRITE_TOKEN_REQUIRED"

_LOOPBACK = (ipaddress.ip_network("127.0.0.0/8"), ipaddress.ip_network("::1/128"))
_TRUE = {"1", "true", "yes", "on"}
_FALSE = {"0", "false", "no", "off"}
_MAX_NETWORKS = 64


class AccessPolicyError(ValueError):
    """The access settings are malformed; the core refuses to start."""


def parse_allowed_sources(raw: str | None) -> tuple:
    entries = [item for item in re.split(r"[,\s]+", (raw or "").strip()) if item]
    if len(entries) > _MAX_NETWORKS:
        raise AccessPolicyError(f"{ALLOWED_SOURCES_ENV} lists more than {_MAX_NETWORKS} networks")
    networks = []
    for entry in entries:
        if "/" not in entry:
            raise AccessPolicyError(f"{ALLOWED_SOURCES_ENV} entry {entry!r} is not a CIDR network such as 10.37.10.0/24")
        try:
            network = ipaddress.ip_network(entry, strict=True)
        except ValueError as exc:
            raise AccessPolicyError(f"{ALLOWED_SOURCES_ENV} entry {entry!r} is not a CIDR network ({exc})") from None
        if str(network) != entry.lower():
            raise AccessPolicyError(f"{ALLOWED_SOURCES_ENV} entry {entry!r} is not canonical; write {str(network)!r}")
        if network in networks:
            raise AccessPolicyError(f"{ALLOWED_SOURCES_ENV} entry {entry!r} is listed twice")
        networks.append(network)
    return tuple(networks)


def parse_token_required(raw: str | None) -> bool:
    value = (raw or "").strip().lower()
    if not value or value in _TRUE:
        return True
    if value in _FALSE:
        return False
    raise AccessPolicyError(f"{TOKEN_REQUIRED_ENV} must be true or false, not {raw!r}")


def _address(remote_addr: str | None):
    try:
        address = ipaddress.ip_address((remote_addr or "").split("%", 1)[0])
    except ValueError:
        return None
    mapped = getattr(address, "ipv4_mapped", None)
    return mapped or address


class AccessPolicy:
    def __init__(self, allowed_sources: tuple = (), token_required_setting: bool = True):
        self.allowed_sources = tuple(allowed_sources)
        self.token_required_setting = bool(token_required_setting)

    @classmethod
    def from_env(cls, environ=None) -> "AccessPolicy":
        env = os.environ if environ is None else environ
        return cls(parse_allowed_sources(env.get(ALLOWED_SOURCES_ENV)), parse_token_required(env.get(TOKEN_REQUIRED_ENV)))

    @property
    def restricts_sources(self) -> bool:
        return bool(self.allowed_sources)

    @property
    def write_token_required(self) -> bool:
        # Token off is honoured only behind a source allowlist (fail closed otherwise).
        return self.token_required_setting or not self.restricts_sources

    def source_allowed(self, remote_addr: str | None) -> bool:
        if not self.restricts_sources:
            return True
        address = _address(remote_addr)
        if address is None:
            return False
        if any(address in network for network in _LOOPBACK if network.version == address.version):
            return True
        return any(address in network for network in self.allowed_sources if network.version == address.version)

    def describe(self) -> dict:
        return {
            "write_token_required": self.write_token_required,
            "source_allowlist": [str(network) for network in self.allowed_sources],
        }
