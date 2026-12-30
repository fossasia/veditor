"""Background tasks and RQ job functions for VEditor pipeline.

This module houses stage wrapper functions dispatched via RQ.
Worker processes eagerly import this module at boot to avoid per-job import overhead.
"""

from __future__ import annotations

import hashlib
import hmac
import http.client
import json
import logging
import re
import shutil
import tempfile
import time
import traceback
import urllib.error
import urllib.parse
import urllib.request
import uuid
from datetime import UTC, date, datetime, timedelta
from decimal import ROUND_CEILING, Decimal
from email.message import Message
from pathlib import Path
from typing import IO, Any, TypedDict
from urllib.request import OpenerDirector, Request

import av
from sqlalchemy import select, update
from sqlalchemy.exc import SQLAlchemyError

from . import email as app_email
from .config import PREVIEW_PRESETS, get_setting, settings
from .consts import (
    AuthRole,
    JobKind,
    JobStatus,
    RecordingStatus,
    SSOScopeType,
    TalkStatus,
)
from .db import new_session
from .ingest import (
    InsufficientStorageError,
    download_media_url,
    get_upload_staging_dir,
    validate_media_file,
)
from .models import Event, Job, RoomRecording, Talk, User
from .pipeline.concat import concat, concat_segments
from .pipeline.cut import CutStrategy, cut
from .pipeline.detect import (
    DETECT_DURATION_TOLERANCE_SECONDS,
    MAX_UNSCHEDULED_DURATION_SECONDS,
    compute_max_allowed_duration,
    compute_talk_cut_bounds,
    container_creation_time,
    container_duration_seconds,
    detect,
    resolve_recording_start,
)
from .pipeline.intro import generate_intro_clip
from .pipeline.loudness import DEFAULT_TARGET_LUFS, normalize
from .pipeline.outro import generate_outro_clip
from .pipeline.preview import generate_preview
from .pipeline.publish import publish
from .pipeline.transcode import (
    # PRESET_4K_MASTER,
    PRESET_480P,
    PRESET_720P,
    PRESET_1080P_DEFAULT,
    PRESET_1440P,
    transcode,
)
from .pipeline.waveform import extract_waveform_peaks
from .queue import heavy_queue, light_queue
from .retention import (
    enqueue_retention_sweep,  # noqa: F401
    register_periodic_retention_sweep,  # noqa: F401
    run_retention_sweep,  # noqa: F401
)
from .schemas import MAX_CUT_SEGMENTS
from .security import create_password_reset_token, create_sso_token
from .states import advance
from .storage import (
    StorageBackend,
    StorageKeyNotFoundError,
    cleanup_bumpers,
    cleanup_intermediates,
    get_storage_backend,
)
from .url_safety import DNSResolutionError, validate_public_http_url


TRANSCODE_PRESETS = {
    '480p': PRESET_480P,
    '720p': PRESET_720P,
    '1080p_default': PRESET_1080P_DEFAULT,
    '1440p': PRESET_1440P,
    # "4k_master": PRESET_4K_MASTER,
}


logger = logging.getLogger(__name__)


class StageConfig(TypedDict):
    """Queue and timeout settings applied when a pipeline stage is enqueued."""

    queue: str
    job_timeout: int


STAGE_CONFIG: dict[JobKind, StageConfig] = {
    JobKind.INGEST: {'queue': 'light', 'job_timeout': 14400},
    JobKind.DETECT: {'queue': 'light', 'job_timeout': 300},
    JobKind.CUT: {'queue': 'light', 'job_timeout': 900},
    JobKind.INTRO: {'queue': 'light', 'job_timeout': 300},
    JobKind.OUTRO: {'queue': 'light', 'job_timeout': 300},
    JobKind.CONCAT: {'queue': 'light', 'job_timeout': 1800},
    JobKind.PREVIEW: {'queue': 'light', 'job_timeout': 1800},
    JobKind.LOUDNESS: {'queue': 'light', 'job_timeout': 900},
    JobKind.TRANSCODE: {'queue': 'heavy', 'job_timeout': 14400},
    JobKind.PUBLISH: {'queue': 'light', 'job_timeout': 300},
}


def _cache_waveform(storage: StorageBackend, media_key: str, media_path: Path) -> None:
    """Generate waveform data before a newly created media asset is exposed."""
    try:
        storage.put(
            f'{media_key}.waveform.json',
            json.dumps({'peaks': extract_waveform_peaks(media_path)}).encode('utf-8'),
        )
    except (OSError, ValueError, RuntimeError) as exc:
        logger.warning('Failed to generate waveform for %s: %s', media_key, exc)


def _handle_failure(
    talk_id: int, job_id: int | None, exc: Exception, storage: StorageBackend
) -> None:
    log_text = traceback.format_exc()
    log_key = f'{talk_id}/logs/job_{job_id if job_id is not None else "unknown"}.log'
    try:
        storage.put(log_key, log_text.encode('utf-8'))
    except (OSError, ValueError, TypeError) as log_err:
        logger.warning('Failed to persist job log to storage: %s', log_err)

    with new_session() as db:
        if job_id is not None:
            job = db.get(Job, job_id)
            if not job:
                return
            job.status = JobStatus.FAILED
            job.log_path = log_key
            job.updated_at = datetime.now(UTC)
        talk = db.get(Talk, talk_id)
        if talk and talk.status not in (
            TalkStatus.WAITING_FILES,
            TalkStatus.BROKEN,
            TalkStatus.DONE,
            TalkStatus.REJECTED,
        ):
            advance(talk, TalkStatus.BROKEN)
        db.commit()


def _get_scratch_dir(storage: StorageBackend) -> Path | None:
    try:
        d = storage.get_temp_dir()
        if isinstance(d, Path) and d.is_dir():
            return d
    except AttributeError, TypeError, OSError:
        pass
    return None


def job_ingest(
    talk_id: int,
    staged_path: str,
    raw_key: str | None = None,
    recording_start: datetime | None = None,
) -> None:
    raw_key = raw_key or f'{talk_id}/raw/raw.mp4'
    job_id = None
    storage = get_storage_backend()
    staged = Path(staged_path)
    claimed = False
    try:
        with new_session() as db:
            talk = db.get(Talk, talk_id)
            if not talk or talk.status != TalkStatus.WAITING_FILES:
                logger.info(
                    'Talk %s ingest job was aborted or state changed prior to start; discarding',
                    talk_id,
                )
                return

            # Atomically claim the talk by transitioning from waiting_for_files to detecting
            claimed_id = db.execute(
                update(Talk)
                .where(Talk.id == talk_id, Talk.status == TalkStatus.WAITING_FILES)
                .values(status=TalkStatus.DETECTING)
                .returning(Talk.id)
            ).scalar_one_or_none()
            if claimed_id is None:
                logger.info(
                    'Talk %s was already claimed by another ingest job; discarding',
                    talk_id,
                )
                return

            new_job = Job(
                talk_id=talk_id,
                kind=JobKind.INGEST,
                status=JobStatus.RUNNING,
                started_at=datetime.now(UTC),
                updated_at=datetime.now(UTC),
            )
            db.add(new_job)
            db.commit()
            db.refresh(new_job)
            job_id = new_job.id
            claimed = True

        if not staged.is_file():
            raise FileNotFoundError(f'Staged upload file not found: {staged_path}')

        # In-worker PyAV container & stream inspection
        validate_media_file(staged)

        # Persist to destination storage backend
        storage.put(raw_key, staged)

        with new_session() as db:
            talk = db.get(Talk, talk_id)
            job = db.get(Job, job_id)
            if not talk or not job or talk.status != TalkStatus.DETECTING:
                logger.info(
                    'Talk %s ingest job %s was aborted or state changed; discarding',
                    talk_id,
                    job_id,
                )
                if job:
                    job.status = JobStatus.CANCELLED
                    job.updated_at = datetime.now(UTC)
                    db.commit()
                return

            job.status = JobStatus.DONE
            job.updated_at = datetime.now(UTC)
            db.commit()

        light_queue.enqueue(
            job_detect,
            talk_id,
            raw_key,
            recording_start,
            job_timeout=STAGE_CONFIG[JobKind.DETECT]['job_timeout'],
        )
    except Exception as exc:
        if claimed:
            with new_session() as db:
                talk = db.get(Talk, talk_id)
                if talk and talk.status == TalkStatus.DETECTING:
                    talk.status = TalkStatus.WAITING_FILES
                    db.commit()
            _handle_failure(talk_id, job_id, exc, storage)
        raise
    finally:
        # storage-boundary-exempt: upload staging cleanup
        staged.unlink(missing_ok=True)


