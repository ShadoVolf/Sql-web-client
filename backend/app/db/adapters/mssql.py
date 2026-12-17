"""Адаптер Microsoft SQL Server: pymssql (без ODBC-драйвера) или pyodbc (P1.4, Этап 22).

Ранее адаптер работал только через pyodbc + Microsoft ODBC Driver 18, и без
установленного системного ODBC-драйвера подключение падало с ошибкой
«Драйвер pyodbc не установлен. Установите pyodbc и Microsoft ODBC Driver 18.».
Теперь по умолчанию используется pymssql: он говорит с сервером по протоколу
TDS напрямую (FreeTDS внутри пакета), поэтому Microsoft ODBC Driver не нужен
ни в Linux, ни в Windows. pyodbc остаётся опциональным выбором
(params.driver_backend = "pyodbc") для окружений, где он уже настроен.

Различия драйверов, учтенные в адаптере:

- плейсхолдеры: сервисы генерируют SQL в стиле qmark (``?``). pyodbc
  понимает их как есть; для pymssql параметры подставляются в текст
  запроса литералами (вне строк и комментариев) - формат pyformat самого
  pymssql не подходит, потому что ``%`` в тексте запроса (LIKE '50%')
  ломает его подстановку;
- autocommit: у pyodbc это свойство, у pymssql - метод ``autocommit(bool)``;
  pymssql держит транзакцию через BEGIN TRAN, а его ``commit()`` при
  включенном autocommit - тихий no-op, поэтому транзакции переключением
  autocommit(False) -> commit() -> autocommit(True);
- таймаут запроса: pymssql задает query_timeout на уровне процесса
  (``conn._conn.query_timeout``, dbsettime), pyodbc - на каждое выполнение
  (conn.timeout);
- отмена: pyodbc отменяет курсор (``cursor.cancel()``), pymssql шлет
  attention-пакет TDS (``conn._conn.cancel()``);
- execute: у pymssql ``cursor.execute()`` возвращает None (у pyodbc -
  курсор), поэтому fetch-методы всегда вызываются на курсоре отдельно.
"""

from __future__ import annotations

import datetime as _dt
import re
from collections.abc import Sequence
from decimal import Decimal
from time import monotonic
from typing import Any

from app.db.adapters.base import (
    ColumnInfo,
    ConnectionAdapter,
    ConnectionConfig,
    ConnectionFailedError,
    ExecuteResult,
    IndexInfo,
    QueryExecutionError,
    QueryResult,
    TableInfo,
    TestConnectionResult,
    UnsupportedDriverError,
    register_adapter,
)
from app.db.adapters.sqlite import _split_sql_statements

# Бэкенды MSSQL: pymssql - по умолчанию (не требует Microsoft ODBC Driver),
# pyodbc - опционально (params.driver_backend, требует ODBC Driver 18)
MSSQL_BACKENDS = ("pymssql", "pyodbc")


def _import_pymssql() -> Any:
    try:
        import pymssql
    except ImportError as exc:
        raise UnsupportedDriverError(
            "Драйвер pymssql не установлен. Установите пакет pymssql "
            "(pip install pymssql) - Microsoft ODBC Driver не требуется."
        ) from exc
    return pymssql


def _import_pyodbc() -> Any:
    try:
        import pyodbc
    except ImportError as exc:
        raise UnsupportedDriverError(
            "Драйвер pyodbc не установлен. Установите pyodbc и Microsoft ODBC "
            "Driver 18 или используйте драйвер по умолчанию pymssql (без ODBC)."
        ) from exc
    return pyodbc


def _quote_bracket(ident: str) -> str:
    return "[" + ident.replace("]", "]]") + "]"


def _split_schema_table(table: str) -> tuple[str | None, str]:
    if "." in table:
        schema, name = table.split(".", 1)
        return schema.strip("[] "), name.strip("[] ")
    return None, table.strip("[] ")


# ------------------------- Диагностика ошибок подключения -------------------------

