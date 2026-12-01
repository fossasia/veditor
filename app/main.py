import json
from collections.abc import MutableMapping
from http import HTTPStatus
from pathlib import Path
from typing import Annotated
from urllib.parse import parse_qs

from fastapi import Depends, FastAPI, HTTPException, Request, Response
from fastapi.responses import JSONResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles
from sqlalchemy import text
from sqlalchemy.orm import Session
from starlette.datastructures import MutableHeaders
from starlette.exceptions import HTTPException as StarletteHTTPException

from .config import settings
from .db import get_db
from .i18n import (
    LOCALE_COOKIE_NAME,
    SUPPORTED_LOCALES,
    LocaleMiddleware,
    load_js_catalog_script,
)
from .queue import redis_conn
from .routes import admin, auth, client, events, jobs, ops, reviews, studio, talks
from .ui.templating import templates


app = FastAPI(title='VEditor API')
app.add_middleware(LocaleMiddleware)


def _get_effective_q(
    accept_items: list[tuple[str, float]], mime: str
) -> tuple[int, float]:
    target_type, _ = mime.split('/')
    best_spec = -1
    best_q = 0.0
    for pattern, q in accept_items:
        if pattern == mime:
            spec = 2
        elif pattern == f'{target_type}/*':
            spec = 1
        elif pattern == '*/*':
            spec = 0
        else:
            continue
        if spec > best_spec:
            best_spec = spec
            best_q = q
        elif spec == best_spec:
            best_q = max(best_q, q)
    return best_spec, best_q


def _prefers_html(accept: str | None) -> bool:
    if not accept:
        return False
    items: list[tuple[str, float]] = []
    for item in accept.split(','):
        parts = [p.strip() for p in item.split(';')]
        if not parts or not parts[0]:
            continue
        mime = parts[0].lower()
        q = 1.0
        for param in parts[1:]:
            if param.lower().startswith('q='):
                try:
                    q = float(param[2:])
                except ValueError:
                    q = 0.0
                break
        items.append((mime, max(0.0, min(1.0, q))))

    html_spec, html_q = _get_effective_q(items, 'text/html')
    xhtml_spec, xhtml_q = _get_effective_q(items, 'application/xhtml+xml')
    if (xhtml_q, xhtml_spec) > (html_q, html_spec):
        html_spec, html_q = xhtml_spec, xhtml_q

    json_spec, json_q = _get_effective_q(items, 'application/json')

    if html_q <= 0.0:
        return False
    if html_q > json_q:
        return True
    if html_q == json_q:
        return html_spec > json_spec
    return False


def _add_vary_accept(headers: MutableHeaders | MutableMapping[str, str]) -> None:
    vary_key = next((k for k in headers if k.lower() == 'vary'), None)
    if not vary_key:
        headers['Vary'] = 'Accept'
        return
    tokens = [t.strip() for t in headers[vary_key].split(',') if t.strip()]
    if not any(t.lower() == 'accept' for t in tokens):
        tokens.append('Accept')
        headers[vary_key] = ', '.join(tokens)


@app.exception_handler(404)
async def not_found_handler(request: Request, exc: Exception) -> Response:
    http_exc = exc if isinstance(exc, StarletteHTTPException) else None
    exc_headers = dict(http_exc.headers or {}) if http_exc else {}

    if _prefers_html(request.headers.get('accept')):
        response = templates.TemplateResponse(
            request, '404.html.jinja', {}, status_code=404
        )
        for k, v in exc_headers.items():
            if k.lower() not in ('content-type', 'content-length'):
                response.headers[k] = v
        _add_vary_accept(response.headers)
        return response

    _add_vary_accept(exc_headers)
    return JSONResponse(
        {'detail': http_exc.detail if http_exc else 'Not Found'},
        status_code=404,
        headers=exc_headers,
    )


_STATIC_DIR = Path(__file__).parent / 'ui' / 'static'
app.mount('/static', StaticFiles(directory=_STATIC_DIR), name='static')

