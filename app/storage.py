import logging
import os
import shutil
import tempfile
import uuid
from pathlib import Path
from typing import Protocol

from .config import settings


logger = logging.getLogger(__name__)


def _log_storage_failure(
    op: str, key: str, exc: BaseException, *, level: int = logging.ERROR
) -> None:
    parts = key.split('/', 2)
    talk_id = int(parts[0]) if parts and parts[0].isdigit() else None
    stage = parts[1] if len(parts) >= 2 else None
    logger.log(
        level,
        'Storage operation failed',
        extra={
            'event': 'storage_op_failed',
            'op': op,
            'talk_id': talk_id,
            'stage': stage,
            'error_type': type(exc).__name__,
            'errno': getattr(exc, 'errno', None),
        },
    )


class StorageKeyNotFoundError(FileNotFoundError):
    """Raised when a requested key is not found in the storage backend."""

    def __init__(self, key: str):
        super().__init__(f'Storage key not found: {key}')
        self.key = key


class StorageBackend(Protocol):
    """
    Storage backend for managing files.
    Keys should follow the convention: {talk_id}/{stage}/{filename}
    """

    def put(self, key: str, source: Path | bytes) -> None:
        """
        Store a file at the given key.
        If the key already exists, it is overwritten silently.
        """
        ...

    def link_or_copy(self, key: str, source: Path) -> None:
        """
        Store a file at the given key using a filesystem hardlink if possible,
        falling back to atomic copy if cross-filesystem or unsupported.
        """
        ...

    def get(self, key: str) -> Path:
        """
        Retrieve a file by key, returning a local readable Path.
        Raises StorageKeyNotFoundError if the key does not exist or is a prefix.
        """
        ...

    def url(self, key: str) -> str:
        """
        Return a URI or URL for the key.
        """
        ...

    def delete(self, key: str) -> None:
        """
        Delete a file or prefix by key.
        This operation is idempotent; deleting a missing key is a no-op.
        """
        ...

    def exists(self, key: str) -> bool:
        """
        Check if a file exists at the given key. Returns False for prefixes.
        """
        ...

    def list_keys(self, prefix: str = '') -> list[str]:
        """
        List all file keys matching the given prefix.
        """
        ...

    def free_bytes(self) -> int:
        """
        Return the available free space in bytes.
        """
        ...

    def total_bytes(self) -> int:
        """
        Return the total space in bytes.
        """
        ...

    def get_temp_dir(self) -> Path:
        """
        Return a directory path suitable for temporary scratch files.
        """
        ...


