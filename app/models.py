from collections.abc import Sequence
from datetime import UTC, date, datetime, tzinfo
from typing import Any, Self
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from sqlalchemy import (
    Boolean,
    CheckConstraint,
    Date,
    DateTime,
    Float,
    ForeignKey,
    Index,
    Integer,
    String,
    Text,
    UniqueConstraint,
    func,
    text,
)
from sqlalchemy import (
    Enum as SAEnum,
)
from sqlalchemy.dialects.postgresql import ARRAY, JSONB
from sqlalchemy.ext.mutable import MutableDict
from sqlalchemy.orm import Mapped, mapped_column, relationship, validates

from .consts import (
    AuthRole,
    JobKind,
    JobStatus,
    RecordingStatus,
    TalkStatus,
    normalize_speaker_emails,
)
from .db import Base
from .retention import validate_retention_overrides


class RetentionOverrides(MutableDict):
    """Mutable dict tracking changes and enforcing validation on retention overrides."""

    def __setitem__(self, key: Any, value: Any) -> None:
        validate_retention_overrides({**self, key: value})
        super().__setitem__(key, value)

    def update(self, *args: Any, **kwargs: Any) -> None:
        candidate = dict(self)
        candidate.update(*args, **kwargs)
        validate_retention_overrides(candidate)
        super().update(*args, **kwargs)

    def setdefault(self, key: Any, default: Any = None) -> Any:
        if key not in self:
            validate_retention_overrides({**self, key: default})
        return super().setdefault(key, default)

    def __ior__(self, other: Any) -> Self:  # type: ignore[misc]
        self.update(other)
        return self


class User(Base):
    __tablename__ = 'users'
    __table_args__ = (
        Index('idx_users_email', 'email', unique=True),
        CheckConstraint(
            "role IN ('user', 'organizer', 'admin', 'speaker')",
            name='ck_users_role',
        ),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    email: Mapped[str] = mapped_column(String(255), nullable=False)
    hashed_password: Mapped[str] = mapped_column(String(255), nullable=False)
    role: Mapped[AuthRole] = mapped_column(
        SAEnum(
            AuthRole,
            native_enum=False,
            length=32,
            create_constraint=False,
            values_callable=lambda obj: [e.value for e in obj],
        ),
        default=AuthRole.USER,
        server_default=text("'user'"),
        nullable=False,
    )
    is_active: Mapped[bool] = mapped_column(
        Boolean,
        default=True,
        server_default=text('true'),
        nullable=False,
    )
    is_verified: Mapped[bool] = mapped_column(
        Boolean,
        default=False,
        server_default=text('false'),
        nullable=False,
    )
    verified_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True),
        nullable=True,
        default=None,
    )
    organizer_requested: Mapped[bool] = mapped_column(
        Boolean,
        default=False,
        server_default=text('false'),
        nullable=False,
    )
    organizer_request_note: Mapped[str | None] = mapped_column(
        String(1000),
        nullable=True,
    )
    organizer_requested_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True),
        nullable=True,
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        server_default=func.now(),
        default=lambda: datetime.now(UTC),
        nullable=False,
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        server_default=func.now(),
        default=lambda: datetime.now(UTC),
        onupdate=func.now(),
        nullable=False,
    )
    session_revoked_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        server_default=text("'1970-01-01 00:00:00+00'"),
        default=lambda: datetime.fromtimestamp(0, UTC),
        nullable=False,
    )

    events: Mapped[list[Event]] = relationship(back_populates='created_by_user')
    reviews: Mapped[list[Review]] = relationship(back_populates='user')

    def __init__(self, **kwargs: Any) -> None:
        if 'session_revoked_at' not in kwargs:
            kwargs['session_revoked_at'] = datetime.fromtimestamp(0, UTC)
        super().__init__(**kwargs)


