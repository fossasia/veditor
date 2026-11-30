"""Structured JSON logging, correlation context, and PII/secret redaction."""

from __future__ import annotations

import json
import logging
import re
import sys
import urllib.parse
import uuid
from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from datetime import UTC, datetime
from typing import Any, TextIO


_LOG_CONTEXT: ContextVar[dict[str, Any] | None] = ContextVar(
    'veditor_log_context', default=None
)

_SAFE_REQUEST_ID = re.compile(r'^[A-Za-z0-9._-]{1,64}$')
_LOG_SAFE_HOST = re.compile(r'[\w.-]+|[0-9a-fA-F:.]+(%[\w.-]+)?')
_EMAIL_RE = re.compile(r'\b[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}\b')
_BEARER_RE = re.compile(r'(?i)\bBearer\s+[A-Za-z0-9\-._~+/]+=*')
_JWT_RE = re.compile(r'\beyJ[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{4,}\b')
_URL_RE = re.compile(r'https?://[^\s\'"<>)]+')
_SECRET_KV_RE = re.compile(
    r'(?i)\b(password|passwd|secret|webhook_secret|api_key|x-api-key|'
    r'token|access_token|refresh_token|session_secret|authorization|cookie)'
    r'\s*([:=])\s*([^\s,;]+)'
)

_SENSITIVE_FIELDS = frozenset(
    {
        'email',
        'speaker_email',
        'recipient',
        'password',
        'passwd',
        'hashed_password',
        'secret',
        'webhook_secret',
        'session_secret',
        'api_key',
        'hashed_key',
        'token',
        'access_token',
        'refresh_token',
        'sso_token',
        'authorization',
        'cookie',
        'headers',
        'body',
    }
)
_STANDARD_ATTRS = frozenset(vars(logging.makeLogRecord({}))) | {
    'message',
    'asctime',
    'taskName',
}
_HANDLER_TAG = '_veditor_structured_handler'


def new_request_id() -> str:
    return uuid.uuid4().hex[:16]


def sanitize_request_id(value: str | None) -> str | None:
    candidate = value.strip() if isinstance(value, str) else ''
    return candidate if _SAFE_REQUEST_ID.fullmatch(candidate) else None


def get_log_context() -> dict[str, Any]:
    ctx = _LOG_CONTEXT.get()
    return dict(ctx) if ctx else {}


@contextmanager
def log_context(**fields: Any) -> Iterator[None]:
    """Bind non-None correlation fields into ContextVar for a block."""
    current = _LOG_CONTEXT.get()
    updated = dict(current) if current else {}
    for k, v in fields.items():
        if v is not None:
            updated[k] = v
    token = _LOG_CONTEXT.set(updated)
    try:
        yield
    finally:
        _LOG_CONTEXT.reset(token)


def set_log_context(**fields: Any) -> None:
    """Update active log_context fields (no-op when outside log_context)."""
    current = _LOG_CONTEXT.get()
    if current is None:
        return
    for k, v in fields.items():
        if v is not None:
            current[k] = v


def redact_url(url: object, *, keep_path: bool = False) -> str:
    """Return scheme://host[:port] (plus path if keep_path), dropping credentials and query."""
    if not isinstance(url, str):
        return '<invalid url>'
    try:
        parts = urllib.parse.urlsplit(url)
        host = parts.hostname or ''
        if not _LOG_SAFE_HOST.fullmatch(host):
            return '<invalid url>'
        if ':' in host:
            host = f'[{host}]'
        if parts.port is not None:
            host = f'{host}:{parts.port}'
    except ValueError:
        return '<invalid url>'
    return urllib.parse.urlunsplit(
        (parts.scheme, host, parts.path if keep_path else '', '', '')
    )


def redact_text(value: str) -> str:
    """Scrub emails, Bearer/JWT tokens, secret pairs, and URL credentials/queries."""
    if not value:
        return value
    scrubbed = _BEARER_RE.sub('Bearer [REDACTED]', value)
    scrubbed = _JWT_RE.sub('[REDACTED_JWT]', scrubbed)
    scrubbed = _SECRET_KV_RE.sub(r'\1\2[REDACTED]', scrubbed)
    scrubbed = _URL_RE.sub(lambda m: redact_url(m.group(0), keep_path=True), scrubbed)
    return _EMAIL_RE.sub('[REDACTED_EMAIL]', scrubbed)


def _sanitize(key: str, value: Any) -> Any:
    if key.lower() in _SENSITIVE_FIELDS:
        return '[REDACTED]'
    if isinstance(value, str):
        return redact_text(value)
    if isinstance(value, dict):
        return {str(k): _sanitize(str(k), v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [_sanitize(key, item) for item in value]
    return value


class RedactingJSONFormatter(logging.Formatter):
    """Formats log records as single-line JSON with correlation IDs and redaction."""

    def format(self, record: logging.LogRecord) -> str:
        ts = datetime.fromtimestamp(record.created, tz=UTC).isoformat(
            timespec='milliseconds'
        )
        payload: dict[str, Any] = {
            'ts': ts[:-6] + 'Z' if ts.endswith('+00:00') else ts,
            'level': record.levelname,
            'logger': record.name,
            'message': redact_text(record.getMessage()),
        }
        for k, v in get_log_context().items():
            if v is not None:
                payload[k] = _sanitize(k, v)
        for k, v in record.__dict__.items():
            if k not in _STANDARD_ATTRS and not k.startswith('_') and v is not None:
                payload[k] = _sanitize(k, v)
        if record.exc_info and record.exc_info[0] is not None:
            payload['error_type'] = record.exc_info[0].__name__
            payload['traceback'] = redact_text(self.formatException(record.exc_info))
        return json.dumps(payload, default=str, ensure_ascii=True)


def configure_logging(
    level: str = 'INFO',
    stream: TextIO | None = None,
) -> logging.Logger:
    """Configure structured JSON logging on the 'app' logger idempotently."""
    numeric_level = getattr(logging, level.strip().upper(), logging.INFO)
    if not isinstance(numeric_level, int):
        numeric_level = logging.INFO

    app_logger = logging.getLogger('app')
    app_logger.handlers = [
        h for h in app_logger.handlers if not getattr(h, _HANDLER_TAG, False)
    ]
    handler = logging.StreamHandler(stream or sys.stderr)
    setattr(handler, _HANDLER_TAG, True)
    handler.setFormatter(RedactingJSONFormatter())
    app_logger.addHandler(handler)
    app_logger.setLevel(numeric_level)
    app_logger.propagate = 'pytest' in sys.modules
    return app_logger
