import http.cookiejar
import logging
import re
import tempfile
import urllib.error
import urllib.parse
import urllib.request
import uuid
from contextlib import closing
from decimal import ROUND_CEILING, Decimal
from html.parser import HTMLParser
from http.client import HTTPResponse
from pathlib import Path
from typing import BinaryIO
from urllib.request import Request

import av

from .config import settings
from .i18n import gettext as _
from .schemas import RecordingIngestRequest
from .storage import StorageBackend


logger = logging.getLogger(__name__)

MAX_CONFIRM_HTML_BYTES = 1024 * 1024
_UTF8_BOM = b'\xef\xbb\xbf'
_HTML_SNIFF_PREFIXES = (b'<!doctype', b'<html', b'<?xml', b'<!--')
_HTML_SNIFF_MAX_LEN = max(len(prefix) for prefix in _HTML_SNIFF_PREFIXES)


class IngestPathRejectedError(ValueError):
    pass


class BumperUploadTooLargeError(ValueError):
    pass


class InsufficientStorageError(Exception):
    def __init__(self, required_bytes: int, available_bytes: int):
        self.required_bytes = required_bytes
        self.available_bytes = available_bytes
        super().__init__(
            f'Insufficient storage: required {required_bytes} bytes, but only {available_bytes} bytes available'
        )


def validate_media_file(path: Path) -> None:
    try:
        with av.open(str(path)) as container:
            has_video = any(s.type == 'video' for s in container.streams)
    except av.FFmpegError as exc:
        raise IngestPathRejectedError(
            _('Invalid media file: %(error)s') % {'error': exc}
        ) from exc

    if not has_video:
        raise IngestPathRejectedError(
            _('File is not a valid video (no video stream found)')
        )


def stage_recording(
    talk_id: int, payload: RecordingIngestRequest, backend: StorageBackend
) -> str:
    path_str = payload.source_path or payload.relative_key
    if path_str is None:
        raise IngestPathRejectedError(
            'exactly one of source_path or relative_key is required'
        )
    if '\0' in path_str:
        raise IngestPathRejectedError('Invalid path')

    target_path = Path(path_str)
    resolved_path = None

    # Resolve against roots
    roots = [Path(r).resolve() for r in settings.ingest_roots]

    matched_root = None
    if payload.source_path:
        if not target_path.is_absolute():
            raise IngestPathRejectedError('source_path must be absolute')
        try:
            candidate = target_path.resolve(strict=True)
            for root in roots:
                if candidate.is_relative_to(root):
                    resolved_path = candidate
                    matched_root = root
                    break
        except OSError, RuntimeError:
            pass
    else:
        if target_path.is_absolute():
            raise IngestPathRejectedError('relative_key must be relative')
        for root in roots:
            try:
                candidate = (root / target_path).resolve(strict=True)
                if candidate.is_relative_to(root):
                    resolved_path = candidate
                    matched_root = root
                    break
            except OSError, RuntimeError:
                pass

    if not resolved_path or not resolved_path.is_file() or not matched_root:
        raise IngestPathRejectedError('Invalid or missing ingest path')

    file_size = resolved_path.stat().st_size
    required_bytes = int(
        (
            Decimal(file_size) * Decimal(str(settings.disk_guard_multiplier))
        ).to_integral_value(rounding=ROUND_CEILING)
    )
    available_bytes = backend.free_bytes()
    if available_bytes < required_bytes:
        raise InsufficientStorageError(
            required_bytes=required_bytes,
            available_bytes=available_bytes,
        )

    validate_media_file(resolved_path)

    rel_path = resolved_path.relative_to(matched_root)
    key = f'{talk_id}/raw/{rel_path}'
    backend.put(key=key, source=resolved_path)
    return key


def get_upload_staging_dir() -> Path:
    base = (
        Path(settings.ingest_roots[0])
        if settings.ingest_roots
        else Path(tempfile.gettempdir()) / 'veditor_staging'
    ).resolve()
    # storage-boundary-exempt: upload staging directory
    base.mkdir(parents=True, exist_ok=True)
    return base


def get_bumper_staging_dir() -> Path:
    base = get_upload_staging_dir() / 'bumpers'
    # storage-boundary-exempt: bumper staging directory
    base.mkdir(parents=True, exist_ok=True)
    return base


