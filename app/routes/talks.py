import json
import logging
import math
import shutil
import traceback
import uuid
from datetime import UTC, date, datetime, timedelta, tzinfo
from decimal import ROUND_CEILING, Decimal
from http import HTTPStatus
from pathlib import Path
from typing import Annotated, Any, TypeIs

import anyio.to_thread
import av
from fastapi import (
    APIRouter,
    Depends,
    File,
    Form,
    HTTPException,
    Request,
    Response,
    UploadFile,
)
from fastapi.responses import JSONResponse
from redis.exceptions import RedisError
from rq.command import send_stop_job_command
from rq.exceptions import InvalidJobOperation, NoSuchJobError
from rq.job import Job
from rq.registry import StartedJobRegistry
from sqlalchemy import delete, func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from .. import models, schemas
from ..auth import (
    CurrentUser,
    check_event_access,
    check_talk_access,
    get_client,
    get_current_user,
    require_role,
)
from ..config import get_setting, settings
from ..consts import (
    AuthRole,
    AuthSource,
    CutConflictCode,
    JobKind,
    JobStatus,
    SSOScopeType,
    TalkStatus,
    normalize_speaker_emails,
)
from ..db import get_db
from ..ingest import (
    IngestPathRejectedError,
    InsufficientStorageError,
    get_bumper_staging_dir,
    get_upload_staging_dir,
    stage_custom_clip,
    stage_recording,
    validate_media_file,
)
from ..models import Talk
from ..pipeline.detect import container_duration_seconds
from ..queue import heavy_queue, light_queue
from ..schemas import (
    JobRead,
    RoomRecordingAttachResponse,
    SSOTokenResponse,
    TalkRead,
    TalkWithJobsRead,
)
from ..security import create_sso_token
from ..states import advance
from ..storage import StorageBackend, cleanup_intermediates, get_storage_backend
from ..tasks import (
    STAGE_CONFIG,
    dispatch_assembly,
    job_cut,
    job_cut_multi,
    job_detect,
    job_ingest,
    job_ingest_room_url,
    job_send_speaker_handoff_email,
)
from ..webhook import dispatch_talk_webhook


logger = logging.getLogger(__name__)

router = APIRouter(
    prefix='/talks',
    tags=['talks'],
)


def _lock_event_for_room_operation(db: Session, event_id: int) -> None:
    """Serialize room lifecycle changes and talk assignments per event."""
    db.scalar(select(models.Event).where(models.Event.id == event_id).with_for_update())


def _ensure_event_room(db: Session, event_id: int, raw_name: str | None) -> str | None:
    """Register a talk room without changing the legacy Talk.room contract."""
    if raw_name is None:
        return None
    name = raw_name.strip()
    if not name:
        return None
    _lock_event_for_room_operation(db, event_id)
    for pending in db.new:
        if (
            isinstance(pending, models.Room)
            and pending.event_id == event_id
            and pending.name.lower() == name.lower()
        ):
            return pending.name
    room = db.scalar(
        select(models.Room)
        .where(
            models.Room.event_id == event_id,
            func.lower(models.Room.name) == func.lower(name),
        )
        .with_for_update()
    )
    if room is not None:
        return room.name if isinstance(room, models.Room) else name
    new_room = models.Room(event_id=event_id, name=name)
    try:
        with db.begin_nested():
            db.add(new_room)
            db.flush()
    except IntegrityError:
        room = db.scalar(
            select(models.Room)
            .where(
                models.Room.event_id == event_id,
                func.lower(models.Room.name) == func.lower(name),
            )
            .with_for_update()
        )
        if room is not None:
            return room.name if isinstance(room, models.Room) else name
        raise
    return new_room.name


@router.post('', response_model=schemas.TalkRead, status_code=HTTPStatus.OK)
def create_or_update_talk(
    payload: schemas.TalkCreate,
    response: Response,
    user: Annotated[CurrentUser, Depends(require_role(AuthRole.ORGANIZER))],
    db: Annotated[Session, Depends(get_db)],
) -> Talk:
    """
    Creates or updates a Talk row scoped to the caller's authorized event.
    Idempotent on the natural key (event_id, title, start).
    Returns 201 Created on insert, 200 OK on update (preserving existing talk status).
    """
    if user.is_sso:
        raise HTTPException(
            status_code=HTTPStatus.FORBIDDEN,
            detail='SSO sessions are not permitted to create talks',
        )
    check_event_access(payload.event_id, user, db)

    talk = db.scalar(
        select(models.Talk).where(
            models.Talk.event_id == payload.event_id,
            models.Talk.title == payload.title,
            models.Talk.start == payload.start,
        )
    )

    room_name = _ensure_event_room(db, payload.event_id, payload.room)
    has_speakers = (
        'speaker_emails' in payload.model_fields_set
        or 'speaker_email' in payload.model_fields_set
    )
    if talk:
        talk.room = room_name
        talk.end = payload.end
        if has_speakers:
            talk.speaker_emails = payload.speaker_emails
        db.commit()
        db.refresh(talk)
        response.status_code = HTTPStatus.OK
        return talk

    talk = models.Talk(
        event_id=payload.event_id,
        title=payload.title,
        room=room_name,
        start=payload.start,
        end=payload.end,
        speaker_emails=payload.speaker_emails,
        status=TalkStatus.WAITING_FILES,
    )
    db.add(talk)
    try:
        db.commit()
        db.refresh(talk)
        response.status_code = HTTPStatus.CREATED
        return talk
    except IntegrityError:
        db.rollback()
        talk = db.scalar(
            select(models.Talk).where(
                models.Talk.event_id == payload.event_id,
                models.Talk.title == payload.title,
                models.Talk.start == payload.start,
            )
        )
        if not talk:
            raise
        talk.room = _ensure_event_room(db, payload.event_id, payload.room)
        talk.end = payload.end
        if has_speakers:
            talk.speaker_emails = payload.speaker_emails
        db.commit()
        db.refresh(talk)
        response.status_code = HTTPStatus.OK
        return talk


def _talk_local_date(talk: models.Talk, tz: tzinfo) -> date:
    """Return the calendar date of a talk's start time in the given timezone."""
    dt = talk.start
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=UTC)
    return dt.astimezone(tz).date()


@router.get('/room/days')
def get_room_days(
    room: str,
    user: Annotated[CurrentUser, Depends(get_current_user)],
    db: Annotated[Session, Depends(get_db)],
    event_id: int | None = None,
) -> list[dict[str, Any]]:
    """Retrieve distinct scheduled days and session counts for a room."""
    if not room or not room.strip():
        raise HTTPException(
            status_code=HTTPStatus.BAD_REQUEST,
            detail='Room name is required',
        )
    room = room.strip()

    if event_id is not None:
        check_event_access(event_id, user, db)
    else:
        query = (
            select(models.Event)
            .join(models.Talk, models.Talk.event_id == models.Event.id)
            .where(models.Talk.room == room)
            .distinct()
        )
        if user.is_platform or user.is_human_admin:
            pass
        elif user.source in (AuthSource.API_KEY, AuthSource.SSO):
            query = query.where(models.Event.id.in_(user.event_ids))
        elif user.role != AuthRole.ADMIN:
            query = query.where(models.Event.created_by_user_id == user.user_id)

        matching_events = list(db.scalars(query))
        if not matching_events:
            raise HTTPException(
                status_code=HTTPStatus.NOT_FOUND,
                detail=f"No accessible event found with room '{room}'",
            )
        if len(matching_events) > 1:
            raise HTTPException(
                status_code=HTTPStatus.BAD_REQUEST,
                detail=f"Multiple events found with room '{room}'. Please specify event_id.",
            )
        event_id = matching_events[0].id

    event = db.get(models.Event, event_id)
    if event is None:
        raise HTTPException(
            status_code=HTTPStatus.NOT_FOUND,
            detail=f'Event {event_id} not found',
        )
    tz = event.event_tz

    talks = list(
        db.scalars(
            select(models.Talk)
            .where(models.Talk.event_id == event_id, models.Talk.room == room)
            .order_by(models.Talk.start)
        )
    )

    days_map: dict[date, list[models.Talk]] = {}
    for t in talks:
        d = _talk_local_date(t, tz)
        days_map.setdefault(d, []).append(t)

    result = []
    for d, day_talks in sorted(days_map.items()):
        total_count = len(day_talks)
        waiting_count = sum(
            1
            for t in day_talks
            if t.status
            in (
                TalkStatus.WAITING_FILES,
                TalkStatus.DETECTING,
                TalkStatus.BROKEN,
            )
        )
        formatted_date = f'{d.strftime("%b")} {d.day}, {d.year}'
        # Compute day number from the event's start_date so the label matches
        # the event schedule rather than the room's own session index.
        if event.start_date is not None:
            day_number = (d - event.start_date).days + 1
            label = f'Day {day_number}: {formatted_date} ({total_count} session{"s" if total_count != 1 else ""})'
        else:
            day_number = None
            label = f'{formatted_date} ({total_count} session{"s" if total_count != 1 else ""})'
        result.append(
            {
                'day_number': day_number,
                'date': d.isoformat(),
                'formatted_date': formatted_date,
                'session_count': total_count,
                'eligible_count': waiting_count,
                'label': label,
            }
        )
    return result


@router.get('/{talk_id}', response_model=schemas.TalkWithJobsRead)
def get_talk(
    talk_id: str,
    user: Annotated[CurrentUser, Depends(get_current_user)],
    db: Annotated[Session, Depends(get_db)],
    storage: Annotated[StorageBackend, Depends(get_storage_backend)],
) -> TalkWithJobsRead:
    """
    Retrieves talk metadata, current status, associated jobs with progress/timing, and preview URLs.
    Returns 404 if the talk does not exist or is not authorized under caller's event_ids.
    """
    talk = None
    if talk_id.isdigit():
        talk = db.scalar(select(models.Talk).where(models.Talk.id == int(talk_id)))
    if not talk:
        talk_filters = [models.Talk.external_id == talk_id]
        if (
            user.is_machine
            and not user.is_platform
            and user.event_ids
            or not user.is_machine
            and not user.is_platform
            and not user.is_human_admin
            and user.event_ids
        ):
            talk_filters.append(models.Talk.event_id.in_(user.event_ids))
        talk = db.scalar(select(models.Talk).where(*talk_filters))
    if not talk or (user.is_machine and not user.has_event_access(talk.event_id)):
        raise HTTPException(status_code=HTTPStatus.NOT_FOUND, detail='Talk not found')
    check_talk_access(talk, user, db)

    candidate_keys = [
        f'{talk.id}/preview/{name}.mp4' for name in settings.preview_presets
    ]
    candidate_keys.append(f'{talk.id}/preview/preview.mp4')

    preview_urls = [storage.url(key) for key in candidate_keys if storage.exists(key)]
    preview_urls = list(dict.fromkeys(preview_urls))

    talk_data = schemas.TalkWithJobsRead.model_validate(talk)
    talk_data.preview_urls = preview_urls
    return talk_data


@router.get('/{talk_id}/jobs', response_model=schemas.TalkJobsResponse)
def get_talk_jobs(
    talk_id: str,
    user: Annotated[CurrentUser, Depends(get_current_user)],
    db: Annotated[Session, Depends(get_db)],
) -> dict[str, str | list[JobRead]]:
    """Returns the current talk status along with recent jobs and active progress."""
    talk = None
    if talk_id.isdigit():
        talk = db.scalar(select(models.Talk).where(models.Talk.id == int(talk_id)))
    if not talk:
        talk_filters = [models.Talk.external_id == talk_id]
        if (
            user.is_machine
            and not user.is_platform
            and user.event_ids
            or not user.is_machine
            and not user.is_platform
            and not user.is_human_admin
            and user.event_ids
        ):
            talk_filters.append(models.Talk.event_id.in_(user.event_ids))
        talk = db.scalar(select(models.Talk).where(*talk_filters))
    if not talk or (user.is_machine and not user.has_event_access(talk.event_id)):
        raise HTTPException(status_code=HTTPStatus.NOT_FOUND, detail='Talk not found')
    check_talk_access(talk, user, db)
    jobs = list(
        db.scalars(
            select(models.Job)
            .where(models.Job.talk_id == talk.id)
            .order_by(models.Job.id.desc())
            .limit(10)
        )
    )
    can_view_logs = (
        user.is_machine
        or user.is_platform
        or user.role in (AuthRole.ORGANIZER, AuthRole.ADMIN)
    ) and user.role != AuthRole.SPEAKER
    job_reads = [schemas.JobRead.model_validate(j) for j in jobs]
    if not can_view_logs:
        for j in job_reads:
            j.log_path = None
    return {'status': talk.status, 'jobs': job_reads}