app.include_router(admin.router)
app.include_router(auth.router)
app.include_router(client.router)
app.include_router(events.router)
app.include_router(ops.router)
app.include_router(talks.router)
app.include_router(reviews.router)
app.include_router(jobs.router)
app.include_router(studio.router)


@app.get('/', include_in_schema=False)
def root(request: Request) -> RedirectResponse:
    root_path = request.scope.get('root_path', '').rstrip('/')
    return RedirectResponse(url=f'{root_path}/studio')


@app.get('/favicon.ico', include_in_schema=False)
def favicon() -> Response:
    return Response(status_code=204)


@app.get('/i18n/{locale}.js', include_in_schema=False)
def get_i18n_script(locale: str) -> Response:
    normalized = locale.strip().replace('_', '-').lower()
    if normalized not in SUPPORTED_LOCALES:
        raise HTTPException(
            status_code=HTTPStatus.NOT_FOUND,
            detail='Locale not found',
        )
    return Response(
        content=load_js_catalog_script(normalized),
        media_type='application/javascript; charset=utf-8',
        headers={'Cache-Control': 'no-cache'},
    )


_MAX_LOCALE_BODY_BYTES = 1024


@app.post('/i18n/locale', include_in_schema=False)
async def set_locale(request: Request) -> JSONResponse:
    content_length = request.headers.get('content-length')
    if content_length is not None:
        try:
            declared_len = int(content_length)
        except ValueError:
            raise HTTPException(
                status_code=HTTPStatus.BAD_REQUEST,
                detail='Invalid Content-Length header',
            ) from None
        if declared_len > _MAX_LOCALE_BODY_BYTES:
            raise HTTPException(
                status_code=HTTPStatus.CONTENT_TOO_LARGE,
                detail='Payload too large',
            )

    chunks = bytearray()
    async for chunk in request.stream():
        if len(chunks) + len(chunk) > _MAX_LOCALE_BODY_BYTES:
            raise HTTPException(
                status_code=HTTPStatus.CONTENT_TOO_LARGE,
                detail='Payload too large',
            )
        chunks.extend(chunk)

    try:
        body_text = bytes(chunks).decode('utf-8')
    except UnicodeDecodeError:
        raise HTTPException(
            status_code=HTTPStatus.BAD_REQUEST,
            detail='Invalid UTF-8 payload',
        ) from None

    content_type = request.headers.get('content-type', '').lower()
    raw_locale: object = None
    if 'application/json' in content_type:
        try:
            payload = json.loads(body_text)
        except json.JSONDecodeError, ValueError:
            raise HTTPException(
                status_code=HTTPStatus.BAD_REQUEST,
                detail='Invalid JSON payload',
            ) from None
        if isinstance(payload, dict):
            raw_locale = payload.get('locale')
    elif 'application/x-www-form-urlencoded' in content_type:
        parsed_form = parse_qs(body_text, keep_blank_values=True)
        values = parsed_form.get('locale')
        raw_locale = values[0] if values else None
    else:
        raise HTTPException(
            status_code=HTTPStatus.BAD_REQUEST,
            detail='Unsupported content type',
        )

    locale = (
        raw_locale.strip().replace('_', '-').lower()
        if isinstance(raw_locale, str)
        else ''
    )
    if locale not in SUPPORTED_LOCALES:
        raise HTTPException(
            status_code=HTTPStatus.BAD_REQUEST,
            detail='Unsupported locale',
        )

    is_secure = (request.url.scheme == 'https') or settings.is_production
    response = JSONResponse({'locale': locale})
    response.set_cookie(
        key=LOCALE_COOKIE_NAME,
        value=locale,
        max_age=365 * 24 * 3600,
        httponly=True,
        samesite='lax',
        secure=is_secure,
        path='/',
    )
    return response


@app.get('/health')
def health_check(db: Annotated[Session, Depends(get_db)]) -> dict[str, str]:
    redis_conn.ping()
    db.execute(text('SELECT 1'))
    return {'status': 'ok'}
