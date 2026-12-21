"""Core internationalization helpers and per-request ASGI locale middleware."""

from __future__ import annotations

import gettext as gettext_module
import io
import json
import math
from contextvars import ContextVar, Token
from functools import lru_cache
from pathlib import Path

from babel.messages.catalog import Catalog
from babel.messages.mofile import write_mo
from babel.messages.pofile import read_po
from starlette.datastructures import MutableHeaders
from starlette.requests import HTTPConnection
from starlette.types import ASGIApp, Message, Receive, Scope, Send


DEFAULT_LOCALE = 'en'
SUPPORTED_LOCALES: dict[str, str] = {
    'en': 'English',
    'de': 'Deutsch',
}
LOCALE_COOKIE_NAME = 'veditor_lang'
LOCALE_DOMAIN = 'veditor'

_LOCALES_DIR = Path(__file__).parent / 'locales'
_NULL_TRANSLATIONS = gettext_module.NullTranslations()

_current_locale: ContextVar[str] = ContextVar('veditor_locale', default=DEFAULT_LOCALE)
_current_translations: ContextVar[gettext_module.NullTranslations | None] = ContextVar(
    'veditor_translations', default=None
)


def _normalize_locale(raw: str | None) -> str | None:
    if not raw or not isinstance(raw, str):
        return None
    cleaned = raw.strip().replace('_', '-').lower()
    if not cleaned:
        return None
    if cleaned in SUPPORTED_LOCALES:
        return cleaned
    primary = cleaned.split('-', 1)[0]
    if primary in SUPPORTED_LOCALES:
        return primary
    return None


def parse_accept_language(header: str | None) -> str:
    """Return the highest-priority supported locale from an Accept-Language header."""
    if not header:
        return DEFAULT_LOCALE

    candidates: list[tuple[float, int, str]] = []
    excluded: set[str] = set()
    wildcard_q: float | None = None

    for index, item in enumerate(header.split(',')):
        parts = [part.strip() for part in item.split(';') if part.strip()]
        if not parts:
            continue
        tag = parts[0]

        q = 1.0
        for param in parts[1:]:
            if param.lower().startswith('q='):
                try:
                    q = float(param[2:])
                except ValueError:
                    q = -1.0
                break
        if not math.isfinite(q) or q < 0.0 or q > 1.0:
            continue

        if tag == '*':
            if q > 0.0:
                wildcard_q = q if wildcard_q is None else max(wildcard_q, q)
            continue

        if q == 0.0:
            matched_excluded = _normalize_locale(tag)
            if matched_excluded is not None:
                excluded.add(matched_excluded)
            continue

        candidates.append((q, -index, tag))

    for _q, _neg_index, tag in sorted(candidates, reverse=True):
        matched = _normalize_locale(tag)
        if matched is not None and matched not in excluded:
            return matched

    if wildcard_q is not None:
        for code in SUPPORTED_LOCALES:
            if code not in excluded:
                return code

    return DEFAULT_LOCALE


def resolve_locale(cookie_locale: str | None, accept_language: str | None) -> str:
    """Resolve the active locale from cookie preference, then Accept-Language."""
    if cookie_locale:
        cleaned = cookie_locale.strip().replace('_', '-').lower()
        if cleaned in SUPPORTED_LOCALES:
            return cleaned
    return parse_accept_language(accept_language)


def _load_po_catalog(locale: str) -> Catalog | None:
    if locale == DEFAULT_LOCALE or locale not in SUPPORTED_LOCALES:
        return None
    po_path = _LOCALES_DIR / locale / 'LC_MESSAGES' / f'{LOCALE_DOMAIN}.po'
    if not po_path.is_file():
        return None
    # storage-boundary-exempt: read bundled i18n .po catalog
    with po_path.open('rb') as po_file:
        return read_po(po_file, locale=locale, domain=LOCALE_DOMAIN)


@lru_cache(maxsize=16)
def load_translations(locale: str) -> gettext_module.NullTranslations:
    """Compile a .po catalog in memory and cache its GNUTranslations object."""
    catalog = _load_po_catalog(locale)
    if catalog is None:
        return _NULL_TRANSLATIONS
    mo_buffer = io.BytesIO()
    write_mo(mo_buffer, catalog)
    mo_buffer.seek(0)
    return gettext_module.GNUTranslations(mo_buffer)


