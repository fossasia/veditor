import hashlib
import hmac
import http.client
import ipaddress
import json
import logging
import secrets
import socket
import urllib.error
import urllib.request
from datetime import UTC, datetime
from http import HTTPStatus
from typing import Annotated
from urllib.parse import urlsplit
from urllib.request import Request as URLRequest

from fastapi import APIRouter, Depends, HTTPException
from sqlalchemy import any_, delete, func, select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from .. import models, schemas
from ..auth import (
    CurrentUser,
    check_event_access,
    get_client,
    hash_api_key,
    require_role,
)
from ..config import settings
from ..consts import AuthRole, SSOScopeType
from ..db import get_db
from ..models import Event
from ..schemas import (
    ApiKeyCreatedResponse,
    ApiKeyRead,
    RoomRead,
    SSOTokenResponse,
    WebhookInfoResponse,
    WebhookRegisterResponse,
    WebhookTestResponse,
)
from ..security import create_sso_token
from ..storage import StorageBackend, get_storage_backend
from ..tasks import _webhook_opener
from .talks import _cancel_talk_jobs, _lock_event_for_room_operation


logger = logging.getLogger(__name__)

router = APIRouter(
    prefix='/events',
    tags=['events'],
)


@router.post('', response_model=schemas.EventRead, status_code=HTTPStatus.CREATED)
def create_event(
    payload: schemas.EventCreate,
    user: Annotated[CurrentUser, Depends(require_role(AuthRole.ORGANIZER))],
    db: Annotated[Session, Depends(get_db)],
) -> Event:
    if user.is_sso:
        raise HTTPException(
            status_code=HTTPStatus.FORBIDDEN,
            detail='SSO sessions are not permitted to create events',
        )
    created_by = user.user_id if not user.is_machine else None
    event = models.Event(
        name=payload.name,
        source=payload.source,
        external_id=payload.external_id,
        retention_overrides=payload.retention_overrides,
        speaker_magic_link_expire_hours=payload.speaker_magic_link_expire_hours,
        start_date=payload.start_date,
        end_date=payload.end_date,
        timezone=payload.timezone,
        created_by_user_id=created_by,
    )
    db.add(event)
    db.flush()
    if user.is_machine:
        if event.id not in user.event_ids:
            user.event_ids.append(event.id)
        if user.client_id:
            client_record = db.scalar(
                select(models.Client).where(models.Client.id == user.client_id)
            )
            if client_record and event.id not in (client_record.event_ids or []):
                client_record.event_ids = list(
                    set((client_record.event_ids or []) + [event.id])
                )
    db.commit()
    db.refresh(event)
    return event


@router.get('', response_model=list[schemas.EventRead], status_code=HTTPStatus.OK)
def list_events(
    user: Annotated[CurrentUser, Depends(require_role(AuthRole.ORGANIZER))],
    db: Annotated[Session, Depends(get_db)],
) -> list[Event]:
    if user.is_sso:
        if user.scope_type == SSOScopeType.EVENT and user.scope_id:
            return list(
                db.scalars(select(models.Event).where(models.Event.id == user.scope_id))
            )
        raise HTTPException(
            status_code=HTTPStatus.FORBIDDEN,
            detail='SSO session is not authorized to list events',
        )
    if user.is_machine:
        if user.is_platform:
            return list(db.scalars(select(models.Event)))
        return list(
            db.scalars(select(models.Event).where(models.Event.id.in_(user.event_ids)))
        )
    return list(
        db.scalars(
            select(models.Event).where(models.Event.created_by_user_id == user.user_id)
        )
    )


def _room_read(room: models.Room, talks_count: int = 0) -> schemas.RoomRead:
    return schemas.RoomRead(
        id=room.id,
        event_id=room.event_id,
        name=room.name,
        description=room.description,
        created_at=room.created_at,
        talks_count=talks_count,
    )


@router.get('/{event_id}/rooms', response_model=list[schemas.RoomRead])
def list_event_rooms(
    event_id: int,
    user: Annotated[CurrentUser, Depends(require_role(AuthRole.ORGANIZER))],
    db: Annotated[Session, Depends(get_db)],
) -> list[RoomRead]:
    """List event rooms without mutating event or talk records."""
    check_event_access(event_id, user, db)
    rows = db.execute(
        select(models.Room, func.count(models.Talk.id))
        .outerjoin(
            models.Talk,
            (models.Talk.event_id == models.Room.event_id)
            & (models.Talk.room == models.Room.name),
        )
        .where(models.Room.event_id == event_id)
        .group_by(models.Room.id)
        .order_by(func.lower(models.Room.name), models.Room.name)
    ).all()
    return [_room_read(room, count) for room, count in rows]


