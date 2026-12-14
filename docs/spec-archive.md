# Архив спецификаций (перенос выбранных строк specification)

Вкладка **«Архив спецификаций»** (`/spec-archive`) переносит выбранные
спецификации из таблицы `specification` в архивную
`specification_archive` и возвращает обратно. Логика - по образцу
Transat_Archive (`FUNC_DATA.add_to_Archie`), но с ключевым отличием
владельца: **в архив идут только выбранные спецификации** - параметров
авто-отбора по возрасту и keep_last нет, реестра-журнала с флагом
`Archive` тоже нет (таблица спецификаций сама себе реестр).

Реализовано на универсальном движке `services/row_archive.py`; ту же
логику использует вкладка «Архив ПСИ | Протоколы» (`psidata` /
`psidatatemp`).

## 1. Что такое «спецификация в архиве»

Спецификация - строка таблицы `specification` (имя настраивается). Ключ
строки определяется автоматически: единственный первичный ключ таблицы,
иначе колонка `ID`; можно задать явно (`key_column`, например `SpecID`).

**Отправка в архив** (как `add_to_Archie`):

1. строки выбранных спецификаций копируются `INSERT INTO
   specification_archive SELECT ... FROM specification WHERE ключ = ?`;
2. строки удаляются из `specification`.

**Возврат из архива** - обратное перемещение выбранных строк.

Копирование - по общим колонкам таблиц; колонка-счетчик приемника
(`ID`/`RecordID`) не переносится никогда (как `drop_str` в
Transat_Archive) - таблица-приемник назначает собственные значения.
Поэтому ключом лучше задавать естественный идентификатор строки
(`SpecID`, номер) - он копируется в архив, и строка возвращается по нему;
если ключ совпал со счетчиком, предпросмотр возврата показывает уже
новые значения ключа архивных строк.

## 2. Отбор строк: только ручной выбор

- **Предпросмотр** - карточки строк (ключ + до 5 колонок-меток: Name,
  Date, Version и т.п.) исходной таблицы направления: `archive` - строки
  `specification`, `restore` - строки `specification_archive`. Если
  архивной таблицы еще нет, возврат просто пуст.
- **row_ids** - значения ключа строк, отмеченных галочками (обязательны:
  без выбора операция отклоняется, «выбрать все» есть в предпросмотре).
- **dry_run** - пробный прогон: отчет по каждой выбранной строке (сколько
  строк в каких таблицах уйдет) без изменения БД.

## 3. Безопасность и наблюдаемость

- Перенос одной строки = одна транзакция: сбой откатывает только её,
  прогон продолжает остальные; `stop_on_error` прерывает при первой
  ошибке.
- Все значения уходят параметрами, идентификаторы экранируются по
  диалекту источника (`sql_dialect.quote_ident`/`placeholder`).
- Подключение «только для чтения» и роль ниже editor отклоняются
  (`read_only_violation` / `forbidden`).
- `auto_create` - создать недостающую `specification_archive` по образцу
  основной (MySQL: `CREATE TABLE ... LIKE`; SQLite: `CREATE TABLE ... AS
  SELECT ... WHERE 0`; MSSQL: `SELECT ... INTO ... WHERE 0`).
- Строки, которых нет ни в одной таблице пары, помечаются ошибкой
  «не найдены» и не считаются перенесенными.

Журналирование (обязательно для каждой операции):

| Событие | Куда |
|---|---|
| Прогон архивации/возврата | `operation_log`, действие `spec_archive_archive` / `spec_archive_restore` (details: таблицы, ключ, row_ids, moved/failed/rows, статус ok/error) |
| Ошибка одной строки | `error_log`, источник `spec_archive.archive` / `spec_archive.restore` + **Rocket.Chat** (категория `spec_archive`, уровень error) |
| Ошибка предпросмотра/запуска через API | `error_log`, источник `spec_archive.preview` / `spec_archive.archive` / `spec_archive.restore` |

Категория `spec_archive` включается в рассылку Rocket.Chat как остальные
(страница «Настройки» -> «Интеграция с Rocket.Chat», `alerts.categories`;
см. docs/rocket-chat-alerts.md).

## 4. REST API

Роутер `/api/spec-archive`, тело запросов общее:

```
POST /api/spec-archive/{connection_id}/preview
     {direction: "archive"|"restore", tables, key_column, limit, database}
POST /api/spec-archive/{connection_id}/archive     (роль editor)
     {tables, key_column, row_ids, dry_run, auto_create, stop_on_error, database}
POST /api/spec-archive/{connection_id}/restore     (роль editor)
     {tables, key_column, row_ids, dry_run, stop_on_error, database}
```

`tables` переопределяет имена: `{"specification": "my specs", "archive":
"my specs_archive"}`. `limit` - максимум строк предпросмотра (по умолчанию
1000, максимум 50000). Подключение - MySQL/MSSQL/SQLite.

Ответ (модель `SpecArchiveResponse`):

```json
{
  "direction": "archive",
  "dry_run": false,
  "tables": [{"main": "specification", "archive": "specification_archive"}],
  "key_column": "ID",
  "candidates": [
    {"row_id": 1, "display": {"Name": "SPEC-101 ТЧХ", "Version": "v1",
     "Date": "2024-01-10", "Status": "closed"}, "reason": ""}
  ],
  "outcomes": [
    {"row_id": 1, "moved": true, "rows": 1,
     "tables": {"specification": 1}, "error": null}
  ],
  "moved": 1, "failed": 0, "rows": 1, "duration_ms": 12
}
```

Коды ошибок: `row_archive_table_missing` (нет основной/архивной таблицы),
`row_archive_key_missing` (не найдена колонка-ключ),
`row_archive_rows_required` (пустой выбор),
`row_archive_no_common_columns`, `read_only_violation` и общие ошибки
адаптера.

## 5. Вкладка «Архив спецификаций»

- выбор подключения (MySQL/MSSQL/SQLite) и базы;
- имена таблиц (`specification` / `specification_archive`) и колонки-ключа
  (пусто = автоопределение) - редактируются под конкретную базу;
- переключатель направления: «Отправка в архив» / «Возврат из архива»;
- «Предпросмотр» - карточки строк с галочками и «выбрать все»;
- «Пробный прогон (dry run)» и «Отправить в архив» / «Вернуть из архива» -
  таблица итогов по каждой строке (строки, таблицы, ошибка) со сводкой;
- флажки `auto_create` (создавать архивную таблицу) и «прерывать при
  первой ошибке».

## 6. Структура кода

| Файл | Назначение |
|---|---|
| `backend/app/services/row_archive.py` | универсальный движок: пары таблиц, ключ, предпросмотр, перенос строк, auto_create, журналирование |
| `backend/app/services/spec_archive.py` | пресет спецификаций: пара specification -> specification_archive, обертки движка |
| `backend/app/api/spec_archive.py` | REST API (preview/archive/restore) |
| `backend/app/models/spec_archive.py` | Pydantic-схемы |
| `frontend/src/pages/SpecArchive.jsx` | вкладка |
| `frontend/src/api/specArchive.js` | REST-клиент |
| `backend/tests/unit/test_spec_archive.py` | тесты (13 сценариев) |
