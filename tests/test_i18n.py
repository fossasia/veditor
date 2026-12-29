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
from app.consts import AuthRole, RecordingStatus, TalkStatus
from app.main import app
from app.routes.studio import get_evaluated_milestones
from app.ui import templating
from scripts.i18n import LOCALES_DIR, extract_pot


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


def test_de_po_has_no_untranslated_entries() -> None:
    _clear_i18n_caches()
    with patch('scripts.i18n._write_po_atomic'):
        pot_catalog = extract_pot()

    po_path = LOCALES_DIR / 'de' / 'LC_MESSAGES' / f'{i18n.LOCALE_DOMAIN}.po'
    with po_path.open('rb') as po_file:
        catalog = read_po(po_file, locale='de')

    po_entries = {(msg.id, msg.context or None): msg for msg in catalog if msg.id}
    omitted = [
        msg.id
        for msg in pot_catalog
        if msg.id and (msg.id, msg.context or None) not in po_entries
    ]
    fuzzy = [msg.id for msg in catalog if msg.id and msg.fuzzy]
    missing = [
        msg.id
        for msg in catalog
        if msg.id
        and (
            not (isinstance(msg.string, (tuple, list)) and all(msg.string))
            if msg.pluralizable
            else not msg.string
        )
    ]
    assert omitted == []
    assert fuzzy == []
    assert missing == []


def test_studio_template_and_milestones_render_german_and_english() -> None:
    _clear_i18n_caches()
    fake_request = Request(
        {'type': 'http', 'method': 'GET', 'path': '/studio/1', 'headers': []}
    )
    talk = SimpleNamespace(
        id=1,
        title='Intro to VEditor',
        event_id=7,
        event=SimpleNamespace(name='FOSSASIA'),
        room='Track 1',
        start=datetime(2026, 3, 10, 10, 0, tzinfo=UTC),
        end=datetime(2026, 3, 10, 10, 30, tzinfo=UTC),
        status='pending_intro_outro',
        speaker_email=None,
        speaker_emails=[],
        cut_by_email=None,
        cut_at=None,
        cut_start=None,
        cut_end=None,
        cut_segments=None,
        handed_off_at=None,
        jobs=[
            SimpleNamespace(
                status='running',
                progress_pct=50,
                estimated_remaining=12,
                elapsed_time=5,
            )
        ],
        include_intro=True,
        intro_source='generated',
        custom_intro_path='',
        include_outro=False,
        outro_source='custom',
        custom_outro_path='',
    )
    ctx_base = {
        'request': fake_request,
        'talk': talk,
        'duration_seconds': 1800,
        'media_assets': [],
        'final_asset': None,
        'preview_urls': [],
        'is_speaker': False,
        'viewer_email': None,
        'is_other_organizer_talk': True,
        'is_from_admin': False,
        'back_url': '/studio',
        'user': CurrentUser(
            user_id=1,
            client_id=None,
            email='admin@example.com',
            display_name='Admin',
            role=AuthRole.ADMIN,
            source='cookie',
            event_ids=[],
        ),
        'supported_locales': i18n.SUPPORTED_LOCALES,
    }

    tokens_de = i18n.set_current_locale('de')
    try:
        milestones_de = get_evaluated_milestones('preview')
        html_de = templating.templates.get_template('studio.html.jinja').render(
            **ctx_base,
            milestones=milestones_de,
            locale='de',
        )
    finally:
        i18n.reset_current_locale(tokens_de)

    assert milestones_de[1]['title'] == 'Zeitstempelprüfung'
    assert 'Vor-/Abspann ausstehend' in html_de
    assert 'Eröffnungs-Intro' in html_de
    assert 'ÜBERGABE AN VORTRAGENDE' in html_de
    assert 'Pipeline-Meilensteine' in html_de
    assert 'Bearbeitungsmodus aktivieren' in html_de
    assert '~12 Sekunden verbleibend' in html_de
    assert (
        'Ansicht des Vortrags eines anderen Organisators (<strong>FOSSASIA</strong>).'
        ' Bearbeitung und Pipeline-Aktionen sind gesperrt.'
    ) in html_de
    assert 'E-Mail-Adressen der Vortragenden (kommagetrennt)' in html_de

    tokens_en = i18n.set_current_locale('en')
    try:
        milestones_en = get_evaluated_milestones('preview')
        html_en = templating.templates.get_template('studio.html.jinja').render(
            **ctx_base,
            milestones=milestones_en,
            locale='en',
        )
    finally:
        i18n.reset_current_locale(tokens_en)

    assert milestones_en[1]['title'] == 'Timestamp Review'
    assert 'Pending Bumpers' in html_en
    assert 'Opening Intro' in html_en
    assert 'Pipeline Milestones' in html_en
    assert '~12 seconds remaining' in html_en


