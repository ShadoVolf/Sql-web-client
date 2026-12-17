-- Sql-web-client: служебная база данных (SQLite sqlweb.db).
-- Таблицы создаются автоматически при первом старте сервера (P0.7).
-- Именование и состав полей: раздел 5 PLAN.md.

PRAGMA journal_mode = WAL;
PRAGMA foreign_keys = ON;

-- Пользователи и роли
CREATE TABLE IF NOT EXISTS users (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    login         TEXT    NOT NULL UNIQUE,
    password_hash TEXT    NOT NULL,
    role          TEXT    NOT NULL DEFAULT 'viewer'
                  CHECK (role IN ('admin', 'editor', 'viewer')),
    disabled      INTEGER NOT NULL DEFAULT 0,
    created_at    TEXT    NOT NULL DEFAULT (datetime('now'))
);

-- Источники данных
CREATE TABLE IF NOT EXISTS connections (
    id                 INTEGER PRIMARY KEY AUTOINCREMENT,
    name               TEXT    NOT NULL UNIQUE,
    kind               TEXT    NOT NULL
                       CHECK (kind IN ('mysql', 'mssql', 'sqlite', 'db2', 'mdb', 'dbf')),
    params             TEXT    NOT NULL DEFAULT '{}',  -- JSON с параметрами подключения
    encrypted_password TEXT,                            -- Fernet (P1.9)
    read_only          INTEGER NOT NULL DEFAULT 0,
    min_role           TEXT    NOT NULL DEFAULT 'viewer'
                       CHECK (min_role IN ('viewer', 'editor', 'admin')),  -- видимость по ролям (P8.6)
    created_at         TEXT    NOT NULL DEFAULT (datetime('now')),
    updated_at         TEXT    NOT NULL DEFAULT (datetime('now'))
);

-- Журнал всех операций
CREATE TABLE IF NOT EXISTS operation_log (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    ts            TEXT    NOT NULL DEFAULT (datetime('now')),
    user          TEXT,
    connection_id INTEGER REFERENCES connections (id) ON DELETE SET NULL,
    action        TEXT    NOT NULL,
    object        TEXT,
    details       TEXT,
    rows_affected INTEGER,
    duration_ms   INTEGER,
    status        TEXT    NOT NULL DEFAULT 'ok' CHECK (status IN ('ok', 'error'))
);

-- Журнал ошибок (отдельная таблица)
CREATE TABLE IF NOT EXISTS error_log (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    ts            TEXT    NOT NULL DEFAULT (datetime('now')),
    user          TEXT,
    connection_id INTEGER REFERENCES connections (id) ON DELETE SET NULL,
    source        TEXT    NOT NULL,
    error_code    TEXT,
    message       TEXT    NOT NULL,
    stack         TEXT,
    context       TEXT
);

-- История SQL-запросов
CREATE TABLE IF NOT EXISTS query_history (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    ts            TEXT    NOT NULL DEFAULT (datetime('now')),
    user          TEXT,
    connection_id INTEGER REFERENCES connections (id) ON DELETE SET NULL,
    sql_text      TEXT    NOT NULL,
    duration_ms   INTEGER,
    row_count     INTEGER,
    status        TEXT    NOT NULL DEFAULT 'ok' CHECK (status IN ('ok', 'error', 'cancelled'))
);

-- Задания по расписанию
CREATE TABLE IF NOT EXISTS jobs (
    id             INTEGER PRIMARY KEY AUTOINCREMENT,
    name           TEXT    NOT NULL UNIQUE,
    enabled        INTEGER NOT NULL DEFAULT 1,
    type           TEXT    NOT NULL CHECK (type IN ('query', 'script', 'sync', 'cross_sync', 'file_archive')),  -- file_archive: архивация файлов установок (Transat_Archive)
    connection_id  INTEGER REFERENCES connections (id) ON DELETE CASCADE,
    payload        TEXT    NOT NULL DEFAULT '{}',  -- JSON: текст запроса или сценария, параметры синхронизации/архивации
    schedule_type  TEXT    NOT NULL CHECK (schedule_type IN ('once', 'cron', 'interval')),
    schedule_value TEXT    NOT NULL,               -- дата-время, cron-выражение или интервал в секундах
    next_run       TEXT,
    created_at     TEXT    NOT NULL DEFAULT (datetime('now'))
);

