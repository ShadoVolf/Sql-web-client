"""Общий каркас нагрузочных и stability-тестов (P9.3-P9.5): реальный сервер.

В отличие от unit-тестов (ASGI в процессе), здесь поднимается настоящий
uvicorn-процесс: очередь событий, пул потоков воркеров и сетевой слой работают
как в эксплуатации. Фикстура server возвращает дескриптор с методами
restart() (для test_stability) и base_url.
"""

from __future__ import annotations

import os
import signal
import socket
import subprocess
import sys
import time
from pathlib import Path

import httpx
import pytest

BACKEND_DIR = Path(__file__).resolve().parents[2]
ROOT_DIR = BACKEND_DIR.parent


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


class ServerHandle:
    """Дескриптор запущенного сервера: процесс, адрес, перезапуск."""

    def __init__(self, tmp_dir: Path, port: int | None = None) -> None:
        self.tmp_dir = tmp_dir
        self.db_path = tmp_dir / "svc.db"
        self.port = port or _free_port()
        self.proc: subprocess.Popen[bytes] | None = None
        self.start()

    @property
    def base_url(self) -> str:
        return f"http://127.0.0.1:{self.port}"

    def _env(self) -> dict[str, str]:
        env = os.environ.copy()
        env.update(
            {
                "HOST": "127.0.0.1",
                "PORT": str(self.port),
                "APP_ENV": "test",
                "DATABASE_PATH": str(self.db_path),
                "SCHEMA_PATH": str(ROOT_DIR / "docs" / "schema.sql"),
                "STATIC_DIR": str(self.tmp_dir / "no-dist"),
                "AUTH_REQUIRED": "true",
                "SCHEDULER_ENABLED": "true",
                "MONITOR_ENABLED": "false",
                "LOG_LEVEL": "WARNING",
                "SECRET_KEY": "load-test-secret-key-0123456789abcdef",
                "FERNET_KEY": "load-test-fernet-key-0123456789abcdef",
            }
        )
        return env

    def start(self) -> None:
        self.proc = subprocess.Popen(
            [
                sys.executable,
                "-m",
                "uvicorn",
                "app.main:app",
                "--host",
                "127.0.0.1",
                "--port",
                str(self.port),
                "--log-level",
                "warning",
            ],
            cwd=BACKEND_DIR,
            env=self._env(),
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
        )
        deadline = time.monotonic() + 60
        last_error = ""
        while time.monotonic() < deadline:
            if self.proc.poll() is not None:
                output = (self.proc.stdout or b"").read().decode(errors="replace")
                raise RuntimeError(f"Сервер не запустился:\n{output[-2000:]}")
            try:
                response = httpx.get(f"{self.base_url}/api/health", timeout=2)
                if response.status_code == 200:
                    return
            except httpx.HTTPError as exc:
                last_error = str(exc)
            time.sleep(0.2)
        raise RuntimeError(f"Сервер не ответил за 60 c: {last_error}")

    def stop(self, timeout: float = 15) -> None:
        if self.proc is None or self.proc.poll() is not None:
            return
        self.proc.send_signal(signal.SIGTERM)
        try:
            self.proc.wait(timeout=timeout)
        except subprocess.TimeoutExpired:
            self.proc.kill()
            self.proc.wait(timeout=timeout)

    def restart(self) -> None:
        """Останавливает процесс (SIGTERM) и поднимает новый на том же порту."""
        self.stop()
        self.start()

    def close(self) -> None:
        self.stop()


def pytest_configure(config: pytest.Config) -> None:
    config.addinivalue_line(
        "markers",
        "load: тесты многопользовательской и нагрузочной проверки реального сервера (P9.3-P9.5)",
    )


@pytest.fixture
def server(tmp_path: Path) -> ServerHandle:
    """Реальный сервер на свободном порту; закрывается после теста."""
    handle = ServerHandle(tmp_path)
    yield handle
    handle.close()


def login(server: ServerHandle, login_name: str = "admin", password: str = "admin") -> dict:
    """Вход под bootstrap-администратором (P8.1): возвращает пару токенов."""
    response = httpx.post(
        f"{server.base_url}/api/auth/login",
        json={"login": login_name, "password": password},
        timeout=10,
    )
    response.raise_for_status()
    return response.json()


def auth_headers(pair: dict) -> dict[str, str]:
    return {"Authorization": f"Bearer {pair['access_token']}"}
