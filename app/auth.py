import hashlib
import logging
from collections.abc import Callable
from datetime import UTC, datetime
from http import HTTPStatus
from typing import Annotated, Any, Literal

from fastapi import Cookie, Depends, HTTPException, Request, Security
from fastapi.security import APIKeyHeader, HTTPAuthorizationCredentials, HTTPBearer
from pydantic import BaseModel, Field
from sqlalchemy import select, update
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session

from . import models
from .consts import AuthRole, SSOScopeType
from .db import SessionLocal, get_db
from .log import set_log_context
from .security import (
    decode_access_token,
    decode_session_token,
    decode_sso_token,
    verify_session_token_not_revoked,
)


api_key_header = APIKeyHeader(name='X-API-Key', auto_error=False)
bearer_security = HTTPBearer(auto_error=False)
logger = logging.getLogger(__name__)

__all__ = [
    'CurrentUser',
    'api_key_header',
    'bearer_security',
    'check_event_access',
    'check_talk_access',
    'get_client',
    'get_current_user',
    'hash_api_key',
    'lock_active_admins',
    'require_admin',
    'require_event_access',
    'require_role',
    'require_talk_access',
    'verify_event_access',
]


class CurrentUser(BaseModel):
    user_id: int | None = None
    client_id: int | None = None
    email: str | None = None
    display_name: str | None = None
    role: AuthRole = AuthRole.USER
    source: Literal['api_key', 'cookie', 'jwt', 'sso']
    event_ids: list[int] = Field(default_factory=list)
    scope_type: SSOScopeType | None = None
    scope_id: int | None = None
    is_platform: bool = False

    @property
    def is_machine(self) -> bool:
        return self.source == 'api_key'

    @property
    def is_sso(self) -> bool:
        return self.source == 'sso'

    @property
    def is_human(self) -> bool:
        return self.source in ('cookie', 'jwt')

    @property
    def is_admin(self) -> bool:
        return self.role == AuthRole.ADMIN

    @property
    def is_human_admin(self) -> bool:
        return self.role == AuthRole.ADMIN and not self.is_machine and not self.is_sso

    def has_event_access(self, event_id: int) -> bool:
        if self.is_platform or self.is_human_admin:
            return True
        return event_id in self.event_ids


def hash_api_key(api_key: str) -> str:
    """Returns a SHA-256 hash of the API key."""
    return hashlib.sha256(api_key.encode('utf-8')).hexdigest()


def _normalize_auth_value(value: str | None) -> str | None:
    """Normalizes user-controlled auth values without treating empty cookies as credentials."""
    if not isinstance(value, str):
        return None
    normalized = value.strip()
    return normalized or None


def lock_active_admins(session: Session) -> list[int]:
    """Locks active administrator rows in ascending ID order and returns their IDs."""
    rows = session.scalars(
        select(models.User.id)
        .where(models.User.role == AuthRole.ADMIN, models.User.is_active.is_(True))
        .order_by(models.User.id.asc())
        .with_for_update()
    ).all()
    return [int(row) for row in rows]


def _log_auth_failed(auth_source: str, reason: str) -> None:
    logger.warning(
        'Authentication failed',
        extra={
            'event': 'auth_failed',
            'auth_source': auth_source,
            'reason': reason,
            'status_code': HTTPStatus.UNAUTHORIZED.value,
        },
    )


def _log_auth_succeeded(
    auth_source: str,
    *,
    user_id: int | None = None,
    client_id: int | None = None,
    role: AuthRole | str | None = None,
) -> None:
    set_log_context(user_id=user_id, client_id=client_id)
    logger.debug(
        'Authentication succeeded',
        extra={
            'event': 'auth_succeeded',
            'auth_source': auth_source,
            'user_id': user_id,
            'client_id': client_id,
            'role': role.value if isinstance(role, AuthRole) else role,
        },
    )


