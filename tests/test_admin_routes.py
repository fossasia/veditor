import threading
from collections.abc import Iterator, Sequence
from datetime import UTC, datetime, timedelta
from typing import cast
from unittest.mock import patch

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import Executable, delete, func, select, update
from sqlalchemy.orm import Session, sessionmaker

from app import models
from app.auth import CurrentUser, get_current_user, hash_api_key
from app.config import settings
from app.consts import AuthRole, TalkStatus
from app.db import Base, SessionLocal, engine, get_db
from app.main import app
from app.security import (
    create_access_token,
    create_session_token,
    create_sso_token,
    hash_password,
)


TestingSessionLocal = sessionmaker(autocommit=False, autoflush=False)


@pytest.fixture(scope='module')
def setup_database() -> Iterator[None]:
    Base.metadata.create_all(bind=engine)
    yield


@pytest.fixture
def client() -> TestClient:
    return TestClient(app)


def _create_test_user(
    db: Session, email: str, role: str = 'user', is_active: bool = True
) -> models.User:
    user = models.User(
        email=email,
        hashed_password=hash_password('Password123!'),
        role=role,
        is_active=is_active,
        created_at=datetime.now(UTC),
    )
    db.add(user)
    db.commit()
    db.refresh(user)
    return user


def test_admin_routes_unauthenticated(client: TestClient, setup_database: None) -> None:
    # GET /admin/users
    res = client.get('/admin/users')
    assert res.status_code == 401

    # POST /admin/users/{id}/promote
    res = client.post('/admin/users/1/promote', json={'role': 'organizer'})
    assert res.status_code == 401

    # POST /admin/users/{id}/deactivate
    res = client.post('/admin/users/1/deactivate')
    assert res.status_code == 401

    # GET /admin/events
    res = client.get('/admin/events')
    assert res.status_code == 401

    # GET /admin/events/{id}
    res = client.get('/admin/events/1')
    assert res.status_code == 401


def test_admin_routes_forbidden_for_non_admin(
    client: TestClient, db_session: Session, setup_database: None
) -> None:
    regular_user = _create_test_user(
        db_session, 'regular@admin-test.com', role=AuthRole.USER
    )
    token = create_session_token(regular_user.id, regular_user.role)
    client.cookies.set('veditor_session', token)

    res = client.get('/admin/users')
    assert res.status_code == 403
    assert 'admin' in res.text

    res = client.get('/admin/events')
    assert res.status_code == 403

    res = client.get('/admin/events/1')
    assert res.status_code == 403

    organizer_user = _create_test_user(
        db_session, 'organizer@admin-test.com', role=AuthRole.ORGANIZER
    )
    token_org = create_session_token(organizer_user.id, organizer_user.role)
    client.cookies.set('veditor_session', token_org)

    res = client.get('/admin/users')
    assert res.status_code == 403

    res = client.get('/admin/events')
    assert res.status_code == 403

    res = client.get('/admin/events/1')
    assert res.status_code == 403


def test_admin_users_list_success_and_pagination(
    client: TestClient, db_session: Session, setup_database: None
) -> None:
    admin_user = _create_test_user(
        db_session, 'admin1@admin-test.com', role=AuthRole.ADMIN
    )
    u1 = _create_test_user(db_session, 'alpha@admin-test.com', role=AuthRole.USER)
    u2 = _create_test_user(db_session, 'beta@admin-test.com', role=AuthRole.ORGANIZER)

    token = create_session_token(admin_user.id, admin_user.role)
    client.cookies.set('veditor_session', token)

    earlier_count = db_session.scalar(
        select(func.count())
        .select_from(models.User)
        .where(models.User.id < min(admin_user.id, u1.id, u2.id))
    )
    res = client.get(f'/admin/users?skip={earlier_count}&limit=10')
    assert res.status_code == 200
    data = res.json()
    assert isinstance(data, list)
    user_ids = [u['id'] for u in data]
    assert admin_user.id in user_ids
    assert u1.id in user_ids
    assert u2.id in user_ids
    # Check ordering by id
    assert user_ids == sorted(user_ids)

    # Check serialization fields
    target_data = next(u for u in data if u['id'] == u1.id)
    assert target_data['email'] == 'alpha@admin-test.com'
    assert target_data['role'] == 'user'
    assert target_data['is_active'] is True
    assert 'created_at' in target_data

    # Test limit validation
    res_invalid_limit = client.get('/admin/users?limit=101')
    assert res_invalid_limit.status_code == 422

    res_invalid_skip = client.get('/admin/users?skip=-1')
    assert res_invalid_skip.status_code == 422


def test_admin_routes_reject_api_key(
    client: TestClient, db_session: Session, setup_database: None
) -> None:
    client_obj = models.Client(
        hashed_key=hash_api_key('test-admin-api-key'),
        event_ids=[],
    )
    db_session.add(client_obj)
    db_session.commit()

    res = client.get(
        '/admin/users',
        headers={'X-API-Key': 'test-admin-api-key'},
    )
    assert res.status_code == 403
    assert res.json()['detail'] == 'Operation requires a human administrator'

    res = client.get(
        '/admin/events',
        headers={'X-API-Key': 'test-admin-api-key'},
    )
    assert res.status_code == 403
    assert res.json()['detail'] == 'Operation requires a human administrator'

    res = client.get(
        '/admin/events/1',
        headers={'X-API-Key': 'test-admin-api-key'},
    )
    assert res.status_code == 403
    assert res.json()['detail'] == 'Operation requires a human administrator'


def test_promote_user_not_found(
    client: TestClient, db_session: Session, setup_database: None
) -> None:
    admin_user = _create_test_user(
        db_session, 'admin_p1@admin-test.com', role=AuthRole.ADMIN
    )
    token = create_session_token(admin_user.id, admin_user.role)
    client.cookies.set('veditor_session', token)

    res = client.post('/admin/users/999999/promote', json={'role': 'organizer'})
    assert res.status_code == 404
    assert res.json()['detail'] == 'User not found'


def test_promote_user_invalid_role_payload(
    client: TestClient, db_session: Session, setup_database: None
) -> None:
    admin_user = _create_test_user(
        db_session, 'admin_p2@admin-test.com', role=AuthRole.ADMIN
    )
    target_user = _create_test_user(
        db_session, 'target_p2@admin-test.com', role=AuthRole.USER
    )

    token = create_session_token(admin_user.id, admin_user.role)
    client.cookies.set('veditor_session', token)

    # Only "user" and "organizer" are permitted in schemas.UserPromoteRequest
    res = client.post(
        f'/admin/users/{target_user.id}/promote', json={'role': 'invalid'}
    )
    assert res.status_code == 422


def test_promote_rejects_admin_role(
    client: TestClient, db_session: Session, setup_database: None
) -> None:
    admin_user = _create_test_user(
        db_session, 'admin_p_rej@admin-test.com', role=AuthRole.ADMIN
    )
    target_user = _create_test_user(
        db_session, 'target_p_rej@admin-test.com', role=AuthRole.USER
    )

    token = create_session_token(admin_user.id, admin_user.role)
    client.cookies.set('veditor_session', token)

    res = client.post(f'/admin/users/{target_user.id}/promote', json={'role': 'admin'})
    assert res.status_code == 422


def test_promote_user_success(
    client: TestClient, db_session: Session, setup_database: None
) -> None:
    admin_user = _create_test_user(
        db_session, 'admin_p3@admin-test.com', role=AuthRole.ADMIN
    )
    target_user = _create_test_user(
        db_session, 'target_p3@admin-test.com', role=AuthRole.USER
    )

    token = create_session_token(admin_user.id, admin_user.role)
    client.cookies.set('veditor_session', token)

    res = client.post(
        f'/admin/users/{target_user.id}/promote', json={'role': 'organizer'}
    )
    assert res.status_code == 200
    data = res.json()
    assert data['id'] == target_user.id
    assert data['role'] == 'organizer'

    db_session.refresh(target_user)
    assert target_user.role == AuthRole.ORGANIZER

    # Promote back to user
    res2 = client.post(f'/admin/users/{target_user.id}/promote', json={'role': 'user'})
    assert res2.status_code == 200
    assert res2.json()['role'] == 'user'

    db_session.refresh(target_user)
    assert target_user.role == AuthRole.USER


def test_promote_user_to_organizer_sends_email_with_dashboard_url(
    client: TestClient, db_session: Session, setup_database: None
) -> None:
    admin_user = _create_test_user(
        db_session, 'admin_organizer_email@admin-test.com', role=AuthRole.ADMIN
    )
    target_user = _create_test_user(
        db_session, 'target_organizer_email@admin-test.com', role=AuthRole.USER
    )

    token = create_session_token(admin_user.id, admin_user.role)
    client.cookies.set('veditor_session', token)

    with patch('app.routes.admin.send_organizer_approved_email') as mock_send_email:
        mock_send_email.return_value = True

        res = client.post(
            f'/admin/users/{target_user.id}/promote', json={'role': 'organizer'}
        )
        assert res.status_code == 200
        mock_send_email.assert_called_once()
        assert mock_send_email.call_args[0][0] == target_user.email
        assert '/studio/events' in mock_send_email.call_args[1]['dashboard_url']

        # Repeated promotion to organizer must not re-send email
        mock_send_email.reset_mock()
        res_repeat = client.post(
            f'/admin/users/{target_user.id}/promote', json={'role': 'organizer'}
        )
        assert res_repeat.status_code == 200
        mock_send_email.assert_not_called()