def cleanup_staged_backups(
    storage: StorageBackend, replaced_backups: dict[str, str]
) -> None:
    """Remove temporary pre-overwrite backups after a successful commit."""
    for b_key in replaced_backups.values():
        try:
            storage.delete(b_key)
        except (OSError, ValueError) as exc:
            logger.debug('Failed removing backup %s: %s', b_key, exc)


def restore_staged_media(
    storage: StorageBackend,
    staged_keys: list[str],
    replaced_backups: dict[str, str],
    *,
    extra_delete_keys: tuple[str, ...] = (),
) -> None:
    """Restore backed-up raw files and delete newly staged keys on failure."""
    for key in staged_keys:
        if key in replaced_backups:
            b_key = replaced_backups[key]
            try:
                storage.link_or_copy(key, storage.get(b_key))
                storage.delete(b_key)
            except (OSError, ValueError, TypeError) as exc:
                logger.debug('Failed restoring %s from backup %s: %s', key, b_key, exc)
        else:
            try:
                storage.delete(key)
            except (OSError, ValueError) as exc:
                logger.debug('Failed deleting staged key %s: %s', key, exc)

    for key in extra_delete_keys:
        try:
            storage.delete(key)
        except (OSError, ValueError) as exc:
            logger.debug('Failed deleting staged key %s: %s', key, exc)

    for raw_k, b_key in replaced_backups.items():
        if raw_k not in staged_keys:
            try:
                storage.delete(b_key)
            except (OSError, ValueError) as exc:
                logger.debug('Failed deleting dangling backup %s: %s', b_key, exc)


def job_ingest_room_url(
    event_id: int,
    room: str,
    video_url: str,
    recording_start_iso: str | None = None,
    talk_ids: list[int] | None = None,
    recording_id: int | None = None,
    stage_only: bool = False,
    target_date: date | str | None = None,
) -> None:
    """Download a room recording directly from a video URL or cloud storage link,

    validate and probe duration, and attach to matching talks in the room.
    """

    storage = get_storage_backend()
    staged_target = get_upload_staging_dir() / f'room_url_{uuid.uuid4().hex}.mp4'
    staged_path: Path | None = None
    job_ids: dict[int, int] = {}
    enqueued_talk_ids: set[int] = set()
    parsed_target_date = (
        date.fromisoformat(target_date) if isinstance(target_date, str) else target_date
    )
    recording_start: datetime | None = None
    if recording_start_iso:
        try:
            recording_start = datetime.fromisoformat(recording_start_iso)
        except ValueError, TypeError:
            pass
    try:
        # Create ingest jobs for tracked talks so status and progress are recorded
        if not stage_only:
            with new_session() as db:
                stmt = select(Talk).where(Talk.event_id == event_id, Talk.room == room)
                if talk_ids:
                    stmt = stmt.where(Talk.id.in_(talk_ids))
                room_talks = db.scalars(stmt.order_by(Talk.start)).all()
                for talk in room_talks:
                    if talk.status in (
                        TalkStatus.WAITING_FILES,
                        TalkStatus.DETECTING,
                        TalkStatus.BROKEN,
                    ):
                        new_job = Job(
                            talk_id=talk.id,
                            kind=JobKind.INGEST,
                            status=JobStatus.RUNNING,
                            started_at=datetime.now(UTC),
                            updated_at=datetime.now(UTC),
                        )
                        db.add(new_job)
                        talk.status = TalkStatus.DETECTING
                        db.flush()
                        job_ids[talk.id] = new_job.id
                db.commit()

        # Download media directly from URL
        staged_path = download_media_url(video_url, staged_target)

        # Validate media & probe duration
        validate_media_file(staged_path)
        with av.open(str(staged_path)) as container:
            duration = container_duration_seconds(container)
            creation_time = container_creation_time(container)

        if duration is None or duration <= 0:
            raise ValueError('Could not determine video duration from downloaded URL')

        # Storage space check
        file_size = staged_path.stat().st_size
        required_bytes = int(
            (
                Decimal(file_size) * Decimal(str(settings.disk_guard_multiplier))
            ).to_integral_value(rounding=ROUND_CEILING)
        )
        available_bytes = storage.free_bytes()
        if available_bytes < required_bytes:
            raise InsufficientStorageError(required_bytes, available_bytes)

        if stage_only:
            with new_session() as db:
                rec_written_key: str | None = None
                committed = False
                try:
                    rec = db.get(RoomRecording, recording_id) if recording_id else None
                    if rec and isinstance(rec, RoomRecording):
                        event = db.get(Event, event_id)
                        room_talks = db.scalars(
                            select(Talk)
                            .where(
                                Talk.event_id == event_id,
                                Talk.room == room,
                                Talk.status.in_(
                                    (
                                        TalkStatus.WAITING_FILES,
                                        TalkStatus.DETECTING,
                                        TalkStatus.BROKEN,
                                    )
                                ),
                            )
                            .order_by(Talk.start)
                        ).all()
                        rec_start = resolve_recording_start(
                            room_talks,
                            duration,
                            explicit_start=recording_start,
                            creation_time=creation_time,
                            target_date=parsed_target_date or rec.target_date,
                            event_tz=event.event_tz if event else UTC,
                        )
                        rec.duration_seconds = duration
                        if rec.recording_start is None and rec_start:
                            rec.recording_start = rec_start
                        # A reviewer may have rejected or attached the recording while
                        # the download was running. Never overwrite that decision.
                        if rec.status != RecordingStatus.PENDING_ANALYSIS:
                            db.commit()
                            committed = True
                            return
                        rec.status = RecordingStatus.READY
                        if parsed_target_date:
                            rec.target_date = parsed_target_date
                        rec.storage_key = f'recordings/{rec.id}/recording.mp4'
                        storage.link_or_copy(rec.storage_key, staged_path)
                        rec_written_key = rec.storage_key
                    db.commit()
                    committed = True
                finally:
                    if not committed:
                        db.rollback()
                        if rec_written_key:
                            try:
                                storage.delete(rec_written_key)
                            except (OSError, ValueError) as exc:
                                logger.debug(
                                    'Failed deleting staged recording key %s: %s',
                                    rec_written_key,
                                    exc,
                                )
            return

        # Match talks with schedule window
        with new_session() as db:
            stmt = select(Talk).where(Talk.event_id == event_id, Talk.room == room)
            if talk_ids:
                stmt = stmt.where(Talk.id.in_(talk_ids))
            eligible_talks = [
                t
                for t in db.scalars(stmt.order_by(Talk.start)).all()
                if t.id in job_ids and t.status == TalkStatus.DETECTING
            ]
            if not eligible_talks:
                logger.warning(
                    "No eligible talks found in room '%s' for event %d", room, event_id
                )
                for jid in job_ids.values():
                    job = db.get(Job, jid)
                    if job:
                        job.status = JobStatus.CANCELLED
                        job.updated_at = datetime.now(UTC)
                for tid in job_ids:
                    db_talk = db.get(Talk, tid)
                    if db_talk and db_talk.status == TalkStatus.DETECTING:
                        db_talk.status = TalkStatus.WAITING_FILES
                if recording_id:
                    rec = db.get(RoomRecording, recording_id)
                    if rec and rec.status == RecordingStatus.PENDING_ANALYSIS:
                        rec.status = RecordingStatus.BROKEN
                db.commit()
                return

            event = db.get(Event, event_id)
            rec_start = resolve_recording_start(
                eligible_talks,
                duration,
                explicit_start=recording_start,
                creation_time=creation_time,
                target_date=parsed_target_date,
                event_tz=event.event_tz if event else UTC,
            )
            if rec_start is None:
                raise ValueError('Could not determine recording start time')

            rec_end = rec_start + timedelta(seconds=duration)
            matched_talks = [
                t
                for t in eligible_talks
                if (t.start.replace(tzinfo=UTC) if t.start.tzinfo is None else t.start)
                < rec_end
                and (t.end.replace(tzinfo=UTC) if t.end.tzinfo is None else t.end)
                > rec_start
            ]

            unmatched_talks = [t for t in eligible_talks if t not in matched_talks]
            for untalk in unmatched_talks:
                if untalk.id in job_ids:
                    job = db.get(Job, job_ids[untalk.id])
                    if job:
                        job.status = JobStatus.CANCELLED
                        job.updated_at = datetime.now(UTC)
                untalk.status = TalkStatus.WAITING_FILES

            rec = db.get(RoomRecording, recording_id) if recording_id else None
            staged_keys: list[str] = []
            replaced_backups: dict[str, str] = {}
            rec_written_key = None
            matched_ids: list[int] = []
            committed = False
            try:
                if rec and isinstance(rec, RoomRecording):
                    rec.duration_seconds = duration
                    if rec.recording_start is None and rec_start:
                        rec.recording_start = rec_start
                    if parsed_target_date:
                        rec.target_date = parsed_target_date
                    if rec.status == RecordingStatus.PENDING_ANALYSIS:
                        rec.status = RecordingStatus.READY
                    rec.storage_key = f'recordings/{rec.id}/recording.mp4'
                    storage.link_or_copy(rec.storage_key, staged_path)
                    rec_written_key = rec.storage_key

                for talk in matched_talks:
                    raw_key = f'{talk.id}/raw/raw.mp4'
                    if storage.exists(raw_key) is True:
                        backup_key = f'{raw_key}.orig_{uuid.uuid4().hex}'
                        storage.link_or_copy(backup_key, storage.get(raw_key))
                        replaced_backups[raw_key] = backup_key

                    storage.link_or_copy(raw_key, staged_path)
                    staged_keys.append(raw_key)
                    if rec and isinstance(rec, RoomRecording):
                        talk.room_recording_id = rec.id
                    talk.status = TalkStatus.DETECTING
                    talk.raw_duration_seconds = duration

                    talk.cut_start, talk.cut_end = compute_talk_cut_bounds(
                        talk.start, talk.end, rec_start, duration
                    )
                    talk.cut_segments = [{'start': talk.cut_start, 'end': talk.cut_end}]
                    talk.cut_by_email = None
                    talk.cut_at = None

                    if talk.id in job_ids:
                        job = db.get(Job, job_ids[talk.id])
                        if job:
                            job.status = JobStatus.DONE
                            job.updated_at = datetime.now(UTC)

                    matched_ids.append(talk.id)

                db.commit()
                committed = True
            finally:
                if not committed:
                    db.rollback()
                    restore_staged_media(
                        storage,
                        staged_keys,
                        replaced_backups,
                        extra_delete_keys=(rec_written_key,) if rec_written_key else (),
                    )

            cleanup_staged_backups(storage, replaced_backups)

        # Enqueue detection jobs
        for tid in matched_ids:
            light_queue.enqueue(
                job_detect,
                tid,
                f'{tid}/raw/raw.mp4',
                tolerance_seconds=float('inf'),
                job_timeout=STAGE_CONFIG[JobKind.DETECT]['job_timeout'],
            )
            enqueued_talk_ids.add(tid)

    except Exception:
        logger.exception(
            "Failed job_ingest_room_url for %s in room '%s'", video_url, room
        )
        with new_session() as db:
            for tid, jid in job_ids.items():
                if tid in enqueued_talk_ids:
                    continue
                job = db.get(Job, jid)
                if job:
                    job.status = JobStatus.FAILED
                    job.updated_at = datetime.now(UTC)
                db_talk = db.get(Talk, tid)
                if db_talk and db_talk.status == TalkStatus.DETECTING:
                    db_talk.status = TalkStatus.BROKEN
            if recording_id:
                rec = db.get(RoomRecording, recording_id)
                if rec and rec.status == RecordingStatus.PENDING_ANALYSIS:
                    rec.status = RecordingStatus.BROKEN
            db.commit()
        raise
    finally:
        if staged_path and staged_path.exists():
            # storage-boundary-exempt: upload staging cleanup
            staged_path.unlink(missing_ok=True)