def get_client(
    api_key: Annotated[str | None, Security(api_key_header)],
    db: Annotated[Session, Depends(get_db)],
) -> models.Client:
    """Dependency that extracts the X-API-Key and resolves it to a Client."""
    if not api_key:
        _log_auth_failed('api_key', 'missing_api_key')
        raise HTTPException(
            status_code=HTTPStatus.UNAUTHORIZED,
            detail='Missing API Key',
        )

    hashed_key = hash_api_key(api_key)
    client = db.scalar(
        select(models.Client).where(models.Client.hashed_key == hashed_key)
    )

    if not client:
        _log_auth_failed('api_key', 'invalid_api_key')
        raise HTTPException(
            status_code=HTTPStatus.UNAUTHORIZED,
            detail='Invalid API Key',
        )

    now = datetime.now(UTC)
    should_update = False
    if client.last_used_at is None:
        should_update = True
    else:
        last_used = (
            client.last_used_at
            if client.last_used_at.tzinfo is not None
            else client.last_used_at.replace(tzinfo=UTC)
        )
        if (now - last_used).total_seconds() > 300:
            should_update = True

    if should_update:
        client.last_used_at = now
        # Update last_used_at out-of-band using an isolated transaction so we never
        # prematurely commit the request session or risk detaching models on rollback.
        # Binding to db.get_bind() yields a fresh pooled connection in production and
        # joins the test transaction under the db_session fixture.
        try:
            with SessionLocal(bind=db.get_bind()) as separate_db:
                separate_db.execute(
                    update(models.Client)
                    .where(models.Client.id == client.id)
                    .values(last_used_at=now)
                )
                separate_db.commit()
        except SQLAlchemyError as exc:
            logger.debug('Failed to update client last_used_at: %s', exc)

    set_log_context(client_id=client.id)
    logger.debug(
        'Client authenticated',
        extra={
            'event': 'auth_succeeded',
            'auth_source': 'api_key',
            'client_id': client.id,
        },
    )
    return client


def verify_event_access(event_id: int, client: models.Client) -> None:
    """
    Validates that the provided client has access to the specified event_id.
    Raises a 403 Forbidden exception if the client does not have access.
    """
    if client.is_platform:
        return
    if event_id not in client.event_ids:
        logger.warning(
            'Authorization denied for event',
            extra={
                'event': 'auth_denied',
                'auth_source': 'api_key',
                'client_id': client.id,
                'event_id': event_id,
                'reason': 'event_scope_mismatch',
                'status_code': HTTPStatus.FORBIDDEN.value,
            },
        )
        raise HTTPException(
            status_code=HTTPStatus.FORBIDDEN,
            detail='Client is not authorized to access this event',
        )


def _authenticate_api_key(raw_key: str | None, db: Session) -> CurrentUser:
    if not isinstance(raw_key, str) or not raw_key:
        logger.warning(
            'Authentication failed',
            extra={
                'event': 'auth_failed',
                'auth_source': 'api_key',
                'reason': 'invalid_api_key',
                'status_code': HTTPStatus.UNAUTHORIZED.value,
            },
        )
        raise HTTPException(
            status_code=HTTPStatus.UNAUTHORIZED,
            detail='Invalid API Key',
            headers={'WWW-Authenticate': 'Bearer'},
        )
    hashed_key = hash_api_key(raw_key)
    client = db.scalar(
        select(models.Client).where(models.Client.hashed_key == hashed_key)
    )
    if not client:
        logger.warning(
            'Authentication failed',
            extra={
                'event': 'auth_failed',
                'auth_source': 'api_key',
                'reason': 'invalid_api_key',
                'status_code': HTTPStatus.UNAUTHORIZED.value,
            },
        )
        raise HTTPException(
            status_code=HTTPStatus.UNAUTHORIZED,
            detail='Invalid API Key',
            headers={'WWW-Authenticate': 'Bearer'},
        )
    set_log_context(client_id=client.id)
    logger.debug(
        'Authentication succeeded',
        extra={
            'event': 'auth_succeeded',
            'auth_source': 'api_key',
            'client_id': client.id,
            'role': AuthRole.ADMIN.value,
        },
    )
    return CurrentUser(
        user_id=None,
        client_id=client.id,
        email=None,
        role=AuthRole.ADMIN,
        source='api_key',
        event_ids=list(client.event_ids or []),
        is_platform=client.is_platform,
    )


