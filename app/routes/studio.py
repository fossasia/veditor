import logging
import urllib.parse
from datetime import UTC, date, datetime
from http import HTTPStatus
from pathlib import Path
from typing import Annotated
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError, available_timezones

from fastapi import (
    APIRouter,
    Depends,
    File,
    Form,
    HTTPException,
    Request,
    UploadFile,
)
from fastapi.responses import FileResponse, HTMLResponse, RedirectResponse, Response
from redis.exceptions import RedisError
from rq import Retry
from sqlalchemy import and_, false, func, or_, select
from sqlalchemy.orm import Session, selectinload

from .. import models, schemas
from ..auth import CurrentUser, hash_api_key, is_sso_talk_authorized
from ..config import get_setting, settings
from ..consts import AuthRole, AuthSource, RecordingStatus, SSOScopeType, TalkStatus
from ..db import get_db
from ..i18n import gettext as _
from ..ingest import (
    BumperUploadTooLargeError,
    IngestPathRejectedError,
    stage_custom_clip,
    stage_uploaded_bumper,
)
from ..pipeline.detect import TalkMatch, match_talks_to_recording
from ..queue import light_queue
from ..security import SSOTokenPayload, decode_sso_token
from ..states import TRANSITIONS, advance
from ..storage import StorageBackend, get_storage_backend
from ..tasks import job_send_speaker_handoff_email, job_waveform
from ..ui.templating import templates
from ..webhook import dispatch_talk_webhook
from .auth import _get_authenticated_user_from_cookie
from .events import delete_event_records_and_media
from .talks import (
    _talk_local_date,
    attach_room_recording,
    get_room_days,
)


logger = logging.getLogger(__name__)

router = APIRouter(prefix='/studio', tags=['studio'])

# Characters that would end a URL path early. The ASGI path is decoded, so a
# room named "Q&A?" must have these re-escaped before the path is reused.
_PATH_DELIMITERS = str.maketrans({'%': '%25', '?': '%3F', '#': '%23'})


def _request_path_and_query(request: Request) -> tuple[str, str]:
    """Return the decoded path and raw query string from the ASGI scope.

    request.url re-parses the decoded path, so a "?" or "#" in a room name
    would cut the path short there; the scope keeps them intact.
    """
    path = request.scope.get('root_path', '') + request.scope['path']
    query = request.scope.get('query_string', b'').decode('latin-1')
    return path, query


def get_ui_client(
    request: Request,
    db: Annotated[Session, Depends(get_db)],
) -> models.Client:
    """Dependency that extracts API Key from Header or Cookie."""
    api_key = request.headers.get('X-API-Key') or request.cookies.get('veditor_api_key')
    if not api_key:
        raise HTTPException(
            status_code=HTTPStatus.UNAUTHORIZED,
            detail='Missing API Key. Please provide X-API-Key header or veditor_api_key cookie.',
        )
    hashed_key = hash_api_key(api_key)
    client = db.scalar(
        select(models.Client).where(models.Client.hashed_key == hashed_key)
    )
    if not client:
        raise HTTPException(
            status_code=HTTPStatus.UNAUTHORIZED,
            detail='Invalid API Key. Please verify your credentials.',
        )
    return client


def get_optional_ui_client(
    request: Request,
    db: Annotated[Session, Depends(get_db)],
) -> models.Client | None:
    """Optional dependency that extracts API Key if present."""
    api_key = request.headers.get('X-API-Key') or request.cookies.get('veditor_api_key')
    if not api_key:
        return None
    hashed_key = hash_api_key(api_key)
    return db.scalar(
        select(models.Client).where(models.Client.hashed_key == hashed_key)
    )


def _authorize_studio_talk(
    talk_id: int,
    request: Request,
    db: Session,
    not_found_detail: str | None = None,
) -> models.Talk:
    """
    Authorizes access to a talk in studio endpoints.
    Supports:
    1. Authenticated human session users (veditor_session cookie):
       - admin: access to any talk
       - organizer/user: access to talks in events created by the user
    2. API Key machine clients (X-API-Key header or veditor_api_key cookie):
       - access if talk.event_id in client.event_ids
    Raises 401 if unauthenticated, 404 if talk does not exist or caller is unauthorized.
    """
    resolved_not_found = not_found_detail or _('Talk not found')
    raw_sso = request.query_params.get('sso_token') or request.cookies.get(
        'veditor_session'
    )
    if raw_sso:
        sso_payload = decode_sso_token(raw_sso)
        if sso_payload:
            talk = db.scalar(select(models.Talk).where(models.Talk.id == talk_id))
            if not talk:
                raise HTTPException(
                    status_code=HTTPStatus.NOT_FOUND,
                    detail=resolved_not_found,
                )
            if not is_sso_talk_authorized(
                sso_payload.scope_type,
                sso_payload.scope_id,
                sso_payload.role,
                sso_payload.email,
                talk,
            ):
                raise HTTPException(
                    status_code=HTTPStatus.NOT_FOUND,
                    detail=resolved_not_found,
                )
            if hasattr(request, 'state'):
                request.state.user = CurrentUser(
                    email=sso_payload.email,
                    display_name=sso_payload.display_name,
                    role=sso_payload.role,
                    source=AuthSource.SSO,
                    event_ids=[sso_payload.scope_id]
                    if sso_payload.scope_type == SSOScopeType.EVENT
                    else [],
                    scope_type=sso_payload.scope_type,
                    scope_id=sso_payload.scope_id,
                )
            return talk

    user = _get_authenticated_user_from_cookie(request, db)
    if user:
        talk = db.scalar(
            select(models.Talk)
            .options(selectinload(models.Talk.event))
            .where(models.Talk.id == talk_id)
        )
        if not talk:
            raise HTTPException(
                status_code=HTTPStatus.NOT_FOUND,
                detail=resolved_not_found,
            )
        authorized = (
            user.role == AuthRole.ADMIN
            or talk.has_speaker_email(user.email)
            or bool(talk.event and talk.event.created_by_user_id == user.id)
        )
        if not authorized:
            api_key = request.headers.get('X-API-Key') or request.cookies.get(
                'veditor_api_key'
            )
            if api_key:
                hashed_key = hash_api_key(api_key)
                client = db.scalar(
                    select(models.Client).where(models.Client.hashed_key == hashed_key)
                )
                if client and talk.event_id in client.event_ids:
                    authorized = True
        if not authorized:
            raise HTTPException(
                status_code=HTTPStatus.NOT_FOUND,
                detail=resolved_not_found,
            )
        if user.role == AuthRole.USER and talk.has_speaker_email(user.email):
            user.role = AuthRole.SPEAKER
            db.commit()
        if hasattr(request, 'state'):
            request.state.user = user
        return talk

    api_key = request.headers.get('X-API-Key') or request.cookies.get('veditor_api_key')
    if not api_key:
        raise HTTPException(
            status_code=HTTPStatus.UNAUTHORIZED,
            detail=_(
                'Missing API Key. Please provide X-API-Key header or veditor_api_key cookie.'
            ),
        )
    hashed_key = hash_api_key(api_key)
    client = db.scalar(
        select(models.Client).where(models.Client.hashed_key == hashed_key)
    )
    if not client:
        raise HTTPException(
            status_code=HTTPStatus.UNAUTHORIZED,
            detail=_('Invalid API Key'),
        )
    talk = db.scalar(
        select(models.Talk)
        .options(selectinload(models.Talk.event))
        .where(models.Talk.id == talk_id)
    )
    if not talk or talk.event_id not in client.event_ids:
        raise HTTPException(
            status_code=HTTPStatus.NOT_FOUND,
            detail=resolved_not_found,
        )
    return talk