def job_detect(
    talk_id: int,
    raw_key: str,
    recording_start: datetime | str | None = None,
    *,
    tolerance_seconds: float | None = None,
    is_room_recording: bool = False,
) -> None:
    job_id = None
    storage = get_storage_backend()
    try:
        with new_session() as db:
            talk = db.get(Talk, talk_id)
            if not talk or talk.status != TalkStatus.DETECTING:
                logger.info(
                    'Talk %s detect job was aborted or state changed prior to start; discarding',
                    talk_id,
                )
                return
            new_job = Job(
                talk_id=talk_id,
                kind=JobKind.DETECT,
                status=JobStatus.RUNNING,
                started_at=datetime.now(UTC),
                updated_at=datetime.now(UTC),
            )
            db.add(new_job)
            db.commit()
            db.refresh(new_job)
            job_id = new_job.id
            scheduled_start = talk.start
            scheduled_end = talk.end
            if tolerance_seconds is None:
                if is_room_recording:
                    tolerance_seconds = float('inf')
                else:
                    tolerance_seconds = float(
                        get_setting('detect_duration_tolerance_seconds', 300.0, db=db)
                    )

        # Omit parameter when default to preserve pipeline default and mock compatibility
        detect_kwargs: dict[str, Any] = (
            {'tolerance_seconds': tolerance_seconds}
            if tolerance_seconds != DETECT_DURATION_TOLERANCE_SECONDS
            else {}
        )
        if is_room_recording:
            detect_kwargs['is_room_recording'] = True
        raw_path = storage.get(raw_key)
        result = detect(
            raw_path,
            scheduled_start=scheduled_start,
            scheduled_end=scheduled_end,
            **detect_kwargs,
        )
        if not result.passed:
            is_duration_mismatch = (
                result.has_video
                and result.actual_duration_seconds > 0
                and 'duration' in (result.reason or '')
            )
            if is_duration_mismatch:
                if (
                    not is_room_recording
                    and scheduled_start is not None
                    and scheduled_end is not None
                ):
                    sched_dur = max(
                        0.0,
                        (scheduled_end - scheduled_start).total_seconds(),
                    )
                    max_allowed = compute_max_allowed_duration(sched_dur)
                    if result.actual_duration_seconds > max_allowed:
                        raise ValueError(
                            f'Recording duration ({result.actual_duration_seconds:.1f}s) significantly exceeds '
                            f'the scheduled session duration ({sched_dur:.1f}s, maximum allowed: {max_allowed:.1f}s). '
                            'If this is a multi-talk room recording, attach it as a Room Recording instead.'
                        )
                elif not is_room_recording and (
                    scheduled_start is None or scheduled_end is None
                ):
                    if (
                        result.actual_duration_seconds
                        > MAX_UNSCHEDULED_DURATION_SECONDS
                    ):
                        raise ValueError(
                            f'Recording duration ({result.actual_duration_seconds:.1f}s) exceeds the maximum allowed '
                            f'limit of 4 hours ({MAX_UNSCHEDULED_DURATION_SECONDS:.1f}s) for unscheduled talks.'
                        )

                logger.warning(
                    'Talk %s recording duration differs from schedule (%s); accepting valid media file',
                    talk_id,
                    result.reason,
                )
            else:
                raise ValueError(f'Detection failed: {result.reason}')

        with new_session() as db:
            talk = db.get(Talk, talk_id)
            job = db.get(Job, job_id)
            if not talk or not job or talk.status != TalkStatus.DETECTING:
                logger.info(
                    'Talk %s detect job %s was aborted or state changed; discarding',
                    talk_id,
                    job_id,
                )
                if job:
                    job.status = JobStatus.CANCELLED
                    job.updated_at = datetime.now(UTC)
                    db.commit()
                return
            talk.raw_duration_seconds = result.actual_duration_seconds

            # Clear stale cut bounds or segments if they exceed newly detected duration
            if result.actual_duration_seconds is not None and (
                (
                    talk.cut_end is not None
                    and talk.cut_end > result.actual_duration_seconds + 0.001
                )
                or (
                    talk.cut_start is not None
                    and talk.cut_start >= result.actual_duration_seconds
                )
                or (
                    talk.cut_segments
                    and any(
                        s.get('end', 0) > result.actual_duration_seconds + 0.001
                        for s in talk.cut_segments
                    )
                )
            ):
                talk.cut_start = None
                talk.cut_end = None
                talk.cut_segments = None
                talk.cut_by_email = None
                talk.cut_at = None
            # Seed cut bounds from schedule offsets when not already set by user.
            # ponytail: only seeds when both are None; user edits are always preserved.
            if (
                talk.cut_start is None
                and talk.cut_end is None
                and recording_start is not None
                and talk.start is not None
                and talk.end is not None
                and result.actual_duration_seconds
            ):
                if isinstance(recording_start, str):
                    recording_start = datetime.fromisoformat(recording_start)
                rec_s = (
                    recording_start
                    if recording_start.tzinfo is not None
                    else recording_start.replace(tzinfo=UTC)
                )
                t_start = (
                    talk.start
                    if talk.start.tzinfo is not None
                    else talk.start.replace(tzinfo=UTC)
                )
                t_end = (
                    talk.end
                    if talk.end.tzinfo is not None
                    else talk.end.replace(tzinfo=UTC)
                )
                offset_s = max(0.0, (t_start - rec_s).total_seconds())
                offset_e = min(
                    result.actual_duration_seconds,
                    (t_end - rec_s).total_seconds(),
                )
                if offset_e > offset_s:
                    talk.cut_start = offset_s
                    talk.cut_end = offset_e
                    talk.cut_segments = [{'start': offset_s, 'end': offset_e}]
                else:
                    talk.cut_start = None
                    talk.cut_end = None
                    talk.cut_segments = None

            advance(talk, TalkStatus.PENDING_APPROVAL)
            job.status = JobStatus.DONE
            job.updated_at = datetime.now(UTC)
            db.commit()
    except Exception as exc:
        _handle_failure(talk_id, job_id, exc, storage)
        raise


