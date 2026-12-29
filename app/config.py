import logging
import math
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal

import sqlalchemy
from pydantic import PositiveInt, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict
from sqlalchemy.exc import SQLAlchemyError


logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class PreviewPreset:
    name: str
    resolution: tuple[int, int]
    video_bitrate: int
    audio_bitrate: int = 64_000
    crf: int | None = None
    preset_speed: str = 'veryfast'


PREVIEW_PRESETS: dict[str, PreviewPreset] = {
    'small_video': PreviewPreset(
        name='small_video',
        resolution=(320, 180),
        video_bitrate=150_000,
        audio_bitrate=32_000,
        preset_speed='ultrafast',
    ),
    'big_video': PreviewPreset(
        name='big_video',
        resolution=(640, 360),
        video_bitrate=500_000,
        audio_bitrate=64_000,
        preset_speed='ultrafast',
    ),
}


ALLOWED_JWT_ALGORITHMS: tuple[str, ...] = ('HS256', 'HS384', 'HS512')


class Settings(BaseSettings):
    postgres_db: str = 'veditor'
    # The minimal config below for PostgreSQL is for "peer" mode,
    # which is enabled by default under Linux.
    # `None` means using the Postgres user with the same username as Linux user.
    postgres_user: str | None = None
    postgres_password: str = ''
    postgres_host: str = ''
    postgres_port: int | None = None

    # TODO: Detect being run in pytest-xdist
    # and allocate a DB number for each xdist worker.
    # Ref: https://pytest-xdist.readthedocs.io/en/latest/how-to.html#identifying-the-worker-process-during-a-test
    # It may require to change this config key, so we will do it later.
    redis_url: str = 'redis://localhost:6379/0'

    data_dir: str = 'data'
    storage_backend: Literal['local'] = 'local'
    ingest_roots: list[Path] = []
    preview_presets: dict[str, PreviewPreset] = PREVIEW_PRESETS
    disk_guard_multiplier: float = 3.0
    retention_sweep_interval_seconds: int = 3600
    max_bumper_upload_size_bytes: PositiveInt = 100 * 1024 * 1024
    max_url_download_bytes: PositiveInt = 20 * 1024 * 1024 * 1024
    encoder_threads: PositiveInt | None = None

    environment: str = 'development'
    base_url: str = ''
    session_secret: str | None = None
    jwt_algorithm: str = 'HS256'
    session_token_expire_hours: int = 168
    access_token_expire_seconds: int = 3600
    sso_token_expire_seconds: int = 300
    speaker_magic_link_expire_hours: int = 168
    email_verification_expire_hours: int = 24
    password_reset_expire_hours: int = 1

    smtp_host: str = ''
    smtp_port: int = 587
    smtp_user: str = ''
    smtp_password: str = ''
    smtp_tls: bool = True
    smtp_ssl: bool = False
    smtp_from: str = 'VEditor <noreply@veditor.org>'
    smtp_timeout_seconds: int = 15

    @field_validator('jwt_algorithm', mode='after')
    @classmethod
    def validate_jwt_algorithm(cls, value: str) -> str:
        if value not in ALLOWED_JWT_ALGORITHMS:
            raise ValueError(
                f'jwt_algorithm must be one of {sorted(ALLOWED_JWT_ALGORITHMS)}'
            )
        return value

    @field_validator('session_secret', mode='after')
    @classmethod
    def validate_session_secret(cls, value: str | None) -> str | None:
        if value is not None and len(value.encode('utf-8')) < 32:
            raise ValueError('SESSION_SECRET must be at least 32 bytes long')
        return value

    @field_validator('base_url', mode='after')
    @classmethod
    def validate_base_url(cls, value: str) -> str:
        value = value.strip().rstrip('/')
        if value and not value.startswith(('http://', 'https://')):
            raise ValueError('base_url must be an absolute HTTP or HTTPS URL')
        return value

    @field_validator(
        'session_token_expire_hours',
        'access_token_expire_seconds',
        'sso_token_expire_seconds',
        'speaker_magic_link_expire_hours',
        'email_verification_expire_hours',
        'password_reset_expire_hours',
        mode='after',
    )
    @classmethod
    def validate_token_expirations(cls, value: int) -> int:
        if value <= 0:
            raise ValueError('token expiration values must be positive')
        return value

    @field_validator('retention_sweep_interval_seconds', mode='after')
    @classmethod
    def validate_retention_sweep_interval_seconds(cls, value: int) -> int:
        if value <= 0:
            raise ValueError('retention_sweep_interval_seconds must be positive')
        return value

    @field_validator('disk_guard_multiplier', mode='after')
    @classmethod
    def validate_disk_guard_multiplier(cls, value: float) -> float:
        if not math.isfinite(value) or value <= 0:
            raise ValueError('disk_guard_multiplier must be a finite positive number')
        return value

    @field_validator('ingest_roots', mode='after')
    @classmethod
    def validate_ingest_roots(cls, roots: list[Path]) -> list[Path]:
        for r in roots:
            if not r.is_absolute():
                raise ValueError(f'ingest_roots entries must be absolute paths: {r}')
        return [r.resolve() for r in roots]

    @property
    def is_production(self) -> bool:
        return self.environment.lower() in ('production', 'prod')

    @property
    def testing_db_name(self) -> str:
        """
        Deduce database name to use in test.

        The convention is to prefix the main database name with "test_".
        For example, "veditor" -> "test_veditor".
        Why not suffix, like "veditor_test"? It is to prevent the mistake
        when the developer types "ved", see some autocomplete then quickly select
        the one without "_test".
        """
        return f'test_{self.postgres_db}'

    @property
    def database_url(self) -> sqlalchemy.URL:
        return sqlalchemy.URL.create(
            'postgresql+psycopg',
            username=self.postgres_user,
            password=self.postgres_password,
            host=self.postgres_host,
            port=self.postgres_port,
            database=self.postgres_db,
        )

    @property
    def testing_database_url(self) -> sqlalchemy.URL:
        """
        Create database URL for use in test.
        """
        db_name = f'test_{self.postgres_db}'
        return sqlalchemy.URL.create(
            'postgresql+psycopg',
            username=self.postgres_user,
            password=self.postgres_password,
            host=self.postgres_host,
            port=self.postgres_port,
            database=db_name,
        )

    model_config = SettingsConfigDict(env_file='.env', extra='ignore')