def stage_uploaded_bumper(
    file_obj: BinaryIO,
    filename: str | None,
    prefix: str,
    *,
    validate_media: bool = False,
) -> Path:
    """Write and validate an uploaded bumper before removing superseded files."""
    staging_dir = get_bumper_staging_dir()
    ext = Path(filename or 'bumper.mp4').suffix or '.mp4'
    existing_before = [p for p in staging_dir.glob(f'{prefix}*') if p.is_file()]
    temp_path = (staging_dir / f'.tmp_{prefix}{uuid.uuid4().hex}{ext}').resolve()
    staged_path = (staging_dir / f'{prefix}{uuid.uuid4().hex}{ext}').resolve()

    max_size = settings.max_bumper_upload_size_bytes
    total_bytes = 0
    promoted = False
    try:
        # storage-boundary-exempt: bumper staging upload
        with open(temp_path, 'wb') as f_out:
            while chunk := file_obj.read(1024 * 1024):
                total_bytes += len(chunk)
                if total_bytes > max_size:
                    raise BumperUploadTooLargeError(
                        _(
                            'Bumper file exceeds maximum allowed size of %(max_size)s bytes'
                        )
                        % {'max_size': max_size}
                    )
                f_out.write(chunk)

        if validate_media:
            validate_media_file(temp_path)

        temp_path.replace(staged_path)
        promoted = True
    finally:
        if not promoted:
            for path in (temp_path, staged_path):
                try:
                    # storage-boundary-exempt: bumper staging cleanup
                    path.unlink(missing_ok=True)
                except OSError as exc:
                    logger.warning('Failed cleaning up bumper %s: %s', path, exc)

    # Only delete files that existed before this upload started, so a slower
    # request cannot delete a newer upload that completed first.
    for previous_path in existing_before:
        if previous_path != staged_path:
            try:
                # storage-boundary-exempt: remove superseded bumper staging upload
                previous_path.unlink(missing_ok=True)
            except OSError as exc:
                logger.warning(
                    'Failed removing superseded bumper %s: %s', previous_path, exc
                )

    return staged_path


def stage_custom_clip(
    talk_id: int,
    path_str: str,
    stage: str,
    backend: StorageBackend,
    *,
    recording_id: int | None = None,
) -> str:
    """Validate a custom clip path against ingest roots and media constraints,

    then stage it into {talk_id}/{stage}/{stage}.mp4 in storage.
    """
    if not path_str or '\0' in path_str:
        raise IngestPathRejectedError(_('Invalid path'))

    roots = [Path(r).resolve() for r in settings.ingest_roots]
    resolved_path = None
    target_path = Path(path_str)
    staged_prefix = (
        f'rec_bumper_{recording_id}_{stage}_'
        if recording_id is not None
        else f'bumper_{talk_id}_{stage}_'
    )
    if target_path.is_absolute():
        try:
            candidate = target_path.resolve(strict=True)
            for root in roots:
                if candidate.is_relative_to(root):
                    resolved_path = candidate
                    break
        except OSError, RuntimeError:
            pass
    elif (
        len(target_path.parts) == 2
        and target_path.parts[0] == 'bumpers'
        and target_path.name.startswith(staged_prefix)
    ):
        bumper_root = get_bumper_staging_dir().parent.resolve()
        try:
            candidate = (bumper_root / target_path).resolve(strict=True)
            if candidate.is_relative_to(bumper_root):
                resolved_path = candidate
        except OSError, RuntimeError:
            pass
    else:
        raise IngestPathRejectedError(
            _('custom_%(stage)s_path must be an absolute ingest path or staging key')
            % {'stage': stage}
        )

    if not resolved_path or not resolved_path.is_file():
        raise IngestPathRejectedError(
            _('Invalid or missing custom %(stage)s path: outside allowed ingest roots')
            % {'stage': stage}
        )

    validate_media_file(resolved_path)

    key = f'{talk_id}/{stage}/{stage}.mp4'
    if recording_id is not None:
        # Preserve shared staged recording bumper for remaining talks and retries.
        backend.link_or_copy(key=key, source=resolved_path)
    else:
        backend.put(key=key, source=resolved_path)
    return key