-- Запуски заданий
CREATE TABLE IF NOT EXISTS job_runs (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    job_id      INTEGER NOT NULL REFERENCES jobs (id) ON DELETE CASCADE,
    started_at  TEXT    NOT NULL DEFAULT (datetime('now')),
    finished_at TEXT,
    status      TEXT    NOT NULL DEFAULT 'running'
                CHECK (status IN ('running', 'ok', 'error', 'cancelled')),
    message     TEXT,
    stats       TEXT
);

-- События для WebSocket-рассылки (P5.9): публикует любой воркер,
-- каждый воркер рассылает своим клиентам
CREATE TABLE IF NOT EXISTS ws_events (
    id      INTEGER PRIMARY KEY AUTOINCREMENT,
    ts      TEXT    NOT NULL DEFAULT (datetime('now')),
    payload TEXT    NOT NULL   -- JSON события
);

-- Настройки синхронизаций
CREATE TABLE IF NOT EXISTS sync_tasks (
    id                INTEGER PRIMARY KEY AUTOINCREMENT,
    name              TEXT    NOT NULL UNIQUE,
    source            TEXT    NOT NULL,  -- JSON: {"connection_id", "database", "table"}
    target            TEXT    NOT NULL,  -- JSON того же формата, что source
    mode              TEXT    NOT NULL
                      CHECK (mode IN ('replace', 'upsert', 'insert_missing', 'track_changes')),
    key_columns       TEXT    NOT NULL DEFAULT '[]',  -- JSON: ключевые колонки источника
    column_map        TEXT    NOT NULL DEFAULT '{}',  -- JSON: карта колонок источник -> приемник
    auto_add_columns  INTEGER NOT NULL DEFAULT 1,
    options           TEXT    NOT NULL DEFAULT '{}',  -- JSON: batch_size, change_detection, mod_column (P6.1)
    enabled           INTEGER NOT NULL DEFAULT 1,
    created_at        TEXT    NOT NULL DEFAULT (datetime('now'))
);

-- Прогоны синхронизаций
CREATE TABLE IF NOT EXISTS sync_runs (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    sync_task_id  INTEGER NOT NULL REFERENCES sync_tasks (id) ON DELETE CASCADE,
    started_at    TEXT    NOT NULL DEFAULT (datetime('now')),
    finished_at   TEXT,
    mode          TEXT    NOT NULL,
    status        TEXT    NOT NULL DEFAULT 'running'
                  CHECK (status IN ('running', 'ok', 'error', 'dry_run', 'stopped')),
    message       TEXT,                              -- итоговая сводка прогона
    stats         TEXT
);

-- Детали прогона синхронизации, по строкам
CREATE TABLE IF NOT EXISTS sync_details (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    sync_run_id INTEGER NOT NULL REFERENCES sync_runs (id) ON DELETE CASCADE,
    ts          TEXT    NOT NULL DEFAULT (datetime('now')),
    level       TEXT    NOT NULL DEFAULT 'info' CHECK (level IN ('info', 'warning', 'error')),
    row_key     TEXT,
    action      TEXT,
    message     TEXT
);

-- Прогоны перекрестной синхронизации MSSQL <-> MySQL (Этап 12)
CREATE TABLE IF NOT EXISTS cross_sync_runs (
    id                   INTEGER PRIMARY KEY AUTOINCREMENT,
    started_at           TEXT    NOT NULL DEFAULT (datetime('now')),
    finished_at          TEXT,
    mode                 TEXT    NOT NULL,
    source_connection_id INTEGER REFERENCES connections (id) ON DELETE SET NULL,
    target_connection_id INTEGER REFERENCES connections (id) ON DELETE SET NULL,
    source_table         TEXT,
    target_table         TEXT,
    user                 TEXT,
    status               TEXT    NOT NULL DEFAULT 'running'
                         CHECK (status IN ('running', 'ok', 'error', 'stopped')),
    message              TEXT,
    stats                TEXT
);

