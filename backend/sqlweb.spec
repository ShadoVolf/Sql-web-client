# -*- mode: python ; coding: utf-8 -*-
# PyInstaller spec: сборка exe-сервера Sql-web-client (P10.5).
# Сборка: cd backend && pyinstaller sqlweb.spec --noconfirm
# В FROZEN-режиме сервер ищет docs/schema.sql и frontend-dist/ рядом с exe
# (см. app/core/config.py), их копирует .github/workflows/release.yml.
#
# Диагностика окружения сборки (исправление ложных предупреждений
# "collect_data_files/collect_dynamic_libs - skipping ... as it is not a
# package" для apscheduler/passlib/ibm_db, issue #72; ModuleNotFoundError
# pydantic_settings при запуске exe, issue #79):
# - PyInstaller печатает это предупреждение в двух неразличимых случаях:
#   (а) пакета НЕТ в окружении сборки, (б) пакет установлен как top-level
#   модуль (не каталог-пакет). У apscheduler/passlib случай (а) означает,
#   что exe не запустится вовсе (app/main.py импортирует планировщик и
#   авторизацию при старте), поэтому такие сборки пресекаются с понятной
#   ошибкой вместо криптных предупреждений;
# - отсутствующие пакеты spec сначала пытается ДОУСТАНОВИТЬ сам через
#   pip (sys.executable -m pip install) - pyinstaller исполняет spec тем
#   же интерпретатором, которым запущен, поэтому установка попадает в
#   то же окружение; автоустановка закрывает типовой сценарий «запустил
#   pyinstaller в свежем venv/системном Python - получил ошибку про
#   apscheduler». Если pip не удался (нет сети/доступа к PyPI), сборка
#   прерывается прежней понятной ошибкой с ручной командой;
# - ibm_db - всегда случай (б): это top-level C-расширение
#   (ibm_db.cpXXX-win_amd64.pyd / .so + ibm_db_dbi.py), а рядом лежат
#   каталоги clidriver/ (клиентские библиотеки Db2) и certs/. collect_all
#   для него собирает только имя модуля, а clidriver не попадал в exe
#   никогда; кроме того, путь clidriver/bin в обычном Python регистрирует
#   _ibm_db_register_dll.py через ibm_db_dll.pth, а в exe .pth-файлы не
#   выполняются. Поэтому clidriver/certs собираются вручную, а регистрацию
#   повторяет runtime hook pyi_rth_ibm_db.py (см. runtime_hooks ниже).
#   ibm_db не доустанавливается автоматически: пакет тянет ~84 МБ
#   clidriver, для локальной дымовой сборки он обычно не нужен.
#
# Проверено сборкой и дым-тестом замороженного сервера: GET /api/health,
# POST /api/auth/login (JWT), multipart-загрузка .mdb в /api/file-convert
# (python_multipart + access_parser), GET /api/http-servers (задача 17);
# clidriver Db2 подтвержден в dist/SqlWebClient/_internal (issue #72).

import importlib
import importlib.util
import os
import subprocess
import sys

from PyInstaller.utils.hooks import collect_all, collect_submodules

# Имена модулей, у которых имя пакета на PyPI отличается (pip бы нормализовал
# регистр и дефисы, но не эти случаи); 'jwt' на PyPI - вообще другой пакет.
PIP_NAME_OVERRIDES = {
    "jwt": "PyJWT",
    "pydantic_settings": "pydantic-settings",
    "pymysql": "PyMySQL",
    "access_parser": "access-parser",
}


def pip_name(module):
    """Имя пакета на PyPI по имени импортируемого модуля."""
    return PIP_NAME_OVERRIDES.get(module, module)