def test_promote_inactive_user_to_organizer_sends_email(
    client: TestClient, db_session: Session, setup_database: None
) -> None:
    admin_user = _create_test_user(
        db_session, 'admin_inact@admin-test.com', role=AuthRole.ADMIN
    )
    target_user = _create_test_user(
        db_session, 'target_inact@admin-test.com', role=AuthRole.USER, is_active=False
    )

    token = create_session_token(admin_user.id, admin_user.role)
    client.cookies.set('veditor_session', token)

    with patch('app.routes.admin.send_organizer_approved_email') as mock_send_email:
        mock_send_email.return_value = True

        res = client.post(
            f'/admin/users/{target_user.id}/promote', json={'role': 'organizer'}
        )
        assert res.status_code == 200
        mock_send_email.assert_called_once()
        assert mock_send_email.call_args[0][0] == target_user.email
        assert mock_send_email.call_args[1]['is_active'] is False

    db_session.refresh(target_user)
    assert target_user.role == AuthRole.ORGANIZER
    assert target_user.is_active is False


def test_promote_user_email_failure_warns_and_succeeds(
    client: TestClient, db_session: Session, setup_database: None
) -> None:
    admin_user = _create_test_user(
        db_session, 'admin_warn@admin-test.com', role=AuthRole.ADMIN
    )
    target_user = _create_test_user(
        db_session, 'target_warn@admin-test.com', role=AuthRole.USER
    )

    token = create_session_token(admin_user.id, admin_user.role)
    client.cookies.set('veditor_session', token)

    with (
        patch('app.routes.admin.send_organizer_approved_email', return_value=False),
        patch('app.routes.admin.logger.warning') as mock_warn,
    ):
        res = client.post(
            f'/admin/users/{target_user.id}/promote', json={'role': 'organizer'}
        )
        assert res.status_code == 200
        mock_warn.assert_called_once()
        assert str(target_user.id) in str(mock_warn.call_args)

    db_session.refresh(target_user)
    assert target_user.role == AuthRole.ORGANIZER


def test_promote_user_production_without_base_url_warns_and_succeeds(
    client: TestClient, db_session: Session, setup_database: None
) -> None:
    admin_user = _create_test_user(
        db_session, 'admin_prod_warn@admin-test.com', role=AuthRole.ADMIN
    )
    target_user = _create_test_user(
        db_session, 'target_prod_warn@admin-test.com', role=AuthRole.USER
    )

    # In production without configured base_url and localhost request, promote still succeeds but warns
    with (
        patch.object(settings, 'environment', 'production'),
        patch.object(settings, 'session_secret', 'a' * 32),
        patch.object(settings, 'base_url', ''),
        patch('app.routes.admin.send_organizer_approved_email') as mock_email,
        patch('app.routes.admin.logger.warning') as mock_warn,
    ):
        token = create_session_token(admin_user.id, admin_user.role)
        client.cookies.set('veditor_session', token)
        res = client.post(
            f'/admin/users/{target_user.id}/promote',
            json={'role': 'organizer'},
        )
        assert res.status_code == 200
        mock_email.assert_not_called()
        mock_warn.assert_called_once()
        assert 'public base_url is unconfigured' in str(mock_warn.call_args)

    db_session.refresh(target_user)
    assert target_user.role == AuthRole.ORGANIZER


def test_promote_guard_cannot_demote_last_admin(
    client: TestClient, db_session: Session, setup_database: None
) -> None:
    # Ensure only 1 active admin exists during the test without deleting pre-existing admins
    existing_admin_ids: Sequence[int] = []
    try:
        existing_admin_ids = db_session.scalars(
            select(models.User.id).where(
                models.User.role == AuthRole.ADMIN, models.User.is_active.is_(True)
            )
        ).all()
        if existing_admin_ids:
            db_session.execute(
                update(models.User)
                .where(models.User.id.in_(existing_admin_ids))
                .values(is_active=False)
            )
            db_session.commit()

        admin_user = _create_test_user(
            db_session, 'sole_admin@admin-test.com', role=AuthRole.ADMIN
        )
        token = create_session_token(admin_user.id, admin_user.role)
        client.cookies.set('veditor_session', token)

        # Demoting the sole active admin
        res = client.post(
            f'/admin/users/{admin_user.id}/promote', json={'role': 'organizer'}
        )
        assert res.status_code == 400
        assert (
            res.json()['detail']
            == 'Cannot demote user; operation would leave zero active administrators'
        )
    finally:
        if existing_admin_ids:
            db_session.execute(
                update(models.User)
                .where(models.User.id.in_(existing_admin_ids))
                .values(is_active=True)
            )
            db_session.commit()


def test_promote_demote_admin_allowed_if_another_admin_exists(
    client: TestClient, db_session: Session, setup_database: None
) -> None:
    admin1 = _create_test_user(
        db_session, 'admin_a@admin-test.com', role=AuthRole.ADMIN
    )
    admin2 = _create_test_user(
        db_session, 'admin_b@admin-test.com', role=AuthRole.ADMIN
    )

    token = create_session_token(admin1.id, admin1.role)
    client.cookies.set('veditor_session', token)

    # Demoting admin2 should succeed because admin1 remains active
    res = client.post(f'/admin/users/{admin2.id}/promote', json={'role': 'organizer'})
    assert res.status_code == 200
    assert res.json()['role'] == 'organizer'

    db_session.refresh(admin2)
    assert admin2.role == AuthRole.ORGANIZER


def test_deactivate_self_prevented(
    client: TestClient, db_session: Session, setup_database: None
) -> None:
    admin_user = _create_test_user(
        db_session, 'self_deact@admin-test.com', role=AuthRole.ADMIN
    )
    token = create_session_token(admin_user.id, admin_user.role)
    client.cookies.set('veditor_session', token)

    res = client.post(f'/admin/users/{admin_user.id}/deactivate')
    assert res.status_code == 400
    assert res.json()['detail'] == 'Cannot deactivate your own account'


def test_deactivate_user_not_found(
    client: TestClient, db_session: Session, setup_database: None
) -> None:
    admin_user = _create_test_user(
        db_session, 'admin_d1@admin-test.com', role=AuthRole.ADMIN
    )
    token = create_session_token(admin_user.id, admin_user.role)
    client.cookies.set('veditor_session', token)

    res = client.post('/admin/users/999999/deactivate')
    assert res.status_code == 404
    assert res.json()['detail'] == 'User not found'


def test_deactivate_guard_cannot_deactivate_last_admin(
    client: TestClient, db_session: Session, setup_database: None
) -> None:
    # Ensure only 1 active admin exists during the test without deleting pre-existing admins

    existing_admin_ids: Sequence[int] = []
    try:
        existing_admin_ids = db_session.scalars(
            select(models.User.id).where(
                models.User.role == AuthRole.ADMIN, models.User.is_active.is_(True)
            )
        ).all()
        if existing_admin_ids:
            db_session.execute(
                update(models.User)
                .where(models.User.id.in_(existing_admin_ids))
                .values(is_active=False)
            )
            db_session.commit()

        sole_admin = _create_test_user(
            db_session, 'sole_adm_d@admin-test.com', role=AuthRole.ADMIN
        )

        app.dependency_overrides[get_current_user] = lambda: CurrentUser(
            user_id=99999, role=AuthRole.ADMIN, source='cookie'
        )
        res = client.post(f'/admin/users/{sole_admin.id}/deactivate')
        assert res.status_code == 400
        assert res.json()['detail'] == 'Cannot deactivate the last active administrator'
    finally:
        app.dependency_overrides.pop(get_current_user, None)
        if existing_admin_ids:
            db_session.execute(
                update(models.User)
                .where(models.User.id.in_(existing_admin_ids))
                .values(is_active=True)
            )
            db_session.commit()


def test_deactivate_user_success(
    client: TestClient, db_session: Session, setup_database: None
) -> None:
    admin_user = _create_test_user(
        db_session, 'admin_d2@admin-test.com', role=AuthRole.ADMIN
    )
    target_user = _create_test_user(
        db_session, 'target_d2@admin-test.com', role=AuthRole.USER
    )

    token = create_session_token(admin_user.id, admin_user.role)
    client.cookies.set('veditor_session', token)

    res = client.post(f'/admin/users/{target_user.id}/deactivate')
    assert res.status_code == 200
    assert res.json()['is_active'] is False

    db_session.refresh(target_user)
    assert target_user.is_active is False


def test_deactivate_admin_when_another_admin_exists(
    client: TestClient, db_session: Session, setup_database: None
) -> None:
    admin1 = _create_test_user(
        db_session, 'admin_x@admin-test.com', role=AuthRole.ADMIN
    )
    admin2 = _create_test_user(
        db_session, 'admin_y@admin-test.com', role=AuthRole.ADMIN
    )

    token = create_session_token(admin1.id, admin1.role)
    client.cookies.set('veditor_session', token)

    res = client.post(f'/admin/users/{admin2.id}/deactivate')
    assert res.status_code == 200
    assert res.json()['is_active'] is False

    db_session.refresh(admin2)
    assert admin2.is_active is False