def test_recording_studio_template_renders_german_and_english() -> None:
    _clear_i18n_caches()
    fake_request = Request(
        {
            'type': 'http',
            'method': 'GET',
            'path': '/studio/recordings/5',
            'headers': [],
        }
    )
    talk = SimpleNamespace(
        id=42,
        title='Keynote Session',
        start=datetime(2026, 3, 10, 9, 0, tzinfo=UTC),
        end=datetime(2026, 3, 10, 9, 30, tzinfo=UTC),
        speaker_email='speaker@example.com',
        speaker_emails=['speaker@example.com'],
    )
    ctx_base = {
        'request': fake_request,
        'user': None,
        'recording': SimpleNamespace(
            id=5,
            room='Main Hall',
            status=RecordingStatus.READY,
            recording_start=datetime(2026, 3, 10, 8, 55, tzinfo=UTC),
            duration_seconds=3661,
        ),
        'room_talks': [talk],
        'matched_by_id': {
            42: SimpleNamespace(
                talk_id=42,
                overlap_fraction=0.85,
                is_full=False,
                cut_start_offset=300,
                cut_end_offset=2100,
            )
        },
        'can_mutate': True,
        'supported_locales': i18n.SUPPORTED_LOCALES,
    }

    tokens_de = i18n.set_current_locale('de')
    try:
        html_de = templating.templates.get_template(
            'recording_studio.html.jinja'
        ).render(**ctx_base, locale='de')
    finally:
        i18n.reset_current_locale(tokens_de)

    assert 'Aufnahmestudio — Main Hall' in html_de
    assert 'Aufnahmeinformationen' in html_de
    assert '10.03.2026 um 08:55 UTC' in html_de
    assert 'Bereit' in html_de
    assert '85% Überschneidung' in html_de
    assert 'Eröffnungs-Intro' in html_de
    assert 'Auswahl freigeben & übergeben' in html_de

    tokens_en = i18n.set_current_locale('en')
    try:
        html_en = templating.templates.get_template(
            'recording_studio.html.jinja'
        ).render(**ctx_base, locale='en')
    finally:
        i18n.reset_current_locale(tokens_en)

    assert 'Recording Studio — Main Hall' in html_en
    assert 'Mar 10, 2026 at 08:55 UTC' in html_en
    assert '85% overlap' in html_en
    assert 'Approve & Handoff Selected' in html_en


def test_de_js_catalog_includes_studio_and_modal_strings() -> None:
    _clear_i18n_caches()
    client = TestClient(app)
    resp = client.get('/i18n/de.js')
    assert resp.status_code == 200
    assert 'Schnitt %(num)d (%(duration)s)' in resp.text
    assert '~%(num)d Sekunde verbleibend' in resp.text
    assert '~%(num)d Sekunden verbleibend' in resp.text
    assert (
        '%(num)d Vortrag erfolgreich freigegeben und mit Video verknüpft!' in resp.text
    )
    assert '%(name)s (Wird hochgeladen…)' in resp.text
    assert 'Abbrechen' in resp.text
    assert 'Bestätigen' in resp.text
    assert '"Queued": "In Warteschlange"' in resp.text
    assert '"Running": "Läuft"' in resp.text
    assert '"Cancelled": "Abgebrochen"' in resp.text
    assert (
        "Viewing another organizer's talk (%(event)s). Editing and pipeline actions are locked."
        in resp.text
    )