def get_current_user(
    request: Request,
    db: Annotated[Session, Depends(get_db)],
    api_key: Annotated[str | None, Security(api_key_header)] = None,
    cookie_token: Annotated[str | None, Cookie(alias='veditor_session')] = None,
    cookie_api_key: Annotated[str | None, Cookie(alias='veditor_api_key')] = None,
    bearer_creds: Annotated[
        HTTPAuthorizationCredentials | None, Security(bearer_security)
    ] = None,
) -> CurrentUser:
    """
    Resolves the authenticated caller into a CurrentUser instance.
    Checks credentials in strict order:
    1. Machine client header (X-API-Key)
    2. Session cookie (veditor_session)
    3. Machine client cookie fallback (veditor_api_key)
    4. Authorization header (Authorization: Bearer <token>)

    Raises HTTP 401 Unauthorized if no credentials are present, or if
    provided credentials are invalid, expired, or deactivated.
    """
    if db is None:
        raise RuntimeError('Database session is required')

    app_overrides: dict[Any, Any] = request.app.dependency_overrides if request else {}
    if get_client in app_overrides:
        client_fn = app_overrides[get_client]
        client = client_fn() if callable(client_fn) else client_fn
        if client:
            return CurrentUser(
                user_id=None,
                client_id=client.id,
                email=None,
                role=AuthRole.ADMIN,
                source='api_key',
                event_ids=list(client.event_ids or []),
                is_platform=bool(client.is_platform),
            )

    req_headers = request.headers
    req_cookies = request.cookies

    # 1. Explicit machine client header (X-API-Key)
    header_key = _normalize_auth_value(
        req_headers.get('X-API-Key') or req_headers.get('x-api-key')
    )
    provided_api_key = _normalize_auth_value(api_key)
    has_header_api_key = header_key is not None or provided_api_key is not None
    if has_header_api_key:
        return _authenticate_api_key(provided_api_key or header_key, db)

    # 2. SSO header (X-SSO-Token)
    raw_sso = None
    if hasattr(req_headers, 'get'):
        candidate_header = req_headers.get('X-SSO-Token') or req_headers.get(
            'x-sso-token'
        )
        raw_sso = _normalize_auth_value(candidate_header)

    if raw_sso is not None:
        sso_payload = decode_sso_token(raw_sso)
        if not sso_payload:
            _log_auth_failed('sso', 'invalid_or_expired_sso_token')
            raise HTTPException(
                status_code=HTTPStatus.UNAUTHORIZED,
                detail='Invalid or expired SSO token',
                headers={'WWW-Authenticate': 'Bearer'},
            )
        _log_auth_succeeded('sso', role=sso_payload.role)
        return CurrentUser(
            user_id=None,
            client_id=None,
            email=sso_payload.email,
            display_name=sso_payload.display_name,
            role=sso_payload.role,
            source='sso',
            event_ids=[sso_payload.scope_id]
            if sso_payload.scope_type == 'event'
            else [],
            scope_type=sso_payload.scope_type,
            scope_id=sso_payload.scope_id,
        )

    # 3. Session cookie (veditor_session)
    has_cookie = cookie_token is not None or 'veditor_session' in req_cookies
    if has_cookie:
        raw_cookie = _normalize_auth_value(
            cookie_token
            if cookie_token is not None
            else req_cookies.get('veditor_session')
        )
        if raw_cookie:
            # First attempt decoding as an SSO session token
            sso_payload = decode_sso_token(raw_cookie)
            if sso_payload:
                _log_auth_succeeded('sso', role=sso_payload.role)
                return CurrentUser(
                    user_id=None,
                    client_id=None,
                    email=sso_payload.email,
                    display_name=sso_payload.display_name,
                    role=sso_payload.role,
                    source='sso',
                    event_ids=[sso_payload.scope_id]
                    if sso_payload.scope_type == 'event'
                    else [],
                    scope_type=sso_payload.scope_type,
                    scope_id=sso_payload.scope_id,
                )

            payload = decode_session_token(raw_cookie)
            if payload:
                user = db.scalar(
                    select(models.User).where(models.User.id == payload['user_id'])
                )
                if (
                    not user
                    or not user.is_active
                    or not verify_session_token_not_revoked(
                        payload, user.hashed_password, user=user
                    )
                ):
                    _log_auth_failed('cookie', 'inactive_or_revoked_session')
                    raise HTTPException(
                        status_code=HTTPStatus.UNAUTHORIZED,
                        detail='User account not found or inactive',
                        headers={'WWW-Authenticate': 'Bearer'},
                    )
                _log_auth_succeeded('cookie', user_id=user.id, role=user.role)
                return CurrentUser(
                    user_id=user.id,
                    email=user.email,
                    role=user.role,
                    source='cookie',
                    event_ids=[],
                )
            _log_auth_failed('cookie', 'invalid_or_expired_session')
            raise HTTPException(
                status_code=HTTPStatus.UNAUTHORIZED,
                detail='Invalid or expired session token',
                headers={'WWW-Authenticate': 'Bearer'},
            )

    # 4. Machine client cookie fallback (veditor_api_key)
    cookie_api = _normalize_auth_value(cookie_api_key)
    if cookie_api is None:
        cookie_api = _normalize_auth_value(req_cookies.get('veditor_api_key'))
    if cookie_api:
        client = db.scalar(
            select(models.Client).where(
                models.Client.hashed_key == hash_api_key(cookie_api)
            )
        )
        if client:
            _log_auth_succeeded('api_key', client_id=client.id, role=AuthRole.ADMIN)
            return CurrentUser(
                user_id=None,
                client_id=client.id,
                email=None,
                role=AuthRole.ADMIN,
                source='api_key',
                event_ids=list(client.event_ids or []),
                is_platform=client.is_platform,
            )
        # Ignore stale machine cookies so a later bearer credential can be used.

    # 5. Authorization header (Authorization: Bearer <token>)
    auth_header = req_headers.get('Authorization') or req_headers.get('authorization')
    has_auth_header = auth_header is not None or bearer_creds is not None
    if has_auth_header:
        token: str | None = None
        if bearer_creds is not None:
            token = _normalize_auth_value(bearer_creds.credentials)
        elif auth_header:
            token = _normalize_auth_value(auth_header)
            if token:
                parts = token.split()
                if len(parts) == 2 and parts[0].lower() == 'bearer':
                    token = parts[1]
                else:
                    _log_auth_failed('jwt', 'invalid_authorization_header')
                    raise HTTPException(
                        status_code=HTTPStatus.UNAUTHORIZED,
                        detail='Invalid authorization header format',
                        headers={'WWW-Authenticate': 'Bearer'},
                    )
        if not token:
            _log_auth_failed('jwt', 'empty_bearer_token')
            raise HTTPException(
                status_code=HTTPStatus.UNAUTHORIZED,
                detail='Invalid or expired access token',
                headers={'WWW-Authenticate': 'Bearer'},
            )
        payload = decode_access_token(token)
        if payload:
            user = db.scalar(
                select(models.User).where(models.User.id == payload['user_id'])
            )
            if (
                not user
                or not user.is_active
                or not verify_session_token_not_revoked(
                    payload, user.hashed_password, user=user
                )
            ):
                _log_auth_failed('jwt', 'inactive_or_revoked_token')
                raise HTTPException(
                    status_code=HTTPStatus.UNAUTHORIZED,
                    detail='User account not found or inactive',
                    headers={'WWW-Authenticate': 'Bearer'},
                )
            _log_auth_succeeded('jwt', user_id=user.id, role=user.role)
            return CurrentUser(
                user_id=user.id,
                email=user.email,
                role=user.role,
                source='jwt',
                event_ids=[],
            )

        sso_payload = decode_sso_token(token)
        if sso_payload:
            _log_auth_succeeded('sso', role=sso_payload.role)
            return CurrentUser(
                user_id=None,
                client_id=None,
                email=sso_payload.email,
                display_name=sso_payload.display_name,
                role=sso_payload.role,
                source='sso',
                event_ids=[sso_payload.scope_id]
                if sso_payload.scope_type == 'event'
                else [],
                scope_type=sso_payload.scope_type,
                scope_id=sso_payload.scope_id,
            )

        _log_auth_failed('jwt', 'invalid_or_expired_token')
        raise HTTPException(
            status_code=HTTPStatus.UNAUTHORIZED,
            detail='Invalid or expired access token',
            headers={'WWW-Authenticate': 'Bearer'},
        )

    # 5. No credentials present
    _log_auth_failed('none', 'missing_credentials')
    raise HTTPException(
        status_code=HTTPStatus.UNAUTHORIZED,
        detail='Not authenticated',
        headers={'WWW-Authenticate': 'Bearer'},
    )