@router.post(
    '/{event_id}/rooms',
    response_model=schemas.RoomRead,
    status_code=HTTPStatus.CREATED,
)
def create_event_room(
    event_id: int,
    payload: schemas.RoomCreate,
    user: Annotated[CurrentUser, Depends(require_role(AuthRole.ORGANIZER))],
    db: Annotated[Session, Depends(get_db)],
) -> RoomRead:
    """Create an organizer-managed room scoped to one event."""
    if user.is_sso:
        raise HTTPException(status_code=403, detail='SSO sessions cannot manage rooms')
    check_event_access(event_id, user, db)
    _lock_event_for_room_operation(db, event_id)
    room = models.Room(
        event_id=event_id, name=payload.name, description=payload.description
    )
    db.add(room)
    try:
        db.commit()
    except IntegrityError as exc:
        db.rollback()
        raise HTTPException(status_code=409, detail='Room name already exists') from exc
    db.refresh(room)
    return _room_read(room)


@router.patch('/{event_id}/rooms/{room_id}', response_model=schemas.RoomRead)
def update_event_room(
    event_id: int,
    room_id: int,
    payload: schemas.RoomUpdate,
    user: Annotated[CurrentUser, Depends(require_role(AuthRole.ORGANIZER))],
    db: Annotated[Session, Depends(get_db)],
) -> RoomRead:
    """Update a room and synchronize its talk assignments atomically."""
    if user.is_sso:
        raise HTTPException(status_code=403, detail='SSO sessions cannot manage rooms')
    check_event_access(event_id, user, db)
    _lock_event_for_room_operation(db, event_id)
    room = db.scalar(
        select(models.Room)
        .where(models.Room.id == room_id, models.Room.event_id == event_id)
        .with_for_update()
    )
    if not room:
        raise HTTPException(status_code=404, detail='Room not found')
    if payload.name is not None and payload.name != room.name:
        duplicate = db.scalar(
            select(models.Room).where(
                models.Room.event_id == event_id,
                func.lower(models.Room.name) == func.lower(payload.name),
                models.Room.id != room_id,
            )
        )
        if duplicate:
            raise HTTPException(status_code=409, detail='Room name already exists')
        old_name = room.name
        room.name = payload.name
        db.execute(
            update(models.Talk)
            .where(
                models.Talk.event_id == event_id,
                func.lower(func.trim(models.Talk.room)) == func.lower(old_name),
            )
            .values(room=payload.name)
            .execution_options(synchronize_session=False)
        )
    update_data = payload.model_dump(exclude_unset=True)
    if 'description' in update_data:
        room.description = update_data['description']
    try:
        db.commit()
    except IntegrityError as exc:
        db.rollback()
        raise HTTPException(status_code=409, detail='Room name already exists') from exc
    db.refresh(room)
    count = (
        db.scalar(
            select(func.count())
            .select_from(models.Talk)
            .where(models.Talk.event_id == event_id, models.Talk.room == room.name)
        )
        or 0
    )
    return _room_read(room, count)


@router.delete('/{event_id}/rooms/{room_id}')
def delete_event_room(
    event_id: int,
    room_id: int,
    user: Annotated[CurrentUser, Depends(require_role(AuthRole.ORGANIZER))],
    db: Annotated[Session, Depends(get_db)],
) -> dict[str, int | str]:
    """Delete a room and clear assignments for talks in the same event."""
    if user.is_sso:
        raise HTTPException(status_code=403, detail='SSO sessions cannot manage rooms')
    check_event_access(event_id, user, db)
    _lock_event_for_room_operation(db, event_id)
    room = db.scalar(
        select(models.Room)
        .where(models.Room.id == room_id, models.Room.event_id == event_id)
        .with_for_update()
    )
    if not room:
        raise HTTPException(status_code=404, detail='Room not found')
    db.execute(
        update(models.Talk)
        .where(
            models.Talk.event_id == event_id,
            func.lower(func.trim(models.Talk.room)) == func.lower(room.name),
        )
        .values(room=None)
        .execution_options(synchronize_session=False)
    )
    db.delete(room)
    db.commit()
    return {'status': 'ok', 'deleted_id': room_id}