ALL_STATUSES = [
    TalkStatus.WAITING_FILES,
    TalkStatus.DETECTING,
    TalkStatus.PENDING_APPROVAL,
    TalkStatus.PENDING_BOUNDS,
    TalkStatus.CUTTING,
    TalkStatus.GENERATING_PREVIEWS,
    TalkStatus.PREVIEW,
    TalkStatus.PENDING_INTRO_OUTRO,
    TalkStatus.ASSEMBLING,
    TalkStatus.TRANSCODING,
    TalkStatus.UPLOADING,
    TalkStatus.NEEDS_WORK,
    TalkStatus.DONE,
    TalkStatus.REJECTED,
    TalkStatus.BROKEN,
]

TALK_SORT_COLUMNS = {
    'start': models.Talk.start,
    'title': models.Talk.title,
    'room': models.Talk.room,
    'status': models.Talk.status,
}

STAGE_MILESTONE_MAP: dict[str, int] = {
    TalkStatus.WAITING_FILES: 0,
    TalkStatus.DETECTING: 0,
    TalkStatus.PENDING_APPROVAL: 0,
    TalkStatus.PENDING_INTRO_OUTRO: 0,
    TalkStatus.REJECTED: 0,
    TalkStatus.PENDING_BOUNDS: 1,
    TalkStatus.NEEDS_WORK: 1,
    TalkStatus.CUTTING: 2,
    TalkStatus.GENERATING_PREVIEWS: 2,
    TalkStatus.PREVIEW: 2,
    TalkStatus.ASSEMBLING: 3,
    TalkStatus.TRANSCODING: 3,
    TalkStatus.UPLOADING: 3,
    TalkStatus.DONE: 4,  # All milestones complete
    TalkStatus.BROKEN: 3,
}


def get_evaluated_milestones(status: str) -> list[dict]:
    milestones_def = (
        (
            1,
            _('Ingest & Detect'),
            _('Recording ingestion & talk bounds detection'),
        ),
        (
            2,
            _('Timestamp Review'),
            _('Human verification of speaker In/Out points'),
        ),
        (
            3,
            _('Processing & Preview'),
            _('Cut, loudness, title slates & low-res preview'),
        ),
        (
            4,
            _('Transcode & Publish'),
            _('Final quality master encode & upload'),
        ),
    )
    current_idx = STAGE_MILESTONE_MAP.get(status, 0)
    result = []
    for idx, (num, title, desc) in enumerate(milestones_def):
        if status == TalkStatus.DONE or current_idx > idx:
            state = 'completed'
        elif current_idx == idx:
            state = (
                'failed'
                if status in (TalkStatus.REJECTED, TalkStatus.BROKEN)
                else 'active'
            )
        else:
            state = 'pending'
        result.append({'num': num, 'title': title, 'desc': desc, 'state': state})
    return result


def _get_sso_cookie_max_age(sso_payload: SSOTokenPayload) -> int:
    """Calculate the remaining validity period in seconds for the session cookie based on token expiration."""
    exp_timestamp = sso_payload.exp
    return max(int(exp_timestamp - datetime.now(UTC).timestamp()), 0)


def _sso_cookie_redirect(
    request: Request,
    dest_url: str,
    raw_sso: str,
    sso_payload: SSOTokenPayload,
) -> RedirectResponse:
    """Set the SSO session cookie and redirect to strip the token from the URL."""
    is_secure = (request.url.scheme == 'https') or (
        settings.environment.lower() in ('production', 'prod')
    )
    resp = RedirectResponse(url=dest_url, status_code=HTTPStatus.SEE_OTHER)
    resp.set_cookie(
        key='veditor_session',
        value=raw_sso,
        max_age=_get_sso_cookie_max_age(sso_payload),
        httponly=True,
        samesite='lax',
        secure=is_secure,
        path='/',
    )
    return resp


@router.get('', response_class=HTMLResponse)
def dashboard(
    request: Request,
    db: Annotated[Session, Depends(get_db)],
    client: Annotated[models.Client | None, Depends(get_optional_ui_client)] = None,
    event_id: str | None = None,
    status_filter: str | None = None,
    q: str | None = None,
    room_filter: str | None = None,
    sort_by: str | None = None,
    sort_dir: str | None = None,
    sso_token: str | None = None,
) -> Response:
    # 1. Check if landing with ?sso_token=...
    if sso_token is not None or 'sso_token' in request.query_params:
        raw_sso = (
            sso_token
            if sso_token is not None
            else request.query_params.get('sso_token')
        )
        if not raw_sso:
            raise HTTPException(
                status_code=HTTPStatus.UNAUTHORIZED,
                detail='Invalid or expired SSO token',
            )
        sso_payload = decode_sso_token(raw_sso)
        if not sso_payload:
            raise HTTPException(
                status_code=HTTPStatus.UNAUTHORIZED,
                detail='Invalid or expired SSO token',
            )
        if sso_payload.scope_type == SSOScopeType.TALK:
            dest_url = f'/studio/talks/{sso_payload.scope_id}'
        else:
            dest_url = f'/studio?event_id={sso_payload.scope_id}'
        return _sso_cookie_redirect(request, dest_url, raw_sso, sso_payload)

    return _render_talks_page(
        request,
        db,
        client,
        event_id=event_id,
        status_filter=status_filter,
        q=q,
        room_filter=room_filter,
        sort_by=sort_by,
        sort_dir=sort_dir,
    )


@router.get('/rooms/{room_name:path}', response_class=HTMLResponse)
def room_talks(
    request: Request,
    room_name: str,
    db: Annotated[Session, Depends(get_db)],
    client: Annotated[models.Client | None, Depends(get_optional_ui_client)] = None,
    event_id: str | None = None,
    status_filter: str | None = None,
    q: str | None = None,
    room_filter: str | None = None,
    sort_by: str | None = None,
    sort_dir: str | None = None,
) -> Response:
    return _render_talks_page(
        request,
        db,
        client,
        event_id=event_id,
        status_filter=status_filter,
        q=q,
        room_filter=room_filter,
        sort_by=sort_by,
        sort_dir=sort_dir,
        room=room_name,
    )


def _resolve_event_id(
    event_id: str | int | None,
    scoped_events: list[models.Event],
) -> int | None:
    """Resolve an event_id given as a numeric id or as an external_id/slug.

    external_id is only unique per source, so a slug is resolved against the
    caller's own events. Anything else resolves to -1, which matches no talk.
    """
    if event_id is None:
        return None
    if isinstance(event_id, int):
        return event_id
    slug = str(event_id)
    if slug.isdigit():
        return int(slug)
    return next((e.id for e in scoped_events if e.external_id == slug), -1)


