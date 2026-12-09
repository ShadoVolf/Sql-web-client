"""Тесты Этапа 8 (P8.1-P8.7): авторизация, роли, ключи, инъекции, HTTPS, видимость, аудит."""

from __future__ import annotations

import sqlite3
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from app.core.auth import (
    ROLE_RANK,
    create_access_token,
    decode_access_token,
    decode_refresh_token,
    verify_password,
)
from app.core.config import get_settings
from app.core.errors import AppError
from app.core.security import decrypt_secret, encrypt_secret
from app.db.init_db import init_db
from app.main import create_app
from app.services.connections import create_connection, get_connection, list_connections
from app.services.job_runner import execute_job_payload
from app.services.jobs import JobRecord
from app.services.log_rotation import _archive_table_name
from app.services.sql_dialect import quote_ident


@pytest.fixture
def client(tmp_path: Path, auth_required, monkeypatch: pytest.MonkeyPatch) -> TestClient:
    """Приложение с включенной авторизацией и bootstrap-администратором (P8.1)."""
    monkeypatch.setenv("DATABASE_PATH", str(tmp_path / "svc.db"))
    monkeypatch.setenv("STATIC_DIR", str(tmp_path / "no-dist"))
    monkeypatch.setenv("MONITOR_ENABLED", "false")
    get_settings.cache_clear()
    app = create_app()
    with TestClient(app) as test_client:
        yield test_client
    get_settings.cache_clear()


def _login(client: TestClient, login: str = "admin", password: str = "admin") -> dict:
    response = client.post("/api/auth/login", json={"login": login, "password": password})
    assert response.status_code == 200
    return response.json()


def _headers(token: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}"}


# ---------------- P8.1: вход, refresh-сессии, выход ----------------


def test_bootstrap_admin_created_and_login_works(client: TestClient) -> None:
    pair = _login(client)
    assert pair["user"]["login"] == "admin"
    assert pair["user"]["role"] == "admin"
    assert pair["token_type"] == "bearer"
    assert pair["expires_in"] > 0


def test_login_wrong_password_and_unknown_user(client: TestClient) -> None:
    bad = client.post("/api/auth/login", json={"login": "admin", "password": "nope"})
    assert bad.status_code == 401
    assert bad.json()["error"]["code"] == "invalid_credentials"
    unknown = client.post("/api/auth/login", json={"login": "ghost", "password": "whatever"})
    assert unknown.status_code == 401


def test_refresh_rotation_and_logout_revoke(client: TestClient) -> None:
    pair = _login(client)
    first_refresh = pair["refresh_token"]

    rotated = client.post("/api/auth/refresh", json={"refresh_token": first_refresh})
    assert rotated.status_code == 200
    new_refresh = rotated.json()["refresh_token"]
    assert new_refresh != first_refresh

    # Старый refresh отозван ротацией
    reused = client.post("/api/auth/refresh", json={"refresh_token": first_refresh})
    assert reused.status_code == 401

    # Выход отзывает текущую сессию
    access = rotated.json()["access_token"]
    logout = client.post(
        "/api/auth/logout", json={"refresh_token": new_refresh}, headers=_headers(access)
    )
    assert logout.status_code == 200
    assert logout.json()["revoked"] is True
    again = client.post("/api/auth/refresh", json={"refresh_token": new_refresh})
    assert again.status_code == 401


def test_me_and_password_change_revokes_sessions(client: TestClient) -> None:
    pair = _login(client)
    me = client.get("/api/auth/me", headers=_headers(pair["access_token"]))
    assert me.status_code == 200
    assert me.json()["login"] == "admin"

    changed = client.post(
        "/api/auth/password",
        json={"old_password": "admin", "new_password": "new-secret-1"},
        headers=_headers(pair["access_token"]),
    )
    assert changed.status_code == 200

    # Сессия отозвана: access-токен больше не принимается... (JWT без состояния -
    # проверяем через refresh: пары пользователя отозваны)
    refreshed = client.post("/api/auth/refresh", json={"refresh_token": pair["refresh_token"]})
    assert refreshed.status_code == 401
    # Новый пароль работает, старый нет
    old_login = client.post("/api/auth/login", json={"login": "admin", "password": "admin"})
    assert old_login.status_code == 401
    new_login = client.post("/api/auth/login", json={"login": "admin", "password": "new-secret-1"})
    assert new_login.status_code == 200


def test_jwt_tokens_have_types_and_secret_signing(tmp_path: Path) -> None:
    """P8.1/P8.3: access и refresh - разные типы; подпись ключом secret_key."""
    token, expires = create_access_token("admin", "admin", 1)
    payload = decode_access_token(token)
    assert payload["type"] == "access"
    assert payload["sub"] == "admin"
    assert payload["role"] == "admin"
    assert expires is not None
    # refresh-токен не проходит проверку как access
    from app.core.auth import create_refresh_token

    refresh, jti, _ = create_refresh_token("admin", "admin", 1)
    refresh_payload = decode_refresh_token(refresh)
    assert refresh_payload["type"] == "refresh"
    assert jti
    with pytest.raises(AppError):
        decode_access_token(refresh)  # refresh не проходит проверку как access
    # Токен подписан secret_key: подделка другим ключом отклоняется
    import jwt

    with pytest.raises(jwt.InvalidTokenError):
        jwt.decode(token, "some-other-key", algorithms=["HS256"])


