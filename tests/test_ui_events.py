import html
import re
import shutil
import subprocess
import urllib.parse
from collections.abc import Iterator
from datetime import UTC, date, datetime, timedelta
from unittest.mock import MagicMock

import pytest
from fastapi.testclient import TestClient
from httpx2 import Response
from sqlalchemy import func, select
from sqlalchemy.orm import Session, sessionmaker

from app import models
from app.auth import hash_api_key
from app.consts import AuthRole, JobKind, JobStatus, TalkStatus
from app.db import Base, engine
from app.main import app
from app.security import create_session_token, create_sso_token, hash_password
from app.storage import get_storage_backend


TestingSessionLocal = sessionmaker(autocommit=False, autoflush=False)


@pytest.fixture(scope='module', autouse=True)
def setup_database() -> Iterator[None]:
    Base.metadata.create_all(bind=engine)
    yield


@pytest.fixture
def client() -> TestClient:
    return TestClient(app)


def create_user(db_session: Session, email: str, role: str) -> models.User:
    user = models.User(
        email=email,
        hashed_password=hash_password('testpass123'),
        role=role,
        is_active=True,
        is_verified=True,
    )
    db_session.add(user)
    db_session.commit()
    db_session.refresh(user)
    return user


def authenticate_client(client: TestClient, user: models.User) -> None:
    token = create_session_token(user.id, user.role)
    client.cookies.set('veditor_session', token)


def test_get_events_unauthenticated(client: TestClient) -> None:
    response = client.get('/studio/events', follow_redirects=False)
    assert response.status_code == 302
    assert response.headers['location'] == '/login?next=/studio/events'


def test_get_events_forbidden_for_user_role(
    client: TestClient, db_session: Session
) -> None:
    user = create_user(db_session, 'viewer@test.com', 'user')
    authenticate_client(client, user)

    response = client.get('/studio/events', follow_redirects=False)
    assert response.status_code == 302
    assert response.headers['location'] == '/studio'

    followed = client.get('/studio/events', follow_redirects=True)
    assert followed.status_code == 200
    assert 'You do not have the permission to access that page' in followed.text
    assert 'alert alert-danger' in followed.text


def test_get_events_organizer_empty(client: TestClient, db_session: Session) -> None:
    organizer = create_user(db_session, 'organizer1@test.com', 'organizer')
    authenticate_client(client, organizer)

    response = client.get('/studio/events')
    assert response.status_code == 200
    assert 'Events' in response.text
    assert 'Events — VEditor' in response.text
    assert 'Create Event' in response.text
    assert 'No events found. Create your first event above.' in response.text
    assert 'action="/studio/events"' in response.text
    assert 'name="name"' in response.text


def test_get_events_organizer_isolation(
    client: TestClient, db_session: Session
) -> None:
    org1 = create_user(db_session, 'org1@test.com', 'organizer')
    org2 = create_user(db_session, 'org2@test.com', 'organizer')

    event1 = models.Event(name='Org 1 Summit', created_by_user_id=org1.id)
    event2 = models.Event(name='Org 2 Conference', created_by_user_id=org2.id)
    db_session.add_all([event1, event2])
    db_session.commit()

    # Logged in as org1: should see event1 but NOT event2
    authenticate_client(client, org1)
    response = client.get('/studio/events')
    assert response.status_code == 200
    assert 'Org 1 Summit' in response.text
    assert 'Org 2 Conference' not in response.text
    assert f'/studio?event_id={event1.id}' in response.text
    assert 'View Talks' in response.text


def test_get_events_admin_sees_only_own(
    client: TestClient, db_session: Session
) -> None:
    admin = create_user(db_session, 'admin@test.com', 'admin')
    org = create_user(db_session, 'org_events@test.com', 'organizer')

    event1 = models.Event(name='Admin Event Alpha', created_by_user_id=admin.id)
    event2 = models.Event(name='Org Event Beta', created_by_user_id=org.id)
    db_session.add_all([event1, event2])
    db_session.commit()

    authenticate_client(client, admin)
    response = client.get('/studio/events')
    assert response.status_code == 200
    assert 'Admin Event Alpha' in response.text
    assert 'Org Event Beta' not in response.text
    assert 'admin@test.com' in response.text
    assert 'org_events@test.com' not in response.text


def test_post_events_unauthenticated(client: TestClient) -> None:
    response = client.post(
        '/studio/events',
        data={'name': 'Unauthorized Conf'},
        follow_redirects=False,
    )
    assert response.status_code in (302, 303)
    assert response.headers['location'] == '/login'


def test_post_events_forbidden_for_user_role(
    client: TestClient, db_session: Session
) -> None:
    user = create_user(db_session, 'user_post@test.com', 'user')
    authenticate_client(client, user)

    response = client.post('/studio/events', data={'name': 'Forbidden Conf'})
    assert response.status_code == 403
    assert response.json()['detail'] == "Operation requires minimum role 'organizer'"


def test_post_events_empty_name(client: TestClient, db_session: Session) -> None:
    organizer = create_user(db_session, 'org_empty@test.com', 'organizer')
    authenticate_client(client, organizer)

    response = client.post('/studio/events', data={'name': '   '})
    assert response.status_code == 400
    assert 'Event name is required.' in response.text


def test_post_events_success_organizer(client: TestClient, db_session: Session) -> None:
    organizer = create_user(db_session, 'org_creator@test.com', 'organizer')
    authenticate_client(client, organizer)

    response = client.post(
        '/studio/events',
        data={'name': 'FOSSASIA Summit 2026 Organizer Post'},
        follow_redirects=False,
    )
    assert response.status_code == 303

    event = db_session.scalar(
        select(models.Event)
        .where(models.Event.name == 'FOSSASIA Summit 2026 Organizer Post')
        .order_by(models.Event.id.desc())
    )
    assert event is not None
    assert event.created_by_user_id == organizer.id
    assert response.headers['location'] == '/studio/events'


def test_sidebar_nav_events_link_visibility(
    client: TestClient, db_session: Session
) -> None:
    # 1. Unauthenticated: nav-events-link should not exist
    resp_anon = client.get('/studio')
    assert 'id="nav-events-link"' not in resp_anon.text

    # 2. User role: nav-events-link should not exist
    user = create_user(db_session, 'regular_user@test.com', 'user')
    authenticate_client(client, user)
    resp_user = client.get('/studio')
    assert 'id="nav-events-link"' not in resp_user.text
    assert 'id="btn-events-link"' not in resp_user.text

    # 3. Organizer role: nav-events-link should exist
    organizer = create_user(db_session, 'nav_org@test.com', 'organizer')
    authenticate_client(client, organizer)
    resp_org = client.get('/studio')
    assert 'id="nav-events-link"' in resp_org.text
    assert 'id="btn-events-link"' in resp_org.text

    # When on /studio/events, nav link has active class
    resp_events = client.get('/studio/events')
    assert 'id="nav-events-link"' in resp_events.text
    assert 'nav-item active' in resp_events.text

    # 4. Admin role: nav-events-link and btn-events-link exist
    admin = create_user(db_session, 'nav_admin@test.com', 'admin')
    authenticate_client(client, admin)
    resp_admin = client.get('/studio')
    assert 'id="nav-events-link"' in resp_admin.text
    assert 'id="btn-events-link"' in resp_admin.text


def test_dashboard_quick_talk_event_selection(
    client: TestClient, db_session: Session
) -> None:
    org1 = create_user(db_session, 'qt_org1@test.com', 'organizer')
    org2 = create_user(db_session, 'qt_org2@test.com', 'organizer')

    # 1. Organizer with no events sees text input fallback
    authenticate_client(client, org1)
    resp_empty = client.get('/studio')
    assert '<input type="text" id="quick-event-name"' in resp_empty.text

    # 2. Add events for org1 and org2
    event1 = models.Event(name='Org1 Selectable Summit', created_by_user_id=org1.id)
    event2 = models.Event(name='Org2 Private Conference', created_by_user_id=org2.id)
    db_session.add_all([event1, event2])
    db_session.commit()

    # 3. Org1 should see <select id="quick-event-name"> with event1, but NOT event2
    resp_org1 = client.get('/studio')
    assert '<select id="quick-event-name"' in resp_org1.text
    assert 'Org1 Selectable Summit' in resp_org1.text
    assert 'Org2 Private Conference' not in resp_org1.text

    # 4. Admin should see no events (text input fallback) if they didn't create any
    admin = create_user(db_session, 'qt_admin@test.com', 'admin')
    authenticate_client(client, admin)
    resp_admin = client.get('/studio')
    assert '<input type="text" id="quick-event-name"' in resp_admin.text
    assert 'Org1 Selectable Summit' not in resp_admin.text
    assert 'Org2 Private Conference' not in resp_admin.text


def test_dashboard_attach_room_event_selection(
    client: TestClient, db_session: Session
) -> None:
    org1 = create_user(db_session, 'att_org1@test.com', 'organizer')
    org2 = create_user(db_session, 'att_org2@test.com', 'organizer')

    # 1. Organizer with no events sees empty events option in attach modal
    authenticate_client(client, org1)
    resp_empty = client.get('/studio')
    assert '<select id="attach-event-select"' in resp_empty.text
    assert 'No events found' in resp_empty.text

    # 2. Add events for org1 and org2
    event1 = models.Event(name='Org1 Attach Summit', created_by_user_id=org1.id)
    event2 = models.Event(name='Org2 Other Conf', created_by_user_id=org2.id)
    db_session.add_all([event1, event2])
    db_session.commit()

    # 3. Org1 should see <select id="attach-event-select"> with event1, but NOT event2
    resp_org1 = client.get('/studio')
    assert '<select id="attach-event-select"' in resp_org1.text
    assert f'value="{event1.id}"' in resp_org1.text
    assert 'Org1 Attach Summit' in resp_org1.text
    assert 'Org2 Other Conf' not in resp_org1.text

    # 4. When scoped to event1 via query param, event1 is selected in attach modal
    resp_scoped = client.get(f'/studio?event_id={event1.id}')
    assert (
        f'<option value="{event1.id}" data-event-id="{event1.id}" selected>Org1 Attach Summit</option>'
        in resp_scoped.text
    )
    assert '<select id="attach-room-select"' in resp_scoped.text


def test_events_page_renders_clickable_name_and_action_buttons(
    client: TestClient, db_session: Session
) -> None:
    org = create_user(db_session, 'ui_actions_org@test.com', 'organizer')
    event = models.Event(name='Clickable Summit', created_by_user_id=org.id)
    db_session.add(event)
    db_session.commit()

    authenticate_client(client, org)
    response = client.get('/studio/events')
    assert response.status_code == 200
    # Clickable name linking to /studio?event_id={id}
    assert f'href="/studio?event_id={event.id}"' in response.text
    assert 'event-title-link' in response.text
    assert 'Clickable Summit' in response.text
    # Edit & Delete buttons
    assert 'class="btn btn-ghost btn-sm btn-edit-event"' in response.text
    assert (
        'class="btn btn-ghost btn-sm btn-delete-event btn-danger-ghost"'
        in response.text
    )
    assert f'data-event-id="{event.id}"' in response.text
    # Edit Modal
    assert 'id="modal-edit-event"' in response.text
    assert 'id="edit-event-form"' in response.text
    # Delete Modal
    assert 'id="modal-delete-event"' in response.text
    assert 'id="delete-event-form"' in response.text


def test_post_events_edit_success_and_permissions(
    client: TestClient, db_session: Session
) -> None:
    org1 = create_user(db_session, 'edit_org1@test.com', 'organizer')
    org2 = create_user(db_session, 'edit_org2@test.com', 'organizer')
    admin = create_user(db_session, 'edit_admin@test.com', 'admin')

    event = models.Event(name='Original Name', created_by_user_id=org1.id)
    db_session.add(event)
    db_session.commit()

    # 1. Unauthenticated
    resp = client.post(
        f'/studio/events/{event.id}/edit',
        data={'name': 'Hacked'},
        follow_redirects=False,
    )
    assert resp.status_code in (302, 303)
    assert resp.headers['location'] == '/login'

    # 2. Non-owning organizer gets 403
    authenticate_client(client, org2)
    resp_org2 = client.post(
        f'/studio/events/{event.id}/edit',
        data={'name': 'Org2 Rename'},
    )
    assert resp_org2.status_code == 403

    # 3. Empty name gets 400
    authenticate_client(client, org1)
    resp_empty = client.post(
        f'/studio/events/{event.id}/edit',
        data={'name': '   '},
    )
    assert resp_empty.status_code == 400

    # 4. Owning organizer succeeds
    resp_owner = client.post(
        f'/studio/events/{event.id}/edit',
        data={'name': 'Renamed By Owner'},
        follow_redirects=False,
    )
    assert resp_owner.status_code == 303
    assert resp_owner.headers['location'] == '/studio/events'
    db_session.refresh(event)
    assert event.name == 'Renamed By Owner'

    # 5. Admin can rename any event
    authenticate_client(client, admin)
    resp_admin = client.post(
        f'/studio/events/{event.id}/edit',
        data={'name': 'Renamed By Admin'},
        follow_redirects=False,
    )
    assert resp_admin.status_code == 303
    db_session.refresh(event)
    assert event.name == 'Renamed By Admin'


def test_post_events_delete_success_and_permissions(
    client: TestClient, db_session: Session
) -> None:
    org1 = create_user(db_session, 'del_org1@test.com', 'organizer')
    org2 = create_user(db_session, 'del_org2@test.com', 'organizer')
    admin = create_user(db_session, 'del_admin@test.com', 'admin')

    event1 = models.Event(name='Event To Delete 1', created_by_user_id=org1.id)
    event2 = models.Event(name='Event To Delete 2', created_by_user_id=org1.id)
    db_session.add_all([event1, event2])
    db_session.commit()

    # 1. Non-owning organizer gets 403
    authenticate_client(client, org2)
    resp_org2 = client.post(f'/studio/events/{event1.id}/delete')
    assert resp_org2.status_code == 403

    # 2. Owning organizer deletes event1
    authenticate_client(client, org1)
    resp_owner = client.post(
        f'/studio/events/{event1.id}/delete',
        follow_redirects=False,
    )
    assert resp_owner.status_code == 303
    assert resp_owner.headers['location'] == '/studio/events'
    assert (
        db_session.scalar(select(models.Event).where(models.Event.id == event1.id))
        is None
    )

    # 3. Admin deletes event2
    authenticate_client(client, admin)
    resp_admin = client.post(
        f'/studio/events/{event2.id}/delete',
        follow_redirects=False,
    )
    assert resp_admin.status_code == 303
    assert (
        db_session.scalar(select(models.Event).where(models.Event.id == event2.id))
        is None
    )


