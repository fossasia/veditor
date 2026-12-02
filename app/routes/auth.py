import asyncio
import logging
import urllib.parse
from datetime import UTC, datetime, timedelta
from http import HTTPStatus
from typing import Annotated

from fastapi import APIRouter, Depends, Form, HTTPException, Request, status
from fastapi.responses import HTMLResponse, RedirectResponse, Response
from redis.exceptions import RedisError
from sqlalchemy import select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session
from starlette.exceptions import HTTPException as StarletteHTTPException
from starlette.formparsers import MultiPartException

from .. import models, schemas
from ..config import settings
from ..consts import AuthRole
from ..db import get_db
from ..queue import light_queue, redis_conn
from ..security import (
    create_access_token,
    create_email_verification_token,
    create_session_token,
    decode_email_verification_token,
    decode_password_reset_token,
    decode_session_token,
    decode_sso_token,
    hash_password,
    is_valid_email,
    verify_password,
    verify_password_reset_token,
    verify_session_token_not_revoked,
)
from ..tasks import job_send_password_reset_email, job_send_verification_email
from ..ui.templating import templates


logger = logging.getLogger(__name__)


def _log_auth(
    event: str,
    *,
    reason: str | None = None,
    user_id: int | None = None,
    role: AuthRole | None = None,
) -> None:
    level = logging.WARNING if reason else logging.INFO
    logger.log(
        level,
        event,
        extra={
            'event': event,
            'reason': reason,
            'user_id': user_id,
            'role': role.value if role else None,
        },
    )


_DUMMY_HASH = hash_password('veditor-timing-defense-sentinel')

router = APIRouter(tags=['auth'])


def _get_safe_redirect_target(target: str | None, default: str = '/studio') -> str:
    """Validate and return a safe internal redirect path.

    Strictly verifies that scheme and netloc are empty, the path begins with a
    single '/', and prevents open-redirect attacks or infinite redirect loops
    back to authentication endpoints.
    """
    if not target or not isinstance(target, str):
        return default

    cleaned = target.strip()
    if not cleaned:
        return default

    try:
        parsed = urllib.parse.urlsplit(cleaned)
    except ValueError:
        return default

    if parsed.scheme or parsed.netloc:
        return default

    if not parsed.path.startswith('/') or parsed.path.startswith(('//', '/\\')):
        return default

    unquoted_path = urllib.parse.unquote(parsed.path)
    if not unquoted_path.startswith('/') or unquoted_path.startswith(('//', '/\\')):
        return default

    normalized_path = parsed.path.rstrip('/').lower()
    if normalized_path in (
        '/login',
        '/logout',
        '/signup',
        '/verify-email',
        '/verify-email/pending',
        '/verify-email/resend',
        '/forgot-password',
        '/reset-password',
    ):
        return default

    return cleaned


def _sync_speaker_role(user: models.User, db: Session, email: str) -> None:
    has_talk = db.scalar(select(models.Talk).where(models.Talk.speaker_email == email))
    if user.role == AuthRole.USER and has_talk:
        user.role = AuthRole.SPEAKER
        db.commit()


def _get_authenticated_user_from_cookie(
    request: Request, db: Session
) -> models.User | None:
    token = request.cookies.get('veditor_session')
    if not token:
        return None
    payload = decode_session_token(token)
    if not payload or not isinstance(payload, dict):
        return None
    user_id = payload.get('user_id')
    if not user_id:
        return None
    user = db.scalar(select(models.User).where(models.User.id == user_id))
    if (
        user
        and user.is_active
        and verify_session_token_not_revoked(payload, user.hashed_password, user=user)
    ):
        return user
    return None


@router.get('/login', response_class=HTMLResponse)
def login_page(
    request: Request,
    db: Annotated[Session, Depends(get_db)],
    next: str | None = None,
    reset: str | None = None,
) -> Response:
    if _get_authenticated_user_from_cookie(request, db) is not None:
        target = _get_safe_redirect_target(next, default='/studio')
        return RedirectResponse(url=target, status_code=HTTPStatus.FOUND)
    notice = None
    if reset == 'success':
        notice = 'Your password has been reset successfully. Please sign in with your new password.'
    return templates.TemplateResponse(
        request,
        'login.html.jinja',
        {'error': None, 'email': '', 'next': next or '', 'notice': notice},
    )