def build_js_entries(catalog: Catalog) -> dict[str, str | list[str]]:
    """Return translated JS-scoped entries from a Babel message catalog."""
    entries: dict[str, str | list[str]] = {}
    for message in catalog:
        if not message.id or message.fuzzy:
            continue
        is_js = any(
            loc_file.replace('\\', '/').startswith('app/ui/static/js/')
            for loc_file, _lineno in message.locations
        )
        if not is_js:
            continue

        if isinstance(message.id, tuple):
            singular = message.id[0]
            if isinstance(message.string, tuple) and any(message.string):
                entries[singular] = [
                    text or message.id[min(idx, len(message.id) - 1)]
                    for idx, text in enumerate(message.string)
                ]
        elif (
            isinstance(message.id, str)
            and isinstance(message.string, str)
            and message.string
        ):
            entries[message.id] = message.string
    return entries


@lru_cache(maxsize=16)
def load_js_catalog_script(locale: str) -> str:
    """Build and cache the browser JS dictionary script for a supported locale."""
    catalog = _load_po_catalog(locale)
    if catalog is None:
        return 'window.VEDITOR_I18N = {};\n'
    payload = json.dumps(
        build_js_entries(catalog), ensure_ascii=False, sort_keys=True, indent=2
    )
    plural_expr = catalog.plural_expr
    gettext_module.c2py(plural_expr)
    return (
        f'window.VEDITOR_I18N = {payload};\n'
        f'window.VEDITOR_I18N_PLURAL = function(n) {{ return Number({plural_expr}); }};\n'
    )


def set_current_locale(
    locale: str,
) -> tuple[Token[str], Token[gettext_module.NullTranslations | None]]:
    """Bind the active locale and translation catalog for the current context."""
    active = locale if locale in SUPPORTED_LOCALES else DEFAULT_LOCALE
    translations = load_translations(active)
    return (
        _current_locale.set(active),
        _current_translations.set(translations),
    )


def reset_current_locale(
    tokens: tuple[Token[str], Token[gettext_module.NullTranslations | None]],
) -> None:
    """Restore previous locale ContextVars at the end of a request."""
    locale_token, translations_token = tokens
    _current_locale.reset(locale_token)
    _current_translations.reset(translations_token)


def get_current_locale() -> str:
    """Return the active locale code for the current request context."""
    return _current_locale.get()


def _get_translations() -> gettext_module.NullTranslations:
    return _current_translations.get() or _NULL_TRANSLATIONS


def gettext(message: str) -> str:
    return _get_translations().gettext(message)


def ngettext(singular: str, plural: str, n: int) -> str:
    return _get_translations().ngettext(singular, plural, n)


def pgettext(context: str, message: str) -> str:
    return _get_translations().pgettext(context, message)


def npgettext(context: str, singular: str, plural: str, n: int) -> str:
    return _get_translations().npgettext(context, singular, plural, n)


_ = gettext


class LocaleMiddleware:
    """Pure ASGI middleware that binds the request locale without buffering streams."""

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope['type'] != 'http':
            await self.app(scope, receive, send)
            return

        conn = HTTPConnection(scope)
        locale = resolve_locale(
            cookie_locale=conn.cookies.get(LOCALE_COOKIE_NAME),
            accept_language=conn.headers.get('accept-language'),
        )

        async def send_with_vary(message: Message) -> None:
            if message['type'] == 'http.response.start':
                headers = MutableHeaders(scope=message)
                content_type = headers.get('content-type', '').lower()
                if 'text/html' in content_type:
                    existing = headers.get('vary', '')
                    vary_tokens = [t.strip() for t in existing.split(',') if t.strip()]
                    lowered = {t.lower() for t in vary_tokens}
                    for needed in ('Cookie', 'Accept-Language'):
                        if needed.lower() not in lowered:
                            vary_tokens.append(needed)
                            lowered.add(needed.lower())
                    headers['Vary'] = ', '.join(vary_tokens)
            await send(message)

        tokens = set_current_locale(locale)
        try:
            await self.app(scope, receive, send_with_vary)
        finally:
            reset_current_locale(tokens)