def _render_talks_page(
    request: Request,
    db: Session,
    client: models.Client | None,
    *,
    event_id: str | int | None,
    status_filter: str | None,
    q: str | None,
    room_filter: str | None,
    sort_by: str | None,
    sort_dir: str | None,
    room: str | None = None,
) -> Response:
    """Render the talks list, scoped to the caller and optionally to an event/room."""
    # Check for authenticated user or active SSO session in cookie
    user = _get_authenticated_user_from_cookie(request, db)
    cookie_token = request.cookies.get('veditor_session')
    sso_user = decode_sso_token(cookie_token) if (not user and cookie_token) else None

    if request.headers.get('X-API-Key') and client is None:
        raise HTTPException(
            status_code=HTTPStatus.UNAUTHORIZED,
            detail='Invalid API Key. Please verify your credentials.',
        )

    if not user and not sso_user and client is None:
        # Send the user back to this exact page (path + filters) after login.
        # Only path delimiters are re-escaped so the whole target is encoded
        # once as the `next` value (spaces become %20, not %2520).
        path, query = _request_path_and_query(request)
        login_next = path.translate(_PATH_DELIMITERS)
        if query:
            login_next += f'?{query}'
        resp = RedirectResponse(
            url=f'/login?next={urllib.parse.quote(login_next, safe="/")}',
            status_code=HTTPStatus.FOUND,
        )
        if request.cookies.get('veditor_api_key'):
            resp.delete_cookie('veditor_api_key')
        return resp

    if sso_user:
        if sso_user.scope_type == SSOScopeType.TALK:
            return RedirectResponse(
                url=f'/studio/talks/{sso_user.scope_id}',
                status_code=HTTPStatus.SEE_OTHER,
            )
        event_id = sso_user.scope_id
        user_events = list(
            db.scalars(select(models.Event).where(models.Event.id == event_id))
        )
    elif user:
        if user.role in (AuthRole.ORGANIZER, AuthRole.ADMIN):
            filters = [models.Event.created_by_user_id == user.id]
            if user.email:
                speaker_events = (
                    select(models.Talk.event_id)
                    .where(
                        models.Talk.speaker_emails.contains([user.email.lower()]),
                        models.Talk.event_id.isnot(None),
                    )
                    .scalar_subquery()
                )
                filters.append(models.Event.id.in_(speaker_events))
            user_events = list(
                db.scalars(
                    select(models.Event)
                    .where(or_(*filters))
                    .order_by(models.Event.name.asc())
                )
            )
        else:
            user_events = []
    else:
        user_events = list(
            db.scalars(
                select(models.Event)
                .where(models.Event.id.in_(client.event_ids if client else []))
                .order_by(models.Event.name.asc())
            )
        )
    if not sso_user:
        event_id = _resolve_event_id(event_id, user_events)

    # One scope drives the talk list, the room list and the stats: the talks the
    # caller may see, narrowed to the selected event. Speakers see their own
    # talks; everyone else sees the events they have access to (none for plain
    # users).
    if (
        user
        and user.email
        and user.role == AuthRole.USER
        and db.scalar(
            select(models.Talk.id).where(
                models.Talk.speaker_emails.contains([user.email.lower()])
            )
        )
    ):
        user.role = AuthRole.SPEAKER
        db.commit()
    if user and user.role == AuthRole.SPEAKER and user.email:
        scope = models.Talk.speaker_emails.contains([user.email.lower()])
    else:
        event_scope_ids = (
            [e.id for e in user_events if e.created_by_user_id == user.id]
            if user and not sso_user
            else [e.id for e in user_events]
        )
        scope = models.Talk.event_id.in_(event_scope_ids)
        if sso_user and sso_user.role == AuthRole.SPEAKER:
            if sso_user.email:
                scope = and_(
                    scope,
                    models.Talk.speaker_emails.contains(
                        [sso_user.email.strip().lower()]
                    ),
                )
            else:
                # Event-scoped speaker tokens always carry an email (enforced
                # at decode time); a missing one grants no visible talks.
                scope = and_(scope, false())
        elif user and user.email:
            scope = or_(
                scope,
                models.Talk.speaker_emails.contains([user.email.lower()]),
            )
    if event_id is not None:
        scope = and_(scope, models.Talk.event_id == event_id)

    stmt = (
        select(models.Talk)
        .options(selectinload(models.Talk.jobs), selectinload(models.Talk.event))
        .where(scope)
    )
    if room is not None:
        stmt = stmt.where(models.Talk.room == room)
    elif room_filter:
        stmt = stmt.where(models.Talk.room == room_filter)
    if status_filter:
        stmt = stmt.where(models.Talk.status == status_filter)
    if q:
        q = q.replace('\x00', '')
        escaped_q = q.replace('\\', '\\\\').replace('%', '\\%').replace('_', '\\_')
        if q.isascii():
            stmt = stmt.where(models.Talk.title.ilike(f'%{escaped_q}%', escape='\\'))

    normalized_sort_by = sort_by if sort_by in TALK_SORT_COLUMNS else 'start'
    normalized_sort_dir = sort_dir if sort_dir in ('asc', 'desc') else 'desc'
    sort_column = TALK_SORT_COLUMNS[normalized_sort_by]
    order_expression = (
        sort_column.asc() if normalized_sort_dir == 'asc' else sort_column.desc()
    )
    talks = list(db.scalars(stmt.order_by(order_expression, models.Talk.id.desc())))
    if q and not q.isascii():
        q_lower = q.lower()
        talks = [talk for talk in talks if q_lower in talk.title.lower()]

    all_rooms = list(
        db.scalars(
            select(models.Talk.room)
            .where(scope, models.Talk.room.isnot(None), models.Talk.room != '')
            .distinct()
            .order_by(models.Talk.room)
        )
    )

    stats_scope = scope if room is None else and_(scope, models.Talk.room == room)
    status_counts: dict[str, int] = dict(
        db.execute(
            select(models.Talk.status, func.count(models.Talk.id))
            .where(stats_scope)
            .group_by(models.Talk.status)
        ).all()
    )
    current_event = next((e for e in user_events if e.id == event_id), None)

    stats = {
        'total': sum(status_counts.values()),
        'pending': status_counts.get(TalkStatus.PENDING_APPROVAL, 0),
        'processing': sum(
            status_counts.get(s, 0)
            for s in (
                TalkStatus.CUTTING,
                TalkStatus.GENERATING_PREVIEWS,
                TalkStatus.TRANSCODING,
                TalkStatus.UPLOADING,
            )
        ),
        'preview': status_counts.get(TalkStatus.PREVIEW, 0),
        'done': status_counts.get(TalkStatus.DONE, 0),
        'broken': status_counts.get(TalkStatus.BROKEN, 0)
        + status_counts.get(TalkStatus.REJECTED, 0),
    }

    flash_error = request.cookies.get('flash_error')

    response = templates.TemplateResponse(
        request,
        'dashboard.html.jinja',
        {
            'talks': talks,
            'stats': stats,
            'all_statuses': ALL_STATUSES,
            'all_rooms': all_rooms,
            'q': q or '',
            'status_filter': status_filter or '',
            'room_filter': room_filter or '',
            'sort_by': normalized_sort_by,
            'sort_dir': normalized_sort_dir,
            'event_id': event_id,
            'user_events': user_events,
            'error': flash_error,
            'current_event': current_event,
            'room': room,
            'filter_action': urllib.parse.quote(
                _request_path_and_query(request)[0], safe='/'
            ),
        },
        headers={'Cache-Control': 'no-store'},
    )
    if request.cookies.get('flash_error'):
        response.delete_cookie('flash_error', path='/')
    return response


ALLOWED_MEDIA_CATEGORIES = frozenset(
    {
        'preview',
        'raw',
        'intro',
        'outro',
        'cut',
        'final',
    }
)


def _download_filename(talk: models.Talk, filename: str) -> str:
    safe_title = ''.join(
        c if c.isalnum() or c in ('-', '_') else '_' for c in (talk.title or '')
    ).strip('_')
    return f'{safe_title}_{filename}' if safe_title else f'talk_{talk.id}_{filename}'


