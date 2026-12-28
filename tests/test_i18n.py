from __future__ import annotations

import json
from datetime import UTC, date, datetime
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from babel.messages.catalog import Catalog
from babel.messages.pofile import read_po, write_po
from fastapi import FastAPI, Request, Response
from fastapi.responses import FileResponse, PlainTextResponse
from fastapi.testclient import TestClient

from app import i18n
from app.auth import CurrentUser
from app.consts import AuthRole
from app.main import app
from app.ui import templating
from scripts.i18n import LOCALES_DIR


def _write_test_po(base_dir: Path, locale: str) -> None:
    po_dir = base_dir / locale / 'LC_MESSAGES'
    po_dir.mkdir(parents=True, exist_ok=True)
    catalog = Catalog(locale=locale, domain=i18n.LOCALE_DOMAIN, charset='utf-8')
    catalog.add(
        'Sign In', 'Anmelden', locations=[('app/ui/templates/login.html.jinja', 1)]
    )
    catalog.add(
        'Hello %(name)s', 'Hallo %(name)s', locations=[('app/routes/auth.py', 1)]
    )
    catalog.add(
        ('%(num)d event', '%(num)d events'),
        ('%(num)d Ereignis', '%(num)d Ereignisse'),
        locations=[('app/ui/templates/events.html.jinja', 1)],
    )
    catalog.add(
        'Events',
        'Veranstaltungen',
        context='nav',
        locations=[('app/ui/templates/base.html.jinja', 1)],
    )
    catalog.add(
        'Save',
        'Speichern',
        locations=[('app/ui/static/js/studio.js', 12)],
    )
    with (po_dir / f'{i18n.LOCALE_DOMAIN}.po').open('wb') as po_file:
        write_po(po_file, catalog)


def _clear_i18n_caches() -> None:
    i18n.load_translations.cache_clear()
    i18n.load_js_catalog_script.cache_clear()


def test_parse_accept_language() -> None:
    assert i18n.parse_accept_language(None) == 'en'
    assert i18n.parse_accept_language('') == 'en'
    assert i18n.parse_accept_language('fr, es;q=0.9') == 'en'
    assert i18n.parse_accept_language('de-AT, en;q=0.8') == 'de'
    assert i18n.parse_accept_language('en;q=0.5, de;q=0.9') == 'de'
    assert i18n.parse_accept_language('de;q=0, en;q=0.5') == 'en'
    assert i18n.parse_accept_language('*;q=0.8, de-CH;q=0.4') == 'de'
    assert i18n.parse_accept_language('en;q=0, *;q=0.5') == 'de'
    assert i18n.parse_accept_language('*;q=0') == 'en'
    assert i18n.parse_accept_language('de;q=invalid, en;q=0.7') == 'en'
    assert i18n.parse_accept_language('de;q=nan, en;q=0.7') == 'en'
    assert i18n.parse_accept_language('de;q=inf, en;q=0.5') == 'en'
    assert i18n.parse_accept_language('de;q=1.5, en;q=0.5') == 'en'


def test_resolve_locale_precedence() -> None:
    assert i18n.resolve_locale('de', 'en-US,en;q=0.9') == 'de'
    assert i18n.resolve_locale('DE', 'en') == 'de'
    assert i18n.resolve_locale('zz', 'de-DE,en;q=0.5') == 'de'
    assert i18n.resolve_locale(None, None) == 'en'


def test_in_memory_po_jinja_rendering_and_html_escaping(tmp_path: Path) -> None:
    _write_test_po(tmp_path, 'de')
    template = templating._env.from_string(
        "{{ _('Sign In') }}|"
        "{{ _('Hello %(name)s', name=user_name) }}|"
        "{{ ngettext('%(num)d event', '%(num)d events', count) }}|"
        "{{ pgettext('nav', 'Events') }}|"
        '{% trans %}Sign In{% endtrans %}'
    )

    with patch.object(i18n, '_LOCALES_DIR', tmp_path):
        _clear_i18n_caches()
        try:
            tokens = i18n.set_current_locale('de')
            try:
                rendered_de = template.render(user_name='<Ada>', count=2)
            finally:
                i18n.reset_current_locale(tokens)

            assert rendered_de == (
                'Anmelden|Hallo &lt;Ada&gt;|2 Ereignisse|Veranstaltungen|Anmelden'
            )
            assert i18n.get_current_locale() == 'en'
            assert list(tmp_path.rglob('*.mo')) == []

            rendered_en = template.render(user_name='<Ada>', count=1)
            assert rendered_en == 'Sign In|Hello &lt;Ada&gt;|1 event|Events|Sign In'
        finally:
            _clear_i18n_caches()