@router.patch('/{event_id}', response_model=schemas.EventRead)
def update_event(
    event_id: int,
    payload: schemas.EventUpdate,
    user: Annotated[CurrentUser, Depends(require_role(AuthRole.ORGANIZER))],
    db: Annotated[Session, Depends(get_db)],
) -> Event:
    if user.is_sso:
        raise HTTPException(
            status_code=HTTPStatus.FORBIDDEN,
            detail='SSO sessions are not permitted to modify events',
        )
    event = check_event_access(event_id, user, db)

    if payload.name is not None:
        clean_name = payload.name.strip()
        if not clean_name:
            raise HTTPException(
                status_code=HTTPStatus.BAD_REQUEST,
                detail='Event name cannot be empty',
            )
        event.name = clean_name

    if payload.source is not None:
        event.source = payload.source

    if payload.external_id is not None:
        event.external_id = payload.external_id

    if payload.retention_overrides is not None:
        event.retention_overrides = payload.retention_overrides

    if payload.speaker_magic_link_expire_hours is not None:
        event.speaker_magic_link_expire_hours = payload.speaker_magic_link_expire_hours

    fields_set = payload.model_fields_set
    new_start = payload.start_date if 'start_date' in fields_set else event.start_date
    new_end = payload.end_date if 'end_date' in fields_set else event.end_date
    if new_start and new_end and new_end < new_start:
        raise HTTPException(
            status_code=HTTPStatus.BAD_REQUEST,
            detail='end_date must be greater than or equal to start_date',
        )
    if 'start_date' in fields_set:
        event.start_date = payload.start_date
    if 'end_date' in fields_set:
        event.end_date = payload.end_date
    if 'timezone' in fields_set:
        event.timezone = payload.timezone

    db.commit()
    db.refresh(event)
    return event


def delete_event_records_and_media(
    event: models.Event,
    db: Session,
    storage: StorageBackend,
) -> None:
    """Cancel talk jobs, delete event DB records, then delete stored recordings."""
    talks = list(event.talks)
    for talk in talks:
        _cancel_talk_jobs(talk.id, storage)

    rec_keys = [
        key
        for key in db.scalars(
            select(models.RoomRecording.storage_key).where(
                models.RoomRecording.event_id == event.id,
                models.RoomRecording.storage_key.is_not(None),
            )
        )
        if key
    ]

    for talk in talks:
        db.execute(delete(models.Review).where(models.Review.talk_id == talk.id))
        db.execute(delete(models.Job).where(models.Job.talk_id == talk.id))
        db.delete(talk)

    db.delete(event)
    db.commit()

    for key in rec_keys:
        try:
            storage.delete(key)
        except (OSError, ValueError) as exc:
            logger.warning('Failed deleting recording storage %s: %s', key, exc)


@router.delete('/{event_id}')
def delete_event(
    event_id: int,
    user: Annotated[CurrentUser, Depends(require_role(AuthRole.ORGANIZER))],
    db: Annotated[Session, Depends(get_db)],
    storage: Annotated[StorageBackend, Depends(get_storage_backend)],
) -> dict[str, int | str]:
    if user.is_sso:
        raise HTTPException(
            status_code=HTTPStatus.FORBIDDEN,
            detail='SSO sessions are not permitted to delete events',
        )
    check_event_access(event_id, user, db)
    event = db.scalar(
        select(models.Event).where(models.Event.id == event_id).with_for_update()
    )
    if not event:
        raise HTTPException(status_code=HTTPStatus.NOT_FOUND, detail='Event not found')

    delete_event_records_and_media(event, db, storage)
    return {'status': 'ok', 'deleted_id': event_id}