@router.post('/login', response_class=HTMLResponse)
def login_submit(
    request: Request,
    db: Annotated[Session, Depends(get_db)],
    email: Annotated[str, Form()] = '',
    password: Annotated[str, Form()] = '',
    next: Annotated[str, Form()] = '',
) -> Response:
    clean_email = email.strip().lower()
    if not clean_email or not password:
        _log_auth('auth_login_failed', reason='missing_credentials')
        return templates.TemplateResponse(
            request,
            'login.html.jinja',
            {
                'error': 'Invalid email or password.',
                'email': clean_email,
                'next': next or '',
                'notice': None,
            },
            status_code=HTTPStatus.BAD_REQUEST,
        )

    user = db.scalar(select(models.User).where(models.User.email == clean_email))
    target_hash = user.hashed_password if user else _DUMMY_HASH
    valid_password = verify_password(password, target_hash)

    if not user or not user.is_active or not valid_password:
        reason = (
            'inactive_account'
            if (user and not user.is_active)
            else 'invalid_credentials'
        )
        _log_auth('auth_login_failed', reason=reason, user_id=user.id if user else None)
        return templates.TemplateResponse(
            request,
            'login.html.jinja',
            {
                'error': 'Invalid email or password.',
                'email': clean_email,
                'next': next or '',
                'notice': None,
            },
            status_code=HTTPStatus.BAD_REQUEST,
        )

    if not user.is_verified:
        _log_auth('auth_login_failed', reason='email_unverified', user_id=user.id)
        return templates.TemplateResponse(
            request,
            'login.html.jinja',
            {
                'error': 'Please verify your email address before signing in.',
                'email': clean_email,
                'next': next or '',
                'unverified': True,
                'notice': None,
            },
            status_code=HTTPStatus.BAD_REQUEST,
        )

    _sync_speaker_role(user, db, clean_email)

    token = create_session_token(user.id, user.role, password_hash=user.hashed_password)
    _log_auth('auth_login_succeeded', user_id=user.id, role=user.role)
    redirect_target = _get_safe_redirect_target(next, default='/studio')
    response = RedirectResponse(url=redirect_target, status_code=HTTPStatus.SEE_OTHER)
    is_secure = (request.url.scheme == 'https') or (
        settings.environment.lower() in ('production', 'prod')
    )
    response.set_cookie(
        key='veditor_session',
        value=token,
        max_age=settings.session_token_expire_hours * 3600,
        httponly=True,
        samesite='lax',
        secure=is_secure,
        path='/',
    )
    return response


@router.get('/signup', response_class=HTMLResponse)
def signup_page(
    request: Request,
    db: Annotated[Session, Depends(get_db)],
    next: str = '',
) -> Response:
    if _get_authenticated_user_from_cookie(request, db) is not None:
        target = _get_safe_redirect_target(next, default='/studio')
        return RedirectResponse(url=target, status_code=HTTPStatus.FOUND)
    return templates.TemplateResponse(
        request,
        'signup.html.jinja',
        {
            'error': None,
            'email': '',
            'next': _get_safe_redirect_target(next) if next else '',
        },
    )