def test_deactivated_user_immediate_session_and_login_rejection(
    client: TestClient, db_session: Session, setup_database: None
) -> None:
    admin_user = _create_test_user(
        db_session, 'admin_deact_mgr@admin-test.com', role=AuthRole.ADMIN
    )
    user_password = 'KnownUserPassword123!'
    user = models.User(
        email='deact_target@admin-test.com',
        hashed_password=hash_password(user_password),
        role=AuthRole.USER,
        is_active=True,
        is_verified=True,
        created_at=datetime.now(UTC),
    )
    db_session.add(user)
    db_session.commit()
    db_session.refresh(user)

    # Generate session cookie and bearer JWT for the user
    cookie_token = create_session_token(user.id, user.role)
    bearer_token = create_access_token(user.id, user.email, user.role)

    # Verify that prior to deactivation, the user can authenticate with the cookie or bearer token
    # On an admin route, regular user auth succeeds (403 Forbidden due to role check, not 401 Unauthorized)
    client.cookies.set('veditor_session', cookie_token)
    res_cookie_pre = client.get('/admin/users')
    client.cookies.clear()
    assert res_cookie_pre.status_code == 403
    assert res_cookie_pre.json()['detail'] == 'Operation requires a human administrator'

    res_bearer_pre = client.get(
        '/admin/users', headers={'Authorization': f'Bearer {bearer_token}'}
    )
    assert res_bearer_pre.status_code == 403
    assert res_bearer_pre.json()['detail'] == 'Operation requires a human administrator'

    # Also verify login with password succeeds prior to deactivation
    res_login_pre = client.post(
        '/login',
        data={'email': user.email, 'password': user_password},
        follow_redirects=False,
    )
    assert res_login_pre.status_code == 303

    res_token_pre = client.post(
        '/api/auth/token',
        json={'email': user.email, 'password': user_password},
    )
    assert res_token_pre.status_code == 200

    # Admin calls POST /admin/users/{user.id}/deactivate
    admin_token = create_session_token(admin_user.id, admin_user.role)
    client.cookies.set('veditor_session', admin_token)
    res_deact = client.post(f'/admin/users/{user.id}/deactivate')
    assert res_deact.status_code == 200
    assert res_deact.json()['is_active'] is False

    # Clear admin cookie from client
    client.cookies.clear()

    # Verify that immediately after deactivation:
    # - Request with the pre-existing session cookie returns HTTP 401 Unauthorized ("User account not found or inactive")
    client.cookies.set('veditor_session', cookie_token)
    res_cookie_post = client.get('/admin/users')
    client.cookies.clear()
    assert res_cookie_post.status_code == 401
    assert res_cookie_post.json()['detail'] == 'User account not found or inactive'

    # - Request with the pre-existing JWT bearer token returns HTTP 401 Unauthorized
    res_bearer_post = client.get(
        '/admin/users', headers={'Authorization': f'Bearer {bearer_token}'}
    )
    assert res_bearer_post.status_code == 401
    assert res_bearer_post.json()['detail'] == 'User account not found or inactive'

    # - POST /login with the user's password returns HTTP 400 Bad Request ("Invalid email or password.")
    res_login_post = client.post(
        '/login',
        data={'email': user.email, 'password': user_password},
        follow_redirects=False,
    )
    assert res_login_post.status_code == 400
    assert 'Invalid email or password.' in res_login_post.text

    # - POST /api/auth/token returns HTTP 401 Unauthorized ("Invalid credentials")
    res_token_post = client.post(
        '/api/auth/token',
        json={'email': user.email, 'password': user_password},
    )
    assert res_token_post.status_code == 401
    assert res_token_post.json()['detail'] == 'Invalid credentials'


def test_concurrent_admin_demotion_prevents_zero_admins(setup_database: None) -> None:

    other_admin_ids = []
    with SessionLocal() as s:
        s.execute(
            delete(models.User).where(models.User.email.like('%@concurrent-test.com'))
        )
        other_admins = s.scalars(
            select(models.User).where(
                models.User.role == AuthRole.ADMIN,
                ~models.User.email.like('%@concurrent-test.com'),
            )
        ).all()
        other_admin_ids = [u.id for u in other_admins]
        if other_admin_ids:
            s.execute(
                update(models.User)
                .where(models.User.id.in_(other_admin_ids))
                .values(role=AuthRole.ORGANIZER)
            )
        s.commit()
        admin1 = models.User(
            email='admin1@concurrent-test.com',
            hashed_password=hash_password('pw1'),
            role=AuthRole.ADMIN,
            is_active=True,
        )
        admin2 = models.User(
            email='admin2@concurrent-test.com',
            hashed_password=hash_password('pw2'),
            role=AuthRole.ADMIN,
            is_active=True,
        )
        s.add_all([admin1, admin2])
        s.commit()
        id1, id2 = admin1.id, admin2.id

    try:
        token1 = create_session_token(id1, AuthRole.ADMIN)
        token2 = create_session_token(id2, AuthRole.ADMIN)

        results = []

        def demote_request(token: str, target_id: int) -> None:
            t_client = TestClient(app)
            t_client.cookies.set('veditor_session', token)
            res = t_client.post(
                f'/admin/users/{target_id}/promote', json={'role': 'organizer'}
            )
            results.append((target_id, res.status_code, res.json()))

        t1 = threading.Thread(target=demote_request, args=(token1, id2))
        t2 = threading.Thread(target=demote_request, args=(token2, id1))
        t1.start()
        t2.start()
        t1.join()
        t2.join()

        # One succeeds (200), and the other fails (either 400 or 403)
        status_codes = [r[1] for r in results]
        assert 200 in status_codes
        assert any(code in (400, 403) for code in status_codes)

        with SessionLocal() as s:
            remaining_admins = s.scalars(
                select(models.User).where(
                    models.User.email.like('%@concurrent-test.com'),
                    models.User.role == AuthRole.ADMIN,
                    models.User.is_active.is_(True),
                )
            ).all()
            assert len(remaining_admins) == 1
    finally:
        with SessionLocal() as s:
            s.execute(
                delete(models.User).where(
                    models.User.email.like('%@concurrent-test.com')
                )
            )
            if other_admin_ids:
                s.execute(
                    update(models.User)
                    .where(models.User.id.in_(other_admin_ids))
                    .values(role=AuthRole.ADMIN)
                )
            s.commit()


def test_admin_events_list_empty(
    client: TestClient, db_session: Session, setup_database: None
) -> None:
    admin_user = _create_test_user(
        db_session, 'admin_e1@admin-test.com', role=AuthRole.ADMIN
    )
    token = create_session_token(admin_user.id, admin_user.role)
    client.cookies.set('veditor_session', token)

    class EmptyDbSession:
        def __getattr__(self, name: str) -> object:
            return getattr(db_session, name)

        def scalar(self, *args: Executable, **kwargs: object) -> object:
            stmt = cast('Executable', args[0] if args else kwargs.get('statement'))
            return db_session.scalar(stmt)

        def scalars(self, *args: Executable, **kwargs: object) -> object:
            stmt = cast('Executable', args[0] if args else kwargs.get('statement'))
            return db_session.scalars(stmt).all()

        def execute(self, *args: Executable, **kwargs: object) -> object:
            stmt = cast('Executable', args[0] if args else kwargs.get('statement'))
            return db_session.execute(stmt)

    app.dependency_overrides[get_db] = lambda: EmptyDbSession()
    try:
        res = client.get('/admin/events')
        assert res.status_code == 200
        assert 'Events Overview' in res.text
        assert 'Platform Events' in res.text
        assert '0 events' in res.text
        assert 'No events found' in res.text
    finally:
        app.dependency_overrides[get_db] = lambda: db_session


def test_admin_events_list_and_aggregation(
    client: TestClient, db_session: Session, setup_database: None
) -> None:
    admin_user = _create_test_user(
        db_session, 'admin_e2@admin-test.com', role=AuthRole.ADMIN
    )
    creator_user = _create_test_user(
        db_session, 'creator@admin-test.com', role=AuthRole.ORGANIZER
    )

    token = create_session_token(admin_user.id, admin_user.role)
    client.cookies.set('veditor_session', token)

    event1 = models.Event(
        name='FOSSASIA Summit 2026',
        created_by_user_id=creator_user.id,
    )
    event2 = models.Event(
        name='Empty Event 2026',
        created_by_user_id=creator_user.id,
    )
    db_session.add_all([event1, event2])
    db_session.commit()

    now = datetime.now(tz=UTC)
    talks = [
        models.Talk(
            event_id=event1.id,
            title='Keynote Talk',
            room='Main Hall',
            start=now,
            end=now + timedelta(minutes=45),
            status=TalkStatus.DONE,
        ),
        models.Talk(
            event_id=event1.id,
            title='FastAPI Deep Dive',
            room='Room A',
            start=now + timedelta(hours=1),
            end=now + timedelta(hours=1, minutes=45),
            status=TalkStatus.DONE,
        ),
        models.Talk(
            event_id=event1.id,
            title='Video Pipeline Architecture',
            room='Room B',
            start=now + timedelta(hours=2),
            end=now + timedelta(hours=2, minutes=45),
            status=TalkStatus.CUTTING,
        ),
        models.Talk(
            event_id=event1.id,
            title='PyAV Bindings Review',
            room='Room C',
            start=now + timedelta(hours=3),
            end=now + timedelta(hours=3, minutes=45),
            status=TalkStatus.PENDING_APPROVAL,
        ),
        models.Talk(
            event_id=event1.id,
            title='Hardware Acceleration Issues',
            room='Room D',
            start=now + timedelta(hours=4),
            end=now + timedelta(hours=4, minutes=45),
            status=TalkStatus.BROKEN,
        ),
    ]
    db_session.add_all(talks)
    db_session.commit()

    res = client.get('/admin/events')
    assert res.status_code == 200
    html = res.text

    # Verify event names and creator email
    assert 'FOSSASIA Summit 2026' in html
    assert 'Empty Event 2026' in html
    assert 'creator@admin-test.com' in html

    # Verify aggregated stats for event 1 (5 talks, 2 done => 40.0%)
    assert '5 talks registered' in html
    assert 'value="40.0"' in html
    assert '40.0%' in html
    assert '2 Done' in html
    assert '1 Processing' in html
    assert '1 Pending' in html
    assert '1 Broken' in html

    # Verify empty event
    assert '0 talks registered' in html
    assert 'value="0"' in html
    assert '0%' in html
    assert 'No talks' in html

    # Verify drilldown links
    assert f'/admin/events/{event1.id}' in html
    assert f'/admin/events/{event2.id}' in html