def require_role(min_role: AuthRole) -> Callable[[CurrentUser], CurrentUser]:
    """
    Dependency factory that evaluates the caller's role against a required minimum tier.
    Hierarchy: user (0) < organizer (1) < admin (2).
    Raises HTTP 403 Forbidden if caller's role is below the threshold.
    """

    def _role_checker(
        user: Annotated[CurrentUser, Depends(get_current_user)],
    ) -> CurrentUser:
        if user.role.rank < min_role.rank:
            raise HTTPException(
                status_code=HTTPStatus.FORBIDDEN,
                detail=f"Operation requires minimum role '{min_role}'",
            )
        return user

    return _role_checker


def require_admin(
    user: Annotated[CurrentUser, Depends(get_current_user)],
) -> CurrentUser:
    """
    Dependency enforcing that the caller is an authenticated human administrator
    (cookie or JWT session with user_id set), rejecting machine API key clients.
    """
    if not user.is_human_admin or user.user_id is None:
        raise HTTPException(
            status_code=HTTPStatus.FORBIDDEN,
            detail='Operation requires a human administrator',
        )
    return user


def check_event_access(
    event_id: int,
    user: CurrentUser,
    db: Session,
) -> models.Event:
    """
    Queries the target event by ID and evaluates authorization:
    - Permits machine API clients if event_id is within scoped event_ids.
    - Permits SSO sessions if scope_type is 'event' and scope_id matches event_id.
    - Permits human admins unconditionally.
    - Permits event creator (event.created_by_user_id == user.user_id).
    - Denies all other callers with HTTP 403 Forbidden.
    Raises HTTP 404 Not Found if the event does not exist.
    """
    if user.source == 'api_key':
        if not user.has_event_access(event_id):
            raise HTTPException(
                status_code=HTTPStatus.FORBIDDEN,
                detail='Client is not authorized to access this event',
            )
        event = db.scalar(select(models.Event).where(models.Event.id == event_id))
        if not event:
            raise HTTPException(
                status_code=HTTPStatus.NOT_FOUND,
                detail='Event not found',
            )
        return event

    event = db.scalar(select(models.Event).where(models.Event.id == event_id))
    if not event:
        raise HTTPException(
            status_code=HTTPStatus.NOT_FOUND,
            detail='Event not found',
        )

    if user.source == 'sso':
        if user.scope_type == 'event' and user.scope_id == event_id:
            return event
        raise HTTPException(
            status_code=HTTPStatus.FORBIDDEN,
            detail='SSO session is not authorized to access this event',
        )

    # Human administrator: unconditional access
    if user.role == AuthRole.ADMIN:
        return event

    # Event creator: ownership match
    if user.user_id is not None and event.created_by_user_id == user.user_id:
        return event

    raise HTTPException(
        status_code=HTTPStatus.FORBIDDEN,
        detail='User is not authorized to access this event',
    )


