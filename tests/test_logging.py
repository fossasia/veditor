"""Tests for structured JSON logging, correlation IDs, and PII/secret redaction."""

from __future__ import annotations

import io
import json
import logging
import smtplib
from pathlib import Path
from types import SimpleNamespace
from typing import cast
from unittest.mock import MagicMock, patch

import pytest
from fastapi import HTTPException, Request
from fastapi.testclient import TestClient

from app.auth import get_client, get_current_user
from app.config import settings
from app.consts import TalkStatus
from app.db import get_db
from app.email import send_password_reset_email, send_verification_email
from app.ingest import download_media_url
from app.log import (
    RedactingJSONFormatter,
    configure_logging,
    log_context,
    redact_text,
    redact_url,
    sanitize_request_id,
    set_log_context,
)
from app.main import app
from app.queue import CorrelatedQueue
from app.states import advance
from app.storage import LocalDiskBackend
from app.tasks import _handle_failure, _logged_job, job_deliver_webhook
from tests.conftest import FakeStorageBackend


def test_redact_text_scrubs_pii_and_secrets() -> None:
    sample = (
        'User alice@example.com failed with Bearer eyJhbGciOiJIUzI1NiJ9.abcdef12345.sig123 '
        'password=supersecret token=tok_999 webhook_secret:whsec_123 '
        'at https://user:pass@cdn.example.com/file.mp4?sig=secret123#frag'
    )
    redacted = redact_text(sample)

    assert 'alice@example.com' not in redacted
    assert '[REDACTED_EMAIL]' in redacted
    assert 'Bearer [REDACTED]' in redacted
    assert 'supersecret' not in redacted
    assert 'tok_999' not in redacted
    assert 'whsec_123' not in redacted
    assert 'user:pass' not in redacted
    assert 'sig=secret123' not in redacted
    assert 'https://cdn.example.com' in redacted


def test_sanitize_request_id_rejects_unsafe_values() -> None:
    assert sanitize_request_id('req-123_abc.def') == 'req-123_abc.def'
    assert sanitize_request_id('req\nforged') is None
    assert sanitize_request_id('req with spaces') is None
    assert sanitize_request_id('a' * 65) is None
    assert sanitize_request_id(None) is None


def test_redacting_json_formatter_includes_context_and_masks_sensitive_extras() -> None:
    formatter = RedactingJSONFormatter()
    record = logging.LogRecord(
        name='app.test',
        level=logging.INFO,
        pathname=__file__,
        lineno=1,
        msg='Event for %s',
        args=('bob@example.com',),
        exc_info=None,
    )
    record.event = 'test_event'
    record.email = 'bob@example.com'
    record.webhook_secret = 'whsec_xyz'
    record.duration_ms = 12.5

    with log_context(request_id='req-abc', talk_id=42):
        set_log_context(job_id=99)
        line = formatter.format(record)

    data = json.loads(line)
    assert data['level'] == 'INFO'
    assert data['logger'] == 'app.test'
    assert data['event'] == 'test_event'
    assert data['request_id'] == 'req-abc'
    assert data['talk_id'] == 42
    assert data['job_id'] == 99
    assert data['duration_ms'] == 12.5
    assert data['email'] == '[REDACTED]'
    assert data['webhook_secret'] == '[REDACTED]'
    assert 'bob@example.com' not in line
    assert 'whsec_xyz' not in line


def test_configure_logging_is_idempotent_and_writes_json() -> None:
    buf = io.StringIO()
    app_logger = configure_logging('DEBUG', stream=buf)
    configure_logging('INFO', stream=buf)
    structured_handlers = [
        h
        for h in app_logger.handlers
        if getattr(h, '_veditor_structured_handler', False)
    ]
    assert len(structured_handlers) == 1

    logging.getLogger('app.sample').info(
        'Hello %s', 'secret@example.com', extra={'event': 'hello'}
    )
    output = buf.getvalue().strip().splitlines()[-1]
    parsed = json.loads(output)
    assert parsed['event'] == 'hello'
    assert '[REDACTED_EMAIL]' in parsed['message']
    assert 'secret@example.com' not in output


def test_request_logging_middleware_propagates_request_id(
    caplog: pytest.LogCaptureFixture,
) -> None:
    mock_db = MagicMock()
    app.dependency_overrides[get_db] = lambda: mock_db

    with (
        caplog.at_level(logging.DEBUG, logger='app.main'),
        patch('app.main.redis_conn.ping', return_value=True),
    ):
        client = TestClient(app)
        resp = client.get('/health', headers={'X-Request-ID': 'trace-42'})
        assert resp.status_code == 200
        assert resp.headers['X-Request-ID'] == 'trace-42'

        resp_invalid = client.get('/health', headers={'X-Request-ID': 'bad id\n'})
        assert resp_invalid.status_code == 200
        generated_id = resp_invalid.headers['X-Request-ID']
        assert sanitize_request_id(generated_id) == generated_id
        assert generated_id != 'bad id\n'

    events = [getattr(r, 'event', None) for r in caplog.records]
    assert 'request_started' in events
    assert 'request_finished' in events
    finished = next(
        r for r in caplog.records if getattr(r, 'event', None) == 'request_finished'
    )
    assert getattr(finished, 'request_id', None) in ('trace-42', generated_id)
    assert getattr(finished, 'status_code', None) == 200
    assert isinstance(getattr(finished, 'duration_ms', None), float)


