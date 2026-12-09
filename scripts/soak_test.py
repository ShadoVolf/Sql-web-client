"""Суточный перегон сервера Sql-web-client с контролем утечек памяти (P9.4).

Длительная (по умолчанию 24 часа) проверка круглосуточной работы: смешанная
нагрузка от нескольких клиентов, постоянное WebSocket-соединение, периодический
замер RSS сервера. По завершении пишет отчет и завершается кодом 0 (PASS)
или 1 (FAIL).

Запуск:
    python scripts/soak_test.py                          # 24 часа, 10 клиентов
    python scripts/soak_test.py --duration 30m --workers 8
    python scripts/soak_test.py --base-url http://host:8000   # готовый сервер

Критерии PASS: доля ошибок не выше 1% (без учета паузы перезапуска), рост RSS
не более лимита (--max-rss-growth-mb-per-hour, по умолчанию 20 МБ/ч), WebSocket
без бесконечных переподключений.
"""

from __future__ import annotations

import argparse
import json
import signal
import socket
import subprocess
import sys
import threading
import time
from pathlib import Path

import httpx

BACKEND_DIR = Path(__file__).resolve().parents[1] / "backend"
ROOT_DIR = Path(__file__).resolve().parents[1]


def parse_duration(text: str) -> int:
    """'24h' | '30m' | '45s' | '90' (секунды) -> секунды."""
    text = text.strip().lower()
    multipliers = {"s": 1, "m": 60, "h": 3600, "": 1}
    for suffix, mult in multipliers.items():
        if suffix and text.endswith(suffix):
            return int(float(text[: -len(suffix)]) * mult)
        if not suffix:
            return int(float(text))
    raise ValueError(f"Не понимаю длительность: {text!r}")


def free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


class Server:
    """Либо подключение к готовому серверу, либо собственный uvicorn-процесс."""

    def __init__(self, base_url: str | None, work_dir: Path) -> None:
        self.proc: subprocess.Popen[bytes] | None = None
        if base_url:
            self.base_url = base_url.rstrip("/")
        else:
            self.work_dir = work_dir
            self.work_dir.mkdir(parents=True, exist_ok=True)
            self.port = free_port()
            self.base_url = f"http://127.0.0.1:{self.port}"
            self._start()
        self._wait_health()

    def _start(self) -> None:
        import os

        env = os.environ.copy()
        env.update(
            {
                "HOST": "127.0.0.1",
                "PORT": str(self.port),
                "APP_ENV": "production",
                "DATABASE_PATH": str(self.work_dir / "soak.db"),
                "SCHEMA_PATH": str(ROOT_DIR / "docs" / "schema.sql"),
                "STATIC_DIR": str(self.work_dir / "no-dist"),
                "AUTH_REQUIRED": "false",
                "SCHEDULER_ENABLED": "true",
                "LOG_LEVEL": "WARNING",
                "SECRET_KEY": "soak-test-secret-key-0123456789abcdef",
                "FERNET_KEY": "soak-test-fernet-key-0123456789abcdef",
            }
        )
        self.proc = subprocess.Popen(
            [
                sys.executable, "-m", "uvicorn", "app.main:app",
                "--host", "127.0.0.1", "--port", str(self.port),
                "--log-level", "warning",
            ],
            cwd=BACKEND_DIR,
            env=env,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
        )

    def _wait_health(self, timeout: float = 60) -> None:
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            try:
                if httpx.get(f"{self.base_url}/api/health", timeout=2).status_code == 200:
                    return
            except httpx.HTTPError:
                pass
            time.sleep(0.3)
        raise RuntimeError("Сервер не ответил /api/health за отведенное время")

    def pid(self) -> int | None:
        return self.proc.pid if self.proc else None

    def close(self) -> None:
        if self.proc is None:
            return
        self.proc.terminate()
        try:
            self.proc.wait(timeout=15)
        except subprocess.TimeoutExpired:
            self.proc.kill()

    def rss_mb(self) -> float | None:
        """RSS процесса сервера в МБ (Linux /proc); None, если не доступно."""
        pid = self.pid()
        if pid is None:
            return None
        try:
            for line in Path(f"/proc/{pid}/status").read_text().splitlines():
                if line.startswith("VmRSS:"):
                    return int(line.split()[1]) / 1024
        except OSError:
            return None
        return None