@router.post(
    '/{talk_id}/recordings',
    response_model=schemas.TalkRead,
    status_code=HTTPStatus.ACCEPTED,
    responses={
        HTTPStatus.INSUFFICIENT_STORAGE: {
            'description': 'Insufficient storage to ingest recording'
        }
    },
)
def ingest_recording(
    talk_id: int,
    payload: schemas.RecordingIngestRequest,
    user: Annotated[CurrentUser, Depends(require_role(AuthRole.ORGANIZER))],
    db: Annotated[Session, Depends(get_db)],
    storage: Annotated[StorageBackend, Depends(get_storage_backend)],
) -> TalkRead:
    """
    Ingests a recording file for the given talk and queues the detect job.
    Returns 404 if talk not found or not in caller's event_ids.
    Returns 409 if talk status is not 'waiting_for_files'.
    Returns 400 if ingest path validation fails.
    Returns 507 if storage space is insufficient.
    """
    talk = db.scalar(select(models.Talk).where(models.Talk.id == talk_id))
    if not talk or (user.is_machine and not user.has_event_access(talk.event_id)):
        raise HTTPException(status_code=HTTPStatus.NOT_FOUND, detail='Talk not found')
    check_event_access(talk.event_id, user, db)

    if talk.status != TalkStatus.WAITING_FILES:
        raise HTTPException(
            status_code=HTTPStatus.CONFLICT,
            detail=f"Cannot ingest recording for talk in status '{talk.status}'",
        )

    try:
        raw_key = stage_recording(talk.id, payload, storage)
    except IngestPathRejectedError as exc:
        raise HTTPException(
            status_code=HTTPStatus.BAD_REQUEST,
            detail=str(exc),
        ) from exc
    except InsufficientStorageError as exc:
        logger.warning(
            'Insufficient storage to ingest recording for talk %s: required %s bytes, available %s bytes',
            talk_id,
            exc.required_bytes,
            exc.available_bytes,
        )
        raise HTTPException(
            status_code=HTTPStatus.INSUFFICIENT_STORAGE,
            detail=str(exc),
        ) from exc

    advance(talk, TalkStatus.DETECTING)
    db.commit()
    db.refresh(talk)

    light_queue.enqueue(
        job_detect,
        talk.id,
        raw_key,
        payload.recording_start,
        is_room_recording=payload.recording_start is not None,
        job_timeout=STAGE_CONFIG[JobKind.DETECT]['job_timeout'],
    )

    return schemas.TalkRead.model_validate(talk)


@router.post(
    '/{talk_id}/approve',
    response_model=schemas.TalkRead,
    status_code=HTTPStatus.OK,
)
def approve_talk(
    talk_id: int,
    user: Annotated[CurrentUser, Depends(require_role(AuthRole.ORGANIZER))],
    db: Annotated[Session, Depends(get_db)],
    storage: Annotated[StorageBackend, Depends(get_storage_backend)],
    payload: schemas.ApproveRequest | None = None,
) -> TalkRead:
    """
    Approves or rejects a talk in pending_approval state.
    - decision=approve (default): transitions to pending_intro_outro.
    - decision=reject: transitions to rejected (terminal). No downstream jobs.
    Returns 404 if talk not found or not in caller's event_ids.
    Returns 409 if talk status is not 'pending_approval'.
    """
    talk = db.scalar(
        select(models.Talk).where(models.Talk.id == talk_id).with_for_update()
    )
    if not talk or (user.is_machine and not user.has_event_access(talk.event_id)):
        raise HTTPException(status_code=HTTPStatus.NOT_FOUND, detail='Talk not found')
    check_event_access(talk.event_id, user, db)

    if talk.status != TalkStatus.PENDING_APPROVAL:
        raise HTTPException(
            status_code=HTTPStatus.CONFLICT,
            detail=f"Cannot approve/reject talk in status '{talk.status}'",
        )

    decision = payload.decision if payload else 'approve'

    if decision == 'reject':
        advance(talk, TalkStatus.REJECTED)
    else:
        advance(talk, TalkStatus.PENDING_INTRO_OUTRO)

    db.commit()
    db.refresh(talk)

    if decision == 'reject':
        cleanup_intermediates(storage, talk_id)

    return schemas.TalkRead.model_validate(talk)


RAW_PREVIEW_ALLOWED_STATES = frozenset(
    {
        TalkStatus.PENDING_BOUNDS,
        TalkStatus.CUTTING,
        TalkStatus.GENERATING_PREVIEWS,
        TalkStatus.PREVIEW,
        TalkStatus.NEEDS_WORK,
        TalkStatus.PENDING_INTRO_OUTRO,
        TalkStatus.ASSEMBLING,
        TalkStatus.TRANSCODING,
        TalkStatus.UPLOADING,
        TalkStatus.DONE,
    }
)


@router.get(
    '/{talk_id}/raw-preview',
    status_code=HTTPStatus.OK,
)
def raw_preview(
    talk_id: int,
    user: Annotated[CurrentUser, Depends(get_current_user)],
    db: Annotated[Session, Depends(get_db)],
    storage: Annotated[StorageBackend, Depends(get_storage_backend)],
) -> dict[str, str]:
    """
    Returns the raw-file storage URL for human review.
    Only accessible once the talk has been approved (pending_bounds or later).
    Returns 403 for any state before pending_bounds.
    Returns 404 if talk not found or no raw file exists.
    """
    talk = db.scalar(select(models.Talk).where(models.Talk.id == talk_id))
    if not talk or (user.is_machine and not user.has_event_access(talk.event_id)):
        raise HTTPException(status_code=HTTPStatus.NOT_FOUND, detail='Talk not found')
    check_talk_access(talk, user, db)

    if talk.status not in RAW_PREVIEW_ALLOWED_STATES:
        raise HTTPException(
            status_code=HTTPStatus.FORBIDDEN,
            detail='Raw preview not available in current state',
        )

    raw_keys = storage.list_keys(f'{talk.id}/raw/')
    if not raw_keys:
        raise HTTPException(
            status_code=HTTPStatus.NOT_FOUND, detail='No raw recording found'
        )

    return {'url': storage.url(raw_keys[0])}


def _cut_conflict_response(talk: models.Talk, message: str) -> JSONResponse:
    body = schemas.CutConflictResponse(
        detail=message,
        conflict=schemas.CutConflictDetail(
            code=CutConflictCode.ALREADY_EDITED,
            status=talk.status,
            cut_by_email=talk.cut_by_email,
            cut_at=talk.cut_at,
            cut_start=talk.cut_start,
            cut_end=talk.cut_end,
            cut_segments=talk.cut_segments,
        ),
    )
    return JSONResponse(
        status_code=HTTPStatus.CONFLICT,
        content=body.model_dump(mode='json'),
    )


@router.post(
    '/{talk_id}/cut',
    response_model=schemas.TalkRead,
    status_code=HTTPStatus.ACCEPTED,
    responses={
        HTTPStatus.CONFLICT: {
            'model': schemas.CutConflictResponse,
            'description': 'Talk status is not editable or cut bounds are stale',
        }
    },
)
def submit_cut_bounds(
    talk_id: int,
    payload: schemas.CutBoundsRequest,
    user: Annotated[CurrentUser, Depends(get_current_user)],
    db: Annotated[Session, Depends(get_db)],
    storage: Annotated[StorageBackend, Depends(get_storage_backend)],
) -> TalkRead | JSONResponse:
    """
    Submits file-relative cut bounds for a talk in pending_bounds state.
    Validates cut_end > cut_start and both within the detected file duration.
    Persists bounds on Talk, advances state to cutting, enqueues job_cut.
    Returns 409 if not in pending_bounds. Returns 422 if bounds are invalid.
    """
    talk = db.scalar(
        select(models.Talk).where(models.Talk.id == talk_id).with_for_update()
    )
    if not talk or (user.is_machine and not user.has_event_access(talk.event_id)):
        raise HTTPException(status_code=HTTPStatus.NOT_FOUND, detail='Talk not found')
    is_speaker = user.source == AuthSource.SSO or user.role == AuthRole.SPEAKER
    if is_speaker:
        check_talk_access(talk, user, db, commit_promotion=False)
    else:
        if (
            user.role not in (AuthRole.ORGANIZER, AuthRole.ADMIN)
            and not user.is_machine
        ):
            raise HTTPException(
                status_code=HTTPStatus.FORBIDDEN,
                detail="Operation requires minimum role 'organizer'",
            )
        check_event_access(talk.event_id, user, db)

    if talk.status not in (TalkStatus.PENDING_BOUNDS, TalkStatus.NEEDS_WORK):
        return _cut_conflict_response(
            talk, f"Cannot submit cut bounds for talk in status '{talk.status}'"
        )

    if is_speaker or 'expected_cut_at' in payload.model_fields_set:
        expected_at = _normalize_dt(payload.expected_cut_at)
        current_at = _normalize_dt(talk.cut_at)
        changed = (expected_at is None) != (current_at is None) or (
            expected_at is not None
            and current_at is not None
            and abs((current_at - expected_at).total_seconds()) > 0.001
        )
        if changed:
            same_editor = (
                user.email is not None
                and talk.cut_by_email is not None
                and user.email.strip().lower() == talk.cut_by_email.lower()
            )
            detail = (
                'This talk was updated since you loaded it; please review the latest edit before submitting'
                if same_editor
                else 'This talk was already edited by another speaker'
            )
            return _cut_conflict_response(talk, detail)

    parsed_segs = payload.parsed_segments()
    cut_start_s, cut_end_s = payload.parsed_seconds()

    if talk.raw_duration_seconds is None:
        raise HTTPException(
            status_code=HTTPStatus.UNPROCESSABLE_CONTENT,
            detail='Talk has no detected raw duration; cannot validate cut bounds',
        )

    if (
        cut_start_s >= talk.raw_duration_seconds
        or cut_end_s > talk.raw_duration_seconds
    ):
        raise HTTPException(
            status_code=HTTPStatus.UNPROCESSABLE_CONTENT,
            detail=(
                f'Cut bounds [{cut_start_s}s, {cut_end_s}s] exceed '
                f'raw file duration {talk.raw_duration_seconds:.3f}s'
            ),
        )

    raw_keys = storage.list_keys(f'{talk.id}/raw/')
    if not raw_keys:
        raise HTTPException(
            status_code=HTTPStatus.BAD_REQUEST,
            detail='No raw recording found for talk',
        )
    raw_key = raw_keys[0]

    prior_status = talk.status
    prior_cut_start = talk.cut_start
    prior_cut_end = talk.cut_end
    prior_cut_segments = talk.cut_segments
    prior_cut_by_email = talk.cut_by_email
    prior_cut_at = talk.cut_at

    if len(parsed_segs) == 1:
        talk.cut_start = cut_start_s
        talk.cut_end = cut_end_s
        talk.cut_segments = [{'start': cut_start_s, 'end': cut_end_s}]
        cut_fn = job_cut
    else:
        talk.cut_start = None
        talk.cut_end = None
        talk.cut_segments = [{'start': s[0], 'end': s[1]} for s in parsed_segs]
        cut_fn = job_cut_multi

    talk.cut_by_email = user.email.strip().lower() if user.email else None
    stamped_cut_at = datetime.now(UTC)
    talk.cut_at = stamped_cut_at

    advance(talk, TalkStatus.CUTTING)
    review_id: int | None = None
    if payload.note:
        user_id = user.user_id if (not user.is_machine and not user.is_sso) else None
        review = models.Review(
            talk_id=talk.id,
            decision='cut',
            note=payload.note,
            user_id=user_id,
        )
        db.add(review)
        db.flush()
        review_id = review.id
    db.commit()
    db.refresh(talk)

    try:
        light_queue.enqueue(
            cut_fn,
            talk.id,
            raw_key,
            job_timeout=STAGE_CONFIG[JobKind.CUT]['job_timeout'],
        )
    except (OSError, RedisError, RuntimeError) as exc:
        logger.error('Failed to enqueue cut job for talk %s: %s', talk.id, exc)
        db.rollback()
        locked = db.scalar(
            select(models.Talk).where(models.Talk.id == talk.id).with_for_update()
        )
        if (
            locked is not None
            and locked.status == TalkStatus.CUTTING
            and _normalize_dt(locked.cut_at) == _normalize_dt(stamped_cut_at)
        ):
            locked.status = prior_status
            locked.cut_start = prior_cut_start
            locked.cut_end = prior_cut_end
            locked.cut_segments = prior_cut_segments
            locked.cut_by_email = prior_cut_by_email
            locked.cut_at = prior_cut_at
            locked.updated_at = datetime.now(UTC)
            if review_id is not None:
                db.execute(delete(models.Review).where(models.Review.id == review_id))
            db.commit()
        raise HTTPException(
            status_code=HTTPStatus.SERVICE_UNAVAILABLE,
            detail='Cut processing queue is temporarily unavailable; cut bounds were not queued. Please try again.',
        ) from exc

    return schemas.TalkRead.model_validate(talk)