class Event(Base):
    __tablename__ = 'events'
    __table_args__ = (
        UniqueConstraint('source', 'external_id', name='uq_events_source_external_id'),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    name: Mapped[str] = mapped_column(String(255), nullable=False)
    source: Mapped[str | None] = mapped_column(String(255), nullable=True)
    external_id: Mapped[str | None] = mapped_column(String(255), nullable=True)
    retention_overrides: Mapped[dict[str, Any] | None] = mapped_column(
        RetentionOverrides.as_mutable(JSONB), nullable=True, default=None
    )
    speaker_magic_link_expire_hours: Mapped[int | None] = mapped_column(
        Integer, nullable=True, default=None
    )
    start_date: Mapped[date | None] = mapped_column(Date, nullable=True)
    end_date: Mapped[date | None] = mapped_column(Date, nullable=True)
    timezone: Mapped[str | None] = mapped_column(
        String(64), nullable=True, default=None
    )
    created_by_user_id: Mapped[int | None] = mapped_column(
        ForeignKey(
            'users.id',
            name='fk_events_created_by_user_id_users',
            ondelete='SET NULL',
        ),
        nullable=True,
    )

    talks: Mapped[list[Talk]] = relationship(
        back_populates='event', cascade='all, delete-orphan'
    )
    rooms: Mapped[list[Room]] = relationship(
        back_populates='event',
        cascade='all, delete-orphan',
        order_by='Room.name',
    )
    created_by_user: Mapped[User | None] = relationship(back_populates='events')

    @validates('retention_overrides')
    def _validate_retention_overrides(self, key: str, value: Any) -> Any:
        return validate_retention_overrides(value)

    @property
    def duration_days(self) -> int:
        if self.start_date and self.end_date:
            return max(1, (self.end_date - self.start_date).days + 1)
        return 1

    @property
    def event_tz(self) -> tzinfo:
        """Return the event's timezone, falling back to UTC if unset or invalid."""
        if self.timezone:
            try:
                return ZoneInfo(self.timezone)
            except ZoneInfoNotFoundError, ValueError, KeyError:
                pass
        return UTC

    @property
    def is_eventyay_synced(self) -> bool:
        if not isinstance(self.source, str):
            return False
        return self.source.strip().lower() in ('eventyay', 'platform')


class Room(Base):
    __tablename__ = 'rooms'
    __table_args__ = (
        UniqueConstraint('event_id', 'name', name='uq_rooms_event_id_name'),
        Index(
            'uq_rooms_event_id_name_ci', 'event_id', text('lower(name)'), unique=True
        ),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    event_id: Mapped[int] = mapped_column(
        ForeignKey('events.id', ondelete='CASCADE'), nullable=False, index=True
    )
    name: Mapped[str] = mapped_column(String(255), nullable=False)
    description: Mapped[str | None] = mapped_column(Text, nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        server_default=func.now(),
        default=lambda: datetime.now(UTC),
        nullable=False,
    )

    event: Mapped[Event] = relationship(back_populates='rooms')


class RoomRecording(Base):
    __tablename__ = 'room_recordings'

    id: Mapped[int] = mapped_column(primary_key=True)
    event_id: Mapped[int] = mapped_column(
        ForeignKey('events.id', ondelete='CASCADE'), nullable=False, index=True
    )
    room: Mapped[str] = mapped_column(String(255), nullable=False)
    storage_key: Mapped[str | None] = mapped_column(Text, nullable=True)
    source_url: Mapped[str | None] = mapped_column(Text, nullable=True)
    recording_start: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    target_date: Mapped[date | None] = mapped_column(Date, nullable=True)
    duration_seconds: Mapped[float | None] = mapped_column(Float, nullable=True)
    status: Mapped[RecordingStatus] = mapped_column(
        SAEnum(RecordingStatus, native_enum=False, validate_strings=True),
        nullable=False,
        default=RecordingStatus.READY,
        server_default=text("'ready'"),
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        server_default=func.now(),
        default=lambda: datetime.now(UTC),
        nullable=False,
    )
    created_by_user_id: Mapped[int | None] = mapped_column(
        ForeignKey('users.id', ondelete='SET NULL'), nullable=True
    )

    event: Mapped[Event] = relationship()
    talks: Mapped[list[Talk]] = relationship(back_populates='room_recording')


class Client(Base):
    __tablename__ = 'clients'

    id: Mapped[int] = mapped_column(primary_key=True)
    name: Mapped[str | None] = mapped_column(String(255), nullable=True)
    is_platform: Mapped[bool] = mapped_column(
        Boolean, default=False, server_default=text('false'), nullable=False
    )
    hashed_key: Mapped[str] = mapped_column(String(255), nullable=False, unique=True)
    event_ids: Mapped[list[int]] = mapped_column(ARRAY(Integer), default=list)
    webhook_url: Mapped[str | None] = mapped_column(Text, nullable=True, default=None)
    webhook_secret: Mapped[str | None] = mapped_column(
        String(255), nullable=True, default=None
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        server_default=func.now(),
        default=lambda: datetime.now(UTC),
        nullable=False,
    )
    last_used_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True),
        nullable=True,
        default=None,
    )