def test_locale_middleware_isolation_and_streaming(tmp_path: Path) -> None:
    _write_test_po(tmp_path, 'de')
    sample_file = tmp_path / 'sample.bin'
    sample_file.write_bytes(b'veditor-media-bytes')

    probe_app = FastAPI()
    probe_app.add_middleware(i18n.LocaleMiddleware)

    @probe_app.get('/probe')
    def probe(request: Request) -> PlainTextResponse:
        ctx = templating.i18n_context_processor(request)
        return PlainTextResponse(f'{ctx["locale"]}:{i18n.gettext("Sign In")}')

    @probe_app.get('/stream')
    def stream_file() -> FileResponse:
        return FileResponse(sample_file, media_type='application/octet-stream')

    with patch.object(i18n, '_LOCALES_DIR', tmp_path):
        _clear_i18n_caches()
        try:
            client = TestClient(probe_app)

            res_de = client.get(
                '/probe', headers={'Cookie': f'{i18n.LOCALE_COOKIE_NAME}=de'}
            )
            assert res_de.status_code == 200
            assert res_de.text == 'de:Anmelden'

            res_header = client.get('/probe', headers={'Accept-Language': 'de-DE'})
            assert res_header.status_code == 200
            assert res_header.text == 'de:Anmelden'

            res_en = client.get('/probe', headers={'Accept-Language': 'en-US'})
            assert res_en.status_code == 200
            assert res_en.text == 'en:Sign In'

            res_stream = client.get(
                '/stream', headers={'Cookie': f'{i18n.LOCALE_COOKIE_NAME}=de'}
            )
            assert res_stream.status_code == 200
            assert res_stream.content == b'veditor-media-bytes'

            assert i18n.get_current_locale() == 'en'
        finally:
            _clear_i18n_caches()


def test_set_locale_and_in_memory_js_catalog_endpoints(tmp_path: Path) -> None:
    _write_test_po(tmp_path, 'de')
    client = TestClient(app)

    res_json = client.post('/i18n/locale', json={'locale': 'de'})
    assert res_json.status_code == 200
    assert res_json.json() == {'locale': 'de'}
    assert 'veditor_lang=de' in res_json.headers.get('set-cookie', '')

    res_form = client.post('/i18n/locale', data={'locale': 'en'})
    assert res_form.status_code == 200
    assert res_form.json() == {'locale': 'en'}
    assert 'veditor_lang=en' in res_form.headers.get('set-cookie', '')

    res_bad = client.post('/i18n/locale', json={'locale': 'xx'})
    assert res_bad.status_code == 400

    res_bad_json = client.post(
        '/i18n/locale',
        content=b'{bad-json',
        headers={'Content-Type': 'application/json'},
    )
    assert res_bad_json.status_code == 400

    res_bad_multipart = client.post(
        '/i18n/locale',
        content=b'not-a-multipart-body',
        headers={'Content-Type': 'multipart/form-data; boundary=missing'},
    )
    assert res_bad_multipart.status_code == 400

    res_too_large = client.post(
        '/i18n/locale',
        content=b'{"locale":"' + b'a' * 2048 + b'"}',
        headers={'Content-Type': 'application/json'},
    )
    assert res_too_large.status_code == 413

    with patch.object(i18n, '_LOCALES_DIR', tmp_path):
        _clear_i18n_caches()
        try:
            res_en_js = client.get('/i18n/en.js')
            assert res_en_js.status_code == 200
            assert 'javascript' in res_en_js.headers['content-type']
            assert res_en_js.text == 'window.VEDITOR_I18N = {};\n'

            res_de_js = client.get('/i18n/de.js')
            assert res_de_js.status_code == 200
            assert 'javascript' in res_de_js.headers['content-type']
            assert '"Save": "Speichern"' in res_de_js.text
            assert 'Sign In' not in res_de_js.text
            assert 'window.VEDITOR_I18N_PLURAL = function(n)' in res_de_js.text
        finally:
            _clear_i18n_caches()

    assert client.get('/i18n/xx.js').status_code == 404

    res_helper = client.get('/static/js/i18n.js')
    assert res_helper.status_code == 200
    assert 'window.t =' in res_helper.text

    res_404 = client.get(
        '/nonexistent-i18n-page',
        headers={'Accept': 'text/html', 'Accept-Language': 'de'},
    )
    assert res_404.status_code == 404
    vary_tokens = {
        v.strip().lower() for v in res_404.headers.get('vary', '').split(',')
    }
    assert {'accept', 'cookie', 'accept-language'}.issubset(vary_tokens)
    assert i18n.get_current_locale() == 'en'