def test_studio_template_localized_handoff_date_and_asset_badges() -> None:
    _clear_i18n_caches()
    fake_request = Request(
        {'type': 'http', 'method': 'GET', 'path': '/studio/1', 'headers': []}
    )
    talk_pending = SimpleNamespace(
        id=1,
        title='Handoff Talk',
        event_id=7,
        event=SimpleNamespace(name='FOSSASIA'),
        room='Track 1',
        start=datetime(2026, 10, 14, 10, 0, tzinfo=UTC),
        end=datetime(2026, 10, 14, 10, 30, tzinfo=UTC),
        status='pending_bounds',
        speaker_email='speaker@example.com',
        speaker_emails=['speaker@example.com'],
        cut_by_email=None,
        cut_at=None,
        cut_start=None,
        cut_end=None,
        cut_segments=None,
        handed_off_at=datetime(2026, 10, 14, 12, 30, tzinfo=UTC),
        jobs=[],
        include_intro=False,
        intro_source='generated',
        custom_intro_path='',
        include_outro=False,
        outro_source='generated',
        custom_outro_path='',
    )
    talk_done = SimpleNamespace(**{**talk_pending.__dict__, 'status': 'done'})
    assets = [
        {
            'label': 'Master Video (Final)',
            'category': 'final',
            'url': '/studio/media/1/final/final.mp4',
        },
        {
            'label': 'Preview Video',
            'category': 'preview',
            'url': '/studio/media/1/preview/preview.mp4',
        },
        {
            'label': 'Raw Recording',
            'category': 'raw',
            'url': '/studio/media/1/raw/raw.mp4',
        },
        {
            'label': 'Custom Extra',
            'category': 'extra_clip',
            'url': '/studio/media/1/extra/extra.mp4',
        },
    ]
    ctx_base = {
        'request': fake_request,
        'duration_seconds': 1800,
        'media_assets': assets,
        'final_asset': assets[0],
        'preview_urls': [assets[0]['url']],
        'is_speaker': False,
        'viewer_email': None,
        'is_other_organizer_talk': False,
        'is_from_admin': False,
        'back_url': '/studio',
        'milestones': [],
        'user': CurrentUser(
            user_id=1,
            client_id=None,
            email='admin@example.com',
            display_name='Admin',
            role=AuthRole.ADMIN,
            source='cookie',
            event_ids=[],
        ),
        'supported_locales': i18n.SUPPORTED_LOCALES,
    }

    tokens_de = i18n.set_current_locale('de')
    try:
        html_pending_de = templating.templates.get_template('studio.html.jinja').render(
            **ctx_base, talk=talk_pending, locale='de'
        )
        html_done_de = templating.templates.get_template('studio.html.jinja').render(
            **ctx_base, talk=talk_done, locale='de'
        )
    finally:
        i18n.reset_current_locale(tokens_de)

    assert '14.10.2026 um 12:30 UTC' in html_pending_de
    assert 'VORSCHAU' in html_done_de
    assert 'ROH' in html_done_de
    assert 'EXTRA_CLIP' in html_done_de

    tokens_en = i18n.set_current_locale('en')
    try:
        html_pending_en = templating.templates.get_template('studio.html.jinja').render(
            **ctx_base, talk=talk_pending, locale='en'
        )
        html_done_en = templating.templates.get_template('studio.html.jinja').render(
            **ctx_base, talk=talk_done, locale='en'
        )
    finally:
        i18n.reset_current_locale(tokens_en)

    assert 'Oct 14, 2026 at 12:30 UTC' in html_pending_en
    assert 'PREVIEW' in html_done_en
    assert 'RAW' in html_done_en
    assert 'EXTRA_CLIP' in html_done_en


