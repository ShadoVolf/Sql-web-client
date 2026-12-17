# Архив ПСИ | Протоколы (перенос выбранных протоколов psidata/psidatatemp)

Вкладка **«Архив ПСИ | Протоколы»** (`/psi-archive`) переносит выбранные
протоколы приемо-сдаточных испытаний из таблиц `psidata` и `psidatatemp` в
архивные `psidata_archive` / `psidatatemp_archive` и возвращает обратно.
Логика - по образцу Transat_Archive (`FUNC_DATA.add_to_Archie`), с
отличием владельца: **в архив идут только выбранные протоколы** -
авто-отбора по возрасту нет, реестра с флагом `Archive` нет.

Реализовано на универсальном движке `services/row_archive.py`; ту же
логику использует вкладка «Архив спецификаций» (`specification`).

## 1. Что такое «протокол в архиве»

Протокол ПСИ = строка таблицы `psidata` + связанные строки `psidatatemp`
(обе таблицы архивируются **одновременно по одному ключу**). Ключ
протокола разрешуется автоматически:

1. явная `key_column`, если задана;
2. единственный первичный ключ `psidata`, если он не счетчик
   (не `ID`/`RecordID`);
3. **общий естественный ключ** обеих таблиц - колонка из
   `ProtNum` / `ProtocolNum` / `Protocol` / `Number` / `Num` / `File_ID`,
   существующая и в `psidata`, и в `psidatatemp`;
4. иначе - первичный ключ / `ID` (тогда строки `psidatatemp` переносятся
   по совпадению значения ключа; для связанной пары задайте `key_column`
   явно).

Счетчики `ID` у `psidata` и `psidatatemp` свои, поэтому естественный ключ
(номер протокола) - правильный связующий: автоопределение из п. 3
находит его автоматически.

**Отправка в архив** (как `add_to_Archie`):

1. строки выбранного протокола копируются `INSERT INTO
   psidata_archive/psidatatemp_archive SELECT ... WHERE ключ = ?`;
2. строки удаляются из `psidata` / `psidatatemp`.

**Возврат из архива** - обратное перемещение выбранных протоколов.

Копирование - по общим колонкам таблиц; колонка-счетчик приемника
(`ID`/`RecordID`) не переносится никогда (как `drop_str` в
Transat_Archive). Таблица пары без колонки-ключа или без строк протокола
пропускается (как таблицы без `File_ID` в file_archive) - база, где
`psidatatemp` нет или он не связан ключом, тоже поддерживается.

## 2. Отбор протоколов: только ручной выбор

- **Предпросмотр** - карточки протоколов (ключ + до 5 колонок-меток)
  исходной таблицы направления: `archive` - строки `psidata`, `restore` -
  строки `psidata_archive`. Если архивной таблицы еще нет, возврат пуст.
- **row_ids** - значения ключа протоколов, отмеченных галочками
  (обязательны: без выбора операция отклоняется).
- **dry_run** - пробный прогон: отчет по каждому выбранному протоколу
  (сколько строк в каких таблицах уйдет) без изменения БД.

## 3. Безопасность и наблюдаемость

- Перенос одного протокола = одна транзакция: сбой откатывает только его,
  прогон продолжает остальные; `stop_on_error` прерывает при первой
  ошибке.
- Все значения уходят параметрами, идентификаторы экранируются по
  диалекту источника (`sql_dialect.quote_ident`/`placeholder`).
- Подключение «только для чтения» и роль ниже editor отклоняются
  (`read_only_violation` / `forbidden`).
- `auto_create` - создать недостающие архивные таблицы по образцу
  основных (MySQL: `CREATE TABLE ... LIKE`; SQLite: `CREATE TABLE ... AS
  SELECT ... WHERE 0`; MSSQL: `SELECT ... INTO ... WHERE 0`).

Журналирование (обязательно для каждой операции):