class LocalDiskBackend(StorageBackend):
    def __init__(self, data_dir: Path | str):
        self.data_dir = Path(data_dir).resolve()

    def get_temp_dir(self) -> Path:
        """Return a directory path suitable for temporary scratch files within data_dir."""
        tmp_dir = self.data_dir / 'tmp'
        tmp_dir.mkdir(parents=True, exist_ok=True)
        return tmp_dir

    def _get_path(self, key: str) -> Path:
        """Resolve a key to its absolute path within the data directory."""
        # Prevent directory traversal attacks by ensuring the resolved path stays within
        # data_dir.
        path = (self.data_dir / key).resolve()
        if not path.is_relative_to(self.data_dir):
            raise ValueError(f'Invalid key: {key}')
        return path

    def put(self, key: str, source: Path | bytes) -> None:
        """
        Store a file at the given key via atomic write.
        Intermediate directories are created automatically.
        """
        target_path = self._get_path(key)
        target_path.parent.mkdir(parents=True, exist_ok=True)

        if (
            isinstance(source, Path)
            and source.is_file()
            and (
                source.is_relative_to(self.get_temp_dir())
                or source.resolve().is_relative_to(self.get_temp_dir())
            )
        ):
            shutil.move(str(source), str(target_path))
            return

        # Write to a temporary file in the same directory, then rename atomically
        with tempfile.NamedTemporaryFile(delete=False, dir=target_path.parent) as tmp:
            try:
                if isinstance(source, bytes):
                    tmp.write(source)
                else:
                    with open(source, 'rb') as f_in:
                        shutil.copyfileobj(f_in, tmp)
            except Exception as exc:
                tmp.close()
                Path(tmp.name).unlink(missing_ok=True)
                _log_storage_failure('put', key, exc)
                raise

        try:
            os.replace(tmp.name, target_path)
        except Exception as exc:
            Path(tmp.name).unlink(missing_ok=True)
            _log_storage_failure('put', key, exc)
            raise

    def link_or_copy(self, key: str, source: Path) -> None:
        """
        Store a file at the given key using a filesystem hardlink if possible,
        falling back to atomic copy if cross-filesystem or unsupported.
        """
        target_path = self._get_path(key)
        target_path.parent.mkdir(parents=True, exist_ok=True)
        tmp_path = target_path.parent / f'.tmp.{uuid.uuid4().hex}'

        try:
            os.link(source, tmp_path)
            os.replace(tmp_path, target_path)
            return
        except OSError:
            tmp_path.unlink(missing_ok=True)

        # Fallback: atomic copy preserving source
        with tempfile.NamedTemporaryFile(delete=False, dir=target_path.parent) as tmp:
            try:
                with open(source, 'rb') as f_in:
                    shutil.copyfileobj(f_in, tmp)
            except Exception as exc:
                tmp.close()
                Path(tmp.name).unlink(missing_ok=True)
                _log_storage_failure('link_or_copy', key, exc)
                raise

        try:
            os.replace(tmp.name, target_path)
        except Exception as exc:
            Path(tmp.name).unlink(missing_ok=True)
            _log_storage_failure('link_or_copy', key, exc)
            raise

    def get(self, key: str) -> Path:
        """
        Retrieve a file by key, returning a local readable Path.
        Raises StorageKeyNotFoundError if the key does not exist or is a prefix.
        """
        path = self._get_path(key)
        if not path.is_file():
            raise StorageKeyNotFoundError(key)
        return path

    def url(self, key: str) -> str:
        """
        Return a file:// URI for the key.
        """
        path = self._get_path(key)
        return path.as_uri()

    def delete(self, key: str) -> None:
        """
        Delete a file or prefix by key. Idempotent.
        """
        path = self._get_path(key)
        if path.is_dir():
            shutil.rmtree(path)
        else:
            path.unlink(missing_ok=True)

    def exists(self, key: str) -> bool:
        """
        Check if a file exists at the given key. Returns False for prefixes.
        """
        path = self._get_path(key)
        return path.is_file()

    def list_keys(self, prefix: str = '') -> list[str]:
        """
        List all file keys matching the given prefix.
        """
        path = self._get_path(prefix)
        if not path.exists():
            return []
        if path.is_file():
            return [path.relative_to(self.data_dir).as_posix()]
        keys = []
        for p in sorted(path.rglob('*')):
            if p.is_file():
                keys.append(p.relative_to(self.data_dir).as_posix())
        return keys

    def free_bytes(self) -> int:
        """
        Return the available free space in bytes.
        """
        # Ensure the data directory exists so we can get its usage
        self.data_dir.mkdir(parents=True, exist_ok=True)
        return shutil.disk_usage(self.data_dir).free

    def total_bytes(self) -> int:
        """
        Return the total space in bytes.
        """
        self.data_dir.mkdir(parents=True, exist_ok=True)
        return shutil.disk_usage(self.data_dir).total


def get_storage_backend() -> StorageBackend:
    """FastAPI dependency returning the configured StorageBackend."""

    return LocalDiskBackend(settings.data_dir)


INTERMEDIATE_STAGES: tuple[str, ...] = (
    'cut',
    'preview',
    'assemble',
    'intro',
    'outro',
)


def cleanup_intermediates(storage: StorageBackend, talk_id: int) -> None:
    """Delete intermediate artifacts (cut, preview, assemble, intro, outro) for a talk.

    Safe and idempotent. Deletion failures are logged as warnings and not raised,
    ensuring cleanup never blocks or rolls back state transitions. raw/ is never touched.
    """
    for target in INTERMEDIATE_STAGES:
        try:
            storage.delete(f'{talk_id}/{target}')
        except (OSError, ValueError) as exc:
            logger.warning(
                'Failed to delete %s storage for talk %s: %s',
                target,
                talk_id,
                exc,
            )


def cleanup_bumpers(
    storage: StorageBackend,
    talk_id: int,
    custom_paths: tuple[str | None, ...] = (),
) -> None:
    """Delete bumper intermediate artifacts (intro, outro) for a talk once final video is generated."""
    for stage in ('intro', 'outro'):
        try:
            storage.delete(f'{talk_id}/{stage}')
        except (OSError, ValueError) as exc:
            logger.warning(
                'Failed to delete %s storage for talk %s: %s',
                stage,
                talk_id,
                exc,
            )
    from .ingest import get_bumper_staging_dir

    staging_dir = get_bumper_staging_dir().resolve()
    for path_str in custom_paths:
        if path_str:
            try:
                path = Path(path_str)
                p = (
                    staging_dir.parent / path if not path.is_absolute() else path
                ).resolve()
                if p.is_file() and p.is_relative_to(staging_dir):
                    p.unlink(missing_ok=True)
            except OSError as exc:
                logger.warning(
                    'Failed to delete staged bumper file %s: %s', path_str, exc
                )