def job_cut(talk_id: int, raw_key: str, cut_key: str | None = None) -> None:
    cut_key = cut_key or f'{talk_id}/cut/cut.mp4'
    job_id = None
    storage = get_storage_backend()
    try:
        with new_session() as db:
            talk = db.get(Talk, talk_id)
            if not talk:
                raise ValueError(f'Talk {talk_id} not found')
            # Synchronize cut_segments with scalar bounds if missing, mismatched, or out of bounds
            segments = talk.cut_segments
            if not segments:
                if talk.cut_start is None or talk.cut_end is None:
                    raise ValueError(f'Talk {talk_id} has no cut bounds set')
                segments = [{'start': talk.cut_start, 'end': talk.cut_end}]
                talk.cut_segments = segments
            elif talk.cut_start is not None and talk.cut_end is not None:
                if (
                    abs(segments[0].get('start', -1) - talk.cut_start) > 0.001
                    or abs(segments[-1].get('end', -1) - talk.cut_end) > 0.001
                ):
                    segments = [{'start': talk.cut_start, 'end': talk.cut_end}]
                    talk.cut_segments = segments

            if any(
                s.get('start', 0) >= s.get('end', 0)
                or s.get('start', 0) < 0
                or (
                    talk.raw_duration_seconds is not None
                    and s.get('end', 0) > talk.raw_duration_seconds + 0.001
                )
                for s in segments
            ):
                raise ValueError(f'Talk {talk_id} has invalid cut segments: {segments}')

            if len(segments) > MAX_CUT_SEGMENTS:
                raise ValueError(
                    f'Talk {talk_id} has {len(segments)} cut segments, exceeding maximum allowed {MAX_CUT_SEGMENTS}'
                )
            new_job = Job(
                talk_id=talk_id,
                kind=JobKind.CUT,
                status=JobStatus.RUNNING,
                started_at=datetime.now(UTC),
                updated_at=datetime.now(UTC),
            )
            db.add(new_job)
            db.commit()
            db.refresh(new_job)
            job_id = new_job.id

        raw_path = storage.get(raw_key)

        with tempfile.TemporaryDirectory(dir=_get_scratch_dir(storage)) as tmpdir:
            tmp_out = Path(tmpdir) / 'cut.mp4'
            cut_kwargs: dict[str, Any] = (
                {'threads': settings.encoder_threads}
                if settings.encoder_threads is not None
                else {}
            )
            if len(segments) == 1:
                cut_strategy = cut(
                    raw_path,
                    tmp_out,
                    segments[0]['start'],
                    segments[0]['end'],
                    **cut_kwargs,
                )
                strat_label = (
                    cut_strategy.value
                    if isinstance(cut_strategy, CutStrategy)
                    else str(cut_strategy)
                )
                logger.info(
                    "Talk %s cut complete using strategy '%s' (bounds: %.2fs - %.2fs)",
                    talk_id,
                    strat_label,
                    segments[0]['start'],
                    segments[0]['end'],
                )
            else:
                seg_paths = []
                for idx, seg in enumerate(segments):
                    seg_p = Path(tmpdir) / f'seg_{idx}.mp4'
                    cut(
                        raw_path,
                        seg_p,
                        seg['start'],
                        seg['end'],
                        frame_accurate_fallback=True,
                        **cut_kwargs,
                    )
                    seg_paths.append(seg_p)
                concat_segments(seg_paths, tmp_out, **cut_kwargs)
                logger.info(
                    'Talk %s multi-segment cut complete (%s segments, total duration: %.2fs)',
                    talk_id,
                    len(segments),
                    sum(s['end'] - s['start'] for s in segments),
                )
            # Precompute waveform and stage cut file before acquiring talk lock
            try:
                waveform_bytes = json.dumps(
                    {'peaks': extract_waveform_peaks(tmp_out)}
                ).encode('utf-8')
            except Exception as exc:  # noqa: BLE001
                logger.warning(
                    'Failed to precompute waveform cache for talk %s: %s',
                    talk_id,
                    exc,
                )
                waveform_bytes = None

            staging_cut_key = f'{talk_id}/cut/.staging_{uuid.uuid4().hex}.mp4'
            storage.put(staging_cut_key, tmp_out)

            with new_session() as db:
                talk = db.scalar(
                    select(Talk).where(Talk.id == talk_id).with_for_update()
                )
                job = db.get(Job, job_id) if job_id is not None else None
                newer_cut_job = None
                if job_id is not None:
                    job_res = db.scalar(
                        select(Job).where(
                            Job.talk_id == talk_id,
                            Job.kind.in_([JobKind.CUT, 'cut_multi']),
                            Job.id > job_id,
                        )
                    )
                    if job_res is not None and getattr(job_res, 'id', 0) > job_id:
                        newer_cut_job = job_res

                if (
                    not talk
                    or not job
                    or talk.status != TalkStatus.CUTTING
                    or getattr(job, 'status', None) == JobStatus.CANCELLED
                    or newer_cut_job is not None
                ):
                    logger.info(
                        'Talk %s cut job %s was aborted or superseded; discarding',
                        talk_id,
                        job_id,
                    )
                    storage.delete(staging_cut_key)
                    if job and getattr(job, 'status', None) == JobStatus.RUNNING:
                        job.status = JobStatus.CANCELLED
                        job.updated_at = datetime.now(UTC)
                        db.commit()
                    return

                staged_path = storage.get(staging_cut_key)
                storage.link_or_copy(cut_key, staged_path)
                storage.delete(staging_cut_key)

                if waveform_bytes is not None:
                    try:
                        storage.put(f'{cut_key}.waveform.json', waveform_bytes)
                    except Exception as exc:  # noqa: BLE001
                        logger.warning(
                            'Failed to store waveform cache for %s: %s',
                            cut_key,
                            exc,
                        )

                advance(talk, TalkStatus.GENERATING_PREVIEWS)
                job.status = JobStatus.DONE
                job.updated_at = datetime.now(UTC)
                db.commit()

        preview_key = f'{talk_id}/preview/preview.mp4'
        light_queue.enqueue(
            job_preview,
            talk_id,
            cut_key,
            preview_key,
            job_timeout=STAGE_CONFIG[JobKind.PREVIEW]['job_timeout'],
        )
    except Exception as exc:
        _handle_failure(talk_id, job_id, exc, storage)
        raise


def job_cut_multi(talk_id: int, raw_key: str, cut_key: str | None = None) -> None:
    """Worker task for multi-segment cuts.

    Separate job entrypoint so older workers that only process scalar bounds
    will not pick up and execute multi-segment cut jobs.
    """
    job_cut(talk_id, raw_key, cut_key)