def test_delete_studio_event_teardown_and_failure_resilience(
    client: TestClient, db_session: Session
) -> None:
    org = create_user(db_session, 'teardown_org@test.com', 'organizer')
    event = models.Event(name='Teardown Event', created_by_user_id=org.id)
    db_session.add(event)
    db_session.commit()
    db_session.refresh(event)

    now = datetime.now(tz=UTC)
    talk = models.Talk(
        event_id=event.id,
        title='Teardown Talk',
        room='Room 1',
        start=now,
        end=now + timedelta(minutes=30),
        status=TalkStatus.PREVIEW,
    )
    db_session.add(talk)
    db_session.commit()
    db_session.refresh(talk)

    job = models.Job(talk_id=talk.id, kind=JobKind.TRANSCODE, status=JobStatus.QUEUED)
    review = models.Review(talk_id=talk.id, user_id=org.id, decision='approve')
    db_session.add_all([job, review])
    db_session.commit()

    # 1. When storage fails, RuntimeError is propagated and event is NOT deleted
    mock_storage = MagicMock()
    mock_storage.delete.side_effect = OSError('Storage disk unreachable')
    app.dependency_overrides[get_storage_backend] = lambda: mock_storage

    authenticate_client(client, org)
    try:
        with pytest.raises(RuntimeError, match='Cleanup failed'):
            client.post(f'/studio/events/{event.id}/delete')

        # Verify event, talk, job, and review still exist
        assert (
            db_session.scalar(select(models.Event).where(models.Event.id == event.id))
            is not None
        )
        assert (
            db_session.scalar(select(models.Talk).where(models.Talk.id == talk.id))
            is not None
        )
        assert (
            db_session.scalar(select(models.Job).where(models.Job.id == job.id))
            is not None
        )
        assert (
            db_session.scalar(
                select(models.Review).where(models.Review.id == review.id)
            )
            is not None
        )
    finally:
        app.dependency_overrides.pop(get_storage_backend, None)

    # 2. When storage succeeds, jobs/reviews/talk/event are deleted
    mock_storage_ok = MagicMock()
    app.dependency_overrides[get_storage_backend] = lambda: mock_storage_ok
    try:
        resp = client.post(f'/studio/events/{event.id}/delete', follow_redirects=False)
        assert resp.status_code == 303
        mock_storage_ok.delete.assert_called_once_with(str(talk.id))

        assert (
            db_session.scalar(select(models.Event).where(models.Event.id == event.id))
            is None
        )
        assert (
            db_session.scalar(select(models.Talk).where(models.Talk.id == talk.id))
            is None
        )
        assert (
            db_session.scalar(select(models.Job).where(models.Job.id == job.id)) is None
        )
        assert (
            db_session.scalar(
                select(models.Review).where(models.Review.id == review.id)
            )
            is None
        )
    finally:
        app.dependency_overrides.pop(get_storage_backend, None)


def test_delete_studio_event_multi_talk_failure_resilience_and_retry(
    client: TestClient, db_session: Session
) -> None:
    org = create_user(db_session, 'multi_teardown_org@test.com', 'organizer')
    event = models.Event(name='Multi Teardown Event', created_by_user_id=org.id)
    db_session.add(event)
    db_session.commit()
    db_session.refresh(event)

    now = datetime.now(tz=UTC)
    talk1 = models.Talk(
        event_id=event.id,
        title='Teardown Talk 1',
        room='Room 1',
        start=now,
        end=now + timedelta(minutes=30),
        status=TalkStatus.PREVIEW,
    )
    talk2 = models.Talk(
        event_id=event.id,
        title='Teardown Talk 2',
        room='Room 2',
        start=now + timedelta(hours=1),
        end=now + timedelta(hours=1, minutes=30),
        status=TalkStatus.PREVIEW,
    )
    db_session.add_all([talk1, talk2])
    db_session.commit()
    db_session.refresh(talk1)
    db_session.refresh(talk2)

    job1 = models.Job(talk_id=talk1.id, kind=JobKind.TRANSCODE, status=JobStatus.QUEUED)
    review1 = models.Review(talk_id=talk1.id, user_id=org.id, decision='approve')
    job2 = models.Job(talk_id=talk2.id, kind=JobKind.TRANSCODE, status=JobStatus.QUEUED)
    review2 = models.Review(talk_id=talk2.id, user_id=org.id, decision='approve')
    db_session.add_all([job1, review1, job2, review2])
    db_session.commit()

    def mock_delete(key: str) -> None:
        if key == str(talk1.id):
            return
        raise OSError('Storage failure on talk 2')

    mock_storage = MagicMock()
    mock_storage.delete.side_effect = mock_delete
    app.dependency_overrides[get_storage_backend] = lambda: mock_storage

    authenticate_client(client, org)
    try:
        with pytest.raises(RuntimeError, match='Cleanup failed for talk'):
            client.post(f'/studio/events/{event.id}/delete')

        # Verify event, both talks, and their jobs/reviews remain untouched in DB
        assert (
            db_session.scalar(select(models.Event).where(models.Event.id == event.id))
            is not None
        )
        assert (
            db_session.scalar(select(models.Talk).where(models.Talk.id == talk1.id))
            is not None
        )
        assert (
            db_session.scalar(select(models.Talk).where(models.Talk.id == talk2.id))
            is not None
        )
        assert (
            db_session.scalar(select(models.Job).where(models.Job.id == job1.id))
            is not None
        )
        assert (
            db_session.scalar(select(models.Job).where(models.Job.id == job2.id))
            is not None
        )
        assert (
            db_session.scalar(
                select(models.Review).where(models.Review.id == review1.id)
            )
            is not None
        )
        assert (
            db_session.scalar(
                select(models.Review).where(models.Review.id == review2.id)
            )
            is not None
        )
    finally:
        app.dependency_overrides.pop(get_storage_backend, None)

    # When storage succeeds on retry, all talks, jobs, reviews, and event are deleted
    mock_storage_ok = MagicMock()
    app.dependency_overrides[get_storage_backend] = lambda: mock_storage_ok
    try:
        resp = client.post(f'/studio/events/{event.id}/delete', follow_redirects=False)
        assert resp.status_code == 303

        assert (
            db_session.scalar(select(models.Event).where(models.Event.id == event.id))
            is None
        )
        assert (
            db_session.scalar(select(models.Talk).where(models.Talk.id == talk1.id))
            is None
        )
        assert (
            db_session.scalar(select(models.Talk).where(models.Talk.id == talk2.id))
            is None
        )
        assert (
            db_session.scalar(
                select(func.count())
                .select_from(models.Job)
                .where(models.Job.id.in_([job1.id, job2.id]))
            )
            == 0
        )
        assert (
            db_session.scalar(
                select(func.count())
                .select_from(models.Review)
                .where(models.Review.id.in_([review1.id, review2.id]))
            )
            == 0
        )
    finally:
        app.dependency_overrides.pop(get_storage_backend, None)


def test_dashboard_talks_scoped_to_organizers_events(
    client: TestClient, db_session: Session
) -> None:
    org1 = create_user(db_session, 'scope_org1@test.com', 'organizer')
    org2 = create_user(db_session, 'scope_org2@test.com', 'organizer')
    admin = create_user(db_session, 'scope_admin@test.com', 'admin')

    event1 = models.Event(name='Summit Alpha', created_by_user_id=org1.id)
    event2 = models.Event(name='Conf Beta', created_by_user_id=org2.id)
    db_session.add_all([event1, event2])
    db_session.commit()

    now = datetime.now(tz=UTC)
    talk1 = models.Talk(
        event_id=event1.id,
        title='Org1 Exclusive Talk Alpha',
        room='Hall 1',
        start=now,
        end=now + timedelta(minutes=45),
        status=TalkStatus.WAITING_FILES,
    )
    talk2 = models.Talk(
        event_id=event2.id,
        title='Org2 Exclusive Talk Beta',
        room='Hall 2',
        start=now,
        end=now + timedelta(minutes=45),
        status=TalkStatus.WAITING_FILES,
    )
    db_session.add_all([talk1, talk2])
    db_session.commit()

    # 1. Organizer 1 visits /studio: only sees Talk 1, NOT Talk 2
    authenticate_client(client, org1)
    resp_org1 = client.get('/studio')
    assert 'Org1 Exclusive Talk Alpha' in resp_org1.text
    assert 'Org2 Exclusive Talk Beta' not in resp_org1.text
    # Check stats count is 1
    assert '1 result' in resp_org1.text

    # 2. Organizer 2 visits /studio: only sees Talk 2, NOT Talk 1
    authenticate_client(client, org2)
    resp_org2 = client.get('/studio')
    assert 'Org2 Exclusive Talk Beta' in resp_org2.text
    assert 'Org1 Exclusive Talk Alpha' not in resp_org2.text
    assert '1 result' in resp_org2.text

    # 3. Admin visits /studio: sees NO talks (as they didn't create these events)
    authenticate_client(client, admin)
    resp_admin = client.get('/studio')
    assert 'Org1 Exclusive Talk Alpha' not in resp_admin.text
    assert 'Org2 Exclusive Talk Beta' not in resp_admin.text

    # 4. Organizer 1 filters by event2 (not owned): sees 0 talks
    authenticate_client(client, org1)
    resp_cross_filter = client.get(f'/studio?event_id={event2.id}')
    assert 'Org1 Exclusive Talk Alpha' not in resp_cross_filter.text
    assert 'Org2 Exclusive Talk Beta' not in resp_cross_filter.text
    assert '0 results' in resp_cross_filter.text

    # 5. Organizer 1 filters by event1 (owned): sees Talk 1
    resp_own_filter = client.get(f'/studio?event_id={event1.id}')
    assert 'Org1 Exclusive Talk Alpha' in resp_own_filter.text
    assert '1 result' in resp_own_filter.text


def test_create_quick_talk_with_session_cookie(
    client: TestClient, db_session: Session
) -> None:
    org = create_user(db_session, 'quicktalk_org@test.com', 'organizer')
    event = models.Event(name='Quick Talk Conference', created_by_user_id=org.id)
    db_session.add(event)
    db_session.commit()
    db_session.refresh(event)

    authenticate_client(client, org)

    # Submit quick talk under this event
    res = client.post(
        '/talks/schedule/import',
        json={
            'event_id': event.id,
            'event_name': event.name,
            'title': 'Modern Pipelines with PyAV',
            'room': 'Room 101',
        },
    )
    assert res.status_code == 200
    data = res.json()
    assert data['status'] == 'ok'
    assert data['event_id'] == event.id
    assert data['imported_count'] == 1

    # Verify talk exists in DB under event
    talk = db_session.scalar(
        select(models.Talk).where(
            models.Talk.event_id == event.id,
            models.Talk.title == 'Modern Pipelines with PyAV',
        )
    )
    assert talk is not None
    assert talk.room == 'Room 101'
    assert talk.status == TalkStatus.WAITING_FILES


def test_create_quick_talk_unauthorized_event(
    client: TestClient, db_session: Session
) -> None:
    org1 = create_user(db_session, 'org1_quicktalk@test.com', 'organizer')
    org2 = create_user(db_session, 'org2_quicktalk@test.com', 'organizer')
    event2 = models.Event(name='Org2 Conf', created_by_user_id=org2.id)
    db_session.add(event2)
    db_session.commit()
    db_session.refresh(event2)

    # Org1 tries to create talk in Org2's event
    authenticate_client(client, org1)
    res = client.post(
        '/talks/schedule/import',
        json={
            'event_id': event2.id,
            'title': 'Malicious Talk',
            'room': 'Room X',
        },
    )
    assert res.status_code == 403


def test_dashboard_edit_button_visible_for_organizer(
    client: TestClient, db_session: Session
) -> None:
    org = create_user(db_session, 'org_edit_btn@test.com', 'organizer')
    ev = models.Event(name='Edit Btn Conf', created_by_user_id=org.id)
    db_session.add(ev)
    db_session.commit()
    db_session.refresh(ev)
    talk = models.Talk(
        event_id=ev.id,
        title='Edit Me',
        room='Main',
        start=datetime.now(UTC),
        end=datetime.now(UTC),
    )
    db_session.add(talk)
    db_session.commit()

    authenticate_client(client, org)
    res = client.get('/studio')
    assert res.status_code == 200
    assert 'btn-edit-talk' in res.text


def test_dashboard_edit_button_hidden_for_sso(
    client: TestClient, db_session: Session
) -> None:
    org = create_user(db_session, 'org_sso_btn@test.com', 'organizer')
    ev = models.Event(name='SSO Btn Conf', created_by_user_id=org.id)
    db_session.add(ev)
    db_session.commit()
    db_session.refresh(ev)
    talk = models.Talk(
        event_id=ev.id,
        title='SSO Me',
        room='Main',
        start=datetime.now(UTC),
        end=datetime.now(UTC),
    )
    db_session.add(talk)
    db_session.commit()

    sso_token = create_sso_token(
        scope_type='talk', scope_id=talk.id, role=AuthRole.SPEAKER
    )
    client.cookies.set('veditor_session', sso_token)

    res = client.get('/studio')
    assert res.status_code == 200
    assert 'btn-edit-talk' not in res.text