@router.post('/signup', response_class=HTMLResponse)
def signup_submit(
    request: Request,
    db: Annotated[Session, Depends(get_db)],
    email: Annotated[str, Form()] = '',
    password: Annotated[str, Form()] = '',
    password_confirm: Annotated[str, Form()] = '',
    next: Annotated[str, Form()] = '',
) -> Response:
    clean_email = email.strip().lower()
    if len(clean_email) > 255 or not is_valid_email(clean_email):
        return templates.TemplateResponse(
            request,
            'signup.html.jinja',
            {
                'error': 'Please enter a valid email address.',
                'email': clean_email,
                'next': next,
            },
            status_code=HTTPStatus.BAD_REQUEST,
        )

    if len(password) < 8:
        return templates.TemplateResponse(
            request,
            'signup.html.jinja',
            {
                'error': 'Password must be at least 8 characters long.',
                'email': clean_email,
                'next': next,
            },
            status_code=HTTPStatus.BAD_REQUEST,
        )

    if len(password) > 256:
        return templates.TemplateResponse(
            request,
            'signup.html.jinja',
            {
                'error': 'Password must not exceed 256 characters.',
                'email': clean_email,
                'next': next,
            },
            status_code=HTTPStatus.BAD_REQUEST,
        )

    if password != password_confirm:
        return templates.TemplateResponse(
            request,
            'signup.html.jinja',
            {'error': 'Passwords do not match.', 'email': clean_email, 'next': next},
            status_code=HTTPStatus.BAD_REQUEST,
        )

    existing = db.scalar(select(models.User).where(models.User.email == clean_email))
    if existing:
        return templates.TemplateResponse(
            request,
            'signup.html.jinja',
            {
                'error': 'An account with this email already exists.',
                'email': clean_email,
                'next': next,
            },
            status_code=HTTPStatus.BAD_REQUEST,
        )

    hashed = hash_password(password)

    has_talk = db.scalar(
        select(models.Talk).where(models.Talk.speaker_email == clean_email)
    )
    user_role = AuthRole.SPEAKER if has_talk else AuthRole.USER

    user = models.User(
        email=clean_email,
        hashed_password=hashed,
        role=user_role,
        is_active=True,
        is_verified=False,
    )
    db.add(user)
    try:
        db.commit()
    except IntegrityError:
        db.rollback()
        return templates.TemplateResponse(
            request,
            'signup.html.jinja',
            {
                'error': 'An account with this email already exists.',
                'email': clean_email,
            },
            status_code=HTTPStatus.BAD_REQUEST,
        )
    db.refresh(user)

    verification_token = create_email_verification_token(
        user_id=user.id,
        email=user.email,
        expires_in_hours=settings.email_verification_expire_hours,
    )
    safe_next = _get_safe_redirect_target(next)
    enqueue_error = False
    try:
        light_queue.enqueue(
            job_send_verification_email,
            user.id,
            user.email,
            verification_token,
            safe_next,
        )
    except RedisError as exc:
        logger.error(
            'Failed to enqueue verification email: %s',
            type(exc).__name__,
            extra={'event': 'email_enqueue_failed', 'user_id': user.id},
        )
        enqueue_error = True

    encoded_email = urllib.parse.quote(clean_email)
    redirect_url = f'/verify-email/pending?email={encoded_email}'
    if safe_next != '/studio':
        redirect_url += f'&next={urllib.parse.quote(safe_next, safe="/")}'
    if enqueue_error:
        redirect_url += '&error=delivery_failed'

    return RedirectResponse(
        url=redirect_url,
        status_code=HTTPStatus.SEE_OTHER,
    )


@router.post('/logout')
@router.get('/logout')
def logout(request: Request) -> RedirectResponse:
    response = RedirectResponse(url='/login', status_code=HTTPStatus.SEE_OTHER)
    is_secure = (request.url.scheme == 'https') or (
        settings.environment.lower() in ('production', 'prod')
    )
    response.delete_cookie(
        key='veditor_session',
        path='/',
        httponly=True,
        samesite='lax',
        secure=is_secure,
    )
    return response


@router.post('/api/auth/token', response_model=schemas.TokenResponse)
async def api_auth_token(
    request: Request,
    db: Annotated[Session, Depends(get_db)],
) -> schemas.TokenResponse:
    content_type = request.headers.get('content-type', '').lower()
    email_or_username = None
    password = None

    if 'application/json' in content_type:
        try:
            body = await request.json()
            if isinstance(body, dict):
                email_or_username = body.get('email') or body.get('username')
                password = body.get('password')
        except (ValueError, TypeError) as exc:
            logger.debug('Failed parsing JSON request body: %s', exc)
    else:
        try:
            form = await request.form()
            email_or_username = form.get('email') or form.get('username')
            password = form.get('password')
        except (
            MultiPartException,
            StarletteHTTPException,
            ValueError,
            TypeError,
            RuntimeError,
        ) as exc:
            logger.debug('Failed parsing form request body: %s', exc)
        if not email_or_username and not password:
            try:
                body = await request.json()
                if isinstance(body, dict):
                    email_or_username = body.get('email') or body.get('username')
                    password = body.get('password')
            except (ValueError, TypeError, RuntimeError) as exc:
                logger.debug('Failed fallback JSON parse: %s', exc)

    if not email_or_username or not password or not isinstance(password, str):
        _log_auth('auth_token_failed', reason='missing_credentials')
        raise HTTPException(
            status_code=HTTPStatus.UNAUTHORIZED,
            detail='Invalid credentials',
            headers={'WWW-Authenticate': 'Bearer'},
        )

    clean_email = str(email_or_username).strip().lower()
    user = db.scalar(select(models.User).where(models.User.email == clean_email))
    target_hash = user.hashed_password if user else _DUMMY_HASH

    valid_password = await asyncio.to_thread(
        verify_password,
        password,
        target_hash,
    )

    if not user or not user.is_active or not valid_password:
        reason = (
            'inactive_account'
            if (user and not user.is_active)
            else 'invalid_credentials'
        )
        _log_auth('auth_token_failed', reason=reason, user_id=user.id if user else None)
        raise HTTPException(
            status_code=HTTPStatus.UNAUTHORIZED,
            detail='Invalid credentials',
            headers={'WWW-Authenticate': 'Bearer'},
        )

    if not user.is_verified:
        _log_auth('auth_token_failed', reason='email_unverified', user_id=user.id)
        raise HTTPException(
            status_code=HTTPStatus.FORBIDDEN,
            detail='Email address not verified',
        )

    _sync_speaker_role(user, db, clean_email)

    token = create_access_token(
        user_id=user.id,
        email=user.email,
        role=user.role,
        expires_in_seconds=settings.access_token_expire_seconds,
        password_hash=user.hashed_password,
    )
    _log_auth('auth_token_issued', user_id=user.id, role=user.role)
    return schemas.TokenResponse(
        access_token=token,
        token_type='bearer',
        expires_in=settings.access_token_expire_seconds,
    )