@dataclass(frozen=True)
class SettingDefinition:
    key: str
    title: str
    description: str
    default_value: Any
    value_type: type
    options: tuple[tuple[str, str], ...] = ()
    input_type: str = 'select'
    min_value: float | None = None
    max_value: float | None = None
    step: float | None = None


def N_(message: str) -> str:
    """Identity marker so Babel extracts static configuration strings without runtime coupling."""
    return message


SYSTEM_SETTING_DEFINITIONS: dict[str, SettingDefinition] = {
    'speaker_magic_link_expire_hours': SettingDefinition(
        key='speaker_magic_link_expire_hours',
        title=N_('Speaker Review Magic Link Expiry'),
        description=N_(
            'Default expiration window (in hours) for speaker review magic links sent via email.'
        ),
        default_value=168,
        value_type=int,
        input_type='select',
        options=(
            ('24', N_('1 day (24 hours)')),
            ('72', N_('3 days (72 hours)')),
            ('168', N_('7 days (168 hours) - Default')),
            ('336', N_('14 days (336 hours)')),
            ('720', N_('30 days (720 hours)')),
        ),
    ),
    'detect_duration_tolerance_seconds': SettingDefinition(
        key='detect_duration_tolerance_seconds',
        title=N_('Schedule Time Margin'),
        description=N_(
            'Allowed difference between the scheduled talk time and the video recording length.'
        ),
        default_value=300.0,
        value_type=float,
        input_type='range',
        min_value=60.0,
        max_value=1800.0,
        step=30.0,
        options=(
            ('60.0', N_('Strict (1 minute)')),
            ('180.0', N_('Moderate (3 minutes)')),
            ('300.0', N_('Standard (5 minutes) - Default')),
            ('600.0', N_('Relaxed (10 minutes)')),
            ('900.0', N_('Wide (15 minutes)')),
            ('1800.0', N_('Maximum (30 minutes)')),
        ),
    ),
    'loudness_target_lufs': SettingDefinition(
        key='loudness_target_lufs',
        title=N_('Speech Volume Level'),
        description=N_(
            'Standardized loudness level for speech so all recorded talks have even, balanced audio.'
        ),
        default_value=-16.0,
        value_type=float,
        min_value=-70.0,
        max_value=-5.0,
        options=(
            ('-14.0', N_('Loud (-14 LUFS - for noisy venues or mobile)')),
            ('-16.0', N_('Standard Web (-16 LUFS - Recommended / Default)')),
            ('-18.0', N_('Cinematic (-18 LUFS)')),
            ('-23.0', N_('European Broadcast (-23 LUFS - EBU R128)')),
            ('-24.0', N_('US Broadcast (-24 LUFS - ATSC A/85)')),
        ),
    ),
    'default_preview_preset': SettingDefinition(
        key='default_preview_preset',
        title=N_('Draft Video Preview Quality'),
        description=N_(
            'Quality and resolution profile used for generating quick draft previews in the editor.'
        ),
        default_value='small_video',
        value_type=str,
        options=(
            ('small_video', N_('Standard Draft (320x180, Fastest) - Default')),
            ('big_video', N_('High Detail Draft (640x360, Sharper)')),
        ),
    ),
    'default_transcode_preset': SettingDefinition(
        key='default_transcode_preset',
        title=N_('Final Video Export Quality'),
        description=N_(
            'Resolution and quality profile used when rendering the finished published video.'
        ),
        default_value='1080p_default',
        value_type=str,
        options=(
            ('480p', N_('SD (480p)')),
            ('720p', N_('HD (720p, Standard)')),
            ('1080p_default', N_('Full HD (1080p, High Quality) - Default')),
            ('1440p', N_('QHD (1440p)')),
            # ("4k_master", "Ultra HD (4K Master)"),
        ),
    ),
}