def test_correlated_queue_propagates_request_id_to_rq_meta() -> None:
    fake_conn = MagicMock()
    queue = CorrelatedQueue('light', connection=fake_conn)

    def _dummy_fn() -> None:
        return None

    with (
        log_context(request_id='req-from-http'),
        patch('rq.Queue.enqueue_call', return_value=MagicMock()) as mock_enqueue,
    ):
        queue.enqueue(_dummy_fn)

    assert mock_enqueue.call_args.kwargs['meta'] == {'request_id': 'req-from-http'}


def test_logged_job_decorator_binds_rq_meta_and_logs_lifecycle(
    caplog: pytest.LogCaptureFixture,
) -> None:
    @_logged_job('cut')
    def sample_job(talk_id: int) -> str:
        logging.getLogger('app.tasks').info('Inside job')
        return f'ok:{talk_id}'

    fake_rq_job = SimpleNamespace(id='rq-123', meta={'request_id': 'req-999'})
    buf = io.StringIO()
    configure_logging('INFO', stream=buf)

    with (
        caplog.at_level(logging.INFO, logger='app.tasks'),
        patch('app.tasks.get_current_job', return_value=fake_rq_job),
    ):
        assert sample_job(77) == 'ok:77'

    lines = [json.loads(line) for line in buf.getvalue().strip().splitlines()]
    events = [line.get('event') for line in lines]
    assert events == ['job_started', None, 'job_finished']
    for line in lines:
        assert line['request_id'] == 'req-999'
        assert line['rq_job_id'] == 'rq-123'
        assert line['job_kind'] == 'cut'
        assert line['talk_id'] == 77
    assert lines[-1]['outcome'] == 'ok'
    assert isinstance(lines[-1]['duration_ms'], float)


def test_auth_failure_logs_reason_without_secrets(
    caplog: pytest.LogCaptureFixture,
) -> None:
    mock_db = MagicMock()
    mock_db.scalar.return_value = None
    secret_key = 'raw_secret_api_key_value'

    with (
        caplog.at_level(logging.WARNING, logger='app.auth'),
        pytest.raises(HTTPException) as exc_info,
    ):
        get_client(api_key=secret_key, db=mock_db)

    assert exc_info.value.status_code == 401
    assert secret_key not in caplog.text
    record = caplog.records[-1]
    assert getattr(record, 'event', None) == 'auth_failed'
    assert getattr(record, 'auth_source', None) == 'api_key'
    assert getattr(record, 'reason', None) == 'invalid_api_key'

    caplog.clear()
    fake_req = SimpleNamespace(
        app=SimpleNamespace(dependency_overrides={}),
        headers={'Authorization': 'Bearer eyJhbGciOiJIUzI1NiJ9.badpayload.badsig'},
        cookies={},
    )
    with (
        caplog.at_level(logging.WARNING, logger='app.auth'),
        pytest.raises(HTTPException),
    ):
        get_current_user(request=cast(Request, fake_req), db=mock_db)

    assert 'eyJhbGciOiJIUzI1NiJ9' not in caplog.text
    assert getattr(caplog.records[-1], 'event', None) == 'auth_failed'
    assert getattr(caplog.records[-1], 'reason', None) == 'invalid_or_expired_token'


def test_email_logs_omit_recipient_and_smtp_errors_are_structured(
    caplog: pytest.LogCaptureFixture,
) -> None:
    with (
        caplog.at_level(logging.INFO, logger='app.email'),
        log_context(user_id=55),
        patch.object(settings, 'smtp_host', 'smtp.example.com'),
        patch.object(settings, 'smtp_ssl', False),
        patch.object(settings, 'smtp_tls', True),
        patch.object(settings, 'smtp_user', ''),
        patch('smtplib.SMTP', side_effect=smtplib.SMTPConnectError(421, b'Busy')),
    ):
        ok = send_verification_email(
            recipient='private.user@example.com',
            verify_url='https://veditor.org/verify?token=secret_verify_tok',
        )

    assert ok is False
    assert 'private.user@example.com' not in caplog.text
    assert 'secret_verify_tok' not in caplog.text
    err_rec = caplog.records[-1]
    assert getattr(err_rec, 'event', None) == 'email_failed'
    assert getattr(err_rec, 'smtp_code', None) == 421

    caplog.clear()
    with (
        caplog.at_level(logging.INFO, logger='app.email'),
        patch.object(settings, 'environment', 'production'),
        patch.object(settings, 'smtp_host', ''),
    ):
        assert (
            send_password_reset_email(
                recipient='private.user@example.com',
                reset_url='https://veditor.org/reset?token=secret_reset_tok',
            )
            is False
        )
    assert 'private.user@example.com' not in caplog.text
    assert 'secret_reset_tok' not in caplog.text