@router.get('/verify-email/pending', response_class=HTMLResponse)
def verify_email_pending_page(
    request: Request,
    email: str = '',
    error: str = '',
    next: str = '',
) -> HTMLResponse:
    error_msg = None
    if error == 'delivery_failed':
        error_msg = (
            'We were unable to deliver the verification email automatically. '
            'Please click Resend Verification Email below to try again.'
        )
    return templates.TemplateResponse(
        request,
        'verify_email_pending.html.jinja',
        {
            'email': email.strip(),
            'error': error_msg,
            'next': _get_safe_redirect_target(next) if next else '',
        },
    )


@router.get('/verify-email', response_class=HTMLResponse)
def verify_email_confirm_page(
    request: Request,
    db: Annotated[Session, Depends(get_db)],
    token: str = '',
    next: str = '',
) -> HTMLResponse:
    """Render confirmation page for email verification without mutating account state.

    Protects against automated email security scanners pre-fetching GET links
    and prematurely consuming single-use verification tokens.
    """
    clean_token = token.strip()
    if not clean_token:
        return templates.TemplateResponse(
            request,
            'verify_email_error.html.jinja',
            {'error': 'Verification link is missing or invalid.', 'email': ''},
            status_code=HTTPStatus.BAD_REQUEST,
        )

    payload = decode_email_verification_token(clean_token)
    if not payload:
        return templates.TemplateResponse(
            request,
            'verify_email_error.html.jinja',
            {
                'error': 'Verification link is invalid or has expired.',
                'email': '',
            },
            status_code=HTTPStatus.BAD_REQUEST,
        )

    user_id = payload.get('user_id')
    token_email = payload.get('email')

    user = db.scalar(select(models.User).where(models.User.id == user_id))
    if not user or not user.is_active or user.email != token_email:
        return templates.TemplateResponse(
            request,
            'verify_email_error.html.jinja',
            {
                'error': 'User account not found, deactivated, or email has changed.',
                'email': token_email or '',
            },
            status_code=HTTPStatus.BAD_REQUEST,
        )

    if user.is_verified:
        return templates.TemplateResponse(
            request,
            'verify_email_error.html.jinja',
            {
                'error': 'This email address has already been verified. Please sign in.',
                'email': user.email,
            },
            status_code=HTTPStatus.BAD_REQUEST,
        )

    return templates.TemplateResponse(
        request,
        'verify_email_confirm.html.jinja',
        {
            'email': user.email,
            'token': clean_token,
            'next': _get_safe_redirect_target(next) if next else '',
        },
    )


