from __future__ import annotations

from pathlib import Path
from unittest.mock import patch

from babel.messages.catalog import Catalog
from babel.messages.pofile import write_po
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
        return templating.templates.TemplateResponse(
            request, 'base.html.jinja', {'user': admin_user}
        )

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
    assert 'Produktionskonsole' in anon_de.text
    assert (
        'VEditor — Automatisierte Konferenzvideo-Verarbeitungspipeline' in anon_de.text
    )
    assert 'aria-label="Seitenleisten-Navigation"' in anon_de.text
    assert 'Arbeitsbereich' in anon_de.text
    assert 'title="Seitenleiste einklappen"' in anon_de.text
    assert 'aria-label="Seitenleiste einklappen"' in anon_de.text
    assert 'Vorträge' in anon_de.text

    admin_de = client.get(
        '/topbar-admin', headers={'Cookie': f'{i18n.LOCALE_COOKIE_NAME}=de'}
    )
    assert admin_de.status_code == 200
    assert 'Angemeldet als' in admin_de.text
    assert 'Dunkelmodus' in admin_de.text
    assert 'data-label-light="Hellmodus"' in admin_de.text
    assert 'data-title-light="Zum Hellmodus wechseln"' in admin_de.text
    assert 'Admin-Konsole' in admin_de.text
    assert 'Ereignisse' in admin_de.text
    assert 'Vorträge' in admin_de.text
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


def test_auth_and_404_templates_render_german_catalog() -> None:
    _clear_i18n_caches()
    client = TestClient(app)
    de_headers = {'Cookie': f'{i18n.LOCALE_COOKIE_NAME}=de'}

    login_res = client.get('/login', headers=de_headers)
    assert login_res.status_code == 200
    assert 'Melden Sie sich bei Ihrem VEditor-Konsolenkonto an' in login_res.text
    assert 'Passwort vergessen?' in login_res.text
    assert 'Noch kein Konto?' in login_res.text

    signup_res = client.get('/signup', headers=de_headers)
    assert signup_res.status_code == 200
    assert 'Konto erstellen' in signup_res.text
    assert 'Mindestens 8 Zeichen' in signup_res.text

    forgot_res = client.get('/forgot-password', headers=de_headers)
    assert forgot_res.status_code == 200
    assert 'Link zum Zurücksetzen senden' in forgot_res.text

    resend_res = client.get('/verify-email/resend', headers=de_headers)
    assert resend_res.status_code == 200
    assert 'Bestätigungslink senden' in resend_res.text

    not_found_res = client.get(
        '/nonexistent-auth-i18n-page',
        headers={**de_headers, 'Accept': 'text/html'},
    )
    assert not_found_res.status_code == 404
    assert '<html lang="de">' in not_found_res.text
    assert 'Seite nicht gefunden' in not_found_res.text
    assert 'Zur Startseite' in not_found_res.text

    js_res = client.get('/i18n/de.js')
    assert js_res.status_code == 200
    assert 'Das Passwort muss mindestens 8 Zeichen lang sein.' in js_res.text
    assert 'Die Passwörter stimmen nicht überein.' in js_res.text


def test_reset_password_interpolation_and_pluralization_german() -> None:
    _clear_i18n_caches()
    probe_app = FastAPI()
    probe_app.add_middleware(i18n.LocaleMiddleware)

    @probe_app.get('/reset-probe')
    def reset_probe(request: Request) -> Response:
        return templating.templates.TemplateResponse(
            request,
            'reset_password.html.jinja',
            {'email': '<ada@example.com>', 'token': 'tok', 'error': None},
        )

    @probe_app.get('/reset-err-probe/{hours}')
    def reset_err_probe(request: Request, hours: int) -> Response:
        return templating.templates.TemplateResponse(
            request,
            'reset_password_error.html.jinja',
            {'expire_hours': hours, 'error': None},
        )

    client = TestClient(probe_app)
    de_headers = {'Cookie': f'{i18n.LOCALE_COOKIE_NAME}=de'}

    reset_res = client.get('/reset-probe', headers=de_headers)
    assert reset_res.status_code == 200
    assert (
        'Geben Sie ein neues sicheres Passwort für &lt;ada@example.com&gt; ein'
        in reset_res.text
    )

    err_one = client.get('/reset-err-probe/1', headers=de_headers)
    assert err_one.status_code == 200
    assert 'sind 1 Stunde gültig' in err_one.text

    err_many = client.get('/reset-err-probe/24', headers=de_headers)
    assert err_many.status_code == 200
    assert 'sind 24 Stunden gültig' in err_many.text