class Stats:
    """Счетчики запросов, ошибок и переподключений WebSocket."""

    def __init__(self) -> None:
        self.lock = threading.Lock()
        self.requests = 0
        self.errors = 0
        self.ws_reconnects = 0
        self.samples: list[tuple[float, float]] = []  # (время с начала, RSS МБ)

    def add(self, *, ok: bool) -> None:
        with self.lock:
            self.requests += 1
            if not ok:
                self.errors += 1


def load_worker(base_url: str, stop: threading.Event, stats: Stats) -> None:
    """Цикл одного клиента: смесь операций, пауза между запросами."""
    endpoints = [
        ("GET", "/api/health", None),
        ("GET", "/api/dashboard", None),
        ("GET", "/api/connections", None),
        ("GET", "/api/queries/history", None),
        ("GET", "/api/jobs", None),
    ]
    with httpx.Client(base_url=base_url, timeout=15) as client:
        index = 0
        while not stop.is_set():
            method, path, payload = endpoints[index % len(endpoints)]
            index += 1
            try:
                response = client.request(method, path, json=payload)
                stats.add(ok=response.status_code == 200)
            except httpx.HTTPError:
                stats.add(ok=False)
            time.sleep(0.05)


def ws_keepalive(base_url: str, stop: threading.Event, stats: Stats) -> None:
    """Постоянное WebSocket-соединение: пересоединяется при обрыве."""
    from websockets.sync.client import connect as ws_connect

    ws_url = base_url.replace("http://", "ws://") + "/ws/events"
    while not stop.is_set():
        try:
            with ws_connect(ws_url, open_timeout=10) as ws:
                ws.recv(timeout=10)  # connected
                while not stop.is_set():
                    try:
                        ws.recv(timeout=1)
                    except TimeoutError:
                        continue
        except Exception:
            if not stop.is_set():
                with stats.lock:
                    stats.ws_reconnects += 1
                time.sleep(1.0)


def monitor(server: Server, started: float, stop: threading.Event, stats: Stats, interval: int) -> None:
    """Каждые interval секунд пишет строку наблюдения и образец RSS."""
    while not stop.is_set():
        if stop.wait(interval):
            break
        rss = server.rss_mb()
        if rss is not None:
            stats.samples.append((time.monotonic() - started, rss))
        with stats.lock:
            print(
                f"[{time.strftime('%H:%M:%S')}] elapsed={int(time.monotonic() - started)}s "
                f"requests={stats.requests} errors={stats.errors} "
                f"ws_reconnects={stats.ws_reconnects} rss={rss and round(rss, 1)}MB",
                flush=True,
            )


def rss_growth_per_hour(samples: list[tuple[float, float]], warmup_s: float = 600) -> float:
    """МБ/час по МНК после прогрева; 0.0, если данных меньше двух точек."""
    points = [(t, rss) for t, rss in samples if t >= warmup_s]
    if len(points) < 2:
        return 0.0
    n = len(points)
    mean_t = sum(t for t, _ in points) / n
    mean_r = sum(r for _, r in points) / n
    cov = sum((t - mean_t) * (r - mean_r) for t, r in points)
    var = sum((t - mean_t) ** 2 for t, _ in points)
    slope = cov / var if var > 0 else 0.0  # МБ/с
    return slope * 3600