@router.get('/media/{talk_id}/{filename}')
def get_talk_media_default(
    request: Request,
    talk_id: int,
    filename: str,
    db: Annotated[Session, Depends(get_db)],
    storage: Annotated[StorageBackend, Depends(get_storage_backend)],
) -> FileResponse:
    talk = _authorize_studio_talk(
        talk_id, request, db, not_found_detail=_('Media not found')
    )

    safe_filename = Path(filename).name
    candidate_keys = [
        f'{talk_id}/preview/{safe_filename}',
        f'{talk_id}/raw/{safe_filename}',
        f'{talk_id}/intro/{safe_filename}',
        f'{talk_id}/outro/{safe_filename}',
        f'{talk_id}/cut/{safe_filename}',
        f'{talk_id}/final/{safe_filename}',
    ]
    download_filename = (
        _download_filename(talk, safe_filename)
        if request.query_params.get('download') in ('1', 'true', 'yes')
        else None
    )

    for key in candidate_keys:
        if storage.exists(key):
            path = storage.get(key)
            return FileResponse(
                path,
                media_type='video/mp4',
                filename=download_filename,
                headers={'Cache-Control': 'no-store'},
            )
    raise HTTPException(status_code=404, detail=_('Media not found'))


@router.get('/media/{talk_id}/{category}/{filename}')
def get_talk_media_categorized(
    request: Request,
    talk_id: int,
    category: str,
    filename: str,
    db: Annotated[Session, Depends(get_db)],
    storage: Annotated[StorageBackend, Depends(get_storage_backend)],
) -> FileResponse:
    safe_category = Path(category).name
    if safe_category not in ALLOWED_MEDIA_CATEGORIES:
        raise HTTPException(status_code=404, detail=_('Media not found'))

    talk = None
    # Final published media on completed talks is public for agendas and webhook consumers.
    if safe_category == 'final':
        talk = db.scalar(
            select(models.Talk).where(
                models.Talk.id == talk_id, models.Talk.status == TalkStatus.DONE
            )
        )
        if not talk:
            raw_sso = request.query_params.get('sso_token') or request.cookies.get(
                'veditor_session'
            )
            user = _get_authenticated_user_from_cookie(request, db)
            client = get_optional_ui_client(request, db)
            if not raw_sso and not user and not client:
                raise HTTPException(status_code=404, detail=_('Media not found'))

    # All other categories and non-done states require studio authentication.
    if not talk:
        talk = _authorize_studio_talk(
            talk_id, request, db, not_found_detail=_('Media not found')
        )

    safe_filename = Path(filename).name
    key = f'{talk_id}/{safe_category}/{safe_filename}'
    if not storage.exists(key):
        raise HTTPException(
            status_code=404,
            detail=_('Media %(key)s not found') % {'key': key},
        )
    path = storage.get(key)

    download_filename = (
        _download_filename(talk, safe_filename)
        if request.query_params.get('download') in ('1', 'true', 'yes')
        else None
    )

    is_public_final = safe_category == 'final' and talk.status == TalkStatus.DONE
    cache_control = 'no-cache' if is_public_final else 'no-store'

    return FileResponse(
        path,
        media_type='video/mp4',
        filename=download_filename,
        headers={'Cache-Control': cache_control},
    )


@router.get('/talks/{talk_id}/waveform')
def get_talk_waveform(
    request: Request,
    talk_id: int,
    db: Annotated[Session, Depends(get_db)],
    storage: Annotated[StorageBackend, Depends(get_storage_backend)],
    category: str | None = None,
    filename: str | None = None,
) -> Response:
    _authorize_studio_talk(talk_id, request, db, not_found_detail=_('Talk not found'))

    media_key = None
    if category and filename:
        safe_category = Path(category).name
        if safe_category not in ALLOWED_MEDIA_CATEGORIES:
            raise HTTPException(status_code=404, detail=_('Media not found'))
        cand = f'{talk_id}/{safe_category}/{Path(filename).name}'
        if storage.exists(cand):
            media_key = cand
    else:
        candidates = [f'{talk_id}/{c}/{c}.mp4' for c in ('preview', 'cut', 'raw')]
        media_key = next((c for c in candidates if storage.exists(c)), None)
        if not media_key:
            raw_keys = storage.list_keys(f'{talk_id}/raw')
            media_key = raw_keys[0] if raw_keys else None

    if media_key:
        waveform_key = f'{media_key}.waveform.json'
        if storage.exists(waveform_key):
            try:
                cached_path = storage.get(waveform_key)
                # storage-boundary-exempt: read cached waveform json
                raw_bytes = cached_path.read_bytes()
                return Response(
                    content=raw_bytes,
                    media_type='application/json',
                    headers={'Cache-Control': 'private, max-age=3600'},
                )
            except OSError:
                logger.warning('Failed reading cached waveform for %s', waveform_key)
        try:
            light_queue.enqueue(job_waveform, talk_id, media_key)
        except (OSError, RedisError, RuntimeError) as exc:
            logger.warning(
                'Failed to enqueue waveform generation for %s: %s', media_key, exc
            )

    return Response(
        content=b'{"peaks":[]}',
        media_type='application/json',
        headers={'Cache-Control': 'no-store'},
    )