@router.post('/verify-email')
def verify_email_submit(
    request: Request,
    db: Annotated[Session, Depends(get_db)],
    token: Annotated[str, Form()] = '',
    next: Annotated[str, Form()] = '',
) -> Response:
    """Perform atomic email verification and establish user session upon explicit user action."""
    clean_token = token.strip() or request.query_params.get('token', '').strip()
    if not clean_token:
        return templates.TemplateResponse(
            request,
            'verify_email_error.html.jinja',
            {'error': 'Verification link is missing or invalid.', 'email': ''},
            status_code=HTTPStatus.BAD_REQUEST,
        )

    payload = decode_email_verification_token(clean_token)
    if not payload:
        return templates.TemplateResponse(
            request,
            'verify_email_error.html.jinja',
            {
                'error': 'Verification link is invalid or has expired.',
                'email': '',
            },
            status_code=HTTPStatus.BAD_REQUEST,
        )

    user_id = payload.get('user_id')
    token_email = payload.get('email')

    user = db.scalar(select(models.User).where(models.User.id == user_id))
    if not user or not user.is_active or user.email != token_email:
        return templates.TemplateResponse(
            request,
            'verify_email_error.html.jinja',
            {
                'error': 'User account not found, deactivated, or email has changed.',
                'email': token_email or '',
            },
            status_code=HTTPStatus.BAD_REQUEST,
        )

    result = db.execute(
        update(models.User)
        .where(
            models.User.id == user.id,
            models.User.is_verified.is_(False),
            models.User.is_active.is_(True),
        )
        .values(is_verified=True, verified_at=datetime.now(UTC))
        .returning(models.User.id)
    )
    verified_user_id = result.scalar_one_or_none()
    db.commit()

    if verified_user_id is None:
        return templates.TemplateResponse(
            request,
            'verify_email_error.html.jinja',
            {
                'error': 'This email address has already been verified. Please sign in.',
                'email': user.email,
            },
            status_code=HTTPStatus.BAD_REQUEST,
        )

    _sync_speaker_role(user, db, user.email)

    session_token = create_session_token(
        user.id, user.role, password_hash=user.hashed_password
    )
    target = _get_safe_redirect_target(next, default='/studio?verified=1')
    response = RedirectResponse(url=target, status_code=HTTPStatus.SEE_OTHER)
    is_secure = (request.url.scheme == 'https') or settings.is_production
    response.set_cookie(
        key='veditor_session',
        value=session_token,
        max_age=settings.session_token_expire_hours * 3600,
        httponly=True,
        samesite='lax',
        secure=is_secure,
        path='/',
    )
    return response


@router.get('/verify-email/resend', response_class=HTMLResponse)
def verify_email_resend_page(
    request: Request,
    email: str = '',
    next: str = '',
) -> HTMLResponse:
    safe_next = _get_safe_redirect_target(next) if next else ''
    return templates.TemplateResponse(
        request,
        'verify_email_resend.html.jinja',
        {
            'error': None,
            'message': None,
            'email': email.strip(),
            'next': safe_next,
        },
    )


@router.post('/verify-email/resend', response_class=HTMLResponse)
def verify_email_resend_submit(
    request: Request,
    db: Annotated[Session, Depends(get_db)],
    email: Annotated[str, Form()] = '',
    next: Annotated[str, Form()] = '',
) -> HTMLResponse:
    safe_next = _get_safe_redirect_target(next) if next else ''
    clean_email = email.strip().lower()
    if not clean_email or not is_valid_email(clean_email):
        return templates.TemplateResponse(
            request,
            'verify_email_resend.html.jinja',
            {
                'error': 'Please enter a valid email address.',
                'message': None,
                'email': clean_email,
                'next': safe_next,
            },
            status_code=HTTPStatus.BAD_REQUEST,
        )

    # Rate limiting via Redis (60 seconds cooldown) - atomic NX
    rate_key = f'rate:resend_verification:{clean_email}'
    try:
        acquired = redis_conn.set(rate_key, '1', ex=60, nx=True)
        if not acquired:
            ttl = redis_conn.ttl(rate_key)
            wait_seconds = max(1, ttl) if ttl > 0 else 60
            return templates.TemplateResponse(
                request,
                'verify_email_resend.html.jinja',
                {
                    'error': f'Please wait {wait_seconds} seconds before requesting another verification email.',
                    'message': None,
                    'email': clean_email,
                    'next': safe_next,
                },
                status_code=HTTPStatus.TOO_MANY_REQUESTS,
            )
    except RedisError as exc:
        logger.error(
            'Redis rate limit check failed for verification resend: %s',
            type(exc).__name__,
            extra={'event': 'rate_limit_check_failed'},
        )
        return templates.TemplateResponse(
            request,
            'verify_email_resend.html.jinja',
            {
                'error': 'The service is temporarily unavailable. Please try again later.',
                'message': None,
                'email': clean_email,
                'next': safe_next,
            },
            status_code=HTTPStatus.SERVICE_UNAVAILABLE,
        )

    user = db.scalar(select(models.User).where(models.User.email == clean_email))
    if user and user.is_active and not user.is_verified:
        token = create_email_verification_token(
            user_id=user.id,
            email=user.email,
            expires_in_hours=settings.email_verification_expire_hours,
        )
        try:
            light_queue.enqueue(
                job_send_verification_email,
                user.id,
                user.email,
                token,
                safe_next,
            )
        except RedisError as exc:
            logger.error(
                'Failed to enqueue resend verification email: %s',
                type(exc).__name__,
                extra={'event': 'email_enqueue_failed', 'user_id': user.id},
            )
            try:
                redis_conn.delete(rate_key)
            except RedisError as del_exc:
                logger.debug(
                    'Failed to clear resend rate limit: %s', type(del_exc).__name__
                )

    return templates.TemplateResponse(
        request,
        'verify_email_resend.html.jinja',
        {
            'error': None,
            'message': 'If an unverified account exists with that email address, a new verification link has been sent.',
            'email': clean_email,
            'next': safe_next,
        },
    )