@router.post(
    '/{event_identifier}/sso-token',
    response_model=schemas.SSOTokenResponse,
    status_code=HTTPStatus.OK,
)
def create_event_sso_token(
    event_identifier: str,
    client: Annotated[models.Client, Depends(get_client)],
    db: Annotated[Session, Depends(get_db)],
    payload: schemas.EventSSOTokenRequest | None = None,
) -> SSOTokenResponse:
    """
    Issues a short-lived, event-scoped SSO token carrying role=organizer.
    Resolves event by integer ID or external slug (external_id=event_slug).
    Requires caller to be authenticated via X-API-Key only.
    """
    event = None
    if event_identifier.isdigit():
        event = db.scalar(
            select(models.Event).where(models.Event.id == int(event_identifier))
        )
    if not event:
        event_filters = [models.Event.external_id == event_identifier]
        if not client.is_platform and client.event_ids:
            event_filters.append(models.Event.id.in_(client.event_ids))
        event = db.scalar(select(models.Event).where(*event_filters))
    if not event:
        raise HTTPException(
            status_code=HTTPStatus.NOT_FOUND,
            detail='Event not found',
        )
    if not client.is_platform and event.id not in (client.event_ids or []):
        raise HTTPException(
            status_code=HTTPStatus.FORBIDDEN,
            detail='Client is not authorized to mint an SSO token for this event',
        )

    target_role = payload.role if payload and payload.role else AuthRole.ORGANIZER
    target_email = payload.email if payload else None
    target_display_name = payload.display_name if payload else None

    token = create_sso_token(
        scope_type=SSOScopeType.EVENT,
        scope_id=event.id,
        role=target_role,
        expires_in_seconds=settings.sso_token_expire_seconds,
        email=target_email,
        display_name=target_display_name,
    )
    return schemas.SSOTokenResponse(
        token=token,
        token_type='bearer',
        scope_type=SSOScopeType.EVENT,
        scope_id=event.id,
        role=target_role,
        expires_in_seconds=settings.sso_token_expire_seconds,
        url=f'/studio?event_id={event.id}&sso_token={token}',
    )


def _get_event_client(event_id: int, db: Session) -> models.Client | None:
    """Retrieve the primary Client record associated with this event."""
    clients = list(
        db.scalars(
            select(models.Client).where(
                models.Client.is_platform.is_(False),
                any_(models.Client.event_ids) == event_id,
            )
        )
    )
    matching = [c for c in clients if event_id in (c.event_ids or [])]
    if not matching:
        return None
    for c in matching:
        if c.webhook_url:
            return c
    return matching[0]


@router.get(
    '/{event_id}/api-keys',
    response_model=list[schemas.ApiKeyRead],
    status_code=HTTPStatus.OK,
)
def list_event_api_keys(
    event_id: int,
    user: Annotated[CurrentUser, Depends(require_role(AuthRole.ORGANIZER))],
    db: Annotated[Session, Depends(get_db)],
) -> list[ApiKeyRead]:
    """List all active API keys scoped to this event."""
    if user.is_sso:
        raise HTTPException(
            status_code=HTTPStatus.FORBIDDEN,
            detail='SSO sessions are not permitted to manage API keys',
        )
    check_event_access(event_id, user, db)
    event_clients = list(
        db.scalars(
            select(models.Client).where(
                models.Client.is_platform.is_(False),
                any_(models.Client.event_ids) == event_id,
            )
        )
    )
    event_clients = [c for c in event_clients if event_id in (c.event_ids or [])]

    results = []
    for c in event_clients:
        masked = f'client_{c.id}_{c.hashed_key[:8]}...'
        results.append(
            schemas.ApiKeyRead(
                id=c.id,
                name=c.name or f'API Key #{c.id}',
                masked_key=masked,
                event_ids=list(c.event_ids or []),
                webhook_url=c.webhook_url,
                has_webhook_secret=bool(c.webhook_secret),
                created_at=c.created_at,
                last_used_at=c.last_used_at,
            )
        )
    return results