def dispatch_assembly(talk_id: int, cut_key: str) -> None:
    """Dispatches the next background stage in the assembly workflow."""
    with new_session() as db:
        talk = db.get(Talk, talk_id)
        if not talk or talk.status not in (
            TalkStatus.ASSEMBLING,
            TalkStatus.GENERATING_PREVIEWS,
        ):
            return

        # 1. Check if generated intro is required and not yet completed
        intro_needed = talk.include_intro and talk.intro_source == 'generated'
        intro_done = (
            db.scalar(
                select(Job.id).where(
                    Job.talk_id == talk_id,
                    Job.kind == JobKind.INTRO,
                    Job.status == JobStatus.DONE,
                )
            )
            is not None
        )
        if intro_needed and not intro_done:
            light_queue.enqueue(
                job_intro,
                talk_id,
                cut_key,
                f'{talk_id}/intro/intro.mp4',
                job_timeout=STAGE_CONFIG[JobKind.INTRO]['job_timeout'],
            )
            return

        # 2. Check if generated outro is required and not yet completed
        outro_needed = talk.include_outro and talk.outro_source == 'generated'
        outro_done = (
            db.scalar(
                select(Job.id).where(
                    Job.talk_id == talk_id,
                    Job.kind == JobKind.OUTRO,
                    Job.status == JobStatus.DONE,
                )
            )
            is not None
        )
        if outro_needed and not outro_done:
            light_queue.enqueue(
                job_outro,
                talk_id,
                cut_key,
                f'{talk_id}/outro/outro.mp4',
                job_timeout=STAGE_CONFIG[JobKind.OUTRO]['job_timeout'],
            )
            return

        # 3. All input slates are ready (or skipped) -> enqueue concat
        intro_key = f'{talk_id}/intro/intro.mp4' if talk.include_intro else None
        outro_key = f'{talk_id}/outro/outro.mp4' if talk.include_outro else None
        concat_key = f'{talk_id}/assemble/assemble.mp4'
        light_queue.enqueue(
            job_concat,
            talk_id,
            cut_key,
            intro_key,
            outro_key,
            concat_key,
            job_timeout=STAGE_CONFIG[JobKind.CONCAT]['job_timeout'],
        )