def test_build_js_entries_and_no_mo_files_on_disk() -> None:
    catalog = Catalog(locale='de', domain=i18n.LOCALE_DOMAIN, charset='utf-8')
    catalog.add('Server Only', 'Nur Server', locations=[('app/routes/auth.py', 10)])
    catalog.add('Untranslated JS', '', locations=[('app/ui/static/js/studio.js', 5)])
    catalog.add(
        'Fuzzy JS',
        'Unscharf',
        locations=[('app/ui/static/js/studio.js', 8)],
        flags=['fuzzy'],
    )
    catalog.add('Save', 'Speichern', locations=[('app/ui/static/js/studio.js', 12)])
    catalog.add(
        ('%(num)d cut', '%(num)d cuts'),
        ('%(num)d Schnitt', '%(num)d Schnitte'),
        locations=[('app/ui/static/js/studio.js', 20)],
    )

    assert i18n.build_js_entries(catalog) == {
        'Save': 'Speichern',
        '%(num)d cut': ['%(num)d Schnitt', '%(num)d Schnitte'],
    }
    assert list(LOCALES_DIR.rglob('*.mo')) == []
    assert not Path('app/ui/static/i18n').exists()
    assert (LOCALES_DIR / 'de' / 'LC_MESSAGES' / 'veditor.po').is_file()