def test_events_template_and_js_catalog_german() -> None:
    _clear_i18n_caches()
    probe_app = FastAPI()
    probe_app.add_middleware(i18n.LocaleMiddleware)

    @probe_app.get('/events-probe/{count}')
    def events_probe(request: Request, count: int) -> Response:
        organizer = CurrentUser(
            user_id=1,
            client_id=None,
            email='org@example.com',
            display_name=None,
            role=AuthRole.ORGANIZER,
            source='cookie',
            event_ids=[],
        )
        request.state.user = organizer
        sample_events = [
            {
                'id': idx + 1,
                'name': f'Conf {idx + 1}',
                'start_date': None,
                'end_date': None,
                'duration_days': 1,
                'timezone': 'UTC',
                'created_by_user': None,
                'created_by_user_id': 7,
                'speaker_magic_link_expire_hours': None,
            }
            for idx in range(count)
        ]
        return templating.templates.TemplateResponse(
            request,
            'events.html.jinja',
            {
                'events': sample_events,
                'available_timezones': ['UTC'],
                'global_speaker_magic_link_expire_hours': 72,
                'error': None,
            },
        )

    client = TestClient(probe_app)
    de_headers = {'Cookie': f'{i18n.LOCALE_COOKIE_NAME}=de'}

    empty_res = client.get('/events-probe/0', headers=de_headers)
    assert empty_res.status_code == 200
    assert 'Ereignis erstellen' in empty_res.text
    assert '0 Ereignisse' in empty_res.text
    assert 'Keine Ereignisse gefunden' in empty_res.text

    one_res = client.get('/events-probe/1', headers=de_headers)
    assert one_res.status_code == 200
    assert '1 Ereignis' in one_res.text
    assert 'Vorträge anzeigen' in one_res.text
    assert 'API-Schlüssel' in one_res.text
    assert 'Räume' in one_res.text

    two_res = client.get('/events-probe/2', headers=de_headers)
    assert two_res.status_code == 200
    assert '2 Ereignisse' in two_res.text

    main_client = TestClient(app)
    js_res = main_client.get('/i18n/de.js')
    assert js_res.status_code == 200
    assert '"Confirm Action": "Aktion bestätigen"' in js_res.text
    assert '"Close dialog": "Dialog schließen"' in js_res.text
    assert '"Loading rooms...": "Räume werden geladen..."' in js_res.text
    assert '"%(num)d talk"' in js_res.text
    assert '"%(num)d Vortrag"' in js_res.text
    assert '"%(num)d Vorträge"' in js_res.text


