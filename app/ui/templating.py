import logging
from collections.abc import Callable
from datetime import UTC, date, datetime
from pathlib import Path
from typing import Any

import jinja2
from babel.dates import format_date, format_skeleton
from fastapi.templating import Jinja2Templates
from sqlalchemy import select
from sqlalchemy.exc import SQLAlchemyError
from starlette.requests import Request

from .. import i18n as app_i18n
from .. import models
from ..auth import CurrentUser
from ..config import settings
from ..consts import AuthRole, AuthSource
from ..db import get_db, new_session
from ..security import (
    decode_session_token,
    decode_sso_token,
    verify_session_token_not_revoked,
)


logger = logging.getLogger(__name__)

_TEMPLATES_DIR = Path(__file__).parent / 'templates'

_env = jinja2.Environment(
    loader=jinja2.FileSystemLoader(str(_TEMPLATES_DIR)),
    extensions=['jinja2.ext.i18n'],
    autoescape=jinja2.select_autoescape(['html', 'jinja', 'xml']),
    cache_size=0,
)
_env.install_gettext_callables(  # type: ignore[attr-defined]
    gettext=app_i18n.gettext,
    ngettext=app_i18n.ngettext,
    newstyle=True,
    pgettext=app_i18n.pgettext,
    npgettext=app_i18n.npgettext,
)
_env_globals: dict[str, Any] = _env.globals
_env_globals['UTC'] = UTC


def format_duration(seconds: float | None) -> str:
    if seconds is None or seconds <= 0:
        return ''
    total = round(seconds)
    h = total // 3600
    m = (total % 3600) // 60
    s = total % 60
    parts = []
    if h > 0:
        parts.append(f'{h}h')
    if m > 0:
        parts.append(f'{m}m')
    if s > 0:
        parts.append(f'{s}s')
    return ' '.join(parts) if parts else '0s'


_env.filters['format_duration'] = format_duration


def format_timecode_filter(seconds: float | None) -> str:
    if seconds is None or seconds < 0:
        return '00:00:00.00'
    total_cs = round(seconds * 100)
    cs = total_cs % 100
    total_s = total_cs // 100
    s = total_s % 60
    m = (total_s // 60) % 60
    h = total_s // 3600
    return f'{h:02d}:{m:02d}:{s:02d}.{cs:02d}'


_env.filters['timecode'] = format_timecode_filter


def format_datetime_utc(dt: datetime | None) -> str:
    if dt is None:
        return ''
    utc_dt = dt.astimezone(UTC) if dt.tzinfo else dt.replace(tzinfo=UTC)
    locale = app_i18n.get_current_locale()
    date_str = format_date(utc_dt, format='medium', locale=locale)
    time_str = utc_dt.strftime('%H:%M')
    return app_i18n.gettext('%(date)s at %(time)s UTC') % {
        'date': date_str,
        'time': time_str,
    }


_env.filters['format_datetime_utc'] = format_datetime_utc


def babel_date_filter(value: date | datetime | None, fmt: str = 'medium') -> str:
    if value is None:
        return ''
    locale = app_i18n.get_current_locale()
    if fmt in ('short', 'medium', 'long', 'full'):
        return format_date(value, format=fmt, locale=locale)
    return format_skeleton(fmt, value, fuzzy=True, locale=locale)


def babel_datetime_filter(value: datetime | None, fmt: str = 'MMMd') -> str:
    if value is None:
        return ''
    return f'{babel_date_filter(value, fmt=fmt)}, {value:%H:%M}'


_env.filters['babel_date'] = babel_date_filter
_env.filters['babel_datetime'] = babel_datetime_filter


def auth_context_processor(request: Request) -> dict[str, Any]:
    user = getattr(request.state, 'user', None)
    if user is None:
        token = request.cookies.get('veditor_session')
        if token:
            sso_payload = decode_sso_token(token)
            if sso_payload:
                user = CurrentUser(
                    user_id=None,
                    client_id=None,
                    email=sso_payload.email,
                    display_name=sso_payload.display_name,
                    role=sso_payload.role,
                    source=AuthSource.SSO,
                    event_ids=[sso_payload.scope_id]
                    if sso_payload.scope_type == 'event'
                    else [],
                    scope_type=sso_payload.scope_type,
                    scope_id=sso_payload.scope_id,
                )
            else:
                payload = decode_session_token(token)
                user_id = payload.get('user_id') if isinstance(payload, dict) else None
                if user_id and isinstance(payload, dict):
                    app_instance = request.app
                    overrides = app_instance.dependency_overrides
                    db_factory = overrides.get(get_db, new_session)
                    res = db_factory()
                    gen = res if hasattr(res, '__next__') else None
                    db = next(gen) if gen is not None else res
                    try:
                        candidate = db.scalar(
                            select(models.User).where(models.User.id == user_id)
                        )
                        if (
                            candidate is not None
                            and candidate.is_active is True
                            and verify_session_token_not_revoked(
                                payload, candidate.hashed_password, user=candidate
                            )
                        ):
                            db.expunge(candidate)
                            user = candidate
                    except SQLAlchemyError as exc:
                        logger.debug(
                            'Failed to look up user from session token: %s', exc
                        )
                    finally:
                        if gen is not None:
                            gen.close()
                        elif db_factory is new_session:
                            db.close()
        if hasattr(request, 'state'):
            request.state.user = user

    is_speaker = getattr(getattr(request, 'state', None), 'is_speaker', None)
    if is_speaker is None:
        is_speaker = (
            not user
            or getattr(user, 'role', None) not in [AuthRole.ORGANIZER, AuthRole.ADMIN]
            or getattr(user, 'role', None) == AuthRole.SPEAKER
        )
    return {
        'user': user,
        'is_speaker': is_speaker,
        'password_reset_expire_hours': settings.password_reset_expire_hours,
    }


def i18n_context_processor(_request: Request) -> dict[str, Any]:
    return {
        'locale': app_i18n.get_current_locale(),
        'supported_locales': app_i18n.SUPPORTED_LOCALES,
    }


auth_context_processors: list[Callable[[Request], dict[str, Any]]] = [
    auth_context_processor,
    i18n_context_processor,
]
templates = Jinja2Templates(env=_env, context_processors=auth_context_processors)
