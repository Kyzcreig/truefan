"""Who may reach the dashboard and who may write.

There is no write token (owner's order 2026-12-31, Discord 1588265383725633749): whoever can reach the page can use
the fan controls. What stands in front of a write is the network (the .ace front door's ``allow_sources`` and the
Studio's tailnet relay) and, for a client that goes to this port directly, the two lists below. They are address and
name checks, not authentication.

Both are read from the environment at import time (a change is a container recreate, not a code change). Writes are
refused with 403 until BOTH are set, so an unconfigured install can be read but not controlled:

TRUEFAN_ALLOWED_SOURCES
    Comma- or space-separated client networks in canonical CIDR form (``10.37.10.0/24``). When set, every request
    whose TCP peer is in none of them is refused with 403 before any route runs, the read-only pages included.
    Loopback (127.0.0.0/8, ::1) is always admitted so the container's own healthcheck keeps working. The peer is
    ``request.remote_addr`` as gunicorn reports it; ``X-Forwarded-For`` and friends are never read, so a client
    cannot claim an allowed address in a header. Empty or unset = any address may read, nobody may write. An entry
    that is not a canonical CIDR stops the process at start-up: a typo must not quietly open or close the site. So
    does a non-blank value that yields no network at all (``","``): it is a typo, not "unset".

    Every entry must be at least as narrow as /8 (IPv4) or /16 (IPv6); a broader entry (``0.0.0.0/0``, ``::/0``,
    ``10.0.0.0/7`` ...) stops the core at start-up, because such a list does not really exclude anyone. With at most
    64 entries of /8 or narrower the list cannot cover a whole address family.

TRUEFAN_ALLOWED_HOSTS
    Comma- or space-separated ``Host`` header values a write may carry: a lower-case DNS name or IPv4 address,
    optionally with ``:port`` (``fans.nas.ace``, ``10.37.10.159:30082``). An entry without a port also matches that
    name on the default ports (``:80``, ``:443``); an entry with a port matches only that port. No wildcards. Checked
    only on write routes; reads are not affected. A malformed entry stops the core at start-up.

    Why: DNS rebinding. A hostile page whose own name is re-pointed at this server's address is same-origin to the
    browser, so the Origin and Sec-Fetch-Site checks pass; its requests still carry the hostile name in ``Host``.
    The house resolvers do not refuse private answers for public names (measured 2026-12-19: AdGuard, its replicas,
    the UniFi gateway and NextDNS all return 10.37.10.159 for ``10.37.10.159.nip.io``), so this check is the guard.

Browser writes must also look same-origin: see ``cross_site_write_refusal``. The control agent's own token
(core -> control) is a different thing and stays.
"""

from __future__ import annotations

import ipaddress
import os
import re

ALLOWED_SOURCES_ENV = "TRUEFAN_ALLOWED_SOURCES"
ALLOWED_HOSTS_ENV = "TRUEFAN_ALLOWED_HOSTS"

_LOOPBACK = (ipaddress.ip_network("127.0.0.0/8"), ipaddress.ip_network("::1/128"))
_MAX_NETWORKS = 64
_MAX_HOSTS = 32
_HOST_LABEL = r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?"
_HOST_ENTRY = re.compile(rf"^(?P<name>{_HOST_LABEL}(?:\.{_HOST_LABEL})*)(?::(?P<port>[1-9][0-9]{{0,4}}))?$")
_DEFAULT_PORTS = {"80", "443"}
# An allowlist entry must be at least this narrow (see the module docstring).
_MIN_PREFIX = {4: 8, 6: 16}


class AccessPolicyError(ValueError):
    """The access settings are malformed; the core refuses to start."""


def parse_allowed_sources(raw: str | None) -> tuple:
    entries = [item for item in re.split(r"[,\s]+", (raw or "").strip()) if item]
    if not entries and (raw or "").strip():
        # "," or ", ," is a typo, not "unset": failing open here would drop the restriction silently.
        raise AccessPolicyError(f"{ALLOWED_SOURCES_ENV} is set but lists no network ({raw!r})")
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


def parse_allowed_hosts(raw: str | None) -> tuple:
    entries = [item for item in re.split(r"[,\s]+", (raw or "").strip()) if item]
    if not entries and (raw or "").strip():
        raise AccessPolicyError(f"{ALLOWED_HOSTS_ENV} is set but lists no host ({raw!r})")
    if len(entries) > _MAX_HOSTS:
        raise AccessPolicyError(f"{ALLOWED_HOSTS_ENV} lists more than {_MAX_HOSTS} hosts")
    hosts = []
    for entry in entries:
        match = _HOST_ENTRY.match(entry)
        if match is None or entry != entry.lower():
            raise AccessPolicyError(
                f"{ALLOWED_HOSTS_ENV} entry {entry!r} is not a lower-case host or host:port such as fans.nas.ace"
            )
        port = match.group("port")
        if port is not None and int(port) > 65535:
            raise AccessPolicyError(f"{ALLOWED_HOSTS_ENV} entry {entry!r} has a port above 65535")
        if entry in hosts:
            raise AccessPolicyError(f"{ALLOWED_HOSTS_ENV} entry {entry!r} is listed twice")
        hosts.append(entry)
    return tuple(hosts)


