import socket
from unittest.mock import patch

import pytest

from app.url_safety import (
    DNSResolutionError,
    validate_http_url_syntax,
    validate_public_http_url,
)


PUBLIC_ADDR_INFO = [(socket.AF_INET, socket.SOCK_STREAM, 6, '', ('93.184.216.34', 0))]


@pytest.mark.parametrize(
    'url',
    [
        'ftp://93.184.216.34/hook',
        'file:///etc/passwd',
        'gopher://93.184.216.34/hook',
        'http://:8000/hook',
        'http://user:pass@/hook',
        ' https://93.184.216.34/hook',
        'https://93.184.216.34/hook ',
        'https://93.184.216.34/hook\r\n',
        'https://93.184.216.34/hook\t',
        'https://93.184.216.34/\x00hook',
        'https://93.184.216.34:99999/hook',
        'https://93.184.216.34:abc/hook',
        '',
    ],
)
def test_validate_http_url_syntax_rejects_invalid_urls(url: str) -> None:
    with pytest.raises(ValueError):
        validate_http_url_syntax(url)


@pytest.mark.parametrize(
    'url',
    [
        'ftp://93.184.216.34/hook',
        'file:///etc/passwd',
        'gopher://93.184.216.34/hook',
        'http://:8000/hook',
        'http://user:pass@/hook',
        ' https://93.184.216.34/hook',
        'https://93.184.216.34/hook\r\n',
        'https://93.184.216.34:99999/hook',
        'http://[fe80::1%25eth0]/hook',
    ],
)
def test_validate_public_http_url_rejects_bad_syntax_without_dns(url: str) -> None:
    with (
        patch('app.url_safety.socket.getaddrinfo') as mock_gai,
        pytest.raises(ValueError),
    ):
        validate_public_http_url(url)
    mock_gai.assert_not_called()


@pytest.mark.parametrize(
    'ip',
    [
        '127.0.0.1',
        '0.0.0.0',
        '10.0.0.1',
        '172.16.0.1',
        '192.168.1.1',
        '100.64.0.1',
        '169.254.169.254',
        '192.0.2.1',
        '224.0.0.1',
        '240.0.0.1',
        '::1',
        '::',
        '::ffff:127.0.0.1',
        '64:ff9b::127.0.0.1',
        '64:ff9b:1::127.0.0.1',
        'fe80::1',
        'fec0::1',
        'fc00::1',
        'ff02::1',
    ],
)
def test_validate_public_http_url_rejects_raw_non_global_ips(ip: str) -> None:
    host = f'[{ip}]' if ':' in ip else ip
    with (
        patch(
            'app.url_safety.socket.getaddrinfo', return_value=PUBLIC_ADDR_INFO
        ) as mock_gai,
        pytest.raises(ValueError, match='not allowed'),
    ):
        validate_public_http_url(f'http://{host}/hook')
    mock_gai.assert_not_called()


@pytest.mark.parametrize(
    'ip',
    [
        '127.0.0.1',
        '0.0.0.0',
        '10.0.0.5',
        '100.64.0.1',
        '169.254.169.254',
        '224.0.0.1',
        '240.0.0.1',
        '::1',
        '::',
        '::ffff:127.0.0.1',
        '64:ff9b::127.0.0.1',
        '64:ff9b:1::127.0.0.1',
        'fe80::1',
        'fec0::1',
        'fc00::1',
        'fe80::1%eth0',
    ],
)
def test_validate_public_http_url_rejects_resolved_non_global_ips(ip: str) -> None:
    family = socket.AF_INET6 if ':' in ip else socket.AF_INET
    with (
        patch(
            'app.url_safety.socket.getaddrinfo',
            return_value=[(family, socket.SOCK_STREAM, 6, '', (ip, 0))],
        ),
        pytest.raises(ValueError, match='not allowed'),
    ):
        validate_public_http_url('https://hook.example.com/events')


def test_validate_public_http_url_rejects_mixed_public_and_private_dns() -> None:
    with (
        patch(
            'app.url_safety.socket.getaddrinfo',
            return_value=[
                (socket.AF_INET, socket.SOCK_STREAM, 6, '', ('93.184.216.34', 0)),
                (socket.AF_INET, socket.SOCK_STREAM, 6, '', ('10.0.0.5', 0)),
            ],
        ),
        pytest.raises(ValueError, match='10.0.0.5'),
    ):
        validate_public_http_url('https://dual.example.com/hook')


def test_validate_public_http_url_fails_closed_on_empty_dns_and_gaierror() -> None:
    with (
        patch('app.url_safety.socket.getaddrinfo', return_value=[]),
        pytest.raises(DNSResolutionError, match='Could not resolve host'),
    ):
        validate_public_http_url('https://empty.example.com/hook')

    with (
        patch(
            'app.url_safety.socket.getaddrinfo',
            side_effect=socket.gaierror(-2, 'Name not known'),
        ),
        pytest.raises(DNSResolutionError, match='Name not known'),
    ):
        validate_public_http_url('https://missing.example.com/hook')


def test_validate_public_http_url_accepts_public_nat64_address() -> None:
    nat64_public = '64:ff9b::808:808'
    with patch(
        'app.url_safety.socket.getaddrinfo',
        return_value=[(socket.AF_INET6, socket.SOCK_STREAM, 6, '', (nat64_public, 0))],
    ):
        validate_public_http_url(f'http://[{nat64_public}]/hook')
        validate_public_http_url('https://nat64.example.com/hook')


@pytest.mark.parametrize(
    'url',
    [
        'https://example.com/webhook',
        'http://93.184.216.34:8080/hook',
        'https://[2606:2800:220:1:248:1893:25c8:1946]/hook',
    ],
)
def test_validate_public_http_url_accepts_valid_public_urls(url: str) -> None:
    family = socket.AF_INET6 if '[' in url else socket.AF_INET
    resolved_ip = (
        '2606:2800:220:1:248:1893:25c8:1946'
        if family == socket.AF_INET6
        else '93.184.216.34'
    )
    with patch(
        'app.url_safety.socket.getaddrinfo',
        return_value=[(family, socket.SOCK_STREAM, 6, '', (resolved_ip, 0))],
    ):
        validate_public_http_url(url)