@router.post(
    '/users/request-organizer',
    response_model=schemas.UserRead,
    summary='Request organizer role elevation',
    description=(
        'Allow a standard user to request organizer role elevation. '
        'An optional justification note may be provided. If non-empty, '
        'the note must contain at least 20 characters and at most 500 characters.'
    ),
    responses={
        status.HTTP_422_UNPROCESSABLE_CONTENT: {
            'description': 'Validation error: non-empty note is shorter than 20 characters or exceeds 500 characters.',
            'content': {
                'application/json': {
                    'schema': {
                        'type': 'object',
                        'properties': {
                            'detail': {
                                'anyOf': [
                                    {'type': 'string'},
                                    {
                                        'type': 'array',
                                        'items': {
                                            '$ref': '#/components/schemas/ValidationError'
                                        },
                                    },
                                ],
                            },
                        },
                    },
                },
            },
        },
    },
)
def request_organizer_role(
    payload: schemas.OrganizerRequestCreate,
    request: Request,
    db: Annotated[Session, Depends(get_db)],
) -> models.User:
    """Allow a standard user to request organizer role elevation.

    An optional justification note may be provided. If non-empty, the note
    must be at least 20 characters and at most 500 characters.
    """
    cookie_token = request.cookies.get('veditor_session')
    if (
        cookie_token and decode_sso_token(cookie_token) is not None
    ) or request.headers.get('X-SSO-Token'):
        raise HTTPException(
            status_code=HTTPStatus.FORBIDDEN,
            detail='SSO sessions cannot request organizer access',
        )

    user = _get_authenticated_user_from_cookie(request, db)
    if not user:
        raise HTTPException(
            status_code=HTTPStatus.UNAUTHORIZED,
            detail='Authentication required',
        )
    if user.role != AuthRole.USER:
        raise HTTPException(
            status_code=HTTPStatus.BAD_REQUEST,
            detail='Only standard users can request organizer access',
        )
    if user.organizer_requested:
        raise HTTPException(
            status_code=HTTPStatus.CONFLICT,
            detail='An organizer access request is already pending',
        )

    requested_at = datetime.now(UTC)
    note_val = (payload.note or '').strip() or None
    if note_val and len(note_val) < 20:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail='Note must be at least 20 characters.',
        )

    result = db.execute(
        update(models.User)
        .where(
            models.User.id == user.id,
            models.User.role == AuthRole.USER,
            models.User.organizer_requested.is_(False),
        )
        .values(
            organizer_requested=True,
            organizer_request_note=note_val,
            organizer_requested_at=requested_at,
        )
        .returning(models.User.id)
    )
    rows_updated = result.scalar_one_or_none() is not None
    if not rows_updated:
        current_db_user = db.scalar(
            select(models.User).where(models.User.id == user.id)
        )
        if current_db_user and current_db_user.role != AuthRole.USER:
            raise HTTPException(
                status_code=HTTPStatus.BAD_REQUEST,
                detail='Only standard users can request organizer access',
            )
        raise HTTPException(
            status_code=HTTPStatus.CONFLICT,
            detail='An organizer access request is already pending',
        )
    db.commit()
    db.refresh(user)
    _log_auth('organizer_request_submitted', user_id=user.id)
    return user