@router.post(
    '/{talk_id}/bumpers/upload',
    status_code=HTTPStatus.OK,
)
def upload_bumper_file(
    talk_id: int,
    db: Annotated[Session, Depends(get_db)],
    file: Annotated[UploadFile, File()],
    user: Annotated[CurrentUser, Depends(require_role(AuthRole.ORGANIZER))],
    kind: Annotated[str, Form()] = 'intro',
) -> dict[str, str]:
    """Upload a custom bumper and return an opaque key understood by assembly."""
    talk = db.scalar(select(models.Talk).where(models.Talk.id == talk_id))
    if not talk or (user.is_machine and not user.has_event_access(talk.event_id)):
        raise HTTPException(status_code=HTTPStatus.NOT_FOUND, detail='Talk not found')
    check_event_access(talk.event_id, user, db)

    if kind not in ('intro', 'outro'):
        raise HTTPException(
            status_code=HTTPStatus.BAD_REQUEST,
            detail="Bumper kind must be 'intro' or 'outro'",
        )

    staging_dir = get_bumper_staging_dir()
    ext = Path(file.filename or 'bumper.mp4').suffix or '.mp4'
    staged_path = (
        staging_dir / f'bumper_{talk_id}_{kind}_{uuid.uuid4().hex}{ext}'
    ).resolve()

    max_size = settings.max_bumper_upload_size_bytes
    total_bytes = 0
    try:
        # Keep only the latest unsubmitted upload for each talk and bumper kind.
        for previous_path in staging_dir.glob(f'bumper_{talk_id}_{kind}_*'):
            if previous_path != staged_path and previous_path.is_file():
                # storage-boundary-exempt: remove superseded bumper staging upload
                previous_path.unlink()

        # storage-boundary-exempt: bumper staging upload
        with open(staged_path, 'wb') as f_out:
            while chunk := file.file.read(1024 * 1024):
                total_bytes += len(chunk)
                if total_bytes > max_size:
                    raise HTTPException(
                        status_code=HTTPStatus.CONTENT_TOO_LARGE,
                        detail=f'Bumper file exceeds maximum allowed size of {max_size} bytes',
                    )
                f_out.write(chunk)
    except Exception:
        # storage-boundary-exempt: bumper staging cleanup
        staged_path.unlink(missing_ok=True)
        raise

    return {
        'path': f'bumpers/{staged_path.name}',
        'filename': file.filename or 'no-name.bin',
    }


def _apply_intro_outro_config(
    talk: models.Talk,
    payload: schemas.IntroOutroRequest,
    storage: StorageBackend,
) -> None:
    for kind, inc, src, path in [
        (
            'intro',
            payload.include_intro,
            payload.intro_source,
            payload.custom_intro_path,
        ),
        (
            'outro',
            payload.include_outro,
            payload.outro_source,
            payload.custom_outro_path,
        ),
    ]:
        if inc and src == 'custom':
            if not path:
                # Guaranteed non-empty by IntroOutroRequest.validate_custom_paths;
                # this guard keeps `path` a `str` for stage_custom_clip.
                raise HTTPException(
                    status_code=HTTPStatus.BAD_REQUEST,
                    detail=f'Custom {kind} clip path is required',
                )
            try:
                stage_custom_clip(talk.id, path, kind, storage)
            except IngestPathRejectedError as exc:
                raise HTTPException(
                    status_code=HTTPStatus.BAD_REQUEST,
                    detail=f'{kind.title()} clip rejected: {exc}',
                ) from exc

    talk.include_intro = payload.include_intro
    talk.include_outro = payload.include_outro
    talk.intro_source = payload.intro_source if payload.include_intro else None
    talk.outro_source = payload.outro_source if payload.include_outro else None
    talk.custom_intro_path = (
        payload.custom_intro_path
        if payload.include_intro and payload.intro_source == 'custom'
        else None
    )
    talk.custom_outro_path = (
        payload.custom_outro_path
        if payload.include_outro and payload.outro_source == 'custom'
        else None
    )


@router.post(
    '/{talk_id}/handoff',
    response_model=schemas.TalkRead,
    status_code=HTTPStatus.OK,
)
def handoff_talk(
    talk_id: int,
    payload: schemas.IntroOutroRequest,
    user: Annotated[CurrentUser, Depends(require_role(AuthRole.ORGANIZER))],
    db: Annotated[Session, Depends(get_db)],
    storage: Annotated[StorageBackend, Depends(get_storage_backend)],
) -> TalkRead:
    """
    Configures intro and outro bumpers and hands off talk to speaker.
    Advances talk from 'pending_intro_outro' to 'pending_bounds'.
    """
    talk = db.scalar(
        select(models.Talk).where(models.Talk.id == talk_id).with_for_update()
    )
    if not talk or (user.is_machine and not user.has_event_access(talk.event_id)):
        raise HTTPException(status_code=HTTPStatus.NOT_FOUND, detail='Talk not found')
    check_event_access(talk.event_id, user, db)

    if talk.status not in (TalkStatus.PENDING_INTRO_OUTRO, TalkStatus.PENDING_BOUNDS):
        raise HTTPException(
            status_code=HTTPStatus.CONFLICT,
            detail=f"Cannot handoff talk in status '{talk.status}'; talk must be in 'pending_intro_outro' or 'pending_bounds'",
        )

    prior_status = talk.status
    prior_handed_off_at = talk.handed_off_at
    prior_handed_off_by = talk.handed_off_by_user_id
    prior_speaker_emails = list(talk.speaker_emails)
    prior_intro_outro = (
        talk.include_intro,
        talk.include_outro,
        talk.intro_source,
        talk.outro_source,
        talk.custom_intro_path,
        talk.custom_outro_path,
    )

    if talk.status == TalkStatus.PENDING_INTRO_OUTRO:
        _apply_intro_outro_config(talk, payload, storage)
    assigned_speaker_emails: list[str] | None = None
    if payload.speaker_emails is not None:
        talk.speaker_emails = normalize_speaker_emails(payload.speaker_emails)
        assigned_speaker_emails = list(talk.speaker_emails)
    elif payload.speaker_email is not None:
        talk.speaker_emails = normalize_speaker_emails(payload.speaker_email)
        assigned_speaker_emails = list(talk.speaker_emails)

    event = (
        talk.event
        if talk.event is not None
        else db.scalar(select(models.Event).where(models.Event.id == talk.event_id))
    )
    event_synced = event.is_eventyay_synced if event is not None else False

    is_eventyay = user.is_sso or event_synced

    if talk.status == TalkStatus.PENDING_BOUNDS:
        if is_eventyay:
            raise HTTPException(
                status_code=HTTPStatus.BAD_REQUEST,
                detail='Handoff email cannot be sent for talks synced from Eventyay (managed via SSO)',
            )
        if not talk.speaker_emails:
            raise HTTPException(
                status_code=HTTPStatus.BAD_REQUEST,
                detail='speaker_email is required to resend handoff email',
            )

    now = datetime.now(UTC)
    handed_off_at = (
        talk.handed_off_at.replace(tzinfo=UTC)
        if talk.handed_off_at and talk.handed_off_at.tzinfo is None
        else talk.handed_off_at
    )
    if (
        not is_eventyay
        and talk.speaker_emails
        and handed_off_at
        and now - handed_off_at < timedelta(seconds=60)
    ):
        raise HTTPException(
            status_code=HTTPStatus.TOO_MANY_REQUESTS,
            detail='A handoff email was sent recently; please wait before resending',
        )

    is_initial_handoff = talk.status == TalkStatus.PENDING_INTRO_OUTRO
    if is_initial_handoff:
        advance(talk, TalkStatus.PENDING_BOUNDS)

    send_email = bool(talk.speaker_emails) and not is_eventyay
    if send_email:
        talk.handed_off_at = now
        talk.handed_off_by_user_id = user.user_id if not user.is_machine else None

    db.commit()
    db.refresh(talk)

    if send_email:
        try:
            light_queue.enqueue(job_send_speaker_handoff_email, talk.id)
        except (OSError, RedisError, RuntimeError) as exc:
            logger.error(
                'Failed to enqueue handoff email for talk %s: %s', talk.id, exc
            )
            db.rollback()
            locked = db.scalar(
                select(models.Talk).where(models.Talk.id == talk.id).with_for_update()
            )
            if (
                locked is not None
                and locked.status == TalkStatus.PENDING_BOUNDS
                and _normalize_dt(locked.handed_off_at) == _normalize_dt(now)
            ):
                locked.status = prior_status
                locked.handed_off_at = prior_handed_off_at
                locked.handed_off_by_user_id = prior_handed_off_by
                if (
                    assigned_speaker_emails is not None
                    and locked.speaker_emails == assigned_speaker_emails
                ):
                    locked.speaker_emails = prior_speaker_emails
                (
                    locked.include_intro,
                    locked.include_outro,
                    locked.intro_source,
                    locked.outro_source,
                    locked.custom_intro_path,
                    locked.custom_outro_path,
                ) = prior_intro_outro
                locked.updated_at = datetime.now(UTC)
                db.commit()
            raise HTTPException(
                status_code=HTTPStatus.SERVICE_UNAVAILABLE,
                detail='Handoff email queue is temporarily unavailable; please try again.',
            ) from exc

    if is_initial_handoff:
        client_id = user.client_id if (user and user.is_machine) else None
        dispatch_talk_webhook('talk.bounds_pending', talk, db, client_id=client_id)

    return schemas.TalkRead.model_validate(talk)


@router.post(
    '/{talk_id}/assemble',
    response_model=schemas.TalkRead,
    status_code=HTTPStatus.ACCEPTED,
)
def configure_assembly(
    talk_id: int,
    payload: schemas.IntroOutroRequest,
    user: Annotated[CurrentUser, Depends(require_role(AuthRole.ORGANIZER))],
    db: Annotated[Session, Depends(get_db)],
    storage: Annotated[StorageBackend, Depends(get_storage_backend)],
) -> TalkRead:
    """
    Configures intro and outro selection for a talk in pending_intro_outro state.
    - Validates custom clip paths against allowed ingest roots and video format.
    - Stages custom media into storage under {talk_id}/intro/ or {talk_id}/outro/.
    - Persists selection on Talk row and advances status to 'assembling'.
    - Dispatches background assembly pipeline (intro -> outro -> concat -> transcode).
    Returns 404 if talk not found or unauthorized for caller's events.
    Returns 409 if talk status is not 'pending_intro_outro'.
    Returns 400 if custom path validation fails.
    """
    talk = db.scalar(
        select(models.Talk).where(models.Talk.id == talk_id).with_for_update()
    )
    if not talk or (user.is_machine and not user.has_event_access(talk.event_id)):
        raise HTTPException(status_code=HTTPStatus.NOT_FOUND, detail='Talk not found')
    check_event_access(talk.event_id, user, db)

    if talk.status != TalkStatus.PENDING_INTRO_OUTRO:
        raise HTTPException(
            status_code=HTTPStatus.CONFLICT,
            detail=f"Cannot configure intro/outro for talk in status '{talk.status}'; talk must be in 'pending_intro_outro'",
        )

    cut_keys = storage.list_keys(f'{talk.id}/cut/')
    default_cut_key = f'{talk.id}/cut/cut.mp4'
    if cut_keys:
        cut_key = cut_keys[0]
    elif storage.exists(default_cut_key):
        cut_key = default_cut_key
    else:
        raise HTTPException(
            status_code=HTTPStatus.BAD_REQUEST,
            detail='No cut recording found for talk',
        )

    _apply_intro_outro_config(talk, payload, storage)

    advance(talk, TalkStatus.ASSEMBLING)
    db.commit()
    db.refresh(talk)

    try:
        dispatch_assembly(talk.id, cut_key)
    except Exception:
        advance(talk, TalkStatus.BROKEN)
        log_key = f'{talk.id}/logs/assembly.log'
        log_content = traceback.format_exc()
        job_log_path: str | None = log_key
        try:
            storage.put(log_key, log_content.encode('utf-8'))
        except (OSError, ValueError, TypeError) as log_err:
            logger.warning(
                'Failed to persist dispatch failure log to storage: %s', log_err
            )
            job_log_path = None
        job = models.Job(
            talk_id=talk.id,
            kind=JobKind.ASSEMBLY,
            status=JobStatus.FAILED,
            log_path=job_log_path,
        )
        db.add(job)
        db.commit()
        raise

    return schemas.TalkRead.model_validate(talk)


