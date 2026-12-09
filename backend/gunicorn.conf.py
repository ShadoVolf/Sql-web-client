"""Конфигурация gunicorn: длительная работа без перезапусков.

Запуск: gunicorn - без аргументов, приложение задано в wsgi_app ниже (P5.12).
Политики надежности: несколько воркеров UvicornWorker и плановая
перезагрузка по числу запросов (защита от утечек памяти).
"""

from app.core.config import get_settings

settings = get_settings()

# Приложение задается в конфигурации, поэтому gunicorn запускается без
# аргументов командной строки (P5.12).
wsgi_app = "app.main:app"

# UvicornWorker обслуживает FastAPI (ASGI), включая WebSocket.
worker_class = "uvicorn.workers.UvicornWorker"

# Число воркеров: несколько процессов, сбой одного не останавливает сервер,
# gunicorn автоматически перезапускает упавший воркер.
workers = max(2, settings.workers) if settings.app_env == "production" else max(1, settings.workers)
worker_tmp_dir = "/dev/shm"

# Плановая перезагрузка воркеров по количеству запросов + разброс,
# чтобы воркеры не перезапускались одновременно.
max_requests = settings.max_requests
max_requests_jitter = settings.max_requests_jitter

# Таймауты: зависший воркер перезапускается, сервер продолжает работу.
timeout = 120
graceful_timeout = 30
keepalive = 5

bind = f"{settings.host}:{settings.port}"

# HTTPS (P8.5): если в config.ini заданы ssl_certfile и ssl_keyfile, TLS
# обслуживает сам воркер UvicornWorker; иначе терминирует reverse proxy
# (docs/security.md).
if settings.ssl_certfile and settings.ssl_keyfile:
    certfile = settings.ssl_certfile
    keyfile = settings.ssl_keyfile

accesslog = "-"
errorlog = "-"
loglevel = settings.log_level.lower()
preload_app = False
