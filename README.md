# Sql-web-client

Клиент-серверное приложение для работы с базами данных MySQL, Microsoft SQL Server, SQLite, IBM Db2, файлами .dbf и .mdt (dBase/FoxPro/dBase IV) и .mdb (Microsoft Access).

Веб-сервер - Python (FastAPI, gunicorn/uvicorn): он раздает REST API, WebSocket и собранную статику фронтенда. Веб-интерфейс - JavaScript (React). Несколько клиентов работают с сервером через браузер. Сервер рассчитан на длительную круглосуточную работу без перезапусков.

[![CI](https://github.com/ShadoVolf/Sql-web-client/actions/workflows/ci.yml/badge.svg)](https://github.com/ShadoVolf/Sql-web-client/actions/workflows/ci.yml)

## Возможности

- подключения: MySQL, MSSQL, SQLite, IBM Db2, файлы/папки .dbf и .mdt (dBase/FoxPro/dBase IV), файлы/папки .mdb (Microsoft Access) - все активны одновременно
- страница «Настройки»: управление подключениями через интерфейс - добавление, изменение, удаление, проверка связи; серверных СУБД каждого типа может быть несколько; раздел Rocket.Chat - уведомления об ошибках по типам (включается в настройках, по умолчанию выключено)
- SQLite - файл или папка (каждый файл папки - отдельная база в дереве); DBF и Access - файл или папка
- синхронизация таблиц между любыми подключениями: полная замена, дополнение по индексу, добавление недостающих строк, отслеживание изменений; мультивыбор таблиц с пакетным созданием задач и автовыбором приемника по совпадению имени базы и таблицы; автосоздание колонок, преобразование типов, dry run, детальный журнал
- остановка синхронизации в процессе (кнопка «Остановить», статус stopped) и галочка «Остановить при ошибке» (прерывает прогон на первой ошибке строки)
- перекрестная синхронизация MSSQL ↔ MySQL на отдельной вкладке: статусы таблиц по числу строк, дозаливка новых строк, полная перезаливка, upsert, двустороннее слияние lot_rk только для пары LotRK ↔ ИзвещенияЗаказыНомераИзделий (перенос LotsRKSyncRun.java, обогащение из «Извещение», контрольная таблица synctablesrq), живой лог и журнал прогонов (перенос логики Admin/DB/Sync из Java-проекта Main); запуск по расписанию - тип задания cross_sync в планировщике; сопоставление полей по логике SyncLots.java (позиционное слияние, карта LotsFields, map-таблица с полями в одной из баз), см. docs/cross-sync.md
- монитор ресурсов сервера: CPU, память, диск, процесс с историей и графиками (как в RoketBot, см. docs/resource-monitor.md)
- очистка журналов через интерфейс: операции, ошибки, входы (опционально до даты), журнал прогонов синхронизации
- тёмная тема интерфейса по умолчанию, переключается на светлую кнопкой в шапке или на странице «Настройки» (выбор сохраняется в браузере)
- режим просмотра и редактирования таблиц без SQL (грид AG Grid: пагинация, сортировка, фильтры, быстрый фильтр таблиц по части имени, пакетное сохранение в транзакции, экспорт CSV)
- режим SQL-запросов и сценариев (CodeMirror 6, разделители `;` и `GO`, отмена запроса, план EXPLAIN, история, экспорт CSV/XLSX)
- файловые источники: .dbf и .mdt (аналог dBase IV) с выбором кодировки (cp866/cp1251) и редактированием; выбор папки или файла на сервере через встроенный обозреватель файловой системы; загрузка .mdt/.dbf файла с компьютера; имя подключения к MDT-файлу подставляется автоматически по имени файла (редактируется оператором), при дубликате добавляется числовой индекс - «файл (2)»; в SQL-запросах можно писать и `"имя таблицы"`, и с префиксом псевдобазы - `dbf."имя таблицы"`; .mdb - чтение через mdbtools (Linux), полный доступ через драйвер Access (Windows), импорт в staging SQLite
- задания по расписанию: однократно по дате и времени, cron, интервалы; журнал запусков, ручной запуск, восстановление после перезапуска
- мост «Файл ↔ БД» на отдельной вкладке: запись открытого файла (.dbf/.mdt/staging) в таблицу MySQL (пакетами, в одной транзакции, с автосозданием таблицы и режимами «заменить»/«дописать») и обратная выгрузка таблицы MySQL в новый .dbf на сервере (каталог bridge_dir) с автоматическим dbf-подключением к результату; живой лог прогона (WebSocket bridge_log) и журнал прогонов bridge_runs - оба с очисткой (выполняющиеся прогоны сохраняются); паттерны перенесены из Main/servlets/SyncFiles (MdtWrite, CSVWrite, DBFWrite)
- живой лог процессов синхронизации: отдельная вкладка с под-вкладками на каждую задачу, строки в реальном времени (WebSocket + инкрементальный REST), фазы прогона, фильтры уровней, поиск, экспорт .log (см. docs/sync-live-log.md)
- авторизация: JWT-сессии с обновлением, роли admin/editor/viewer, журнал входов; пароли подключений зашифрованы (Fernet)
- журнал всех операций, синхронизаций, статусов серверов и времени доступа к БД; отдельный журнал ошибок; дашборд с метриками; ротация журналов и контроль размера служебной БД
- REST API с автоматической OpenAPI-документацией, WebSocket-события

## Архитектура

```
Клиент 1 (браузер) ---\
Клиент 2 (браузер) ----+--> HTTP/HTTPS --> Python-сервер: gunicorn/uvicorn + FastAPI --> пул соединений --> MySQL
Клиент N (браузер) ---/                    (воркеры Uvicorn, StaticFiles)                            --> MSSQL
                                                                                                    --> SQLite
                                                                                                    --> IBM Db2
                                                                                                    --> staging SQLite (для .mdb и .dbf)
                                            +--> планировщик APScheduler (задания, синхронизации)
                                            +--> служебная БД SQLite (пользователи, подключения, задания, журналы, метрики)
```

Принципы:

- веб-сервер один и он на Python: FastAPI раздает REST API, WebSocket (`/ws`) и собранную статику фронтенда; nginx и Node.js не нужны ни в рантайме, ни для установки - собранная статика (frontend/dist) входит в состав репозитория, Node.js требуется только при разработке самого UI;
- сервер держит все подключения к источникам данных, клиенты к БД напрямую не обращаются; единый интерфейс адаптера для каждого типа источника;
- состояние воркеров не хранится в памяти: все состояние - в служебной БД SQLite (`data/sqlweb.db`) и целевых СУБД, поэтому перезапуск воркера или всего сервера ничего не теряет;
- gunicorn с воркерами UvicornWorker: сбой одного воркера не останавливает сервер, плановая перезагрузка воркеров защищает от утечек памяти; Docker с политикой `restart: unless-stopped`;
- все действия проходят через слой журналирования и метрик; изменения данных - в транзакциях.

## Установка

### Вариант 1. Docker (рекомендуется)

Требуется только Docker (docker compose v2). Образ собирается из репозитория:

```bash
git clone https://github.com/ShadoVolf/Sql-web-client.git
cd Sql-web-client
docker compose up -d --build
# веб-интерфейс: http://localhost:8000
```

Единый контейнер: собранная статика фронтенда (frontend/dist) копируется из репозитория как есть, поэтому образ собирается без Node.js; в контейнере работает только Python-сервер, который раздает и API, и фронтенд. Служебная БД и файлы хранятся в томе `server-data` (`/srv/data` в контейнере). Тестовые СУБД для интеграционных проверок поднимаются профилем: `docker compose --profile integration up -d mysql mssql db2`.

Для работы с .mdb в Linux-контейнер включен пакет mdbtools (только чтение).

### Вариант 2. Без Docker (Python 3.11+)

Нужен только Python - Node.js не требуется: собранный web-интерфейс
(frontend/dist) входит в состав репозитория и стартует вместе с сервером.

```bash
git clone https://github.com/ShadoVolf/Sql-web-client.git
cd Sql-web-client

# 1. Зависимости сервера
python -m venv .venv
source .venv/bin/activate            # Windows: .venv\Scripts\activate
pip install -r backend/requirements.txt

# 2. Запуск (web-интерфейс доступен сразу: frontend/dist из репозитория)
cd backend
python run.py
# веб-интерфейс: http://localhost:8000
```

Файлы Microsoft Access (.mdb/.accdb/.qcc/.run) читаются без каких-либо внешних
инструментов: пакет access-parser входит в requirements.txt (Этап 16).
Драйверы для остальных СУБД ставятся по потребности (в `requirements.txt` они
закомментированы): MSSQL - `pip install pyodbc` и [Microsoft ODBC Driver 18](https://learn.microsoft.com/sql/connect/odbc/download-odbc-driver-for-sql-server); IBM Db2 - `pip install ibm_db` и клиентские библиотеки. Без них остальные источники работают, а подключение соответствующего типа вернет понятную ошибку драйвера.

### Вариант 3. exe (PyInstaller, Windows)

Сборка выполняется командой из `.github/workflows/release.yml` (job «exe»,
без Node.js) либо вручную на Windows:

```powershell
pip install -r backend/requirements.txt pyodbc ibm_db pyinstaller
cd backend && pyinstaller sqlweb.spec
Copy-Item ..\frontend\dist dist\SqlWebClient\frontend-dist -Recurse
# dist/SqlWebClient/SqlWebClient.exe; config.ini и data/ создаются рядом с exe при первом запуске
```

Статика фронтенда ищется рядом с exe в каталоге `frontend-dist`
(backend/sqlweb.spec ее не включает - скопируйте frontend/dist из репозитория,
как в примере выше; release.yml делает это автоматически).

## Запуск

Web-интерфейс стартует вместе с сервером: собранная статика (frontend/dist)
входит в состав репозитория, поэтому для установки и запуска нужен только
Python. Node.js требуется исключительно для разработки UI (npm run build /
npm run dev).

### Без параметров командной строки (P5.12)

```bash
python run.py        # или SqlWebClient.exe
```

Все настройки читаются из config.ini в директории исполняемого файла (для
exe - рядом с exe); при первом запуске файл создается со значениями по
умолчанию. Пример настроек: backend/config.ini.example.

### gunicorn (Linux/Docker, несколько воркеров)

```bash
cd backend && gunicorn
```

Приложение и адрес заданы в gunicorn.conf.py (wsgi_app), аргументы командной
строки не нужны.

### Разработка фронтенда

```bash
cd frontend && npm install && npm run dev
```

Vite (порт 5173) проксирует /api и /ws на localhost:8000. После изменения UI
пересоберите статику и закоммитьте ее, чтобы сервер продолжал раздавать
актуальный интерфейс без Node.js: `npm run build`, затем включите обновленный
frontend/dist в коммит.

## Настройка: config.ini и .env

Приоритет параметров: **переменные окружения -> config.ini -> .env -> значения по умолчанию**.

config.ini создается автоматически при первом запуске (секции `[server]`,
`[database]`, `[security]`, `[pool]`, `[queries]`, `[files]`, `[monitor]`,
`[scheduler]`, `[logs]` - полный пример с комментариями в
[backend/config.ini.example](backend/config.ini.example)).

Файл .env (пример - [backend/.env.example](backend/.env.example)) удобен для
Docker и CI; основные переменные:

| Переменная | Назначение | По умолчанию |
|---|---|---|
| `APP_ENV` | окружение (production требует смены стандартных ключей) | development |
| `HOST`, `PORT` | адрес и порт сервера | 0.0.0.0, 8000 |
| `DATABASE_PATH` | файл служебной БД SQLite | ./data/sqlweb.db |
| `SECRET_KEY` | ключ подписи JWT-сессий | change-me-jwt (сменить!) |
| `FERNET_KEY` | ключ шифрования паролей подключений | change-me-fernet (сменить!) |
| `ADMIN_INITIAL_PASSWORD` | пароль admin при первом старте | admin |
| `AUTH_REQUIRED` | проверка JWT на /api (отключать только в разработке) | true |
| `SCHEDULER_TIMEZONE` | часовой пояс расписаний | Europe/Moscow |
| `QUERY_MAX_ROWS`, `QUERY_MAX_TIMEOUT_MS` | защита от тяжелых запросов | 5000, 120000 |
| `STAGING_DIR`, `UPLOAD_DIR` | каталоги файловых источников | ./data/staging, ./data/uploads |
| `LOGS_RETENTION_MONTHS`, `LOGS_MAX_DB_SIZE_MB` | ротация журналов, лимит размера служебной БД | 6, 500 |

Ключи безопасности сгенерируйте командами:

```bash
python -c "import secrets; print(secrets.token_urlsafe(64))"                                        # SECRET_KEY
python -c "from cryptography.fernet import Fernet; print(Fernet.generate_key().decode())"           # FERNET_KEY
```

HTTPS: пути к сертификату и ключу PEM задаются в config.ini (`ssl_certfile`,
`ssl_keyfile`) - сервер обслуживает TLS сам; без них TLS-терминацию выполняет
reverse proxy (см. [docs/security.md](docs/security.md)).

## Первые шаги

1. Откройте `http://localhost:8000`, войдите `admin` / `admin` (пароль из
   `admin_initial_password`), смените пароль (`POST /api/auth/password`).
2. Зайдите в меню **«Настройки»** и добавьте подключения к вашим СУБД (можно
   несколько серверов каждого типа) или файловым источникам - там же нажмите
   «Проверить связь». Файлы .mdb можно и загрузить через браузер на странице
   «Файлы».
3. Дальше - [docs/user-guide.md](docs/user-guide.md): все режимы по шагам.

## Документация

| Документ | Содержание |
|---|---|
| [docs/user-guide.md](docs/user-guide.md) | руководство пользователя: все режимы работы |
| [docs/upgrade.md](docs/upgrade.md) | обновление версий, резервное копирование служебной БД, восстановление |
| [docs/security.md](docs/security.md) | безопасность: ключи, JWT, HTTPS, роли |
| [docs/testing.md](docs/testing.md) | тесты: юнит, интеграционные, нагрузочные, stability, soak |
| [docs/schema.sql](docs/schema.sql) | DDL служебных таблиц |
| [PLAN.md](PLAN.md) | план разработки и отметки выполнения |
| [CHANGELOG.md](CHANGELOG.md) | история изменений по версиям |

OpenAPI-документация REST API генерируется автоматически из кода (FastAPI, P10.3):

- Swagger UI: `http://localhost:8000/docs`
- ReDoc: `http://localhost:8000/redoc`
- OpenAPI-схема: `http://localhost:8000/openapi.json`

## Статус

**Релиз 1.1.0** (2026-12-10): к релизу 1.0 добавлены страница «Настройки»
(управление подключениями всех типов через интерфейс), режимы «файл или
папка» для SQLite, DBF и Access, тёмная тема с переключателем. Все этапы
плана (0-11) выполнены, тесты в CI, юнит-покрытие пакета app выше 85%.

**Релиз 1.0.0** (2026-12-09): все этапы плана (0-10) выполнены, критерии этапов
закрыты - тесты в CI (покрытие пакета app 86%, гейт 70%), нагрузочные и
stability-тесты пройдены, релиз собран и документирован.

## Технологии

Backend: Python 3.11+, FastAPI, gunicorn + UvicornWorker, uvicorn (run.py), SQLAlchemy, PyMySQL, pyodbc, ibm_db, dbf, access-parser, mdbtools, APScheduler

Frontend: React 18, Vite (только сборка и разработка), AG Grid, CodeMirror 6

Инфраструктура: Docker, docker-compose, GitHub Actions

## Работа с планом

1. Пункт выполнен: [ ] -> [x] в PLAN.md, отметка в issue этапа, коммит "P<номер> done: описание".
2. Этап закрыт: все пункты отмечены, критерии готовности выполнены.