def ensure_packages(modules):
    """Доустановить отсутствующие пакеты в окружение сборки через pip.

    Возвращает список модулей, которые остались отсутствующими после
    попытки. Ошибка pip (нет сети, нет доступа к PyPI) не прерывает сборку:
    вызывающая сторона сама решает - обязательный пакет дает build_error,
    опциональный печатает предупреждение.
    """
    if not modules:
        return []
    names = [pip_name(m) for m in modules]
    print(
        "\n[sqlweb.spec] В окружении сборки отсутствуют пакеты: "
        + ", ".join(names) + ". Автоустановка через pip ..."
    )
    try:
        subprocess.check_call(
            [sys.executable, "-m", "pip", "install", "--disable-pip-version-check"]
            + names
        )
    except Exception as exc:  # noqa: BLE001 - любая ошибка pip = ручная установка
        print(f"[sqlweb.spec] pip install не удался: {exc}", file=sys.stderr)
    # Появившиеся пакеты нужно увидеть importlib: сбрасываем кэши поиска
    # (FileFinder кэширует содержимое каталогов site-packages).
    importlib.invalidate_caches()
    return [m for m in modules if not module_info(m)[0]]


def module_info(name):
    """(установлен, это_пакет, путь_модуля) без импорта самого модуля.

    Зеркало логики PyInstaller is_package(): отсутствующий модуль и
    top-level модуль (spec.submodule_search_locations пуст) - не пакет.
    """
    try:
        spec = importlib.util.find_spec(name)
    except Exception:
        return (False, False, None)
    if spec is None or (spec.origin is None and not spec.submodule_search_locations):
        return (False, False, None)
    is_package = bool(spec.submodule_search_locations)
    return (True, is_package, spec.origin)


def build_error(message):
    """Прервать сборку с понятным сообщением (вместо сломанного exe)."""
    raise SystemExit(
        "\n\n[sqlweb.spec] ОШИБКА СБОРКИ: " + message
        + "\n[sqlweb.spec] Полный набор зависимостей: "
        + "pip install -r backend/requirements.txt\n"
    )


def build_warning(message):
    """Предупреждение, видное в логе сборки (сборка продолжается)."""
    print("\n[sqlweb.spec] ПРЕДУПРЕЖДЕНИЕ: " + message + "\n", file=sys.stderr)


datas = []
binaries = []

# uvicorn.run("app.main:app") импортирует приложение по имени - нужен явный
# hidden import; uvicorn/sqlalchemy/apscheduler грузят модули динамически
# (диалекты, циклы событий), поэтому собираются целиком
hiddenimports = ["app.main", "app.api", "app.db.adapters"]

# --- Обязательные пакеты: без них замороженный сервер не запустится ---
# app/main.py при старте импортирует fastapi, sqlalchemy (движки),
# apscheduler (app/services/scheduler.py), passlib (app/core/auth.py),
# pydantic/pydantic-settings (config), PyJWT (decode_access_token);
# cryptography - шифрование паролей подключений (top-level импорт
# app/core/security.py: Fernet, issue #79); pymysql - top-level импорт
# app/db/adapters/mysql.py, а app/db/adapters/__init__ грузит все адаптеры
# при старте; dbf - top-level импорт app/db/adapters/dbf_adapter.py (без
# пакета exe падает на старте, проверено сборкой); openpyxl - top-level
# импорт app/services/export.py (экспорт .xlsx), импортируемого api/logs.py
# и api/queries.py при старте; anyio - транспорт starlette/uvicorn; tzdata -
# база часовых поясов zoneinfo: на Windows системной базы нет, без нее
# планировщик падает с ZoneInfoNotFoundError. Отсутствие любого из них в
# окружении сборки - ошибка сборки с понятным текстом (раньше это было
# молчаливое "skipping data collection ... as it is not a package" и
# неработающий exe). psutil сюда не входит: в app/services/resource_monitor.py
# импорт защищен try/except (монитор работает и без него).
# ibm_db/access_parser/pymssql/pyodbc импортируются лениво (внутри
# функций), их отсутствие в exe дает понятную ошибку драйвера,
# см. OPTIONAL_PACKAGES ниже.
REQUIRED_PACKAGES = (
    "fastapi",
    "uvicorn",
    "sqlalchemy",
    "apscheduler",
    "passlib",
    "anyio",
    "tzdata",
    "pydantic",
    "pydantic_settings",
    "jwt",  # PyJWT
    "cryptography",  # app/core/security.py: Fernet (top-level)
    "pymysql",  # app/db/adapters/mysql.py (top-level через adapters/__init__)
    "dbf",  # app/db/adapters/dbf_adapter.py (top-level, adapters/__init__)
    "openpyxl",  # app/services/export.py (top-level через api/logs, api/queries)
)
missing_required = [p for p in REQUIRED_PACKAGES if not module_info(p)[0]]
if missing_required:
    missing_required = ensure_packages(missing_required)
    if missing_required:
        build_error(
            f"пакет(ы) '{', '.join(pip_name(p) for p in missing_required)}' "
            "не установлен(ы) в окружении сборки даже после автоустановки "
            "pip (нет сети или доступа к PyPI?). Без них exe не запустится: "
            "приложение импортирует их при старте. Установите вручную."
        )