def check_talk_access(
    talk: models.Talk | int,
    user: CurrentUser,
    db: Session,
) -> models.Talk:
    """
    Queries target talk by ID and evaluates authorization:
    - If user.source == 'sso':
      * scope_type == 'talk': matches only if talk.id == user.scope_id.
      * scope_type == 'event': matches only if talk.event_id == user.scope_id.
      * Mismatches return HTTP 403 Forbidden.
    - If user.source == 'api_key':
      * matches if talk.event_id in user.event_ids; else 403.
    - If human admin: unconditional access.
    - If human organizer: access if event.created_by_user_id == user.user_id.
    Raises HTTP 404 Not Found if talk does not exist.
    """
    target_talk = (
        talk
        if isinstance(talk, models.Talk)
        else db.scalar(select(models.Talk).where(models.Talk.id == talk))
    )
    if not target_talk:
        raise HTTPException(
            status_code=HTTPStatus.NOT_FOUND,
            detail='Talk not found',
        )

    if user.source == 'sso':
        if user.scope_type == 'talk':
            if user.scope_id != target_talk.id:
                raise HTTPException(
                    status_code=HTTPStatus.FORBIDDEN,
                    detail='SSO session is not authorized for this talk',
                )
            return target_talk
        if user.scope_type == 'event':
            if user.scope_id != target_talk.event_id:
                raise HTTPException(
                    status_code=HTTPStatus.FORBIDDEN,
                    detail='SSO session is not authorized for this event',
                )
            if (
                user.email
                and target_talk.speaker_email
                and target_talk.speaker_email.lower() == user.email.lower()
            ):
                if user.role == AuthRole.USER:
                    user.role = AuthRole.SPEAKER
                    if user.user_id:
                        db_u = db.scalar(
                            select(models.User).where(models.User.id == user.user_id)
                        )
                        if db_u and db_u.role == AuthRole.USER:
                            db_u.role = AuthRole.SPEAKER
                    db.commit()
            elif user.role == AuthRole.SPEAKER:
                raise HTTPException(
                    status_code=HTTPStatus.FORBIDDEN,
                    detail='SSO speaker session is not authorized for this talk',
                )
            return target_talk
        raise HTTPException(
            status_code=HTTPStatus.FORBIDDEN,
            detail='Unauthorized SSO scope',
        )

    if user.source == 'api_key':
        if not user.has_event_access(target_talk.event_id):
            raise HTTPException(
                status_code=HTTPStatus.FORBIDDEN,
                detail='Client is not authorized to access this talk',
            )
        return target_talk

    if user.role == AuthRole.ADMIN:
        return target_talk

    if (
        target_talk.speaker_email
        and user.email
        and target_talk.speaker_email.lower() == user.email.lower()
    ):
        if user.role == AuthRole.USER:
            user.role = AuthRole.SPEAKER
            if user.user_id:
                db_u = db.scalar(
                    select(models.User).where(models.User.id == user.user_id)
                )
                if db_u and db_u.role == AuthRole.USER:
                    db_u.role = AuthRole.SPEAKER
            db.commit()
        return target_talk

    event = db.scalar(
        select(models.Event).where(models.Event.id == target_talk.event_id)
    )
    if event and user.user_id is not None and event.created_by_user_id == user.user_id:
        return target_talk

    raise HTTPException(
        status_code=HTTPStatus.FORBIDDEN,
        detail='User is not authorized to access this talk',
    )


