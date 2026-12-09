"""Многопользовательский тест: параллельные сессии и WebSocket (P9.3).

Проверяет одновременную работу трех ролей (admin, editor, viewer) на реальном
сервере: параллельные REST-операции с разными токенами, ручной запуск задания
планировщика и рассылка событий всем открытым WebSocket-соединениям.
"""

from __future__ import annotations

import json
import sqlite3
import threading
import time
from collections.abc import Callable
from pathlib import Path
from queue import Queue

import httpx
import pytest
from websockets.sync.client import connect as ws_connect

from tests.load.conftest import ServerHandle, auth_headers, login

pytestmark = pytest.mark.load


def _as_event(message: object) -> dict | None:
    """ws.recv возвращает JSON-текст: приводит к dict, None для прочего."""
    if isinstance(message, bytes):
        message = message.decode(errors="replace")
    if isinstance(message, str):
        try:
            parsed = json.loads(message)
        except ValueError:
            return None
        return parsed if isinstance(parsed, dict) else None
    return message if isinstance(message, dict) else None


@pytest.fixture
def seeded(server: ServerHandle, tmp_path: Path) -> dict:
    """Пользователи, подключение SQLite с данными и задание планировщика."""
    admin_pair = login(server)

    def api(method: str, path: str, token: str, json_body: dict | None = None) -> httpx.Response:
        response = httpx.request(
            method,
            f"{server.base_url}{path}",
            headers=auth_headers({"access_token": token}),
            json=json_body,
            timeout=20,
        )
        return response

    users: dict[str, dict] = {"admin": admin_pair}
    for name, role in (("editor", "editor"), ("viewer", "viewer")):
        resp = api(
            "POST",
            "/api/users",
            admin_pair["access_token"],
            {"login": name, "password": "load-test-pass", "role": role},
        )
        assert resp.status_code == 201, resp.text
        pair = httpx.post(
            f"{server.base_url}/api/auth/login",
            json={"login": name, "password": "load-test-pass"},
            timeout=10,
        ).json()
        users[name] = pair

    # файл SQLite с данными: 300 строк для параллельных выборок
    db_file = tmp_path / "multiuser_src.db"
    conn = sqlite3.connect(db_file)
    try:
        rows = [(i, f"резонатор РК-{i}", round(100 + i * 0.5, 2)) for i in range(1, 301)]
        conn.execute("CREATE TABLE catalog (id INT PRIMARY KEY, title TEXT, price NUMERIC)")
        conn.executemany("INSERT INTO catalog VALUES (?, ?, ?)", rows)
        conn.commit()
    finally:
        conn.close()

    resp = api(
        "POST",
        "/api/connections",
        admin_pair["access_token"],
        {
            "name": "multiuser-src",
            "kind": "sqlite",
            "params": {"file_path": str(db_file)},
            "min_role": "viewer",
        },
    )
    assert resp.status_code in (200, 201), resp.text
    connection_id = resp.json()["id"]

    resp = api(
        "POST",
        "/api/jobs",
        admin_pair["access_token"],
        {
            "name": "multiuser-load-job",
            "type": "query",
            "connection_id": connection_id,
            "payload": {"sql": "SELECT COUNT(*) FROM catalog"},
            "schedule_type": "once",
            "schedule_value": "2030-01-01T00:00:00",
        },
    )
    assert resp.status_code in (200, 201), resp.text
    job_id = resp.json()["id"]

    return {
        "users": users,
        "connection_id": connection_id,
        "job_id": job_id,
        "api": api,
    }


def _run_worker(
    workers: list[threading.Thread],
    errors: Queue[str],
    target: Callable[[], None],
) -> None:
    def wrapped() -> None:
        try:
            target()
        except Exception as exc:  # noqa: BLE001 - ошибка воркера идет в общий список
            errors.put(f"{threading.current_thread().name}: {exc!r}")

    thread = threading.Thread(target=wrapped, name=target.__name__, daemon=True)
    workers.append(thread)