def test_dashboard_template_and_js_catalog_german() -> None:
    _clear_i18n_caches()
    probe_app = FastAPI()
    probe_app.add_middleware(i18n.LocaleMiddleware)

    @probe_app.get('/dashboard-probe/{count}')
    def dashboard_probe(request: Request, count: int) -> Response:
        organizer = CurrentUser(
            user_id=1,
            client_id=None,
            email='org@example.com',
            display_name=None,
            role=AuthRole.ORGANIZER,
            source='cookie',
            event_ids=[],
        )
        request.state.user = organizer
        sample_talks = [
            {
                'id': idx + 1,
                'event_id': 10,
                'event': {'id': 10, 'name': 'FOSSASIA'},
                'title': f'Talk {idx + 1}',
                'room': 'Main Hall',
                'start': None,
                'end': None,
                'status': 'generating_previews' if idx == 0 else 'done',
                'speaker_email': None,
            }
            for idx in range(count)
        ]
        return templating.templates.TemplateResponse(
            request,
            'dashboard.html.jinja',
            {
                'talks': sample_talks,
                'stats': {
                    'total': count,
                    'pending': 0,
                    'processing': 1 if count else 0,
                    'preview': 0,
                    'done': max(0, count - 1),
                },
                'q': '',
                'status_filter': '',
                'room_filter': '',
                'sort_by': 'start',
                'sort_dir': 'desc',
                'all_statuses': ['waiting_for_files', 'generating_previews', 'done'],
                'all_rooms': ['Main Hall'],
                'user_events': [{'id': 10, 'name': 'FOSSASIA'}],
                'event_id': None,
                'room': None,
                'current_event': None,
                'filter_action': '/studio',
                'error': None,
            },
        )

    client = TestClient(probe_app)
    de_headers = {'Cookie': f'{i18n.LOCALE_COOKIE_NAME}=de'}

    empty_res = client.get('/dashboard-probe/0', headers=de_headers)
    assert empty_res.status_code == 200
    assert '0 Ergebnisse' in empty_res.text
    assert 'Keine Vorträge im Arbeitsbereich' in empty_res.text
    assert '0 Vorträge ausgewählt' in empty_res.text
    assert 'Vorträge gesamt' in empty_res.text
    assert 'Warten auf Dateien' in empty_res.text

    one_res = client.get('/dashboard-probe/1', headers=de_headers)
    assert one_res.status_code == 200
    assert '1 Ergebnis' in one_res.text
    assert 'Vorschauen werden erstellt' in one_res.text
    assert 'Studio öffnen' in one_res.text

    two_res = client.get('/dashboard-probe/2', headers=de_headers)
    assert two_res.status_code == 200
    assert '2 Ergebnisse' in two_res.text
    assert 'Fertiggestellt' in two_res.text

    main_client = TestClient(app)
    js_res = main_client.get('/i18n/de.js')
    assert js_res.status_code == 200
    assert '"Waiting for files": "Warten auf Dateien"' in js_res.text
    assert '"Generating Previews": "Vorschauen werden erstellt"' in js_res.text
    assert '"Validation Error": "Validierungsfehler"' in js_res.text
    assert '"%(num)d result"' in js_res.text
    assert '"%(num)d Ergebnis"' in js_res.text
    assert '"%(num)d Ergebnisse"' in js_res.text
    assert '"%(num)d talk selected"' in js_res.text
    assert '"%(num)d Vortrag ausgewählt"' in js_res.text
    assert '"%(num)d Vorträge ausgewählt"' in js_res.text