def test_download_media_url_redacts_query_secrets_on_failure(
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
) -> None:
    secret_url = 'https://storage.example.com/room.mp4?X-Amz-Signature=supersecret'
    empty_resp = MagicMock()
    empty_resp.headers = {'Content-Type': 'video/mp4'}
    empty_resp.read.return_value = b''
    mock_opener = MagicMock()
    mock_opener.open.return_value = empty_resp

    with (
        caplog.at_level(logging.INFO, logger='app.ingest'),
        patch('urllib.request.build_opener', return_value=mock_opener),
        pytest.raises(ValueError) as exc_info,
    ):
        download_media_url(secret_url, tmp_path / 'out.mp4')

    assert 'supersecret' not in str(exc_info.value)
    assert 'supersecret' not in caplog.text
    assert 'https://storage.example.com' in caplog.text
    assert getattr(caplog.records[-1], 'event', None) == 'media_download_failed'


def test_storage_failure_logs_safe_metadata(
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
) -> None:
    backend = LocalDiskBackend(tmp_path)
    missing_source = tmp_path / 'does_not_exist.mp4'

    with (
        caplog.at_level(logging.ERROR, logger='app.storage'),
        pytest.raises(FileNotFoundError),
    ):
        backend.put('12/raw/raw.mp4', missing_source)

    rec = caplog.records[-1]
    assert getattr(rec, 'event', None) == 'storage_op_failed'
    assert getattr(rec, 'op', None) == 'put'
    assert getattr(rec, 'talk_id', None) == 12
    assert getattr(rec, 'stage', None) == 'raw'
    assert getattr(rec, 'error_type', None) == 'FileNotFoundError'


def test_handle_failure_redacts_stored_job_traceback() -> None:
    storage = FakeStorageBackend()
    try:
        raise RuntimeError(
            'Failure for alice@example.com at https://example.com/hook?token=secret_q'
        )
    except RuntimeError as exc:
        with patch('app.tasks.new_session') as mock_sess:
            mock_db = MagicMock()
            mock_db.get.return_value = None
            mock_sess.return_value.__enter__.return_value = mock_db
            _handle_failure(9, 14, exc, storage)

    stored = storage.get('9/logs/job_14.log').read_bytes().decode('utf-8')
    assert 'alice@example.com' not in stored
    assert 'token=secret_q' not in stored
    assert '[REDACTED_EMAIL]' in stored


def test_advance_and_webhook_emit_structured_fields(
    caplog: pytest.LogCaptureFixture,
) -> None:
    talk = SimpleNamespace(id=77, status=TalkStatus.PENDING_BOUNDS, updated_at=None)
    with caplog.at_level(logging.INFO, logger='app.states'):
        advance(talk, TalkStatus.CUTTING)
    state_rec = caplog.records[-1]
    assert getattr(state_rec, 'event', None) == 'talk_state_changed'
    assert getattr(state_rec, 'talk_id', None) == 77
    assert getattr(state_rec, 'from_status', None) == 'pending_bounds'
    assert getattr(state_rec, 'to_status', None) == 'cutting'

    caplog.clear()
    mock_resp = MagicMock()
    mock_resp.status = 200
    mock_resp.__enter__.return_value = mock_resp
    with (
        caplog.at_level(logging.INFO, logger='app.tasks'),
        patch('app.tasks._webhook_opener.open', return_value=mock_resp),
    ):
        assert (
            job_deliver_webhook(
                'https://hooks.example.com/secret/path?tok=abc',
                'whsec_super_secret',
                {'event': 'talk.published', 'talk_id': 77, 'event_id': 3},
            )
            is True
        )
    assert 'whsec_super_secret' not in caplog.text
    assert 'tok=abc' not in caplog.text
    delivered = next(
        r for r in caplog.records if getattr(r, 'event', None) == 'webhook_delivered'
    )
    assert getattr(delivered, 'status_code', None) == 200
    assert getattr(delivered, 'attempt', None) == 1
    assert getattr(delivered, 'target', None) == 'https://hooks.example.com'
    assert (
        redact_url('https://hooks.example.com/secret/path?tok=abc')
        == 'https://hooks.example.com'
    )