def _editor_ops(seeded: dict) -> None:
    api = seeded["api"]
    token = seeded["users"]["editor"]["access_token"]
    for _ in range(12):
        resp = api(
            "POST",
            f"/api/connections/{seeded['connection_id']}/query",
            token,
            {
                "sql": "SELECT id, title, price FROM catalog WHERE price > 150 ORDER BY id",
                "limit": 50,
            },
        )
        assert resp.status_code == 200, resp.text
        assert resp.json()["status"] == "ok"
        resp = api("GET", "/api/queries/history", token)
        assert resp.status_code == 200


def _viewer_ops(seeded: dict) -> None:
    api = seeded["api"]
    token = seeded["users"]["viewer"]["access_token"]
    for _ in range(12):
        for path in ("/api/dashboard", "/api/connections", "/api/queries/history"):
            resp = api("GET", path, token)
            assert resp.status_code == 200, f"{path}: {resp.text}"


def _admin_ops(seeded: dict, server: ServerHandle) -> None:
    api = seeded["api"]
    token = seeded["users"]["admin"]["access_token"]
    for i in range(6):
        resp = api(
            "POST",
            "/api/connections",
            token,
            {"name": f"tmp-conn-{i}", "kind": "sqlite", "params": {"file_path": f"/tmp/x{i}.db"}},
        )
        assert resp.status_code in (200, 201), resp.text
        conn_id = resp.json()["id"]
        resp = api("DELETE", f"/api/connections/{conn_id}", token)
        assert resp.status_code in (200, 204), resp.text
        resp = api("GET", "/api/users", token)
        assert resp.status_code == 200


def _ws_collector(
    server: ServerHandle,
    token: str,
    collected: Queue[dict],
    stop_event: threading.Event,
    errors: Queue[str],
) -> threading.Thread:
    def run() -> None:
        try:
            ws = ws_connect(
                f"ws://127.0.0.1:{server.port}/ws/events?token={token}", open_timeout=10
            )
            collected.put(_as_event(ws.recv(timeout=10)))  # connected
            # слушаем до stop_event: главный поток остановит после проверки событий
            while not stop_event.is_set():
                try:
                    collected.put(_as_event(ws.recv(timeout=1)))
                except TimeoutError:
                    continue
            ws.close()
        except Exception as exc:  # noqa: BLE001
            errors.put(f"ws-collector: {exc!r}")

    thread = threading.Thread(target=run, name="ws-collector", daemon=True)
    thread.start()
    return thread


def test_parallel_multiuser_sessions_and_ws_events(server: ServerHandle, seeded: dict) -> None:
    """Три роли параллельно + три WebSocket-клиента получают события задания."""
    workers: list[threading.Thread] = []
    errors: Queue[str] = Queue()

    _run_worker(workers, errors, lambda: _editor_ops(seeded))
    _run_worker(workers, errors, lambda: _viewer_ops(seeded))
    _run_worker(workers, errors, lambda: _admin_ops(seeded, server))

    # три WebSocket-клиента (admin, editor, viewer) слушают события
    collected: Queue[dict] = Queue()
    stop_event = threading.Event()
    ws_threads = [
        _ws_collector(server, seeded["users"][role]["access_token"], collected, stop_event, errors)
        for role in ("admin", "editor", "viewer")
    ]

    for thread in workers:
        thread.start()
    for thread in workers:
        thread.join(timeout=120)
        assert not thread.is_alive(), "Параллельные операции не завершились за 120 c"

    # ручной запуск задания: событие job_started/job_finished рассылается всем
    resp = seeded["api"](
        "POST",
        f"/api/jobs/{seeded['job_id']}/run",
        seeded["users"]["editor"]["access_token"],
    )
    assert resp.status_code == 202, resp.text

    deadline = time.monotonic() + 45
    job_events = 0
    all_messages: list[dict] = []
    while time.monotonic() < deadline and job_events == 0:
        while not collected.empty():
            all_messages.append(collected.get())
        job_events = sum(
            1
            for msg in all_messages
            if isinstance(msg, dict) and str(msg.get("type", "")).startswith("job_")
        )
        if job_events == 0:
            time.sleep(0.5)
    stop_event.set()
    for thread in ws_threads:
        thread.join(timeout=5)

    assert errors.empty(), f"Ошибки воркеров/WS: {list(errors.queue)}"
    assert job_events > 0, "WebSocket-клиенты не получили событий запуска задания"
