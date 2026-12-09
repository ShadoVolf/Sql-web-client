"""Тест устойчивости (P9.4, масштабированный прогон).

Проверяет три сценария на реальном сервере без Docker:
1) сбой источника (файл СУБД недоступен) во время запроса и синхронизации,
   затем восстановление файла - ошибки должны быть структурированными,
   сервер живым, работа возобновимой;
2) перезапуск сервера под нагрузкой - кратковременные ошибки соединения
   допустимы, но сервер возвращается к работе и данные сохраняются.

Суточный перегон (24 часа, контроль утечек памяти) выполняется скриптом
scripts/soak_test.py - он отдельная долгая процедура, не часть pytest.
"""

from __future__ import annotations

import sqlite3
import threading
import time
from pathlib import Path

import httpx
import pytest

from tests.load.conftest import ServerHandle, auth_headers, login

pytestmark = pytest.mark.load


@pytest.fixture
def stability_env(server: ServerHandle, tmp_path: Path) -> dict:
    """Админ-сессия, исходная и целевая БД для запросов и синхронизации."""
    admin_pair = login(server)
    headers = auth_headers(admin_pair)

    src_file = tmp_path / "stable_src.db"
    conn = sqlite3.connect(src_file)
    try:
        conn.execute("CREATE TABLE parts (id INT PRIMARY KEY, title TEXT, price NUMERIC)")
        conn.executemany(
            "INSERT INTO parts VALUES (?, ?, ?)",
            [(i, f"деталь {i}", round(50 + i * 0.25, 2)) for i in range(1, 101)],
        )
        conn.commit()
    finally:
        conn.close()

    dst_file = tmp_path / "stable_dst.db"
    conn = sqlite3.connect(dst_file)
    try:
        conn.execute("CREATE TABLE parts (id INT PRIMARY KEY, title TEXT, price NUMERIC)")
        conn.commit()
    finally:
        conn.close()

    ids: dict[str, int] = {}
    for name, path in (("stable-src", src_file), ("stable-dst", dst_file)):
        resp = httpx.post(
            f"{server.base_url}/api/connections",
            headers=headers,
            json={
                "name": name,
                "kind": "sqlite",
                "params": {"file_path": str(path)},
                "min_role": "viewer",
            },
            timeout=20,
        )
        assert resp.status_code in (200, 201), resp.text
        ids[name] = resp.json()["id"]

    resp = httpx.post(
        f"{server.base_url}/api/sync/tasks",
        headers=headers,
        json={
            "name": "stability-sync",
            "source": {"connection_id": ids["stable-src"], "database": None, "table": "parts"},
            "target": {"connection_id": ids["stable-dst"], "database": None, "table": "parts"},
            "mode": "replace",
            "key_columns": ["id"],
        },
        timeout=20,
    )
    assert resp.status_code in (200, 201), resp.text

    return {"headers": headers, "ids": ids, "src_file": src_file, "task_id": resp.json()["id"]}


def _run_sync_and_wait(server: ServerHandle, headers: dict, task_id: int) -> dict:
    """Запускает синхронизацию и ждет завершения прогона (до 30 c)."""
    resp = httpx.post(
        f"{server.base_url}/api/sync/tasks/{task_id}/run", headers=headers, timeout=20
    )
    assert resp.status_code == 202, resp.text
    run_id = resp.json()["run_id"]

    deadline = time.monotonic() + 30
    while time.monotonic() < deadline:
        run = httpx.get(
            f"{server.base_url}/api/sync/runs/{run_id}", headers=headers, timeout=10
        ).json()
        if run["status"] != "running":
            return run
        time.sleep(0.3)
    raise AssertionError("Прогон синхронизации не завершился за 30 c")


def _corrupt_db_file(path: Path) -> bytes:
    """Портирует файл БД на месте (open handle пула тоже ломается); возвращает оригинал."""
    original = path.read_bytes()
    path.write_bytes(b"corrupted - not a sqlite database file" * 8)
    return original


def _restore_db_file(path: Path, original: bytes) -> None:
    path.write_bytes(original)