EXCLUDED_SETTING_KEYS: frozenset[str] = frozenset(
    {
        'postgres_user',
        'postgres_password',
        'postgres_host',
        'postgres_port',
        'postgres_db',
        'database_url',
        'redis_url',
        'session_secret',
        'jwt_algorithm',
        'data_dir',
        'ingest_roots',
        'storage_backend',
        'smtp_password',
    }
)


def _cast_setting_value(key: str, raw_val: str, default: Any = None) -> Any:
    defn = SYSTEM_SETTING_DEFINITIONS.get(key)
    fallback = (
        default if default is not None else (defn.default_value if defn else raw_val)
    )
    v_type = (
        defn.value_type if defn else (type(default) if default is not None else str)
    )
    try:
        if v_type is float:
            val = float(raw_val)
            if not math.isfinite(val):
                raise ValueError
            return val
        return v_type(raw_val)
    except ValueError, TypeError:
        return fallback


def get_setting(key: str, default: Any = None, db: Any = None) -> Any:
    """Resolve a configuration setting, checking DB overrides before falling back to defaults."""
    normalized_key = key.strip().lower()
    if normalized_key in EXCLUDED_SETTING_KEYS:
        return getattr(settings, normalized_key, default)

    try:
        from .models import SystemSetting

        if db is not None:
            row = db.get(SystemSetting, normalized_key)
        else:
            from .db import new_session

            with new_session() as session:
                row = session.get(SystemSetting, normalized_key)
        if (
            row is not None
            and isinstance(row, SystemSetting)
            and isinstance(row.value, str)
        ):
            return _cast_setting_value(normalized_key, row.value, default)
    except (SQLAlchemyError, ValueError, TypeError) as exc:
        logger.warning(
            "Database lookup failed for setting '%s': %s", normalized_key, exc
        )

    if default is not None:
        return default
    if hasattr(settings, normalized_key):
        return getattr(settings, normalized_key)
    defn = SYSTEM_SETTING_DEFINITIONS.get(normalized_key)
    return defn.default_value if defn else None


settings = Settings()