def test_api_error_detail_respects_request_locale() -> None:
    _clear_i18n_caches()
    client = TestClient(app)

    res_de = client.post(
        '/users/request-organizer',
        json={'note': 'too short'},
        headers={'Cookie': f'{i18n.LOCALE_COOKIE_NAME}=de'},
    )
    assert res_de.status_code == 401
    assert res_de.json()['detail'] == 'Authentifizierung erforderlich'

    res_en = client.post(
        '/users/request-organizer',
        json={'note': 'too short'},
        headers={'Cookie': f'{i18n.LOCALE_COOKIE_NAME}=en'},
    )
    assert res_en.status_code == 401
    assert res_en.json()['detail'] == 'Authentication required'

    media_de = client.get(
        '/studio/media/1/bogus/a.mp4',
        headers={'Cookie': f'{i18n.LOCALE_COOKIE_NAME}=de'},
    )
    assert media_de.status_code == 404
    assert media_de.json()['detail'] == 'Medien nicht gefunden'

    media_en = client.get(
        '/studio/media/1/bogus/a.mp4',
        headers={'Cookie': f'{i18n.LOCALE_COOKIE_NAME}=en'},
    )
    assert media_en.status_code == 404
    assert media_en.json()['detail'] == 'Media not found'


def test_studio_speaker_notices_and_js_catalog_render_german_and_english() -> None:
    _clear_i18n_caches()
    fake_request = Request(
        {'type': 'http', 'method': 'GET', 'path': '/studio/1', 'headers': []}
    )
    base_talk = {
        'id': 1,
        'title': 'Co-Speaker Talk',
        'event_id': 7,
        'event': SimpleNamespace(name='FOSSASIA'),
        'room': 'Track 1',
        'start': datetime(2026, 10, 14, 10, 0, tzinfo=UTC),
        'end': datetime(2026, 10, 14, 10, 30, tzinfo=UTC),
        'speaker_email': 'alice@example.com',
        'speaker_emails': ['alice@example.com', 'bob@example.com'],
        'cut_by_email': 'alice@example.com',
        'cut_at': datetime(2026, 10, 14, 12, 30, tzinfo=UTC),
        'cut_start': 0.0,
        'cut_end': 60.0,
        'cut_segments': None,
        'handed_off_at': None,
        'jobs': [],
        'include_intro': False,
        'intro_source': 'generated',
        'custom_intro_path': '',
        'include_outro': False,
        'outro_source': 'generated',
        'custom_outro_path': '',
    }
    speaker_user = CurrentUser(
        user_id=2,
        client_id=None,
        email='bob@example.com',
        display_name='Bob',
        role=AuthRole.SPEAKER,
        source='cookie',
        event_ids=[],
    )
    ctx_base = {
        'request': fake_request,
        'duration_seconds': 1800,
        'media_assets': [],
        'final_asset': None,
        'preview_urls': [],
        'is_speaker': True,
        'viewer_email': 'bob@example.com',
        'is_other_organizer_talk': False,
        'is_from_admin': False,
        'back_url': '/studio',
        'milestones': [],
        'user': speaker_user,
        'supported_locales': i18n.SUPPORTED_LOCALES,
    }

    talk_cutting = SimpleNamespace(**{**base_talk, 'status': 'cutting'})
    talk_cutting_anon = SimpleNamespace(
        **{**base_talk, 'status': 'cutting', 'cut_by_email': None}
    )
    talk_transcoding = SimpleNamespace(**{**base_talk, 'status': 'transcoding'})
    talk_preview = SimpleNamespace(**{**base_talk, 'status': 'preview'})
    talk_preview_anon = SimpleNamespace(
        **{**base_talk, 'status': 'preview', 'cut_by_email': None}
    )
    talk_done_single = SimpleNamespace(
        **{
            **base_talk,
            'status': 'done',
            'speaker_emails': ['bob@example.com'],
            'cut_by_email': 'bob@example.com',
        }
    )

    tokens_de = i18n.set_current_locale('de')
    try:
        tpl = templating.templates.get_template('studio.html.jinja')
        html_cutting_de = tpl.render(**ctx_base, talk=talk_cutting, locale='de')
        html_cutting_anon_de = tpl.render(
            **ctx_base, talk=talk_cutting_anon, locale='de'
        )
        html_transcoding_de = tpl.render(**ctx_base, talk=talk_transcoding, locale='de')
        html_preview_de = tpl.render(**ctx_base, talk=talk_preview, locale='de')
        html_preview_anon_de = tpl.render(
            **ctx_base, talk=talk_preview_anon, locale='de'
        )
        html_done_single_de = tpl.render(**ctx_base, talk=talk_done_single, locale='de')
    finally:
        i18n.reset_current_locale(tokens_de)

    assert (
        'Eine andere vortragende Person (<strong>alice@example.com</strong>) '
        'hat gerade eine Bearbeitung eingereicht und die Vorschau wird noch '
        'gerendert. Bitte schauen Sie in Kürze noch einmal vorbei.'
    ) in html_cutting_de
    assert (
        'Eine andere vortragende Person hat gerade eine Bearbeitung eingereicht '
        'und die Vorschau wird noch gerendert. Bitte schauen Sie in Kürze noch '
        'einmal vorbei.'
    ) in html_cutting_anon_de
    assert (
        'Dieses Video wurde bereits von einer mitvortragenden Person bearbeitet '
        'und freigegeben. Bearbeitungen sind gesperrt'
    ) in html_transcoding_de
    assert (
        'Bereits bearbeitet von <strong>alice@example.com</strong> am '
        '<time datetime="2026-10-14T12:30:00+00:00">14.10.2026 um 12:30 UTC</time>.'
    ) in html_preview_de
    assert (
        'Bereits bearbeitet von <strong>einer mitvortragenden Person</strong> am '
        '<time datetime="2026-10-14T12:30:00+00:00">14.10.2026 um 12:30 UTC</time>.'
    ) in html_preview_anon_de
    assert (
        'Dieses Video wurde bereits bearbeitet und freigegeben. '
        'Bearbeitungen sind gesperrt'
    ) in html_done_single_de

    tokens_en = i18n.set_current_locale('en')
    try:
        tpl = templating.templates.get_template('studio.html.jinja')
        html_cutting_en = tpl.render(**ctx_base, talk=talk_cutting, locale='en')
        html_preview_en = tpl.render(**ctx_base, talk=talk_preview, locale='en')
    finally:
        i18n.reset_current_locale(tokens_en)

    assert (
        'Another speaker (<strong>alice@example.com</strong>) just submitted an '
        'edit and the preview is still rendering.'
    ) in html_cutting_en
    assert (
        'Already edited by <strong>alice@example.com</strong> on '
        '<time datetime="2026-10-14T12:30:00+00:00">Oct 14, 2026 at 12:30 UTC</time>.'
    ) in html_preview_en

    client = TestClient(app)
    resp = client.get('/i18n/de.js')
    assert resp.status_code == 200
    payload = resp.text.split('window.VEDITOR_I18N = ', 1)[1].split(';\n', 1)[0]
    translations = json.loads(payload)
    assert translations['Edit Currently Processing'] == (
        'Bearbeitung wird derzeit verarbeitet'
    )
    assert translations['Video Already Finalized'] == 'Video bereits finalisiert'
    assert translations['Edit Already Exists'] == 'Bearbeitung bereits vorhanden'
    assert translations['Change the edit'] == 'Bearbeitung ändern'
    assert (
        translations['Keep / review current edit']
        == 'Aktuelle Bearbeitung behalten / prüfen'
    )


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