def _probe_media_params(
    storage: StorageBackend, media_key: str | None
) -> dict[str, Any]:
    params: dict[str, Any] = {}
    if not media_key:
        return params
    try:
        if not storage.exists(media_key):
            return params
        path = storage.get(media_key)
        with av.open(str(path)) as c:
            if c.streams.video:
                v = c.streams.video[0]
                w, h = v.codec_context.width, v.codec_context.height
                if w and h:
                    params['resolution'] = ((w // 2) * 2, (h // 2) * 2)
                fps = v.average_rate or v.guessed_rate
                if fps and float(fps) > 0:
                    params['fps'] = max(1, round(float(fps)))
            if c.streams.audio:
                a = c.streams.audio[0]
                if a.codec_context.sample_rate:
                    params['audio_sample_rate'] = a.codec_context.sample_rate
    except (av.FFmpegError, OSError, ValueError) as exc:
        logger.warning('Failed to probe %s for media parameters: %s', media_key, exc)
    return params


def job_intro(
    talk_id: int,
    cut_key: str | None = None,
    intro_key: str | None = None,
) -> None:
    if cut_key and '/intro/' in cut_key and intro_key is None:
        intro_key = cut_key
        cut_key = None
    cut_key = cut_key or f'{talk_id}/cut/cut.mp4'
    intro_key = intro_key or f'{talk_id}/intro/intro.mp4'
    job_id = None
    storage = get_storage_backend()
    try:
        with new_session() as db:
            talk = db.get(Talk, talk_id)
            if not talk:
                raise ValueError(f'Talk {talk_id} not found')
            new_job = Job(
                talk_id=talk_id,
                kind=JobKind.INTRO,
                status=JobStatus.RUNNING,
                started_at=datetime.now(UTC),
                updated_at=datetime.now(UTC),
            )
            db.add(new_job)
            db.commit()
            db.refresh(new_job)
            job_id = new_job.id
            title = talk.title
            event_name = talk.event.name if talk.event else ''
            if talk.room and talk.start:
                room_date = f'{talk.room} • {talk.start.strftime("%Y-%m-%d")}'
            elif talk.start:
                room_date = talk.start.strftime('%Y-%m-%d')
            elif talk.room:
                room_date = talk.room
            else:
                room_date = ''

        probe_params = _probe_media_params(storage, cut_key)
        intro_kwargs: dict[str, Any] = {
            'title': title,
            'event_name': event_name,
            'room_date': room_date,
            **probe_params,
        }
        if settings.encoder_threads is not None:
            intro_kwargs['threads'] = settings.encoder_threads

        with tempfile.TemporaryDirectory(dir=_get_scratch_dir(storage)) as tmpdir:
            tmp_out = Path(tmpdir) / 'intro.mp4'
            generate_intro_clip(tmp_out, **intro_kwargs)
            storage.put(intro_key, tmp_out)

        with new_session() as db:
            talk = db.get(Talk, talk_id)
            job = db.get(Job, job_id)
            if (
                not talk
                or not job
                or talk.status
                not in (TalkStatus.ASSEMBLING, TalkStatus.GENERATING_PREVIEWS)
            ):
                logger.info(
                    'Talk %s intro job %s was aborted or state changed; discarding',
                    talk_id,
                    job_id,
                )
                if job:
                    job.status = JobStatus.CANCELLED
                    job.updated_at = datetime.now(UTC)
                    db.commit()
                return
            talk_status = talk.status
            job.status = JobStatus.DONE
            job.updated_at = datetime.now(UTC)
            db.commit()

        if talk_status == TalkStatus.ASSEMBLING:
            dispatch_assembly(talk_id, cut_key)
    except Exception as exc:
        _handle_failure(talk_id, job_id, exc, storage)
        raise


def job_outro(
    talk_id: int,
    cut_key: str | None = None,
    outro_key: str | None = None,
) -> None:
    if cut_key and '/outro/' in cut_key and outro_key is None:
        outro_key = cut_key
        cut_key = None
    cut_key = cut_key or f'{talk_id}/cut/cut.mp4'
    outro_key = outro_key or f'{talk_id}/outro/outro.mp4'
    job_id = None
    storage = get_storage_backend()
    try:
        with new_session() as db:
            talk = db.get(Talk, talk_id)
            if not talk:
                raise ValueError(f'Talk {talk_id} not found')
            new_job = Job(
                talk_id=talk_id,
                kind=JobKind.OUTRO,
                status=JobStatus.RUNNING,
                started_at=datetime.now(UTC),
                updated_at=datetime.now(UTC),
            )
            db.add(new_job)
            db.commit()
            db.refresh(new_job)
            job_id = new_job.id
            event_name = talk.event.name if talk.event else ''

        probe_params = _probe_media_params(storage, cut_key)
        outro_kwargs: dict[str, Any] = {
            'event_name': event_name,
            **probe_params,
        }
        if settings.encoder_threads is not None:
            outro_kwargs['threads'] = settings.encoder_threads

        with tempfile.TemporaryDirectory(dir=_get_scratch_dir(storage)) as tmpdir:
            tmp_out = Path(tmpdir) / 'outro.mp4'
            generate_outro_clip(tmp_out, **outro_kwargs)
            storage.put(outro_key, tmp_out)

        with new_session() as db:
            talk = db.get(Talk, talk_id)
            job = db.get(Job, job_id)
            if (
                not talk
                or not job
                or talk.status
                not in (TalkStatus.ASSEMBLING, TalkStatus.GENERATING_PREVIEWS)
            ):
                logger.info(
                    'Talk %s outro job %s was aborted or state changed; discarding',
                    talk_id,
                    job_id,
                )
                if job:
                    job.status = JobStatus.CANCELLED
                    job.updated_at = datetime.now(UTC)
                    db.commit()
                return
            talk_status = talk.status
            job.status = JobStatus.DONE
            job.updated_at = datetime.now(UTC)
            db.commit()

        if talk_status == TalkStatus.ASSEMBLING:
            dispatch_assembly(talk_id, cut_key)
    except Exception as exc:
        _handle_failure(talk_id, job_id, exc, storage)
        raise


def job_concat(
    talk_id: int,
    cut_key: str,
    intro_key: str | None = None,
    outro_key: str | None = None,
    concat_key: str | None = None,
) -> None:
    concat_key = concat_key or f'{talk_id}/assemble/assemble.mp4'
    job_id = None
    storage = get_storage_backend()
    try:
        with new_session() as db:
            talk = db.get(Talk, talk_id)
            if not talk:
                raise ValueError(f'Talk {talk_id} not found')
            new_job = Job(
                talk_id=talk_id,
                kind=JobKind.CONCAT,
                status=JobStatus.RUNNING,
                started_at=datetime.now(UTC),
                updated_at=datetime.now(UTC),
            )
            db.add(new_job)
            db.commit()
            db.refresh(new_job)
            job_id = new_job.id

        cut_path = storage.get(cut_key)
        intro_path = storage.get(intro_key) if intro_key else None
        outro_path = storage.get(outro_key) if outro_key else None

        concat_kwargs: dict[str, Any] = (
            {'threads': settings.encoder_threads}
            if settings.encoder_threads is not None
            else {}
        )
        if intro_path or outro_path:
            logger.info(
                'Talk %s: intro/outro slates staged; deferring slate stitching to transcode '
                'to unify encoding into a single pass and avoid duplicate re-encode.',
                talk_id,
            )
        concat(
            cut_path=cut_path,
            intro_path=None,
            outro_path=None,
            output_path=concat_key,
            backend=storage,
            **concat_kwargs,
        )

        with new_session() as db:
            talk = db.get(Talk, talk_id)
            job = db.get(Job, job_id)
            if not talk or not job or talk.status != TalkStatus.ASSEMBLING:
                logger.info(
                    'Talk %s concat job %s was aborted or state changed; discarding',
                    talk_id,
                    job_id,
                )
                if job:
                    job.status = JobStatus.CANCELLED
                    job.updated_at = datetime.now(UTC)
                    db.commit()
                return
            job.status = JobStatus.DONE
            job.updated_at = datetime.now(UTC)
            db.commit()

        loud_key = f'{talk_id}/assemble/assemble_loud.mp4'
        light_queue.enqueue(
            job_loudness,
            talk_id,
            concat_key,
            loud_key,
            job_timeout=STAGE_CONFIG[JobKind.LOUDNESS]['job_timeout'],
        )
    except Exception as exc:
        _handle_failure(talk_id, job_id, exc, storage)
        raise


def job_preview(talk_id: int, cut_key: str, preview_key: str | None = None) -> None:
    preview_key = preview_key or f'{talk_id}/preview/preview.mp4'
    job_id = None
    storage = get_storage_backend()
    try:
        with new_session() as db:
            talk = db.get(Talk, talk_id)
            if not talk:
                raise ValueError(f'Talk {talk_id} not found')
            new_job = Job(
                talk_id=talk_id,
                kind=JobKind.PREVIEW,
                status=JobStatus.RUNNING,
                started_at=datetime.now(UTC),
                updated_at=datetime.now(UTC),
            )
            db.add(new_job)
            db.commit()
            db.refresh(new_job)
            job_id = new_job.id
            preset_name = str(
                get_setting('default_preview_preset', 'small_video', db=db)
            )

        cut_path = storage.get(cut_key)
        preset = (
            settings.preview_presets.get(preset_name)
            or PREVIEW_PRESETS.get(preset_name)
            or PREVIEW_PRESETS['small_video']
        )

        with tempfile.TemporaryDirectory(dir=_get_scratch_dir(storage)) as tmpdir:
            tmp_out = Path(tmpdir) / 'preview.mp4'
            preview_kwargs = (
                {'threads': settings.encoder_threads}
                if settings.encoder_threads is not None
                else {}
            )
            generate_preview(
                cut_path,
                tmp_out,
                preset=preset,
                **preview_kwargs,
            )
            storage.put(preview_key, tmp_out)
            cut_wf_key = f'{cut_key}.waveform.json'
            if storage.exists(cut_wf_key):
                try:
                    cut_wf_path = storage.get(cut_wf_key)
                    # storage-boundary-exempt: copy cached waveform bytes to preview
                    wf_data = cut_wf_path.read_bytes()
                    storage.put(f'{preview_key}.waveform.json', wf_data)
                except (OSError, ValueError, RuntimeError) as exc:
                    logger.warning(
                        'Failed to reuse cut waveform for preview %s: %s',
                        preview_key,
                        exc,
                    )
                    _cache_waveform(storage, preview_key, storage.get(preview_key))
            else:
                _cache_waveform(storage, preview_key, storage.get(preview_key))

        with new_session() as db:
            talk = db.get(Talk, talk_id)
            job = db.get(Job, job_id)
            if not talk or not job or talk.status != TalkStatus.GENERATING_PREVIEWS:
                logger.info(
                    'Talk %s preview job %s was aborted or state changed; discarding',
                    talk_id,
                    job_id,
                )
                if job:
                    job.status = JobStatus.CANCELLED
                    job.updated_at = datetime.now(UTC)
                    db.commit()
                return
            advance(talk, TalkStatus.PREVIEW)
            job.status = JobStatus.DONE
            job.updated_at = datetime.now(UTC)
            db.commit()
            db.refresh(talk)

            from .webhook import dispatch_talk_webhook

            dispatch_talk_webhook('talk.preview_ready', talk, db)
    except Exception as exc:
        _handle_failure(talk_id, job_id, exc, storage)
        raise


def job_waveform(talk_id: int, media_key: str) -> None:
    """Generate and cache waveform peaks without blocking a studio request."""
    storage = get_storage_backend()
    waveform_key = f'{media_key}.waveform.json'
    if storage.exists(waveform_key):
        return

    if not storage.exists(media_key):
        logger.info(
            'Media key %s not found for talk %s; skipping waveform generation',
            media_key,
            talk_id,
        )
        return

    try:
        media_path = storage.get(media_key)
        _cache_waveform(storage, media_key, media_path)
    except StorageKeyNotFoundError:
        logger.info(
            'Media key %s disappeared for talk %s; skipping waveform generation',
            media_key,
            talk_id,
        )


def job_loudness(talk_id: int, cut_key: str, loud_key: str | None = None) -> None:
    if loud_key is None:
        loud_key = (
            f'{talk_id}/cut/cut_loud.mp4'
            if '/cut/' in cut_key
            else f'{talk_id}/assemble/assemble_loud.mp4'
        )
    job_id = None
    storage = get_storage_backend()
    try:
        with new_session() as db:
            talk = db.get(Talk, talk_id)
            if not talk:
                raise ValueError(f'Talk {talk_id} not found')
            if talk.status != TalkStatus.ASSEMBLING:
                logger.info(
                    'Talk %s loudness job: talk status %s != assembling; discarding',
                    talk_id,
                    talk.status,
                )
                return
            new_job = Job(
                talk_id=talk_id,
                kind=JobKind.LOUDNESS,
                status=JobStatus.RUNNING,
                started_at=datetime.now(UTC),
                updated_at=datetime.now(UTC),
            )
            db.add(new_job)
            db.commit()
            db.refresh(new_job)
            job_id = new_job.id
            target_lufs = float(get_setting('loudness_target_lufs', -16.0, db=db))

        # Omit parameter when default to preserve pipeline default and mock compatibility
        loud_kwargs = (
            {'target_lufs': target_lufs} if target_lufs != DEFAULT_TARGET_LUFS else {}
        )
        cut_path = storage.get(cut_key)

        with tempfile.TemporaryDirectory(dir=_get_scratch_dir(storage)) as tmpdir:
            tmp_out = Path(tmpdir) / 'loudness.mp4'
            try:
                normalize(cut_path, tmp_out, **loud_kwargs)
            except ValueError as val_err:
                if 'No audio stream found' in str(val_err):
                    logger.warning(
                        'Talk %s has no audio stream; bypassing loudness normalization',
                        talk_id,
                    )
                    # storage-boundary-exempt: passthrough copy for audio-less input
                    shutil.copy2(cut_path, tmp_out)
                else:
                    raise
            storage.put(loud_key, tmp_out)

        with new_session() as db:
            talk = db.get(Talk, talk_id)
            job = db.get(Job, job_id)
            if not talk or not job or talk.status != TalkStatus.ASSEMBLING:
                logger.info(
                    'Talk %s loudness job %s was aborted or state changed; discarding',
                    talk_id,
                    job_id,
                )
                if job:
                    job.status = JobStatus.CANCELLED
                    job.updated_at = datetime.now(UTC)
                    db.commit()
                return
            advance(talk, TalkStatus.TRANSCODING)
            job.status = JobStatus.DONE
            job.updated_at = datetime.now(UTC)
            db.commit()

        final_key = f'{talk_id}/final/final.mp4'
        heavy_queue.enqueue(
            job_transcode,
            talk_id,
            loud_key,
            final_key,
            job_timeout=STAGE_CONFIG[JobKind.TRANSCODE]['job_timeout'],
        )
    except Exception as exc:
        _handle_failure(talk_id, job_id, exc, storage)
        raise


def job_transcode(
    talk_id: int,
    loud_key: str,
    final_key: str | None = None,
    progress_throttle_s: float = 5.0,
    intro_key: str | None = None,
    outro_key: str | None = None,
) -> None:
    final_key = final_key or f'{talk_id}/final/final.mp4'
    job_id = None
    storage = get_storage_backend()
    try:
        with new_session() as db:
            talk = db.get(Talk, talk_id)
            if not talk:
                raise ValueError(f'Talk {talk_id} not found')
            new_job = Job(
                talk_id=talk_id,
                kind=JobKind.TRANSCODE,
                status=JobStatus.RUNNING,
                progress_pct=None,
                started_at=datetime.now(UTC),
                updated_at=datetime.now(UTC),
            )
            db.add(new_job)
            db.commit()
            db.refresh(new_job)
            job_id = new_job.id
            include_intro = talk.include_intro
            include_outro = talk.include_outro
            preset_name = str(
                get_setting('default_transcode_preset', '1080p_default', db=db)
            )

        loud_path = storage.get(loud_key)
        transcode_preset = TRANSCODE_PRESETS.get(preset_name, PRESET_1080P_DEFAULT)
        resolved_intro_key = intro_key
        if resolved_intro_key is None and include_intro:
            candidate = f'{talk_id}/intro/intro.mp4'
            if storage.exists(candidate):
                resolved_intro_key = candidate

        resolved_outro_key = outro_key
        if resolved_outro_key is None and include_outro:
            candidate = f'{talk_id}/outro/outro.mp4'
            if storage.exists(candidate):
                resolved_outro_key = candidate

        intro_path = (
            storage.get(resolved_intro_key)
            if resolved_intro_key and storage.exists(resolved_intro_key)
            else None
        )
        outro_path = (
            storage.get(resolved_outro_key)
            if resolved_outro_key and storage.exists(resolved_outro_key)
            else None
        )
        target_lufs = None if '_loud' in loud_key else -16.0
        last_update_time = [0.0]

        def _on_progress(pct: float) -> None:
            now = time.monotonic()
            if 0.0 <= pct < 1.0 and (now - last_update_time[0]) >= progress_throttle_s:
                last_update_time[0] = now
                try:
                    with new_session() as progress_db:
                        j = progress_db.get(Job, job_id)
                        if j and j.status == JobStatus.RUNNING:
                            j.progress_pct = round(pct * 100.0, 2)
                            j.updated_at = datetime.now(UTC)
                            progress_db.commit()
                except SQLAlchemyError as progress_err:
                    logger.warning(
                        'Failed to update transcode progress in DB: %s',
                        progress_err,
                    )

        transcode_kwargs: dict[str, Any] = {}
        if preset_name != '1080p_default':
            transcode_kwargs['preset'] = transcode_preset
        if settings.encoder_threads is not None:
            transcode_kwargs['threads'] = settings.encoder_threads

        with tempfile.TemporaryDirectory(dir=_get_scratch_dir(storage)) as tmpdir:
            tmp_out = Path(tmpdir) / 'final.mp4'
            transcode(
                loud_path,
                tmp_out,
                intro_path=intro_path,
                outro_path=outro_path,
                target_lufs=target_lufs,
                on_progress=_on_progress,
                **transcode_kwargs,
            )
            storage.put(final_key, tmp_out)

        with new_session() as db:
            talk = db.get(Talk, talk_id)
            job = db.get(Job, job_id)
            if not talk or not job or talk.status != TalkStatus.TRANSCODING:
                logger.info(
                    'Talk %s transcode job %s was aborted or state changed; discarding',
                    talk_id,
                    job_id,
                )
                if job:
                    job.status = JobStatus.CANCELLED
                    job.updated_at = datetime.now(UTC)
                    db.commit()
                return
            advance(talk, TalkStatus.UPLOADING)
            job.status = JobStatus.DONE
            job.progress_pct = 100.0
            job.updated_at = datetime.now(UTC)
            custom_paths = (talk.custom_intro_path, talk.custom_outro_path)
            db.commit()

        cleanup_bumpers(storage, talk_id, custom_paths)

        light_queue.enqueue(
            job_publish,
            talk_id,
            final_key,
            job_timeout=STAGE_CONFIG[JobKind.PUBLISH]['job_timeout'],
        )
    except Exception as exc:
        _handle_failure(talk_id, job_id, exc, storage)
        raise


def job_publish(talk_id: int, final_key: str) -> None:
    job_id = None
    storage = get_storage_backend()
    try:
        with new_session() as db:
            talk = db.get(Talk, talk_id)
            if not talk:
                raise ValueError(f'Talk {talk_id} not found')
            new_job = Job(
                talk_id=talk_id,
                kind=JobKind.PUBLISH,
                status=JobStatus.RUNNING,
                started_at=datetime.now(UTC),
                updated_at=datetime.now(UTC),
            )
            db.add(new_job)
            db.commit()
            db.refresh(new_job)
            job_id = new_job.id

        final_path = storage.get(final_key)
        publish(final_path, talk_id=talk_id, backend=storage)

        duration_seconds: float | None = None
        try:
            with av.open(str(final_path)) as container:
                duration_seconds = container_duration_seconds(container)
        except (av.FFmpegError, OSError, ValueError) as exc:
            logger.debug(
                'Could not probe container duration for %s: %s', final_path, exc
            )

        with new_session() as db:
            talk = db.get(Talk, talk_id)
            job = db.get(Job, job_id)
            if not talk or not job or talk.status != TalkStatus.UPLOADING:
                logger.info(
                    'Talk %s publish job %s was aborted or state changed; discarding',
                    talk_id,
                    job_id,
                )
                if job:
                    job.status = JobStatus.CANCELLED
                    job.updated_at = datetime.now(UTC)
                    db.commit()
                return
            advance(talk, TalkStatus.DONE)
            talk.final_cleaned_at = None
            job.status = JobStatus.DONE
            job.updated_at = datetime.now(UTC)
            db.commit()
            db.refresh(talk)

            if duration_seconds is None or duration_seconds <= 0:
                if talk.cut_segments:
                    duration_seconds = max(
                        0.0,
                        sum(s['end'] - s['start'] for s in talk.cut_segments),
                    )
                elif talk.cut_start is not None and talk.cut_end is not None:
                    duration_seconds = max(0.0, talk.cut_end - talk.cut_start)
                elif talk.raw_duration_seconds is not None:
                    duration_seconds = talk.raw_duration_seconds
                else:
                    duration_seconds = 0.0
            else:
                duration_seconds = round(float(duration_seconds), 2)

            if not settings.base_url:
                logger.warning(
                    'settings.base_url is not configured; published video_url in webhook payload will be a relative path.'
                )

            base = settings.base_url.rstrip('/') if settings.base_url else ''
            filename = Path(final_key).name
            video_url = f'{base}/studio/media/{talk.id}/final/{filename}'

            from .webhook import dispatch_talk_webhook

            dispatch_talk_webhook(
                'talk.published',
                talk,
                db,
                extra_payload={
                    'video_url': video_url,
                    'duration_seconds': duration_seconds,
                },
            )

        cleanup_intermediates(storage, talk_id)
    except Exception as exc:
        _handle_failure(talk_id, job_id, exc, storage)
        raise


class _DisallowRedirectHandler(urllib.request.HTTPRedirectHandler):
    """Prohibit automatic redirect following for webhook requests."""

    def redirect_request(
        self,
        req: Request,
        fp: IO[bytes],
        code: int,
        msg: str,
        headers: Message,
        newurl: str,
    ) -> Request | None:
        return None


def _build_webhook_opener() -> OpenerDirector:
    """Build an HTTP/HTTPS-only opener with no redirects, proxy env vars, or file/FTP handlers."""
    opener = OpenerDirector()
    opener.add_handler(urllib.request.UnknownHandler())
    opener.add_handler(urllib.request.HTTPHandler())
    opener.add_handler(urllib.request.HTTPSHandler())
    opener.add_handler(urllib.request.HTTPDefaultErrorHandler())
    opener.add_handler(urllib.request.HTTPErrorProcessor())
    opener.add_handler(_DisallowRedirectHandler())
    return opener


_webhook_opener = _build_webhook_opener()


# A host name (letters, digits, "-", "_", ".") or an IPv6 literal with an
# optional zone ID.
_LOG_SAFE_HOST = re.compile(r'[\w.-]+|[0-9a-fA-F:.]+(%[\w.-]+)?')


def _redact_url(url: object) -> str:
    """Return the scheme and host of *url* for logging.

    Credentials, path, query string and fragment are dropped: services such as
    Slack and Discord put the webhook token in the path.
    """
    if not isinstance(url, str):
        return '<invalid url>'
    try:
        parts = urllib.parse.urlsplit(url)
        host = parts.hostname or ''
        if not _LOG_SAFE_HOST.fullmatch(host):
            # urlsplit does not validate the host, which can then hold a
            # backslash, whitespace or percent-encoded data.
            return '<invalid url>'
        if ':' in host:
            # hostname drops the brackets around IPv6 literals.
            host = f'[{host}]'
        if parts.port is not None:
            host = f'{host}:{parts.port}'
    except ValueError:
        return '<invalid url>'
    return urllib.parse.urlunsplit((parts.scheme, host, '', '', ''))


def _describe_webhook_error(exc: Exception) -> str:
    """Summarize a delivery error for logging without its message text.

    Some error messages repeat the full request URL, so only the exception type
    and a few safe attributes are reported.
    """
    name = type(exc).__name__
    if isinstance(exc, urllib.error.HTTPError):
        return f'{name} (HTTP {exc.code})'
    if isinstance(exc, urllib.error.URLError) and isinstance(exc.reason, BaseException):
        return f'{name} ({type(exc.reason).__name__})'
    return name


def job_deliver_webhook(
    webhook_url: str,
    webhook_secret: str,
    payload: dict,
) -> bool:
    """Deliver signed webhook notification with exactly one retry on failure.

    Calculates an HMAC-SHA256 signature over the canonically serialized JSON payload
    and sends it via HTTP POST. If delivery fails on the first attempt, retries once
    after a 1-second pause. If the second attempt also fails, abandons quietly.
    """
    if not webhook_url or not webhook_secret:
        logger.warning(
            'Webhook delivery aborted: missing webhook_url or webhook_secret'
        )
        return False

    try:
        payload_bytes = json.dumps(
            payload, separators=(',', ':'), sort_keys=True
        ).encode('utf-8')
        signature = hmac.new(
            webhook_secret.encode('utf-8'), payload_bytes, hashlib.sha256
        ).hexdigest()
    except (TypeError, ValueError) as exc:
        logger.error('Failed to prepare webhook payload/signature: %s', exc)
        return False

    redacted_url = _redact_url(webhook_url)
    headers = {
        'Content-Type': 'application/json',
        'X-VEditor-Signature': f'sha256={signature}',
        'User-Agent': 'VEditor-Webhook/1.0',
    }

    for attempt in (1, 2):
        try:
            validate_public_http_url(webhook_url)
        except DNSResolutionError as exc:
            logger.warning(
                'Webhook delivery to %s failed on attempt %d: %s',
                redacted_url,
                attempt,
                _describe_webhook_error(exc),
            )
            if attempt == 1:
                time.sleep(1)
            continue
        except ValueError:
            logger.warning(
                'Webhook delivery to %s aborted on attempt %d: target URL rejected by SSRF validation',
                redacted_url,
                attempt,
            )
            return False

        try:
            req = Request(
                webhook_url,
                data=payload_bytes,
                headers=headers,
                method='POST',
            )
            with _webhook_opener.open(req, timeout=10) as resp:
                resp_status = resp.status

                if resp_status is not None and 200 <= resp_status < 300:
                    logger.info(
                        'Webhook delivered successfully to %s on attempt %d',
                        redacted_url,
                        attempt,
                    )
                    return True
                logger.warning(
                    'Webhook delivery to %s returned HTTP %s on attempt %d',
                    redacted_url,
                    resp_status,
                    attempt,
                )
        except urllib.error.HTTPError as exc:
            try:
                logger.warning(
                    'Webhook delivery to %s failed on attempt %d: %s',
                    redacted_url,
                    attempt,
                    _describe_webhook_error(exc),
                )
            finally:
                exc.close()
        except (urllib.error.URLError, http.client.HTTPException) as exc:
            logger.warning(
                'Webhook delivery to %s failed on attempt %d: %s',
                redacted_url,
                attempt,
                _describe_webhook_error(exc),
            )
        except ValueError as exc:
            logger.warning(
                'Webhook delivery to %s aborted on attempt %d: %s',
                redacted_url,
                attempt,
                _describe_webhook_error(exc),
            )
            return False

        if attempt == 1:
            time.sleep(1)

    logger.info(
        'Webhook delivery to %s failed after 2 attempts. Abandoning quietly.',
        redacted_url,
    )
    return False


def job_send_verification_email(
    user_id: int, email: str, token: str, next: str = ''
) -> bool:
    """Send an account verification email via RQ background worker.

    Checks user state in DB, generates the verification URL, dispatches via
    send_verification_email, and exits.
    """

    with new_session() as db:
        user = db.get(User, user_id)
        if not user or user.is_verified:
            logger.info(
                'Skipping verification email: user %s not found or already verified',
                user_id,
            )
            return True

    if settings.smtp_host and not settings.base_url:
        raise RuntimeError(
            'BASE_URL must be configured when SMTP is enabled for email delivery'
        )

    base = (
        settings.base_url.rstrip('/') if settings.base_url else 'http://localhost:8000'
    )
    verify_url = f'{base}/verify-email?token={token}'
    if next:
        verify_url += f'&next={urllib.parse.quote(next, safe="/")}'
    success = app_email.send_verification_email(
        recipient=email,
        verify_url=verify_url,
        expire_hours=settings.email_verification_expire_hours,
    )
    if not success:
        raise RuntimeError(f'Failed to deliver verification email to {email}')
    return True


def job_send_speaker_handoff_email(talk_id: int) -> bool:
    """Send speaker-specific review links for a handed-off talk."""

    with new_session() as db:
        talk = db.get(Talk, talk_id)
        recipients = list(talk.speaker_emails) if talk else []
        if not talk or not recipients:
            logger.info(
                'Skipping handoff email: talk %s has no assigned speaker', talk_id
            )
            return True
        event = db.scalar(select(Event).where(Event.id == talk.event_id))
        event_synced = event.is_eventyay_synced if event is not None else False

        if event_synced:
            logger.info(
                'Skipping handoff email: talk %s is synced from Eventyay/SSO', talk_id
            )
            return True
        event_name = event.name if event else 'VEditor'
        title = talk.title
        if event and event.speaker_magic_link_expire_hours is not None:
            expires_in = event.speaker_magic_link_expire_hours * 3600
        else:
            global_hours = get_setting(
                'speaker_magic_link_expire_hours',
                default=settings.speaker_magic_link_expire_hours,
                db=db,
            )
            expires_in = int(global_hours) * 3600

    if settings.smtp_host and not settings.base_url:
        raise RuntimeError(
            'BASE_URL must be configured when SMTP is enabled for email delivery'
        )
    base = (
        settings.base_url.rstrip('/') if settings.base_url else 'http://localhost:8000'
    )
    failed: list[str] = []
    # ponytail: serial SMTP loop — typical panel size is small (<=10 speakers).
    for recipient in recipients:
        token = create_sso_token(
            scope_type=SSOScopeType.TALK,
            scope_id=talk_id,
            role=AuthRole.SPEAKER,
            expires_in_seconds=expires_in,
            email=recipient,
        )
        studio_url = f'{base}/studio/talks/{talk_id}?sso_token={token}'
        if not app_email.send_speaker_handoff_email(
            recipient=recipient,
            talk_title=title,
            event_name=event_name,
            studio_url=studio_url,
        ):
            failed.append(recipient)
    if failed:
        raise RuntimeError(f'Failed to deliver handoff email to: {", ".join(failed)}')
    return True


def job_send_password_reset_email(email: str) -> bool:
    """Send a password reset email via RQ background worker.

    Looks up active user by email, creates a fresh reset token, generates the
    reset URL, dispatches via send_password_reset_email, and exits.
    """

    clean_email = email.strip().lower()
    with new_session() as db:
        user = db.scalar(select(User).where(User.email == clean_email))
        if not user or not user.is_active:
            logger.info(
                'Skipping password reset email: user %s not found or inactive',
                clean_email,
            )
            return True
        user_id = user.id
        password_hash = user.hashed_password

    if settings.smtp_host and not settings.base_url:
        raise RuntimeError(
            'BASE_URL must be configured when SMTP is enabled for email delivery'
        )

    base = (
        settings.base_url.rstrip('/') if settings.base_url else 'http://localhost:8000'
    )
    if settings.is_production and not base.startswith('https://'):
        raise RuntimeError(
            'BASE_URL must use HTTPS in production for password reset delivery'
        )

    expire_hours = settings.password_reset_expire_hours
    token = create_password_reset_token(
        user_id=user_id,
        email=clean_email,
        password_hash=password_hash,
        expires_in_hours=expire_hours,
    )

    reset_url = f'{base}/reset-password?token={token}'
    success = app_email.send_password_reset_email(
        recipient=clean_email,
        reset_url=reset_url,
        expire_hours=expire_hours,
    )
    if not success:
        raise RuntimeError(f'Failed to deliver password reset email to {clean_email}')
    return True
