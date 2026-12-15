# Сборка exe (PyInstaller / Nuitka, Windows)

Руководство по сборке Windows-версии сервера Sql-web-client в один каталог
`dist/SqlWebClient/` с исполняемым `SqlWebClient.exe`. Состав бандла
фиксирует `backend/sqlweb.spec` (issue #72), релизная сборка выполняется
автоматически (`.github/workflows/release.yml`, job «exe»); ее локальная
реплика - `build.bat` / `build.cmd`. Для сборки
без IDE служат скрипты `build.bat` и `build_exe.bat` (PyInstaller) и
`build_nuitka.cmd` (Nuitka) в корне репозитория - раздел 1.

## 1. Быстрая сборка одной командой (build.bat / build_exe.bat / build_nuitka.cmd)

Скрипты в корне репозитория собирают exe без IDE и без ручной подготовки
окружения. Изолированный venv `.venv-build` в корне создается сам из
найденного Python 3.11+ (`py -3`, иначе `python`, с проверкой версии):

```bat
build_exe.bat          :: PyInstaller: backend\dist\SqlWebClient\SqlWebClient.exe
build_exe.bat clean    :: удалить .venv-build и результаты сборки PyInstaller
build_nuitka.cmd       :: Nuitka standalone: backend\dist-nuitka\nuitka_main.dist\SqlWebClient.exe
build_nuitka.cmd clean
```

**build.bat** - пошаговая локальная реплика релизной job «exe» из
release.yml (v1.0.0-v1.0.2 собирались именно этим пайплайном). Те же
шесть шагов: Python 3.11+ (`py -3.11` - как `setup-python@v5` в CI,
затем `py -3`, затем `python`) -> изолированный venv `.venv-build`
(аналог свежего runner-окружения; переиспользуется между запусками,
`clean` пересоздает его как свежий runner) -> `pip install -r
backend/requirements.txt ibm_db pyinstaller` -> `pyinstaller
sqlweb.spec --noconfirm` -> копирование файлов рядом с exe ->
`Compress-Archive` в `SqlWebClient-<версия>-windows-x64.zip` в корне
репозитория. Единственное отличие от CI - источник версии архива:
CI берет номер из пуш-тега (`v1.0.3` -> `1.0.3`), локально тега нет -
берется первый аргумент скрипта или `app_version` из
`backend/app/core/config.py` (тот же, что отдает `GET /api/health`).

```bat
build.bat               :: exe + ZIP-архив релизного состава (версия = app_version)
build.bat 1.2.3         :: exe + ZIP с версией архива "1.2.3"
build.cmd               :: то же самое (обертка над build.bat - единая реализация)
build.bat clean         :: удалить .venv-build, каталоги сборки и zip-артефакты
```

Скрипты закрывают типовой сценарий, в котором сборка падала с «пакет
'apscheduler' не установлен в окружении сборки» при рассинхроне дисков:
`pyinstaller` запускался из глобального Python на C: (`C:\...\Python312`),
а `pip install` ставил пакеты в venv проекта на другом диске
(например `D:\Python\Client\Sql-web-client`) - «Requirement already
satisfied» относится к venv, а сборка идет по глобальному окружению.
build_exe.bat и build_nuitka.cmd никогда не полагаются на PATH и активные
venv: каждый вызов pip/python идет через `.venv-build\Scripts\python.exe`,
поэтому в сборку попадает ровно то окружение, куда скрипт поставил
`requirements.txt + pyinstaller + ibm_db` (для Nuitka - `+ nuitka`).

После сборки скрипт копирует рядом с exe тот же состав, что и
`release.yml`: `docs\schema.sql`, `frontend-dist\` (статика коммитится в
репозиторий), `config.ini.example`, `README.md`, `tools\` (нативный
экспорт .mdb). Если `backend\sqlweb.spec` в локальной копии устарел
(в нем нет проверки `ensure_packages`), скрипт напоминает сделать
`git pull` - сборка при этом все равно проходит на зависимостях из
шага 3.

**build_nuitka.cmd** собирает тот же сервер компилятором Nuitka
(standalone). Точка входа - `backend/nuitka_main.py`: это `run.py` плюс
регистрация клиентских библиотек Db2 из каталога сборки (аналог runtime
hook `pyi_rth_ibm_db.py`; при запуске исходником из backend файл ведет
себя как `run.py`). Первый запуск долгий (15-45 минут): Nuitka скачивает
C-компилятор (MinGW64) и компилирует Python в C; `--lto=no` заметно
сокращает время сборки ценой размера/скорости exe. Набор включаемых
пакетов зеркалирует `sqlweb.spec` (раздел 4). clidriver копируется в
dist из пакета `ibm_db` в `.venv-build`; регистрация в путях поиска DLL
происходит при старте exe. Повторные сборки быстрее за счет ccache.

## 2. Подготовка окружения (вручную)

Сборка требует **полный** набор runtime-зависимостей плюс PyInstaller.
Используйте чистую виртуальную среду, чтобы состав exe не зависел от
случайных пакетов системного Python (build_exe.bat делает это же
автоматически):

```powershell
python -m venv .venv-build
.venv-build\Scripts\activate
pip install -r backend/requirements.txt ibm_db pyinstaller
```

Обязательные пакеты (без них exe не запустится - приложение импортирует
их при старте: `app/main.py` -> планировщик APScheduler, авторизация
passlib/PyJWT, движки SQLAlchemy, config pydantic-settings):

- `fastapi`, `uvicorn`, `sqlalchemy`, `apscheduler`, `passlib`, `anyio`,
  `tzdata`, `pydantic`, `pydantic-settings`, `PyJWT` - все входят в
  `backend/requirements.txt`;

`backend/sqlweb.spec` проверяет их наличие до начала сборки. Если пакет
отсутствует, spec сначала **доустанавливает его сам** через pip
(`sys.executable -m pip install` - pyinstaller исполняет spec тем же
интерпретатором, которым запущен, поэтому установка попадает в то же
окружение); в логе это видно по строке

```
[sqlweb.spec] В окружении сборки отсутствуют пакеты: APScheduler.
Автоустановка через pip ...
```

Только если pip не удался (нет сети или доступа к PyPI), сборка прерывается
с понятной ошибкой вида

```
[sqlweb.spec] ОШИБКА СБОРКИ: пакет(ы) 'APScheduler' не установлен(ы) в
окружении сборки даже после автоустановки pip (нет сети или доступа к
PyPI?). Без них exe не запустится: приложение импортирует их при старте.
Установите вручную.
[sqlweb.spec] Полный набор зависимостей: pip install -r backend/requirements.txt
```

Автоустановка не трогает уже установленные пакеты (без `--upgrade`), так
что зафиксированные версии окружения не меняются.

Опциональные пакеты доустанавливаются так же; если установка не удалась,
spec печатает предупреждение в лог (сборка продолжается, соответствующая
функция будет недоступна в exe):

- `pymssql` (MSSQL), `access_parser` (.mdb/.accdb), `psutil` (монитор
  ресурсов), `websockets`/`httptools` (uvicorn[standard]),
  `python_multipart` (загрузка файлов) - входят в `requirements.txt`;
- `ibm_db` (IBM Db2) - в `requirements.txt` не входит и автоустановкой
  не ставится (пакет тянет ~84 МБ клиентских библиотек clidriver, для
  локальной дымовой сборки он обычно не нужен): для сборки с Db2
  установите его заранее, как в `release.yml`.

## 3. Сборка

```powershell
cd backend
pyinstaller sqlweb.spec --noconfirm
# результат: backend/dist/SqlWebClient/SqlWebClient.exe
```

Файлы рядом с exe (schema.sql и собранная статика фронтенда в spec не
входят; `release.yml` делает это автоматически):

```powershell
cd ..
Copy-Item docs\schema.sql backend\dist\SqlWebClient\docs\schema.sql
Copy-Item frontend\dist backend\dist\SqlWebClient\frontend-dist -Recurse
Copy-Item backend\config.ini.example backend\dist\SqlWebClient\config.ini.example
```

Каталог `tools/` копируется release.yml рядом с exe (нативный экспорт .mdb).

## 4. Что кладет spec в бандл

| Что | Как | Кому |
| --- | --- | --- |
| `uvicorn`, `sqlalchemy`, `apscheduler`, `passlib`, `anyio`, `tzdata` целиком (модули + данные) | `collect_all` | динамические импорты (диалекты SQLAlchemy, циклы событий uvicorn), часовые пояса zoneinfo |
| `app.*` | `collect_submodules` + явные hidden imports (`app.main`, `app.api`, `app.db.adapters`) | запуск через `uvicorn.run("app.main:app")` |
| лениво импортируемые драйверы: `pymssql`, `access_parser`, `psutil`, `websockets`, `httptools`, `python_multipart` (+ алиас `multipart`) | явные hidden imports | импорты внутри функций статический анализ видит не всегда |
| `clidriver/` (клиентские библиотеки Db2, ~84 МБ) и `certs/` | вручную из каталога пакета `ibm_db` | драйвер Db2 (Этап 23) |
| `python3.dll` + `vcruntime140.dll`/`vcruntime140_1.dll` (Windows) | явно из `sys.base_prefix` + пост-проверка `a.binaries` | ABI3-расширения (`_rust.pyd` cryptography 51, `_bcrypt.pyd` bcrypt) линкуются против стаба PEP-384 `python3.dll` - это НЕ системная DLL, без нее в exe `DLL load failed while importing _rust` (раздел 7) |
| `ibm_db_otel` | явный hidden import | OTEL-контекст соединений: C-расширение импортирует его динамически через `PyImport_ImportModule` при `ibm_db.connect` - без него подключение к Db2 в exe падает с `No module named 'ibm_db_otel'` |
| `pyi_rth_ibm_db.py` (runtime hook) | `runtime_hooks` | в обычном Python путь к `clidriver/bin` регистрирует `_ibm_db_register_dll.py` через `.pth`-файл `ibm_db_dll.pth` из комплекта ibm_db (>= 3.4); в exe `.pth` не выполняется, поэтому hook повторяет регистрацию: `os.add_dll_directory(clidriver/bin)` + PATH (Windows), LD_LIBRARY_PATH (Linux) - без него загрузка `DB2CLI64.dll` падает с WinError 126 |

## 5. Предупреждения в логе сборки

**Нормальные** (ожидаемы, на работу exe не влияют):

- `WARNING: Hidden import "pysqlite2" not found!`,
  `WARNING: Hidden import "MySQLdb" not found!` - зондирование диалектов
  SQLAlchemy (приложение использует PyMySQL/pymssql/sqlite3);
- `WARNING: Failed to collect submodules for 'sqlalchemy.ext.asyncio'`
  (нет greenlet) - асинхронный SQLAlchemy приложением не используется;
- платформенные `missing module` в `warn-sqlweb.txt` (user32, ole32 и
  т.п. - системные библиотеки Windows).

**Ненормальные**:

- предупреждения `collect_data_files/collect_dynamic_libs - skipping
  ... as it is not a package` для `apscheduler`/`passlib`/`ibm_db` из
  старых сборок означали: PyInstaller не различает «пакета нет» и «это
  top-level модуль». В spec это устранено - вместо них печатается
  `[sqlweb.spec] ПРЕДУПРЕЖДЕНИЕ/ОШИБКА СБОРКИ` с именем пакета и
  назначением. Если видите `ОШИБКА СБОРКИ` - установите пакет и
  пересоберите; exe без обязательных пакетов не запускается вовсе.

## 6. Дым-тест собранного exe

1. Запустите `dist/SqlWebClient/SqlWebClient.exe` - создаются `config.ini`
   и `data/` рядом с exe, сервер на порту из config.ini (по умолчанию 8000).
2. `GET /api/health` -> `{"status":"ok",...}`.
3. `POST /api/auth/login` (`{"login":"admin","password":"admin"}`) -> JWT -
   passlib/bcrypt и PyJWT работают.
4. В логе: `Планировщик запущен` (apscheduler + tzdata), `psutil=True`.
5. Проверка Db2 (если ibm_db был установлен): страница «Подключения» -
   «Проверить связь» к любому Db2-серверу. Драйверные ошибки
   (`SQL30082N`, `SQL30081N`) означают, что клиентские библиотеки
   работают - ошибка сети/учетных данных, а не сборки. Раньше на этом
   месте было `No module named 'ibm_db_otel'` или падение загрузки DLL.

## 7. Частые ошибки сборки

| Ошибка | Причина | Решение |
| --- | --- | --- |
| exe стартует и сразу падает: `ImportError: DLL load failed while importing _rust: Не найден указанный модуль` | ABI3-стаб `python3.dll` (PEP-384) не попал в бандл: расширения cryptography (`_rust.pyd`) и bcrypt (`_bcrypt.pyd`) линкуются против него. Сборка exe при этом проходит успешно, падение - при старте до поднятия порта | обновите репозиторий (`git pull`) и пересоберите `build_exe.bat`: spec укладывает стаб и CRT-рантайм из `sys.base_prefix` явно и прерывает сборку, если DLL не собралась (2026-12-15) |
| `ОШИБКА СБОРКИ: пакет 'X' не установлен`, хотя `pip install X` отвечает «Requirement already satisfied» | pyinstaller и pip работают в разных окружениях: venv проекта на другом диске (например D:), а pyinstaller запускается из глобального Python на C: | собирайте через `build_exe.bat` из корня репозитория - он ставит зависимости в изолированный `.venv-build` и запускает PyInstaller только через `.venv-build\Scripts\python.exe` (раздел 1) |
| `ОШИБКА СБОРКИ: пакет 'X' не установлен` | неполный набор зависимостей (например, ставили пакеты вручную, а не из requirements.txt) | `pip install -r backend/requirements.txt` (или просто `build_exe.bat` - раздел 1) |
| `ПРЕДУПРЕЖДЕНИЕ: пакет 'ibm_db' не установлен` | драйвер Db2 не ставили - это опция | `pip install ibm_db`, если нужен Db2 в exe |
| `нет каталога clidriver` | поврежденная установка ibm_db | `pip install --force-reinstall ibm_db` |
| exe не стартует, в логе `ModuleNotFoundError` | собирали не из чистого окружения / вручную удаляли пакеты | пересоберите по разделам 1-2 |