# ---------------- P8.2: роли на эндпоинтах ----------------


def test_api_requires_login_without_token(client: TestClient) -> None:
    response = client.get("/api/connections")
    assert response.status_code == 401
    assert response.json()["error"]["code"] == "unauthorized"
    health = client.get("/api/health")
    assert health.status_code == 200  # публичный эндпоинт мониторинга


def _create_user(client: TestClient, admin_token: str, login: str, role: str) -> str:
    response = client.post(
        "/api/users",
        json={"login": login, "password": "pass-1234", "role": role},
        headers=_headers(admin_token),
    )
    assert response.status_code == 201, response.text
    pair = client.post("/api/auth/login", json={"login": login, "password": "pass-1234"}).json()
    return pair["access_token"]


def test_viewer_forbidden_on_admin_and_editor_actions(client: TestClient) -> None:
    admin_token = _login(client)["access_token"]
    viewer_token = _create_user(client, admin_token, "viewer1", "viewer")
    editor_token = _create_user(client, admin_token, "editor1", "editor")

    # viewer не управляет подключениями, ротацией и пользователями
    for method, url, payload in (
        (
            "post",
            "/api/connections",
            {"name": "x", "kind": "sqlite", "params": {"database": ":memory:"}},
        ),
        ("post", "/api/logs/rotate", None),
        ("get", "/api/users", None),
    ):
        response = client.request(method, url, json=payload, headers=_headers(viewer_token))
        assert response.status_code == 403, f"{method} {url}: {response.status_code}"
        assert response.json()["error"]["code"] == "forbidden"

    # editor создает подключение? нет - только admin (P8.2: управление - admin)
    response = client.post(
        "/api/connections",
        json={"name": "c-editor", "kind": "sqlite", "params": {"database": ":memory:"}},
        headers=_headers(editor_token),
    )
    assert response.status_code == 403

    # admin может все
    response = client.post(
        "/api/connections",
        json={"name": "c-admin", "kind": "sqlite", "params": {"database": ":memory:"}},
        headers=_headers(admin_token),
    )
    assert response.status_code == 201


def test_last_admin_protected_from_delete_and_demote(client: TestClient) -> None:
    admin_token = _login(client)["access_token"]
    users = client.get("/api/users", headers=_headers(admin_token)).json()
    admin_id = next(user["id"] for user in users if user["login"] == "admin")
    demote = client.put(
        f"/api/users/{admin_id}", json={"role": "viewer"}, headers=_headers(admin_token)
    )
    assert demote.status_code == 409
    assert demote.json()["error"]["code"] == "last_admin"
    delete = client.delete(f"/api/users/{admin_id}", headers=_headers(admin_token))
    assert delete.status_code == 409


# ---------------- P8.3: разделение ключей ----------------