_HINT_LOGIN_WITH_DB = (
    "Проверьте, что у логина есть доступ к этой базе (например, членство в "
    "db_datareader), или оставьте поле «База данных» пустым и выберите "
    "доступную базу в дереве подключений."
)
_HINT_LOGIN_NO_DB = (
    "Проверьте имя пользователя и пароль; убедитесь, что логин не отключен "
    "(ALTER LOGIN ... ENABLE) и его база данных по умолчанию доступна."
)
_HINT_TDS_UNREACHABLE = (
    "Проверьте хост и порт (по умолчанию 1433; для именованного экземпляра "
    "укажите его статический порт) и доступность сервера сетью; для старых "
    "серверов без TLS задайте params.encryption=off и params.tds_version "
    "(например, 7.0)."
)
_HINT_TDS_HANDSHAKE = (
    "Часто это несовместимость шифрования или версии TDS: попробуйте "
    "params.encryption=request/off и params.tds_version для старых серверов."
)


def _explain_mssql_connect_error(
    exc: Exception,
    *,
    server: str,
    database: str,
) -> str:
    """Расшифровывает ошибку подключения pymssql/FreeTDS в понятное сообщение.

    pymssql не показывает текст ошибки сервера: при неудачном логине клиент
    получает 20018 (severity 11 + 14 - пара SQL 4060 «cannot open database»
    и 18456 «login failed») и следом 20002 «TDS server connection failed».
    Из такого технического текста не видно, что именно отклонено - пароль,
    база или сам сервер. Здесь по номеру ошибки (``args[0]``) и тексту DB-Lib
    выбирается причина и подсказка; исходный текст сохраняется в конце.
    """
    raw_args = getattr(exc, "args", None)
    msg_no = (
        raw_args[0]
        if isinstance(raw_args, tuple) and raw_args and isinstance(raw_args[0], int)
        else None
    )
    if isinstance(raw_args, tuple):
        detail = " ".join(
            part.decode("utf-8", "replace") if isinstance(part, bytes) else str(part)
            for part in raw_args[1:]
        ).strip()
    else:
        detail = ""
    if not detail:
        detail = str(exc)
    lowered = detail.lower()
    target = f"сервер {server}" + (f", база данных «{database}»" if database else "")

    if msg_no == 18456 or "login failed" in lowered:
        if database:
            reason = (
                "вход отклонен сервером (ошибка 18456; вместе с severity 11 это, "
                "как правило, SQL 4060 - логин не может открыть указанную базу)"
            )
            hint = _HINT_LOGIN_WITH_DB
        else:
            reason = (
                "вход отклонен сервером (ошибка 18456: неверное имя пользователя "
                "или пароль, логин отключен либо недоступна его база по умолчанию)"
            )
            hint = _HINT_LOGIN_NO_DB
    elif msg_no == 4060 or "cannot open database" in lowered:
        reason = "логин не может открыть указанную базу данных (SQL 4060)"
        hint = _HINT_LOGIN_WITH_DB
    elif (
        msg_no == 20002
        or "20002" in detail
        or "tds server connection failed" in lowered
        or "adaptive server connection failed" in lowered
    ):
        reason = "сервер не отвечает по протоколу TDS (ошибка 20002)"
        hint = _HINT_TDS_UNREACHABLE
    elif msg_no == 20017 or "20017" in detail or "unexpected eof" in lowered:
        reason = "соединение оборвано при согласовании TDS (ошибка 20017)"
        hint = _HINT_TDS_HANDSHAKE
    elif msg_no == 20009 or "20009" in detail:
        reason = "не удалось подключиться к серверу (ошибка 20009)"
        hint = _HINT_TDS_UNREACHABLE
    else:
        reason = str(exc)
        hint = ""

    message = f"Ошибка подключения к MSSQL ({target}): {reason}"
    if hint:
        message += " " + hint
    if detail and detail != str(exc):
        message += f" Подробности: {detail}"
    return message


