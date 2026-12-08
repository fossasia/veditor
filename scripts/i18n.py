#!/usr/bin/env python3
"""Extract and update VEditor .pot and .po translation catalogs."""

from __future__ import annotations

import argparse
import sys
import tempfile
from pathlib import Path

from babel.messages.catalog import Catalog
from babel.messages.extract import DEFAULT_KEYWORDS, extract_from_dir
from babel.messages.pofile import read_po, write_po


REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from app.i18n import DEFAULT_LOCALE, LOCALE_DOMAIN, SUPPORTED_LOCALES


APP_DIR = REPO_ROOT / 'app'
LOCALES_DIR = APP_DIR / 'locales'
POT_PATH = LOCALES_DIR / f'{LOCALE_DOMAIN}.pot'

PY_JINJA_METHOD_MAP = [
    ('**.py', 'python'),
    ('ui/templates/**.html.jinja', 'jinja2'),
]
JS_METHOD_MAP = [('ui/static/js/**.js', 'javascript')]
EXTRACTION_OPTIONS_MAP: dict[str, dict[str, str]] = {
    '**.py': {'encoding': 'utf-8'},
    'ui/templates/**.html.jinja': {
        'encoding': 'utf-8',
        'newstyle_gettext': 'True',
        'silent': 'false',
    },
    'ui/static/js/**.js': {
        'encoding': 'utf-8',
        'jsx': 'False',
        'parse_template_string': 'True',
    },
}

JS_KEYWORDS = {
    't': None,
    'nt': (1, 2),
    'window.t': None,
    'window.nt': (1, 2),
}


def _write_po_atomic(path: Path, catalog: Catalog) -> None:
    """Write a catalog to a temporary file and atomically replace target."""
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path: Path | None = None
    try:
        with tempfile.NamedTemporaryFile(
            dir=path.parent, prefix=f'{path.name}.', suffix='.tmp', delete=False
        ) as tmp_file:
            tmp_path = Path(tmp_file.name)
            write_po(tmp_file, catalog, sort_by_file=True)
        tmp_path.replace(path)
    except Exception:
        if tmp_path is not None and tmp_path.exists():
            tmp_path.unlink()
        raise


def extract_pot() -> Catalog:
    """Extract translatable messages from app Python, Jinja, and JS files."""
    catalog = Catalog(project='VEditor', domain=LOCALE_DOMAIN, charset='utf-8')
    for active_map, keywords in (
        (PY_JINJA_METHOD_MAP, DEFAULT_KEYWORDS),
        (JS_METHOD_MAP, JS_KEYWORDS),
    ):
        for filename, lineno, message, comments, context in extract_from_dir(
            APP_DIR,
            method_map=active_map,
            options_map=EXTRACTION_OPTIONS_MAP,
            keywords=keywords,
        ):
            catalog.add(
                message,
                None,
                [(f'app/{filename.replace("\\", "/")}', lineno)],
                auto_comments=comments,
                context=context,
            )

    _write_po_atomic(POT_PATH, catalog)
    return catalog


def update_pos(pot: Catalog) -> None:
    """Create or update .po catalogs for every supported non-default locale."""
    for locale in SUPPORTED_LOCALES:
        if locale == DEFAULT_LOCALE:
            continue
        po_path = LOCALES_DIR / locale / 'LC_MESSAGES' / f'{LOCALE_DOMAIN}.po'
        if po_path.exists():
            with po_path.open('rb') as po_file:
                catalog = read_po(po_file, locale=locale, domain=LOCALE_DOMAIN)
        else:
            catalog = Catalog(
                locale=locale,
                domain=LOCALE_DOMAIN,
                project='VEditor',
                charset='utf-8',
            )
        catalog.update(pot, no_fuzzy_matching=True, update_creation_date=False)
        _write_po_atomic(po_path, catalog)


def main() -> int:
    parser = argparse.ArgumentParser(description='Manage VEditor translation catalogs.')
    parser.add_argument(
        'command',
        choices=('extract', 'update', 'all'),
        default='all',
        nargs='?',
        help='Catalog action to perform (default: all)',
    )
    args = parser.parse_args()

    if args.command == 'extract':
        extract_pot()
    elif args.command == 'update':
        if not POT_PATH.exists():
            pot = extract_pot()
        else:
            with POT_PATH.open('rb') as pot_file:
                pot = read_po(pot_file, domain=LOCALE_DOMAIN)
        update_pos(pot)
    else:
        pot = extract_pot()
        update_pos(pot)
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
