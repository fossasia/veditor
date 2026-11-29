import math
import re
from datetime import UTC, date, datetime
from decimal import Decimal
from enum import Enum
from typing import Annotated, Any, Literal, Self
from urllib.parse import urlsplit
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    computed_field,
    field_validator,
    model_validator,
)

from .consts import (
    AuthRole,
    CutConflictCode,
    JobKind,
    JobStatus,
    SSOScopeType,
    TalkStatus,
    normalize_speaker_emails,
)
from .retention import validate_retention_overrides


StrictPositiveInt = Annotated[int, Field(strict=True, gt=0)]


def validate_timezone(v: str | None) -> str | None:
    if v is None:
        return None
    cleaned = v.strip()
    if not cleaned:
        return None
    try:
        ZoneInfo(cleaned)
    except (ZoneInfoNotFoundError, ValueError, KeyError) as exc:
        raise ValueError(f"Unknown or invalid timezone: '{v}'") from exc
    return cleaned


class EventBase(BaseModel):
    name: str
    source: str | None = None
    external_id: str | None = None
    retention_overrides: dict[str, Any] | None = None
    speaker_magic_link_expire_hours: StrictPositiveInt | None = None
    start_date: date | None = None
    end_date: date | None = None
    timezone: str | None = None

    @field_validator('retention_overrides')
    @classmethod
    def _validate_retention_overrides(
        cls, v: dict[str, Any] | None
    ) -> dict[str, Any] | None:
        return validate_retention_overrides(v)

    @field_validator('timezone')
    @classmethod
    def _validate_timezone(cls, v: str | None) -> str | None:
        return validate_timezone(v)

    @model_validator(mode='after')
    def _validate_dates(self) -> Self:
        if self.start_date and self.end_date and self.end_date < self.start_date:
            raise ValueError('end_date must be greater than or equal to start_date')
        return self


class EventCreate(EventBase):
    pass


class EventUpdate(BaseModel):
    name: str | None = None
    source: str | None = None
    external_id: str | None = None
    retention_overrides: dict[str, Any] | None = None
    speaker_magic_link_expire_hours: StrictPositiveInt | None = None
    start_date: date | None = None
    end_date: date | None = None
    timezone: str | None = None

    @field_validator('retention_overrides')
    @classmethod
    def _validate_retention_overrides(
        cls, v: dict[str, Any] | None
    ) -> dict[str, Any] | None:
        return validate_retention_overrides(v)

    @field_validator('timezone')
    @classmethod
    def _validate_timezone(cls, v: str | None) -> str | None:
        return validate_timezone(v)

    @model_validator(mode='after')
    def _validate_dates(self) -> Self:
        if self.start_date and self.end_date and self.end_date < self.start_date:
            raise ValueError('end_date must be greater than or equal to start_date')
        return self


class EventRead(EventBase):
    id: int
    created_by_user_id: int | None = None
    model_config = ConfigDict(from_attributes=True)


class RoomBase(BaseModel):
    name: str = Field(min_length=1, max_length=255)
    description: str | None = None

    @field_validator('name')
    @classmethod
    def _clean_name(cls, value: str) -> str:
        value = value.strip()
        if not value:
            raise ValueError('Room name cannot be empty')
        return value


class RoomCreate(RoomBase):
    pass


class RoomUpdate(BaseModel):
    name: str | None = Field(default=None, min_length=1, max_length=255)
    description: str | None = None

    @field_validator('name')
    @classmethod
    def _clean_name(cls, value: str | None) -> str | None:
        if value is None:
            return None
        value = value.strip()
        if not value:
            raise ValueError('Room name cannot be empty')
        return value


class RoomRead(RoomBase):
    id: int
    event_id: int
    created_at: datetime
    talks_count: int = 0
    model_config = ConfigDict(from_attributes=True)


class ClientBase(BaseModel):
    name: str | None = None
    is_platform: bool = False
    event_ids: list[int] = []


class ClientCreate(ClientBase):
    hashed_key: str


class ClientRead(ClientBase):
    id: int
    hashed_key: str
    webhook_url: str | None = None
    model_config = ConfigDict(from_attributes=True)


class WebhookRegisterRequest(BaseModel):
    url: str
    secret: str | None = Field(default=None, max_length=255)

    @field_validator('url')
    @classmethod
    def validate_url(cls, v: str) -> str:
        v = v.strip()
        parsed = urlsplit(v)
        if parsed.scheme not in ('http', 'https') or not parsed.netloc:
            raise ValueError(
                'Webhook URL must be a valid HTTP or HTTPS URL with a valid host'
            )
        return v


class WebhookRegisterResponse(BaseModel):
    status: str = 'registered'
    url: str
    secret: str