@router.post(
    '/{event_id}/api-keys',
    response_model=schemas.ApiKeyCreatedResponse,
    status_code=HTTPStatus.CREATED,
)
def create_event_api_key(
    event_id: int,
    user: Annotated[CurrentUser, Depends(require_role(AuthRole.ORGANIZER))],
    db: Annotated[Session, Depends(get_db)],
    payload: schemas.ApiKeyCreate | None = None,
) -> ApiKeyCreatedResponse:
    """Generate a new event-scoped API key and return the unhashed key once."""
    if user.is_sso:
        raise HTTPException(
            status_code=HTTPStatus.FORBIDDEN,
            detail='SSO sessions are not permitted to manage API keys',
        )
    check_event_access(event_id, user, db)

    raw_api_key = secrets.token_urlsafe(32)
    hashed_key = hash_api_key(raw_api_key)
    name = (
        payload.name.strip()
        if (payload and payload.name and payload.name.strip())
        else f'Event #{event_id} API Key'
    )
    webhook_url = payload.webhook_url if payload else None
    webhook_secret = payload.webhook_secret if payload else None

    # Enforce at most 1 active API key per event by revoking previous key(s)
    existing_clients = list(
        db.scalars(
            select(models.Client).where(
                models.Client.is_platform.is_(False),
                any_(models.Client.event_ids) == event_id,
            )
        )
    )
    # Preserve existing webhook config from the same client if not explicitly provided
    if existing_clients and (not webhook_url or not webhook_secret):
        webhook_client = next((c for c in existing_clients if c.webhook_url), None)
        if webhook_client:
            if not webhook_url:
                webhook_url = webhook_client.webhook_url
            if not webhook_secret:
                webhook_secret = webhook_client.webhook_secret

    for existing_c in existing_clients:
        remaining = [eid for eid in (existing_c.event_ids or []) if eid != event_id]
        if remaining:
            existing_c.event_ids = remaining
        else:
            db.delete(existing_c)
    db.flush()

    client = models.Client(
        hashed_key=hashed_key,
        event_ids=[event_id],
        name=name,
        webhook_url=webhook_url,
        webhook_secret=webhook_secret,
    )
    db.add(client)
    db.commit()
    db.refresh(client)

    return schemas.ApiKeyCreatedResponse(
        id=client.id,
        name=client.name,
        api_key=raw_api_key,
        event_id=event_id,
        created_at=client.created_at,
    )


@router.delete(
    '/{event_id}/api-keys/{client_id}',
    status_code=HTTPStatus.OK,
)
def revoke_event_api_key(
    event_id: int,
    client_id: int,
    user: Annotated[CurrentUser, Depends(require_role(AuthRole.ORGANIZER))],
    db: Annotated[Session, Depends(get_db)],
) -> dict[str, int | str]:
    """Revoke an API key scoped to this event."""
    if user.is_sso:
        raise HTTPException(
            status_code=HTTPStatus.FORBIDDEN,
            detail='SSO sessions are not permitted to manage API keys',
        )
    check_event_access(event_id, user, db)

    client = db.scalar(select(models.Client).where(models.Client.id == client_id))
    if not client or client.is_platform or event_id not in (client.event_ids or []):
        raise HTTPException(
            status_code=HTTPStatus.NOT_FOUND,
            detail='API key not found for this event',
        )

    remaining = [eid for eid in (client.event_ids or []) if eid != event_id]
    if remaining:
        client.event_ids = remaining
    else:
        db.delete(client)
    db.commit()
    return {'status': 'ok', 'deleted_id': client_id}


@router.get(
    '/{event_id}/webhook',
    response_model=schemas.WebhookInfoResponse,
    status_code=HTTPStatus.OK,
)
def get_event_webhook(
    event_id: int,
    user: Annotated[CurrentUser, Depends(require_role(AuthRole.ORGANIZER))],
    db: Annotated[Session, Depends(get_db)],
) -> WebhookInfoResponse:
    """Retrieve the event's configured outbound webhook settings."""
    check_event_access(event_id, user, db)
    client = _get_event_client(event_id, db)
    if not client or not client.webhook_url:
        return schemas.WebhookInfoResponse(
            url=None,
            has_secret=False,
            masked_secret=None,
        )

    masked_secret = None
    if client.webhook_secret:
        if len(client.webhook_secret) > 8:
            masked_secret = (
                f'{client.webhook_secret[:4]}...{client.webhook_secret[-4:]}'
            )
        else:
            masked_secret = '********'

    return schemas.WebhookInfoResponse(
        url=client.webhook_url,
        has_secret=bool(client.webhook_secret),
        masked_secret=masked_secret,
    )