def _address(remote_addr: str | None):
    try:
        address = ipaddress.ip_address((remote_addr or "").split("%", 1)[0])
    except ValueError:
        return None
    mapped = getattr(address, "ipv4_mapped", None)
    return mapped or address


def _too_broad(networks) -> list:
    return [network for network in networks if network.prefixlen < _MIN_PREFIX[network.version]]


def _own_origins(headers, scheme: str, host: str) -> set:
    # The scheme the browser used: the request's own, or the one a TLS-terminating front door reports in
    # X-Forwarded-Proto (the .ace front door sets it). The header only widens the accepted SCHEME for the same Host;
    # a cross-origin browser page cannot set it without a preflight this server never answers.
    schemes = {(scheme or "http").lower()}
    forwarded = (headers.get("X-Forwarded-Proto") or "").split(",", 1)[0].strip().lower()
    if forwarded in {"http", "https"}:
        schemes.add(forwarded)
    host = (host or "").strip().lower()
    origins = set()
    for each in schemes:
        origins.add(f"{each}://{host}")
        default_port = ":443" if each == "https" else ":80"
        if host.endswith(default_port):
            origins.add(f"{each}://{host[: -len(default_port)]}")
    return origins


class AccessPolicy:
    def __init__(self, allowed_sources: tuple = (), allowed_hosts: tuple = ()):
        self.allowed_sources = tuple(allowed_sources)
        self.allowed_hosts = tuple(allowed_hosts)
        broad = _too_broad(self.allowed_sources)
        if broad:
            raise AccessPolicyError(
                f"every {ALLOWED_SOURCES_ENV} entry must be /8 or narrower (IPv4) or /16 or narrower (IPv6); "
                f"too broad: {', '.join(str(network) for network in broad)}"
            )

    @classmethod
    def from_env(cls, environ=None) -> "AccessPolicy":
        env = os.environ if environ is None else environ
        return cls(
            parse_allowed_sources(env.get(ALLOWED_SOURCES_ENV)),
            parse_allowed_hosts(env.get(ALLOWED_HOSTS_ENV)),
        )

    @property
    def restricts_sources(self) -> bool:
        return bool(self.allowed_sources)

    @property
    def writes_enabled(self) -> bool:
        # Fail closed: with either list missing nothing would limit who may drive the fans.
        return self.restricts_sources and bool(self.allowed_hosts)

    def host_allowed(self, host: str | None) -> bool:
        """True when the request's Host header names this server as listed in TRUEFAN_ALLOWED_HOSTS."""
        value = (host or "").strip().lower()
        name, sep, port = value.rpartition(":") if ":" in value else (value, "", "")
        name = name.rstrip(".")
        if not name:
            return False
        candidates = {f"{name}:{port}"} if sep else {name}
        if not sep or port in _DEFAULT_PORTS:
            candidates.add(name)
        return any(candidate in self.allowed_hosts for candidate in candidates)

    def source_allowed(self, remote_addr: str | None) -> bool:
        if not self.restricts_sources:
            return True
        address = _address(remote_addr)
        if address is None:
            return False
        if any(address in network for network in _LOOPBACK if network.version == address.version):
            return True
        return any(address in network for network in self.allowed_sources if network.version == address.version)

    def cross_site_write_refusal(self, headers, scheme: str, host: str):
        """Return (status, code, message) when a write looks cross-site, else None.

        A browser on an allowed address can be driven by another site's page. Rules: Sec-Fetch-Site ``cross-site`` is
        refused; an ``Origin`` header that does not equal this request's own scheme://host is refused; a body that is
        not ``application/json`` is refused (415), which forces a CORS preflight on any cross-origin fetch, and this
        server answers no preflight.
        A request carrying neither Origin nor Sec-Fetch-Site (curl, scripts) passes on the source allowlist alone.
        """
        fetch_site = (headers.get("Sec-Fetch-Site") or "").strip().lower()
        if fetch_site and fetch_site not in {"same-origin", "same-site", "none"}:
            return 403, "cross_site_request", "Cross-site write requests are refused"
        origin = headers.get("Origin")
        if origin is not None and origin.strip().lower() not in _own_origins(headers, scheme, host):
            return 403, "cross_origin_request", "Write requests must come from this dashboard's own origin"
        content_type = (headers.get("Content-Type") or "").split(";", 1)[0].strip().lower()
        if content_type != "application/json":
            return 415, "unsupported_media_type", "Write requests must send Content-Type: application/json"
        return None

    def describe(self) -> dict:
        return {
            "writes_enabled": self.writes_enabled,
            "source_allowlist": [str(network) for network in self.allowed_sources],
            "host_allowlist": list(self.allowed_hosts),
        }