def _split_mssql_batches(script: str) -> list[str]:
    """Разбивает T-SQL сценарий по разделителю пакетов GO и точкам с запятой."""
    batches = re.split(r"^\s*GO\s*$", script, flags=re.IGNORECASE | re.MULTILINE)
    statements: list[str] = []
    for batch in batches:
        for stmt in _split_sql_statements(batch):
            if stmt.strip():
                statements.append(stmt)
    return statements


# ------------------------- Подстановка параметров -------------------------

_TOKEN_RE = re.compile(
    r"""(?P<line>--[^\n]*)          # однострочный комментарий
      | (?P<block>/\*.*?\*/)        # многострочный комментарий (нежадный)
      | (?P<sq>'(?:[^']|'')*')      # строка в одинарных кавычках
      | (?P<bracket>\[[^\]]*\])     # квотированный идентификатор [..]
      | (?P<qmark>\?)               # плейсхолдер qmark
    """,
    re.VERBOSE | re.DOTALL,
)


def _tokenize_outside_strings(sql: str) -> list[tuple[str, str]]:
    """Разбивает SQL на токены: (тип, текст) вне строк/комментариев и сами токены.

    Типы: line/block/sq/bracket - защищенные фрагменты (не трогаем), qmark -
    плейсхолдер, other - остальной текст.
    """
    tokens: list[tuple[str, str]] = []
    pos = 0
    for match in _TOKEN_RE.finditer(sql):
        if match.start() > pos:
            tokens.append(("other", sql[pos : match.start()]))
        kind = match.lastgroup or "other"
        tokens.append((kind, match.group(0)))
        pos = match.end()
    if pos < len(sql):
        tokens.append(("other", sql[pos:]))
    return tokens


def _quote_mssql_value(value: Any) -> str:
    """Квотирует значение параметра в T-SQL литерал (клиентская подстановка).

    pymssql подставляет параметры python-форматом: ``%`` в тексте запроса
    ломает подстановку (``%%`` не раскодируется обратно), а кириллица в
    значениях зависит от charset соединения. Мы выполняем ту же клиентскую
    подстановку, что и сам pymssql (_substitute_params в _mssql.pyx), но
    сами: литералы формируются в UTF-8 (FreeTDS шлет их на сервер как
    NVARCHAR), строка в N'...' с удвоением одинарных кавычек.
    """
    if value is None:
        return "NULL"
    if isinstance(value, bool):
        return "1" if value else "0"
    if isinstance(value, (int, float)):
        return repr(value)
    if isinstance(value, Decimal):
        return str(value)
    if isinstance(value, _dt.datetime):
        return "N'" + value.strftime("%Y-%m-%d %H:%M:%S.%f")[:-3] + "'"
    if isinstance(value, _dt.date):
        return "N'" + value.isoformat() + "'"
    text = str(value)
    return "N'" + text.replace("'", "''") + "'"


def _substitute_qmark_params(
    sql: str,
    params: Sequence[Any],
) -> str:
    """Подставляет qmark-параметры (``?``) литералами прямо в текст запроса.

    ``?`` заменяются только вне строк, комментариев и квотированных
    идентификаторов. Число параметров обязано совпадать с числом ``?`` -
    иначе ошибка (защита от частичной подстановки, как у pymssql).
    """
    out: list[str] = []
    index = 0
    for kind, text in _tokenize_outside_strings(sql):
        if kind == "qmark":
            if index >= len(params):
                raise ValueError(f"Больше плейсхолдеров (?) в SQL, чем параметров: {len(params)}")
            out.append(_quote_mssql_value(params[index]))
            index += 1
        else:
            out.append(text)
    if index < len(params):
        raise ValueError(f"Больше параметров ({len(params)}), чем плейсхолдеров (?) в SQL: {index}")
    return "".join(out)