| Событие | Куда |
|---|---|
| Прогон архивации/возврата | `operation_log`, действие `psi_archive_archive` / `psi_archive_restore` (details: таблицы, ключ, row_ids, moved/failed/rows, статус ok/error) |
| Ошибка одного протокола | `error_log`, источник `psi_archive.archive` / `psi_archive.restore` + **Rocket.Chat** (категория `psi_archive`, уровень error) |
| Ошибка предпросмотра/запуска через API | `error_log`, источник `psi_archive.preview` / `psi_archive.archive` / `psi_archive.restore` |

## 4. REST API

Роутер `/api/psi-archive`, тело запросов общее:

```
POST /api/psi-archive/{connection_id}/preview
     {direction: "archive"|"restore", tables, key_column, limit, database}
POST /api/psi-archive/{connection_id}/archive     (роль editor)
     {tables, key_column, row_ids, dry_run, auto_create, stop_on_error, database}
POST /api/psi-archive/{connection_id}/restore     (роль editor)
     {tables, key_column, row_ids, dry_run, stop_on_error, database}
```

`tables` переопределяет имена таблиц: `{"psidata": ...,
"psidata_archive": ..., "psidatatemp": ..., "psidatatemp_archive": ...}`.
`limit` - максимум строк предпросмотра (по умолчанию 1000, максимум
50000). Подключение - MySQL/MSSQL/SQLite.

Ответ (модель `PsiArchiveResponse`):

```json
{
  "direction": "archive",
  "dry_run": false,
  "tables": [
    {"main": "psidata", "archive": "psidata_archive"},
    {"main": "psidatatemp", "archive": "psidatatemp_archive"}
  ],
  "key_column": "ProtNum",
  "candidates": [
    {"row_id": 501, "display": {"Product": "Изделие А",
     "Date": "2024-01-10", "Result": "passed"}, "reason": ""}
  ],
  "outcomes": [
    {"row_id": 501, "moved": true, "rows": 3,
     "tables": {"psidata": 1, "psidatatemp": 2}, "error": null}
  ],
  "moved": 1, "failed": 0, "rows": 3, "duration_ms": 14
}
```

Коды ошибок: `row_archive_table_missing` (нет основной/архивной таблицы),
`row_archive_key_missing` (не найдена колонка-ключ),
`row_archive_rows_required` (пустой выбор),
`row_archive_no_common_columns`, `read_only_violation` и общие ошибки
адаптера.

## 5. Вкладка «Архив ПСИ | Протоколы»

- выбор подключения (MySQL/MSSQL/SQLite) и базы;
- имена четырех таблиц (`psidata`, `psidata_archive`, `psidatatemp`,
  `psidatatemp_archive`) и колонки-ключа (пусто = авто: ProtNum /
  File_ID / PK / ID) - редактируются под конкретную базу;
- переключатель направления: «Отправка в архив» / «Возврат из архива»;
- «Предпросмотр» - карточки протоколов с галочками и «выбрать все»;
- «Пробный прогон (dry run)» и «Отправить в архив» / «Вернуть из
  архива» - таблица итогов по каждому протоколу (строки, таблицы,
  ошибка) со сводкой;
- флажки `auto_create` (создавать архивные таблицы) и «прерывать при
  первой ошибке».

## 6. Структура кода

| Файл | Назначение |
|---|---|
| `backend/app/services/row_archive.py` | универсальный движок (Этап 32): пары таблиц, ключ, предпросмотр, перенос строк, auto_create, журналирование |
| `backend/app/services/psi_archive.py` | пресет ПСИ: пары psidata/psidatatemp -> *_archive, авто-ключ естественной связи, обертки движка |
| `backend/app/api/psi_archive.py` | REST API (preview/archive/restore) |
| `backend/app/models/psi_archive.py` | Pydantic-схемы |
| `frontend/src/pages/PsiArchive.jsx` | вкладка |
| `frontend/src/api/psiArchive.js` | REST-клиент |
| `backend/tests/unit/test_psi_archive.py` | тесты (11 сценариев) |