@router.get('/talks/{talk_id}', response_class=HTMLResponse)
def studio(
    request: Request,
    talk_id: int,
    db: Annotated[Session, Depends(get_db)],
    storage: Annotated[StorageBackend, Depends(get_storage_backend)],
    client: Annotated[models.Client | None, Depends(get_optional_ui_client)] = None,
    sso_token: str | None = None,
) -> Response:
    if sso_token is not None or 'sso_token' in request.query_params:
        raw_sso = (
            sso_token
            if sso_token is not None
            else request.query_params.get('sso_token')
        )
        if not raw_sso:
            raise HTTPException(
                status_code=HTTPStatus.UNAUTHORIZED,
                detail=_('Invalid or expired SSO token'),
            )
        sso_payload = decode_sso_token(raw_sso)
        if not sso_payload:
            raise HTTPException(
                status_code=HTTPStatus.UNAUTHORIZED,
                detail=_('Invalid or expired SSO token'),
            )
        if (
            sso_payload.scope_type == SSOScopeType.TALK
            and sso_payload.scope_id != talk_id
        ):
            raise HTTPException(
                status_code=HTTPStatus.FORBIDDEN,
                detail=_('SSO token is not authorized for this talk'),
            )
        if sso_payload.scope_type == SSOScopeType.EVENT or (
            sso_payload.role == AuthRole.SPEAKER and sso_payload.email is not None
        ):
            talk_obj = db.scalar(select(models.Talk).where(models.Talk.id == talk_id))
            if not talk_obj:
                raise HTTPException(
                    status_code=HTTPStatus.NOT_FOUND, detail=_('Talk not found')
                )
            if not is_sso_talk_authorized(
                sso_payload.scope_type,
                sso_payload.scope_id,
                sso_payload.role,
                sso_payload.email,
                talk_obj,
            ):
                detail = (
                    _('SSO token is not authorized for this event')
                    if sso_payload.scope_type == SSOScopeType.EVENT
                    and talk_obj.event_id != sso_payload.scope_id
                    else _('SSO token is not authorized for this talk')
                )
                raise HTTPException(status_code=HTTPStatus.FORBIDDEN, detail=detail)

        return _sso_cookie_redirect(
            request, f'/studio/talks/{talk_id}', raw_sso, sso_payload
        )

    user = _get_authenticated_user_from_cookie(request, db)
    cookie_token = request.cookies.get('veditor_session')
    sso_user = decode_sso_token(cookie_token) if cookie_token else None

    if 'api_key' in request.query_params:
        raise HTTPException(
            status_code=HTTPStatus.UNAUTHORIZED,
            detail=_(
                "Query parameter 'api_key' is not supported. Please provide X-API-Key header or veditor_api_key cookie."
            ),
        )

    if request.headers.get('X-API-Key') and client is None:
        raise HTTPException(
            status_code=HTTPStatus.UNAUTHORIZED,
            detail=_('Invalid API Key. Please verify your credentials.'),
        )

    if not user and not sso_user and client is None:
        resp = RedirectResponse(
            url=f'/login?next=/studio/talks/{talk_id}',
            status_code=HTTPStatus.FOUND,
        )
        if request.cookies.get('veditor_api_key'):
            resp.delete_cookie('veditor_api_key')
        return resp

    talk = _authorize_studio_talk(
        talk_id, request, db, not_found_detail=_('Talk not found')
    )

    duration_seconds = None
    if talk.start and talk.end:
        duration_seconds = int((talk.end - talk.start).total_seconds())

    # Build categorized media assets that can be watched in the studio
    asset_defs = [
        ('final', 'final.mp4', _('Master Video (Final)')),
        ('preview', 'preview.mp4', _('Preview Video')),
        ('raw', 'raw.mp4', _('Raw Recording')),
    ]
    media_assets = []
    seen_urls = set()

    for cat, fname, label in asset_defs:
        key = f'{talk.id}/{cat}/{fname}'
        if storage.exists(key):
            url = f'/studio/media/{talk.id}/{cat}/{fname}'
            if url not in seen_urls:
                seen_urls.add(url)
                media_assets.append(
                    {
                        'label': label,
                        'category': cat,
                        'url': url,
                    }
                )

    raw_keys = storage.list_keys(f'{talk.id}/raw')
    for rk in sorted(raw_keys)[:1]:
        fname = Path(rk).name
        url = f'/studio/media/{talk.id}/raw/{urllib.parse.quote(fname)}'
        if url not in seen_urls:
            seen_urls.add(url)
            media_assets.append(
                {
                    'label': _('Raw Recording'),
                    'category': 'raw',
                    'url': url,
                }
            )

    final_asset = next((a for a in media_assets if a['category'] == 'final'), None)
    if not final_asset and (final_keys := storage.list_keys(f'{talk.id}/final')):
        url = f'/studio/media/{talk.id}/final/{urllib.parse.quote(Path(final_keys[0]).name)}'
        final_asset = {
            'label': _('Master Video (Final)'),
            'category': 'final',
            'url': url,
        }
        media_assets.append(final_asset)

    if talk.status in (TalkStatus.PENDING_BOUNDS, TalkStatus.NEEDS_WORK):
        media_assets.sort(key=lambda a: 0 if a['category'] == 'raw' else 1)
    elif talk.status == TalkStatus.PREVIEW:
        media_assets.sort(key=lambda a: 0 if a['category'] == 'preview' else 1)
    else:
        media_assets.sort(key=lambda a: 0 if a['category'] == 'final' else 1)

    preview_urls = [a['url'] for a in media_assets]

    viewer = sso_user or user
    is_speaker = bool(
        viewer
        and (viewer.role == AuthRole.SPEAKER or talk.has_speaker_email(viewer.email))
    )
    viewer_email = viewer.email if viewer and viewer.email else None

    if hasattr(request, 'state'):
        request.state.is_speaker = is_speaker

    if is_speaker:
        is_other_organizer_talk = False
        is_from_admin = False
    else:
        is_other_organizer_talk = bool(
            user
            and user.role == AuthRole.ADMIN
            and (not talk.event or talk.event.created_by_user_id != user.id)
        )
        is_from_admin = bool(
            user
            and user.role == AuthRole.ADMIN
            and (request.query_params.get('from') == 'admin' or is_other_organizer_talk)
        )

    back_url = (
        (f'/admin/events/{talk.event_id}' if talk.event_id else '/admin/events')
        if is_from_admin
        else '/studio'
    )

    return templates.TemplateResponse(
        request,
        'studio.html.jinja',
        {
            'talk': talk,
            'milestones': get_evaluated_milestones(talk.status),
            'duration_seconds': duration_seconds,
            'media_assets': media_assets,
            'final_asset': final_asset,
            'preview_urls': preview_urls,
            'all_statuses': ALL_STATUSES,
            'is_speaker': is_speaker,
            'viewer_email': viewer_email,
            'is_other_organizer_talk': is_other_organizer_talk,
            'is_from_admin': is_from_admin,
            'back_url': back_url,
        },
        headers={'Cache-Control': 'no-store'},
    )


@router.get('/events', response_class=HTMLResponse)
def list_studio_events(
    request: Request,
    db: Annotated[Session, Depends(get_db)],
) -> Response:
    cookie_token = request.cookies.get('veditor_session')
    if cookie_token and decode_sso_token(cookie_token) is not None:
        raise HTTPException(
            status_code=HTTPStatus.FORBIDDEN,
            detail='SSO sessions are not authorized to access event management',
        )

    user = _get_authenticated_user_from_cookie(request, db)
    if not user:
        return RedirectResponse(
            url='/login?next=/studio/events',
            status_code=HTTPStatus.FOUND,
        )

    if user.role not in (AuthRole.ORGANIZER, AuthRole.ADMIN):
        is_secure = (request.url.scheme == 'https') or (
            settings.environment.lower() in ('production', 'prod')
        )
        resp = RedirectResponse(
            url='/studio',
            status_code=HTTPStatus.FOUND,
        )
        resp.set_cookie(
            key='flash_error',
            value=_('You do not have the permission to access that page'),
            max_age=10,
            path='/',
            httponly=True,
            samesite='lax',
            secure=is_secure,
        )
        return resp

    return _render_studio_events_page(request, user, db)


def _parse_speaker_review_window_hours(raw_hours: str | None) -> int | None:
    """
    Parses and validates the speaker review window in hours from form data.
    Returns None if empty or "default", or a positive integer.
    Raises ValueError if non-positive or not a valid integer.
    """
    if raw_hours is None:
        return None
    cleaned = str(raw_hours).strip()
    if not cleaned or cleaned.lower() in ('default', 'none'):
        return None
    try:
        hours = int(cleaned)
    except (ValueError, TypeError) as exc:
        raise ValueError(_('Speaker review window must be a positive integer')) from exc

    if hours <= 0:
        raise ValueError(_('Speaker review window must be a positive integer'))
    return hours


def _parse_date(raw_date: str | None) -> date | None:
    """Parse date from YYYY-MM-DD string, returning None if empty."""
    if raw_date is None:
        return None
    cleaned = str(raw_date).strip()
    if not cleaned:
        return None
    try:
        return date.fromisoformat(cleaned)
    except (ValueError, TypeError) as exc:
        raise ValueError(
            _("Invalid date format: '%(value)s', expected YYYY-MM-DD")
            % {'value': raw_date}
        ) from exc


def _parse_timezone(raw_timezone: str | None) -> str | None:
    """Parse timezone string, returning None if empty, raising ValueError if invalid."""
    if raw_timezone is None:
        return None
    cleaned = str(raw_timezone).strip()
    if not cleaned:
        return None
    try:
        ZoneInfo(cleaned)
    except (ZoneInfoNotFoundError, ValueError, KeyError) as exc:
        raise ValueError(
            _("Invalid timezone: '%(value)s'") % {'value': raw_timezone}
        ) from exc
    return cleaned