def test_admin_event_detail_not_found(
    client: TestClient, db_session: Session, setup_database: None
) -> None:
    admin_user = _create_test_user(
        db_session, 'admin_e3@admin-test.com', role=AuthRole.ADMIN
    )
    token = create_session_token(admin_user.id, admin_user.role)
    client.cookies.set('veditor_session', token)

    res = client.get('/admin/events/999999')
    assert res.status_code == 404
    assert res.json()['detail'] == 'Event not found'


def test_admin_event_detail_success(
    client: TestClient, db_session: Session, setup_database: None
) -> None:
    admin_user = _create_test_user(
        db_session, 'admin_e4@admin-test.com', role=AuthRole.ADMIN
    )
    creator_user = _create_test_user(
        db_session, 'creator2@admin-test.com', role=AuthRole.ORGANIZER
    )

    token = create_session_token(admin_user.id, admin_user.role)
    client.cookies.set('veditor_session', token)

    event = models.Event(
        name='Open Source Festival',
        created_by_user_id=creator_user.id,
    )
    db_session.add(event)
    db_session.commit()

    now = datetime.now(tz=UTC)
    talk1 = models.Talk(
        event_id=event.id,
        title='Intro to Rust',
        room='Theater 1',
        start=now,
        end=now + timedelta(minutes=30),
        status=TalkStatus.DONE,
    )
    talk2 = models.Talk(
        event_id=event.id,
        title='Scaling Microservices',
        room='Theater 2',
        start=now + timedelta(hours=1),
        end=now + timedelta(hours=1, minutes=30),
        status=TalkStatus.PREVIEW,
    )
    db_session.add_all([talk1, talk2])
    db_session.commit()

    res = client.get(f'/admin/events/{event.id}')
    assert res.status_code == 200
    html = res.text

    # Header and metadata
    assert 'Open Source Festival' in html
    assert f'#{event.id}' in html
    assert 'creator2@admin-test.com' in html
    assert '2 talks' in html
    assert '50.0% Done' in html

    # Talk rows
    assert 'Intro to Rust' in html
    assert 'Theater 1' in html
    assert 'Finished' in html

    assert 'Scaling Microservices' in html
    assert 'Theater 2' in html
    assert 'Preview Ready' in html

    # Quick action links to studio with from=admin query parameter
    assert f'/studio/talks/{talk1.id}?from=admin' in html
    assert f'/studio/talks/{talk2.id}?from=admin' in html


def test_admin_studio_editor_bypass(
    client: TestClient, db_session: Session, setup_database: None
) -> None:
    admin_user = _create_test_user(
        db_session, 'admin_e5@admin-test.com', role=AuthRole.ADMIN
    )
    other_organizer = _create_test_user(
        db_session, 'other_org@admin-test.com', role=AuthRole.ORGANIZER
    )

    event = models.Event(
        name='Independent Conference',
        created_by_user_id=other_organizer.id,
    )
    db_session.add(event)
    db_session.commit()

    now = datetime.now(tz=UTC)
    talk = models.Talk(
        event_id=event.id,
        title='Community Keynote',
        room='Auditorium',
        start=now,
        end=now + timedelta(minutes=30),
        status=TalkStatus.WAITING_FILES,
    )
    db_session.add(talk)
    db_session.commit()

    # Admin visits Studio Editor for a talk they didn't create
    token = create_session_token(admin_user.id, admin_user.role)
    client.cookies.set('veditor_session', token)

    res = client.get(f'/studio/talks/{talk.id}')
    assert res.status_code == 200
    assert 'Community Keynote' in res.text
    assert 'Auditorium' in res.text


def test_admin_event_detail_empty_talks(
    client: TestClient, db_session: Session, setup_database: None
) -> None:
    admin_user = _create_test_user(
        db_session, 'admin_empty_talks@admin-test.com', role=AuthRole.ADMIN
    )
    creator_user = _create_test_user(
        db_session, 'creator_empty@admin-test.com', role=AuthRole.ORGANIZER
    )
    event = models.Event(
        name='Empty Talks Conference',
        created_by_user_id=creator_user.id,
    )
    db_session.add(event)
    db_session.commit()

    token = create_session_token(admin_user.id, admin_user.role)
    client.cookies.set('veditor_session', token)

    res = client.get(f'/admin/events/{event.id}')
    assert res.status_code == 200
    assert 'Empty Talks Conference' in res.text
    assert '0 talks' in res.text
    assert '0% Done' in res.text
    assert 'No talks found' in res.text
    assert 'This event does not have any talks scheduled or imported yet.' in res.text


def test_admin_events_pagination(
    client: TestClient, db_session: Session, setup_database: None
) -> None:
    admin_user = _create_test_user(
        db_session, 'admin_pag@admin-test.com', role=AuthRole.ADMIN
    )
    creator_user = _create_test_user(
        db_session, 'creator_pag@admin-test.com', role=AuthRole.ORGANIZER
    )

    token = create_session_token(admin_user.id, admin_user.role)
    client.cookies.set('veditor_session', token)

    # Create 5 distinct events for this test
    created_events = []
    for i in range(5):
        ev = models.Event(
            name=f'Pagination Test Event {i:02d}',
            created_by_user_id=creator_user.id,
        )
        created_events.append(ev)
    db_session.add_all(created_events)
    db_session.commit()

    # Query with limit=2, page=1
    res1 = client.get('/admin/events?page=1&limit=2')
    assert res1.status_code == 200
    html1 = res1.text
    assert 'Showing 1' in html1
    assert 'Page 1 of' in html1
    assert 'Next &rarr;' in html1
    assert 'page=2&limit=2' in html1

    # Query with limit=2, page=2
    res2 = client.get('/admin/events?page=2&limit=2')
    assert res2.status_code == 200
    html2 = res2.text
    assert 'Showing 3' in html2
    assert 'Page 2 of' in html2
    assert '&larr; Previous' in html2
    assert 'page=1&limit=2' in html2

    # Page exceeding total_pages returns 404
    res_page_overflow = client.get('/admin/events?page=999&limit=2')
    assert res_page_overflow.status_code == 404

    # Query parameter validation
    res_bad_page = client.get('/admin/events?page=0')
    assert res_bad_page.status_code == 422

    res_bad_limit = client.get('/admin/events?limit=101')
    assert res_bad_limit.status_code == 422

    res_bad_limit_zero = client.get('/admin/events?limit=0')
    assert res_bad_limit_zero.status_code == 422


def test_admin_settings_unauthenticated(
    client: TestClient, setup_database: None
) -> None:
    res = client.get('/admin/settings')
    assert res.status_code == 401

    res = client.post(
        '/admin/settings',
        data={'key': 'detect_duration_tolerance_seconds', 'value': '100.0'},
    )
    assert res.status_code == 401


def test_admin_settings_forbidden_for_non_admin(
    client: TestClient, db_session: Session, setup_database: None
) -> None:
    user = _create_test_user(
        db_session, 'user_settings@admin-test.com', role=AuthRole.USER
    )
    token = create_session_token(user.id, user.role)
    client.cookies.set('veditor_session', token)

    res = client.get('/admin/settings')
    assert res.status_code == 403

    res = client.post(
        '/admin/settings',
        data={'key': 'detect_duration_tolerance_seconds', 'value': '100.0'},
    )
    assert res.status_code == 403


def test_admin_settings_rejects_api_key(
    client: TestClient, db_session: Session, setup_database: None
) -> None:
    client_rec = models.Client(hashed_key=hash_api_key('test_api_key'), event_ids=[1])
    db_session.add(client_rec)
    db_session.commit()

    res = client.get('/admin/settings', headers={'X-API-Key': 'test_api_key'})
    assert res.status_code == 403


