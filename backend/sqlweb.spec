# -*- mode: python ; coding: utf-8 -*-
# PyInstaller spec: сборка exe-сервера Sql-web-client (P10.5).
# Сборка: cd backend && pyinstaller sqlweb.spec --noconfirm
# В FROZEN-режиме сервер ищет docs/schema.sql и frontend-dist/ рядом с exe
# (см. app/core/config.py), их копирует .github/workflows/release.yml.
#
# Проверено сборкой и дым-тестом замороженного сервера: GET /api/health,
# POST /api/auth/login (JWT), multipart-загрузка .mdb в /api/file-convert
# (python_multipart + access_parser), GET /api/http-servers (задача 17).

from PyInstaller.utils.hooks import collect_all, collect_submodules

datas = []
binaries = []
# uvicorn.run("app.main:app") импортирует приложение по имени - нужен явный
# hidden import; uvicorn/sqlalchemy/apscheduler грузят модули динамически
# (диалекты, циклы событий), поэтому собираются целиком
hiddenimports = ["app.main", "app.api", "app.db.adapters"]

for package in ("uvicorn", "sqlalchemy", "apscheduler", "passlib", "anyio"):
    pkg_datas, pkg_binaries, pkg_hidden = collect_all(package)
    datas += pkg_datas
    binaries += pkg_binaries
    hiddenimports += pkg_hidden

hiddenimports += collect_submodules("app")

# --- Драйверы и библиотеки, импортируемые ЛЕНИВО (внутри функций) ---
# Анализ PyInstaller видит такие импорты не всегда, поэтому фиксируем явно;
# при отсутствии пакета в окружении сборки запись лишь даст предупреждение
# в warn-файле и не сломает сборку:
hiddenimports += [
    "pymssql",  # MSSQL - драйвер по умолчанию (Этап 22), app/db/adapters/mssql.py
    "access_parser",  # чистый Python-парсер .mdb/.accdb (Этап 16), mdb_adapter.py
    "psutil",  # монитор ресурсов (опционален, Этап 12)
    "websockets",  # uvicorn[standard]: транспорт WebSocket (/api/ws)
    "httptools",  # uvicorn[standard]: HTTP-парсер
    "python_multipart",  # starlette: разбор multipart-форм (загрузка файлов)
    "multipart",  # прежнее имя пакета python-multipart (алиас до 0.0.20)
]

# --- Опциональные пакеты: собираются, только если установлены ---
# tzdata - база часовых поясов для zoneinfo: на Windows системной базы нет,
# без tzdata в exe планировщик (app/services/scheduler.py, ZoneInfo) падает
# с ZoneInfoNotFoundError. ibm_db/ibm_db_dbi - драйвер Db2 (Этап 23): ставится
# для Windows-релиза (.github/workflows/release.yml), collect_all тащит и
# клиентские библиотеки clidriver из каталога пакета. При отсутствии пакета
# collect_all - no-op c предупреждением, сборка продолжается.
for optional in ("tzdata", "ibm_db"):
    opt_datas, opt_binaries, opt_hidden = collect_all(optional)
    datas += opt_datas
    binaries += opt_binaries
    hiddenimports += opt_hidden
hiddenimports += ["ibm_db_dbi"]  # DBI-слой Db2 (import в app/db/adapters/db2.py)

a = Analysis(
    ["run.py"],
    pathex=["."],
    binaries=binaries,
    datas=datas,
    hiddenimports=hiddenimports,
    hookspath=[],
    runtime_hooks=[],
    excludes=["tkinter"],
    noarchive=False,
)

pyz = PYZ(a.pure)

exe = EXE(
    pyz,
    a.scripts,
    [],
    exclude_binaries=True,
    name="SqlWebClient",
    debug=False,
    upx=False,
    console=True,
)

coll = COLLECT(
    exe,
    a.binaries,
    a.datas,
    strip=False,
    upx=False,
    name="SqlWebClient",
)