def _cancel_talk_jobs(talk_id: int, storage: StorageBackend | None = None) -> None:
    """
    Cancels queued and active RQ jobs for the given talk across all queues,
    and removes its artifacts from storage if storage is provided.
    Attempts all cleanup operations, collecting any failures, and raises
    an aggregate RuntimeError before callers delete or reset database records.
    """
    errors: list[str] = []

    def _matches_talk(rq_job: Job | None) -> TypeIs[Job]:
        if not rq_job:
            return False
        if rq_job.func_name == 'app.tasks.job_ingest_room_url':
            job_tids = rq_job.kwargs.get('talk_ids') if rq_job.kwargs else None
            return bool(job_tids and talk_id in job_tids)
        return bool(rq_job.args and rq_job.args[0] == talk_id)

    try:
        for q in (light_queue, heavy_queue):
            # 1. Cancel queued jobs
            for job_id in list(q.job_ids):
                try:
                    rq_job = q.fetch_job(job_id)
                    if _matches_talk(rq_job):
                        rq_job.cancel()
                        rq_job.delete()
                except (InvalidJobOperation, RedisError) as exc:
                    errors.append(f'Failed cancelling queued job {job_id}: {exc}')
                except NoSuchJobError:
                    pass

            # 2. Stop running/started/deferred/scheduled jobs
            registries = [
                q.started_job_registry,
                q.deferred_job_registry,
                q.scheduled_job_registry,
            ]
            for reg in registries:
                if reg is None:
                    continue
                try:
                    for job_id in reg.get_job_ids():
                        try:
                            rq_job = q.fetch_job(job_id)
                            if _matches_talk(rq_job):
                                send_stop_job_command(q.connection, job_id)
                                rq_job.cancel()
                                rq_job.delete()
                        except (InvalidJobOperation, RedisError) as exc:
                            errors.append(f'Failed stopping job {job_id}: {exc}')
                        except NoSuchJobError:
                            pass
                except RedisError as exc:
                    errors.append(f'Failed accessing queue registry: {exc}')

            try:
                registry = StartedJobRegistry(queue=q)
                for job_id in registry.get_job_ids():
                    try:
                        rq_job = q.fetch_job(job_id)
                        if _matches_talk(rq_job):
                            send_stop_job_command(q.connection, job_id)
                            rq_job.cancel()
                            rq_job.delete()
                    except (InvalidJobOperation, RedisError) as exc:
                        errors.append(f'Failed stopping started job {job_id}: {exc}')
                    except NoSuchJobError:
                        pass
            except RedisError as exc:
                errors.append(f'Failed accessing StartedJobRegistry: {exc}')
    except RedisError as exc:
        errors.append(f'Error cancelling RQ jobs for talk {talk_id}: {exc}')

    if storage:
        try:
            storage.delete(str(talk_id))
        except (OSError, ValueError) as exc:
            errors.append(f'Error deleting storage for talk {talk_id}: {exc}')

    if errors:
        msg = f'Cleanup failed for talk {talk_id}: ' + '; '.join(errors)
        logger.warning(msg)
        raise RuntimeError(msg)


@router.post(
    '/{talk_id}/abort',
    response_model=schemas.TalkRead,
    status_code=HTTPStatus.OK,
)
def abort_talk(
    talk_id: int,
    user: Annotated[CurrentUser, Depends(require_role(AuthRole.ORGANIZER))],
    db: Annotated[Session, Depends(get_db)],
    storage: Annotated[StorageBackend, Depends(get_storage_backend)],
) -> TalkRead:
    """
    Aborts in-flight pipeline operations for a talk, cancels RQ jobs,
    clears DB jobs and reviews, and resets talk status back to 'waiting_for_files'.
    Returns 404 if talk is not found or not authorized for caller's events.
    """
    talk = db.scalar(
        select(models.Talk).where(models.Talk.id == talk_id).with_for_update()
    )
    if not talk or (user.is_machine and not user.has_event_access(talk.event_id)):
        raise HTTPException(status_code=HTTPStatus.NOT_FOUND, detail='Talk not found')
    check_event_access(talk.event_id, user, db)

    _cancel_talk_jobs(talk.id, storage)

    # Clear DB jobs and reviews
    db.execute(delete(models.Job).where(models.Job.talk_id == talk.id))
    db.execute(delete(models.Review).where(models.Review.talk_id == talk.id))

    # Reset talk state and bounds back to waiting_for_files
    talk.status = TalkStatus.WAITING_FILES
    talk.raw_duration_seconds = None
    talk.cut_start = None
    talk.cut_end = None
    talk.cut_segments = None
    talk.cut_by_email = None
    talk.cut_at = None
    talk.include_intro = False
    talk.include_outro = False
    talk.intro_source = None
    talk.outro_source = None
    talk.custom_intro_path = None
    talk.custom_outro_path = None
    db.commit()
    db.refresh(talk)

    return schemas.TalkRead.model_validate(talk)


def _normalize_dt(dt: datetime | None) -> datetime | None:
    if dt is None:
        return None
    if dt.tzinfo is None:
        return dt.replace(tzinfo=UTC)
    return dt.astimezone(UTC)


@router.patch('/{talk_id}', response_model=schemas.TalkRead)
def update_talk(
    talk_id: int,
    payload: schemas.TalkUpdate,
    user: Annotated[CurrentUser, Depends(require_role(AuthRole.ORGANIZER))],
    db: Annotated[Session, Depends(get_db)],
) -> Talk:
    """
    Updates editable talk metadata (title, room).
    Returns 404 if talk is not found or not in caller's event_ids.
    """
    if user.is_sso:
        raise HTTPException(
            status_code=HTTPStatus.FORBIDDEN,
            detail='SSO sessions are not permitted to modify talk metadata',
        )
    talk = db.scalar(select(models.Talk).where(models.Talk.id == talk_id))
    if not talk or (user.is_machine and not user.has_event_access(talk.event_id)):
        raise HTTPException(status_code=HTTPStatus.NOT_FOUND, detail='Talk not found')
    check_event_access(talk.event_id, user, db)
    update_data = payload.model_dump(exclude_unset=True)

    if 'room' in update_data:
        _lock_event_for_room_operation(db, talk.event_id)

    if 'title' in update_data:
        title = (update_data['title'] or '').strip()
        if not title:
            raise HTTPException(
                status_code=HTTPStatus.BAD_REQUEST,
                detail='Talk title cannot be empty',
            )
        talk.title = title
    if 'room' in update_data:
        raw_room = update_data['room']
        talk.room = _ensure_event_room(db, talk.event_id, raw_room)

    if 'start' in update_data and update_data['start'] is None:
        raise HTTPException(
            status_code=HTTPStatus.BAD_REQUEST,
            detail='Talk start time cannot be empty',
        )
    if 'end' in update_data and update_data['end'] is None:
        raise HTTPException(
            status_code=HTTPStatus.BAD_REQUEST,
            detail='Talk end time cannot be empty',
        )

    new_start = _normalize_dt(update_data.get('start', talk.start))
    new_end = _normalize_dt(update_data.get('end', talk.end))
    if new_start and new_end and new_end <= new_start:
        raise HTTPException(
            status_code=HTTPStatus.BAD_REQUEST,
            detail='Talk end time must be after start time',
        )
    if 'start' in update_data and new_start is not None:
        talk.start = new_start
    if 'end' in update_data and new_end is not None:
        talk.end = new_end
    if 'speaker_emails' in update_data:
        talk.speaker_emails = normalize_speaker_emails(payload.speaker_emails)
    elif 'speaker_email' in update_data:
        talk.speaker_emails = normalize_speaker_emails(payload.speaker_email)

    try:
        db.commit()
    except IntegrityError:
        db.rollback()
        raise HTTPException(
            status_code=HTTPStatus.CONFLICT,
            detail='A talk with this title and start time already exists for this event',
        )
    db.refresh(talk)
    return talk


@router.delete('/{talk_id}', status_code=HTTPStatus.OK)
def delete_talk(
    talk_id: int,
    user: Annotated[CurrentUser, Depends(require_role(AuthRole.ORGANIZER))],
    db: Annotated[Session, Depends(get_db)],
    storage: Annotated[StorageBackend, Depends(get_storage_backend)],
) -> dict[str, int | str]:
    """
    Deletes a talk and all associated storage artifacts, jobs, and reviews.
    Returns 404 if talk is not found or not in caller's event_ids.
    """
    if user.is_sso:
        raise HTTPException(
            status_code=HTTPStatus.FORBIDDEN,
            detail='SSO sessions are not permitted to delete talks',
        )
    talk = db.scalar(select(models.Talk).where(models.Talk.id == talk_id))
    if not talk or (user.is_machine and not user.has_event_access(talk.event_id)):
        raise HTTPException(status_code=HTTPStatus.NOT_FOUND, detail='Talk not found')
    check_event_access(talk.event_id, user, db)

    _cancel_talk_jobs(talk_id, storage)
    db.execute(delete(models.Review).where(models.Review.talk_id == talk_id))
    db.execute(delete(models.Job).where(models.Job.talk_id == talk_id))
    db.delete(talk)
    db.commit()

    return {'status': 'ok', 'deleted_id': talk_id}


@router.post('/bulk-delete', response_model=schemas.BulkDeleteResponse)
def bulk_delete_talks(
    payload: schemas.BulkDeleteRequest,
    user: Annotated[CurrentUser, Depends(require_role(AuthRole.ORGANIZER))],
    db: Annotated[Session, Depends(get_db)],
    storage: Annotated[StorageBackend, Depends(get_storage_backend)],
) -> dict[str, int | str]:
    """
    Deletes multiple talks and cleans up their storage, jobs, and reviews.
    Only talks belonging to the caller's authorized event_ids are deleted.
    """
    if not payload.talk_ids:
        return {'status': 'ok', 'deleted_count': 0}

    if user.is_sso:
        raise HTTPException(
            status_code=HTTPStatus.FORBIDDEN,
            detail='SSO sessions are not permitted to bulk delete talks',
        )

    if user.is_machine:
        valid_talks = list(
            db.scalars(
                select(models.Talk).where(
                    models.Talk.id.in_(payload.talk_ids),
                    models.Talk.event_id.in_(user.event_ids),
                )
            )
        )
    elif user.role == AuthRole.ADMIN:
        valid_talks = list(
            db.scalars(select(models.Talk).where(models.Talk.id.in_(payload.talk_ids)))
        )
    else:
        org_event_ids = list(
            db.scalars(
                select(models.Event.id).where(
                    models.Event.created_by_user_id == user.user_id
                )
            )
        )
        valid_talks = list(
            db.scalars(
                select(models.Talk).where(
                    models.Talk.id.in_(payload.talk_ids),
                    models.Talk.event_id.in_(org_event_ids),
                )
            )
        )

    deleted_count = 0
    for talk in valid_talks:
        _cancel_talk_jobs(talk.id, storage)
        db.execute(delete(models.Review).where(models.Review.talk_id == talk.id))
        db.execute(delete(models.Job).where(models.Job.talk_id == talk.id))
        db.delete(talk)
        deleted_count += 1

    db.commit()
    return {'status': 'ok', 'deleted_count': deleted_count}