def test_admin_settings_get_html(
    client: TestClient, db_session: Session, setup_database: None
) -> None:
    admin = _create_test_user(
        db_session, 'admin_get_settings@admin-test.com', role=AuthRole.ADMIN
    )
    token = create_session_token(admin.id, admin.role)
    client.cookies.set('veditor_session', token)

    res = client.get('/admin/settings')
    assert res.status_code == 200
    assert 'Platform Settings' in res.text
    assert 'Schedule Time Margin' in res.text
    assert 'type="range"' in res.text
    assert 'Speech Volume Level' in res.text
    assert 'Draft Video Preview Quality' in res.text
    assert 'Final Video Export Quality' in res.text
    assert 'Save Changes' in res.text


def test_admin_settings_post_form_bulk(
    client: TestClient, db_session: Session, setup_database: None
) -> None:
    admin = _create_test_user(
        db_session, 'admin_post_bulk@admin-test.com', role=AuthRole.ADMIN
    )
    token = create_session_token(admin.id, admin.role)
    client.cookies.set('veditor_session', token)

    # Submit common form with customized choices
    res = client.post(
        '/admin/settings',
        data={
            'detect_duration_tolerance_seconds': '600.0',
            'loudness_target_lufs': '-14.0',
            'default_preview_preset': 'big_video',
            'default_transcode_preset': '720p',
        },
        follow_redirects=False,
    )
    assert res.status_code == 303
    assert '/admin/settings?status=saved' in res.headers.get('location', '')

    # Check all are stored
    row_tol = db_session.scalar(
        select(models.SystemSetting).where(
            models.SystemSetting.key == 'detect_duration_tolerance_seconds'
        )
    )
    assert row_tol is not None
    assert row_tol.value == '600.0'

    row_lufs = db_session.scalar(
        select(models.SystemSetting).where(
            models.SystemSetting.key == 'loudness_target_lufs'
        )
    )
    assert row_lufs is not None
    assert row_lufs.value == '-14.0'

    row_prev = db_session.scalar(
        select(models.SystemSetting).where(
            models.SystemSetting.key == 'default_preview_preset'
        )
    )
    assert row_prev is not None
    assert row_prev.value == 'big_video'

    row_trans = db_session.scalar(
        select(models.SystemSetting).where(
            models.SystemSetting.key == 'default_transcode_preset'
        )
    )
    assert row_trans is not None
    assert row_trans.value == '720p'

    # Now submit action="reset_all"
    res = client.post(
        '/admin/settings',
        data={'action': 'reset_all'},
        follow_redirects=False,
    )
    assert res.status_code == 303
    assert '/admin/settings?status=reset' in res.headers.get('location', '')

    db_session.expire_all()
    count = db_session.scalar(select(func.count()).select_from(models.SystemSetting))
    assert count == 0


def test_admin_settings_api_get(
    client: TestClient, db_session: Session, setup_database: None
) -> None:
    admin = _create_test_user(
        db_session, 'admin_api_settings@admin-test.com', role=AuthRole.ADMIN
    )
    token = create_session_token(admin.id, admin.role)
    client.cookies.set('veditor_session', token)

    res = client.get('/admin/api/settings')
    assert res.status_code == 200
    data = res.json()
    assert isinstance(data, list)
    keys = [item['key'] for item in data]
    assert 'detect_duration_tolerance_seconds' in keys
    assert 'loudness_target_lufs' in keys
    assert len(data[0]['options']) > 0


def test_admin_settings_post_form_and_reset(
    client: TestClient, db_session: Session, setup_database: None
) -> None:
    admin = _create_test_user(
        db_session, 'admin_post_settings@admin-test.com', role=AuthRole.ADMIN
    )
    token = create_session_token(admin.id, admin.role)
    client.cookies.set('veditor_session', token)

    # Post update via form
    res = client.post(
        '/admin/settings',
        data={'key': 'detect_duration_tolerance_seconds', 'value': '240.0'},
        follow_redirects=False,
    )
    assert res.status_code == 303
    assert '/admin/settings?status=saved' in res.headers.get('location', '')

    # Check DB was updated
    row = db_session.scalar(
        select(models.SystemSetting).where(
            models.SystemSetting.key == 'detect_duration_tolerance_seconds'
        )
    )
    assert row is not None
    assert row.value == '240.0'

    # Reset setting
    res = client.post(
        '/admin/settings/detect_duration_tolerance_seconds/reset',
        follow_redirects=False,
    )
    assert res.status_code == 303
    assert '/admin/settings?status=reset' in res.headers.get('location', '')

    db_session.expire_all()
    row = db_session.scalar(
        select(models.SystemSetting).where(
            models.SystemSetting.key == 'detect_duration_tolerance_seconds'
        )
    )
    assert row is None


def test_admin_settings_post_json(
    client: TestClient, db_session: Session, setup_database: None
) -> None:
    admin = _create_test_user(
        db_session, 'admin_post_json@admin-test.com', role=AuthRole.ADMIN
    )
    token = create_session_token(admin.id, admin.role)
    client.cookies.set('veditor_session', token)

    res = client.post(
        '/admin/settings',
        json={'key': 'loudness_target_lufs', 'value': '-20.0'},
    )
    assert res.status_code == 200
    data = res.json()
    assert data['key'] == 'loudness_target_lufs'
    assert data['value'] == '-20.0'
    assert data['is_overridden'] is True

    # Updating setting to default value returns is_overridden == False
    res_default = client.post(
        '/admin/settings',
        json={'key': 'loudness_target_lufs', 'value': '-16.0'},
    )
    assert res_default.status_code == 200
    assert res_default.json()['is_overridden'] is False

    # Reset via JSON
    res = client.post(
        '/admin/settings/loudness_target_lufs/reset',
        headers={'Content-Type': 'application/json'},
    )
    assert res.status_code == 200
    assert res.json()['status'] == 'ok'


def test_admin_settings_post_invalid_validation(
    client: TestClient, db_session: Session, setup_database: None
) -> None:
    admin = _create_test_user(
        db_session, 'admin_invalid_val@admin-test.com', role=AuthRole.ADMIN
    )
    token = create_session_token(admin.id, admin.role)
    client.cookies.set('veditor_session', token)

    # Negative tolerance
    res = client.post(
        '/admin/settings',
        json={'key': 'detect_duration_tolerance_seconds', 'value': '-5.0'},
    )
    assert res.status_code == 400

    # Invalid LUFS
    res = client.post(
        '/admin/settings',
        json={'key': 'loudness_target_lufs', 'value': '10.0'},
    )
    assert res.status_code == 400


def test_admin_settings_post_forbidden_secret(
    client: TestClient, db_session: Session, setup_database: None
) -> None:
    admin = _create_test_user(
        db_session, 'admin_secret_mod@admin-test.com', role=AuthRole.ADMIN
    )
    token = create_session_token(admin.id, admin.role)
    client.cookies.set('veditor_session', token)

    res = client.post(
        '/admin/settings',
        json={'key': 'session_secret', 'value': 'new_secret_attempt'},
    )
    assert res.status_code == 400
    assert 'protected credential' in res.json()['detail']

    # Uppercase secret
    res = client.post(
        '/admin/settings',
        json={'key': 'SESSION_SECRET', 'value': 'new_secret_attempt'},
    )
    assert res.status_code == 400

    # Infrastructure setting
    res = client.post(
        '/admin/settings',
        json={'key': 'storage_backend', 'value': 's3'},
    )
    assert res.status_code == 400


def test_admin_settings_post_malformed_payloads(
    client: TestClient, db_session: Session, setup_database: None
) -> None:
    admin = _create_test_user(
        db_session, 'admin_malformed@admin-test.com', role=AuthRole.ADMIN
    )
    token = create_session_token(admin.id, admin.role)
    client.cookies.set('veditor_session', token)

    # Null key
    res = client.post('/admin/settings', json={'key': None, 'value': '123'})
    assert res.status_code == 400

    # Non-dict JSON
    res = client.post(
        '/admin/settings',
        content="['not', 'a', 'dict']",
        headers={'Content-Type': 'application/json'},
    )
    assert res.status_code == 400

    # Key > 255 characters
    long_key = 'k' * 256
    res = client.post('/admin/settings', json={'key': long_key, 'value': '123'})
    assert res.status_code == 400
    assert 'cannot exceed 255 characters' in res.json()['detail']


def test_admin_settings_excluded_keys_hidden_from_listing(
    client: TestClient, db_session: Session, setup_database: None
) -> None:
    admin = _create_test_user(
        db_session, 'admin_hidden_keys@admin-test.com', role=AuthRole.ADMIN
    )
    token = create_session_token(admin.id, admin.role)
    client.cookies.set('veditor_session', token)

    # Insert a secret into DB directly
    db_session.add(
        models.SystemSetting(
            key='session_secret',
            value='leaked_secret_val',
            updated_at=datetime.now(UTC),
        )
    )
    db_session.commit()

    res = client.get('/admin/api/settings')
    assert res.status_code == 200
    data = res.json()
    keys = [item['key'] for item in data]
    assert 'session_secret' not in keys


def test_admin_dashboard_overview_configuration_summary(
    client: TestClient, db_session: Session, setup_database: None
) -> None:
    admin = _create_test_user(
        db_session, 'admin_overview_summary@admin-test.com', role=AuthRole.ADMIN
    )
    token = create_session_token(admin.id, admin.role)
    client.cookies.set('veditor_session', token)

    res = client.get('/admin')
    assert res.status_code == 200
    assert 'Configuration Summary' in res.text
    assert 'href="/admin/settings"' in res.text
    assert 'Edit Settings' in res.text
    assert 'btn-summary-edit' in res.text
    assert 'System Default' in res.text
    assert 'admin-summary-panel' in res.text