def test_base_topbar_renders_real_german_catalog() -> None:
    probe_app = FastAPI()
    probe_app.add_middleware(i18n.LocaleMiddleware)

    @probe_app.get('/topbar-anon')
    def topbar_anon(request: Request) -> Response:
        return templating.templates.TemplateResponse(
            request, 'base.html.jinja', {'user': None}
        )

    @probe_app.get('/topbar-admin')
    def topbar_admin(request: Request) -> Response:
        admin_user = CurrentUser(
            user_id=1,
            client_id=None,
            email='admin@example.com',
            display_name=None,
            role=AuthRole.ADMIN,
            source='cookie',
            event_ids=[],
        )
        request.state.user = admin_user
        return templating.templates.TemplateResponse(request, 'base.html.jinja', {})

    _clear_i18n_caches()
    client = TestClient(probe_app)

    anon_de = client.get(
        '/topbar-anon', headers={'Cookie': f'{i18n.LOCALE_COOKIE_NAME}=de'}
    )
    assert anon_de.status_code == 200
    assert '<html lang="de"' in anon_de.text
    assert '<script src="/i18n/de.js"></script>' in anon_de.text
    assert '<script src="/static/js/i18n.js"></script>' in anon_de.text
    assert 'id="locale-select"' in anon_de.text
    assert 'aria-label="Sprache"' in anon_de.text
    assert '<option value="de" selected>Deutsch</option>' in anon_de.text
    assert 'Vortrags-Dashboard' in anon_de.text
    assert 'Anmelden' in anon_de.text
    assert 'Registrieren' in anon_de.text
    assert 'Design umschalten' in anon_de.text

    admin_de = client.get(
        '/topbar-admin', headers={'Cookie': f'{i18n.LOCALE_COOKIE_NAME}=de'}
    )
    assert admin_de.status_code == 200
    assert 'Angemeldet als' in admin_de.text
    assert 'Dunkelmodus' in admin_de.text
    assert 'data-label-light="Hellmodus"' in admin_de.text
    assert 'data-title-light="Zum Hellmodus wechseln"' in admin_de.text
    assert 'Admin-Konsole' in admin_de.text
    assert 'Abmelden' in admin_de.text

    anon_en = client.get('/topbar-anon', headers={'Accept-Language': 'en'})
    assert anon_en.status_code == 200
    assert '<html lang="en"' in anon_en.text
    assert '<script src="/i18n/en.js"></script>' in anon_en.text
    assert '<script src="/static/js/i18n.js"></script>' in anon_en.text
    assert 'aria-label="Language"' in anon_en.text
    assert '<option value="en" selected>English</option>' in anon_en.text
    assert 'Talks Dashboard' in anon_en.text
    assert 'Log in' in anon_en.text
    assert 'Sign up' in anon_en.text

    prefixed = TestClient(probe_app, root_path='/veditor').get(
        '/topbar-anon', headers={'Cookie': f'{i18n.LOCALE_COOKIE_NAME}=de'}
    )
    assert prefixed.status_code == 200
    assert '<script src="/veditor/i18n/de.js"></script>' in prefixed.text
    assert 'data-locale-url="/veditor/i18n/locale"' in prefixed.text


def test_de_po_has_no_untranslated_entries() -> None:
    i18n.load_translations.cache_clear()
    i18n.load_js_catalog_script.cache_clear()
    po_path = LOCALES_DIR / 'de' / 'LC_MESSAGES' / f'{i18n.LOCALE_DOMAIN}.po'
    with po_path.open('rb') as po_file:
        catalog = read_po(po_file, locale='de')

    missing = [
        msg.id
        for msg in catalog
        if msg.id
        and (not all(msg.string) if isinstance(msg.string, tuple) else not msg.string)
    ]
    assert missing == []


def test_auth_pages_render_german_and_english() -> None:
    i18n.load_translations.cache_clear()
    i18n.load_js_catalog_script.cache_clear()
    client = TestClient(app)

    en_login = client.get('/login', headers={'Cookie': f'{i18n.LOCALE_COOKIE_NAME}=en'})
    assert en_login.status_code == 200
    assert 'Sign in to your VEditor console account' in en_login.text

    de_checks = [
        ('/login', 200, 'Melden Sie sich bei Ihrem VEditor-Konsolenkonto an'),
        ('/signup', 200, 'Neues VEditor-Konsolenkonto erstellen'),
        ('/forgot-password', 200, 'Passwort zurücksetzen'),
        ('/verify-email/pending', 200, 'Bestätigen Sie Ihre E-Mail-Adresse'),
        ('/verify-email/resend', 200, 'Bestätigung erneut senden'),
        ('/verify-email', 400, 'Der Bestätigungslink fehlt oder ist ungültig.'),
        (
            '/reset-password',
            400,
            'Der Link zum Zurücksetzen des Passworts fehlt oder ist ungültig.',
        ),
    ]
    for path, status_code, expected in de_checks:
        resp = client.get(path, headers={'Cookie': f'{i18n.LOCALE_COOKIE_NAME}=de'})
        assert resp.status_code == status_code, path
        assert expected in resp.text, path