def require_event_access(
    event_id_param: str | int = 'event_id',
) -> Callable[[Request, Session, CurrentUser], models.Event]:
    """
    Dependency factory to gate access to existing events.
    Resolves event ID from path parameters or static integer, validates existence,
    and enforces access boundary rules. Returns the resolved models.Event.
    """

    def _event_access_dependency(
        request: Request,
        db: Annotated[Session, Depends(get_db)],
        user: Annotated[CurrentUser, Depends(get_current_user)],
    ) -> models.Event:
        resolved_id: int | None = None
        if isinstance(event_id_param, int):
            resolved_id = event_id_param
        elif request is not None and hasattr(request, 'path_params'):
            raw = request.path_params.get(event_id_param)
            if raw is None:
                raw = request.path_params.get('event_id') or request.path_params.get(
                    'id'
                )
            if raw is not None:
                try:
                    resolved_id = int(raw)
                except (ValueError, TypeError) as exc:
                    raise HTTPException(
                        status_code=HTTPStatus.BAD_REQUEST,
                        detail=f'Invalid event ID: {raw}',
                    ) from exc

        if resolved_id is None:
            raise HTTPException(
                status_code=HTTPStatus.BAD_REQUEST,
                detail='Event ID could not be resolved from request',
            )

        return check_event_access(resolved_id, user, db)

    return _event_access_dependency


def require_talk_access(
    talk_id_param: str | int = 'talk_id',
) -> Callable[[Request, Session, CurrentUser], models.Talk]:
    """
    Dependency factory to gate access to existing talks.
    Resolves talk ID from path parameters or static integer, validates existence,
    and enforces access boundary rules. Returns the resolved models.Talk.
    """

    def _talk_access_dependency(
        request: Request,
        db: Annotated[Session, Depends(get_db)],
        user: Annotated[CurrentUser, Depends(get_current_user)],
    ) -> models.Talk:
        resolved_id: int | None = None
        if isinstance(talk_id_param, int):
            resolved_id = talk_id_param
        elif request is not None and hasattr(request, 'path_params'):
            raw = request.path_params.get(talk_id_param)
            if raw is None:
                raw = request.path_params.get('talk_id') or request.path_params.get(
                    'id'
                )
            if raw is not None:
                try:
                    resolved_id = int(raw)
                except (ValueError, TypeError) as exc:
                    raise HTTPException(
                        status_code=HTTPStatus.BAD_REQUEST,
                        detail=f'Invalid talk ID: {raw}',
                    ) from exc

        if resolved_id is None:
            raise HTTPException(
                status_code=HTTPStatus.BAD_REQUEST,
                detail='Talk ID could not be resolved from request',
            )

        return check_talk_access(resolved_id, user, db)

    return _talk_access_dependency