-- Прогоны моста «файл <-> БД» (Этап 18): запись открытого файла в MySQL и
-- обратное преобразование таблицы БД в файл. Живой лог хранится в буфере
-- воркера + ws_events; история прогонов - здесь (журнал, с очисткой).
CREATE TABLE IF NOT EXISTS bridge_runs (
    id               INTEGER PRIMARY KEY AUTOINCREMENT,
    direction        TEXT    NOT NULL CHECK (direction IN ('file_to_db', 'db_to_file')),
    mode             TEXT    NOT NULL CHECK (mode IN ('replace', 'append')),
    file_connection_id INTEGER REFERENCES connections (id) ON DELETE SET NULL,
    db_connection_id   INTEGER REFERENCES connections (id) ON DELETE SET NULL,
    file_table        TEXT,
    db_table          TEXT,
    file_path         TEXT,
    output_path       TEXT,
    user              TEXT,
    started_at        TEXT    NOT NULL DEFAULT (datetime('now')),
    finished_at       TEXT,
    status            TEXT    NOT NULL DEFAULT 'running'
                       CHECK (status IN ('running', 'ok', 'error', 'stopped')),
    message           TEXT,
    stats             TEXT
);

CREATE INDEX IF NOT EXISTS idx_bridge_runs_status  ON bridge_runs (status);
CREATE INDEX IF NOT EXISTS idx_bridge_runs_started ON bridge_runs (started_at);

-- Прогоны драйверной записи файлов установок (Этап 19): KH7700/TTS100/W2200/
-- Saunders по логике Main/servlets/SyncFiles. Живой лог - буфер воркера +
-- ws_events; история прогонов - здесь (журнал, с очисткой).
CREATE TABLE IF NOT EXISTS driver_runs (
    id                 INTEGER PRIMARY KEY AUTOINCREMENT,
    driver             TEXT    NOT NULL CHECK (driver IN ('kh7700', 'tts100', 'w2200', 'saunders')),
    file_connection_id INTEGER REFERENCES connections (id) ON DELETE SET NULL,
    db_connection_id   INTEGER REFERENCES connections (id) ON DELETE SET NULL,
    file_table         TEXT,
    user               TEXT,
    started_at         TEXT    NOT NULL DEFAULT (datetime('now')),
    finished_at        TEXT,
    status             TEXT    NOT NULL DEFAULT 'running'
                       CHECK (status IN ('running', 'ok', 'error', 'stopped')),
    message            TEXT,
    stats              TEXT
);

CREATE INDEX IF NOT EXISTS idx_driver_runs_status  ON driver_runs (status);
CREATE INDEX IF NOT EXISTS idx_driver_runs_started ON driver_runs (started_at);

-- Настройки приложения, изменяемые из веб-интерфейса (Этап 12):
-- интеграция с Rocket.Chat и другие ключи alerts.*
CREATE TABLE IF NOT EXISTS app_settings (
    key   TEXT PRIMARY KEY,
    value TEXT NOT NULL
);

-- Серверы приложений (HTTP) - источники zip-архивов файлов измерений
-- (задача 17, по образцу ArchiveFiles.jsp проекта Main): адрес сервера
-- используется как префикс ссылок <base_url>/<Path>/<имя-до-точки>.zip,
-- без Path - <base_url>/Archive/<установка>/<имя-до-точки>.zip (задача 22)
CREATE TABLE IF NOT EXISTS http_servers (
    id               INTEGER PRIMARY KEY AUTOINCREMENT,
    name             TEXT    NOT NULL UNIQUE,
    base_url         TEXT    NOT NULL,          -- http(s)://host[:port]/[путь]
    encrypted_token  TEXT,                      -- Fernet, опционально (Bearer)
    timeout_seconds  REAL    NOT NULL DEFAULT 10,
    created_at       TEXT    NOT NULL DEFAULT (datetime('now')),
    updated_at       TEXT    NOT NULL DEFAULT (datetime('now'))
);

-- Статусы серверов БД (фоновый ping, P1.8)
CREATE TABLE IF NOT EXISTS server_status (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    connection_id INTEGER NOT NULL REFERENCES connections (id) ON DELETE CASCADE,
    checked_at    TEXT    NOT NULL DEFAULT (datetime('now')),
    status        TEXT    NOT NULL CHECK (status IN ('up', 'down')),
    latency_ms    INTEGER,
    error         TEXT
);