class WebhookInfoResponse(BaseModel):
    url: str | None = None
    has_secret: bool = False
    masked_secret: str | None = None


class WebhookTestRequest(BaseModel):
    url: str | None = None
    secret: str | None = Field(default=None, max_length=255)

    @field_validator('url')
    @classmethod
    def validate_url(cls, v: str | None) -> str | None:
        if v is None:
            return None
        v = v.strip()
        parsed = urlsplit(v)
        if parsed.scheme not in ('http', 'https') or not parsed.netloc:
            raise ValueError(
                'Webhook URL must be a valid HTTP or HTTPS URL with a valid host'
            )
        return v


class WebhookTestResponse(BaseModel):
    success: bool
    status_code: int | None = None
    message: str


class TalkBase(BaseModel):
    title: str
    room: str | None = None
    start: datetime
    end: datetime
    status: str = TalkStatus.WAITING_FILES
    speaker_email: str | None = None
    speaker_emails: list[str] = Field(default_factory=list)
    external_id: str | None = None

    @model_validator(mode='after')
    def _sync_speaker_emails(self) -> Self:
        if 'speaker_emails' in self.model_fields_set:
            self.speaker_emails = normalize_speaker_emails(self.speaker_emails)
            self.speaker_email = self.speaker_emails[0] if self.speaker_emails else None
        elif 'speaker_email' in self.model_fields_set or self.speaker_email:
            self.speaker_emails = normalize_speaker_emails(self.speaker_email)
            self.speaker_email = self.speaker_emails[0] if self.speaker_emails else None
        return self


class TalkCreate(TalkBase):
    event_id: int


class TalkRead(TalkBase):
    id: int
    event_id: int
    preview_urls: list[str] = []
    raw_duration_seconds: float | None = None
    cut_start: float | None = None
    cut_end: float | None = None
    cut_segments: list[dict[str, float]] | None = None
    cut_by_email: str | None = None
    cut_at: datetime | None = None
    include_intro: bool = False
    include_outro: bool = False
    intro_source: str | None = None
    outro_source: str | None = None
    custom_intro_path: str | None = None
    custom_outro_path: str | None = None
    updated_at: datetime | None = None
    final_cleaned_at: datetime | None = None
    model_config = ConfigDict(from_attributes=True)

    @field_validator('include_intro', 'include_outro', mode='before')
    @classmethod
    def _coerce_bool(cls, v: Any) -> bool:
        return False if v is None else bool(v)


class JobBase(BaseModel):
    kind: JobKind
    status: JobStatus
    log_path: str | None = None
    progress_pct: float | None = Field(default=None, ge=0.0, le=100.0)
    started_at: datetime | None = None
    updated_at: datetime | None = None


class JobCreate(JobBase):
    talk_id: int