def test_studio_template_and_js_catalog_german() -> None:
    _clear_i18n_caches()
    probe_app = FastAPI()
    probe_app.add_middleware(i18n.LocaleMiddleware)

    def _make_talk(status: str, *, remaining: float | None = None) -> dict[str, object]:
        jobs = (
            [
                {
                    'status': 'running',
                    'kind': 'preview',
                    'progress_pct': 42.0,
                    'estimated_remaining': remaining,
                    'elapsed_time': 1.0,
                }
            ]
            if remaining is not None
            else []
        )
        return {
            'id': 9,
            'event_id': 3,
            'event': {'id': 3, 'name': '<Conf>'},
            'title': 'Keynote',
            'room': 'Main',
            'start': None,
            'end': None,
            'status': status,
            'speaker_email': None,
            'cut_start': 0.0,
            'cut_end': 10.0,
            'cut_segments': None,
            'include_intro': True,
            'include_outro': False,
            'intro_source': 'generated',
            'outro_source': 'generated',
            'custom_intro_path': None,
            'custom_outro_path': None,
            'handed_off_at': None,
            'jobs': jobs,
        }

    @probe_app.get('/studio-probe/{status}')
    def studio_probe(
        request: Request, status: str, rem: float | None = None
    ) -> Response:
        organizer = CurrentUser(
            user_id=1,
            client_id=None,
            email='org@example.com',
            display_name=None,
            role=AuthRole.ORGANIZER,
            source='cookie',
            event_ids=[3],
        )
        request.state.user = organizer
        request.state.is_speaker = False
        return templating.templates.TemplateResponse(
            request,
            'studio.html.jinja',
            {
                'talk': _make_talk(status, remaining=rem),
                'is_from_admin': False,
                'is_other_organizer_talk': status == 'pending_bounds',
                'back_url': '/studio',
                'duration_seconds': 60,
                'preview_urls': [],
                'media_assets': [],
                'final_asset': None,
                'milestones': [
                    {
                        'num': 1,
                        'title': 'Ingest',
                        'state': 'completed',
                        'desc': 'OK',
                    }
                ],
            },
        )

    client = TestClient(probe_app)
    de_headers = {'Cookie': f'{i18n.LOCALE_COOKIE_NAME}=de'}

    bounds_res = client.get('/studio-probe/pending_bounds', headers=de_headers)
    assert bounds_res.status_code == 200
    assert 'Bearbeitungsmodus aktivieren' in bounds_res.text
    assert '(&lt;Conf&gt;)' in bounds_res.text
    assert 'Zeitstempel übermitteln' in bounds_res.text
    assert 'Schnitt hinzufügen' in bounds_res.text
    assert 'Pipeline-Meilensteine' in bounds_res.text
    assert '1 von 1 abgeschlossen' in bounds_res.text

    proc_one = client.get('/studio-probe/generating_previews?rem=1', headers=de_headers)
    assert proc_one.status_code == 200
    assert 'Vorschauvideo wird erstellt' in proc_one.text
    assert '~1 Sekunde verbleibend' in proc_one.text

    proc_many = client.get(
        '/studio-probe/generating_previews?rem=5', headers=de_headers
    )
    assert proc_many.status_code == 200
    assert '~5 Sekunden verbleibend' in proc_many.text

    bumper_res = client.get('/studio-probe/pending_intro_outro', headers=de_headers)
    assert bumper_res.status_code == 200
    assert 'EREIGNIS-BRANDING & BUMPER' in bumper_res.text
    assert 'Eröffnungs-Intro' in bumper_res.text
    assert 'An Vortragenden übergeben' in bumper_res.text

    main_client = TestClient(app)
    js_res = main_client.get('/i18n/de.js')
    assert js_res.status_code == 200
    assert '"Segment Limit Reached": "Segmentlimit erreicht"' in js_res.text
    assert (
        '"Pipeline complete! Reloading studio...": '
        '"Pipeline abgeschlossen! Studio wird neu geladen..."'
    ) in js_res.text
    assert '"Total Cut Duration (%(num)d cut):"' in js_res.text
    assert '"Gesamte Schnittdauer (%(num)d Schnitt):"' in js_res.text
    assert '"Gesamte Schnittdauer (%(num)d Schnitte):"' in js_res.text
    assert '"Queued": "In Warteschlange"' in js_res.text
    assert '"Running": "Läuft"' in js_res.text
    assert '"Cancelled": "Abgebrochen"' in js_res.text