def test_studio_edit_button_visible_for_organizer(
    client: TestClient, db_session: Session
) -> None:
    org = create_user(db_session, 'org_edit_studio_btn@test.com', 'organizer')
    ev = models.Event(name='Edit Studio Conf', created_by_user_id=org.id)
    db_session.add(ev)
    db_session.commit()
    db_session.refresh(ev)
    talk = models.Talk(
        event_id=ev.id,
        title='Edit Me Studio',
        room='Main',
        start=datetime.now(UTC),
        end=datetime.now(UTC),
    )
    db_session.add(talk)
    db_session.commit()

    authenticate_client(client, org)
    res = client.get(f'/studio/talks/{talk.id}')
    assert res.status_code == 200
    assert 'btn-edit-talk-studio' in res.text


def test_studio_edit_button_hidden_for_sso(
    client: TestClient, db_session: Session
) -> None:
    org = create_user(db_session, 'org_sso_studio_btn@test.com', 'organizer')
    ev = models.Event(name='SSO Studio Conf', created_by_user_id=org.id)
    db_session.add(ev)
    db_session.commit()
    db_session.refresh(ev)
    talk = models.Talk(
        event_id=ev.id,
        title='SSO Me Studio',
        room='Main',
        start=datetime.now(UTC),
        end=datetime.now(UTC),
    )
    db_session.add(talk)
    db_session.commit()

    sso_token = create_sso_token(
        scope_type='talk', scope_id=talk.id, role=AuthRole.SPEAKER
    )
    client.cookies.set('veditor_session', sso_token)

    res = client.get(f'/studio/talks/{talk.id}')
    assert res.status_code == 200
    assert 'btn-edit-talk-studio' not in res.text


def test_dashboard_room_attribute_escaped(
    client: TestClient, db_session: Session
) -> None:
    org = create_user(db_session, 'org_xss@test.com', 'organizer')
    ev = models.Event(name='XSS Conf', created_by_user_id=org.id)
    db_session.add(ev)
    db_session.commit()
    db_session.refresh(ev)
    talk = models.Talk(
        event_id=ev.id,
        title='Title "With Quotes"',
        room='Room "Breakout" <script>alert(1)</script>',
        start=datetime.now(UTC),
        end=datetime.now(UTC),
    )
    db_session.add(talk)
    db_session.commit()

    authenticate_client(client, org)
    res = client.get('/studio')
    assert res.status_code == 200
    assert (
        'data-room="Room &#34;Breakout&#34; &lt;script&gt;alert(1)&lt;/script&gt;"'
        in res.text
    )


def test_studio_room_attribute_escaped(client: TestClient, db_session: Session) -> None:
    org = create_user(db_session, 'org_studio_xss@test.com', 'organizer')
    ev = models.Event(name='Studio XSS Conf', created_by_user_id=org.id)
    db_session.add(ev)
    db_session.commit()
    db_session.refresh(ev)
    talk = models.Talk(
        event_id=ev.id,
        title='Title "With Quotes"',
        room='Room "Breakout" <script>alert(1)</script>',
        start=datetime.now(UTC),
        end=datetime.now(UTC),
    )
    db_session.add(talk)
    db_session.commit()

    authenticate_client(client, org)
    res = client.get(f'/studio/talks/{talk.id}')
    assert res.status_code == 200
    assert (
        'data-talk-room="Room &#34;Breakout&#34; &lt;script&gt;alert(1)&lt;/script&gt;"'
        in res.text
    )


def _seed_room_talks(
    db_session: Session,
) -> tuple[
    models.User,
    models.User,
    models.Event,
    models.Event,
    dict[str, models.Talk],
]:

    org = create_user(db_session, 'room_org@example.com', 'organizer')
    other_org = create_user(db_session, 'room_other_org@example.com', 'organizer')
    event = models.Event(name='Room Test Event', created_by_user_id=org.id)
    other_event = models.Event(
        name='Other Room Test Event', created_by_user_id=other_org.id
    )
    db_session.add_all([event, other_event])
    db_session.commit()

    now = datetime.now(tz=UTC)

    def make_talk(
        event_id: int, title: str, room: str | None, offset: int
    ) -> models.Talk:
        return models.Talk(
            event_id=event_id,
            title=title,
            room=room,
            start=now + timedelta(hours=offset),
            end=now + timedelta(hours=offset, minutes=30),
            status=TalkStatus.WAITING_FILES,
        )

    talks = {
        'main_1': make_talk(event.id, 'Main Stage Opening', 'Main Stage', 0),
        'main_2': make_talk(event.id, 'Main Stage Closing', 'Main Stage', 1),
        'workshop': make_talk(event.id, 'Workshop Hands-On', 'Room B/2', 2),
        'no_room': make_talk(event.id, 'Roomless Lightning Talk', None, 3),
        'other_event_main': make_talk(
            other_event.id, 'Other Event Main Stage Talk', 'Main Stage', 0
        ),
    }
    db_session.add_all(talks.values())
    db_session.commit()
    return org, other_org, event, other_event, talks


def _extract_href(page: str, css_class: str) -> str:

    match = re.search(
        rf'<a href="([^"]+)" class="[^"]*\b{re.escape(css_class)}\b[^"]*"', page
    )
    assert match, f'No link with class {css_class!r} found'
    return html.unescape(match.group(1))


def test_room_page_lists_only_talks_in_that_room(
    client: TestClient, db_session: Session
) -> None:
    org, _, event, _, _ = _seed_room_talks(db_session)
    authenticate_client(client, org)

    resp = client.get(f'/studio/rooms/Main Stage?event_id={event.id}')
    assert resp.status_code == 200
    assert 'id="talks-scope-title">Main Stage</h1>' in resp.text
    assert 'Main Stage Opening' in resp.text
    assert 'Main Stage Closing' in resp.text
    assert 'Workshop Hands-On' not in resp.text
    assert 'Roomless Lightning Talk' not in resp.text
    assert 'Other Event Main Stage Talk' not in resp.text
    assert '2 results' in resp.text
    # Stat cards count only the room's talks, not the whole workspace.
    assert '<span class="stat-value">2</span>' in resp.text
    # Filters submit back to the room page and keep the event scope.
    assert 'action="/studio/rooms/Main%20Stage"' in resp.text
    assert f'name="event_id" value="{event.id}"' in resp.text


def test_room_page_is_scoped_to_callers_events(
    client: TestClient, db_session: Session
) -> None:
    org, other_org, _, other_event, _ = _seed_room_talks(db_session)

    # Without an event filter, a same-named room in another organizer's event
    # must not leak into the listing.
    authenticate_client(client, org)
    resp = client.get('/studio/rooms/Main Stage')
    assert resp.status_code == 200
    assert 'Main Stage Opening' in resp.text
    assert 'Other Event Main Stage Talk' not in resp.text

    # Asking for an event the caller does not own yields nothing.
    resp = client.get(f'/studio/rooms/Main Stage?event_id={other_event.id}')
    assert resp.status_code == 200
    assert 'Other Event Main Stage Talk' not in resp.text
    assert '0 results' in resp.text

    authenticate_client(client, other_org)
    resp = client.get(f'/studio/rooms/Main Stage?event_id={other_event.id}')
    assert 'Other Event Main Stage Talk' in resp.text
    assert 'Main Stage Opening' not in resp.text
    assert '1 result' in resp.text


def test_room_page_supports_status_and_search_filters(
    client: TestClient, db_session: Session
) -> None:
    org, _, event, _, talks = _seed_room_talks(db_session)
    talks['main_2'].status = TalkStatus.DONE
    db_session.commit()
    authenticate_client(client, org)

    resp = client.get(
        f'/studio/rooms/Main Stage?event_id={event.id}&status_filter=done'
    )
    assert 'Main Stage Closing' in resp.text
    assert 'Main Stage Opening' not in resp.text

    resp = client.get(f'/studio/rooms/Main Stage?event_id={event.id}&q=opening')
    assert 'Main Stage Opening' in resp.text
    assert 'Main Stage Closing' not in resp.text
    clear_href = f'href="/studio/rooms/Main%20Stage?event_id={event.id}"'
    assert f'{clear_href} class="btn btn-ghost" id="clear-btn"' in resp.text


def test_dashboard_room_filter_and_sorting(
    client: TestClient, db_session: Session
) -> None:
    org, _, event, _, talks = _seed_room_talks(db_session)
    talks['main_1'].title = 'Zeta Opening'
    talks['main_2'].title = 'Alpha Closing'
    talks['workshop'].title = 'ÉCOLE Session'
    db_session.commit()
    authenticate_client(client, org)

    resp = client.get(
        f'/studio?event_id={event.id}&room_filter=Main%20Stage&sort_by=title&sort_dir=asc'
    )
    assert resp.status_code == 200
    assert 'Zeta Opening' in resp.text
    assert 'Alpha Closing' in resp.text
    assert 'ÉCOLE Session' not in resp.text
    assert 'Roomless Lightning Talk' not in resp.text
    assert resp.text.index('Alpha Closing') < resp.text.index('Zeta Opening')
    assert 'name="room_filter"' in resp.text
    assert 'name="sort_by"' in resp.text
    assert 'name="sort_dir"' in resp.text
    assert 'id="clear-btn"' in resp.text

    # Invalid values are ignored safely and retain the default start-time order.
    invalid = client.get(
        f'/studio?event_id={event.id}&sort_by=not_a_column&sort_dir=sideways'
    )
    assert invalid.status_code == 200
    assert invalid.text.index('Roomless Lightning Talk') < invalid.text.index(
        'ÉCOLE Session'
    )

    unicode_search = client.get(f'/studio?event_id={event.id}&q=%C3%A9cole')
    assert unicode_search.status_code == 200
    assert 'ÉCOLE Session' in unicode_search.text
    assert 'Zeta Opening' not in unicode_search.text

    nul_search = client.get(f'/studio?event_id={event.id}&q=%00')
    assert nul_search.status_code == 200
    assert 'Zeta Opening' in nul_search.text


def test_event_page_shows_event_title_header(
    client: TestClient, db_session: Session
) -> None:
    org, _, event, _, _ = _seed_room_talks(db_session)
    authenticate_client(client, org)

    resp = client.get(f'/studio?event_id={event.id}')
    assert resp.status_code == 200
    assert 'id="talks-scope-title">Room Test Event</h1>' in resp.text
    assert 'Main Stage Opening' in resp.text
    assert 'Other Event Main Stage Talk' not in resp.text

    # The unfiltered dashboard keeps the generic heading.
    resp = client.get('/studio')
    assert 'talks-scope-title' not in resp.text
    assert 'Conference Talks' in resp.text

    # With a second event owned by the same organizer, the event page stats
    # count only the selected event's talks.
    second = models.Event(name='Second Room Test Event', created_by_user_id=org.id)
    db_session.add(second)
    db_session.commit()
    db_session.add(
        models.Talk(
            event_id=second.id,
            title='Second Event Talk',
            room='Main Stage',
            start=datetime.now(tz=UTC),
            end=datetime.now(tz=UTC) + timedelta(minutes=30),
            status=TalkStatus.WAITING_FILES,
        )
    )
    db_session.commit()
    resp = client.get(f'/studio?event_id={event.id}')
    assert 'Second Event Talk' not in resp.text
    assert '<span class="stat-value">4</span>' in resp.text
    resp = client.get('/studio')
    assert '<span class="stat-value">5</span>' in resp.text


def test_room_page_requires_authentication(
    client: TestClient, db_session: Session
) -> None:
    _, _, event, _, _ = _seed_room_talks(db_session)

    resp = client.get(
        f'/studio/rooms/Main Stage?event_id={event.id}', follow_redirects=False
    )
    assert resp.status_code == 302
    # The target is percent-encoded exactly once (space -> %20, not %2520).
    assert resp.headers['location'] == (
        f'/login?next=/studio/rooms/Main%20Stage%3Fevent_id%3D{event.id}'
    )

    # Without an event filter it still redirects rather than listing talks
    # from every event that has a room with this name.
    resp = client.get('/studio/rooms/Main Stage', follow_redirects=False)
    assert resp.status_code == 302
    assert resp.headers['location'] == '/login?next=/studio/rooms/Main%20Stage'
    followed = client.get('/studio/rooms/Main Stage')
    assert 'Main Stage Opening' not in followed.text
    assert 'Other Event Main Stage Talk' not in followed.text


def test_room_page_accepts_event_slug(client: TestClient, db_session: Session) -> None:
    org, _, event, _, _ = _seed_room_talks(db_session)
    event.source = 'eventyay'
    event.external_id = 'room-test-slug-262'
    db_session.commit()
    authenticate_client(client, org)

    resp = client.get('/studio/rooms/Main Stage?event_id=room-test-slug-262')
    assert resp.status_code == 200
    assert 'id="talks-scope-title">Main Stage</h1>' in resp.text
    assert 'Main Stage Opening' in resp.text
    assert 'Workshop Hands-On' not in resp.text

    # An unknown slug resolves to no event rather than a 422.
    resp = client.get('/studio/rooms/Main Stage?event_id=no-such-slug')
    assert resp.status_code == 200
    assert 'Main Stage Opening' not in resp.text
    assert '0 results' in resp.text


def test_event_slug_resolves_within_callers_own_events(
    client: TestClient, db_session: Session
) -> None:
    """external_id is unique per source, so the caller's own event wins."""
    org, other_org, event, _, _ = _seed_room_talks(db_session)
    shared_slug = 'shared-slug-262'

    # Another organizer's event, imported from a different source, reuses the
    # slug and was created first, so a global lookup would find it first.
    foreign = models.Event(
        name='Foreign Slug Test Event',
        source='other-source',
        external_id=shared_slug,
        created_by_user_id=other_org.id,
    )
    db_session.add(foreign)
    db_session.commit()
    db_session.add(
        models.Talk(
            event_id=foreign.id,
            title='Foreign Slug Talk',
            room='Main Stage',
            start=datetime.now(tz=UTC),
            end=datetime.now(tz=UTC) + timedelta(minutes=30),
            status=TalkStatus.WAITING_FILES,
        )
    )
    event.source = 'eventyay'
    event.external_id = shared_slug
    db_session.commit()

    authenticate_client(client, org)
    for url in (
        f'/studio?event_id={shared_slug}',
        f'/studio/rooms/Main Stage?event_id={shared_slug}',
    ):
        resp = client.get(url)
        assert resp.status_code == 200
        assert 'Main Stage Opening' in resp.text
        assert 'Foreign Slug Talk' not in resp.text

    # The other organizer resolves the same slug to their own event.
    authenticate_client(client, other_org)
    resp = client.get(f'/studio?event_id={shared_slug}')
    assert resp.status_code == 200
    assert 'Foreign Slug Talk' in resp.text
    assert 'Main Stage Opening' not in resp.text


