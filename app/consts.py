from collections.abc import Sequence
from enum import StrEnum


def normalize_speaker_emails(values: Sequence[str] | str | None) -> list[str]:
    """Normalize a string or sequence into deduplicated, lowercased emails."""
    if not values:
        return []
    items = [values] if isinstance(values, str) else values
    return list(
        dict.fromkeys(
            clean
            for item in items
            if isinstance(item, str)
            for part in item.split(',')
            if (clean := part.strip().lower())
        )
    )


class AuthRole(StrEnum):
    """
    Canonical authenticated role taxonomy shared by every credential source.
    """

    USER = 'user'
    ORGANIZER = 'organizer'
    SPEAKER = 'speaker'
    ADMIN = 'admin'

    @property
    def rank(self) -> int:
        if self == self.ADMIN:
            return 3
        if self == self.ORGANIZER:
            return 2
        if self == self.SPEAKER:
            return 1
        return 0


class AuthSource(StrEnum):
    """Canonical authentication source taxonomy for :class:`CurrentUser`."""

    API_KEY = 'api_key'
    COOKIE = 'cookie'
    JWT = 'jwt'
    SSO = 'sso'


class SSOScopeType(StrEnum):
    """
    Scope shapes an SSO token can be minted for.

    Centralized here so the literal pair ``"event"`` / ``"talk"`` is never
    repeated as raw strings across the codebase, and so :func:`decode_sso_token`
    can validate once and hand callers a typed member.
    """

    EVENT = 'event'
    TALK = 'talk'


class TalkStatus(StrEnum):
    WAITING_FILES = 'waiting_for_files'
    DETECTING = 'detecting'
    PENDING_APPROVAL = 'pending_approval'
    PENDING_INTRO_OUTRO = 'pending_intro_outro'
    PENDING_BOUNDS = 'pending_bounds'
    CUTTING = 'cutting'
    GENERATING_PREVIEWS = 'generating_previews'
    PREVIEW = 'preview'
    NEEDS_WORK = 'needs_work'
    ASSEMBLING = 'assembling'
    TRANSCODING = 'transcoding'
    UPLOADING = 'uploading'
    DONE = 'done'
    REJECTED = 'rejected'
    BROKEN = 'broken'


class JobKind(StrEnum):
    INGEST = 'ingest'
    DETECT = 'detect'
    CUT = 'cut'
    INTRO = 'intro'
    OUTRO = 'outro'
    CONCAT = 'concat'
    ASSEMBLY = 'assembly'
    PREVIEW = 'preview'
    LOUDNESS = 'loudness'
    TRANSCODE = 'transcode'
    PUBLISH = 'publish'


class RecordingStatus(StrEnum):
    PENDING_ANALYSIS = 'pending_analysis'
    READY = 'ready'
    ATTACHED = 'attached'
    REJECTED = 'rejected'
    BROKEN = 'broken'


class JobStatus(StrEnum):
    QUEUED = 'queued'
    RUNNING = 'running'
    DONE = 'done'
    FAILED = 'failed'
    BROKEN = 'broken'
    REJECTED = 'rejected'
    CANCELLED = 'cancelled'

    @property
    def is_terminal(self) -> bool:
        return self in (
            JobStatus.DONE,
            JobStatus.FAILED,
            JobStatus.BROKEN,
            JobStatus.REJECTED,
            JobStatus.CANCELLED,
        )