# collect_all для пакетов, которые грузят модули динамически (или содержат
# данные: tzdata - файлы зон). Все они обязательны и проверены выше.
# pydantic / pydantic_core / pydantic_settings добавлены явно (issue #79):
# одного статического анализа недостаточно - если пакет не виден анализу
# (не то окружение, битая установка, нестандартная раскладка), exe собирается
# без него и падает у пользователя с ModuleNotFoundError при импорте
# app/core/config.py. Явная сборка + проверка a.pure ниже прерывают сборку
# с понятной ошибкой вместо сломанного exe.
for package in ("uvicorn", "sqlalchemy", "apscheduler", "passlib", "anyio", "tzdata",
                "pydantic", "pydantic_core", "pydantic_settings"):
    pkg_datas, pkg_binaries, pkg_hidden = collect_all(package)
    datas += pkg_datas
    binaries += pkg_binaries
    hiddenimports += pkg_hidden

hiddenimports += collect_submodules("app")

# --- Драйверы и библиотеки, импортируемые ЛЕНИВО (внутри функций) ---
# Анализ PyInstaller видит такие импорты не всегда, поэтому фиксируем явно.
# Пакеты опциональны для сборки: без пакета соответствующая функция
# недоступна в exe (приложение вернет понятную ошибку драйвера), сборка
# продолжается с предупреждением в логе.
OPTIONAL_PACKAGES = {
    "pymssql": "MSSQL - драйвер по умолчанию (Этап 22), app/db/adapters/mssql.py",
    "access_parser": "чистый Python-парсер .mdb/.accdb (Этап 16), mdb_adapter.py",
    "psutil": "монитор ресурсов (опционален, Этап 12)",
    "websockets": "uvicorn[standard]: транспорт WebSocket (/api/ws)",
    "httptools": "uvicorn[standard]: HTTP-парсер",
    "python_multipart": "starlette: разбор multipart-форм (загрузка файлов)",
}
missing_optional = [p for p in OPTIONAL_PACKAGES if not module_info(p)[0]]
if missing_optional:
    missing_optional = ensure_packages(missing_optional)
for package in missing_optional:
    build_warning(
        f"пакет '{package}' не установлен в окружении сборки (автоустановка "
        f"pip не удалась) - в exe будет недоступно: {OPTIONAL_PACKAGES[package]}."
    )

hiddenimports += [
    "pymssql",  # MSSQL - драйвер по умолчанию (Этап 22), app/db/adapters/mssql.py
    "access_parser",  # чистый Python-парсер .mdb/.accdb (Этап 16), mdb_adapter.py
    "psutil",  # монитор ресурсов (опционален, Этап 12)
    "websockets",  # uvicorn[standard]: транспорт WebSocket (/api/ws)
    "httptools",  # uvicorn[standard]: HTTP-парсер
    "python_multipart",  # starlette: разбор multipart-форм (загрузка файлов)
    "multipart",  # прежнее имя пакета python-multipart (алиас до 0.0.20)
]