def test_auth_server_errors_and_pluralization_in_german() -> None:
    i18n.load_translations.cache_clear()
    client = TestClient(app)

    mismatch_resp = client.post(
        '/signup',
        data={
            'email': 'user@example.com',
            'password': 'secretpassword',
            'password_confirm': 'differentpassword',
        },
        headers={'Cookie': f'{i18n.LOCALE_COOKIE_NAME}=de'},
    )
    assert mismatch_resp.status_code == 400
    assert 'Die Passwörter stimmen nicht überein.' in mismatch_resp.text

    fake_request = Request(
        {'type': 'http', 'method': 'GET', 'path': '/reset-password', 'headers': []}
    )
    tokens = i18n.set_current_locale('de')
    try:
        singular = templating.templates.get_template(
            'reset_password_error.html.jinja'
        ).render(
            request=fake_request,
            error=None,
            expire_hours=1,
            locale='de',
            supported_locales=i18n.SUPPORTED_LOCALES,
        )
        plural = templating.templates.get_template(
            'reset_password_error.html.jinja'
        ).render(
            request=fake_request,
            error=None,
            expire_hours=2,
            locale='de',
            supported_locales=i18n.SUPPORTED_LOCALES,
        )
    finally:
        i18n.reset_current_locale(tokens)

    assert '1 Stunde gültig' in singular
    assert '2 Stunden gültig' in plural


def test_de_js_catalog_includes_auth_validation_strings() -> None:
    i18n.load_js_catalog_script.cache_clear()
    client = TestClient(app)
    resp = client.get('/i18n/de.js')
    assert resp.status_code == 200
    payload = resp.text.split('window.VEDITOR_I18N = ', 1)[1].split(';\n', 1)[0]
    translations = json.loads(payload)
    assert translations['Password must be at least 8 characters long.'] == (
        'Das Passwort muss mindestens 8 Zeichen lang sein.'
    )
    assert translations['Password must not exceed 256 characters.'] == (
        'Das Passwort darf höchstens 256 Zeichen lang sein.'
    )
    assert translations['Passwords do not match.'] == (
        'Die Passwörter stimmen nicht überein.'
    )


def test_js_catalog_plural_rule_for_multi_form_locale(tmp_path: Path) -> None:
    po_dir = tmp_path / 'pl' / 'LC_MESSAGES'
    po_dir.mkdir(parents=True, exist_ok=True)
    catalog = Catalog(locale='pl', domain=i18n.LOCALE_DOMAIN, charset='utf-8')
    catalog.add(
        ('%(num)d file', '%(num)d files'),
        ('%(num)d plik', '%(num)d pliki', '%(num)d plików'),
        locations=[('app/ui/static/js/studio.js', 10)],
    )
    with (po_dir / f'{i18n.LOCALE_DOMAIN}.po').open('wb') as po_file:
        write_po(po_file, catalog)

    with (
        patch.object(i18n, '_LOCALES_DIR', tmp_path),
        patch.dict(i18n.SUPPORTED_LOCALES, {'pl': 'Polski'}),
    ):
        _clear_i18n_caches()
        try:
            script = i18n.load_js_catalog_script('pl')
            assert 'window.VEDITOR_I18N_PLURAL = function(n)' in script
            assert 'n % 10 >= 2 && n % 10 <= 4' in script
        finally:
            _clear_i18n_caches()


def test_de_po_catalog_complete_and_valid() -> None:
    _clear_i18n_caches()
    po_path = LOCALES_DIR / 'de' / 'LC_MESSAGES' / f'{i18n.LOCALE_DOMAIN}.po'
    with po_path.open('rb') as po_file:
        catalog = read_po(po_file, locale='de', domain=i18n.LOCALE_DOMAIN)

    missing = [
        msg.id
        for msg in catalog
        if msg.id
        and (
            any(not part for part in msg.string)
            if isinstance(msg.string, tuple)
            else not msg.string
        )
    ]
    fuzzy = [msg.id for msg in catalog if msg.id and msg.fuzzy]
    assert missing == []
    assert fuzzy == []
    assert i18n.load_translations('de').gettext('Events') == 'Veranstaltungen'