def _get_available_timezones() -> list[str]:
    """Return sorted list of available IANA timezones."""
    try:
        tzs = sorted(available_timezones())
        if tzs:
            return tzs
    except OSError as exc:
        logger.warning('Failed to load system timezones: %s', exc)
    return ['UTC']


def _render_studio_events_page(
    request: Request,
    user: models.User,
    db: Session,
    error: str | None = None,
    status_code: int = HTTPStatus.OK,
) -> HTMLResponse:
    events = list(
        db.scalars(
            select(models.Event)
            .options(selectinload(models.Event.created_by_user))
            .where(models.Event.created_by_user_id == user.id)
            .order_by(models.Event.id.asc())
        )
    )
    global_hours = get_setting(
        'speaker_magic_link_expire_hours',
        default=settings.speaker_magic_link_expire_hours,
        db=db,
    )
    return templates.TemplateResponse(
        request,
        'events.html.jinja',
        {
            'events': events,
            'error': error,
            'global_speaker_magic_link_expire_hours': int(global_hours),
            'available_timezones': _get_available_timezones(),
        },
        status_code=status_code,
        headers={'Cache-Control': 'no-store'},
    )


@router.post('/events', response_class=HTMLResponse)
def create_studio_event(
    request: Request,
    db: Annotated[Session, Depends(get_db)],
    name: Annotated[str, Form()] = '',
    speaker_magic_link_expire_hours: Annotated[str, Form()] = '',
    start_date: Annotated[str, Form()] = '',
    end_date: Annotated[str, Form()] = '',
    timezone: Annotated[str, Form()] = '',
) -> Response:
    cookie_token = request.cookies.get('veditor_session')
    if cookie_token and decode_sso_token(cookie_token) is not None:
        raise HTTPException(
            status_code=HTTPStatus.FORBIDDEN,
            detail='SSO sessions are not authorized to access event management',
        )

    user = _get_authenticated_user_from_cookie(request, db)
    if not user:
        return RedirectResponse(url='/login', status_code=HTTPStatus.FOUND)

    if user.role not in (AuthRole.ORGANIZER, AuthRole.ADMIN):
        raise HTTPException(
            status_code=HTTPStatus.FORBIDDEN,
            detail="Operation requires minimum role 'organizer'",
        )

    clean_name = name.strip()
    if not clean_name:
        return _render_studio_events_page(
            request,
            user,
            db,
            error=_('Event name is required.'),
            status_code=HTTPStatus.BAD_REQUEST,
        )

    try:
        parsed_hours = _parse_speaker_review_window_hours(
            speaker_magic_link_expire_hours
        )
        parsed_start_date = _parse_date(start_date)
        parsed_end_date = _parse_date(end_date)
        if (
            parsed_start_date
            and parsed_end_date
            and parsed_end_date < parsed_start_date
        ):
            raise ValueError(_('End date must be greater than or equal to start date.'))
        parsed_timezone = _parse_timezone(timezone)
    except ValueError as exc:
        return _render_studio_events_page(
            request,
            user,
            db,
            error=str(exc),
            status_code=HTTPStatus.BAD_REQUEST,
        )

    event = models.Event(
        name=clean_name,
        speaker_magic_link_expire_hours=parsed_hours,
        start_date=parsed_start_date,
        end_date=parsed_end_date,
        timezone=parsed_timezone,
        created_by_user_id=user.id,
    )
    db.add(event)
    db.commit()
    db.refresh(event)

    return RedirectResponse(
        url='/studio/events',
        status_code=HTTPStatus.SEE_OTHER,
    )


@router.post('/events/{event_id}/edit', response_class=HTMLResponse)
def edit_studio_event(
    request: Request,
    event_id: int,
    db: Annotated[Session, Depends(get_db)],
    name: Annotated[str, Form()] = '',
    speaker_magic_link_expire_hours: Annotated[str, Form()] = '',
    start_date: Annotated[str, Form()] = '',
    end_date: Annotated[str, Form()] = '',
    timezone: Annotated[str, Form()] = '',
) -> RedirectResponse:
    cookie_token = request.cookies.get('veditor_session')
    if cookie_token and decode_sso_token(cookie_token) is not None:
        raise HTTPException(
            status_code=HTTPStatus.FORBIDDEN,
            detail='SSO sessions are not authorized to access event management',
        )

    user = _get_authenticated_user_from_cookie(request, db)
    if not user:
        return RedirectResponse(url='/login', status_code=HTTPStatus.FOUND)

    if user.role not in (AuthRole.ORGANIZER, AuthRole.ADMIN):
        raise HTTPException(
            status_code=HTTPStatus.FORBIDDEN,
            detail="Operation requires minimum role 'organizer'",
        )

    event = db.scalar(select(models.Event).where(models.Event.id == event_id))
    if not event:
        raise HTTPException(status_code=HTTPStatus.NOT_FOUND, detail='Event not found')

    if user.role != AuthRole.ADMIN and event.created_by_user_id != user.id:
        raise HTTPException(
            status_code=HTTPStatus.FORBIDDEN,
            detail='User is not authorized to edit this event',
        )

    clean_name = name.strip()
    if not clean_name:
        raise HTTPException(
            status_code=HTTPStatus.BAD_REQUEST,
            detail='Event name cannot be empty',
        )

    event.name = clean_name
    try:
        if speaker_magic_link_expire_hours is not None:
            event.speaker_magic_link_expire_hours = _parse_speaker_review_window_hours(
                speaker_magic_link_expire_hours
            )
        parsed_start = _parse_date(start_date)
        parsed_end = _parse_date(end_date)
        if parsed_start and parsed_end and parsed_end < parsed_start:
            raise ValueError(_('End date must be greater than or equal to start date.'))
        event.start_date = parsed_start
        event.end_date = parsed_end
        event.timezone = _parse_timezone(timezone)
    except ValueError as exc:
        raise HTTPException(
            status_code=HTTPStatus.BAD_REQUEST,
            detail=str(exc),
        ) from exc

    db.commit()
    return RedirectResponse(url='/studio/events', status_code=HTTPStatus.SEE_OTHER)


@router.post('/events/{event_id}/delete', response_class=HTMLResponse)
def delete_studio_event(
    request: Request,
    event_id: int,
    db: Annotated[Session, Depends(get_db)],
    storage: Annotated[StorageBackend, Depends(get_storage_backend)],
) -> RedirectResponse:
    cookie_token = request.cookies.get('veditor_session')
    if cookie_token and decode_sso_token(cookie_token) is not None:
        raise HTTPException(
            status_code=HTTPStatus.FORBIDDEN,
            detail='SSO sessions are not authorized to access event management',
        )

    user = _get_authenticated_user_from_cookie(request, db)
    if not user:
        return RedirectResponse(url='/login', status_code=HTTPStatus.FOUND)

    if user.role not in (AuthRole.ORGANIZER, AuthRole.ADMIN):
        raise HTTPException(
            status_code=HTTPStatus.FORBIDDEN,
            detail="Operation requires minimum role 'organizer'",
        )

    event = db.scalar(
        select(models.Event).where(models.Event.id == event_id).with_for_update()
    )
    if not event:
        raise HTTPException(status_code=HTTPStatus.NOT_FOUND, detail='Event not found')

    if user.role != AuthRole.ADMIN and event.created_by_user_id != user.id:
        raise HTTPException(
            status_code=HTTPStatus.FORBIDDEN,
            detail='User is not authorized to delete this event',
        )

    delete_event_records_and_media(event, db, storage)
    return RedirectResponse(url='/studio/events', status_code=HTTPStatus.SEE_OTHER)