# --- IBM Db2 (Этап 23): драйвер ibm_db, опционален в окружении сборки ---
# ibm_db - НЕ пакет, а top-level C-расширение: в site-packages лежат
# ibm_db.cpXXX-win_amd64.pyd (Linux: ibm_db.cpython-XXX.so), ibm_db_dbi.py
# и рядом каталоги clidriver/ (клиентские библиотеки Db2, ~84 МБ) и certs/.
# collect_all('ibm_db') здесь бесполезен (собирает только имя модуля,
# предупреждение "as it is not a package"), поэтому все собираем вручную.
ibm_installed, ibm_is_package, ibm_origin = module_info("ibm_db")
if ibm_installed:
    if ibm_is_package or ibm_origin is None:
        # Неожиданная раскладка (пакет вместо top-level модуля): оставляем
        # collect_all как страховку, clidriver соберется из каталога пакета.
        ibm_datas, ibm_binaries, ibm_hidden = collect_all("ibm_db")
        datas += ibm_datas
        binaries += ibm_binaries
        hiddenimports += ibm_hidden
    else:
        ibm_dir = os.path.dirname(os.path.abspath(ibm_origin))
        # 1. Клиентские библиотеки Db2: весь каталог clidriver как данные
        # (бинарники внутри будут найдены загрузчиком через runtime hook
        # pyi_rth_ibm_db.py, который регистрирует clidriver/bin в PATH и
        # os.add_dll_directory - аналог _ibm_db_register_dll.py из wheel).
        clidriver_dir = os.path.join(ibm_dir, "clidriver")
        if os.path.isdir(clidriver_dir):
            datas.append((clidriver_dir, "clidriver"))
        else:
            build_warning(
                f"у пакета ibm_db ({ibm_dir}) нет каталога clidriver - "
                "подключение к Db2 из exe будет недоступно. Переустановите: "
                "pip install --force-reinstall ibm_db"
            )
        # 2. Сертификаты TLS (certs/ibm_certs.pem) для защищенных соединений.
        certs_dir = os.path.join(ibm_dir, "certs")
        if os.path.isdir(certs_dir):
            datas.append((certs_dir, "certs"))
        # 3. Спутниковые бинарники рядом с модулем (ibm_db.dll у старых
        # версий); сам C-расширение включит анализ по hiddenimports.
        for fname in sorted(os.listdir(ibm_dir)):
            lower = fname.lower()
            if lower.startswith("ibm_db") and lower.endswith((".dll", ".pyd", ".so")):
                binaries.append((os.path.join(ibm_dir, fname), "."))
    hiddenimports += ["ibm_db", "ibm_db_dbi"]
    # ibm_db_otel: C-расширение импортирует его динамически через
    # PyImport_ImportModule при установке соединения (OTEL-контекст,
    # apply_otel_context) - статический анализ это не видит, без
    # hidden import подключение к Db2 в exe падает с
    # "No module named 'ibm_db_otel'" (проверено дым-тестом, issue #72).
    hiddenimports += ["ibm_db_otel"]
else:
    build_warning(
        "пакет 'ibm_db' не установлен в окружении сборки - в exe будет "
        "недоступно: драйвер IBM Db2 (app/db/adapters/db2.py). Для сборки "
        "с Db2: pip install ibm_db (как в .github/workflows/release.yml)."
    )

# --- Стаб стабильного ABI (python3.dll) и CRT-рантайм: не-системные DLL ---
# Расширения, собранные под стабильный ABI (PEP-384) - например _rust.pyd
# из cryptography и _bcrypt.pyd из bcrypt (колеса cp311-abi3-win_amd64) -
# линкуются против python3.dll, тонкого форвардера к python312.dll. Это НЕ
# системная DLL: в чистой Windows ее нет, она обязана лежать в бандле рядом
# с python312.dll. У cryptography 51.0.1 (декабрь 2026) таблица импортов
# _rust.pyd: python3.dll, VCRUNTIME140.dll и системные библиотеки
# (bcrypt/CRYPT32/WS2_32/ADVAPI32/USER32/KERNEL32/ntdll/api-ms-win-crt-*),
# OpenSSL вшит статически. Если стаб не попал в бандл, exe падает при
# импорте _rust: "ImportError: DLL load failed while importing _rust: Не
# найден указанный модуль" (воспроизведено на сборке 2026-12-15 из
# .venv-build, exe стартовал и падал до поднятия сервера). Автоанализ
# зависимостей PyInstaller рассчитывает разрешить python3.dll из
# sys.base_prefix, но не гарантирует этого (venv-особенности,
# embeddable-сборки Python) - укладываем стаб и CRT-рантайм явно. На
# POSIX у PEP-384 отдельного стаба нет (libpython3.X.so собирается
# анализом), ветка только для Windows.
if sys.platform.startswith("win"):
    for runtime_dll in ("python3.dll", "vcruntime140.dll", "vcruntime140_1.dll"):
        runtime_path = os.path.join(sys.base_prefix, runtime_dll)
        if os.path.isfile(runtime_path):
            binaries.append((runtime_path, "."))
        else:
            build_warning(
                f"в базовом окружении Python ({sys.base_prefix}) нет "
                f"{runtime_dll} - ABI3-расширения (cryptography/_rust, "
                "bcrypt) могут не загрузиться в exe. Нужен полный CPython "
                "с python.org (не embeddable-дистрибутив)."
            )