def test_event_slug_owned_by_another_organizer_resolves_to_nothing(
    client: TestClient, db_session: Session
) -> None:
    org, _, _, other_event, _ = _seed_room_talks(db_session)
    other_event.source = 'eventyay'
    other_event.external_id = 'foreign-only-slug-262'
    db_session.commit()

    authenticate_client(client, org)
    resp = client.get('/studio?event_id=foreign-only-slug-262')
    assert resp.status_code == 200
    assert 'Other Event Main Stage Talk' not in resp.text
    assert 'Other Room Test Event' not in resp.text
    assert '0 results' in resp.text
    assert 'talks-scope-title' not in resp.text


def test_api_client_resolves_slugs_for_its_events(
    client: TestClient, db_session: Session
) -> None:

    _, _, event, other_event, _ = _seed_room_talks(db_session)
    event.source = 'eventyay'
    event.external_id = 'client-slug-262'
    other_event.source = 'eventyay'
    other_event.external_id = 'client-foreign-slug-262'
    db_session.add(
        models.Client(
            name='Room Test Client',
            hashed_key=hash_api_key('room-test-client-key-262'),
            event_ids=[event.id],
        )
    )
    db_session.commit()
    headers = {'X-API-Key': 'room-test-client-key-262'}

    for url in (
        '/studio?event_id=client-slug-262',
        '/studio/rooms/Main Stage?event_id=client-slug-262',
    ):
        resp = client.get(url, headers=headers)
        assert resp.status_code == 200
        assert 'id="talks-scope-title">' in resp.text
        assert 'Main Stage Opening' in resp.text
        assert 'Other Event Main Stage Talk' not in resp.text

    # A slug for an event outside the key's event_ids resolves to nothing.
    resp = client.get('/studio?event_id=client-foreign-slug-262', headers=headers)
    assert resp.status_code == 200
    assert 'Other Event Main Stage Talk' not in resp.text
    assert '0 results' in resp.text


def test_talk_list_is_scoped_for_every_caller_type(
    client: TestClient, db_session: Session
) -> None:
    """The talk list, not just the stats, only ever contains visible events."""

    org, other_org, event, other_event, _ = _seed_room_talks(db_session)
    admin = create_user(db_session, 'room_scope_admin@example.com', 'admin')
    plain = create_user(db_session, 'room_scope_user@example.com', 'user')
    db_session.add(
        models.Client(
            name='Scope Test Client',
            hashed_key=hash_api_key('scope-test-client-key-262'),
            event_ids=[other_event.id],
        )
    )
    db_session.commit()
    own, foreign = 'Main Stage Opening', 'Other Event Main Stage Talk'

    def listing(url: str, headers: dict[str, str] | None = None) -> str:
        resp = client.get(url, headers=headers)
        assert resp.status_code == 200
        return resp.text

    authenticate_client(client, org)
    for url in ('/studio', f'/studio?event_id={event.id}', '/studio/rooms/Main Stage'):
        page = listing(url)
        assert own in page and foreign not in page
    # Filtering on someone else's event lists nothing rather than their talks.
    page = listing(f'/studio?event_id={other_event.id}')
    assert own not in page and foreign not in page

    authenticate_client(client, other_org)
    page = listing('/studio')
    assert foreign in page and own not in page

    # Admins are scoped to their own events on the studio dashboard.
    authenticate_client(client, admin)
    page = listing('/studio')
    assert own not in page and foreign not in page

    authenticate_client(client, plain)
    page = listing('/studio/rooms/Main Stage')
    assert own not in page and foreign not in page

    client.cookies.clear()
    headers = {'X-API-Key': 'scope-test-client-key-262'}
    page = listing('/studio', headers=headers)
    assert foreign in page and own not in page
    page = listing(f'/studio?event_id={event.id}', headers=headers)
    assert own not in page and foreign not in page


def test_room_page_rejects_invalid_api_key(
    client: TestClient, db_session: Session
) -> None:
    _seed_room_talks(db_session)
    resp = client.get(
        '/studio/rooms/Main Stage', headers={'X-API-Key': 'not-a-real-key'}
    )
    assert resp.status_code == 401


def _login_via_redirect(client: TestClient, email: str, start_url: str) -> Response:
    """Hit start_url logged out, then log in with the `next` it hands back."""

    login_redirect = client.get(start_url, follow_redirects=False)
    assert login_redirect.status_code == 302
    location = urllib.parse.urlsplit(login_redirect.headers['location'])
    assert location.path == '/login'
    next_target = urllib.parse.parse_qs(location.query)['next'][0]

    login_page = client.get(login_redirect.headers['location'])
    assert login_page.status_code == 200

    return client.post(
        '/login',
        data={'email': email, 'password': 'testpass123', 'next': next_target},
        follow_redirects=True,
    )


def test_login_next_returns_to_room_page(
    client: TestClient, db_session: Session
) -> None:
    org, _, event, _, _ = _seed_room_talks(db_session)

    resp = _login_via_redirect(
        client, org.email, f'/studio/rooms/Main Stage?event_id={event.id}'
    )
    assert resp.status_code == 200
    assert resp.url.path == '/studio/rooms/Main Stage'
    assert resp.url.params['event_id'] == str(event.id)
    assert 'id="talks-scope-title">Main Stage</h1>' in resp.text
    assert 'Main Stage Opening' in resp.text
    assert 'Workshop Hands-On' not in resp.text


def test_login_next_keeps_dashboard_filters(
    client: TestClient, db_session: Session
) -> None:
    org, _, event, _, talks = _seed_room_talks(db_session)
    talks['main_2'].status = TalkStatus.DONE
    db_session.commit()

    resp = _login_via_redirect(
        client, org.email, f'/studio?event_id={event.id}&status_filter=done'
    )
    assert resp.status_code == 200
    assert resp.url.path == '/studio'
    assert resp.url.params['event_id'] == str(event.id)
    assert resp.url.params['status_filter'] == 'done'
    assert 'Main Stage Closing' in resp.text
    assert 'Main Stage Opening' not in resp.text


def _seed_delimiter_rooms(db_session: Session, event: models.Event) -> None:
    for title, room in (
        ('Ask Anything Session', 'Ask Me? Anything'),
        ('Hash Room Session', 'Room #5'),
    ):
        db_session.add(
            models.Talk(
                event_id=event.id,
                title=title,
                room=room,
                start=datetime.now(tz=UTC),
                end=datetime.now(tz=UTC) + timedelta(minutes=30),
                status=TalkStatus.WAITING_FILES,
            )
        )
    db_session.commit()


@pytest.mark.parametrize(
    ('room', 'encoded', 'title'),
    [
        ('Ask Me? Anything', 'Ask%20Me%3F%20Anything', 'Ask Anything Session'),
        ('Room #5', 'Room%20%235', 'Hash Room Session'),
    ],
)
def test_room_page_keeps_question_mark_and_hash_in_room_names(
    client: TestClient, db_session: Session, room: str, encoded: str, title: str
) -> None:
    org, _, event, _, _ = _seed_room_talks(db_session)
    _seed_delimiter_rooms(db_session, event)
    authenticate_client(client, org)

    # The dashboard link escapes the delimiter and lands on the right room.
    dashboard = client.get(f'/studio?event_id={event.id}&q={title.split()[0]}')
    room_href = _extract_href(dashboard.text, 'talk-room-link')
    assert room_href == f'/studio/rooms/{encoded}?event_id={event.id}'

    page = client.get(room_href)
    assert page.status_code == 200
    assert f'id="talks-scope-title">{room}</h1>' in page.text
    assert title in page.text
    assert 'Main Stage Opening' not in page.text

    # Filtering submits back to the same room, not to a truncated path.
    assert f'action="/studio/rooms/{encoded}"' in page.text
    filtered = client.get(f'/studio/rooms/{encoded}?event_id={event.id}&q=session')
    assert title in filtered.text


@pytest.mark.parametrize(
    ('encoded', 'title'),
    [
        ('Ask%20Me%3F%20Anything', 'Ask Anything Session'),
        ('Room%20%235', 'Hash Room Session'),
    ],
)
def test_login_next_keeps_question_mark_and_hash_in_room_names(
    client: TestClient, db_session: Session, encoded: str, title: str
) -> None:
    org, _, event, _, _ = _seed_room_talks(db_session)
    _seed_delimiter_rooms(db_session, event)

    start_url = f'/studio/rooms/{encoded}?event_id={event.id}'
    redirect = client.get(start_url, follow_redirects=False)
    # The delimiter is escaped once inside the path and once more as part of
    # the `next` value; the space is only encoded once.
    assert redirect.headers['location'] == (
        '/login?next=/studio/rooms/'
        + encoded.replace('%20', ' ').replace('%', '%25').replace(' ', '%20')
        + f'%3Fevent_id%3D{event.id}'
    )

    resp = _login_via_redirect(client, org.email, start_url)
    assert resp.status_code == 200
    assert resp.url.params['event_id'] == str(event.id)
    assert title in resp.text
    assert 'Main Stage Opening' not in resp.text


def test_room_page_redirects_talk_scoped_sso_to_its_talk(
    client: TestClient, db_session: Session
) -> None:

    _, _, event, _, talks = _seed_room_talks(db_session)
    token = create_sso_token(
        scope_type='talk', scope_id=talks['main_1'].id, role=AuthRole.SPEAKER
    )
    client.cookies.set('veditor_session', token)

    for url in (
        '/studio/rooms/Main Stage',
        f'/studio/rooms/Main Stage?event_id={event.id}',
    ):
        resp = client.get(url, follow_redirects=False)
        assert resp.status_code == 303
        assert resp.headers['location'] == f'/studio/talks/{talks["main_1"].id}'


def test_event_page_room_list_is_scoped_to_event(
    client: TestClient, db_session: Session
) -> None:
    org, _, event, _, _ = _seed_room_talks(db_session)
    second = models.Event(name='Rooms Second Test Event', created_by_user_id=org.id)
    db_session.add(second)
    db_session.commit()
    db_session.add(
        models.Talk(
            event_id=second.id,
            title='Second Event Annex Talk',
            room='Annex Hall',
            start=datetime.now(tz=UTC),
            end=datetime.now(tz=UTC) + timedelta(minutes=30),
            status=TalkStatus.WAITING_FILES,
        )
    )
    db_session.commit()
    authenticate_client(client, org)

    # The Attach Room Video list only offers rooms from the selected event.
    resp = client.get(f'/studio?event_id={event.id}')
    assert '<option value="Main Stage">' in resp.text
    assert '<option value="Room B/2">' in resp.text
    assert '<option value="Annex Hall">' not in resp.text

    resp = client.get('/studio')
    assert '<option value="Annex Hall">' in resp.text


def test_dashboard_room_and_event_links_navigate(
    client: TestClient, db_session: Session
) -> None:
    org, _, event, _, _ = _seed_room_talks(db_session)
    authenticate_client(client, org)

    dashboard = client.get('/studio?q=Workshop')
    assert dashboard.status_code == 200

    room_href = _extract_href(dashboard.text, 'talk-room-link')
    assert room_href == f'/studio/rooms/Room%20B/2?event_id={event.id}'
    room_page = client.get(room_href)
    assert room_page.status_code == 200
    assert 'id="talks-scope-title">Room B/2</h1>' in room_page.text
    assert 'Workshop Hands-On' in room_page.text
    assert 'Main Stage Opening' not in room_page.text
    # The room page breadcrumb links back to its event.
    assert _extract_href(room_page.text, 'breadcrumb-link') == (
        f'/studio?event_id={event.id}'
    )

    event_href = _extract_href(dashboard.text, 'talk-event-link')
    assert event_href == f'/studio?event_id={event.id}'
    event_page = client.get(event_href)
    assert 'id="talks-scope-title">Room Test Event</h1>' in event_page.text
    assert 'Main Stage Opening' in event_page.text
    assert 'Other Event Main Stage Talk' not in event_page.text


def test_studio_breadcrumb_links_to_event_and_room(
    client: TestClient, db_session: Session
) -> None:
    org, _, event, _, talks = _seed_room_talks(db_session)
    authenticate_client(client, org)

    studio = client.get(f'/studio/talks/{talks["main_1"].id}')
    assert studio.status_code == 200

    event_href = _extract_href(studio.text, 'breadcrumb-event')
    assert event_href == f'/studio?event_id={event.id}'
    event_page = client.get(event_href)
    assert 'id="talks-scope-title">Room Test Event</h1>' in event_page.text

    room_href = _extract_href(studio.text, 'breadcrumb-room')
    room_page = client.get(room_href)
    assert room_page.status_code == 200
    assert 'id="talks-scope-title">Main Stage</h1>' in room_page.text
    assert 'Main Stage Closing' in room_page.text
    assert 'Workshop Hands-On' not in room_page.text
    assert f'data-event-id="{event.id}"' in room_page.text
    assert '<option value="Main Stage" selected>Main Stage</option>' in room_page.text

    # A talk without a room renders a placeholder instead of a link.
    roomless = client.get(f'/studio/talks/{talks["no_room"].id}')
    assert 'id="breadcrumb-room-link"' not in roomless.text
    assert 'id="breadcrumb-event-link"' in roomless.text


def test_studio_breadcrumb_is_plain_text_for_talk_scoped_sso(
    client: TestClient, db_session: Session
) -> None:

    _, _, _, _, talks = _seed_room_talks(db_session)
    token = create_sso_token(
        scope_type='talk', scope_id=talks['main_1'].id, role=AuthRole.SPEAKER
    )
    client.cookies.set('veditor_session', token)

    studio = client.get(f'/studio/talks/{talks["main_1"].id}')
    assert studio.status_code == 200
    assert 'Room Test Event' in studio.text
    assert 'id="breadcrumb-event-link"' not in studio.text
    assert 'id="breadcrumb-room-link"' not in studio.text