def resolve_direct_media_url(url: str) -> str:
    """Normalize common cloud storage share URLs (Dropbox, Google Drive, Nextcloud)

    to direct download streams. Direct media links are returned unchanged.
    """
    clean_url = url.strip()
    parsed = urllib.parse.urlsplit(clean_url)
    host = parsed.netloc.lower()

    # Dropbox share links: ensure dl=1
    if 'dropbox.com' in host:
        qs = urllib.parse.parse_qs(parsed.query, keep_blank_values=True)
        qs['dl'] = ['1']
        new_query = urllib.parse.urlencode(qs, doseq=True)
        return urllib.parse.urlunsplit(parsed._replace(query=new_query))

    # Google Drive share links: convert to export/download endpoint
    if 'drive.google.com' in host:
        file_id = None
        match = re.search(r'/file/d/([a-zA-Z0-9_-]+)', parsed.path)
        if match:
            file_id = match.group(1)
        elif 'id' in urllib.parse.parse_qs(parsed.query):
            file_id = urllib.parse.parse_qs(parsed.query)['id'][0]

        if file_id:
            return f'https://drive.google.com/uc?export=download&id={file_id}&confirm=t'

    # Nextcloud / ownCloud share links (e.g. /s/<token> -> /s/<token>/download)
    if re.search(r'/s/[a-zA-Z0-9_-]+/?$', parsed.path):
        clean_path = parsed.path.rstrip('/') + '/download'
        return urllib.parse.urlunsplit(parsed._replace(path=clean_path))

    return clean_url


class _DriveFormParser(HTMLParser):
    """Extract confirmation form action and hidden parameters from Google Drive virus scan warning pages."""

    def __init__(self) -> None:
        super().__init__()
        self.action: str | None = None
        self.inputs: dict[str, str] = {}
        self.in_form = False
        self.download_link: str | None = None

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        attr_dict = {k: v or '' for k, v in attrs}
        if tag == 'form':
            action = attr_dict.get('action', '')
            form_id = attr_dict.get('id', '')
            if 'download' in action or form_id == 'download-form':
                self.action = action
                self.in_form = True
        elif tag == 'input' and self.in_form:
            name = attr_dict.get('name')
            val = attr_dict.get('value', '')
            if name:
                self.inputs[name] = val
        elif tag == 'a':
            href = attr_dict.get('href', '')
            if 'export=download' in href or 'confirm=' in href:
                self.download_link = href

    def handle_endtag(self, tag: str) -> None:
        if tag == 'form':
            self.in_form = False


