"""Нагрузочный тест: время отклика при 12 одновременных клиентах (P9.5).

Каждый клиент выполняет смешанный профиль операций (SELECT по реальному
подключению SQLite, дашборд, список подключений, история запросов, health),
как типичный пользователь веб-клиента. Результат: латентности p50/p95/max,
доля ошибок; критерии этапа 9 - ноль ошибок сервера и отзывчивый отклик.
Отчет дублируется в tests/load/reports/load_report.json.
"""

from __future__ import annotations

import json
import sqlite3
import statistics
import threading
import time
from pathlib import Path

import httpx
import pytest

from tests.load.conftest import ServerHandle, auth_headers, login

pytestmark = pytest.mark.load

CLIENTS = 12
REQUESTS_PER_CLIENT = 40


@pytest.fixture
def load_env(server: ServerHandle, tmp_path: Path) -> dict:
    """Подключение SQLite с 2000 строк и токены admin/editor."""
    admin_pair = login(server)
    headers = auth_headers(admin_pair)

    db_file = tmp_path / "load_src.db"
    conn = sqlite3.connect(db_file)
    try:
        conn.execute(
            "CREATE TABLE catalog (id INT PRIMARY KEY, title TEXT, price NUMERIC, updated TEXT)"
        )
        rows = [
            (
                i,
                f"позиция спецификации {i}",
                round(100 + (i % 900) * 0.75, 2),
                f"2026-12-{(i % 28) + 1:02d}",
            )
            for i in range(1, 2001)
        ]
        conn.executemany("INSERT INTO catalog VALUES (?, ?, ?, ?)", rows)
        conn.commit()
    finally:
        conn.close()

    resp = httpx.post(
        f"{server.base_url}/api/connections",
        headers=headers,
        json={
            "name": "load-src",
            "kind": "sqlite",
            "params": {"file_path": str(db_file)},
            "min_role": "viewer",
        },
        timeout=20,
    )
    assert resp.status_code in (200, 201), resp.text
    return {"headers": headers, "connection_id": resp.json()["id"]}


def _client_profile(
    client_index: int,
    server: ServerHandle,
    env: dict,
    latencies: list[float],
    errors: list[str],
    stop: threading.Event,
) -> None:
    """Один клиент: смешанный профиль операций, как реальный пользователь."""
    endpoints = [
        ("GET", "/api/health", None),
        ("GET", "/api/dashboard", None),
        ("GET", "/api/connections", None),
        ("GET", "/api/queries/history", None),
        (
            "POST",
            f"/api/connections/{env['connection_id']}/query",
            {
                "sql": "SELECT id, title, price FROM catalog WHERE price > 400 ORDER BY id",
                "limit": 25,
            },
        ),
    ]
    with httpx.Client(base_url=server.base_url, timeout=15) as client:
        for step in range(REQUESTS_PER_CLIENT):
            if stop.is_set():
                break
            method, path, payload = endpoints[(client_index + step) % len(endpoints)]
            started = time.monotonic()
            try:
                response = client.request(method, path, headers=env["headers"], json=payload)
                elapsed = (time.monotonic() - started) * 1000
                latencies.append(elapsed)
                if response.status_code != 200:
                    errors.append(
                        f"{method} {path} -> {response.status_code}: {response.text[:120]}"
                    )
            except httpx.HTTPError as exc:
                errors.append(f"{method} {path} -> {exc!r}")


def test_load_12_concurrent_clients(server: ServerHandle, load_env: dict) -> None:
    """12 клиентов параллельно: ноль ошибок, p95 отклика в пределах нормы."""
    latencies: list[float] = []
    errors: list[str] = []
    stop = threading.Event()

    threads = [
        threading.Thread(
            target=_client_profile,
            args=(i, server, load_env, latencies, errors, stop),
            name=f"load-client-{i}",
            daemon=True,
        )
        for i in range(CLIENTS)
    ]
    started = time.monotonic()
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=180)
        assert not thread.is_alive(), "Клиент не завершился за 180 c (зависание запросов)"
    wall = time.monotonic() - started

    latencies.sort()

    def percentile(values: list[float], share: float) -> float:
        if not values:
            return 0.0
        index = min(len(values) - 1, max(0, round(share * len(values)) - 1))
        return values[index]

    report = {
        "clients": CLIENTS,
        "requests": len(latencies),
        "errors": len(errors),
        "wall_seconds": round(wall, 2),
        "rps": round(len(latencies) / wall, 1),
        "p50_ms": round(statistics.median(latencies), 1) if latencies else 0.0,
        "p95_ms": round(percentile(latencies, 0.95), 1),
        "max_ms": round(latencies[-1], 1) if latencies else 0.0,
        "error_samples": errors[:5],
    }
    print("\nНАГРУЗОЧНЫЙ ОТЧЕТ (P9.5): " + json.dumps(report, ensure_ascii=False))

    reports_dir = Path(__file__).parent / "reports"
    reports_dir.mkdir(exist_ok=True)
    (reports_dir / "load_report.json").write_text(
        json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8"
    )

    assert len(latencies) == CLIENTS * REQUESTS_PER_CLIENT, "Не все запросы выполнены"
    assert not errors, f"Ошибки под нагрузкой: {errors[:5]}"
    assert report["p95_ms"] < 1000, f"p95 = {report['p95_ms']} мс превышает 1000 мс"