def _resolve_studio_sso(request: Request) -> SSOTokenPayload | None:
    raw_sso = request.query_params.get('sso_token') or request.cookies.get(
        'veditor_session'
    )
    return decode_sso_token(raw_sso) if raw_sso else None


def _authorize_studio_recording(
    recording_id: int,
    request: Request,
    db: Session,
    *,
    require_human: bool = False,
    resolved_auth: tuple[models.User | None, SSOTokenPayload | None] | None = None,
) -> tuple[models.RoomRecording, models.User | None]:
    """Authorize access to a RoomRecording row."""
    if resolved_auth is not None:
        user, sso_payload = resolved_auth
    else:
        user = _get_authenticated_user_from_cookie(request, db)
        sso_payload = _resolve_studio_sso(request)

    recording = db.scalar(
        select(models.RoomRecording)
        .options(selectinload(models.RoomRecording.event))
        .where(models.RoomRecording.id == recording_id)
    )
    if not recording:
        raise HTTPException(
            status_code=HTTPStatus.NOT_FOUND,
            detail=_('Recording not found'),
        )

    if sso_payload and sso_payload.scope_type == SSOScopeType.EVENT:
        if sso_payload.scope_id == recording.event_id and sso_payload.role in (
            AuthRole.ORGANIZER,
            AuthRole.ADMIN,
        ):
            return recording, None
        raise HTTPException(
            status_code=HTTPStatus.FORBIDDEN,
            detail=_('Not authorized to access this recording'),
        )

    if user:
        if user.role == AuthRole.ADMIN:
            return recording, user
        if user.role == AuthRole.ORGANIZER and (
            (recording.event and recording.event.created_by_user_id == user.id)
            or recording.created_by_user_id == user.id
        ):
            return recording, user
        raise HTTPException(
            status_code=HTTPStatus.FORBIDDEN,
            detail=_('Not authorized to access this recording'),
        )

    client = get_optional_ui_client(request, db)
    if client:
        if require_human:
            raise HTTPException(
                status_code=HTTPStatus.FORBIDDEN,
                detail=_('A human organizer or administrator is required'),
            )
        if client.is_platform or recording.event_id in (client.event_ids or []):
            return recording, None
        raise HTTPException(
            status_code=HTTPStatus.FORBIDDEN,
            detail=_('Not authorized to access this recording'),
        )

    raise HTTPException(
        status_code=HTTPStatus.UNAUTHORIZED,
        detail=_('Authentication required'),
    )


class BulkApproveTalksRequest(schemas.IntroOutroRequest):
    talk_ids: list[int]
    handoff: bool = True


RECORDING_ELIGIBLE_STATUSES = (
    TalkStatus.WAITING_FILES,
    TalkStatus.DETECTING,
    TalkStatus.BROKEN,
)


def _get_recording_room_talks(
    db: Session,
    recording: models.RoomRecording,
) -> list[models.Talk]:
    """Return room talks matching this recording's event, room, eligibility, and date."""
    room_talks = list(
        db.scalars(
            select(models.Talk)
            .where(
                models.Talk.event_id == recording.event_id,
                models.Talk.room == recording.room,
                models.Talk.status.in_(RECORDING_ELIGIBLE_STATUSES),
            )
            .order_by(models.Talk.start)
        )
    )
    if recording.target_date:
        event_tz = recording.event.event_tz if recording.event else UTC
        room_talks = [
            talk
            for talk in room_talks
            if _talk_local_date(talk, event_tz) == recording.target_date
        ]
    return room_talks


def get_recording_match_context(
    recording: models.RoomRecording,
    room_talks: list[models.Talk],
) -> tuple[datetime | None, float | None, list[TalkMatch]]:
    rec_start = recording.recording_start
    if not rec_start and room_talks:
        rec_start = min(talk.start for talk in room_talks)

    duration = recording.duration_seconds
    matches = (
        match_talks_to_recording(
            room_talks,
            rec_start,
            duration,
            min_overlap_fraction=0.01,
        )
        if rec_start and duration
        else []
    )
    return rec_start, duration, matches


@router.get('/recordings/{recording_id}', response_class=HTMLResponse)
def get_recording_studio(
    recording_id: int,
    request: Request,
    db: Annotated[Session, Depends(get_db)],
    sso_token: str | None = None,
) -> Response:
    """Centralised recording studio page — review video, select talks, approve + handoff."""
    if sso_token is not None or 'sso_token' in request.query_params:
        raw_sso = (
            sso_token
            if sso_token is not None
            else request.query_params.get('sso_token')
        )
        sso_payload = decode_sso_token(raw_sso) if raw_sso else None
        if not raw_sso or not sso_payload:
            raise HTTPException(
                status_code=HTTPStatus.UNAUTHORIZED,
                detail=_('Invalid or expired SSO token'),
            )
        _authorize_studio_recording(
            recording_id,
            request,
            db,
            resolved_auth=(None, sso_payload),
        )
        return _sso_cookie_redirect(
            request, f'/studio/recordings/{recording_id}', raw_sso, sso_payload
        )

    user = _get_authenticated_user_from_cookie(request, db)
    sso_payload = _resolve_studio_sso(request)
    if not user and not sso_payload and not get_optional_ui_client(request, db):
        return RedirectResponse(
            url=f'/login?next=/studio/recordings/{recording_id}',
            status_code=HTTPStatus.FOUND,
        )

    recording, _rec_user = _authorize_studio_recording(
        recording_id,
        request,
        db,
        resolved_auth=(user, sso_payload),
    )

    room_talks = _get_recording_room_talks(db, recording)

    _rec_start, _dur, matched = get_recording_match_context(recording, room_talks)
    matched_by_id = {m.talk_id: m for m in matched}

    can_mutate = user is not None or sso_payload is not None
    return templates.TemplateResponse(
        request,
        'recording_studio.html.jinja',
        {
            'user': user,
            'recording': recording,
            'room_talks': room_talks,
            'matched_by_id': matched_by_id,
            'can_mutate': can_mutate,
        },
    )


@router.get('/recordings/{recording_id}/status')
def get_recording_status(
    recording_id: int,
    request: Request,
    db: Annotated[Session, Depends(get_db)],
) -> dict[str, str]:
    """Return lightweight status for polling pending URL recordings."""
    recording, _ = _authorize_studio_recording(recording_id, request, db)
    return {'status': recording.status.value}


@router.get('/recordings/{recording_id}/stream')
def stream_recording_video(
    recording_id: int,
    request: Request,
    db: Annotated[Session, Depends(get_db)],
    storage: Annotated[StorageBackend, Depends(get_storage_backend)],
) -> Response:
    """Stream recording video for HTML5 playback."""
    recording, _rec_user = _authorize_studio_recording(recording_id, request, db)

    media_key: str | None = None
    if recording.storage_key and storage.exists(recording.storage_key):
        media_key = recording.storage_key
    else:
        talk = db.scalar(
            select(models.Talk).where(models.Talk.room_recording_id == recording.id)
        )
        if talk and storage.exists(f'{talk.id}/raw/raw.mp4'):
            media_key = f'{talk.id}/raw/raw.mp4'

    if media_key is None:
        raise HTTPException(
            status_code=HTTPStatus.NOT_FOUND,
            detail=_('Recording video not found or not yet available'),
        )

    return FileResponse(
        storage.get(media_key),
        media_type='video/mp4',
        headers={'Cache-Control': 'no-store'},
    )