class JobRead(JobBase):
    id: int
    talk_id: int
    model_config = ConfigDict(from_attributes=True)

    @computed_field  # type: ignore[prop-decorator]
    @property
    def elapsed_time(self) -> float | None:
        """Computed elapsed runtime in seconds.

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

    @computed_field  # type: ignore[prop-decorator]
    @property
    def estimated_remaining(self) -> float | None:
        """
        Linearly extrapolated remaining seconds based on progress_pct and elapsed_time.
        Only computed for active running jobs.
        Returns None if not running, or if progress_pct is None or <= 0.
        Returns 0.0 if progress_pct >= 100.0.
        """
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


class ReviewBase(BaseModel):
    decision: str
    note: str | None = None


class ReviewCreate(ReviewBase):
    talk_id: int


class ReviewRead(ReviewBase):
    id: int
    talk_id: int
    created_at: datetime
    user_id: int | None = None
    model_config = ConfigDict(from_attributes=True)


class ReviewDecision(str, Enum):
    approve = 'approve'
    needs_work = 'needs_work'
    reject = 'reject'


class ReviewRequest(BaseModel):
    decision: ReviewDecision
    note: str | None = None


class ReviewResponse(BaseModel):
    talk: TalkRead
    review: ReviewRead | None = None
    model_config = ConfigDict(from_attributes=True)


class TalkWithJobsRead(TalkRead):
    jobs: list[JobRead] = []


class TalkJobsResponse(BaseModel):
    status: str
    jobs: list[JobRead] = []
    model_config = ConfigDict(from_attributes=True)


class RecordingIngestRequest(BaseModel):
    source_path: str | None = None
    relative_key: str | None = None
    recording_start: datetime | None = Field(
        default=None,
        description='room recording wall-clock start for cut-bound seeding',
        examples=['2026-09-26T10:00:00Z'],
    )

    @model_validator(mode='after')
    def exactly_one_path(self) -> Self:
        if bool(self.source_path) == bool(self.relative_key):
            raise ValueError('exactly one of source_path or relative_key is required')
        return self


class ApproveRequest(BaseModel):
    decision: Literal['approve', 'reject'] = 'approve'


HHMMSS_PATTERN = re.compile(r'^\d{2}:\d{2}:\d{2}(?:\.\d+)?\Z')


def _parse_hhmmss(value: str) -> Decimal:
    """Parse HH:MM:SS (with optional subseconds) into total seconds (Decimal).

    Raises ValueError for strings that don't match HH:MM:SS and for
    out-of-range components (HH ≥ 24, MM ≥ 60, SS ≥ 60).
    """
    if not isinstance(value, str) or not HHMMSS_PATTERN.fullmatch(value):
        raise ValueError(f"Invalid time format '{value}', expected HH:MM:SS")
    hh_str, mm_str, ss_str = value.split(':')
    hh, mm = int(hh_str), int(mm_str)
    ss = Decimal(ss_str)
    if hh >= 24 or mm >= 60 or ss >= 60:
        raise ValueError(
            f"Time components out of range in '{value}' "
            '(HH must be 0–23, MM 0–59, SS 0–59)'
        )
    return hh * 3600 + mm * 60 + ss


def _parse_time_value(value: str | float) -> Decimal:
    if isinstance(value, (int, float)):
        if not math.isfinite(value):
            raise ValueError(f'Time value must be finite, got {value}')
        if value < 0:
            raise ValueError(f'Time value must be non-negative, got {value}')
        return Decimal(str(value))
    return _parse_hhmmss(value)


class CutSegment(BaseModel):
    start: str | float
    end: str | float

    @model_validator(mode='after')
    def validate_segment(self) -> Self:
        s = _parse_time_value(self.start)
        e = _parse_time_value(self.end)
        if e <= s:
            raise ValueError('Segment end must be greater than start')
        if float(e) <= float(s):
            raise ValueError(
                'Segment end must be greater than start (values too close)'
            )
        return self

    def parsed_seconds(self) -> tuple[float, float]:
        return float(_parse_time_value(self.start)), float(_parse_time_value(self.end))


MAX_CUT_SEGMENTS: int = 50


class CutConflictDetail(BaseModel):
    code: CutConflictCode = CutConflictCode.ALREADY_EDITED
    status: TalkStatus
    cut_by_email: str | None = None
    cut_at: datetime | None = None
    cut_start: float | None = None
    cut_end: float | None = None
    cut_segments: list[dict[str, float]] | None = None


class CutConflictResponse(BaseModel):
    detail: str
    conflict: CutConflictDetail


class CutBoundsRequest(BaseModel):
    cut_start: str | None = None  # "HH:MM:SS"
    cut_end: str | None = None  # "HH:MM:SS"
    segments: list[CutSegment] | None = None
    note: str | None = None
    expected_cut_at: datetime | None = None

    @model_validator(mode='after')
    def parse_and_validate(self) -> Self:
        if self.segments is not None:
            if len(self.segments) == 0:
                raise ValueError('segments list cannot be empty')
            if len(self.segments) > MAX_CUT_SEGMENTS:
                raise ValueError(
                    f'Number of cut segments ({len(self.segments)}) exceeds maximum allowed ({MAX_CUT_SEGMENTS})'
                )
            parsed_segs = [seg.parsed_seconds() for seg in self.segments]
            for i in range(len(parsed_segs) - 1):
                if parsed_segs[i][1] > parsed_segs[i + 1][0]:
                    raise ValueError(
                        f'Segments must be non-overlapping and chronologically ordered: '
                        f'segment {i} ends at {parsed_segs[i][1]}s but segment {i + 1} starts at {parsed_segs[i + 1][0]}s'
                    )
            if self.cut_start is None:
                self.cut_start = str(self.segments[0].start)
            if self.cut_end is None:
                self.cut_end = str(self.segments[-1].end)
            return self

        if self.cut_start is None or self.cut_end is None:
            raise ValueError(
                'Both cut_start and cut_end are required when segments is not provided'
            )
        start_s = _parse_hhmmss(self.cut_start)
        end_s = _parse_hhmmss(self.cut_end)
        if end_s <= start_s:
            raise ValueError('cut_end must be greater than cut_start')

        if float(end_s) <= float(start_s):
            raise ValueError(
                'cut_end must be greater than cut_start (values are too close and lose ordering after float conversion)'
            )
        return self

    def parsed_seconds(self) -> tuple[float, float]:
        if self.segments:
            first_s, _ = self.segments[0].parsed_seconds()
            _, last_e = self.segments[-1].parsed_seconds()
            return first_s, last_e
        assert self.cut_start is not None and self.cut_end is not None
        return float(_parse_hhmmss(self.cut_start)), float(_parse_hhmmss(self.cut_end))

    def parsed_segments(self) -> list[tuple[float, float]]:
        if self.segments:
            return [seg.parsed_seconds() for seg in self.segments]
        return [self.parsed_seconds()]


class IntroOutroRequest(BaseModel):
    include_intro: bool = False
    include_outro: bool = False
    intro_source: Literal['generated', 'custom'] = 'generated'
    outro_source: Literal['generated', 'custom'] = 'generated'
    custom_intro_path: str | None = None
    custom_outro_path: str | None = None
    speaker_email: str | None = None
    speaker_emails: list[str] | str | None = None

    @model_validator(mode='after')
    def validate_custom_paths(self) -> Self:
        if (
            self.include_intro
            and self.intro_source == 'custom'
            and (not self.custom_intro_path or not self.custom_intro_path.strip())
        ):
            raise ValueError(
                "custom_intro_path is required when intro_source is 'custom'"
            )
        if (
            self.include_outro
            and self.outro_source == 'custom'
            and (not self.custom_outro_path or not self.custom_outro_path.strip())
        ):
            raise ValueError(
                "custom_outro_path is required when outro_source is 'custom'"
            )
        return self


class TokenResponse(BaseModel):
    access_token: str
    token_type: str = 'bearer'
    expires_in: int


class UserRead(BaseModel):
    id: int
    email: str
    role: AuthRole
    is_active: bool
    organizer_requested: bool = False
    organizer_request_note: str | None = None
    organizer_requested_at: datetime | None = None
    created_at: datetime
    model_config = ConfigDict(from_attributes=True)


class OrganizerRequestCreate(BaseModel):
    note: str | None = Field(
        default=None,
        max_length=500,
        description='Optional justification note. If non-empty, must be at least 20 characters and at most 500 characters.',
    )


class UserPromoteRequest(BaseModel):
    role: Literal[AuthRole.USER, AuthRole.ORGANIZER]


class EventSSOTokenRequest(BaseModel):
    role: Literal[AuthRole.ORGANIZER] = AuthRole.ORGANIZER
    email: str | None = None
    display_name: str | None = None


class TalkSSOTokenRequest(BaseModel):
    role: Literal[AuthRole.SPEAKER] = AuthRole.SPEAKER
    email: str | None = None
    display_name: str | None = None
    event_id: int | str | None = None
    expires_in_seconds: StrictPositiveInt | None = None


class ApiKeyRead(BaseModel):
    id: int
    name: str | None = None
    masked_key: str
    event_ids: list[int] = []
    webhook_url: str | None = None
    has_webhook_secret: bool = False
    created_at: datetime | None = None
    last_used_at: datetime | None = None
    model_config = ConfigDict(from_attributes=True)


class ApiKeyCreate(BaseModel):
    name: str | None = None
    webhook_url: str | None = None
    webhook_secret: str | None = Field(default=None, max_length=255)


class ApiKeyCreatedResponse(BaseModel):
    id: int
    name: str | None = None
    api_key: str
    event_id: int
    created_at: datetime | None = None


class SSOTokenResponse(BaseModel):
    token: str
    token_type: str = 'bearer'
    scope_type: SSOScopeType
    scope_id: int
    role: AuthRole
    expires_in_seconds: int
    url: str


class TalkUpdate(BaseModel):
    title: str | None = None
    room: str | None = None
    start: datetime | None = None
    end: datetime | None = None
    speaker_email: str | None = None
    speaker_emails: list[str] | str | None = None


class BulkDeleteRequest(BaseModel):
    talk_ids: list[int]


class BulkDeleteResponse(BaseModel):
    status: str = 'ok'
    deleted_count: int


class ScheduleImportResponse(BaseModel):
    status: str = 'ok'
    event_id: int
    event_name: str
    imported_count: int
    source: str | None = None
    external_id: str | None = None


class RoomRecordingAttachResponse(BaseModel):
    status: str = 'ok'
    attached_count: int
    room: str
    event_id: int
    talk_ids: list[int]
    recording_duration_seconds: float | None = None
    target_date: date | None = None


class SystemSettingOption(BaseModel):
    value: str
    label: str


class SystemSettingRead(BaseModel):
    key: str
    title: str | None = None
    value: str
    description: str | None = None
    updated_at: datetime | None = None
    is_overridden: bool = False
    default_value: str | None = None
    options: list[SystemSettingOption] = []
    input_type: str = 'select'
    min_value: float | None = None
    max_value: float | None = None
    step: float | None = None

    model_config = ConfigDict(from_attributes=True)