class Talk(Base):
    __tablename__ = 'talks'
    __table_args__ = (
        UniqueConstraint(
            'event_id', 'title', 'start', name='uq_talks_event_id_title_start'
        ),
        UniqueConstraint(
            'event_id', 'external_id', name='uq_talks_event_id_external_id'
        ),
        Index('ix_talks_speaker_emails', 'speaker_emails', postgresql_using='gin'),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    event_id: Mapped[int] = mapped_column(ForeignKey('events.id'), nullable=False)
    external_id: Mapped[str | None] = mapped_column(String(255), nullable=True)
    title: Mapped[str] = mapped_column(String(255), nullable=False)
    room: Mapped[str | None] = mapped_column(String(255))
    start: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    end: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    status: Mapped[TalkStatus] = mapped_column(
        SAEnum(
            TalkStatus,
            native_enum=False,
            length=50,
            create_constraint=False,
            values_callable=lambda obj: [e.value for e in obj],
        ),
        nullable=False,
        default=TalkStatus.WAITING_FILES,
    )
    speaker_emails: Mapped[list[str]] = mapped_column(
        ARRAY(Text),
        nullable=False,
        default=list,
        server_default=text("'{}'"),
    )
    handed_off_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    handed_off_by_user_id: Mapped[int | None] = mapped_column(
        ForeignKey('users.id', ondelete='SET NULL'), nullable=True
    )
    raw_duration_seconds: Mapped[float | None] = mapped_column(Float, nullable=True)
    cut_start: Mapped[float | None] = mapped_column(Float, nullable=True)
    cut_end: Mapped[float | None] = mapped_column(Float, nullable=True)
    cut_segments: Mapped[list[dict[str, float]] | None] = mapped_column(
        JSONB, nullable=True
    )
    cut_by_email: Mapped[str | None] = mapped_column(String(255), nullable=True)
    cut_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    include_intro: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    include_outro: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    intro_source: Mapped[str | None] = mapped_column(String(50), nullable=True)
    outro_source: Mapped[str | None] = mapped_column(String(50), nullable=True)
    custom_intro_path: Mapped[str | None] = mapped_column(Text, nullable=True)
    custom_outro_path: Mapped[str | None] = mapped_column(Text, nullable=True)
    room_recording_id: Mapped[int | None] = mapped_column(
        ForeignKey(
            'room_recordings.id',
            ondelete='SET NULL',
            name='fk_talks_room_recording_id',
        ),
        nullable=True,
        index=True,
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        server_default=func.now(),
        default=lambda: datetime.now(UTC),
        nullable=False,
    )
    final_cleaned_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True),
        nullable=True,
    )

    event: Mapped[Event] = relationship(back_populates='talks')
    jobs: Mapped[list[Job]] = relationship(
        back_populates='talk', cascade='all, delete-orphan'
    )
    reviews: Mapped[list[Review]] = relationship(
        back_populates='talk', cascade='all, delete-orphan'
    )
    approved_cuts: Mapped[list[ApprovedCut]] = relationship(
        back_populates='talk', cascade='all, delete-orphan'
    )
    room_recording: Mapped[RoomRecording | None] = relationship(back_populates='talks')

    def __init__(self, **kwargs: Any) -> None:
        if 'speaker_emails' in kwargs:
            kwargs.pop('speaker_email', None)
        elif 'speaker_email' not in kwargs:
            kwargs['speaker_emails'] = []
        super().__init__(**kwargs)

    @validates('speaker_emails')
    def _validate_speaker_emails(
        self, key: str, value: Sequence[str] | str | None
    ) -> list[str]:
        return normalize_speaker_emails(value)

    @validates('cut_by_email')
    def _validate_cut_by_email(self, key: str, value: str | None) -> str | None:
        return value.strip().lower() or None if value else None

    @property
    def speaker_email(self) -> str | None:
        """Return the primary speaker email for single-speaker compatibility."""
        return self.speaker_emails[0] if self.speaker_emails else None

    @speaker_email.setter
    def speaker_email(self, value: str | None) -> None:
        self.speaker_emails = normalize_speaker_emails(value)

    def has_speaker_email(self, email: str | None) -> bool:
        """Return True when the normalized email is assigned to this talk."""
        if not email or not self.speaker_emails:
            return False
        clean = email.strip().lower()
        return any(e.lower() == clean for e in self.speaker_emails)

    @property
    def is_eventyay_synced(self) -> bool:
        ev = self.event
        return ev.is_eventyay_synced if ev is not None else False