a = Analysis(
    ["run.py"],
    pathex=["."],
    binaries=binaries,
    datas=datas,
    hiddenimports=hiddenimports,
    hookspath=[],
    runtime_hooks=["pyi_rth_ibm_db.py"],
    excludes=["tkinter"],
    noarchive=False,
)

# --- Проверка результата анализа: обязательные пакеты в графе модулей ---
# Наличие пакета в окружении сборки (проверка выше) не гарантирует, что
# статический анализ PyInstaller включил его в bundle: не найденный анализом
# модуль молча пропускается (только строка в warn-файле), и exe падает уже
# у пользователя с ModuleNotFoundError (pydantic_settings при запуске
# SqlWebClient.exe, issue #79). Сверяем имена модулей графа a.pure с
# REQUIRED_PACKAGES: не хватает любого - сборка прерывается с понятным
# текстом, вместо сломанного exe.
pure_names = {entry[0] for entry in a.pure}
missing_in_graph = [p for p in REQUIRED_PACKAGES if p not in pure_names]
if missing_in_graph:
    build_error(
        "PyInstaller не включил в bundle обязательные пакеты: "
        + ", ".join(missing_in_graph)
        + ". Пакет есть в окружении сборки, но не попал в граф модулей - "
        "проверьте установку (pip install -r backend/requirements.txt), "
        "версию PyInstaller и warn-файл сборки."
    )

# --- Проверка бинарников бандла: стаб ABI3 и CRT-рантайм (Windows) ---
# a.pure (выше) отвечает за модули Python, но импорт _rust.pyd падает и при
# отсутствии зависимой DLL. python3.dll - не системная библиотека: если ее
# нет в бандле, "DLL load failed while importing _rust" гарантирован
# (см. комментарий перед Analysis). Сверяем фактический состав a.binaries
# и прерываем сборку с понятным текстом вместо сломанного exe.
# ВНИМАНИЕ (пересборка v1.0.3, CI windows-latest): элементы a.binaries в
# PyInstaller 6 - кортежи из ТРЕХ значений (dest, src, typecode); для
# a.pure достаточно entry[0]. Распаковка "for dest, _src in a.binaries"
# падала с ValueError: too many values to unpack (сборка exe обрывалась
# после этапа Analysis), поэтому индекс, а не распаковка кортежа.
if sys.platform.startswith("win"):
    bundled_dlls = {os.path.basename(entry[0]) for entry in a.binaries}
    missing_dlls = [
        dll
        for dll in ("python3.dll", "vcruntime140.dll")
        if dll not in bundled_dlls
    ]
    if missing_dlls:
        build_error(
            "PyInstaller не включил в bundle обязательные DLL: "
            + ", ".join(missing_dlls)
            + " - ABI3-расширения (cryptography/_rust, bcrypt) в exe не "
            "загрузятся ('DLL load failed while importing _rust'). "
            "Базовый интерпретатор сборки должен быть полным CPython с "
            "python.org (build_exe.bat находит его сам и создает "
            ".venv-build от него)."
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
