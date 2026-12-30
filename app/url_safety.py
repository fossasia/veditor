"""URL and IP validation helpers to mitigate SSRF on outbound HTTP requests."""

from __future__ import annotations

import socket
from enum import StrEnum
from ipaddress import IPv4Address, IPv6Address, IPv6Network, ip_address
from urllib.parse import urlsplit


class AllowedURLScheme(StrEnum):
    HTTP = 'http'
    HTTPS = 'https'


class DNSResolutionError(ValueError):
    """Raised when a target hostname cannot be resolved via DNS."""


_ALLOWED_SCHEMES = frozenset(AllowedURLScheme)
_NAT64_WELL_KNOWN_PREFIX = IPv6Network('64:ff9b::/96')

type IPAddress = IPv4Address | IPv6Address


def _is_disallowed_ip(ip_obj: IPAddress) -> bool:
    return (
        not ip_obj.is_global
        or ip_obj.is_multicast
        or ip_obj.is_private
        or ip_obj.is_loopback
        or ip_obj.is_link_local
        or ip_obj.is_reserved
        or ip_obj.is_unspecified
        or (isinstance(ip_obj, IPv6Address) and ip_obj.is_site_local)
    )


def _expand_ip_candidates(ip_obj: IPAddress) -> list[IPAddress]:
    if isinstance(ip_obj, IPv6Address):
        if ip_obj.ipv4_mapped is not None:
            return [ip_obj, ip_obj.ipv4_mapped]
        if ip_obj in _NAT64_WELL_KNOWN_PREFIX:
            return [IPv4Address(ip_obj.packed[-4:])]
    return [ip_obj]


def _check_ip_obj(ip_obj: IPAddress, display: str) -> None:
    for candidate in _expand_ip_candidates(ip_obj):
        if _is_disallowed_ip(candidate):
            raise ValueError(
                f'Requests to private, loopback, link-local, or special IP addresses ({display}) are not allowed'
            )


def reject_control_chars(url: str) -> None:
    """Reject any ASCII control character (including CR, LF, TAB, and DEL)."""
    if any(ord(ch) < 0x20 or ord(ch) == 0x7F for ch in url):
        raise ValueError('URL must not contain control characters')


def validate_http_url_syntax(url: str) -> tuple[str, str]:
    """Validate URL scheme, hostname, port, whitespace, and control characters."""
    if not isinstance(url, str) or not url:
        raise ValueError('Invalid URL: URL must be a non-empty string')
    reject_control_chars(url)
    if url != url.strip():
        raise ValueError('URL must not contain leading or trailing whitespace')

    try:
        parsed = urlsplit(url)
    except ValueError as exc:
        raise ValueError(f'Invalid URL: {exc}') from exc

    if parsed.scheme.lower() not in _ALLOWED_SCHEMES:
        raise ValueError(
            'Webhook URL must be a valid HTTP or HTTPS URL with a valid host'
        )

    hostname = parsed.hostname
    if not hostname:
        raise ValueError('Invalid URL: missing hostname')

    try:
        _ = parsed.port
    except ValueError as exc:
        raise ValueError(f'Invalid URL port: {exc}') from exc

    return url, hostname


def validate_public_http_url(url: str) -> None:
    """Validate that an HTTP/HTTPS URL resolves only to public, globally routable IPs.

    Rejects disallowed schemes, control characters, leading/trailing whitespace,
    missing hostnames, malformed ports, scoped IPv6 zone IDs, and loopback,
    private, link-local, site-local, CGNAT, reserved, unspecified, or multicast
    addresses (including IPv4-mapped IPv6 and NAT64 well-known prefix addresses).
    Raises DNSResolutionError (a ValueError subclass) on empty DNS results or
    lookup failures.
    """
    _, hostname = validate_http_url_syntax(url)

    stripped_host = hostname.strip('[]')
    if '%' in stripped_host:
        raise ValueError(
            f'Requests to scoped IPv6 addresses ({hostname}) are not allowed'
        )

    try:
        raw_ip = ip_address(stripped_host)
    except ValueError:
        raw_ip = None

    if raw_ip is not None:
        _check_ip_obj(raw_ip, hostname)

    try:
        addr_info = socket.getaddrinfo(hostname, None)
    except socket.gaierror as exc:
        raise DNSResolutionError(
            f"Could not resolve host '{hostname}': {exc.strerror or exc}"
        ) from exc
    except OSError as exc:
        raise DNSResolutionError(f"Could not resolve host '{hostname}': {exc}") from exc

    if not addr_info:
        raise DNSResolutionError(f"Could not resolve host '{hostname}'")

    for item in addr_info:
        sockaddr = item[4]
        ip_str = str(sockaddr[0])
        if '%' in ip_str:
            raise ValueError(
                f'Requests to scoped IPv6 addresses ({ip_str}) are not allowed'
            )
        try:
            ip_obj = ip_address(ip_str)
        except ValueError as exc:
            raise ValueError(f'Invalid IP address resolved for host: {ip_str}') from exc

        _check_ip_obj(ip_obj, ip_str)