class MSSQLAdapter(ConnectionAdapter):
    """Адаптер для Microsoft SQL Server через pymssql (по умолчанию) или pyodbc."""

    kind = "mssql"

    def __init__(self, config: ConnectionConfig) -> None:
        super().__init__(config)
        self._conn: Any = None
        self._active_cursor: Any = None
        self._backend: str = (
            str((config.params or {}).get("driver_backend", "pymssql")).strip().lower()
        )
        if self._backend not in MSSQL_BACKENDS:
            raise UnsupportedDriverError(
                f"Неизвестный драйвер MSSQL: {self._backend}. "
                f"Доступны: {', '.join(MSSQL_BACKENDS)}."
            )

    @property
    def backend(self) -> str:
        """Используемый драйвер: pymssql (по умолчанию) или pyodbc."""
        return self._backend

    @property
    def is_connected(self) -> bool:
        return self._conn is not None

    # ------------------------------ Подключение ------------------------------

    def _pymssql_connect_args(self) -> dict[str, Any]:
        """Аргументы pymssql.connect из конфигурации подключения.

        Шифрование TDS по умолчанию обязательно (encryption='require') - так
        же, как у ODBC Driver 18 (Encrypt=yes); params.encryption =
        off/request/default отключает или смягчает требование для старых
        серверов без TLS. params.tds_version задает версию протокола TDS
        для старых серверов.
        """
        params = self.config.params or {}
        host = self.config.host or "127.0.0.1"
        port = str(int(self.config.port or 1433))
        args: dict[str, Any] = {
            "server": host,
            "port": port,
            "login_timeout": int(max(1, self.config.connect_timeout)),
            "timeout": int(max(0, self.config.query_timeout)),
            "autocommit": True,
            "appname": "Sql-web-client",
        }
        if self.config.database:
            args["database"] = self.config.database
        if self.config.username:
            args["user"] = self.config.username
        if self.config.password:
            args["password"] = self.config.password
        encryption = str(params.get("encryption", "require")).strip().lower()
        if encryption in ("off", "request", "default", "require"):
            args["encryption"] = encryption
        tds_version = str(params.get("tds_version") or "").strip()
        if tds_version:
            args["tds_version"] = tds_version
        return args

    def _build_conn_str(self) -> str:
        params = self.config.params or {}
        driver = params.get("driver", "ODBC Driver 18 for SQL Server")
        host = self.config.host or "127.0.0.1"
        port = int(self.config.port or 1433)
        server = f"{host},{port}"
        encrypt = params.get("encrypt", "yes")
        trust_cert = params.get("trust_server_certificate", "yes")
        parts = [
            f"DRIVER={{{driver}}}",
            f"SERVER={server}",
            f"Encrypt={encrypt}",
            f"TrustServerCertificate={trust_cert}",
        ]
        if self.config.database:
            parts.append(f"DATABASE={self.config.database}")
        if self.config.username:
            parts.append(f"UID={self.config.username}")
        if self.config.password:
            parts.append(f"PWD={self.config.password}")
        if params.get("trusted_connection"):
            parts.append("Trusted_Connection=yes")
        return ";".join(parts)

    def _require_conn(self) -> Any:
        if self._conn is None:
            self.connect()
        return self._conn

    def connect(self) -> None:
        if self._conn is not None:
            return
        if self._backend == "pymssql":
            self._connect_pymssql()
        else:
            self._connect_pyodbc()
        self._in_transaction = False

    def _connect_pymssql(self) -> None:
        pymssql = _import_pymssql()
        try:
            conn = pymssql.connect(**self._pymssql_connect_args())
            self._conn = conn
        except Exception as exc:
            raise ConnectionFailedError(
                _explain_mssql_connect_error(
                    exc,
                    server=self.config.host or "127.0.0.1",
                    database=self.config.database,
                )
            ) from exc

    def _connect_pyodbc(self) -> None:
        pyodbc = _import_pyodbc()
        try:
            conn = pyodbc.connect(
                self._build_conn_str(),
                timeout=int(max(1, self.config.connect_timeout)),
                autocommit=True,
            )
            conn.timeout = int(max(0, self.config.query_timeout))
            self._conn = conn
        except Exception as exc:
            raise ConnectionFailedError(
                _explain_mssql_connect_error(
                    exc,
                    server=self.config.host or "127.0.0.1",
                    database=self.config.database,
                )
            ) from exc

    def close(self) -> None:
        if self._conn is not None:
            try:
                self._conn.close()
            except Exception:
                pass
            finally:
                self._conn = None
                self._active_cursor = None
                self._in_transaction = False

    def ping(self) -> bool:
        if self._conn is None:
            return False
        try:
            cur = self._conn.cursor()
            try:
                # у pymssql cursor.execute() возвращает None (в отличие от
                # pyodbc), поэтому fetchone вызывается на курсоре отдельно
                cur.execute("SELECT 1")
                cur.fetchone()
            finally:
                cur.close()
            return True
        except Exception:
            return False

    def test_connection(self) -> TestConnectionResult:
        started = monotonic()
        was_connected = self.is_connected
        try:
            conn = self._require_conn()
            cur = conn.cursor()
            try:
                cur.execute("SELECT @@VERSION")
                row = cur.fetchone()
            finally:
                cur.close()
            latency_ms = int((monotonic() - started) * 1000)
            version_line = str(row[0]).splitlines()[0].strip() if row and row[0] else "MSSQL"
            return TestConnectionResult(ok=True, latency_ms=latency_ms, server_version=version_line)
        except Exception as exc:
            latency_ms = int((monotonic() - started) * 1000)
            return TestConnectionResult(ok=False, latency_ms=latency_ms, error=str(exc))
        finally:
            if not was_connected:
                self.close()

    # --------------------------- Метаданные таблиц ---------------------------

    def list_databases(self) -> list[str]:
        """Список баз, доступных текущему логину (не все базы сервера).

        Раньше запрос возвращал все строки sys.databases: системные (master,
        model, msdb, tempdb), OFFLINE-базы и базы без доступа у логина. Дерево
        метаданных автоматически выбирало первую из них для выполнения SQL
        (эффект «тест проходит, а запросы падают с 18456»), и новое
        соединение отклонялось ошибкой 4060/18456. Теперь возвращаются только
        ONLINE-базы, к которым у логина есть доступ (HAS_DBACCESS <> 0); для
        широких прав (sa) список совпадает с прежним без системных.
        """
        conn = self._require_conn()
        sql = (
            "SELECT d.name FROM sys.databases AS d "
            "WHERE d.state = 0 AND HAS_DBACCESS(d.name) = 1 "
            "ORDER BY d.name"
        )
        try:
            cur = conn.cursor()
            try:
                cur.execute(sql)
                return [row[0] for row in cur.fetchall()]
            finally:
                cur.close()
        except Exception as exc:
            raise QueryExecutionError(f"Ошибка получения списка баз MSSQL: {exc}") from exc

    def list_tables(self, database: str | None = None) -> list[TableInfo]:
        conn = self._require_conn()
        prefix = f"{_quote_bracket(database)}." if database else ""
        sql = (
            f"SELECT TABLE_NAME, TABLE_SCHEMA, TABLE_TYPE "
            f"FROM {prefix}INFORMATION_SCHEMA.TABLES "
            "ORDER BY TABLE_SCHEMA, TABLE_NAME"
        )
        try:
            cur = conn.cursor()
            try:
                cur.execute(sql)
                rows = cur.fetchall()
            finally:
                cur.close()
            return [
                TableInfo(
                    name=row[0],
                    schema=row[1],
                    table_type="view" if "VIEW" in str(row[2]).upper() else "table",
                )
                for row in rows
            ]
        except Exception as exc:
            raise QueryExecutionError(f"Ошибка получения списка таблиц MSSQL: {exc}") from exc

    def list_columns(self, table: str, database: str | None = None) -> list[ColumnInfo]:
        conn = self._require_conn()
        schema, table_name = _split_schema_table(table)
        prefix = f"{_quote_bracket(database)}." if database else ""
        schema_filter = "AND c.TABLE_SCHEMA = ? " if schema else ""
        sql = (
            "SELECT c.COLUMN_NAME, c.DATA_TYPE, c.IS_NULLABLE, "
            "CASE WHEN kcu.COLUMN_NAME IS NOT NULL THEN 1 ELSE 0 END AS is_pk, "
            "c.COLUMN_DEFAULT, c.CHARACTER_MAXIMUM_LENGTH "
            f"FROM {prefix}INFORMATION_SCHEMA.COLUMNS c "
            f"LEFT JOIN {prefix}INFORMATION_SCHEMA.TABLE_CONSTRAINTS tc "
            "ON tc.TABLE_SCHEMA = c.TABLE_SCHEMA AND tc.TABLE_NAME = c.TABLE_NAME "
            "AND tc.CONSTRAINT_TYPE = 'PRIMARY KEY' "
            f"LEFT JOIN {prefix}INFORMATION_SCHEMA.KEY_COLUMN_USAGE kcu "
            "ON kcu.CONSTRAINT_NAME = tc.CONSTRAINT_NAME "
            "AND kcu.TABLE_SCHEMA = tc.TABLE_SCHEMA "
            "AND kcu.COLUMN_NAME = c.COLUMN_NAME "
            f"WHERE c.TABLE_NAME = ? {schema_filter}"
            "ORDER BY c.ORDINAL_POSITION"
        )
        params: tuple[Any, ...] = (table_name, schema) if schema else (table_name,)
        sql_driver, params_driver = self._prepare_sql_params(sql, params)
        try:
            cur = conn.cursor()
            try:
                if params_driver:
                    cur.execute(sql_driver, params_driver)
                else:
                    cur.execute(sql_driver)
                rows = cur.fetchall()
            finally:
                cur.close()
            columns: list[ColumnInfo] = []
            for row in rows:
                data_type = str(row[1])
                # MSSQL TIMESTAMP - это синоним ROWVERSION: 8 байт двоичного
                # счетчика версий строк (значения вида 0x00000000036922C3),
                # а не дата/время. Помечаем колонку как rowversion, чтобы она
                # попадала в бинарное семейство типов при синхронизации и
                # маппинге, а не в datetime (MySQL TIMESTAMP/DATETIME для нее
                # не подходят: ошибка 1292/1366 при вставке байтов).
                if data_type.strip().lower() == "timestamp":
                    data_type = "rowversion"
                columns.append(
                    ColumnInfo(
                        name=row[0],
                        data_type=data_type,
                        nullable=str(row[2]).upper() == "YES",
                        primary_key=bool(row[3]),
                        default=str(row[4]) if row[4] is not None else None,
                        max_length=int(row[5]) if row[5] is not None else None,
                    )
                )
            return columns
        except Exception as exc:
            raise QueryExecutionError(
                f"Ошибка получения колонок таблицы {table} в MSSQL: {exc}"
            ) from exc

    def get_indexes(self, table: str, database: str | None = None) -> list[IndexInfo]:
        conn = self._require_conn()
        schema, table_name = _split_schema_table(table)
        prefix = f"{_quote_bracket(database)}." if database else ""
        schema_filter = "AND s.name = ? " if schema else ""
        sql = (
            "SELECT i.name, c.name, i.is_unique, i.is_primary_key "
            f"FROM {prefix}sys.indexes i "
            f"INNER JOIN {prefix}sys.tables t ON t.object_id = i.object_id "
            f"INNER JOIN {prefix}sys.schemas s ON s.schema_id = t.schema_id "
            f"INNER JOIN {prefix}sys.index_columns ic "
            "ON ic.object_id = i.object_id AND ic.index_id = i.index_id "
            f"INNER JOIN {prefix}sys.columns c "
            "ON c.object_id = ic.object_id AND c.column_id = ic.column_id "
            f"WHERE t.name = ? AND i.name IS NOT NULL {schema_filter}"
            "ORDER BY i.name, ic.key_ordinal"
        )
        params: tuple[Any, ...] = (table_name, schema) if schema else (table_name,)
        sql_driver, params_driver = self._prepare_sql_params(sql, params)
        try:
            cur = conn.cursor()
            try:
                if params_driver:
                    cur.execute(sql_driver, params_driver)
                else:
                    cur.execute(sql_driver)
                rows = cur.fetchall()
            finally:
                cur.close()
            grouped: dict[str, dict[str, Any]] = {}
            for idx_name, col_name, is_unique, is_pk in rows:
                entry = grouped.setdefault(
                    idx_name,
                    {"columns": [], "unique": bool(is_unique), "primary": bool(is_pk)},
                )
                entry["columns"].append(col_name)
            return [
                IndexInfo(
                    name=idx_name,
                    columns=info["columns"],
                    unique=info["unique"],
                    primary=info["primary"],
                )
                for idx_name, info in grouped.items()
            ]
        except Exception as exc:
            raise QueryExecutionError(
                f"Ошибка получения индексов таблицы {table} в MSSQL: {exc}"
            ) from exc

    # ------------------------------ Выполнение SQL ------------------------------

    def _prepare_sql_params(
        self,
        sql: str,
        params: Sequence[Any] | dict[str, Any] | None,
    ) -> tuple[str, Sequence[Any] | dict[str, Any] | None]:
        """Приводит SQL и параметры к формату выбранного драйвера.

        Сервисы и операторы пишут запросы в стиле qmark (``?``). pyodbc
        понимает их как есть; для pymssql параметры подставляются в текст
        запроса литералами (см. _substitute_qmark_params): формат pyformat
        самого pymssql не подходит, потому что ``%`` в тексте запроса (LIKE
        '50%', функция FORMAT) ломает его подстановку, а ``%%`` не
        раскодируется обратно. Словари и пустые параметры передаются
        драйверу без изменений (именованные плейсхолдеры pyformat).
        """
        if self._backend != "pymssql":
            return sql, params
        if params is None or isinstance(params, dict):
            return sql, params
        if len(params) == 0:
            return sql, params
        return _substitute_qmark_params(sql, params), None

    def _set_query_timeout(self, timeout_ms: int | None) -> Any:
        """Таймаут запроса: pyodbc - через conn.timeout, pymssql - query_timeout.

        Возвращает прежнее значение для восстановления (pyodbc); для pymssql
        возвращает None: query_timeout назначается на внутреннее соединение и
        восстанавливать нечего (dbsettime процесс-глобальный, поэтому новое
        значение действует до следующего явного изменения).
        """
        if self._backend == "pyodbc":
            old = getattr(self._conn, "timeout", 0)
            if timeout_ms and timeout_ms > 0:
                self._conn.timeout = max(1, int(timeout_ms / 1000))
            return old
        try:
            inner = getattr(self._conn, "_conn", None)
            if inner is not None and timeout_ms and timeout_ms > 0:
                inner.query_timeout = max(1, int(timeout_ms / 1000))
        except Exception:
            pass
        return None

    def _restore_query_timeout(self, old: Any) -> None:
        if self._backend == "pyodbc" and old is not None:
            try:
                self._conn.timeout = old
            except Exception:
                pass

    def select(
        self,
        sql: str,
        params: Sequence[Any] | dict[str, Any] | None = None,
        limit: int | None = None,
        timeout_ms: int | None = None,
    ) -> QueryResult:
        conn = self._require_conn()
        started = monotonic()
        old_timeout = self._set_query_timeout(timeout_ms)
        try:
            cur = conn.cursor()
            self._active_cursor = cur
            try:
                sql_driver, params_driver = self._prepare_sql_params(sql, params)
                if params_driver:
                    cur.execute(sql_driver, params_driver)
                else:
                    cur.execute(sql_driver)
                columns = [desc[0] for desc in (cur.description or ())]
                truncated = False
                if limit is not None and limit >= 0:
                    fetched = list(cur.fetchmany(limit + 1))
                    if len(fetched) > limit:
                        truncated = True
                        fetched = fetched[:limit]
                else:
                    fetched = list(cur.fetchall())
                rows = [list(row) for row in fetched]
            finally:
                self._active_cursor = None
                cur.close()
            duration_ms = int((monotonic() - started) * 1000)
            return QueryResult(
                columns=columns,
                rows=rows,
                row_count=len(rows),
                duration_ms=duration_ms,
                truncated=truncated,
            )
        except Exception as exc:
            raise QueryExecutionError(f"Ошибка выполнения SELECT в MSSQL: {exc}") from exc
        finally:
            self._restore_query_timeout(old_timeout)

    def execute(
        self,
        sql: str,
        params: Sequence[Any] | dict[str, Any] | None = None,
        timeout_ms: int | None = None,
    ) -> ExecuteResult:
        self._ensure_writable()
        conn = self._require_conn()
        started = monotonic()
        old_timeout = self._set_query_timeout(timeout_ms)
        try:
            cur = conn.cursor()
            self._active_cursor = cur
            try:
                sql_driver, params_driver = self._prepare_sql_params(sql, params)
                if params_driver:
                    cur.execute(sql_driver, params_driver)
                else:
                    cur.execute(sql_driver)
                row_count = cur.rowcount if cur.rowcount and cur.rowcount >= 0 else 0
            finally:
                self._active_cursor = None
                cur.close()
            duration_ms = int((monotonic() - started) * 1000)
            return ExecuteResult(row_count=row_count, duration_ms=duration_ms)
        except Exception as exc:
            raise QueryExecutionError(f"Ошибка выполнения SQL в MSSQL: {exc}") from exc
        finally:
            self._restore_query_timeout(old_timeout)

    def execute_script(
        self,
        script: str,
        timeout_ms: int | None = None,
    ) -> list[ExecuteResult]:
        self._ensure_writable()
        statements = _split_mssql_batches(script)
        return [self.execute(stmt, timeout_ms=timeout_ms) for stmt in statements]

    # ------------------------------- Транзакции -------------------------------

    def begin(self) -> None:
        conn = self._require_conn()
        try:
            if self._backend == "pymssql":
                # autocommit(False) отправляет BEGIN TRAN и снимает флаг
                # драйвера; повторный вызов при открытой транзакции - no-op.
                # Снимать autocommit по-другому нельзя: commit() pymssql при
                # включенном autocommit - тихий no-op, транзакция бы
                # не зафиксировалась.
                conn.autocommit(False)
            else:
                conn.autocommit = False
            self._in_transaction = True
        except Exception as exc:
            raise QueryExecutionError(f"Ошибка начала транзакции MSSQL: {exc}") from exc

    def commit(self) -> None:
        conn = self._require_conn()
        try:
            if self._backend == "pymssql":
                # COMMIT TRAN, затем pymssql сразу открывает новый BEGIN TRAN
                # (контракт PEP 249); autocommit(True) откатывает эту пустую
                # транзакцию и возвращает соединение в автокоммит
                conn.commit()
                conn.autocommit(True)
            else:
                conn.commit()
                conn.autocommit = True
            self._in_transaction = False
        except Exception as exc:
            raise QueryExecutionError(f"Ошибка фиксации транзакции MSSQL: {exc}") from exc

    def rollback(self) -> None:
        conn = self._require_conn()
        try:
            if self._backend == "pymssql":
                conn.rollback()
                conn.autocommit(True)
            else:
                conn.rollback()
                conn.autocommit = True
            self._in_transaction = False
        except Exception as exc:
            raise QueryExecutionError(f"Ошибка отката транзакции MSSQL: {exc}") from exc

    def cancel(self) -> bool:
        if self._active_cursor is not None:
            try:
                if self._backend == "pymssql":
                    # attention-пакет TDS: сервер прерывает текущий запрос
                    self._conn._conn.cancel()
                else:
                    self._active_cursor.cancel()
                return True
            except Exception:
                return False
        return False


register_adapter("mssql", MSSQLAdapter)