def test_post_events_create_and_edit_speaker_review_window(
    client: TestClient, db_session: Session
) -> None:
    """Organizer can set and edit per-event speaker review expiration window in /studio/events."""
    org = create_user(db_session, 'window_org@test.com', 'organizer')
    authenticate_client(client, org)

    # 1. Create with custom expiration window
    response = client.post(
        '/studio/events',
        data={
            'name': 'Custom Review Window Event',
            'speaker_magic_link_expire_hours': '72',
        },
        follow_redirects=False,
    )
    assert response.status_code == 303

    event = db_session.scalar(
        select(models.Event).where(models.Event.name == 'Custom Review Window Event')
    )
    assert event is not None
    assert event.speaker_magic_link_expire_hours == 72

    # 2. Edit expiration window to 336 hours (14 days)
    resp_edit = client.post(
        f'/studio/events/{event.id}/edit',
        data={
            'name': 'Custom Review Window Event Renamed',
            'speaker_magic_link_expire_hours': '336',
        },
        follow_redirects=False,
    )
    assert resp_edit.status_code == 303
    db_session.refresh(event)
    assert event.speaker_magic_link_expire_hours == 336

    # 3. Clear expiration window to inherit platform default
    resp_clear = client.post(
        f'/studio/events/{event.id}/edit',
        data={
            'name': 'Custom Review Window Event Renamed',
            'speaker_magic_link_expire_hours': '',
        },
        follow_redirects=False,
    )
    assert resp_clear.status_code == 303
    db_session.refresh(event)
    assert event.speaker_magic_link_expire_hours is None


def test_studio_events_create_and_edit_invalid_review_window(
    client: TestClient, db_session: Session
) -> None:
    org = create_user(db_session, 'window_invalid_org@test.com', 'organizer')
    authenticate_client(client, org)

    # 1. Invalid review window on create returns 400
    resp_create_invalid = client.post(
        '/studio/events',
        data={
            'name': 'Invalid Window Event',
            'speaker_magic_link_expire_hours': '-24',
        },
    )
    assert resp_create_invalid.status_code == 400
    assert (
        'Speaker review window must be a positive integer' in resp_create_invalid.text
    )

    # 2. Non-numeric review window on create returns 400
    resp_create_nan = client.post(
        '/studio/events',
        data={
            'name': 'Invalid Window Event 2',
            'speaker_magic_link_expire_hours': 'invalid_number',
        },
    )
    assert resp_create_nan.status_code == 400
    assert 'Speaker review window must be a positive integer' in resp_create_nan.text

    # 3. Create valid event to test edit
    resp_valid = client.post(
        '/studio/events',
        data={
            'name': 'Valid Event For Edit Test',
            'speaker_magic_link_expire_hours': '24',
        },
        follow_redirects=False,
    )
    assert resp_valid.status_code == 303
    event = db_session.scalar(
        select(models.Event).where(models.Event.name == 'Valid Event For Edit Test')
    )
    assert event is not None

    # 4. Invalid review window on edit returns 400
    resp_edit_invalid = client.post(
        f'/studio/events/{event.id}/edit',
        data={
            'name': 'Valid Event For Edit Test',
            'speaker_magic_link_expire_hours': '0',
        },
    )
    assert resp_edit_invalid.status_code == 400
    assert (
        'Speaker review window must be a positive integer'
        in resp_edit_invalid.json()['detail']
    )

    # 5. Non-numeric review window on edit returns 400
    resp_edit_nan = client.post(
        f'/studio/events/{event.id}/edit',
        data={
            'name': 'Valid Event For Edit Test',
            'speaker_magic_link_expire_hours': 'abc',
        },
    )
    assert resp_edit_nan.status_code == 400
    assert (
        'Speaker review window must be a positive integer'
        in resp_edit_nan.json()['detail']
    )


def test_create_and_edit_event_with_dates(
    client: TestClient, db_session: Session
) -> None:
    user = create_user(db_session, 'dates_organizer@test.com', 'organizer')
    authenticate_client(client, user)

    # 1. Reject create when end_date < start_date
    resp_invalid = client.post(
        '/studio/events',
        data={
            'name': 'Invalid Date Event',
            'start_date': '2026-10-27',
            'end_date': '2026-10-25',
        },
    )
    assert resp_invalid.status_code == 400
    assert 'End date must be greater than or equal to start date' in resp_invalid.text

    # 2. Successful create with start and end dates
    resp_create = client.post(
        '/studio/events',
        data={
            'name': 'FOSSASIA Summit 2026',
            'start_date': '2026-10-25',
            'end_date': '2026-10-27',
        },
        follow_redirects=False,
    )
    assert resp_create.status_code == 303
    event = (
        db_session.query(models.Event)
        .filter(models.Event.name == 'FOSSASIA Summit 2026')
        .first()
    )
    assert event is not None
    assert event.start_date == date(2026, 10, 25)
    assert event.end_date == date(2026, 10, 27)
    assert event.duration_days == 3

    # 3. GET /studio/events displays date range and duration
    resp_list = client.get('/studio/events')
    assert resp_list.status_code == 200
    assert 'Duration / Dates' in resp_list.text
    assert 'Oct 25' in resp_list.text
    assert 'Oct 27, 2026' in resp_list.text
    assert '(3 days)' in resp_list.text
    assert 'id="event-duration"' not in resp_list.text
    assert 'id="edit-event-duration"' not in resp_list.text

    # 4. Successful edit of dates
    resp_edit = client.post(
        f'/studio/events/{event.id}/edit',
        data={
            'name': 'FOSSASIA Summit 2026 (Extended)',
            'start_date': '2026-10-24',
            'end_date': '2026-10-28',
        },
        follow_redirects=False,
    )
    assert resp_edit.status_code == 303
    db_session.refresh(event)
    assert event.name == 'FOSSASIA Summit 2026 (Extended)'
    assert event.start_date == date(2026, 10, 24)
    assert event.end_date == date(2026, 10, 28)
    assert event.duration_days == 5

    # 5. Reject edit when end_date < start_date
    resp_edit_invalid = client.post(
        f'/studio/events/{event.id}/edit',
        data={
            'name': 'FOSSASIA Summit 2026 (Extended)',
            'start_date': '2026-10-28',
            'end_date': '2026-10-24',
        },
    )
    assert resp_edit_invalid.status_code == 400
    assert (
        'End date must be greater than or equal to start date'
        in resp_edit_invalid.json()['detail']
    )

    # 6. Events with multi-year date range, end-date only, and start-date only
    ev_multiyear = models.Event(
        name='New Year Festival',
        start_date=date(2026, 12, 30),
        end_date=date(2027, 1, 3),
        created_by_user_id=user.id,
    )
    ev_endonly = models.Event(
        name='Deadline Conf',
        end_date=date(2026, 11, 15),
        created_by_user_id=user.id,
    )
    ev_startonly = models.Event(
        name='Ongoing Conf',
        start_date=date(2026, 10, 20),
        created_by_user_id=user.id,
    )
    db_session.add_all([ev_multiyear, ev_endonly, ev_startonly])
    db_session.commit()

    resp_rendered = client.get('/studio/events')
    assert resp_rendered.status_code == 200
    assert 'Dec 30, 2026 – Jan 3, 2027' in resp_rendered.text
    assert 'Until Nov 15, 2026' in resp_rendered.text
    assert 'From Oct 20, 2026' in resp_rendered.text
    assert '(Single Day)' not in resp_rendered.text


def test_studio_event_timezone_create_edit_and_rendering(
    client: TestClient, db_session: Session
) -> None:
    """Verify Studio create/edit forms support timezone selection and validation."""
    user = create_user(db_session, 'tz_organizer@example.com', 'organizer')
    authenticate_client(client, user)

    # 1. Page renders timezone dropdowns in create form and edit modal
    resp_page = client.get('/studio/events')
    assert resp_page.status_code == 200
    assert 'id="event-timezone"' in resp_page.text
    assert 'name="timezone"' in resp_page.text
    assert 'id="edit-event-timezone"' in resp_page.text
    assert '<option value="Asia/Singapore">Asia/Singapore</option>' in resp_page.text

    # 2. Creating event with valid timezone
    resp_create = client.post(
        '/studio/events',
        data={
            'name': 'Tokyo Summit 2026',
            'timezone': 'Asia/Tokyo',
        },
        follow_redirects=False,
    )
    assert resp_create.status_code == 303
    event = (
        db_session.query(models.Event)
        .filter(models.Event.name == 'Tokyo Summit 2026')
        .first()
    )
    assert event is not None
    assert event.timezone == 'Asia/Tokyo'

    # 3. Timezone is rendered in table and in data-event-timezone on edit button
    resp_list = client.get('/studio/events')
    assert resp_list.status_code == 200
    assert 'Asia/Tokyo' in resp_list.text
    assert 'data-event-timezone="Asia/Tokyo"' in resp_list.text

    # 4. Editing event to update timezone
    resp_edit = client.post(
        f'/studio/events/{event.id}/edit',
        data={
            'name': 'Tokyo Summit 2026 (Updated)',
            'timezone': 'America/New_York',
        },
        follow_redirects=False,
    )
    assert resp_edit.status_code == 303
    db_session.refresh(event)
    assert event.timezone == 'America/New_York'

    # 5. Invalid timezone on create renders error in page (HTTP 400)
    resp_invalid_create = client.post(
        '/studio/events',
        data={
            'name': 'Bad TZ Event',
            'timezone': 'Asia/Singapur',
        },
    )
    assert resp_invalid_create.status_code == 400
    assert 'Invalid timezone' in resp_invalid_create.text

    # 6. Invalid timezone on edit returns HTTP 400
    resp_invalid_edit = client.post(
        f'/studio/events/{event.id}/edit',
        data={
            'name': 'Tokyo Summit 2026 (Updated)',
            'timezone': 'Asia/Singapur',
        },
    )
    assert resp_invalid_edit.status_code == 400
    assert 'Invalid timezone' in resp_invalid_edit.json()['detail']