@router.post(
    '/{talk_id}/upload',
    response_model=schemas.TalkRead,
    status_code=HTTPStatus.ACCEPTED,
)
async def upload_recording(
    talk_id: int,
    file: Annotated[UploadFile, File()],
    user: Annotated[CurrentUser, Depends(require_role(AuthRole.ORGANIZER))],
    db: Annotated[Session, Depends(get_db)],
    storage: Annotated[StorageBackend, Depends(get_storage_backend)],
) -> TalkRead:
    """
    Uploads a video recording file directly via multipart form, streams to temporary
    staging, and enqueues an ingest/validation job on the light queue.
    """
    talk = db.scalar(
        select(models.Talk).where(models.Talk.id == talk_id).with_for_update()
    )
    if not talk or (user.is_machine and not user.has_event_access(talk.event_id)):
        raise HTTPException(status_code=HTTPStatus.NOT_FOUND, detail='Talk not found')
    check_event_access(talk.event_id, user, db)

    if talk.status != TalkStatus.WAITING_FILES:
        raise HTTPException(
            status_code=HTTPStatus.CONFLICT,
            detail=f"Cannot ingest recording for talk in status '{talk.status}'",
        )

    raw_key = f'{talk_id}/raw/raw.mp4'
    staged_path = get_upload_staging_dir() / f'upload_{talk_id}_{uuid.uuid4().hex}.mp4'

    try:
        # storage-boundary-exempt: upload staging
        with open(staged_path, 'wb') as f_out:  # noqa: ASYNC230
            while chunk := await file.read(1024 * 1024):
                f_out.write(chunk)

        light_queue.enqueue(
            job_ingest,
            talk.id,
            str(staged_path),
            raw_key,
            job_timeout=STAGE_CONFIG[JobKind.INGEST]['job_timeout'],
        )
    except Exception:
        # storage-boundary-exempt: upload staging cleanup
        staged_path.unlink(missing_ok=True)
        raise

    return schemas.TalkRead.model_validate(talk)


def _parse_iso_datetime(val: str | None) -> datetime | None:
    if not val or not isinstance(val, str):
        return None
    try:
        dt = datetime.fromisoformat(val)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=UTC)
        return dt
    except ValueError, TypeError:
        return None


def _extract_string_value(val: Any) -> str | None:
    if val is None:
        return None
    if isinstance(val, str):
        s = val.strip()
        return s if s else None
    if isinstance(val, dict):
        for lang in ('en', 'en-us', 'en-gb', 'en_US', 'en_GB'):
            if val.get(lang):
                extracted = _extract_string_value(val[lang])
                if extracted:
                    return extracted
        for v in val.values():
            if v:
                extracted = _extract_string_value(v)
                if extracted:
                    return extracted
        return None
    s = str(val).strip()
    return s if s else None


_SPEAKER_IMPORT_KEYS = (
    'speaker_emails',
    'speaker_email',
    'persons',
    'speakers',
    'speaker',
)


def _extract_talk_speaker_emails(
    t_info: dict[str, Any],
    speakers_lookup: dict[Any, dict[str, str]],
) -> list[str]:
    """Collect all speaker email addresses from supported schedule talk schemas."""
    collected: list[str] = []

    def _add(raw: Any) -> None:
        if raw is None:
            return
        if isinstance(raw, list):
            for item in raw:
                _add(item)
        elif isinstance(raw, str):
            collected.extend(normalize_speaker_emails(raw))
        else:
            val = _extract_string_value(raw)
            if val:
                collected.extend(normalize_speaker_emails(val))

    def _add_entry_list(entries: Any) -> None:
        if not isinstance(entries, list):
            return
        for entry in entries:
            if isinstance(entry, dict):
                if entry.get('email'):
                    _add(entry['email'])
                    continue
                code = next(
                    (
                        val
                        for key in ('code', 'id', 'guid', 'pk', 'slug')
                        if (val := entry.get(key)) is not None and val != ''
                    ),
                    None,
                )
                lookup = speakers_lookup.get(code) if code is not None else None
                if lookup is None and code is not None:
                    lookup = speakers_lookup.get(str(code))
                if lookup and lookup.get('email'):
                    _add(lookup['email'])
            elif isinstance(entry, (str, int)):
                lookup = speakers_lookup.get(entry)
                if lookup is None:
                    lookup = speakers_lookup.get(str(entry))
                if lookup and lookup.get('email'):
                    _add(lookup['email'])
                elif isinstance(entry, str) and '@' in entry:
                    _add(entry)

    _add(t_info.get('speaker_emails'))
    _add(t_info.get('speaker_email'))
    _add_entry_list(t_info.get('persons'))
    _add_entry_list(t_info.get('speakers'))
    speaker = t_info.get('speaker')
    if isinstance(speaker, dict) and speaker.get('email'):
        _add(speaker['email'])
    elif isinstance(speaker, str) and '@' in speaker:
        _add(speaker)

    return normalize_speaker_emails(collected)


def _parse_duration_seconds(val: str | float | None) -> float | None:
    if val is None:
        return None
    if isinstance(val, (int, float)):
        sec = float(val)
        if not math.isfinite(sec) or sec <= 0:
            return None
        return sec
    if isinstance(val, str):
        val = val.strip()
        if not val:
            return None
        low = val.lower()

        # Check longer suffixes before bare 's' so 'mins' and 'hrs' parse correctly
        for suffixes, multiplier in (
            (('hrs', 'hr', 'h'), 3600.0),
            (('mins', 'min', 'm'), 60.0),
            (('secs', 'sec', 's'), 1.0),
        ):
            for suffix in suffixes:
                if low.endswith(suffix):
                    try:
                        parsed = float(low[: -len(suffix)].strip()) * multiplier
                        return parsed if math.isfinite(parsed) and parsed > 0 else None
                    except ValueError, TypeError:
                        return None

        if ':' in val:
            parts = val.split(':')
            try:
                if len(parts) == 2:
                    # MM:SS
                    parsed = float(int(parts[0]) * 60 + float(parts[1]))
                    return parsed if math.isfinite(parsed) and parsed > 0 else None
                elif len(parts) == 3:
                    # HH:MM:SS
                    parsed = float(
                        int(parts[0]) * 3600 + int(parts[1]) * 60 + float(parts[2])
                    )
                    return parsed if math.isfinite(parsed) and parsed > 0 else None
            except ValueError, TypeError:
                return None
        try:
            parsed = float(val)
            if math.isfinite(parsed) and parsed > 0:
                return parsed
            return None
        except ValueError, TypeError:
            return None


MAX_SCHEDULE_IMPORT_SIZE = 10 * 1024 * 1024  # 10MB