def test_admin_templates_and_js_catalog_german() -> None:
    """Admin templates and JS catalog render German translations cleanly."""
    from datetime import datetime
    from types import SimpleNamespace

    _clear_i18n_caches()
    probe_app = FastAPI()
    probe_app.add_middleware(i18n.LocaleMiddleware)

    def _ctx(active_page: str, **extra: object) -> dict[str, object]:
        return {
            'active_page': active_page,
            'admin_user': SimpleNamespace(
                id=1, email='admin@example.com', role='admin'
            ),
            **extra,
        }

    @probe_app.get('/admin-probe/dashboard')
    def admin_dashboard_probe(request: Request) -> Response:
        return templating.templates.TemplateResponse(
            request,
            'admin_dashboard.html.jinja',
            _ctx(
                'dashboard',
                db_status='Healthy',
                redis_status='Down',
                storage_status='Healthy',
                light_workers=2,
                heavy_workers=1,
                total_bytes=100 * 1073741824,
                used_bytes=42 * 1073741824,
                free_bytes=58 * 1073741824,
                settings=[
                    {
                        'key': 'detect_duration_tolerance_seconds',
                        'title': 'Schedule Time Margin',
                        'value': 300.0,
                        'is_overridden': False,
                    },
                    {
                        'key': 'loudness_target_lufs',
                        'title': 'Speech Volume Level',
                        'value': -16.0,
                        'is_overridden': True,
                    },
                    {
                        'key': 'default_preview_preset',
                        'title': 'Draft Video Preview Quality',
                        'value': 'big_video',
                        'is_overridden': False,
                    },
                    {
                        'key': 'default_transcode_preset',
                        'title': 'Final Video Export Quality',
                        'value': '1080p_default',
                        'is_overridden': True,
                    },
                ],
            ),
        )

    @probe_app.get('/admin-probe/users')
    def admin_users_probe(request: Request) -> Response:
        return templating.templates.TemplateResponse(
            request,
            'admin_users.html.jinja',
            _ctx(
                'users',
                user=SimpleNamespace(id=1, email='admin@example.com', role='admin'),
                macro_stats={
                    'total_users': 2,
                    'active_users': 1,
                    'inactive_users': 1,
                    'admin_users': 1,
                    'organizer_users': 1,
                    'pending_requests': 1,
                },
                pagination={
                    'start_item': 1,
                    'end_item': 1,
                    'total_items': 1,
                    'page': 1,
                    'total_pages': 2,
                    'has_prev': False,
                    'has_next': True,
                    'prev_page': 0,
                    'next_page': 2,
                },
                search='',
                pending_filter=False,
                users=[
                    SimpleNamespace(
                        id=2,
                        email='u@example.com',
                        role='user',
                        is_active=True,
                        organizer_requested=True,
                        organizer_request_note='Conf',
                        created_at=datetime(2025, 1, 1, 12, 0),
                    )
                ],
            ),
        )

    @probe_app.get('/admin-probe/events')
    def admin_events_probe(request: Request) -> Response:
        return templating.templates.TemplateResponse(
            request,
            'admin_events.html.jinja',
            _ctx(
                'events',
                macro_stats={
                    'total_events': 1,
                    'total_talks': 2,
                    'total_done': 1,
                    'total_processing': 0,
                    'total_broken': 1,
                },
                pagination={
                    'start_item': 1,
                    'end_item': 1,
                    'total_items': 1,
                    'page': 1,
                    'total_pages': 1,
                    'has_prev': False,
                    'has_next': False,
                    'prev_page': 0,
                    'next_page': 2,
                },
                events=[
                    {
                        'id': 10,
                        'name': 'FOSSASIA',
                        'created_by_user_id': 7,
                        'creator_email': None,
                        'total_talks': 2,
                        'done_count': 1,
                        'broken_count': 1,
                        'processing_count': 0,
                        'pending_count': 0,
                        'preview_count': 0,
                        'waiting_count': 0,
                        'progress_pct': 50.0,
                    }
                ],
            ),
        )

    @probe_app.get('/admin-probe/event-detail')
    def admin_event_detail_probe(request: Request) -> Response:
        return templating.templates.TemplateResponse(
            request,
            'admin_event_detail.html.jinja',
            _ctx(
                'events',
                event=SimpleNamespace(
                    id=10,
                    name='FOSSASIA',
                    created_by_user=None,
                    created_by_user_id=7,
                ),
                progress_pct=50,
                event_stats={
                    'total': 1,
                    'done': 0,
                    'processing': 1,
                    'pending': 0,
                    'preview': 0,
                    'broken': 0,
                },
                talks=[
                    SimpleNamespace(
                        id=99,
                        title='Keynote',
                        room='Main',
                        start=datetime(2025, 1, 1, 10, 0),
                        end=datetime(2025, 1, 1, 10, 30),
                        status='cutting',
                    )
                ],
            ),
        )

    @probe_app.get('/admin-probe/settings')
    def admin_settings_probe(request: Request) -> Response:
        return templating.templates.TemplateResponse(
            request,
            'admin_settings.html.jinja',
            _ctx(
                'settings',
                status_msg='saved',
                error_msg=None,
                settings=[
                    {
                        'key': 'detect_duration_tolerance_seconds',
                        'title': 'Schedule Margin',
                        'description': '',
                        'input_type': 'range',
                        'value': 300.0,
                        'is_overridden': False,
                        'options': [],
                    },
                    {
                        'key': 'default_preview_preset',
                        'title': 'Draft Preview',
                        'description': '',
                        'input_type': 'select',
                        'value': '360p',
                        'is_overridden': True,
                        'options': [{'value': '360p', 'label': '360p'}],
                    },
                ],
            ),
        )

    client = TestClient(probe_app)
    de_headers = {'Accept-Language': 'de'}

    dash_res = client.get('/admin-probe/dashboard', headers=de_headers)
    assert dash_res.status_code == 200
    assert 'Admin-Dashboard' in dash_res.text
    assert 'Seitenleisten-Navigation' in dash_res.text
    assert 'Admin-Bereich verlassen' in dash_res.text
    assert 'Fehlerfrei' in dash_res.text
    assert 'Ausgefallen' in dash_res.text
    assert 'Festplattenspeicher' in dash_res.text
    assert '42.0 / 100.0 GB' in dash_res.text
    assert 'Konfigurationsübersicht' in dash_res.text
    assert 'Einstellungen bearbeiten' in dash_res.text
    assert 'Zeitplan-Toleranz' in dash_res.text
    assert '±5 Min.' in dash_res.text
    assert '-16.0 LUFS' in dash_res.text
    assert 'Hohe Details (640x360)' in dash_res.text
    assert 'Full HD (1080p)' in dash_res.text
    assert 'Systemstandard' in dash_res.text
    assert 'Benutzerdefiniert' in dash_res.text

    users_res = client.get('/admin-probe/users', headers=de_headers)
    assert users_res.status_code == 200
    assert 'Benutzerübersicht — Admin-Konsole' in users_res.text
    assert 'Plattform-Benutzer' in users_res.text
    assert '1–1 von 1 Benutzer' in users_res.text
    assert 'Organisator angefragt' in users_res.text
    assert 'Genehmigen' in users_res.text
    assert 'Deaktivieren' in users_res.text
    assert (
        'Zeige <strong>1</strong> &ndash; <strong>1</strong> von <strong>1</strong> Benutzer'
        in users_res.text
    )
    assert 'Seite 1 von 2' in users_res.text
    assert 'Organisator-Anfrage genehmigen?' in users_res.text

    events_res = client.get('/admin-probe/events', headers=de_headers)
    assert events_res.status_code == 200
    assert 'Veranstaltungsübersicht — Admin-Konsole' in events_res.text
    assert 'Plattform-Veranstaltungen' in events_res.text
    assert '1–1 von 1 Veranstaltung angezeigt' in events_res.text
    assert '2 Vorträge registriert' in events_res.text
    assert 'Benutzer #7' in events_res.text
    assert '1 fertig' in events_res.text
    assert '1 fehlerhaft' in events_res.text
    assert 'Vorträge anzeigen' in events_res.text

    detail_res = client.get('/admin-probe/event-detail', headers=de_headers)
    assert detail_res.status_code == 200
    assert 'FOSSASIA — Vortragsdetails — Admin-Konsole' in detail_res.text
    assert 'Veranstaltungs-ID: <strong>#10</strong>' in detail_res.text
    assert 'Benutzer #7' in detail_res.text
    assert '50% fertig' in detail_res.text
    assert 'Vorträge in FOSSASIA' in detail_res.text
    assert '1 Vortrag' in detail_res.text
    assert 'Zurück zu den Veranstaltungen' in detail_res.text
    assert 'Wird geschnitten' in detail_res.text
    assert 'Im Studio öffnen' in detail_res.text
    assert 'Jan 01, 10:00' in detail_res.text
    assert '30:00' in detail_res.text

    settings_res = client.get('/admin-probe/settings', headers=de_headers)
    assert settings_res.status_code == 200
    assert 'Plattform-Einstellungen' in settings_res.text
    assert 'Laufzeit-Überschreibungen aktiv' in settings_res.text
    assert 'Einstellungen erfolgreich gespeichert.' in settings_res.text
    assert 'Zeitplan-Toleranz' in settings_res.text
    assert 'Systemstandard' in settings_res.text
    assert 'Benutzerdefiniert' in settings_res.text
    assert 'Schnellauswahl:' in settings_res.text
    assert '1 Min. (Streng)' in settings_res.text
    assert '5 Min. (Standard)' in settings_res.text
    assert 'Alle auf Standard zurücksetzen' in settings_res.text
    assert 'Auf Systemstandards zurücksetzen?' in settings_res.text

    main_client = TestClient(app)
    js_res = main_client.get('/i18n/de.js')
    assert js_res.status_code == 200
    assert '"Deactivate Account": "Konto deaktivieren"' in js_res.text
    assert (
        '"User #%(id)s promoted to organizer": '
        '"Benutzer #%(id)s zum Organisator befördert"'
    ) in js_res.text
    assert '"%(num)d min (Default)":' in js_res.text
    assert '"%(num)d Min. (Standard)"' in js_res.text