def test_admin_users_html_view_rendering(
    client: TestClient, db_session: Session, setup_database: None
) -> None:
    admin_user = _create_test_user(
        db_session, 'admin_ui_user@admin-test.com', role=AuthRole.ADMIN
    )
    managed_user = _create_test_user(
        db_session, 'managed_one@admin-test.com', role=AuthRole.USER
    )
    managed_two = _create_test_user(
        db_session,
        'managed_two@admin-test.com',
        role=AuthRole.ORGANIZER,
        is_active=False,
    )
    speaker_user = _create_test_user(
        db_session, 'managed_speaker@admin-test.com', role=AuthRole.SPEAKER
    )

    token = create_session_token(admin_user.id, admin_user.role)
    client.cookies.set('veditor_session', token)

    res = client.get('/admin/users', headers={'Accept': 'text/html'})
    assert res.status_code == 200
    html = res.text

    # Page structure & headers
    assert 'Users Overview' in html
    assert 'Platform Users' in html
    assert 'href="/admin/users"' in html

    # Macro stats
    assert 'Total Users' in html
    assert 'Active Accounts' in html
    assert 'Inactive / Revoked' in html
    assert 'Administrators' in html
    assert 'Organizers' in html

    # Table columns
    assert 'Email' in html
    assert 'Role' in html
    assert 'Status' in html
    assert 'Created At' in html
    assert 'Actions' in html

    # User rows & elements
    assert 'admin_ui_user@admin-test.com' in html
    assert 'managed_one@admin-test.com' in html
    assert 'managed_two@admin-test.com' in html
    assert 'managed_speaker@admin-test.com' in html
    assert 'badge-current-user' in html  # "(You)" badge for signed-in admin
    assert 'Active' in html
    assert 'Inactive' in html

    # Role action menu and toggle active buttons
    assert f'id="role-select-{managed_user.id}"' in html
    assert f'id="toggle-active-btn-{managed_user.id}"' in html
    assert 'Deactivate' in html
    assert 'Activate' in html

    # Role select options verification:
    # 1. Admin row: Admin option is selected and disabled; User and Organizer are available
    admin_select = html.split(f'id="role-select-{admin_user.id}"')[1].split(
        '</select>'
    )[0]
    assert '<option value="admin" selected disabled>Admin</option>' in admin_select
    assert '<option value="user"' in admin_select
    assert '<option value="organizer"' in admin_select
    assert '<option value="speaker"' not in admin_select

    # 2. Regular user row: User and Organizer available; Admin is not present
    user_select = html.split(f'id="role-select-{managed_user.id}"')[1].split(
        '</select>'
    )[0]
    assert '<option value="user" selected>User</option>' in user_select
    assert '<option value="organizer"' in user_select
    assert 'value="admin"' not in user_select
    assert '<option value="speaker"' not in user_select

    # 3. Organizer row: Organizer and User available; Admin is not present
    org_select = html.split(f'id="role-select-{managed_two.id}"')[1].split('</select>')[
        0
    ]
    assert '<option value="organizer" selected>Organizer</option>' in org_select
    assert '<option value="user"' in org_select
    assert 'value="admin"' not in org_select
    assert '<option value="speaker"' not in org_select

    # 4. Speaker row: Speaker option is selected and disabled; Admin is not present
    speaker_select = html.split(f'id="role-select-{speaker_user.id}"')[1].split(
        '</select>'
    )[0]
    assert (
        '<option value="speaker" selected disabled>Speaker</option>' in speaker_select
    )
    assert 'value="admin"' not in speaker_select

    # Script tag present
    assert '<script src="/static/js/admin_users.js"></script>' in html


def test_admin_users_search_filter_html_and_json(
    client: TestClient, db_session: Session, setup_database: None
) -> None:
    admin_user = _create_test_user(
        db_session, 'admin_search_mgr@admin-test.com', role=AuthRole.ADMIN
    )
    _create_test_user(db_session, 'findme_special@admin-test.com', role=AuthRole.USER)
    _create_test_user(db_session, 'other_normal@admin-test.com', role=AuthRole.USER)

    token = create_session_token(admin_user.id, admin_user.role)
    client.cookies.set('veditor_session', token)

    # Search via JSON API
    res_json = client.get('/admin/users?search=findme_special')
    assert res_json.status_code == 200
    data = res_json.json()
    assert isinstance(data, list)
    matching_emails = [u['email'] for u in data]
    assert 'findme_special@admin-test.com' in matching_emails
    assert 'other_normal@admin-test.com' not in matching_emails

    # Search via HTML UI
    res_html = client.get(
        '/admin/users?search=findme_special', headers={'Accept': 'text/html'}
    )
    assert res_html.status_code == 200
    html = res_html.text
    assert 'findme_special@admin-test.com' in html
    assert 'other_normal@admin-test.com' not in html
    assert 'matching "findme_special"' in html


def test_admin_users_search_empty_state(
    client: TestClient, db_session: Session, setup_database: None
) -> None:
    admin_user = _create_test_user(
        db_session, 'admin_search_empty@admin-test.com', role=AuthRole.ADMIN
    )
    token = create_session_token(admin_user.id, admin_user.role)
    client.cookies.set('veditor_session', token)

    # Empty search JSON
    res_json = client.get('/admin/users?search=thisemaildoesnotexistatall12345')
    assert res_json.status_code == 200
    assert res_json.json() == []

    # Empty search HTML
    res_html = client.get(
        '/admin/users?search=thisemaildoesnotexistatall12345',
        headers={'Accept': 'text/html'},
    )
    assert res_html.status_code == 200
    html = res_html.text
    assert 'No users found matching "thisemaildoesnotexistatall12345"' in html
    assert 'Clear search filter' in html


def test_activate_user_endpoint_success(
    client: TestClient, db_session: Session, setup_database: None
) -> None:
    admin_user = _create_test_user(
        db_session, 'admin_act_mgr@admin-test.com', role=AuthRole.ADMIN
    )
    inactive_user = _create_test_user(
        db_session, 'inactive_test@admin-test.com', role=AuthRole.USER, is_active=False
    )
    assert inactive_user.is_active is False

    token = create_session_token(admin_user.id, admin_user.role)
    client.cookies.set('veditor_session', token)

    res = client.post(f'/admin/users/{inactive_user.id}/activate')
    assert res.status_code == 200
    data = res.json()
    assert data['id'] == inactive_user.id
    assert data['is_active'] is True

    db_session.refresh(inactive_user)
    assert inactive_user.is_active is True


def test_activate_user_not_found(
    client: TestClient, db_session: Session, setup_database: None
) -> None:
    admin_user = _create_test_user(
        db_session, 'admin_act_nf@admin-test.com', role=AuthRole.ADMIN
    )
    token = create_session_token(admin_user.id, admin_user.role)
    client.cookies.set('veditor_session', token)

    res = client.post('/admin/users/999999/activate')
    assert res.status_code == 404
    assert res.json()['detail'] == 'User not found'


def test_promote_demote_to_user_role(
    client: TestClient, db_session: Session, setup_database: None
) -> None:
    admin_user = _create_test_user(
        db_session, 'admin_demote_mgr@admin-test.com', role=AuthRole.ADMIN
    )
    target_user = _create_test_user(
        db_session, 'target_demote@admin-test.com', role=AuthRole.ORGANIZER
    )

    token = create_session_token(admin_user.id, admin_user.role)
    client.cookies.set('veditor_session', token)

    # Demote from organizer to user
    res = client.post(f'/admin/users/{target_user.id}/promote', json={'role': 'user'})
    assert res.status_code == 200
    assert res.json()['role'] == 'user'

    db_session.refresh(target_user)
    assert target_user.role == AuthRole.USER


def test_promote_rejects_speaker_role(
    client: TestClient, db_session: Session, setup_database: None
) -> None:
    admin_user = _create_test_user(
        db_session, 'admin_no_spk@admin-test.com', role=AuthRole.ADMIN
    )
    target_user = _create_test_user(
        db_session, 'target_no_spk@admin-test.com', role=AuthRole.USER
    )

    token = create_session_token(admin_user.id, admin_user.role)
    client.cookies.set('veditor_session', token)

    # Promoting to speaker via admin area must be rejected
    res = client.post(
        f'/admin/users/{target_user.id}/promote', json={'role': 'speaker'}
    )
    assert res.status_code == 422


def test_admin_users_role_alias_endpoint(
    client: TestClient, db_session: Session, setup_database: None
) -> None:
    admin_user = _create_test_user(
        db_session, 'admin_alias@admin-test.com', role=AuthRole.ADMIN
    )
    target_user = _create_test_user(
        db_session, 'target_alias@admin-test.com', role=AuthRole.USER
    )

    token = create_session_token(admin_user.id, admin_user.role)
    client.cookies.set('veditor_session', token)

    # Test POST /admin/users/{id}/role alias
    res = client.post(f'/admin/users/{target_user.id}/role', json={'role': 'organizer'})
    assert res.status_code == 200
    assert res.json()['role'] == 'organizer'

    db_session.refresh(target_user)
    assert target_user.role == AuthRole.ORGANIZER