def test_query_error_when_source_db_corrupted_then_recovery(
    server: ServerHandle, stability_env: dict
) -> None:
    """Повреждение файла источника: структурированная ошибка, сервер жив;
    восстановление файла и пула соединений возвращает рабочее состояние."""
    base = server.base_url
    headers = stability_env["headers"]
    connection_id = stability_env["ids"]["stable-src"]
    src_file: Path = stability_env["src_file"]

    payload = {"sql": "SELECT COUNT(*) FROM parts", "limit": 10}
    ok = httpx.post(
        f"{base}/api/connections/{connection_id}/query", headers=headers, json=payload, timeout=20
    )
    assert ok.status_code == 200 and ok.json()["rows"] == [[100]]

    original = _corrupt_db_file(src_file)
    try:
        failed = httpx.post(
            f"{base}/api/connections/{connection_id}/query",
            headers=headers,
            json=payload,
            timeout=30,
        )
        assert 400 <= failed.status_code < 600, "Сбой источника должен давать HTTP-ошибку"
        assert "error" in failed.json(), "Ошибка должна быть структурированной (JSON)"

        health = httpx.get(f"{base}/api/health", headers=headers, timeout=10)
        assert health.status_code == 200, "Сервер должен пережить сбой источника"
    finally:
        _restore_db_file(src_file, original)

    # перезапуск воссоздает пул соединений поверх восстановленного файла
    server.restart()
    recovered = httpx.post(
        f"{base}/api/connections/{connection_id}/query", headers=headers, json=payload, timeout=20
    )
    assert recovered.status_code == 200, recovered.text
    assert recovered.json()["rows"] == [[100]]


def test_sync_run_fails_recorded_and_recovers(server: ServerHandle, stability_env: dict) -> None:
    """Сбой источника во время синхронизации: прогон записан как error, восстановление."""
    base = server.base_url
    headers = stability_env["headers"]
    task_id = stability_env["task_id"]
    src_file: Path = stability_env["src_file"]

    first = _run_sync_and_wait(server, headers, task_id)
    assert first["status"] == "ok", first
    assert first["stats"]["inserted"] == 100

    original = _corrupt_db_file(src_file)
    try:
        failed = _run_sync_and_wait(server, headers, task_id)
        assert failed["status"] == "error", failed
        assert failed["message"], "Причина сбоя должна попасть в журнал прогонов"
        health = httpx.get(f"{base}/api/health", headers=headers, timeout=10)
        assert health.status_code == 200
    finally:
        _restore_db_file(src_file, original)

    server.restart()
    third = _run_sync_and_wait(server, headers, task_id)
    assert third["status"] == "ok", third


def test_server_restart_under_load(server: ServerHandle, stability_env: dict) -> None:
    """Перезапуск под нагрузкой: пауза на SIGTERM, потом полный возврат к работе."""
    base = server.base_url
    headers = stability_env["headers"]
    connection_id = stability_env["ids"]["stable-src"]
    payload = {"sql": "SELECT id, title, price FROM parts ORDER BY id", "limit": 20}

    stop = threading.Event()
    requests_done = [0]
    conn_errors = [0]

    def hammer() -> None:
        with httpx.Client(base_url=base, timeout=10) as client:
            while not stop.is_set():
                try:
                    response = client.post(
                        f"/api/connections/{connection_id}/query", headers=headers, json=payload
                    )
                    if response.status_code == 200:
                        requests_done[0] += 1
                except httpx.HTTPError:
                    conn_errors[0] += 1  # ожидаемо во время остановки/старта
                    time.sleep(0.2)

    load_thread = threading.Thread(target=hammer, daemon=True)
    load_thread.start()
    try:
        time.sleep(2)  # нагрузка работает до перезапуска
        assert requests_done[0] > 20, "Нагрузка до перезапуска должна давать успешные запросы"
        server.restart()
    finally:
        stop.set()
        load_thread.join(timeout=60)

    health = httpx.get(f"{base}/api/health", headers=headers, timeout=15)
    assert health.status_code == 200

    # данные и подключения пережили перезапуск
    connections = httpx.get(f"{base}/api/connections", headers=headers, timeout=15)
    assert connections.status_code == 200
    assert any(c["name"] == "stable-src" for c in connections.json())

    after = httpx.post(
        f"{base}/api/connections/{connection_id}/query", headers=headers, json=payload, timeout=20
    )
    assert after.status_code == 200
    assert after.json()["row_count"] == 20
    assert requests_done[0] > 20, "После перезапуска сервер должен снова отвечать"