@router.get('/forgot-password', response_class=HTMLResponse)
def forgot_password_page(
    request: Request,
    db: Annotated[Session, Depends(get_db)],
) -> Response:
    if _get_authenticated_user_from_cookie(request, db) is not None:
        return RedirectResponse(url='/studio', status_code=HTTPStatus.FOUND)
    return templates.TemplateResponse(
        request,
        'forgot_password.html.jinja',
        {'error': None, 'message': None, 'email': ''},
    )


@router.post('/forgot-password', response_class=HTMLResponse)
def forgot_password_submit(
    request: Request,
    db: Annotated[Session, Depends(get_db)],
    email: Annotated[str, Form()] = '',
) -> HTMLResponse:
    clean_email = email.strip().lower()
    if not clean_email or not is_valid_email(clean_email):
        return templates.TemplateResponse(
            request,
            'forgot_password.html.jinja',
            {
                'error': 'Please enter a valid email address.',
                'message': None,
                'email': clean_email,
            },
            status_code=HTTPStatus.BAD_REQUEST,
        )

    rate_key = f'rate:forgot_password:{clean_email}'
    try:
        acquired = redis_conn.set(rate_key, '1', ex=60, nx=True)
        if not acquired:
            ttl = redis_conn.ttl(rate_key)
            wait_seconds = max(1, ttl) if ttl > 0 else 60
            return templates.TemplateResponse(
                request,
                'forgot_password.html.jinja',
                {
                    'error': f'Please wait {wait_seconds} seconds before requesting another password reset.',
                    'message': None,
                    'email': clean_email,
                },
                status_code=HTTPStatus.TOO_MANY_REQUESTS,
            )
    except RedisError as exc:
        logger.error(
            'Redis rate limit check failed for password reset: %s',
            type(exc).__name__,
            extra={'event': 'rate_limit_check_failed'},
        )
        return templates.TemplateResponse(
            request,
            'forgot_password.html.jinja',
            {
                'error': 'The service is temporarily unavailable. Please try again later.',
                'message': None,
                'email': clean_email,
            },
            status_code=HTTPStatus.SERVICE_UNAVAILABLE,
        )

    try:
        light_queue.enqueue(
            job_send_password_reset_email,
            clean_email,
        )
    except RedisError as exc:
        logger.error(
            'Failed to enqueue password reset email: %s',
            type(exc).__name__,
            extra={'event': 'email_enqueue_failed'},
        )
        try:
            redis_conn.delete(rate_key)
        except RedisError as del_exc:
            logger.debug(
                'Failed to clear password reset rate limit: %s', type(del_exc).__name__
            )

    return templates.TemplateResponse(
        request,
        'forgot_password.html.jinja',
        {
            'error': None,
            'message': 'If an account exists with that email address, a password reset link has been sent. Please check your inbox.',
            'email': clean_email,
        },
    )


@router.get('/reset-password', response_class=HTMLResponse)
def reset_password_page(
    request: Request,
    db: Annotated[Session, Depends(get_db)],
    token: str = '',
) -> HTMLResponse:
    """Render reset password form without mutating account state (scanner-safe)."""
    clean_token = token.strip()
    expire_hours = settings.password_reset_expire_hours
    if not clean_token:
        return templates.TemplateResponse(
            request,
            'reset_password_error.html.jinja',
            {
                'error': 'Password reset link is missing or invalid.',
                'expire_hours': expire_hours,
            },
            status_code=HTTPStatus.BAD_REQUEST,
        )

    payload = decode_password_reset_token(clean_token)
    if not payload:
        return templates.TemplateResponse(
            request,
            'reset_password_error.html.jinja',
            {
                'error': 'Password reset link is invalid or has expired.',
                'expire_hours': expire_hours,
            },
            status_code=HTTPStatus.BAD_REQUEST,
        )

    user_id = payload.get('user_id')
    token_email = payload.get('email')

    user = db.scalar(select(models.User).where(models.User.id == user_id))
    if (
        not user
        or not user.is_active
        or user.email != token_email
        or not verify_password_reset_token(payload, user.hashed_password)
    ):
        return templates.TemplateResponse(
            request,
            'reset_password_error.html.jinja',
            {
                'error': 'Password reset link is invalid, expired, or has already been used.',
                'expire_hours': expire_hours,
            },
            status_code=HTTPStatus.BAD_REQUEST,
        )

    return templates.TemplateResponse(
        request,
        'reset_password.html.jinja',
        {
            'error': None,
            'email': user.email,
            'token': clean_token,
        },
    )