def test_admin_nav_includes_users_link(
    client: TestClient, db_session: Session, setup_database: None
) -> None:
    admin_user = _create_test_user(
        db_session, 'admin_nav_test@admin-test.com', role=AuthRole.ADMIN
    )
    token = create_session_token(admin_user.id, admin_user.role)
    client.cookies.set('veditor_session', token)

    # Verify /admin has Users link
    res_dash = client.get('/admin')
    assert res_dash.status_code == 200
    assert 'href="/admin/users"' in res_dash.text
    assert 'Users' in res_dash.text

    # Verify /admin/events has Users link
    res_events = client.get('/admin/events')
    assert res_events.status_code == 200
    assert 'href="/admin/users"' in res_events.text


def test_admin_users_search_wildcard_escaping(
    client: TestClient, db_session: Session, setup_database: None
) -> None:
    admin_user = _create_test_user(
        db_session, 'admin_escape_test@admin-test.com', role=AuthRole.ADMIN
    )
    _create_test_user(db_session, 'user_abc@admin-test.com', role=AuthRole.USER)
    _create_test_user(db_session, 'userXabc@admin-test.com', role=AuthRole.USER)

    token = create_session_token(admin_user.id, admin_user.role)
    client.cookies.set('veditor_session', token)

    # Search with '_' which should only match literal '_' and NOT 'userXabc'
    res = client.get('/admin/users?search=user_abc')
    assert res.status_code == 200
    data = res.json()
    emails = [u['email'] for u in data]
    assert 'user_abc@admin-test.com' in emails
    assert 'userXabc@admin-test.com' not in emails

    # Search with '%' which should match nothing when no user has a literal '%'
    res_pct = client.get('/admin/users?search=%')
    assert res_pct.status_code == 200
    assert res_pct.json() == []


def test_admin_users_pagination_url_encoding(
    client: TestClient, db_session: Session, setup_database: None
) -> None:
    admin_user = _create_test_user(
        db_session, 'admin_urlenc@admin-test.com', role=AuthRole.ADMIN
    )
    _create_test_user(db_session, 'other_normal@admin-test.com', role=AuthRole.USER)
    # Create 3 users matching a tag search
    for i in range(3):
        _create_test_user(
            db_session, f'tag_user_{i}+special@admin-test.com', role=AuthRole.USER
        )

    token = create_session_token(admin_user.id, admin_user.role)
    client.cookies.set('veditor_session', token)

    # Search with '+' (URL encoded as %2B in the query string) and limit=1 to trigger pagination
    res = client.get(
        '/admin/users?page=1&limit=1&search=%2Bspecial',
        headers={'Accept': 'text/html'},
    )
    assert res.status_code == 200
    html = res.text
    # Check that the Next link properly encodes '+special' as '%2Bspecial'
    assert 'search=%2Bspecial' in html
    assert 'other_normal@admin-test.com' not in html

    res_page2 = client.get(
        '/admin/users?page=2&limit=1&search=%2Bspecial',
        headers={'Accept': 'text/html'},
    )
    assert res_page2.status_code == 200
    html_page2 = res_page2.text
    assert 'tag_user_1+special@admin-test.com' in html_page2
    assert 'other_normal@admin-test.com' not in html_page2
    assert 'of 3 users matching "+special"' in html_page2
    assert 'search=%2Bspecial' in html_page2


def test_admin_users_html_skip_out_of_range_raises_404(
    client: TestClient, db_session: Session, setup_database: None
) -> None:
    admin_user = _create_test_user(
        db_session, 'admin_skip_test@admin-test.com', role=AuthRole.ADMIN
    )
    token = create_session_token(admin_user.id, admin_user.role)
    client.cookies.set('veditor_session', token)

    # HTML request with skip exceeding total users must return 404
    res = client.get('/admin/users?skip=999999', headers={'Accept': 'text/html'})
    assert res.status_code == 404
    assert 'text/html' in res.headers.get('content-type', '')
    assert '<h1 class="error-fullscreen-title">Page not found</h1>' in res.text
    assert '<body class="error-fullscreen-body">' in res.text

    # HTML request where skip is within page 1 bounds (calculated_page=1 <= total_pages=1) but offset >= total_users
    res_search = client.get(
        f'/admin/users?search={admin_user.email}&skip=1',
        headers={'Accept': 'text/html'},
    )
    assert res_search.status_code == 404
    assert 'text/html' in res_search.headers.get('content-type', '')
    assert '<h1 class="error-fullscreen-title">Page not found</h1>' in res_search.text
    assert '<body class="error-fullscreen-body">' in res_search.text


# ---------------------------------------------------------------------------
# Organizer Role Request Flow Tests
# ---------------------------------------------------------------------------


def test_request_organizer_role_success(
    client: TestClient, db_session: Session, setup_database: None
) -> None:
    """Standard user can submit an organizer request."""
    user = _create_test_user(db_session, 'req_org_1@admin-test.com', role=AuthRole.USER)
    token = create_session_token(user.id, user.role)
    client.cookies.set('veditor_session', token)

    res = client.post(
        '/users/request-organizer',
        json={'note': 'Organizing FOSSASIA Summit'},
    )
    assert res.status_code == 200
    data = res.json()
    assert data['organizer_requested'] is True
    assert data['organizer_request_note'] == 'Organizing FOSSASIA Summit'
    assert data['organizer_requested_at'] is not None

    db_session.refresh(user)
    assert user.organizer_requested is True


def test_request_organizer_role_idempotency_rejected(
    client: TestClient, db_session: Session, setup_database: None
) -> None:
    """Cannot submit a second organizer request when one is already pending."""
    user = _create_test_user(db_session, 'req_org_2@admin-test.com', role=AuthRole.USER)
    user.organizer_requested = True
    db_session.commit()

    token = create_session_token(user.id, user.role)
    client.cookies.set('veditor_session', token)

    res = client.post('/users/request-organizer', json={})
    assert res.status_code == 409
    assert 'already pending' in res.json()['detail']


def test_request_organizer_role_rejected_for_organizer(
    client: TestClient, db_session: Session, setup_database: None
) -> None:
    """Organizers cannot submit a request (they already have access)."""
    user = _create_test_user(
        db_session, 'req_org_3@admin-test.com', role=AuthRole.ORGANIZER
    )
    token = create_session_token(user.id, user.role)
    client.cookies.set('veditor_session', token)

    res = client.post('/users/request-organizer', json={})
    assert res.status_code == 400
    assert 'Only standard users' in res.json()['detail']


def test_request_organizer_role_unauthenticated(
    client: TestClient, setup_database: None
) -> None:
    """Unauthenticated requests are rejected."""
    client.cookies.clear()
    res = client.post('/users/request-organizer', json={})
    assert res.status_code == 401


def test_request_organizer_role_sso_rejected(
    client: TestClient, setup_database: None
) -> None:
    """SSO sessions are forbidden from requesting organizer access."""

    sso_token = create_sso_token(
        scope_type='event', scope_id=1, role=AuthRole.SPEAKER, email='sso@example.com'
    )
    client.cookies.set('veditor_session', sso_token)

    res = client.post('/users/request-organizer', json={'note': 'SSO note'})
    assert res.status_code == 403
    assert 'SSO sessions cannot request organizer access' in res.json()['detail']

    client.cookies.clear()
    res_hdr = client.post(
        '/users/request-organizer',
        json={'note': 'SSO note'},
        headers={'X-SSO-Token': sso_token},
    )
    assert res_hdr.status_code == 403
    assert 'SSO sessions cannot request organizer access' in res_hdr.json()['detail']


def test_request_organizer_optional_note_empty_string(
    client: TestClient, db_session: Session, setup_database: None
) -> None:
    """Empty note is treated as None."""
    user = _create_test_user(db_session, 'req_org_4@admin-test.com', role=AuthRole.USER)
    token = create_session_token(user.id, user.role)
    client.cookies.set('veditor_session', token)

    res = client.post('/users/request-organizer', json={'note': '   '})
    assert res.status_code == 200
    data = res.json()
    assert data['organizer_request_note'] is None


def test_request_organizer_note_exceeding_max_length_rejected(
    client: TestClient, db_session: Session, setup_database: None
) -> None:
    """Note exceeding 500 characters is rejected with 422 Unprocessable Entity."""
    user = _create_test_user(
        db_session, 'req_org_len@admin-test.com', role=AuthRole.USER
    )
    token = create_session_token(user.id, user.role)
    client.cookies.set('veditor_session', token)

    res = client.post('/users/request-organizer', json={'note': 'a' * 501})
    assert res.status_code == 422