@router.post('/schedule/import', response_model=schemas.ScheduleImportResponse)
async def import_schedule(
    request: Request,
    user: Annotated[CurrentUser, Depends(require_role(AuthRole.ORGANIZER))],
    db: Annotated[Session, Depends(get_db)],
    file: Annotated[UploadFile | None, File()] = None,
) -> dict[str, int | str | None]:
    """
    Imports talks in bulk from Frab/Pretalx JSON or simple JSON lists.
    """
    if user.is_sso:
        raise HTTPException(
            status_code=HTTPStatus.FORBIDDEN,
            detail='SSO sessions are not permitted to import schedules',
        )
    data = None
    if file and file.filename:
        content_len = request.headers.get('content-length')
        if content_len:
            try:
                if int(content_len) > MAX_SCHEDULE_IMPORT_SIZE:
                    raise HTTPException(
                        status_code=HTTPStatus.CONTENT_TOO_LARGE,
                        detail='Schedule file exceeds maximum allowed size (10MB)',
                    )
            except ValueError:
                pass
        content = bytearray()
        while chunk := await file.read(1024 * 1024):
            content.extend(chunk)
            if len(content) > MAX_SCHEDULE_IMPORT_SIZE:
                raise HTTPException(
                    status_code=HTTPStatus.CONTENT_TOO_LARGE,
                    detail='Schedule file exceeds maximum allowed size (10MB)',
                )
        try:
            data = json.loads(content.decode('utf-8'))
        except (json.JSONDecodeError, UnicodeDecodeError, ValueError) as exc:
            raise HTTPException(
                status_code=HTTPStatus.BAD_REQUEST,
                detail='Invalid JSON schedule file',
            ) from exc
    else:
        content_len = request.headers.get('content-length')
        if content_len:
            try:
                if int(content_len) > MAX_SCHEDULE_IMPORT_SIZE:
                    raise HTTPException(
                        status_code=HTTPStatus.CONTENT_TOO_LARGE,
                        detail='Schedule body exceeds maximum allowed size (10MB)',
                    )
            except ValueError:
                pass
        content = bytearray()
        async for chunk in request.stream():
            content.extend(chunk)
            if len(content) > MAX_SCHEDULE_IMPORT_SIZE:
                raise HTTPException(
                    status_code=HTTPStatus.CONTENT_TOO_LARGE,
                    detail='Schedule body exceeds maximum allowed size (10MB)',
                )
        if not content:
            raise HTTPException(
                status_code=HTTPStatus.BAD_REQUEST, detail='Empty schedule data'
            )
        try:
            body = json.loads(content.decode('utf-8'))
        except (json.JSONDecodeError, UnicodeDecodeError, ValueError) as exc:
            raise HTTPException(
                status_code=HTTPStatus.BAD_REQUEST,
                detail='Invalid JSON body',
            ) from exc
        data = body

    if not data and not isinstance(data, list):
        raise HTTPException(
            status_code=HTTPStatus.BAD_REQUEST, detail='Empty schedule data'
        )

    event_name = 'Conference Event'
    talks_to_create = []

    rooms_lookup: dict[Any, str] = {}
    speakers_lookup: dict[Any, dict[str, str]] = {}

    if isinstance(data, dict):
        event_name = _extract_string_value(data.get('event_name')) or event_name

        # 1. Build lookup tables if top-level "rooms" or "speakers" exist (e.g. Eventyay / Pretalx relational format)
        if isinstance(data.get('rooms'), list):
            for r in data['rooms']:
                if isinstance(r, dict):
                    r_name = _extract_string_value(r.get('name') or r.get('title'))
                    if r_name:
                        for lookup_key in ('id', 'guid', 'slug', 'pk', 'code'):
                            val = r.get(lookup_key)
                            if val is not None:
                                rooms_lookup[str(val)] = r_name
                                rooms_lookup[val] = r_name

        if isinstance(data.get('speakers'), list):
            for sp in data['speakers']:
                if isinstance(sp, dict):
                    sp_name = _extract_string_value(
                        sp.get('name') or sp.get('public_name')
                    )
                    sp_email = _extract_string_value(sp.get('email'))
                    entry = {'name': sp_name or '', 'email': sp_email or ''}
                    for lookup_key in ('code', 'id', 'guid', 'pk', 'slug'):
                        val = sp.get(lookup_key)
                        if val is not None:
                            speakers_lookup[str(val)] = entry
                            speakers_lookup[val] = entry

        # 2. Check for Frab conference structure (under "schedule" -> "conference" or directly under "conference")
        conf = None
        if (
            'schedule' in data
            and isinstance(data['schedule'], dict)
            and 'conference' in data['schedule']
        ):
            conf = data['schedule']['conference']
        elif 'conference' in data and isinstance(data['conference'], dict):
            conf = data['conference']

        event_external_id = _extract_string_value(
            data.get('event_id') or data.get('external_id')
        )
        if conf and isinstance(conf, dict):
            event_name = (
                _extract_string_value(conf.get('title') or conf.get('name'))
                or event_name
            )
            if not event_external_id:
                event_external_id = _extract_string_value(conf.get('acronym'))
            if isinstance(conf.get('rooms'), list):
                for r in conf['rooms']:
                    if isinstance(r, dict):
                        r_name = _extract_string_value(r.get('name') or r.get('title'))
                        if r_name:
                            for lookup_key in ('id', 'guid', 'slug', 'pk', 'code'):
                                val = r.get(lookup_key)
                                if val is not None:
                                    rooms_lookup[str(val)] = r_name
                                    rooms_lookup[val] = r_name

            for day in conf.get('days', []):
                if not isinstance(day, dict):
                    continue
                day_date = day.get('date')
                rooms_data = day.get('rooms', {})
                if isinstance(rooms_data, dict):
                    for room_name, room_talks in rooms_data.items():
                        resolved_room = rooms_lookup.get(
                            room_name
                        ) or _extract_string_value(room_name)
                        if isinstance(room_talks, list):
                            for t in room_talks:
                                if isinstance(t, dict):
                                    t['_derived_room'] = resolved_room
                                    if day_date:
                                        t['_day_date'] = day_date
                                    if (
                                        'duration_minutes' not in t
                                        and 'duration_seconds' not in t
                                    ):
                                        dur_str = t.get('duration')
                                        if isinstance(dur_str, str) and ':' in dur_str:
                                            dur_parts = dur_str.strip().split(':')
                                            if len(dur_parts) == 2:
                                                try:
                                                    t['duration_minutes'] = int(
                                                        dur_parts[0]
                                                    ) * 60 + float(dur_parts[1])
                                                except ValueError, TypeError:
                                                    pass
                                    talks_to_create.append(t)
                elif isinstance(rooms_data, list):
                    for r_item in rooms_data:
                        if isinstance(r_item, dict):
                            r_name = _extract_string_value(
                                r_item.get('name') or r_item.get('room')
                            )
                            for t in r_item.get('talks', []):
                                if isinstance(t, dict):
                                    t['_derived_room'] = r_name
                                    if day_date:
                                        t['_day_date'] = day_date
                                    if (
                                        'duration_minutes' not in t
                                        and 'duration_seconds' not in t
                                    ):
                                        dur_str = t.get('duration')
                                        if isinstance(dur_str, str) and ':' in dur_str:
                                            dur_parts = dur_str.strip().split(':')
                                            if len(dur_parts) == 2:
                                                try:
                                                    t['duration_minutes'] = int(
                                                        dur_parts[0]
                                                    ) * 60 + float(dur_parts[1])
                                                except ValueError, TypeError:
                                                    pass
                                    talks_to_create.append(t)
        elif 'talks' in data and isinstance(data['talks'], list):
            talks_to_create = data['talks']
            for t in talks_to_create:
                if (
                    isinstance(t, dict)
                    and isinstance(t.get('duration'), (int, float))
                    and 'duration_minutes' not in t
                    and 'duration_seconds' not in t
                ):
                    t['duration_minutes'] = t['duration']
        elif 'sessions' in data and isinstance(data['sessions'], list):
            talks_to_create = data['sessions']
            for t in talks_to_create:
                if (
                    isinstance(t, dict)
                    and isinstance(t.get('duration'), (int, float))
                    and 'duration_minutes' not in t
                    and 'duration_seconds' not in t
                ):
                    t['duration_minutes'] = t['duration']
        elif 'submissions' in data and isinstance(data['submissions'], list):
            talks_to_create = data['submissions']
            for t in talks_to_create:
                if (
                    isinstance(t, dict)
                    and isinstance(t.get('duration'), (int, float))
                    and 'duration_minutes' not in t
                    and 'duration_seconds' not in t
                ):
                    t['duration_minutes'] = t['duration']
        elif 'title' in data:
            talks_to_create = [data]
    elif isinstance(data, list):
        talks_to_create = data

    if not talks_to_create:
        raise HTTPException(
            status_code=HTTPStatus.BAD_REQUEST,
            detail='No sessions found to import',
        )

    validated_talks: list[dict[str, Any]] = []
    now = datetime.now(UTC)
    for t_info in talks_to_create:
        if not isinstance(t_info, dict):
            continue
        title = (
            _extract_string_value(t_info.get('title'))
            or _extract_string_value(t_info.get('name'))
            or _extract_string_value(t_info.get('session_title'))
            or 'Untitled Talk'
        )

        raw_room = (
            t_info.get('room') or t_info.get('room_name') or t_info.get('_derived_room')
        )
        room = None
        if isinstance(raw_room, dict):
            room = _extract_string_value(raw_room.get('name') or raw_room.get('title'))
        elif raw_room is not None:
            room = rooms_lookup.get(raw_room) or rooms_lookup.get(str(raw_room))
            if not room:
                room = _extract_string_value(raw_room)

        speaker_emails = _extract_talk_speaker_emails(t_info, speakers_lookup)

        raw_ext_id = (
            t_info.get('external_id')
            or t_info.get('code')
            or t_info.get('id')
            or t_info.get('guid')
            or t_info.get('slug')
        )
        talk_external_id = (
            str(raw_ext_id).strip()
            if raw_ext_id is not None and str(raw_ext_id).strip()
            else None
        )

        raw_start_str = t_info.get('start')
        raw_date_str = t_info.get('date')

        t_start = None
        if raw_start_str:
            t_start = _parse_iso_datetime(raw_start_str)

        # If start is wall-clock time (HH:MM or HH:MM:SS), combine with day date or date prefix
        if t_start is None and raw_start_str:
            clean_time = str(raw_start_str).strip()
            if ':' in clean_time:
                target_date = t_info.get('_day_date')
                if not target_date and raw_date_str:
                    date_cand = str(raw_date_str).strip()
                    if len(date_cand) >= 10:
                        target_date = date_cand[:10]
                if target_date:
                    time_parts = clean_time.split(':')
                    if len(time_parts) == 2:
                        combined = f'{target_date}T{time_parts[0].zfill(2)}:{time_parts[1].zfill(2)}:00'
                        t_start = _parse_iso_datetime(combined)
                    elif len(time_parts) == 3:
                        combined = f'{target_date}T{time_parts[0].zfill(2)}:{time_parts[1].zfill(2)}:{time_parts[2].zfill(2)}'
                        t_start = _parse_iso_datetime(combined)

        if t_start is None and raw_date_str:
            t_start = _parse_iso_datetime(raw_date_str)

        t_end = _parse_iso_datetime(t_info.get('end'))

        # Explicit duration_seconds / duration_minutes vs generic duration
        t_dur_sec = None
        if 'duration_seconds' in t_info and t_info['duration_seconds'] is not None:
            try:
                t_dur_sec = float(t_info['duration_seconds'])
            except ValueError, TypeError:
                raise HTTPException(
                    status_code=HTTPStatus.BAD_REQUEST,
                    detail=f"Invalid duration_seconds for talk '{title}'",
                )
            if not math.isfinite(t_dur_sec) or t_dur_sec <= 0:
                raise HTTPException(
                    status_code=HTTPStatus.BAD_REQUEST,
                    detail=f"Invalid duration_seconds for talk '{title}': must be positive and finite",
                )
        elif 'duration_minutes' in t_info and t_info['duration_minutes'] is not None:
            try:
                t_dur_sec = float(t_info['duration_minutes']) * 60.0
            except ValueError, TypeError:
                raise HTTPException(
                    status_code=HTTPStatus.BAD_REQUEST,
                    detail=f"Invalid duration_minutes for talk '{title}'",
                )
            if not math.isfinite(t_dur_sec) or t_dur_sec <= 0:
                raise HTTPException(
                    status_code=HTTPStatus.BAD_REQUEST,
                    detail=f"Invalid duration_minutes for talk '{title}': must be positive and finite",
                )
        elif 'duration' in t_info and t_info['duration'] is not None:
            t_dur_sec = _parse_duration_seconds(t_info['duration'])
            if t_dur_sec is None or not math.isfinite(t_dur_sec) or t_dur_sec <= 0:
                raise HTTPException(
                    status_code=HTTPStatus.BAD_REQUEST,
                    detail=f"Invalid duration for talk '{title}': must be positive and finite",
                )

        if t_start and t_end:
            if t_end <= t_start:
                raise HTTPException(
                    status_code=HTTPStatus.BAD_REQUEST,
                    detail=f"End time must be after start time for talk '{title}'",
                )
            start_dt = t_start
            end_dt = t_end
        elif t_start and t_dur_sec is not None:
            start_dt = t_start
            end_dt = t_start + timedelta(seconds=t_dur_sec)
        elif t_start:
            start_dt = t_start
            end_dt = t_start + timedelta(minutes=45)
        elif t_end and t_dur_sec is not None:
            dur_sec = t_dur_sec
            start_dt = t_end - timedelta(seconds=dur_sec)
            end_dt = t_end
        elif t_end:
            dur_sec = 2700.0
            start_dt = t_end - timedelta(seconds=dur_sec)
            end_dt = t_end
        else:
            dur_sec = t_dur_sec if t_dur_sec is not None else 2700.0
            start_dt = now + timedelta(seconds=len(validated_talks) * dur_sec)
            end_dt = start_dt + timedelta(seconds=dur_sec)

        validated_talks.append(
            {
                'title': title,
                'room': room,
                'start': start_dt,
                'end': end_dt,
                'speaker_emails': speaker_emails,
                'has_speaker_field': any(key in t_info for key in _SPEAKER_IMPORT_KEYS),
                'external_id': talk_external_id,
            }
        )

    if not validated_talks:
        raise HTTPException(
            status_code=HTTPStatus.BAD_REQUEST,
            detail='No sessions found to import',
        )

    # In-memory batch deduplication (keeps latest entry for duplicate keys)
    deduped_talks: list[dict[str, Any]] = []
    seen_keys: dict[tuple[Any, ...], int] = {}
    for t in validated_talks:
        ext_id = t.get('external_id')
        key: tuple[Any, ...]
        if ext_id:
            key = ('ext', ext_id)
        else:
            key = ('title_start', t['title'], t['start'])
        if key in seen_keys:
            deduped_talks[seen_keys[key]] = t
        else:
            seen_keys[key] = len(deduped_talks)
            deduped_talks.append(t)

    target_identifier = None
    target_source = None
    is_explicit_external = False

    if isinstance(data, dict):
        if data.get('external_id'):
            target_identifier = data.get('external_id')
            is_explicit_external = True
        elif data.get('event_id'):
            target_identifier = data.get('event_id')
        elif event_external_id:
            target_identifier = event_external_id
            is_explicit_external = True
        target_source = data.get('source')

    if (
        not target_identifier
        and talks_to_create
        and isinstance(talks_to_create[0], dict)
    ):
        target_identifier = talks_to_create[0].get('event_id') or talks_to_create[
            0
        ].get('external_id')
        if not target_source:
            target_source = talks_to_create[0].get('source')

    is_platform = user.is_platform
    if (
        target_source
        or is_platform
        or (target_identifier and not str(target_identifier).strip().isdigit())
    ):
        is_explicit_external = True

    if is_explicit_external and not target_source:
        target_source = 'platform'

    event = None
    is_new_event = False

    if target_identifier is not None:
        target_str = str(target_identifier).strip()
        if is_explicit_external:
            if target_source:
                existing_event = db.scalar(
                    select(models.Event).where(
                        models.Event.source == target_source,
                        models.Event.external_id == target_str,
                    )
                )
                if existing_event:
                    if not is_platform:
                        check_event_access(existing_event.id, user, db)
                    event = existing_event

            if not event:
                existing_event = db.scalar(
                    select(models.Event).where(models.Event.external_id == target_str)
                )
                if existing_event:
                    if not is_platform:
                        check_event_access(existing_event.id, user, db)
                    event = existing_event

            if not event:
                created_by = user.user_id if not user.is_machine else None
                event = models.Event(
                    name=event_name if event_name != 'Conference Event' else target_str,
                    source=target_source or 'platform',
                    external_id=target_str,
                    created_by_user_id=created_by,
                )
                db.add(event)
                db.flush()
                is_new_event = True
        else:
            if target_str.isdigit():
                existing_event = db.scalar(
                    select(models.Event).where(models.Event.id == int(target_str))
                )
                if existing_event:
                    if not is_platform:
                        check_event_access(existing_event.id, user, db)
                    event = existing_event
                else:
                    created_by = user.user_id if not user.is_machine else None
                    event = models.Event(name=event_name, created_by_user_id=created_by)
                    db.add(event)
                    db.flush()
                    is_new_event = True

    if not event and event_external_id:
        if getattr(user, 'is_platform', False):
            event = db.scalar(
                select(models.Event).where(
                    models.Event.external_id == event_external_id
                )
            )
        elif user.is_machine:
            event = db.scalar(
                select(models.Event).where(
                    models.Event.external_id == event_external_id,
                    models.Event.id.in_(user.event_ids),
                )
            )
        elif user.role == AuthRole.ADMIN:
            event = db.scalar(
                select(models.Event).where(
                    models.Event.external_id == event_external_id
                )
            )
        else:
            event = db.scalar(
                select(models.Event).where(
                    models.Event.external_id == event_external_id,
                    models.Event.created_by_user_id == user.user_id,
                )
            )

    if not event:
        # Check if caller already has an event with matching name
        if user.is_platform:
            event = db.scalar(
                select(models.Event).where(models.Event.name == event_name)
            )
        elif user.is_machine:
            event = db.scalar(
                select(models.Event).where(
                    models.Event.name == event_name,
                    models.Event.id.in_(user.event_ids),
                )
            )
        elif user.role == AuthRole.ADMIN:
            event = db.scalar(
                select(models.Event).where(models.Event.name == event_name)
            )
        else:
            event = db.scalar(
                select(models.Event).where(
                    models.Event.name == event_name,
                    models.Event.created_by_user_id == user.user_id,
                )
            )

    if not event and user.is_machine:
        if not user.is_platform and len(user.event_ids) == 1:
            event = db.scalar(
                select(models.Event).where(models.Event.id == user.event_ids[0])
            )
        elif len(user.event_ids) > 1:
            raise HTTPException(
                status_code=HTTPStatus.BAD_REQUEST,
                detail='Ambiguous event target: machine client has access to multiple events. Please provide an explicit event identifier.',
            )

    if not event:
        created_by = user.user_id if not user.is_machine else None
        event = models.Event(
            name=event_name,
            external_id=event_external_id,
            created_by_user_id=created_by,
        )
        db.add(event)
        db.flush()
        is_new_event = True

    # Ensure non-platform machine client has access to this newly created event
    if is_new_event and user.is_machine and not user.is_platform:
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

    _lock_event_for_room_operation(db, event.id)
    import_room_names: dict[str, str | None] = {
        room.name.lower(): room.name
        for room in db.scalars(
            select(models.Room).where(models.Room.event_id == event.id)
        )
    }

    def resolve_import_room(raw_name: str | None) -> str | None:
        if raw_name is None or not raw_name.strip():
            return None
        normalized = raw_name.strip()
        key = normalized.lower()
        if key not in import_room_names:
            import_room_names[key] = _ensure_event_room(db, event.id, normalized)
        return import_room_names[key]

    imported_count = 0
    for v_talk in deduped_talks:
        ext_id = v_talk.get('external_id')
        existing = None
        if ext_id:
            existing = db.scalar(
                select(models.Talk).where(
                    models.Talk.event_id == event.id,
                    models.Talk.external_id == ext_id,
                )
            )
            if not existing:
                existing = db.scalar(
                    select(models.Talk).where(
                        models.Talk.event_id == event.id,
                        models.Talk.external_id.is_(None),
                        models.Talk.title == v_talk['title'],
                        models.Talk.start == v_talk['start'],
                    )
                )
                if existing:
                    existing.external_id = ext_id
        else:
            existing = db.scalar(
                select(models.Talk).where(
                    models.Talk.event_id == event.id,
                    models.Talk.title == v_talk['title'],
                    models.Talk.start == v_talk['start'],
                )
            )

        if existing:
            existing.title = v_talk['title']
            existing.room = resolve_import_room(v_talk['room'])
            existing.start = v_talk['start']
            existing.end = v_talk['end']
            if v_talk.get('has_speaker_field'):
                existing.speaker_emails = v_talk['speaker_emails']
            if ext_id and not existing.external_id:
                existing.external_id = ext_id
            imported_count += 1
            continue

        talk = models.Talk(
            event_id=event.id,
            external_id=ext_id,
            title=v_talk['title'],
            room=resolve_import_room(v_talk['room']),
            start=v_talk['start'],
            end=v_talk['end'],
            speaker_emails=v_talk.get('speaker_emails') or [],
            status=TalkStatus.WAITING_FILES,
        )
        db.add(talk)
        imported_count += 1

    db.commit()
    return {
        'status': 'ok',
        'event_id': event.id,
        'event_name': event.name,
        'imported_count': imported_count,
        'source': event.source,
        'external_id': event.external_id,
    }