def test_events_and_dashboard_templates_render_german() -> None:
    _clear_i18n_caches()
    fake_request = Request(
        {'type': 'http', 'method': 'GET', 'path': '/studio/events', 'headers': []}
    )
    user = SimpleNamespace(
        role=AuthRole.ORGANIZER, is_sso=False, organizer_requested=False
    )
    sample_events = [
        SimpleNamespace(
            id=1,
            name='Single Day Summit',
            start_date=date(2026, 3, 5),
            end_date=date(2026, 3, 5),
            duration_days=1,
            timezone='UTC',
            created_by_user=SimpleNamespace(email='org@example.com'),
            created_by_user_id=1,
            speaker_magic_link_expire_hours=None,
        ),
        SimpleNamespace(
            id=2,
            name='Multi Day Conf',
            start_date=date(2026, 3, 10),
            end_date=date(2026, 3, 12),
            duration_days=3,
            timezone=None,
            created_by_user=None,
            created_by_user_id=2,
            speaker_magic_link_expire_hours=48,
        ),
    ]
    sample_talks = [
        SimpleNamespace(
            id=10,
            event_id=1,
            event=sample_events[0],
            status='waiting_for_files',
            title='Opening Keynote',
            room='Main Hall',
            start=datetime(2026, 3, 5, 9, 0, tzinfo=UTC),
            end=datetime(2026, 3, 5, 9, 45, tzinfo=UTC),
            speaker_email=None,
        ),
        SimpleNamespace(
            id=11,
            event_id=1,
            event=sample_events[0],
            status='done',
            title='Closing Session',
            room=None,
            start=None,
            end=None,
            speaker_email='speaker@example.com',
        ),
    ]

    tokens = i18n.set_current_locale('de')
    try:
        events_html = templating.templates.get_template('events.html.jinja').render(
            request=fake_request,
            events=sample_events,
            error=None,
            global_speaker_magic_link_expire_hours=72,
            available_timezones=['UTC'],
            user=user,
            locale='de',
            supported_locales=i18n.SUPPORTED_LOCALES,
        )
        dashboard_html = templating.templates.get_template(
            'dashboard.html.jinja'
        ).render(
            request=fake_request,
            talks=sample_talks,
            stats={'total': 2, 'pending': 0, 'processing': 0, 'preview': 0, 'done': 1},
            all_statuses=['waiting_for_files', 'pending_approval', 'done'],
            all_rooms=['Main Hall'],
            q='',
            status_filter='',
            room_filter='',
            sort_by='start',
            sort_dir='desc',
            event_id=None,
            user_events=sample_events,
            error=None,
            current_event=None,
            room=None,
            filter_action='/studio',
            user=user,
            locale='de',
            supported_locales=i18n.SUPPORTED_LOCALES,
        )
    finally:
        i18n.reset_current_locale(tokens)

    assert 'Veranstaltung erstellen' in events_html
    assert '2 Veranstaltungen' in events_html
    assert '05.03.2026' in events_html
    assert '10. März – 12.03.2026' in events_html
    assert 'Eintägig' in events_html
    assert '3 Tage' in events_html

    assert 'Vortrags-Dashboard' in dashboard_html
    assert 'Alle Status' in dashboard_html
    assert 'Wartet auf Dateien' in dashboard_html
    assert 'Freigabe ausstehend' in dashboard_html
    assert '5. März, 09:00' in dashboard_html
    assert '2 Ergebnisse' in dashboard_html
    assert 'Raumaufnahme verknüpfen' in dashboard_html
    assert 'Neuen Vortrag registrieren' in dashboard_html


def test_js_catalog_includes_events_and_dashboard_entries() -> None:
    _clear_i18n_caches()
    client = TestClient(app)
    resp = client.get('/i18n/de.js')
    assert resp.status_code == 200
    assert 'Raum speichern' in resp.text
    assert 'Keine Beschreibung' in resp.text
    assert 'maskiert' in resp.text
    assert 'Webhook-Ping erfolgreich zugestellt (HTTP %(status)s).' in resp.text
    assert 'Aktion bestätigen' in resp.text
    assert '%(num)d Vortrag' in resp.text
    assert 'Tag zum Verknüpfen der Aufnahme auswählen' in resp.text
    assert '%(num)d Ergebnis' in resp.text
    assert 'Wartet auf Dateien' in resp.text