def test_webhook_confirmation_persists_after_save_and_clear(
    client: TestClient,
) -> None:
    """Verify Issue #387: webhook confirmation alerts persist after save/clear reload."""
    events_js = client.get('/static/js/events.js')
    assert events_js.status_code == 200

    node_bin = shutil.which('node')
    if not node_bin:
        pytest.skip('node is not installed')

    node_script = """
const assert = require('assert');
const code = process.argv[1];
const flush = () => new Promise((r) => setTimeout(r, 0));

function deferred() {
  let resolve, reject;
  const promise = new Promise((res, rej) => { resolve = res; reject = rej; });
  return { promise, resolve, reject };
}

function setupEnvironment(initialWebhook, { saveOk = true, deleteOk = true, events = null, customFetch = null, customConfirm = null } = {}) {
  const elements = {};
  const docListeners = {};

  function makeElement(id) {
    const classes = new Set();
    const listeners = {};
    const attrs = {};
    const el = {
      value: '',
      placeholder: '',
      type: 'text',
      disabled: false,
      textContent: '',
      innerHTML: '',
      classList: {
        add: (...t) => t.forEach(c => classes.add(c)),
        remove: (...t) => t.forEach(c => classes.delete(c)),
        contains: (c) => classes.has(c),
      },
      get className() { return Array.from(classes).join(' '); },
      set className(v) {
        classes.clear();
        String(v || '').split(/\\s+/).filter(Boolean).forEach(c => classes.add(c));
      },
      addEventListener: (evt, h) => { (listeners[evt] = listeners[evt] || []).push(h); },
      dispatchEvent: async (evt) => {
        for (const h of listeners[evt] || []) await h.call(el, evt);
      },
      getAttribute: (n) => attrs[n] ?? null,
      setAttribute: (n, v) => { attrs[n] = String(v); },
      removeAttribute: (n) => { delete attrs[n]; },
      appendChild: () => {},
      querySelector: () => null,
      querySelectorAll: () => [],
      reset: () => {},
    };
    if (id) elements[id] = el;
    return el;
  }

  const eventMap = events || {
    '42': { name: 'Test Conf', webhook: { ...initialWebhook } },
  };
  const openBtns = {};
  for (const [id, info] of Object.entries(eventMap)) {
    const btn = makeElement(`open-btn-${id}`);
    btn.setAttribute('data-event-id', id);
    btn.setAttribute('data-event-name', info.name || `Event ${id}`);
    openBtns[id] = btn;
  }
  const openBtn = openBtns['42'] || Object.values(openBtns)[0];
  const closeBtn = makeElement('close-btn');

  const document = {
    getElementById: (id) => elements[id] || makeElement(id),
    querySelector: () => null,
    querySelectorAll: (sel) => (
      sel === '.btn-api-keys' ? Object.values(openBtns)
        : sel === '.btn-close-api-keys-modal' ? [closeBtn] : []
    ),
    addEventListener: (evt, h) => { (docListeners[evt] = docListeners[evt] || []).push(h); },
    createElement: () => makeElement(),
  };

  const state = {
    webhook: eventMap['42'] ? eventMap['42'].webhook : { ...initialWebhook },
    webhooks: Object.fromEntries(Object.entries(eventMap).map(([id, info]) => [id, { ...info.webhook }])),
    getCalls: 0,
    getCallsByEvent: {},
    deleteCallsByEvent: {},
  };
  const defaultFetch = async (url, opts = {}) => {
    const method = (opts.method || 'GET').toUpperCase();
    const match = url.match(/^\\/events\\/([^/]+)\\/(api-keys|webhook)$/);
    if (match) {
      const [, eventId, resource] = match;
      if (resource === 'api-keys') return { ok: true, json: async () => [] };
      if (resource === 'webhook' && method === 'GET') {
        state.getCalls += 1;
        state.getCallsByEvent[eventId] = (state.getCallsByEvent[eventId] || 0) + 1;
        const wh = state.webhooks[eventId] || { url: '', has_secret: false, masked_secret: '' };
        return { ok: true, json: async () => ({ ...wh }) };
      }
      if (resource === 'webhook' && method === 'POST') {
        if (!saveOk) return { ok: false, status: 400, json: async () => ({ detail: 'Invalid webhook URL' }) };
        const body = JSON.parse(opts.body);
        const updated = { url: body.url, has_secret: Boolean(body.secret), masked_secret: body.secret ? 'abcd****' : '' };
        state.webhooks[eventId] = updated;
        if (eventId === '42') state.webhook = updated;
        return { ok: true, json: async () => ({ status: 'saved' }) };
      }
      if (resource === 'webhook' && method === 'DELETE') {
        state.deleteCallsByEvent[eventId] = (state.deleteCallsByEvent[eventId] || 0) + 1;
        if (!deleteOk) return { ok: false, status: 500, json: async () => ({ detail: 'Server error' }) };
        const cleared = { url: '', has_secret: false, masked_secret: '' };
        state.webhooks[eventId] = cleared;
        if (eventId === '42') state.webhook = cleared;
        return new Response(null, { status: 204 });
      }
    }
    return { ok: true, json: async () => ({}) };
  };

  const fetch = customFetch
    ? (url, opts) => customFetch(url, opts, defaultFetch, state)
    : defaultFetch;

  const Modal = {
    open: () => {},
    close: () => {},
    confirm: customConfirm || (async () => true),
    alert: async () => {},
  };
  const window = { document, crypto: { getRandomValues: (a) => a } };
  const navigator = { clipboard: { writeText: async () => {} } };
  new Function('window', 'document', 'Modal', 'fetch', 'navigator', code)(window, document, Modal, fetch, navigator);

  return { docListeners, get: (id) => document.getElementById(id), openBtn, openBtns, closeBtn, state };
}

async function openModal(initialWebhook = { url: '', has_secret: false, masked_secret: '' }, opts = {}) {
  const env = setupEnvironment(initialWebhook, opts);
  for (const h of env.docListeners['DOMContentLoaded'] || []) await h();
  const alertEl = env.get('webhook-test-alert');
  const msgEl = env.get('webhook-test-message');
  if (opts.staleAlert) {
    alertEl.className = 'alert alert-info';
    msgEl.textContent = opts.staleAlert;
  }
  await env.openBtn.dispatchEvent('click');
  await flush();
  return { ...env, alertEl, msgEl };
}

function assertAlert(alertEl, msgEl, visible, cls, text) {
  assert.strictEqual(alertEl.classList.contains('webhook-alert-hidden'), !visible);
  if (cls) assert.ok(alertEl.classList.contains(cls));
  assert.strictEqual(msgEl.textContent, text);
}

async function runTests() {
  // 1. Opening modal clears stale alerts
  {
    const { alertEl, msgEl } = await openModal(undefined, { staleAlert: 'Stale alert' });
    assertAlert(alertEl, msgEl, false, null, '');
  }

  // 2. Successful Save preserves success alert after reload and restores secret
  {
    const { get, state, alertEl, msgEl } = await openModal();
    get('webhook-url-input').value = 'https://example.com/hook';
    get('webhook-secret-input').value = 'my-secret-123';
    const getsBefore = state.getCalls;

    await get('btn-save-webhook').dispatchEvent('click');
    await flush();

    assert.strictEqual(state.getCalls, getsBefore + 1);
    assertAlert(alertEl, msgEl, true, 'alert-success', '✓ Webhook configuration saved successfully.');
    assert.strictEqual(get('webhook-secret-input').value, 'my-secret-123');
  }

  // 3. Successful Clear preserves info alert after reload
  {
    const { get, state, alertEl, msgEl } = await openModal(
      { url: 'https://example.com/hook', has_secret: true, masked_secret: 'abcd****' },
    );
    const getsBefore = state.getCalls;

    await get('btn-delete-webhook').dispatchEvent('click');
    await flush();

    assert.strictEqual(state.getCalls, getsBefore + 1);
    assertAlert(alertEl, msgEl, true, 'alert-info', 'Webhook settings cleared.');
  }

  // 4. Closing modal clears the alert
  {
    const { get, closeBtn, alertEl, msgEl } = await openModal();
    get('webhook-url-input').value = 'https://example.com/hook';
    await get('btn-save-webhook').dispatchEvent('click');
    await flush();
    assertAlert(alertEl, msgEl, true, 'alert-success', '✓ Webhook configuration saved successfully.');

    await closeBtn.dispatchEvent('click');
    assertAlert(alertEl, msgEl, false, null, '');
  }

  // 5. Failed Save and failed Clear show danger alerts without reloading
  {
    const { get, state, alertEl, msgEl } = await openModal(undefined, { saveOk: false, deleteOk: false });
    get('webhook-url-input').value = 'https://example.com/hook';

    const getsBeforeSave = state.getCalls;
    await get('btn-save-webhook').dispatchEvent('click');
    await flush();
    assert.strictEqual(state.getCalls, getsBeforeSave);
    assertAlert(alertEl, msgEl, true, 'alert-danger', '✕ Invalid webhook URL');

    const getsBeforeDelete = state.getCalls;
    await get('btn-delete-webhook').dispatchEvent('click');
    await flush();
    assert.strictEqual(state.getCalls, getsBeforeDelete);
    assertAlert(alertEl, msgEl, true, 'alert-danger', '✕ Failed to clear webhook settings.');
  }

  // 6. Event switching during Save does not leak alert, reload, or secret into Event B
  {
    const saveDeferred = deferred();
    const { get, openBtns, state, alertEl, msgEl } = await openModal(undefined, {
      events: {
        '42': { name: 'Event A', webhook: { url: '', has_secret: false, masked_secret: '' } },
        '99': { name: 'Event B', webhook: { url: 'https://b.example/hook', has_secret: false, masked_secret: '' } },
      },
      customFetch: async (url, opts = {}, defaultFetch) => {
        if (url === '/events/42/webhook' && (opts.method || 'GET').toUpperCase() === 'POST') {
          await saveDeferred.promise;
        }
        return defaultFetch(url, opts);
      },
    });

    get('webhook-url-input').value = 'https://a.example/hook';
    get('webhook-secret-input').value = 'secret-a';
    const savePromise = get('btn-save-webhook').dispatchEvent('click');
    await flush();

    // Switch to Event B while Event A's Save is pending
    await openBtns['99'].dispatchEvent('click');
    await flush();
    assert.strictEqual(get('webhook-url-input').value, 'https://b.example/hook');
    assert.strictEqual(get('webhook-secret-input').value, '');
    const eventAGetsBefore = state.getCallsByEvent['42'] || 0;
    const eventBGetsBefore = state.getCallsByEvent['99'] || 0;

    // Resolve Event A's Save
    saveDeferred.resolve();
    await savePromise;
    await flush();

    assertAlert(alertEl, msgEl, false, null, '');
    assert.strictEqual(get('webhook-url-input').value, 'https://b.example/hook');
    assert.strictEqual(get('webhook-secret-input').value, '');
    assert.strictEqual(state.getCallsByEvent['42'] || 0, eventAGetsBefore);
    assert.strictEqual(state.getCallsByEvent['99'] || 0, eventBGetsBefore);
  }

  // 7a. Event switching during Clear DELETE request does not leak alert or config into Event B
  {
    const deleteDeferred = deferred();
    const { get, openBtns, state, alertEl, msgEl } = await openModal(undefined, {
      events: {
        '42': { name: 'Event A', webhook: { url: 'https://a.example/hook', has_secret: true, masked_secret: 'aaaa****' } },
        '99': { name: 'Event B', webhook: { url: 'https://b.example/hook', has_secret: false, masked_secret: '' } },
      },
      customFetch: async (url, opts = {}, defaultFetch) => {
        if (url === '/events/42/webhook' && (opts.method || 'GET').toUpperCase() === 'DELETE') {
          await deleteDeferred.promise;
        }
        return defaultFetch(url, opts);
      },
    });

    const clearPromise = get('btn-delete-webhook').dispatchEvent('click');
    await flush();

    // Switch to Event B while Event A's Clear is pending
    await openBtns['99'].dispatchEvent('click');
    await flush();
    const eventAGetsBefore = state.getCallsByEvent['42'] || 0;
    const eventBGetsBefore = state.getCallsByEvent['99'] || 0;

    deleteDeferred.resolve();
    await clearPromise;
    await flush();

    assertAlert(alertEl, msgEl, false, null, '');
    assert.strictEqual(get('webhook-url-input').value, 'https://b.example/hook');
    assert.strictEqual(get('webhook-status-badge').textContent, 'Active');
    assert.strictEqual(state.getCallsByEvent['42'] || 0, eventAGetsBefore);
    assert.strictEqual(state.getCallsByEvent['99'] || 0, eventBGetsBefore);
  }

  // 7b. Event switching during Modal.confirm() aborts Clear before DELETE is sent
  {
    const confirmDeferred = deferred();
    const { get, openBtns, state, alertEl, msgEl } = await openModal(undefined, {
      events: {
        '42': { name: 'Event A', webhook: { url: 'https://a.example/hook', has_secret: false, masked_secret: '' } },
        '99': { name: 'Event B', webhook: { url: 'https://b.example/hook', has_secret: false, masked_secret: '' } },
      },
      customConfirm: () => confirmDeferred.promise,
    });

    const clearPromise = get('btn-delete-webhook').dispatchEvent('click');
    await flush();

    await openBtns['99'].dispatchEvent('click');
    await flush();

    confirmDeferred.resolve(true);
    await clearPromise;
    await flush();

    assert.strictEqual(state.deleteCallsByEvent['42'] || 0, 0);
    assert.strictEqual(state.deleteCallsByEvent['99'] || 0, 0);
    assertAlert(alertEl, msgEl, false, null, '');
    assert.strictEqual(get('webhook-url-input').value, 'https://b.example/hook');
  }

  // 8. Save followed by Clear on same event: requests serialize in order (POST then DELETE) and agree with backend
  {
    const saveDeferred = deferred();
    const deleteDeferred = deferred();
    const requestOrder = [];
    const { get, state, alertEl, msgEl } = await openModal(
      { url: 'https://old.example/hook', has_secret: true, masked_secret: 'old*1234' },
      {
        customFetch: async (url, opts = {}, defaultFetch) => {
          const method = (opts.method || 'GET').toUpperCase();
          if (url === '/events/42/webhook' && method === 'POST') {
            requestOrder.push('POST');
            await saveDeferred.promise;
          }
          if (url === '/events/42/webhook' && method === 'DELETE') {
            requestOrder.push('DELETE');
            await deleteDeferred.promise;
          }
          return defaultFetch(url, opts);
        },
      },
    );

    assert.strictEqual(get('btn-delete-webhook').classList.contains('webhook-alert-hidden'), false);
    assert.strictEqual(get('btn-delete-webhook').disabled, false);

    get('webhook-url-input').value = 'https://a.example/hook';
    get('webhook-secret-input').value = 'secret-a';
    const savePromise = get('btn-save-webhook').dispatchEvent('click');
    await flush();
    assert.deepStrictEqual(requestOrder, ['POST']);

    assert.strictEqual(get('btn-delete-webhook').classList.contains('webhook-alert-hidden'), false);
    assert.strictEqual(get('btn-delete-webhook').disabled, false);
    const clearPromise = get('btn-delete-webhook').dispatchEvent('click');
    await flush();
    // DELETE must remain queued behind the in-flight POST
    assert.deepStrictEqual(requestOrder, ['POST']);

    saveDeferred.resolve();
    await savePromise;
    await flush();
    // Once POST finishes, DELETE is dispatched; backend temporarily holds Save's URL until DELETE resolves
    assert.deepStrictEqual(requestOrder, ['POST', 'DELETE']);
    assert.strictEqual(state.webhooks['42'].url, 'https://a.example/hook');

    deleteDeferred.resolve();
    await clearPromise;
    await flush();
    assert.deepStrictEqual(state.webhooks['42'], { url: '', has_secret: false, masked_secret: '' });
    assertAlert(alertEl, msgEl, true, 'alert-info', 'Webhook settings cleared.');
    assert.strictEqual(get('webhook-url-input').value, '');
    assert.strictEqual(get('webhook-secret-input').value, '');
    assert.strictEqual(get('webhook-status-badge').textContent, 'Not Configured');
    assert.strictEqual(get('btn-delete-webhook').classList.contains('webhook-alert-hidden'), true);
    assert.strictEqual(get('btn-save-webhook').disabled, false);
    assert.strictEqual(get('btn-delete-webhook').disabled, false);
    assert.strictEqual(get('btn-save-webhook').textContent, 'Save Webhook');
    assert.strictEqual(get('btn-delete-webhook').textContent, 'Clear Webhook');
  }

  // 9. Clear followed by Save on same event: requests serialize in order (DELETE then POST) and agree with backend
  {
    const deleteDeferred = deferred();
    const saveDeferred = deferred();
    const requestOrder = [];
    const { get, state, alertEl, msgEl } = await openModal(
      { url: 'https://old.example/hook', has_secret: true, masked_secret: 'old*1234' },
      {
        customFetch: async (url, opts = {}, defaultFetch) => {
          const method = (opts.method || 'GET').toUpperCase();
          if (url === '/events/42/webhook' && method === 'DELETE') {
            requestOrder.push('DELETE');
            await deleteDeferred.promise;
          }
          if (url === '/events/42/webhook' && method === 'POST') {
            requestOrder.push('POST');
            await saveDeferred.promise;
          }
          return defaultFetch(url, opts);
        },
      },
    );

    const clearPromise = get('btn-delete-webhook').dispatchEvent('click');
    await flush();
    assert.deepStrictEqual(requestOrder, ['DELETE']);

    get('webhook-url-input').value = 'https://new.example/hook';
    get('webhook-secret-input').value = 'new-secret';
    const savePromise = get('btn-save-webhook').dispatchEvent('click');
    await flush();
    // POST must remain queued behind the in-flight DELETE
    assert.deepStrictEqual(requestOrder, ['DELETE']);

    deleteDeferred.resolve();
    await clearPromise;
    await flush();
    assert.deepStrictEqual(requestOrder, ['DELETE', 'POST']);
    assert.strictEqual(state.webhooks['42'].url, '');

    saveDeferred.resolve();
    await savePromise;
    await flush();
    assert.deepStrictEqual(state.webhooks['42'], {
      url: 'https://new.example/hook',
      has_secret: true,
      masked_secret: 'abcd****',
    });
    assertAlert(alertEl, msgEl, true, 'alert-success', '✓ Webhook configuration saved successfully.');
    assert.strictEqual(get('webhook-url-input').value, 'https://new.example/hook');
    assert.strictEqual(get('webhook-secret-input').value, 'new-secret');
    assert.strictEqual(get('webhook-status-badge').textContent, 'Active');
    assert.strictEqual(get('btn-delete-webhook').classList.contains('webhook-alert-hidden'), false);
    assert.strictEqual(get('btn-save-webhook').disabled, false);
    assert.strictEqual(get('btn-delete-webhook').disabled, false);
    assert.strictEqual(get('btn-save-webhook').textContent, 'Save Webhook');
    assert.strictEqual(get('btn-delete-webhook').textContent, 'Clear Webhook');
  }

  // 10. Stale loadWebhook GET error does not overwrite active event's status badge
  {
    const getADeferred = deferred();
    const env = setupEnvironment(undefined, {
      events: {
        '42': { name: 'Event A', webhook: { url: '', has_secret: false, masked_secret: '' } },
        '99': { name: 'Event B', webhook: { url: 'https://b.example/hook', has_secret: false, masked_secret: '' } },
      },
      customFetch: async (url, opts = {}, defaultFetch) => {
        if (url === '/events/42/webhook' && (opts.method || 'GET').toUpperCase() === 'GET') {
          await getADeferred.promise;
          throw new Error('Network failure');
        }
        return defaultFetch(url, opts);
      },
    });
    for (const h of env.docListeners['DOMContentLoaded'] || []) await h();

    await env.openBtns['42'].dispatchEvent('click');
    await flush();

    await env.openBtns['99'].dispatchEvent('click');
    await flush();
    assert.strictEqual(env.get('webhook-status-badge').textContent, 'Active');

    getADeferred.resolve();
    await flush();
    assert.strictEqual(env.get('webhook-status-badge').textContent, 'Active');
  }

  // 11. Closing and reopening same event during Modal.confirm() aborts Clear before DELETE
  {
    const confirmDeferred = deferred();
    const { get, openBtns, closeBtn, state } = await openModal(
      { url: 'https://a.example/hook', has_secret: false, masked_secret: '' },
      { customConfirm: () => confirmDeferred.promise },
    );

    const clearPromise = get('btn-delete-webhook').dispatchEvent('click');
    await flush();

    await closeBtn.dispatchEvent('click');
    await openBtns['42'].dispatchEvent('click');
    await flush();

    confirmDeferred.resolve(true);
    await clearPromise;
    await flush();

    assert.strictEqual(state.deleteCallsByEvent['42'] || 0, 0);
  }

  // 12a. Button ownership for Save: resolving stale Event A Save does not enable Event B's pending Save button
  {
    const saveADeferred = deferred();
    const saveBDeferred = deferred();
    const { get, openBtns, closeBtn } = await openModal(undefined, {
      events: {
        '42': { name: 'Event A', webhook: { url: '', has_secret: false, masked_secret: '' } },
        '99': { name: 'Event B', webhook: { url: '', has_secret: false, masked_secret: '' } },
      },
      customFetch: async (url, opts = {}, defaultFetch) => {
        const method = (opts.method || 'GET').toUpperCase();
        if (url === '/events/42/webhook' && method === 'POST') await saveADeferred.promise;
        if (url === '/events/99/webhook' && method === 'POST') await saveBDeferred.promise;
        return defaultFetch(url, opts);
      },
    });

    get('webhook-url-input').value = 'https://a.example/hook';
    const saveAPromise = get('btn-save-webhook').dispatchEvent('click');
    await flush();
    assert.strictEqual(get('btn-save-webhook').disabled, true);

    await closeBtn.dispatchEvent('click');
    await openBtns['99'].dispatchEvent('click');
    await flush();
    assert.strictEqual(get('btn-save-webhook').disabled, false);

    get('webhook-url-input').value = 'https://b.example/hook';
    const saveBPromise = get('btn-save-webhook').dispatchEvent('click');
    await flush();
    assert.strictEqual(get('btn-save-webhook').disabled, true);
    assert.strictEqual(get('btn-save-webhook').textContent, 'Saving...');

    // Stale Event A Save completes while Event B Save is still pending
    saveADeferred.resolve();
    await saveAPromise;
    await flush();
    assert.strictEqual(get('btn-save-webhook').disabled, true);
    assert.strictEqual(get('btn-save-webhook').textContent, 'Saving...');

    saveBDeferred.resolve();
    await saveBPromise;
    await flush();
    assert.strictEqual(get('btn-save-webhook').disabled, false);
    assert.strictEqual(get('btn-save-webhook').textContent, 'Save Webhook');
  }

  // 12b. Button ownership for Clear: resolving stale Event A Clear does not enable Event B's pending Clear button
  {
    const deleteADeferred = deferred();
    const deleteBDeferred = deferred();
    const { get, openBtns, closeBtn } = await openModal(undefined, {
      events: {
        '42': { name: 'Event A', webhook: { url: 'https://a.example/hook', has_secret: false, masked_secret: '' } },
        '99': { name: 'Event B', webhook: { url: 'https://b.example/hook', has_secret: false, masked_secret: '' } },
      },
      customFetch: async (url, opts = {}, defaultFetch) => {
        const method = (opts.method || 'GET').toUpperCase();
        if (url === '/events/42/webhook' && method === 'DELETE') await deleteADeferred.promise;
        if (url === '/events/99/webhook' && method === 'DELETE') await deleteBDeferred.promise;
        return defaultFetch(url, opts);
      },
    });

    const clearAPromise = get('btn-delete-webhook').dispatchEvent('click');
    await flush();
    assert.strictEqual(get('btn-delete-webhook').disabled, true);

    await closeBtn.dispatchEvent('click');
    await openBtns['99'].dispatchEvent('click');
    await flush();
    assert.strictEqual(get('btn-delete-webhook').disabled, false);

    const clearBPromise = get('btn-delete-webhook').dispatchEvent('click');
    await flush();
    assert.strictEqual(get('btn-delete-webhook').disabled, true);
    assert.strictEqual(get('btn-delete-webhook').textContent, 'Clearing...');

    // Stale Event A Clear completes while Event B Clear is still pending
    deleteADeferred.resolve();
    await clearAPromise;
    await flush();
    assert.strictEqual(get('btn-delete-webhook').disabled, true);
    assert.strictEqual(get('btn-delete-webhook').textContent, 'Clearing...');

    deleteBDeferred.resolve();
    await clearBPromise;
    await flush();
    assert.strictEqual(get('btn-delete-webhook').disabled, false);
    assert.strictEqual(get('btn-delete-webhook').textContent, 'Clear Webhook');
  }

  // 13. Per-event mutation queue survives modal close and reopen
  {
    const deleteDeferred = deferred();
    const saveDeferred = deferred();
    const requestOrder = [];
    const { get, openBtns, closeBtn, state, alertEl, msgEl } = await openModal(
      { url: 'https://old.example/hook', has_secret: false, masked_secret: '' },
      {
        customFetch: async (url, opts = {}, defaultFetch) => {
          const method = (opts.method || 'GET').toUpperCase();
          if (url === '/events/42/webhook' && method === 'DELETE') {
            requestOrder.push('DELETE');
            await deleteDeferred.promise;
          }
          if (url === '/events/42/webhook' && method === 'POST') {
            requestOrder.push('POST');
            await saveDeferred.promise;
          }
          return defaultFetch(url, opts);
        },
      },
    );

    const clearPromise = get('btn-delete-webhook').dispatchEvent('click');
    await flush();
    assert.deepStrictEqual(requestOrder, ['DELETE']);

    await closeBtn.dispatchEvent('click');
    await openBtns['42'].dispatchEvent('click');
    await flush();

    get('webhook-url-input').value = 'https://reopened.example/hook';
    const savePromise = get('btn-save-webhook').dispatchEvent('click');
    await flush();
    assert.deepStrictEqual(requestOrder, ['DELETE']);

    deleteDeferred.resolve();
    await clearPromise;
    await flush();
    assert.deepStrictEqual(requestOrder, ['DELETE', 'POST']);

    saveDeferred.resolve();
    await savePromise;
    await flush();
    assert.strictEqual(state.webhooks['42'].url, 'https://reopened.example/hook');
    assertAlert(alertEl, msgEl, true, 'alert-success', '✓ Webhook configuration saved successfully.');
    assert.strictEqual(get('webhook-url-input').value, 'https://reopened.example/hook');
    assert.strictEqual(get('webhook-status-badge').textContent, 'Active');
  }

  // 14. Failed mutation does not permanently block subsequent operations for the same event
  {
    let failFirstSave = true;
    const { get, state, alertEl, msgEl } = await openModal(undefined, {
      customFetch: async (url, opts = {}, defaultFetch) => {
        const method = (opts.method || 'GET').toUpperCase();
        if (url === '/events/42/webhook' && method === 'POST' && failFirstSave) {
          failFirstSave = false;
          throw new Error('Transient network failure');
        }
        return defaultFetch(url, opts);
      },
    });

    get('webhook-url-input').value = 'https://retry.example/hook';
    await get('btn-save-webhook').dispatchEvent('click');
    await flush();
    assertAlert(alertEl, msgEl, true, 'alert-danger', '✕ Error saving webhook: Transient network failure');
    assert.strictEqual(get('btn-save-webhook').disabled, false);

    await get('btn-save-webhook').dispatchEvent('click');
    await flush();
    assert.strictEqual(state.webhooks['42'].url, 'https://retry.example/hook');
    assertAlert(alertEl, msgEl, true, 'alert-success', '✓ Webhook configuration saved successfully.');
    assert.strictEqual(get('webhook-status-badge').textContent, 'Active');
  }

  // 15. Unrelated events are not serialized against each other
  {
    const saveADeferred = deferred();
    const completed = [];
    const { get, openBtns, state } = await openModal(undefined, {
      events: {
        '42': { name: 'Event A', webhook: { url: '', has_secret: false, masked_secret: '' } },
        '99': { name: 'Event B', webhook: { url: '', has_secret: false, masked_secret: '' } },
      },
      customFetch: async (url, opts = {}, defaultFetch) => {
        const method = (opts.method || 'GET').toUpperCase();
        if (url === '/events/42/webhook' && method === 'POST') {
          await saveADeferred.promise;
          completed.push('42');
        }
        if (url === '/events/99/webhook' && method === 'POST') {
          const resp = await defaultFetch(url, opts);
          completed.push('99');
          return resp;
        }
        return defaultFetch(url, opts);
      },
    });

    get('webhook-url-input').value = 'https://a.example/hook';
    const saveAPromise = get('btn-save-webhook').dispatchEvent('click');
    await flush();

    await openBtns['99'].dispatchEvent('click');
    await flush();
    get('webhook-url-input').value = 'https://b.example/hook';
    await get('btn-save-webhook').dispatchEvent('click');
    await flush();

    assert.deepStrictEqual(completed, ['99']);
    assert.strictEqual(state.webhooks['99'].url, 'https://b.example/hook');

    saveADeferred.resolve();
    await saveAPromise;
    await flush();
    assert.deepStrictEqual(completed, ['99', '42']);
    assert.strictEqual(state.webhooks['42'].url, 'https://a.example/hook');
  }

  // 16. Finding 1: Reconcile UI after Clear succeeds (skipped reload) followed by queued Save failure
  {
    const deleteDeferred = deferred();
    const saveDeferred = deferred();
    const { get, state, alertEl, msgEl } = await openModal(
      { url: 'https://old.example/hook', has_secret: false, masked_secret: '' },
      {
        customFetch: async (url, opts = {}, defaultFetch) => {
          const method = (opts.method || 'GET').toUpperCase();
          if (url === '/events/42/webhook' && method === 'DELETE') {
            await deleteDeferred.promise;
          }
          if (url === '/events/42/webhook' && method === 'POST') {
            await saveDeferred.promise;
            return { ok: false, status: 400, json: async () => ({ detail: 'Invalid webhook URL' }) };
          }
          return defaultFetch(url, opts);
        },
      },
    );

    const getCallsBefore = state.getCalls;
    const clearPromise = get('btn-delete-webhook').dispatchEvent('click');
    await flush();

    // Queue a Save before DELETE resolves so Clear's response becomes stale and skips its reload
    get('webhook-url-input').value = 'https://bad.example/hook';
    get('webhook-secret-input').value = 'draft-secret';
    const savePromise = get('btn-save-webhook').dispatchEvent('click');
    await flush();

    deleteDeferred.resolve();
    await clearPromise;
    await flush();
    assert.strictEqual(state.webhooks['42'].url, '');
    assert.strictEqual(state.getCalls, getCallsBefore);

    saveDeferred.resolve();
    await savePromise;
    await flush();

    assert.strictEqual(state.getCalls, getCallsBefore + 1);
    assert.strictEqual(get('webhook-status-badge').textContent, 'Not Configured');
    assert.strictEqual(get('btn-delete-webhook').classList.contains('webhook-alert-hidden'), true);
    assertAlert(alertEl, msgEl, true, 'alert-danger', '✕ Invalid webhook URL');
    assert.strictEqual(get('webhook-url-input').value, 'https://bad.example/hook');
    assert.strictEqual(get('webhook-secret-input').value, 'draft-secret');
  }

  // 17. Finding 1: Failed Save with no earlier committed write does not unnecessarily refresh
  {
    const { get, state, alertEl, msgEl } = await openModal(
      { url: 'https://existing.example/hook', has_secret: false, masked_secret: '' },
      { saveOk: false },
    );

    const getCallsBefore = state.getCalls;
    get('webhook-url-input').value = 'https://invalid.example/hook';
    await get('btn-save-webhook').dispatchEvent('click');
    await flush();

    assert.strictEqual(state.getCalls, getCallsBefore);
    assertAlert(alertEl, msgEl, true, 'alert-danger', '✕ Invalid webhook URL');
    assert.strictEqual(get('webhook-status-badge').textContent, 'Active');
  }

  // 18. Finding 2a: Reopen same event while Clear is pending refreshes reopened modal without replaying old alert
  {
    const deleteDeferred = deferred();
    const { get, openBtns, closeBtn, state, alertEl, msgEl } = await openModal(
      { url: 'https://old.example/hook', has_secret: false, masked_secret: '' },
      {
        customFetch: async (url, opts = {}, defaultFetch) => {
          const method = (opts.method || 'GET').toUpperCase();
          if (url === '/events/42/webhook' && method === 'DELETE') {
            await deleteDeferred.promise;
          }
          return defaultFetch(url, opts);
        },
      },
    );

    const clearPromise = get('btn-delete-webhook').dispatchEvent('click');
    await flush();

    await closeBtn.dispatchEvent('click');
    await openBtns['42'].dispatchEvent('click');
    await flush();
    // Opening GET read old configuration before DELETE committed
    assert.strictEqual(get('webhook-url-input').value, 'https://old.example/hook');
    assert.strictEqual(get('webhook-status-badge').textContent, 'Active');

    deleteDeferred.resolve();
    await clearPromise;
    await flush();

    assert.strictEqual(state.webhooks['42'].url, '');
    assert.strictEqual(get('webhook-url-input').value, '');
    assert.strictEqual(get('webhook-status-badge').textContent, 'Not Configured');
    assertAlert(alertEl, msgEl, false, null, '');
  }

  // 19. Finding 2b: Reopen same event while Save is pending refreshes reopened modal without replaying old alert
  {
    const saveDeferred = deferred();
    const { get, openBtns, closeBtn, state, alertEl, msgEl } = await openModal(
      { url: '', has_secret: false, masked_secret: '' },
      {
        customFetch: async (url, opts = {}, defaultFetch) => {
          const method = (opts.method || 'GET').toUpperCase();
          if (url === '/events/42/webhook' && method === 'POST') {
            await saveDeferred.promise;
          }
          return defaultFetch(url, opts);
        },
      },
    );

    get('webhook-url-input').value = 'https://pending.example/hook';
    const savePromise = get('btn-save-webhook').dispatchEvent('click');
    await flush();

    await closeBtn.dispatchEvent('click');
    await openBtns['42'].dispatchEvent('click');
    await flush();
    assert.strictEqual(get('webhook-url-input').value, '');
    assert.strictEqual(get('webhook-status-badge').textContent, 'Not Configured');

    saveDeferred.resolve();
    await savePromise;
    await flush();

    assert.strictEqual(state.webhooks['42'].url, 'https://pending.example/hook');
    assert.strictEqual(get('webhook-url-input').value, 'https://pending.example/hook');
    assert.strictEqual(get('webhook-status-badge').textContent, 'Active');
    assertAlert(alertEl, msgEl, false, null, '');
  }

  // 20. Finding 2c: Switching to a different event while a mutation is pending never refreshes the other event
  {
    const deleteDeferred = deferred();
    const { get, openBtns, closeBtn, state, alertEl, msgEl } = await openModal(undefined, {
      events: {
        '42': { name: 'Event A', webhook: { url: 'https://a.example/hook', has_secret: false, masked_secret: '' } },
        '99': { name: 'Event B', webhook: { url: 'https://b.example/hook', has_secret: false, masked_secret: '' } },
      },
      customFetch: async (url, opts = {}, defaultFetch) => {
        const method = (opts.method || 'GET').toUpperCase();
        if (url === '/events/42/webhook' && method === 'DELETE') {
          await deleteDeferred.promise;
        }
        return defaultFetch(url, opts);
      },
    });

    const clearPromise = get('btn-delete-webhook').dispatchEvent('click');
    await flush();

    await closeBtn.dispatchEvent('click');
    await openBtns['99'].dispatchEvent('click');
    await flush();
    const getCallsAfterOpenB = state.getCalls;

    deleteDeferred.resolve();
    await clearPromise;
    await flush();

    assert.strictEqual(state.getCalls, getCallsAfterOpenB);
    assert.strictEqual(get('webhook-url-input').value, 'https://b.example/hook');
    assert.strictEqual(get('webhook-status-badge').textContent, 'Active');
    assertAlert(alertEl, msgEl, false, null, '');
  }

  // 21. Finding 3a: Preserve submitted Save draft after Clear reload clears inputs and queued Save fails (HTTP error + thrown error)
  for (const mode of ['http-error', 'network-error']) {
    let deleteCommitted = false;
    const clearGetDeferred = deferred();
    const saveDeferred = deferred();
    const { get, alertEl, msgEl } = await openModal(
      { url: 'https://old.example/hook', has_secret: false, masked_secret: '' },
      {
        customFetch: async (url, opts = {}, defaultFetch) => {
          const method = (opts.method || 'GET').toUpperCase();
          if (url === '/events/42/webhook' && method === 'DELETE') {
            const res = await defaultFetch(url, opts);
            deleteCommitted = true;
            return res;
          }
          if (url === '/events/42/webhook' && method === 'GET' && deleteCommitted) {
            await clearGetDeferred.promise;
            return defaultFetch(url, opts);
          }
          if (url === '/events/42/webhook' && method === 'POST') {
            await saveDeferred.promise;
            if (mode === 'http-error') {
              return { ok: false, status: 422, json: async () => ({ detail: 'Rejected URL' }) };
            }
            throw new Error('Network down');
          }
          return defaultFetch(url, opts);
        },
      },
    );

    const clearPromise = get('btn-delete-webhook').dispatchEvent('click');
    await flush();
    // DELETE committed; Clear's loadWebhook GET is now in flight. Submit Save while it reloads.
    get('webhook-url-input').value = 'https://draft.example/hook';
    get('webhook-secret-input').value = 'draft-secret-123';
    const savePromise = get('btn-save-webhook').dispatchEvent('click');
    await flush();

    // Clear's reload finishes and clears the inputs
    clearGetDeferred.resolve();
    await clearPromise;
    await flush();
    assert.strictEqual(get('webhook-url-input').value, '');
    assert.strictEqual(get('webhook-secret-input').value, '');

    // Now queued Save fails; submitted draft must be restored
    saveDeferred.resolve();
    await savePromise;
    await flush();

    const expectedMsg = mode === 'http-error' ? '✕ Rejected URL' : '✕ Error saving webhook: Network down';
    assertAlert(alertEl, msgEl, true, 'alert-danger', expectedMsg);
    assert.strictEqual(get('webhook-url-input').value, 'https://draft.example/hook');
    assert.strictEqual(get('webhook-secret-input').value, 'draft-secret-123');
    assert.strictEqual(get('webhook-status-badge').textContent, 'Not Configured');
  }

  // 22. Finding 3b: Failed Save does not overwrite values the organizer manually enters after Save was submitted
  {
    const saveDeferred = deferred();
    const { get, alertEl, msgEl } = await openModal(
      { url: '', has_secret: false, masked_secret: '' },
      {
        customFetch: async (url, opts = {}, defaultFetch) => {
          const method = (opts.method || 'GET').toUpperCase();
          if (url === '/events/42/webhook' && method === 'POST') {
            await saveDeferred.promise;
            return { ok: false, status: 400, json: async () => ({ detail: 'Invalid webhook URL' }) };
          }
          return defaultFetch(url, opts);
        },
      },
    );

    get('webhook-url-input').value = 'https://submitted.example/hook';
    get('webhook-secret-input').value = 'submitted-secret';
    const savePromise = get('btn-save-webhook').dispatchEvent('click');
    await flush();

    // Organizer manually edits both inputs before Save fails
    get('webhook-url-input').value = 'https://newer-manual.example/hook';
    await get('webhook-url-input').dispatchEvent('input');
    get('webhook-secret-input').value = 'newer-manual-secret';
    await get('webhook-secret-input').dispatchEvent('input');

    saveDeferred.resolve();
    await savePromise;
    await flush();

    assertAlert(alertEl, msgEl, true, 'alert-danger', '✕ Invalid webhook URL');
    assert.strictEqual(get('webhook-url-input').value, 'https://newer-manual.example/hook');
    assert.strictEqual(get('webhook-secret-input').value, 'newer-manual-secret');
  }

  // 23. Finding 3c: Failed Save does not restore a stale draft into another event's modal
  {
    const saveADeferred = deferred();
    const { get, openBtns, closeBtn, alertEl, msgEl } = await openModal(undefined, {
      events: {
        '42': { name: 'Event A', webhook: { url: '', has_secret: false, masked_secret: '' } },
        '99': { name: 'Event B', webhook: { url: 'https://b.example/hook', has_secret: false, masked_secret: '' } },
      },
      customFetch: async (url, opts = {}, defaultFetch) => {
        const method = (opts.method || 'GET').toUpperCase();
        if (url === '/events/42/webhook' && method === 'POST') {
          await saveADeferred.promise;
          return { ok: false, status: 400, json: async () => ({ detail: 'Invalid webhook URL' }) };
        }
        return defaultFetch(url, opts);
      },
    });

    get('webhook-url-input').value = 'https://a-draft.example/hook';
    get('webhook-secret-input').value = 'a-draft-secret';
    const saveAPromise = get('btn-save-webhook').dispatchEvent('click');
    await flush();

    await closeBtn.dispatchEvent('click');
    await openBtns['99'].dispatchEvent('click');
    await flush();

    saveADeferred.resolve();
    await saveAPromise;
    await flush();

    assert.strictEqual(get('webhook-url-input').value, 'https://b.example/hook');
    assert.strictEqual(get('webhook-secret-input').value, '');
    assertAlert(alertEl, msgEl, false, null, '');
  }

  // 24. Protect user edits made while loadWebhook GET is pending (independent URL and secret checks)
  {
    let deleteCommitted = false;
    const clearGetDeferred = deferred();
    const { get } = await openModal(
      { url: 'https://old.example/hook', has_secret: true, masked_secret: 'abcd****' },
      {
        customFetch: async (url, opts = {}, defaultFetch) => {
          const method = (opts.method || 'GET').toUpperCase();
          if (url === '/events/42/webhook' && method === 'DELETE') {
            const res = await defaultFetch(url, opts);
            deleteCommitted = true;
            return res;
          }
          if (url === '/events/42/webhook' && method === 'GET' && deleteCommitted) {
            await clearGetDeferred.promise;
            return defaultFetch(url, opts);
          }
          return defaultFetch(url, opts);
        },
      },
    );

    const clearPromise = get('btn-delete-webhook').dispatchEvent('click');
    await flush();

    // User types a new URL while Clear's reload GET is in flight; secret is untouched
    get('webhook-url-input').value = 'https://typed-during-get.example/hook';
    await get('webhook-url-input').dispatchEvent('input');

    clearGetDeferred.resolve();
    await clearPromise;
    await flush();

    assert.strictEqual(get('webhook-status-badge').textContent, 'Not Configured');
    assert.strictEqual(get('btn-delete-webhook').classList.contains('webhook-alert-hidden'), true);
    assert.strictEqual(get('webhook-url-input').value, 'https://typed-during-get.example/hook');
    assert.strictEqual(get('webhook-secret-input').value, '');
  }

  // 25. Protect newer user edits made while reconcileAfterFailedSave GET is pending
  {
    const deleteDeferred = deferred();
    const saveDeferred = deferred();
    const reconcileGetDeferred = deferred();
    let reconcileGetStarted = false;
    let deleteResolved = false;

    const { get, alertEl, msgEl } = await openModal(
      { url: 'https://old.example/hook', has_secret: false, masked_secret: '' },
      {
        customFetch: async (url, opts = {}, defaultFetch) => {
          const method = (opts.method || 'GET').toUpperCase();
          if (url === '/events/42/webhook' && method === 'DELETE') {
            await deleteDeferred.promise;
            return defaultFetch(url, opts);
          }
          if (url === '/events/42/webhook' && method === 'POST') {
            await saveDeferred.promise;
            return { ok: false, status: 400, json: async () => ({ detail: 'Invalid webhook URL' }) };
          }
          if (url === '/events/42/webhook' && method === 'GET' && deleteResolved) {
            reconcileGetStarted = true;
            await reconcileGetDeferred.promise;
            return defaultFetch(url, opts);
          }
          return defaultFetch(url, opts);
        },
      },
    );

    const clearPromise = get('btn-delete-webhook').dispatchEvent('click');
    await flush();

    // Queue Save so Clear skips its reload
    get('webhook-url-input').value = 'https://failed-draft.example/hook';
    get('webhook-secret-input').value = 'failed-draft-secret';
    const savePromise = get('btn-save-webhook').dispatchEvent('click');
    await flush();

    deleteResolved = true;
    deleteDeferred.resolve();
    await clearPromise;
    await flush();

    saveDeferred.resolve();
    await flush();
    assert.strictEqual(reconcileGetStarted, true);

    // User edits ONLY URL while reconciliation GET is pending; secret remains untouched
    get('webhook-url-input').value = 'https://newer-during-reconcile.example/hook';
    await get('webhook-url-input').dispatchEvent('input');

    reconcileGetDeferred.resolve();
    await savePromise;
    await flush();

    assert.strictEqual(get('webhook-status-badge').textContent, 'Not Configured');
    assertAlert(alertEl, msgEl, true, 'alert-danger', '✕ Invalid webhook URL');
    assert.strictEqual(get('webhook-url-input').value, 'https://newer-during-reconcile.example/hook');
    assert.strictEqual(get('webhook-secret-input').value, 'failed-draft-secret');
  }
}

runTests().then(() => {
  console.log('__WEBHOOK_TESTS_COMPLETED__');
}).catch((err) => { console.error(err); process.exit(1); });
"""
    result = subprocess.run(
        [node_bin, '-e', node_script, events_js.text],
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 0, f'Node test failed: {result.stderr}\n{result.stdout}'
    assert '__WEBHOOK_TESTS_COMPLETED__' in result.stdout, (
        f'Node test did not complete all scenarios:\n{result.stdout}\n{result.stderr}'
    )
