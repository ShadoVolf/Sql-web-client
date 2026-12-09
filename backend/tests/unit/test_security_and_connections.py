"""Тесты шифрования паролей Fernet и хранения подключений (P1.9)."""

from pathlib import Path

import pytest

from app.core.config import get_settings
from app.core.errors import AppError
from app.core.security import decrypt_secret, encrypt_secret, generate_fernet_key
from app.db.init_db import init_db
from app.db.service_db import service_db_session
from app.services.connections import (
    create_connection,
    delete_connection,
    get_connection,
    get_connection_config,
    list_connections,
    update_connection,
)


def _init_test_db(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    db_path = tmp_path / "conns.db"
    monkeypatch.setenv("DATABASE_PATH", str(db_path))
    monkeypatch.setenv("FERNET_KEY", generate_fernet_key())
    get_settings.cache_clear()
    init_db()
    return db_path


def test_fernet_encrypt_decrypt_roundtrip() -> None:
    key = generate_fernet_key()
    secret = "P@ssw0rd!_ключ"
    token = encrypt_secret(secret, key=key)
    assert token != secret
    assert secret not in token
    assert decrypt_secret(token, key=key) == secret


def test_fernet_wrong_key_raises_app_error() -> None:
    token = encrypt_secret("secret", key=generate_fernet_key())
    with pytest.raises(AppError) as exc_info:
        decrypt_secret(token, key=generate_fernet_key())
    assert exc_info.value.code == "decrypt_error"


def test_connections_crud_and_encrypted_password_storage(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    db_path = _init_test_db(tmp_path, monkeypatch)
    try:
        created = create_connection(
            name="prod-mysql",
            kind="mysql",
            params={"host": "db.local", "port": 3306, "database": "app", "username": "reader"},
            password="super-secret-password",
            read_only=True,
            db_path=db_path,
        )
        assert created.has_password is True
        assert created.read_only is True

        # В БД хранится именно шифротекст, а не открытый пароль
        with service_db_session(db_path) as conn:
            raw_row = conn.execute(
                "SELECT encrypted_password FROM connections WHERE id = ?", (created.id,)
            ).fetchone()
            assert raw_row is not None
            assert raw_row["encrypted_password"] != "super-secret-password"

        cfg = get_connection_config(created.id, db_path=db_path)
        assert cfg.password == "super-secret-password"
        assert cfg.host == "db.local"
        assert cfg.read_only is True

        assert len(list_connections(db_path=db_path)) == 1
        assert get_connection(created.id, db_path=db_path).name == "prod-mysql"

        # Дубликат имени запрещен
        with pytest.raises(AppError) as dup_exc:
            create_connection(
                name="prod-mysql",
                kind="sqlite",
                params={"database": ":memory:"},
                db_path=db_path,
            )
        assert dup_exc.value.http_status == 409

        updated = update_connection(
            created.id,
            name="prod-mysql-2",
            password="new-password",
            read_only=False,
            db_path=db_path,
        )
        assert updated.name == "prod-mysql-2"
        assert updated.read_only is False
        assert get_connection_config(created.id, db_path=db_path).password == "new-password"

        delete_connection(created.id, db_path=db_path)
        assert list_connections(db_path=db_path) == []
    finally:
        get_settings.cache_clear()