def download_media_url(url: str, output_path: Path) -> Path:
    """Download a video file directly from an HTTP/HTTPS URL into output_path.

    Streams the file chunk-by-chunk using the Python standard library with zero
    external dependencies. Automatically resolves common cloud storage share URLs
    (Dropbox, Google Drive, Nextcloud) to direct streams and enforces timeout,
    content validation, and maximum file size boundaries.

    Returns the path to the downloaded file.
    """
    resolved_url = resolve_direct_media_url(url)
    # storage-boundary-exempt: upload staging directory
    output_path.parent.mkdir(parents=True, exist_ok=True)

    temp_target = output_path.with_suffix(
        output_path.suffix + f'.part_{uuid.uuid4().hex[:8]}'
    )
    max_bytes = settings.max_url_download_bytes

    cookie_jar = http.cookiejar.CookieJar()
    opener = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(cookie_jar))

    headers = {
        'User-Agent': (
            'Mozilla/5.0 (Windows NT 10.0; Win64; x64) '
            'AppleWebKit/537.36 (KHTML, like Gecko) '
            'Chrome/123.0.0.0 Safari/537.36'
        ),
        'Accept': '*/*',
        'Accept-Language': 'en-US,en;q=0.9',
    }

    req = Request(resolved_url, headers=headers)
    chunk_size = 64 * 1024  # 64 KB chunk

    def _write_media_stream(active_resp: HTTPResponse) -> None:
        downloaded_bytes = 0
        bom_buf = bytearray()
        bom_done = False
        skip_whitespace = True
        sniff_buf = bytearray()
        sniff_done = False
        # storage-boundary-exempt: write downloaded media stream to staging file
        with open(temp_target, 'wb') as f_out:
            while True:
                chunk = active_resp.read(chunk_size)
                if not chunk:
                    break
                downloaded_bytes += len(chunk)
                if downloaded_bytes > max_bytes:
                    raise ValueError(
                        f'Download exceeded maximum allowed size of {max_bytes} bytes'
                    )
                if not sniff_done:
                    data = chunk
                    if not bom_done:
                        needed = len(_UTF8_BOM) - len(bom_buf)
                        probe = bytes(bom_buf) + data[:needed]
                        if probe == _UTF8_BOM:
                            data = data[needed:]
                            bom_buf.clear()
                            bom_done = True
                        elif _UTF8_BOM.startswith(probe):
                            bom_buf.extend(data[:needed])
                            data = b''
                        else:
                            data = bytes(bom_buf) + data
                            bom_buf.clear()
                            bom_done = True
                    if skip_whitespace and data:
                        data = data.lstrip()
                        if data:
                            skip_whitespace = False
                    if not skip_whitespace and data:
                        remaining = _HTML_SNIFF_MAX_LEN - len(sniff_buf)
                        sniff_buf.extend(data[:remaining].lower())
                        sniff_bytes = bytes(sniff_buf)
                        if any(
                            sniff_bytes.startswith(prefix)
                            for prefix in _HTML_SNIFF_PREFIXES
                        ):
                            raise ValueError(
                                'URL response contains HTML web markup rather than a video file. '
                                'Please provide a direct media file URL, Google Drive, or Dropbox link.'
                            )
                        if not any(
                            prefix.startswith(sniff_bytes)
                            for prefix in _HTML_SNIFF_PREFIXES
                        ):
                            sniff_done = True
                f_out.write(chunk)

        if downloaded_bytes == 0:
            raise ValueError(f"Downloaded media from '{url}' is empty (0 bytes)")

    def _open_url(request: Request) -> HTTPResponse:
        try:
            response: HTTPResponse = opener.open(request, timeout=120)
            return response
        except urllib.error.HTTPError as exc:
            exc.close()
            raise

    try:
        confirm_url: str | None = None
        with closing(_open_url(req)) as resp:
            # Handle Google Drive large-file virus scan confirmation page
            content_type = resp.headers.get('Content-Type', '').lower()
            if 'text/html' in content_type:
                resp_url = resp.geturl().lower()
                if (
                    'drive.google.com' in resolved_url
                    or 'drive.google.com' in resp_url
                    or 'drive.usercontent.google.com' in resp_url
                ):
                    base_url = resp.geturl() or resolved_url
                    confirm_limit = (
                        min(MAX_CONFIRM_HTML_BYTES, max_bytes)
                        if max_bytes > 0
                        else MAX_CONFIRM_HTML_BYTES
                    )
                    raw_body = resp.read(confirm_limit + 1)
                    if len(raw_body) > confirm_limit:
                        raise ValueError(
                            f'Google Drive confirmation page exceeded maximum allowed size of {confirm_limit} bytes'
                        )
                    body = raw_body.decode('utf-8', errors='ignore')
                    parser = _DriveFormParser()
                    parser.feed(body)
                    if parser.action:
                        action_url = urllib.parse.urljoin(base_url, parser.action)
                        parsed_action = urllib.parse.urlsplit(action_url)
                        merged_params: list[tuple[str, str]] = []
                        applied_inputs: set[str] = set()
                        for key, value in urllib.parse.parse_qsl(
                            parsed_action.query, keep_blank_values=True
                        ):
                            if key in parser.inputs:
                                if key not in applied_inputs:
                                    merged_params.append((key, parser.inputs[key]))
                                    applied_inputs.add(key)
                            else:
                                merged_params.append((key, value))
                        for key, value in parser.inputs.items():
                            if key not in applied_inputs:
                                merged_params.append((key, value))
                        confirm_url = urllib.parse.urlunsplit(
                            parsed_action._replace(
                                query=urllib.parse.urlencode(merged_params)
                            )
                        )
                    elif parser.download_link:
                        confirm_url = urllib.parse.urljoin(
                            base_url, parser.download_link
                        )
                    else:
                        raise ValueError(
                            'Google Drive returned an HTML page without a valid download confirmation action.'
                        )
                else:
                    parsed_netloc = urllib.parse.urlsplit(url).netloc.lower()
                    if 'youtube.com' in parsed_netloc or 'youtu.be' in parsed_netloc:
                        raise ValueError(
                            'YouTube watch/stream links are web pages, not direct video files. '
                            'Please provide a direct video URL (.mp4), Google Drive, or Dropbox link.'
                        )
                    raise ValueError(
                        f'The provided URL returned a web page ({content_type}) instead of a direct video stream. '
                        'Please ensure the link points directly to a video file, Google Drive, or Dropbox.'
                    )
            else:
                _write_media_stream(resp)

        if confirm_url is not None:
            req_confirm = Request(confirm_url, headers=headers)
            with closing(_open_url(req_confirm)) as confirm_resp:
                confirm_content_type = confirm_resp.headers.get(
                    'Content-Type', ''
                ).lower()
                if (
                    'text/html' in confirm_content_type
                    or 'application/xhtml+xml' in confirm_content_type
                ):
                    raise ValueError(
                        f'Google Drive confirmation returned a web page ({confirm_content_type}) instead of a direct video stream.'
                    )
                _write_media_stream(confirm_resp)

        # Atomically replace destination path
        temp_target.replace(output_path)
        return output_path

    except Exception:
        # Clean up partial download files
        # storage-boundary-exempt: cleanup partial download on failure
        temp_target.unlink(missing_ok=True)
        # storage-boundary-exempt: cleanup target output on failure
        output_path.unlink(missing_ok=True)
        raise