def test_fernet_and_jwt_keys_are_distinct_settings(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setenv("SECRET_KEY", "jwt-secret-value")
    monkeypatch.setenv("FERNET_KEY", "fernet-secret-value")
    get_settings.cache_clear()
    try:
        settings = get_settings()
        assert settings.secret_key != settings.fernet_key
        encrypted = encrypt_secret("db-password", key=settings.fernet_key)
        assert decrypt_secret(encrypted, key=settings.fernet_key) == "db-password"
        # Ключ JWT не расшифровывает Fernet-токен и наоборот
        token, _ = create_access_token("admin", "admin", 1)
        assert decode_access_token(token)["sub"] == "admin"
        with pytest.raises(AppError):
            decrypt_secret(encrypted, key="jwt-secret-value")
    finally:
        get_settings.cache_clear()


# ---------------- P8.4: инъекции и подтверждение WHERE ----------------


def test_archive_table_name_rejects_bad_month() -> None:
    assert _archive_table_name("operation_log", "2025-11") == "operation_log_202511"
    with pytest.raises(ValueError):
        _archive_table_name("operation_log", "2025-11; DROP TABLE users")
    with pytest.raises(ValueError):
        _archive_table_name("operation_log", "anything")


def test_quote_ident_mdb_uses_brackets() -> None:
    assert quote_ident("mdb", "table") == "[table]"
    # ] удваивается внутри скобок, остальные символы проходят как есть
    assert quote_ident("mdb", 'weird"]name') == '[weird"]]name]'
    assert quote_ident("mssql", "tbl") == "[tbl]"


def _make_sqlite_target(path: Path) -> None:
    conn = sqlite3.connect(path)
    try:
        conn.execute("CREATE TABLE t (id INTEGER PRIMARY KEY, name TEXT)")
        conn.execute("INSERT INTO t (name) VALUES ('a')")
        conn.commit()
    finally:
        conn.close()


def test_job_payload_requires_where_confirmation(tmp_path: Path, monkeypatch) -> None:
    """P8.4: задание UPDATE без WHERE отклоняется без confirm_no_where."""
    monkeypatch.setenv("DATABASE_PATH", str(tmp_path / "svc.db"))
    get_settings.cache_clear()
    try:
        init_db()  # таблица connections в свежей служебной БД
        target = tmp_path / "target.db"
        _make_sqlite_target(target)
        stored = create_connection("job-test", "sqlite", {"file_path": str(target)})
        job = JobRecord(
            id=1,
            name="job",
            enabled=True,
            type="query",
            connection_id=stored.id,
            payload={"sql": "UPDATE t SET name = 'x'"},
            schedule_type="interval",
            schedule_value="60",
            next_run=None,
            created_at=None,
        )

        from app.services.pool import ConnectionPoolManager

        pool_manager = ConnectionPoolManager()
        try:
            with pytest.raises(AppError) as exc_info:
                execute_job_payload(job, pool_manager, db_path=tmp_path / "svc.db")
            assert exc_info.value.code == "missing_where_confirmation"

            # С подтверждением задание выполняется
            job.payload["confirm_no_where"] = True
            result = execute_job_payload(job, pool_manager, db_path=tmp_path / "svc.db")
            assert result["status"] == "ok"
        finally:
            pool_manager.close_all()
    finally:
        get_settings.cache_clear()


# ---------------- P8.6: видимость подключений по ролям ----------------


def test_connection_visibility_by_roles(client: TestClient) -> None:
    admin_token = _login(client)["access_token"]
    editor_token = _create_user(client, admin_token, "editor2", "editor")
    viewer_token = _create_user(client, admin_token, "viewer2", "viewer")

    hidden = client.post(
        "/api/connections",
        json={
            "name": "admin-only",
            "kind": "sqlite",
            "params": {"database": ":memory:"},
            "min_role": "admin",
        },
        headers=_headers(admin_token),
    )
    assert hidden.status_code == 201
    visible = client.post(
        "/api/connections",
        json={
            "name": "for-all",
            "kind": "sqlite",
            "params": {"database": ":memory:"},
            "min_role": "viewer",
        },
        headers=_headers(admin_token),
    )
    assert visible.status_code == 201
    hidden_id = hidden.json()["id"]

    viewer_names = [
        c["name"] for c in client.get("/api/connections", headers=_headers(viewer_token)).json()
    ]
    editor_names = [
        c["name"] for c in client.get("/api/connections", headers=_headers(editor_token)).json()
    ]
    admin_names = [
        c["name"] for c in client.get("/api/connections", headers=_headers(admin_token)).json()
    ]
    assert viewer_names == ["for-all"]
    assert "admin-only" not in editor_names
    assert set(admin_names) == {"admin-only", "for-all"}

    # Скрытое подключение неотличимо от несуществующего (404)
    not_found = client.get(f"/api/connections/{hidden_id}", headers=_headers(viewer_token))
    assert not_found.status_code == 404

    # Некорректное значение min_role отклоняется
    bad = client.post(
        "/api/connections",
        json={
            "name": "bad-role",
            "kind": "sqlite",
            "params": {"database": ":memory:"},
            "min_role": "owner",
        },
        headers=_headers(admin_token),
    )
    assert bad.status_code == 422


def test_service_level_visibility_helper(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setenv("DATABASE_PATH", str(tmp_path / "svc.db"))
    get_settings.cache_clear()
    try:
        init_db()
        stored = create_connection("conn", "sqlite", {"database": ":memory:"}, min_role="editor")
        assert get_connection(stored.id).min_role == "editor"
        # фильтрация списка по роли
        assert len(list_connections(role="viewer")) == 0
        assert len(list_connections(role="editor")) == 1
        assert len(list_connections(role="admin")) == 1
    finally:
        get_settings.cache_clear()


# ---------------- P8.7: журнал входов ----------------


def test_login_log_records_events(client: TestClient) -> None:
    _login(client)
    client.post("/api/auth/login", json={"login": "admin", "password": "wrong"})
    pair = _login(client)
    client.post(
        "/api/auth/logout",
        json={"refresh_token": pair["refresh_token"]},
        headers=_headers(pair["access_token"]),
    )

    token = _login(client)["access_token"]
    items = client.get("/api/logs/logins", headers=_headers(token)).json()
    events = [item["event"] for item in items["items"]]
    assert "login" in events
    assert "login_failed" in events
    assert "logout" in events
    assert items["total"] >= 3

    # Фильтр по событию
    failed = client.get(
        "/api/logs/logins", params={"event": "login_failed"}, headers=_headers(token)
    ).json()
    assert failed["total"] >= 1
    assert all(item["event"] == "login_failed" for item in failed["items"])

    # CSV-экспорт
    csv = client.get("/api/logs/logins/export", headers=_headers(token))
    assert csv.status_code == 200
    assert "login" in csv.text


# ---------------- Общие механизмы ----------------


def test_role_rank_hierarchy() -> None:
    assert ROLE_RANK["viewer"] < ROLE_RANK["editor"] < ROLE_RANK["admin"]


def test_verify_password_rejects_broken_hash() -> None:
    assert verify_password("x", "not-a-bcrypt-hash") is False