def test_request_organizer_note_minimum_length(
    client: TestClient, db_session: Session, setup_database: None
) -> None:
    """Note under 20 characters is rejected; 20-500 characters is accepted."""
    user = _create_test_user(
        db_session, 'req_org_min@admin-test.com', role=AuthRole.USER
    )
    token = create_session_token(user.id, user.role)
    client.cookies.set('veditor_session', token)

    # Note shorter than 20 characters rejected
    res_short = client.post('/users/request-organizer', json={'note': 'a' * 19})
    assert res_short.status_code == 422
    assert 'Note must be at least 20 characters.' in res_short.json()['detail']

    # Trailing whitespace does not inflate length beyond stripped requirement
    res_ws = client.post(
        '/users/request-organizer', json={'note': '   ' + 'a' * 19 + '   '}
    )
    assert res_ws.status_code == 422

    # Exactly 20 characters accepted
    res_min = client.post('/users/request-organizer', json={'note': 'a' * 20})
    assert res_min.status_code == 200
    assert res_min.json()['organizer_request_note'] == 'a' * 20

    # Empty string note is accepted and normalized to null
    user_empty = _create_test_user(
        db_session, 'req_org_empty@admin-test.com', role=AuthRole.USER
    )
    token_empty = create_session_token(user_empty.id, user_empty.role)
    client.cookies.set('veditor_session', token_empty)
    res_empty = client.post('/users/request-organizer', json={'note': ''})
    assert res_empty.status_code == 200
    assert res_empty.json()['organizer_request_note'] is None

    # Note exactly 500 characters long is accepted and preserved
    user_500 = _create_test_user(
        db_session, 'req_org_500@admin-test.com', role=AuthRole.USER
    )
    token_500 = create_session_token(user_500.id, user_500.role)
    client.cookies.set('veditor_session', token_500)
    note_500 = 'a' * 500
    res_500 = client.post('/users/request-organizer', json={'note': note_500})
    assert res_500.status_code == 200
    assert res_500.json()['organizer_request_note'] == note_500


def test_request_organizer_note_unicode_code_point_validation(
    client: TestClient, db_session: Session, setup_database: None
) -> None:
    """Supplementary Unicode characters (e.g. emoji) are counted by code point."""
    user = _create_test_user(
        db_session, 'req_org_unicode@admin-test.com', role=AuthRole.USER
    )
    token = create_session_token(user.id, user.role)
    client.cookies.set('veditor_session', token)

    # 10 emoji (20 UTF-16 code units, but only 10 Unicode code points) is rejected (< 20)
    res_short_emoji = client.post('/users/request-organizer', json={'note': '🚀' * 10})
    assert res_short_emoji.status_code == 422
    assert 'Note must be at least 20 characters.' in res_short_emoji.json()['detail']

    # 20 emoji (20 code points) is accepted
    res_valid_emoji = client.post('/users/request-organizer', json={'note': '🚀' * 20})
    assert res_valid_emoji.status_code == 200
    assert res_valid_emoji.json()['organizer_request_note'] == '🚀' * 20

    # 500 emoji (500 code points, 1000 UTF-16 code units) is accepted
    user_emoji_500 = _create_test_user(
        db_session, 'req_org_emoji_500@admin-test.com', role=AuthRole.USER
    )
    token_emoji_500 = create_session_token(user_emoji_500.id, user_emoji_500.role)
    client.cookies.set('veditor_session', token_emoji_500)
    res_max_emoji = client.post('/users/request-organizer', json={'note': '🚀' * 500})
    assert res_max_emoji.status_code == 200
    assert res_max_emoji.json()['organizer_request_note'] == '🚀' * 500

    # 501 emoji (501 code points) is rejected (> 500)
    user_emoji_501 = _create_test_user(
        db_session, 'req_org_emoji_501@admin-test.com', role=AuthRole.USER
    )
    token_emoji_501 = create_session_token(user_emoji_501.id, user_emoji_501.role)
    client.cookies.set('veditor_session', token_emoji_501)
    res_over_emoji = client.post('/users/request-organizer', json={'note': '🚀' * 501})
    assert res_over_emoji.status_code == 422


def test_request_organizer_openapi_contract(client: TestClient) -> None:
    """OpenAPI contract documents the minimum and maximum note length requirements."""
    res = client.get('/openapi.json')
    assert res.status_code == 200
    schema = res.json()
    post_op = schema['paths']['/users/request-organizer']['post']
    assert 'at least 20 characters' in post_op['description']
    resp_422 = post_op['responses']['422']
    detail_schema = resp_422['content']['application/json']['schema']['properties'][
        'detail'
    ]
    assert 'anyOf' in detail_schema
    note_prop = schema['components']['schemas']['OrganizerRequestCreate']['properties'][
        'note'
    ]
    assert 'at least 20 characters' in note_prop['description']


def test_admin_approve_clears_pending_request(
    client: TestClient, db_session: Session, setup_database: None
) -> None:
    """Admin promoting a user to organizer clears the pending request flag."""
    admin = _create_test_user(
        db_session, 'admin_appv@admin-test.com', role=AuthRole.ADMIN
    )
    user = _create_test_user(db_session, 'req_org_5@admin-test.com', role=AuthRole.USER)
    user.organizer_requested = True
    user.organizer_request_note = 'Please approve'
    db_session.commit()

    token = create_session_token(admin.id, admin.role)
    client.cookies.set('veditor_session', token)

    res = client.post(f'/admin/users/{user.id}/promote', json={'role': 'organizer'})
    assert res.status_code == 200
    data = res.json()
    assert data['role'] == 'organizer'
    assert data['organizer_requested'] is False
    assert data['organizer_request_note'] is None

    db_session.refresh(user)
    assert user.organizer_requested is False


def test_admin_demotion_does_not_clear_already_false_request(
    client: TestClient, db_session: Session, setup_database: None
) -> None:
    """Demoting a user (no pending request) doesn't error."""
    admin = _create_test_user(
        db_session, 'admin_dem@admin-test.com', role=AuthRole.ADMIN
    )
    user = _create_test_user(
        db_session, 'req_org_6@admin-test.com', role=AuthRole.ORGANIZER
    )

    token = create_session_token(admin.id, admin.role)
    client.cookies.set('veditor_session', token)

    res = client.post(f'/admin/users/{user.id}/promote', json={'role': 'user'})
    assert res.status_code == 200
    assert res.json()['role'] == 'user'


def test_admin_users_pending_requests_filter(
    client: TestClient, db_session: Session, setup_database: None
) -> None:
    """Admin can filter user list by pending organizer requests."""
    admin = _create_test_user(
        db_session, 'admin_filter@admin-test.com', role=AuthRole.ADMIN
    )
    user_pending = _create_test_user(
        db_session, 'pending_user@admin-test.com', role=AuthRole.USER
    )
    user_pending.organizer_requested = True
    user_pending.organizer_request_note = 'I am a summit organizer'
    _create_test_user(db_session, 'normal_user@admin-test.com', role=AuthRole.USER)
    db_session.commit()

    token = create_session_token(admin.id, admin.role)
    client.cookies.set('veditor_session', token)

    # 1. Unfiltered list contains both users
    res = client.get('/admin/users', headers={'Accept': 'text/html'})
    assert res.status_code == 200
    assert 'pending_user@admin-test.com' in res.text
    assert 'normal_user@admin-test.com' in res.text
    assert 'Pending Requests' in res.text

    # 2. Filtered list with ?pending=true contains only pending_user
    res_filtered = client.get(
        '/admin/users?pending=true', headers={'Accept': 'text/html'}
    )
    assert res_filtered.status_code == 200
    assert 'pending_user@admin-test.com' in res_filtered.text
    assert 'normal_user@admin-test.com' not in res_filtered.text
    assert 'I am a summit organizer' in res_filtered.text
    assert 'Requested Organizer' in res_filtered.text
    assert 'badge-pending-request' in res_filtered.text
    assert 'stat-card-link active' in res_filtered.text

    # 3. Filtered list preserves pending parameter in search form and links
    assert 'name="pending" value="true"' in res_filtered.text


def test_admin_settings_localized_german(
    client: TestClient, db_session: Session, setup_database: None
) -> None:
    """Admin settings route translates setting titles, descriptions, and options."""
    admin = _create_test_user(
        db_session, 'admin_de_settings@admin-test.com', role=AuthRole.ADMIN
    )
    client.cookies.set('veditor_session', create_session_token(admin.id, admin.role))
    client.cookies.set('veditor_lang', 'de')

    res = client.get('/admin/settings', headers={'Accept': 'text/html'})
    assert res.status_code == 200
    assert 'Plattform-Einstellungen' in res.text
    assert 'Zeitplan-Toleranz' in res.text
    assert 'Sprachlautstärke-Pegel' in res.text
    assert 'Web-Standard (-16 LUFS - Empfohlen / Standard)' in res.text

    save_default_desc = client.post(
        '/admin/settings',
        json={'key': 'loudness_target_lufs', 'value': '-20.0'},
    )
    assert save_default_desc.status_code == 200
    default_data = save_default_desc.json()
    assert default_data['title'] == 'Sprachlautstärke-Pegel'
    assert default_data['description'] == (
        'Standardisierter Lautheitspegel für Sprache, damit alle aufgezeichneten '
        'Vorträge einen gleichmäßigen, ausgewogenen Ton haben.'
    )

    save_custom_desc = client.post(
        '/admin/settings',
        json={
            'key': 'loudness_target_lufs',
            'value': '-18.0',
            'description': 'Custom venue loudness note',
        },
    )
    assert save_custom_desc.status_code == 200
    custom_data = save_custom_desc.json()
    assert custom_data['title'] == 'Sprachlautstärke-Pegel'
    assert custom_data['description'] == 'Custom venue loudness note'