class Job(Base):
    __tablename__ = 'jobs'

    id: Mapped[int] = mapped_column(primary_key=True)
    talk_id: Mapped[int] = mapped_column(ForeignKey('talks.id'), nullable=False)
    kind: Mapped[JobKind] = mapped_column(
        SAEnum(
            JobKind,
            native_enum=False,
            length=50,
            create_constraint=False,
            values_callable=lambda obj: [e.value for e in obj],
        ),
        nullable=False,
    )
    status: Mapped[JobStatus] = mapped_column(
        SAEnum(
            JobStatus,
            native_enum=False,
            length=50,
            create_constraint=False,
            values_callable=lambda obj: [e.value for e in obj],
        ),
        nullable=False,
    )
    log_path: Mapped[str | None] = mapped_column(Text)
    progress_pct: Mapped[float | None] = mapped_column(Float, nullable=True)
    started_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True),
        nullable=True,
    )
    updated_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True),
        server_default=func.now(),
        default=lambda: datetime.now(UTC),
        onupdate=lambda: datetime.now(UTC),
        nullable=True,
    )

    talk: Mapped[Talk] = relationship(back_populates='jobs')

    @property
    def elapsed_time(self) -> float | None:
        """Calculate elapsed runtime in seconds.

        Uses `updated_at` as the end time for terminal statuses (`JobStatus.is_terminal`)
        when present, returning None if `updated_at` is missing for terminal jobs to prevent time drift.
        """
        if self.started_at is None:
            return None
        started = (
            self.started_at
            if self.started_at.tzinfo is not None
            else self.started_at.replace(tzinfo=UTC)
        )
        if self.status.is_terminal:
            if self.updated_at is None:
                return None
            end = (
                self.updated_at
                if self.updated_at.tzinfo is not None
                else self.updated_at.replace(tzinfo=UTC)
            )
        else:
            end = datetime.now(UTC)
        return max(0.0, round((end - started).total_seconds(), 2))

    @property
    def estimated_remaining(self) -> float | None:
        """Estimate remaining runtime in seconds based on elapsed time and progress percentage."""
        if self.status != JobStatus.RUNNING:
            return (
                0.0
                if self.status == JobStatus.DONE
                and self.progress_pct is not None
                and self.progress_pct >= 100.0
                else None
            )
        if (
            self.elapsed_time is None
            or self.progress_pct is None
            or self.progress_pct <= 0.0
        ):
            return None
        if self.progress_pct >= 100.0:
            return 0.0
        pct_fraction = self.progress_pct / 100.0
        remaining = (self.elapsed_time / pct_fraction) * (1.0 - pct_fraction)
        return max(0.0, round(remaining, 2))


class Review(Base):
    __tablename__ = 'reviews'

    id: Mapped[int] = mapped_column(primary_key=True)
    talk_id: Mapped[int] = mapped_column(ForeignKey('talks.id'), nullable=False)
    decision: Mapped[str] = mapped_column(String(50), nullable=False)
    note: Mapped[str | None] = mapped_column(Text)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        server_default=func.now(),
        default=lambda: datetime.now(UTC),
        nullable=False,
    )
    user_id: Mapped[int | None] = mapped_column(
        ForeignKey(
            'users.id',
            name='fk_reviews_user_id_users',
            ondelete='SET NULL',
        ),
        nullable=True,
    )

    talk: Mapped[Talk] = relationship(back_populates='reviews')
    user: Mapped[User | None] = relationship(back_populates='reviews')


class SystemSetting(Base):
    __tablename__ = 'system_settings'

    key: Mapped[str] = mapped_column(String(255), primary_key=True)
    value: Mapped[str] = mapped_column(Text, nullable=False)
    description: Mapped[str | None] = mapped_column(Text, nullable=True)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        server_default=func.now(),
        default=lambda: datetime.now(UTC),
        onupdate=func.now(),
        nullable=False,
    )


class ApprovedCut(Base):
    __tablename__ = 'approved_cuts'

    id: Mapped[int] = mapped_column(primary_key=True)
    talk_id: Mapped[int] = mapped_column(
        ForeignKey('talks.id', ondelete='CASCADE'), nullable=False, index=True
    )
    cut_start: Mapped[float] = mapped_column(Float, nullable=False)
    cut_end: Mapped[float] = mapped_column(Float, nullable=False)
    approved_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        server_default=func.now(),
        default=lambda: datetime.now(UTC),
        nullable=False,
    )
    review_id: Mapped[int | None] = mapped_column(
        ForeignKey('reviews.id', ondelete='SET NULL'), nullable=True
    )

    talk: Mapped[Talk] = relationship(back_populates='approved_cuts')
    review: Mapped[Review | None] = relationship()