def main() -> int:
    parser = argparse.ArgumentParser(description="Суточный перегон сервера (P9.4)")
    parser.add_argument("--duration", default="24h", help="длительность: 24h / 30m / 90s")
    parser.add_argument("--workers", type=int, default=10, help="число параллельных клиентов")
    parser.add_argument("--base-url", default=None, help="готовый сервер (иначе свой процесс)")
    parser.add_argument("--report", default=None, help="файл отчета JSON")
    parser.add_argument("--max-rss-growth-mb-per-hour", type=float, default=20.0)
    parser.add_argument("--monitor-interval", type=int, default=30)
    args = parser.parse_args()

    duration_s = parse_duration(args.duration)
    stop = threading.Event()
    stats = Stats()

    def on_sigterm(_sig: int, _frame: object) -> None:
        stop.set()

    signal.signal(signal.SIGTERM, on_sigterm)
    signal.signal(signal.SIGINT, on_sigterm)

    server = Server(args.base_url, Path("/tmp/sqlweb_soak"))
    started = time.monotonic()
    print(f"Перегон {args.duration} ({duration_s} c), клиентов: {args.workers}, сервер: {server.base_url}", flush=True)

    threads = [
        threading.Thread(target=load_worker, args=(server.base_url, stop, stats), daemon=True)
        for _ in range(args.workers)
    ] + [threading.Thread(target=ws_keepalive, args=(server.base_url, stop, stats), daemon=True),
         threading.Thread(target=monitor, args=(server, started, stop, stats, args.monitor_interval), daemon=True)]
    for thread in threads:
        thread.start()

    while not stop.wait(timeout=min(5, max(1, duration_s))):
        if time.monotonic() - started >= duration_s:
            break
    stop.set()
    for thread in threads:
        thread.join(timeout=30)

    wall = time.monotonic() - started
    rss_values = [rss for _, rss in stats.samples]
    error_rate = stats.errors / stats.requests if stats.requests else 1.0

    # Рост RSS оценивается по МНК после прогрева; на коротких прогонах окно
    # наблюдения слишком мало (обычно это только проверка работы скрипта),
    # поэтому критерий утечки применяется к прогонам от 30 минут.
    warmup = min(600.0, wall / 3)
    post_warmup_window = wall - warmup
    growth: float | None = None
    if post_warmup_window >= 1800 and len(rss_values) >= 4:
        growth = rss_growth_per_hour(stats.samples, warmup_s=warmup)

    verdict_rules = {"error_rate_ok": error_rate <= 0.01, "ws_ok": stats.ws_reconnects < 60 * max(1, duration_s / 3600)}
    leak_ok = growth is None or growth <= args.max_rss_growth_mb_per_hour
    verdict = "PASS" if (leak_ok and all(verdict_rules.values())) else "FAIL"

    report = {
        "duration_requested_s": duration_s,
        "duration_actual_s": round(wall, 1),
        "workers": args.workers,
        "requests": stats.requests,
        "errors": stats.errors,
        "error_rate": round(error_rate, 5),
        "rss_samples": len(rss_values),
        "rss_start_mb": round(rss_values[0], 1) if rss_values else None,
        "rss_max_mb": round(max(rss_values), 1) if rss_values else None,
        "rss_growth_mb_per_hour": round(growth, 2) if growth is not None else "n/a (короткий прогон)",
        "rss_limit_mb_per_hour": args.max_rss_growth_mb_per_hour,
        "ws_reconnects": stats.ws_reconnects,
        "rules": {**verdict_rules, "leak_ok": leak_ok},
        "verdict": verdict,
    }
    report_path = Path(args.report or f"/tmp/sqlweb_soak/soak_report_{int(time.time())}.json")
    report_path.parent.mkdir(parents=True, exist_ok=True)
    report_path.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    print("ИТОГ (P9.4): " + json.dumps(report, ensure_ascii=False), flush=True)
    print(f"Отчет: {report_path}", flush=True)

    if server.proc is not None:
        server.close()
    return 0 if verdict == "PASS" else 1


if __name__ == "__main__":
    sys.exit(main())