def test_admin_templates_and_js_catalog_render_german() -> None:
    probe_app = FastAPI()
    probe_app.add_middleware(i18n.LocaleMiddleware)

    def _setting(
        key: str,
        value: str,
        is_overridden: bool = False,
        input_type: str = 'select',
        options: list[SimpleNamespace] | None = None,
    ) -> SimpleNamespace:
        return SimpleNamespace(
            key=key,
            title=key,
            description=f'Desc {key}',
            value=value,
            is_overridden=is_overridden,
            input_type=input_type,
            options=options or [],
        )

    @probe_app.get('/probe/admin')
    def probe_dashboard(request: Request) -> Response:
        return templating.templates.TemplateResponse(
            request,
            'admin_dashboard.html.jinja',
            {
                'db_status': 'Healthy',
                'redis_status': 'Down',
                'light_workers': 1,
                'heavy_workers': 0,
                'storage_status': 'Unavailable',
                'free_bytes': 0,
                'total_bytes': 0,
                'used_bytes': 0,
                'settings': [
                    _setting('detect_duration_tolerance_seconds', '300.0'),
                    _setting('default_preview_preset', 'custom_4k'),
                    _setting('default_transcode_preset', '1080p_default'),
                ],
            },
        )

    @probe_app.get('/probe/admin/settings')
    def probe_settings(request: Request) -> Response:
        return templating.templates.TemplateResponse(
            request,
            'admin_settings.html.jinja',
            {
                'settings': [
                    _setting(
                        'detect_duration_tolerance_seconds',
                        '300.0',
                        input_type='range',
                    )
                ],
                'status_msg': 'saved',
                'error_msg': None,
            },
        )

    @probe_app.get('/probe/admin/events')
    def probe_events(request: Request) -> Response:
        return templating.templates.TemplateResponse(
            request,
            'admin_events.html.jinja',
            {
                'macro_stats': {
                    'total_events': 2,
                    'total_talks': 3,
                    'total_done': 1,
                    'total_processing': 1,
                    'total_broken': 0,
                },
                'events': [
                    SimpleNamespace(
                        id=7,
                        name='FOSSASIA',
                        total_talks=2,
                        creator_email=None,
                        created_by_user_id=9,
                        progress_pct=50,
                        done_count=1,
                        processing_count=1,
                        pending_count=0,
                        preview_count=0,
                        broken_count=0,
                        waiting_count=0,
                    )
                ],
                'pagination': {
                    'page': 1,
                    'limit': 20,
                    'total_items': 2,
                    'total_pages': 2,
                    'has_prev': False,
                    'has_next': True,
                    'prev_page': 1,
                    'next_page': 2,
                    'start_item': 1,
                    'end_item': 1,
                },
            },
        )

    @probe_app.get('/probe/admin/events/7')
    def probe_event_detail(request: Request) -> Response:
        return templating.templates.TemplateResponse(
            request,
            'admin_event_detail.html.jinja',
            {
                'event': SimpleNamespace(
                    id=7,
                    name='Workshop',
                    created_by_user=None,
                    created_by_user_id=9,
                ),
                'talks': [
                    SimpleNamespace(
                        id=10,
                        title='Opening',
                        room='A',
                        start=None,
                        end=None,
                        status=TalkStatus.CUTTING,
                    ),
                    SimpleNamespace(
                        id=11,
                        title='Closing',
                        room=None,
                        start=None,
                        end=None,
                        status=TalkStatus.BROKEN,
                    ),
                ],
                'event_stats': {
                    'total': 2,
                    'done': 0,
                    'processing': 1,
                    'pending': 0,
                    'preview': 0,
                    'broken': 1,
                },
                'progress_pct': 0,
            },
        )

    @probe_app.get('/probe/admin/users')
    def probe_users(request: Request) -> Response:
        return templating.templates.TemplateResponse(
            request,
            'admin_users.html.jinja',
            {
                'user': SimpleNamespace(id=1, user_id=1),
                'users': [
                    SimpleNamespace(
                        id=1,
                        email='admin@example.com',
                        role=AuthRole.ORGANIZER,
                        is_active=True,
                        organizer_requested=True,
                        organizer_request_note='Hello',
                        created_at=None,
                    ),
                    SimpleNamespace(
                        id=2,
                        email='req@example.com',
                        role=AuthRole.USER,
                        is_active=False,
                        organizer_requested=True,
                        organizer_request_note='',
                        created_at=None,
                    ),
                ],
                'macro_stats': {
                    'total_users': 2,
                    'active_users': 1,
                    'inactive_users': 1,
                    'admin_users': 0,
                    'organizer_users': 1,
                    'pending_requests': 1,
                },
                'pagination': {
                    'page': 1,
                    'limit': 50,
                    'total_items': 2,
                    'total_pages': 2,
                    'has_prev': False,
                    'has_next': True,
                    'prev_page': 1,
                    'next_page': 2,
                    'start_item': 1,
                    'end_item': 2,
                },
                'search': '',
                'pending_filter': False,
            },
        )

    _clear_i18n_caches()
    headers = {'Cookie': f'{i18n.LOCALE_COOKIE_NAME}=de'}
    probe_client = TestClient(probe_app)

    dash = probe_client.get('/probe/admin', headers=headers)
    assert dash.status_code == 200
    assert 'Admin-Dashboard' in dash.text
    assert 'stat-value green' in dash.text
    assert 'Aktiv' in dash.text
    assert 'Nicht erreichbar' in dash.text
    assert 'Nicht verfügbar' in dash.text
    assert 'Konfigurationsübersicht' in dash.text
    assert 'Zeitplan-Toleranz' in dash.text
    assert '±5 Min.' in dash.text
    assert 'custom_4k' in dash.text
    assert 'Full HD (1080p)' in dash.text

    settings_page = probe_client.get('/probe/admin/settings', headers=headers)
    assert settings_page.status_code == 200
    assert 'Plattform-Einstellungen' in settings_page.text
    assert 'Einstellungen erfolgreich gespeichert.' in settings_page.text
    assert '5m (Standard)' in settings_page.text
    assert 'Änderungen speichern' in settings_page.text
    assert 'Auf Systemstandards zurücksetzen?' in settings_page.text

    events_page = probe_client.get('/probe/admin/events', headers=headers)
    assert events_page.status_code == 200
    assert 'Veranstaltungsübersicht — Admin-Konsole' in events_page.text
    assert 'Zeige 1–1 von 2 Veranstaltungen' in events_page.text
    assert (
        'Zeige <strong>1</strong> &ndash; <strong>1</strong> von '
        '<strong>2</strong> Veranstaltungen'
    ) in events_page.text
    assert '2 Vorträge registriert' in events_page.text
    assert 'Vorträge ansehen' in events_page.text
    assert 'Zurück' in events_page.text and 'Weiter' in events_page.text

    detail_page = probe_client.get('/probe/admin/events/7', headers=headers)
    assert detail_page.status_code == 200
    assert 'Workshop — Vortragsdetails — Admin-Konsole' in detail_page.text
    assert '0% fertig' in detail_page.text
    assert 'Vorträge in Workshop' in detail_page.text
    assert '2 Vorträge' in detail_page.text
    assert 'Wird geschnitten' in detail_page.text
    assert 'Fehlerhaft' in detail_page.text
    assert 'Im Studio öffnen' in detail_page.text

    users_page = probe_client.get('/probe/admin/users', headers=headers)
    assert users_page.status_code == 200
    assert 'Benutzerübersicht — Admin-Konsole' in users_page.text
    assert 'Plattform-Benutzer' in users_page.text
    assert (
        'Zeige <strong>1</strong> &ndash; <strong>2</strong> von '
        '<strong>2</strong> Benutzern'
    ) in users_page.text
    assert 'Organisator angefragt' in users_page.text
    assert 'Genehmigen' in users_page.text
    assert 'Deaktivieren' in users_page.text
    assert (
        '<strong id="approve-modal-user-email">Dieser Benutzer</strong>'
        in users_page.text
    )

    js_catalog = TestClient(app).get('/i18n/de.js')
    assert js_catalog.status_code == 200
    assert '"%(num)d min (Default)":' in js_catalog.text
    assert '"%(num)d Min. (Standard)"' in js_catalog.text
    assert '"%(num)d min":' in js_catalog.text
    assert '"%(num)d Min."' in js_catalog.text
    assert 'Systemstandard' in js_catalog.text
    assert 'Benutzerdefiniert' in js_catalog.text
    assert 'Konto deaktivieren' in js_catalog.text
    assert 'Benutzer #%(id)s zum Organisator ernannt' in js_catalog.text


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