@router.post(
    '/{event_id}/webhook',
    response_model=schemas.WebhookRegisterResponse,
    status_code=HTTPStatus.OK,
)
def update_event_webhook(
    event_id: int,
    payload: schemas.WebhookRegisterRequest,
    user: Annotated[CurrentUser, Depends(require_role(AuthRole.ORGANIZER))],
    db: Annotated[Session, Depends(get_db)],
) -> WebhookRegisterResponse:
    """Configure or update the outbound webhook URL and secret for an event."""
    if user.is_sso:
        raise HTTPException(
            status_code=HTTPStatus.FORBIDDEN,
            detail='SSO sessions are not permitted to manage webhook settings',
        )
    check_event_access(event_id, user, db)

    client = _get_event_client(event_id, db)
    # Check if client is shared across multiple events; if so, decouple this event
    if client and len(client.event_ids or []) > 1:
        client.event_ids = [eid for eid in client.event_ids if eid != event_id]
        db.flush()
        raw_key = secrets.token_urlsafe(32)
        new_client = models.Client(
            hashed_key=hash_api_key(raw_key),
            event_ids=[event_id],
            name=f'Event #{event_id} Integration',
            webhook_url=client.webhook_url,
            webhook_secret=client.webhook_secret,
        )
        db.add(new_client)
        client = new_client
    elif not client:
        # Create an event-scoped client to hold the webhook configuration
        raw_key = secrets.token_urlsafe(32)
        client = models.Client(
            hashed_key=hash_api_key(raw_key),
            event_ids=[event_id],
            name=f'Event #{event_id} Integration',
        )
        db.add(client)

    provided_secret = (
        payload.secret.strip() if payload.secret and payload.secret.strip() else None
    )

    if provided_secret is not None:
        secret = provided_secret
        secret_was_generated_or_rotated = True
    elif client.webhook_secret:
        secret = client.webhook_secret
        secret_was_generated_or_rotated = False
    else:
        secret = secrets.token_urlsafe(32)
        secret_was_generated_or_rotated = True

    client.webhook_url = payload.url
    client.webhook_secret = secret
    db.commit()
    db.refresh(client)

    # Only return unmasked secret if explicitly provided or newly generated; mask if retained unchanged
    response_secret = (
        secret
        if secret_was_generated_or_rotated
        else (f'{secret[:4]}...{secret[-4:]}' if len(secret) > 8 else '********')
    )

    return schemas.WebhookRegisterResponse(
        status='registered',
        url=payload.url,
        secret=response_secret,
    )


@router.delete(
    '/{event_id}/webhook',
    status_code=HTTPStatus.NO_CONTENT,
)
def delete_event_webhook(
    event_id: int,
    user: Annotated[CurrentUser, Depends(require_role(AuthRole.ORGANIZER))],
    db: Annotated[Session, Depends(get_db)],
) -> None:
    """Clear outbound webhook configuration for this event."""
    if user.is_sso:
        raise HTTPException(
            status_code=HTTPStatus.FORBIDDEN,
            detail='SSO sessions are not permitted to manage webhook settings',
        )
    check_event_access(event_id, user, db)
    client = _get_event_client(event_id, db)
    if client:
        if len(client.event_ids or []) > 1:
            client.event_ids = [eid for eid in client.event_ids if eid != event_id]
        else:
            client.webhook_url = None
            client.webhook_secret = None
        db.commit()


def _validate_webhook_target_ip(url: str) -> None:
    """Validate that the target URL resolves only to public, globally routable IP addresses.
    Rejects loopback, private, link-local, reserved, and multicast IP addresses to mitigate SSRF.
    """
    parsed = urlsplit(url)
    hostname = parsed.hostname
    if not hostname:
        raise ValueError('Invalid URL: missing hostname')

    try:
        raw_ip = ipaddress.ip_address(hostname.strip('[]'))
    except ValueError:
        raw_ip = None

    if raw_ip is not None and (
        not raw_ip.is_global
        or raw_ip.is_multicast
        or raw_ip.is_reserved
        or raw_ip.is_private
        or raw_ip.is_loopback
        or raw_ip.is_link_local
    ):
        raise ValueError(
            f'Requests to private, loopback, link-local, or special IP addresses ({hostname}) are not allowed'
        )

    try:
        addr_info = socket.getaddrinfo(hostname, None)
    except socket.gaierror as exc:
        raise ValueError(
            f"Could not resolve host '{hostname}': {exc.strerror or exc}"
        ) from exc

    if not addr_info:
        raise ValueError(f"Could not resolve host '{hostname}'")

    for item in addr_info:
        sockaddr = item[4]
        ip_str = sockaddr[0]
        try:
            ip_obj = ipaddress.ip_address(ip_str)
        except ValueError as exc:
            raise ValueError(f'Invalid IP address resolved for host: {ip_str}') from exc

        check_ips = [ip_obj]
        if isinstance(ip_obj, ipaddress.IPv6Address):
            if ip_obj.ipv4_mapped:
                check_ips.append(ip_obj.ipv4_mapped)
            elif ip_obj in ipaddress.IPv6Network('64:ff9b::/96'):
                check_ips.append(ipaddress.IPv4Address(ip_obj.packed[-4:]))

        for target_ip in check_ips:
            if (
                not target_ip.is_global
                or target_ip.is_multicast
                or target_ip.is_reserved
                or target_ip.is_private
                or target_ip.is_loopback
                or target_ip.is_link_local
            ):
                raise ValueError(
                    f'Requests to private, loopback, link-local, or special IP addresses ({ip_str}) are not allowed'
                )