-- Время доступа к БД (метрики, P1.7)
CREATE TABLE IF NOT EXISTS access_metrics (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    connection_id INTEGER REFERENCES connections (id) ON DELETE SET NULL,
    ts            TEXT    NOT NULL DEFAULT (datetime('now')),
    operation     TEXT    NOT NULL,
    latency_ms    INTEGER NOT NULL
);

-- Индексы на ts, connection_id, user во всех таблицах журналов
CREATE INDEX IF NOT EXISTS idx_operation_log_ts          ON operation_log (ts);
CREATE INDEX IF NOT EXISTS idx_operation_log_connection  ON operation_log (connection_id);
CREATE INDEX IF NOT EXISTS idx_operation_log_user        ON operation_log (user);
CREATE INDEX IF NOT EXISTS idx_error_log_ts              ON error_log (ts);
CREATE INDEX IF NOT EXISTS idx_error_log_connection      ON error_log (connection_id);
CREATE INDEX IF NOT EXISTS idx_error_log_user            ON error_log (user);
CREATE INDEX IF NOT EXISTS idx_query_history_ts         ON query_history (ts);
CREATE INDEX IF NOT EXISTS idx_query_history_connection  ON query_history (connection_id);
CREATE INDEX IF NOT EXISTS idx_query_history_user        ON query_history (user);
CREATE INDEX IF NOT EXISTS idx_jobs_next_run             ON jobs (next_run);
CREATE INDEX IF NOT EXISTS idx_job_runs_job              ON job_runs (job_id);
CREATE INDEX IF NOT EXISTS idx_job_runs_started          ON job_runs (started_at);
CREATE INDEX IF NOT EXISTS idx_ws_events_id              ON ws_events (id);
CREATE INDEX IF NOT EXISTS idx_sync_runs_task            ON sync_runs (sync_task_id);
CREATE INDEX IF NOT EXISTS idx_sync_details_run          ON sync_details (sync_run_id);
CREATE INDEX IF NOT EXISTS idx_sync_details_ts           ON sync_details (ts);
CREATE INDEX IF NOT EXISTS idx_cross_sync_runs_status    ON cross_sync_runs (status);
CREATE INDEX IF NOT EXISTS idx_cross_sync_runs_started   ON cross_sync_runs (started_at);
CREATE INDEX IF NOT EXISTS idx_server_status_connection  ON server_status (connection_id);
CREATE INDEX IF NOT EXISTS idx_server_status_checked     ON server_status (checked_at);
CREATE INDEX IF NOT EXISTS idx_access_metrics_connection ON access_metrics (connection_id);
CREATE INDEX IF NOT EXISTS idx_access_metrics_ts         ON access_metrics (ts);

-- JWT-сессии: refresh-токены хранятся хэшем и отзываются при выходе (P8.1)
CREATE TABLE IF NOT EXISTS auth_sessions (
    id           INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id      INTEGER NOT NULL REFERENCES users (id) ON DELETE CASCADE,
    refresh_hash TEXT    NOT NULL,
    created_at   TEXT    NOT NULL DEFAULT (datetime('now')),
    expires_at   TEXT    NOT NULL,
    revoked_at   TEXT
);

-- Журнал входов: кто, когда, откуда, событие входа/выхода (P8.7)
CREATE TABLE IF NOT EXISTS login_log (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    ts         TEXT    NOT NULL DEFAULT (datetime('now')),
    user       TEXT,
    event      TEXT    NOT NULL CHECK (event IN ('login', 'logout', 'refresh', 'login_failed')),
    ip         TEXT,
    user_agent TEXT,
    details    TEXT
);

CREATE INDEX IF NOT EXISTS idx_auth_sessions_user    ON auth_sessions (user_id);
CREATE INDEX IF NOT EXISTS idx_auth_sessions_hash    ON auth_sessions (refresh_hash);
CREATE INDEX IF NOT EXISTS idx_login_log_ts          ON login_log (ts);
CREATE INDEX IF NOT EXISTS idx_login_log_user        ON login_log (user);
CREATE INDEX IF NOT EXISTS idx_login_log_event       ON login_log (event);