@router.post('/reset-password', response_class=HTMLResponse)
def reset_password_submit(
    request: Request,
    db: Annotated[Session, Depends(get_db)],
    token: Annotated[str, Form()] = '',
    password: Annotated[str, Form()] = '',
    password_confirm: Annotated[str, Form()] = '',
) -> Response:
    clean_token = token.strip() or request.query_params.get('token', '').strip()
    expire_hours = settings.password_reset_expire_hours
    if not clean_token:
        return templates.TemplateResponse(
            request,
            'reset_password_error.html.jinja',
            {
                'error': 'Password reset link is missing or invalid.',
                'expire_hours': expire_hours,
            },
            status_code=HTTPStatus.BAD_REQUEST,
        )

    payload = decode_password_reset_token(clean_token)
    if not payload:
        return templates.TemplateResponse(
            request,
            'reset_password_error.html.jinja',
            {
                'error': 'Password reset link is invalid or has expired.',
                'expire_hours': expire_hours,
            },
            status_code=HTTPStatus.BAD_REQUEST,
        )

    user_id = payload.get('user_id')
    token_email = payload.get('email')

    user = db.scalar(select(models.User).where(models.User.id == user_id))
    if (
        not user
        or not user.is_active
        or user.email != token_email
        or not verify_password_reset_token(payload, user.hashed_password)
    ):
        return templates.TemplateResponse(
            request,
            'reset_password_error.html.jinja',
            {
                'error': 'Password reset link is invalid, expired, or has already been used.',
                'expire_hours': expire_hours,
            },
            status_code=HTTPStatus.BAD_REQUEST,
        )

    if len(password) < 8:
        return templates.TemplateResponse(
            request,
            'reset_password.html.jinja',
            {
                'error': 'Password must be at least 8 characters long.',
                'email': user.email,
                'token': clean_token,
            },
            status_code=HTTPStatus.BAD_REQUEST,
        )

    if len(password) > 256:
        return templates.TemplateResponse(
            request,
            'reset_password.html.jinja',
            {
                'error': 'Password must not exceed 256 characters.',
                'email': user.email,
                'token': clean_token,
            },
            status_code=HTTPStatus.BAD_REQUEST,
        )

    if password != password_confirm:
        return templates.TemplateResponse(
            request,
            'reset_password.html.jinja',
            {
                'error': 'Passwords do not match.',
                'email': user.email,
                'token': clean_token,
            },
            status_code=HTTPStatus.BAD_REQUEST,
        )

    new_hashed = hash_password(password)
    old_hashed = user.hashed_password

    now = datetime.now(UTC)
    stmt = (
        update(models.User)
        .where(
            models.User.id == user.id,
            models.User.hashed_password == old_hashed,
            models.User.is_active.is_(True),
        )
        .values(
            hashed_password=new_hashed,
            is_verified=True,
            verified_at=user.verified_at or now,
            updated_at=now,
            session_revoked_at=now,
        )
        .returning(models.User.id)
    )
    updated_user_id = db.execute(stmt).scalar_one_or_none()
    db.commit()

    if updated_user_id is None:
        return templates.TemplateResponse(
            request,
            'reset_password_error.html.jinja',
            {
                'error': 'Password reset link is invalid, expired, or has already been used.',
                'expire_hours': expire_hours,
            },
            status_code=HTTPStatus.BAD_REQUEST,
        )

    # Revoke all existing sessions across devices for this account
    try:
        expire_seconds = int(
            timedelta(hours=settings.session_token_expire_hours).total_seconds()
        )
        redis_conn.set(
            f'session_revoked:{user.id}',
            int(datetime.now(UTC).timestamp()),
            ex=max(3600, expire_seconds),
        )
    except RedisError as redis_exc:
        logger.debug('Failed to set session revocation marker: %s', redis_exc)

    response = RedirectResponse(
        url='/login?reset=success', status_code=HTTPStatus.SEE_OTHER
    )
    is_secure = (request.url.scheme == 'https') or (
        settings.environment.lower() in ('production', 'prod')
    )
    response.delete_cookie(
        key='veditor_session',
        path='/',
        httponly=True,
        samesite='lax',
        secure=is_secure,
    )
    return response