@router.post(
    '/{talk_identifier}/sso-token',
    response_model=schemas.SSOTokenResponse,
    status_code=HTTPStatus.OK,
)
def create_talk_sso_token(
    talk_identifier: str,
    client: Annotated[models.Client, Depends(get_client)],
    db: Annotated[Session, Depends(get_db)],
    payload: schemas.TalkSSOTokenRequest | None = None,
) -> SSOTokenResponse:
    """
    Issues a short-lived, talk-scoped SSO token carrying role=speaker.
    Resolves talk by integer ID or external_id.
    Requires caller to be authenticated via X-API-Key only.
    """
    target_event_id = (
        payload.event_id if payload and payload.event_id is not None else None
    )

    talk = None
    if talk_identifier.isdigit():
        talk = db.scalar(
            select(models.Talk).where(models.Talk.id == int(talk_identifier))
        )
    if not talk:
        talk_filters = [models.Talk.external_id == talk_identifier]
        resolved_event_id: int | None = None
        if target_event_id is not None:
            target_str = str(target_event_id).strip()
            # Match by Event.external_id first to prevent numeric external IDs from clashing with internal PKs
            event_match = db.scalar(
                select(models.Event).where(models.Event.external_id == target_str)
            )
            if event_match:
                resolved_event_id = event_match.id
            elif target_str.isdigit():
                resolved_event_id = int(target_str)

        if not client.is_platform and client.event_ids:
            if resolved_event_id is not None:
                if resolved_event_id in client.event_ids:
                    talk_filters.append(models.Talk.event_id == resolved_event_id)
                else:
                    talk_filters.append(models.Talk.event_id.in_(client.event_ids))
            else:
                talk_filters.append(models.Talk.event_id.in_(client.event_ids))
        elif resolved_event_id is not None:
            talk_filters.append(models.Talk.event_id == resolved_event_id)

        talk = db.scalar(select(models.Talk).where(*talk_filters))
    if not talk:
        raise HTTPException(
            status_code=HTTPStatus.NOT_FOUND,
            detail='Talk not found',
        )
    if not client.is_platform and talk.event_id not in (client.event_ids or []):
        raise HTTPException(
            status_code=HTTPStatus.FORBIDDEN,
            detail='Client is not authorized to mint an SSO token for this talk',
        )

    target_email = (
        (payload.email.strip() or None) if payload and payload.email else None
    )
    if target_email and not talk.has_speaker_email(target_email):
        raise HTTPException(
            status_code=HTTPStatus.FORBIDDEN,
            detail='Speaker email is not assigned to this talk',
        )
    target_display_name = payload.display_name if payload else None

    if payload and payload.expires_in_seconds is not None:
        expires_in = payload.expires_in_seconds
    elif talk.event and talk.event.speaker_magic_link_expire_hours is not None:
        expires_in = talk.event.speaker_magic_link_expire_hours * 3600
    else:
        global_hours = get_setting(
            'speaker_magic_link_expire_hours',
            default=settings.speaker_magic_link_expire_hours,
            db=db,
        )
        expires_in = int(global_hours) * 3600

    token = create_sso_token(
        scope_type=SSOScopeType.TALK,
        scope_id=talk.id,
        role=AuthRole.SPEAKER,
        expires_in_seconds=expires_in,
        email=target_email,
        display_name=target_display_name,
    )
    return schemas.SSOTokenResponse(
        token=token,
        token_type='bearer',
        scope_type=SSOScopeType.TALK,
        scope_id=talk.id,
        role=AuthRole.SPEAKER,
        expires_in_seconds=expires_in,
        url=f'/studio/talks/{talk.id}?sso_token={token}',
    )


