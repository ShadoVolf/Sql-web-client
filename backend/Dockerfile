# Sql-web-client: единый образ сервера (только Python, без Node.js).
# Собранная статика фронтенда (frontend/dist) входит в состав репозитория
# и копируется в образ как есть; FastAPI раздает и REST API, и фронтенд (P5.11).
FROM python:3.11-slim AS runtime

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    DATABASE_PATH=/srv/data/sqlweb.db \
    SCHEMA_PATH=/srv/app/docs/schema.sql \
    STATIC_DIR=/srv/app/frontend/dist

WORKDIR /srv/app

# Утилиты mdbtools для приоритетного чтения .mdb в Linux (P4.5);
# без них бэкенд автоматически переключается на чистый Python (access-parser, Этап 16).
# JRE (default-jre-headless) нужна для экспорта .mdb через Jackcess (Этап 25):
# tools/mdb-writer собирает настоящие базы Access; при отсутствии java экспорт .mdb
# отвечает понятной ошибкой 503, остальные форматы (.dbf/.mdt/.xlsx) работают.
RUN apt-get update && apt-get install -y --no-install-recommends mdbtools default-jre-headless \
    && rm -rf /var/lib/apt/lists/*

# Зависимости отдельным слоем для кеша сборки
COPY backend/requirements.txt backend/requirements-dev.txt ./
RUN pip install --no-cache-dir -r requirements.txt

# Код сервера
COPY backend/pyproject.toml ./
COPY backend/app ./app
COPY backend/gunicorn.conf.py ./
# Инструмент экспорта .mdb (Jackcess): jar + класс, Этап 25
COPY backend/tools ./tools

# DDL служебной БД для автоинициализации при первом старте (P0.7)
COPY docs/schema.sql ./docs/schema.sql

# Собранная статика фронтенда из репозитория: раздается самим Python-сервером (P5.11)
COPY frontend/dist ./frontend/dist

# Непривилегированный пользователь
RUN useradd --create-home --shell /bin/bash appuser \
    && mkdir -p /srv/data \
    && chown -R appuser:appuser /srv

USER appuser

EXPOSE 8000

# Внешний мониторинг проверяет доступность сервера
HEALTHCHECK --interval=30s --timeout=5s --start-period=15s --retries=3 \
    CMD python -c "import urllib.request,sys; sys.exit(0 if urllib.request.urlopen('http://127.0.0.1:8000/api/health', timeout=3).status == 200 else 1)"

# gunicorn без аргументов: приложение и bind заданы в gunicorn.conf.py (wsgi_app, P5.12)
CMD ["gunicorn"]