@router.post(
    '/{event_id}/webhook/test',
    response_model=schemas.WebhookTestResponse,
    status_code=HTTPStatus.OK,
)
def test_event_webhook(
    event_id: int,
    payload: schemas.WebhookTestRequest,
    user: Annotated[CurrentUser, Depends(require_role(AuthRole.ORGANIZER))],
    db: Annotated[Session, Depends(get_db)],
) -> WebhookTestResponse:
    """Send a signed test ping webhook to verify destination URL and HMAC secret."""
    if user.is_sso:
        raise HTTPException(
            status_code=HTTPStatus.FORBIDDEN,
            detail='SSO sessions are not permitted to manage webhook settings',
        )
    check_event_access(event_id, user, db)
    client = _get_event_client(event_id, db)

    target_url = (
        payload.url.strip() if payload.url and payload.url.strip() else None
    ) or (client.webhook_url if client else None)

    provided_secret = (
        payload.secret.strip() if payload.secret and payload.secret.strip() else None
    )
    if provided_secret:
        target_secret = provided_secret
    elif (
        client
        and client.webhook_secret
        and (not payload.url or payload.url.strip() == client.webhook_url)
    ):
        target_secret = client.webhook_secret
    else:
        target_secret = None

    if not target_url:
        raise HTTPException(
            status_code=HTTPStatus.BAD_REQUEST,
            detail='No webhook URL provided or configured for testing.',
        )
    if not target_secret:
        raise HTTPException(
            status_code=HTTPStatus.BAD_REQUEST,
            detail='No webhook secret provided or configured for testing.',
        )

    # Validate target URL against SSRF
    try:
        _validate_webhook_target_ip(target_url)
    except ValueError as exc:
        return schemas.WebhookTestResponse(
            success=False,
            status_code=None,
            message=f'SSRF validation failed: {exc}',
        )

    test_payload = {
        'event': 'ping',
        'event_id': event_id,
        'timestamp': datetime.now(UTC).isoformat(),
        'message': 'VEditor webhook connectivity test',
    }

    try:
        payload_bytes = json.dumps(
            test_payload, separators=(',', ':'), sort_keys=True
        ).encode('utf-8')
        signature = hmac.new(
            target_secret.encode('utf-8'), payload_bytes, hashlib.sha256
        ).hexdigest()

        headers = {
            'Content-Type': 'application/json',
            'X-VEditor-Signature': f'sha256={signature}',
            'User-Agent': 'VEditor-Webhook/1.0',
        }
        req = URLRequest(
            target_url,
            data=payload_bytes,
            headers=headers,
            method='POST',
        )
        with _webhook_opener.open(req, timeout=5) as resp:
            status_code = resp.status
            return schemas.WebhookTestResponse(
                success=True,
                status_code=status_code,
                message=f'Webhook ping delivered successfully (HTTP {status_code}).',
            )
    except urllib.error.HTTPError as exc:
        return schemas.WebhookTestResponse(
            success=False,
            status_code=exc.code,
            message=f'Endpoint returned HTTP {exc.code}: {exc.reason}',
        )
    except urllib.error.URLError as exc:
        return schemas.WebhookTestResponse(
            success=False,
            status_code=None,
            message=f'Connection failed: {exc.reason}',
        )
    except (http.client.HTTPException, OSError, ValueError) as exc:
        return schemas.WebhookTestResponse(
            success=False,
            status_code=None,
            message=f'Delivery failed: {exc!s}',
        )