@router.post(
    '/room/attach-recording',
    response_model=schemas.RoomRecordingAttachResponse,
    status_code=HTTPStatus.OK,
)
async def attach_room_recording(
    user: Annotated[CurrentUser, Depends(require_role(AuthRole.ORGANIZER))],
    db: Annotated[Session, Depends(get_db)],
    storage: Annotated[StorageBackend, Depends(get_storage_backend)],
    room: Annotated[str, Form()],
    event_id: Annotated[int | None, Form()] = None,
    file: Annotated[UploadFile | None, File()] = None,
    video_url: Annotated[str | None, Form()] = None,
    relative_key: Annotated[str | None, Form()] = None,
    source_path: Annotated[str | None, Form()] = None,
    recording_start: Annotated[datetime | None, Form()] = None,
    target_date: Annotated[date | None, Form()] = None,
) -> RoomRecordingAttachResponse:
    """Attach a continuous room recording to scheduled sessions in that room.

    If target_date is specified, only sessions on that date are attached.
    For rooms spanning multiple scheduled days, target_date is required.
    """
    if not room.strip():
        raise HTTPException(
            status_code=HTTPStatus.BAD_REQUEST,
            detail='Room name is required',
        )
    room = room.strip()

    # Resolve and authorize event
    if event_id is not None:
        check_event_access(event_id, user, db)
    else:
        stmt = (
            select(models.Event)
            .join(models.Talk, models.Talk.event_id == models.Event.id)
            .where(models.Talk.room == room)
            .distinct()
        )
        if user.is_platform or user.is_human_admin:
            pass
        elif user.source in (AuthSource.API_KEY, AuthSource.SSO):
            stmt = stmt.where(models.Event.id.in_(user.event_ids))
        elif user.role != AuthRole.ADMIN:
            stmt = stmt.where(models.Event.created_by_user_id == user.user_id)

        matching_events = list(db.scalars(stmt))
        if not matching_events:
            raise HTTPException(
                status_code=HTTPStatus.NOT_FOUND,
                detail=f"No accessible event found with room '{room}'",
            )
        if len(matching_events) > 1:
            raise HTTPException(
                status_code=HTTPStatus.BAD_REQUEST,
                detail=f"Multiple events found with room '{room}'. Please specify event_id.",
            )
        event_id = matching_events[0].id

    # Query talks in this room and event
    event = db.get(models.Event, event_id)
    if event is None:
        raise HTTPException(
            status_code=HTTPStatus.NOT_FOUND,
            detail=f'Event {event_id} not found',
        )
    tz = event.event_tz

    all_room_talks = list(
        db.scalars(
            select(models.Talk)
            .where(models.Talk.event_id == event_id, models.Talk.room == room)
            .order_by(models.Talk.start)
        )
    )
    if not all_room_talks:
        raise HTTPException(
            status_code=HTTPStatus.NOT_FOUND,
            detail=f"No talks found in room '{room}' for event {event_id}",
        )

    distinct_days = sorted({_talk_local_date(t, tz) for t in all_room_talks})
    if target_date is not None:
        eligible_talks = [
            t
            for t in all_room_talks
            if _talk_local_date(t, tz) == target_date
            and t.status
            in (
                TalkStatus.WAITING_FILES,
                TalkStatus.DETECTING,
                TalkStatus.BROKEN,
            )
        ]
        if not eligible_talks:
            day_talks = [
                t for t in all_room_talks if _talk_local_date(t, tz) == target_date
            ]
            if not day_talks:
                raise HTTPException(
                    status_code=HTTPStatus.NOT_FOUND,
                    detail=f"No talks found in room '{room}' on {target_date.isoformat()}",
                )
            raise HTTPException(
                status_code=HTTPStatus.CONFLICT,
                detail=f"No talks in room '{room}' on {target_date.isoformat()} are currently waiting for files (sessions may already be in review or published)",
            )
    else:
        if len(distinct_days) > 1:
            raise HTTPException(
                status_code=HTTPStatus.BAD_REQUEST,
                detail=f"Room '{room}' spans {len(distinct_days)} days ({distinct_days[0].isoformat()} to {distinct_days[-1].isoformat()}). Please specify a target day to attach recording.",
            )
        eligible_talks = [
            t
            for t in all_room_talks
            if t.status
            in (
                TalkStatus.WAITING_FILES,
                TalkStatus.DETECTING,
                TalkStatus.BROKEN,
            )
        ]
        if not eligible_talks:
            raise HTTPException(
                status_code=HTTPStatus.CONFLICT,
                detail=f"No talks in room '{room}' are currently waiting for files (sessions may already be in review or published)",
            )

    # Validate recording source
    has_file = bool(file and file.filename)
    has_url = bool(video_url and str(video_url).strip())
    has_path = bool(relative_key or source_path)

    sources_count = sum([has_file, has_url, has_path])
    if sources_count == 0:
        raise HTTPException(
            status_code=HTTPStatus.BAD_REQUEST,
            detail='Either video_url, a video file upload, or relative_key/source_path must be provided',
        )
    if sources_count > 1:
        raise HTTPException(
            status_code=HTTPStatus.BAD_REQUEST,
            detail='Provide only one recording source (video_url, video file upload, or relative_key/source_path)',
        )

    if has_url:
        clean_url = str(video_url).strip()
        if not clean_url.startswith(('http://', 'https://')):
            raise HTTPException(
                status_code=HTTPStatus.BAD_REQUEST,
                detail='video_url must start with http:// or https://',
            )

        talk_ids = [t.id for t in eligible_talks]
        talks_to_cancel = [
            t.id for t in eligible_talks if t.status == TalkStatus.DETECTING
        ]
        for tid in talks_to_cancel:
            _cancel_talk_jobs(tid)

        prev_statuses = {t.id: t.status for t in eligible_talks}
        for talk in eligible_talks:
            talk.status = TalkStatus.DETECTING
        db.commit()

        rec_start_iso = recording_start.isoformat() if recording_start else None
        try:
            heavy_queue.enqueue(
                job_ingest_room_url,
                event_id,
                room,
                clean_url,
                recording_start_iso=rec_start_iso,
                talk_ids=talk_ids,
                job_timeout=3600,
            )
        except (OSError, RedisError, RuntimeError) as exc:
            logger.error('Failed to enqueue room URL ingest job: %s', exc)
            for talk in eligible_talks:
                talk.status = prev_statuses.get(talk.id, TalkStatus.WAITING_FILES)
            db.commit()
            raise HTTPException(
                status_code=HTTPStatus.SERVICE_UNAVAILABLE,
                detail='Background ingest queue is temporarily unavailable',
            ) from exc

        logger.info(
            "Queued URL room recording ingest for %d talks in room '%s' (event %d) from %s",
            len(talk_ids),
            room,
            event_id,
            clean_url,
        )

        return schemas.RoomRecordingAttachResponse(
            attached_count=len(talk_ids),
            room=room,
            event_id=event_id,
            talk_ids=talk_ids,
            recording_duration_seconds=None,
            target_date=target_date,
        )

    # Stage media
    staged_path: Path | None = None
    is_ephemeral_upload = False

    if file and file.filename:
        is_ephemeral_upload = True
        ext = Path(file.filename).suffix or '.mp4'
        staged_path = get_upload_staging_dir() / f'room_upload_{uuid.uuid4().hex}{ext}'
        try:

            def _write_upload(staged: Path) -> None:
                # storage-boundary-exempt: upload staging
                with open(staged, 'wb') as f_out:
                    # storage-boundary-exempt: upload staging
                    shutil.copyfileobj(file.file, f_out)

            await anyio.to_thread.run_sync(_write_upload, staged_path)
        except Exception:
            # storage-boundary-exempt: upload staging cleanup
            staged_path.unlink(missing_ok=True)
            raise

        if staged_path.stat().st_size == 0:
            # storage-boundary-exempt: upload staging cleanup
            staged_path.unlink(missing_ok=True)
            raise HTTPException(
                status_code=HTTPStatus.BAD_REQUEST,
                detail='Uploaded file is empty',
            )
    elif relative_key or source_path:
        target_path_str = source_path or relative_key
        if not target_path_str or '\x00' in target_path_str:
            raise HTTPException(
                status_code=HTTPStatus.BAD_REQUEST,
                detail='Invalid path string',
            )
        roots = [Path(r).resolve() for r in settings.ingest_roots]
        target_path = Path(target_path_str)
        resolved_path = None
        if source_path:
            if not target_path.is_absolute():
                raise HTTPException(
                    status_code=HTTPStatus.BAD_REQUEST,
                    detail='source_path must be absolute',
                )
            try:
                candidate = target_path.resolve(strict=True)
                for root in roots:
                    if candidate.is_relative_to(root):
                        resolved_path = candidate
                        break
            except OSError, RuntimeError:
                pass
        else:
            if target_path.is_absolute():
                raise HTTPException(
                    status_code=HTTPStatus.BAD_REQUEST,
                    detail='relative_key must be relative',
                )
            for root in roots:
                try:
                    candidate = (root / target_path).resolve(strict=True)
                    if candidate.is_relative_to(root):
                        resolved_path = candidate
                        break
                except OSError, RuntimeError:
                    pass

        if not resolved_path or not resolved_path.is_file():
            raise HTTPException(
                status_code=HTTPStatus.NOT_FOUND,
                detail='Ingest file not found or path rejected outside ingest roots',
            )
        staged_path = resolved_path
    else:
        raise HTTPException(
            status_code=HTTPStatus.BAD_REQUEST,
            detail='Either a video file upload or relative_key/source_path must be provided',
        )

    # Validate media file & probe duration
    try:

        def _probe_media(p: Path) -> tuple[float | None, str | None]:
            validate_media_file(p)
            with av.open(str(p)) as container:
                dur = container_duration_seconds(container)
                c_time = container.metadata.get('creation_time')
                if not c_time and container.streams.video:
                    c_time = container.streams.video[0].metadata.get('creation_time')
                return dur, c_time

        duration, creation_time_str = await anyio.to_thread.run_sync(
            _probe_media, staged_path
        )
    except IngestPathRejectedError as exc:
        if is_ephemeral_upload:
            # storage-boundary-exempt: upload staging cleanup
            staged_path.unlink(missing_ok=True)
        raise HTTPException(
            status_code=HTTPStatus.BAD_REQUEST,
            detail=str(exc),
        ) from exc
    except Exception as exc:
        if is_ephemeral_upload:
            # storage-boundary-exempt: upload staging cleanup
            staged_path.unlink(missing_ok=True)
        raise HTTPException(
            status_code=HTTPStatus.BAD_REQUEST,
            detail=f'Failed to inspect media file: {exc}',
        ) from exc

    if duration is None or duration <= 0:
        if is_ephemeral_upload:
            # storage-boundary-exempt: upload staging cleanup
            staged_path.unlink(missing_ok=True)
        raise HTTPException(
            status_code=HTTPStatus.BAD_REQUEST,
            detail='Could not determine video duration from file',
        )

    # Storage space check
    file_size = staged_path.stat().st_size
    required_bytes = int(
        (
            Decimal(file_size) * Decimal(str(settings.disk_guard_multiplier))
        ).to_integral_value(rounding=ROUND_CEILING)
    )
    available_bytes = storage.free_bytes()
    if available_bytes < required_bytes:
        if is_ephemeral_upload:
            # storage-boundary-exempt: upload staging cleanup
            staged_path.unlink(missing_ok=True)
        raise HTTPException(
            status_code=HTTPStatus.INSUFFICIENT_STORAGE,
            detail=f'Insufficient storage: required {required_bytes} bytes, but only {available_bytes} bytes available',
        )

    # Filter talks by schedule window if recording_start is specified
    rec_start = recording_start
    if rec_start is None and creation_time_str:
        try:
            parsed_dt = datetime.fromisoformat(creation_time_str)
            if parsed_dt.tzinfo is None:
                parsed_dt = parsed_dt.replace(tzinfo=UTC)
            cand_end = parsed_dt + timedelta(seconds=duration)
            if any(
                (t.start.replace(tzinfo=UTC) if t.start.tzinfo is None else t.start)
                < cand_end
                and (t.end.replace(tzinfo=UTC) if t.end.tzinfo is None else t.end)
                > parsed_dt
                for t in eligible_talks
            ):
                rec_start = parsed_dt
        except ValueError, TypeError:
            pass

    if rec_start is None:
        rec_start = min(
            t.start.replace(tzinfo=UTC) if t.start.tzinfo is None else t.start
            for t in eligible_talks
        )

    if rec_start.tzinfo is None:
        rec_start = rec_start.replace(tzinfo=UTC)

    rec_end = rec_start + timedelta(seconds=duration)
    matched_talks = [
        t
        for t in eligible_talks
        if (t.start.replace(tzinfo=UTC) if t.start.tzinfo is None else t.start)
        < rec_end
        and (t.end.replace(tzinfo=UTC) if t.end.tzinfo is None else t.end) > rec_start
    ]
    if not matched_talks:
        if is_ephemeral_upload:
            # storage-boundary-exempt: upload staging cleanup
            staged_path.unlink(missing_ok=True)
        raise HTTPException(
            status_code=HTTPStatus.BAD_REQUEST,
            detail=f"No scheduled talks in room '{room}' match recording window ({rec_start} to {rec_end})",
        )

    # Zero-copy stage into each talk's storage & advance state
    talk_ids = []
    staged_keys = []
    replaced_backups: dict[str, str] = {}
    talks_to_cancel = [t.id for t in matched_talks if t.status == TalkStatus.DETECTING]

    # Cancel previous detection jobs before modifying or overwriting storage assets
    for tid in talks_to_cancel:
        _cancel_talk_jobs(tid)

    try:
        for talk in matched_talks:
            raw_key = f'{talk.id}/raw/raw.mp4'
            if storage.exists(raw_key):
                backup_key = f'{raw_key}.orig_{uuid.uuid4().hex}'
                await anyio.to_thread.run_sync(
                    storage.link_or_copy, backup_key, storage.get(raw_key)
                )
                replaced_backups[raw_key] = backup_key

            await anyio.to_thread.run_sync(storage.link_or_copy, raw_key, staged_path)
            staged_keys.append(raw_key)

            talk.status = TalkStatus.DETECTING
            talk.raw_duration_seconds = duration

            talk_start_utc = (
                talk.start.replace(tzinfo=UTC)
                if talk.start.tzinfo is None
                else talk.start
            )
            talk_end_utc = (
                talk.end.replace(tzinfo=UTC) if talk.end.tzinfo is None else talk.end
            )
            offset_start = max(0.0, (talk_start_utc - rec_start).total_seconds())
            offset_end = min(duration, (talk_end_utc - rec_start).total_seconds())
            if offset_end > offset_start:
                talk.cut_start = offset_start
                talk.cut_end = offset_end
                talk.cut_segments = [{'start': offset_start, 'end': offset_end}]
            else:
                talk.cut_start = None
                talk.cut_end = None
                talk.cut_segments = None
            talk.cut_by_email = None
            talk.cut_at = None

            talk_ids.append(talk.id)

        db.commit()

        # Success: clean up temporary backup files
        for b_key in replaced_backups.values():
            try:
                storage.delete(b_key)
            except (OSError, ValueError) as exc:
                logger.debug('Failed removing backup %s: %s', b_key, exc)
    except Exception:
        db.rollback()
        for key in staged_keys:
            if key in replaced_backups:
                b_key = replaced_backups[key]
                try:
                    await anyio.to_thread.run_sync(
                        storage.link_or_copy, key, storage.get(b_key)
                    )
                    storage.delete(b_key)
                except (OSError, ValueError, TypeError) as exc:
                    logger.debug(
                        'Failed restoring %s from backup %s: %s', key, b_key, exc
                    )
            else:
                try:
                    storage.delete(key)
                except (OSError, ValueError) as exc:
                    logger.debug('Failed cleaning up staged key %s: %s', key, exc)

        for raw_k, b_key in replaced_backups.items():
            if raw_k not in staged_keys:
                try:
                    storage.delete(b_key)
                except (OSError, ValueError) as exc:
                    logger.debug('Failed deleting dangling backup %s: %s', b_key, exc)
        raise
    finally:
        if is_ephemeral_upload:
            # storage-boundary-exempt: upload staging cleanup
            staged_path.unlink(missing_ok=True)

    # Enqueue detection jobs on the light queue
    for index, tid in enumerate(talk_ids):
        try:
            light_queue.enqueue(
                job_detect,
                tid,
                f'{tid}/raw/raw.mp4',
                rec_start,
                tolerance_seconds=float('inf'),
                is_room_recording=True,
                job_timeout=STAGE_CONFIG[JobKind.DETECT]['job_timeout'],
            )
        except (OSError, RedisError, RuntimeError) as exc:
            for failed_tid in talk_ids[index:]:
                failed_talk = db.get(models.Talk, failed_tid)
                if failed_talk and failed_talk.status == TalkStatus.DETECTING:
                    advance(failed_talk, TalkStatus.BROKEN)
            db.commit()
            logger.exception('Failed to enqueue detection jobs')
            raise HTTPException(
                status_code=HTTPStatus.SERVICE_UNAVAILABLE,
                detail='Detection queue is unavailable',
            ) from exc

    logger.info(
        "Attached room recording to %d talks in room '%s' (event %d): %s",
        len(talk_ids),
        room,
        event_id,
        talk_ids,
    )

    return schemas.RoomRecordingAttachResponse(
        attached_count=len(talk_ids),
        room=room,
        event_id=event_id,
        talk_ids=talk_ids,
        recording_duration_seconds=duration,
        target_date=target_date,
    )