@router.post('/recordings/{recording_id}/bumpers/upload')
def upload_recording_bumper_file(
    recording_id: int,
    request: Request,
    db: Annotated[Session, Depends(get_db)],
    file: Annotated[UploadFile, File()],
    kind: Annotated[str, Form()] = 'intro',
) -> dict[str, str]:
    """Upload a custom bumper file for this recording session."""
    _authorize_studio_recording(recording_id, request, db, require_human=True)
    if kind not in ('intro', 'outro'):
        raise HTTPException(
            status_code=HTTPStatus.BAD_REQUEST,
            detail=_("Bumper kind must be 'intro' or 'outro'"),
        )

    try:
        staged_path = stage_uploaded_bumper(
            file.file,
            file.filename,
            f'rec_bumper_{recording_id}_{kind}_',
            validate_media=True,
        )
    except BumperUploadTooLargeError as exc:
        raise HTTPException(
            status_code=HTTPStatus.CONTENT_TOO_LARGE,
            detail=str(exc),
        ) from exc
    except IngestPathRejectedError as exc:
        raise HTTPException(
            status_code=HTTPStatus.BAD_REQUEST,
            detail=str(exc),
        ) from exc

    return {'path': f'bumpers/{staged_path.name}'}


@router.post('/recordings/{recording_id}/bulk-approve')
def bulk_approve_recording(
    recording_id: int,
    payload: BulkApproveTalksRequest,
    request: Request,
    db: Annotated[Session, Depends(get_db)],
    storage: Annotated[StorageBackend, Depends(get_storage_backend)],
) -> dict[str, object]:
    """Approve recording, set cut bounds, configure bumpers, and handoff to speakers in one go."""
    recording, user = _authorize_studio_recording(
        recording_id, request, db, require_human=True
    )
    if (
        recording.status != RecordingStatus.READY
        or not recording.storage_key
        or not storage.exists(recording.storage_key)
    ):
        raise HTTPException(
            status_code=HTTPStatus.CONFLICT,
            detail=_('Recording media is not ready yet'),
        )
    if not payload.talk_ids:
        raise HTTPException(
            status_code=HTTPStatus.BAD_REQUEST,
            detail=_('At least one talk must be selected'),
        )

    room_talks = _get_recording_room_talks(db, recording)

    _rec_start, duration, matches = get_recording_match_context(recording, room_talks)
    if duration is None:
        raise HTTPException(
            status_code=HTTPStatus.CONFLICT,
            detail=_('Recording duration is unavailable'),
        )
    matches_by_id = {match.talk_id: match for match in matches}
    room_talks_by_id = {talk.id: talk for talk in room_talks}
    recording_path = storage.get(recording.storage_key)
    is_eventyay_synced = bool(recording.event and recording.event.is_eventyay_synced)

    approved_talks: list[models.Talk] = []
    skipped_ids: list[int] = []
    seen_ids: set[int] = set()
    now = datetime.now(UTC)

    for talk_id in payload.talk_ids:
        if talk_id in seen_ids:
            skipped_ids.append(talk_id)
            continue
        seen_ids.add(talk_id)

        talk = room_talks_by_id.get(talk_id)
        match = matches_by_id.get(talk_id)
        if not talk or not match:
            skipped_ids.append(talk_id)
            continue

        talk.room_recording_id = recording.id
        talk.raw_duration_seconds = duration
        talk.cut_start = match.cut_start_offset
        talk.cut_end = match.cut_end_offset
        talk.cut_segments = [{'start': talk.cut_start, 'end': talk.cut_end}]
        talk.cut_by_email = None
        talk.cut_at = None

        talk.include_intro = payload.include_intro
        talk.include_outro = payload.include_outro
        talk.intro_source = payload.intro_source if payload.include_intro else None
        talk.outro_source = payload.outro_source if payload.include_outro else None
        talk.custom_intro_path = None
        talk.custom_outro_path = None
        for kind, inc, src, custom_path, attr in (
            (
                'intro',
                payload.include_intro,
                payload.intro_source,
                payload.custom_intro_path,
                'custom_intro_path',
            ),
            (
                'outro',
                payload.include_outro,
                payload.outro_source,
                payload.custom_outro_path,
                'custom_outro_path',
            ),
        ):
            if inc and src == 'custom' and custom_path:
                try:
                    setattr(
                        talk,
                        attr,
                        stage_custom_clip(
                            talk.id,
                            custom_path,
                            kind,
                            storage,
                            recording_id=recording.id,
                        ),
                    )
                except IngestPathRejectedError as exc:
                    raise HTTPException(
                        status_code=HTTPStatus.BAD_REQUEST,
                        detail=_('%(kind)s clip rejected: %(error)s')
                        % {'kind': kind.title(), 'error': exc},
                    ) from exc

        storage.link_or_copy(f'{talk.id}/raw/raw.mp4', recording_path)

        if talk.status == TalkStatus.BROKEN:
            talk.status = TalkStatus.DETECTING

        for step in (
            TalkStatus.DETECTING,
            TalkStatus.PENDING_APPROVAL,
            TalkStatus.PENDING_INTRO_OUTRO,
            TalkStatus.PENDING_BOUNDS,
        ):
            if step in TRANSITIONS.get(talk.status, ()):
                advance(talk, step)

        if payload.handoff:
            talk.handed_off_at = now
            if user:
                talk.handed_off_by_user_id = user.id

        approved_talks.append(talk)

    if not approved_talks:
        raise HTTPException(
            status_code=HTTPStatus.CONFLICT,
            detail=_('No valid talks could be approved'),
        )

    recording.status = RecordingStatus.ATTACHED
    approved_ids = [talk.id for talk in approved_talks]
    db.commit()

    for talk in approved_talks:
        if payload.handoff and talk.speaker_emails and not is_eventyay_synced:
            light_queue.enqueue(
                job_send_speaker_handoff_email,
                talk.id,
                retry=Retry(max=3, interval=[60, 180, 300]),
            )
        dispatch_talk_webhook('talk.bounds_pending', talk, db)

    return {
        'status': 'ok',
        'approved_count': len(approved_ids),
        'talk_ids': approved_ids,
        'skipped_talk_ids': skipped_ids,
        'recording_id': recording_id,
    }


@router.post('/recordings/{recording_id}/reject')
def reject_recording(
    recording_id: int,
    request: Request,
    db: Annotated[Session, Depends(get_db)],
) -> dict[str, object]:
    """Mark recording as rejected."""
    recording, _user = _authorize_studio_recording(
        recording_id, request, db, require_human=True
    )
    if recording.status == RecordingStatus.PENDING_ANALYSIS:
        raise HTTPException(
            status_code=HTTPStatus.CONFLICT,
            detail=_('Recording is still being staged'),
        )
    if recording.status == RecordingStatus.ATTACHED:
        raise HTTPException(
            status_code=HTTPStatus.CONFLICT,
            detail=_('Recording is already attached'),
        )
    recording.status = RecordingStatus.REJECTED
    db.commit()
    return {'status': 'ok', 'recording_id': recording_id}


router.add_api_route(
    '/room/attach-recording',
    attach_room_recording,
    methods=['POST'],
    response_model=schemas.RoomRecordingAttachResponse,
    status_code=HTTPStatus.OK,
    include_in_schema=False,
)

router.add_api_route(
    '/room/days',
    get_room_days,
    methods=['GET'],
    include_in_schema=False,
)
