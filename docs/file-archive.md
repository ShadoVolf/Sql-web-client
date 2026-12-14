# Архив файлов установок (Transat_Archive в веб-клиенте)

Вкладка **«Архив файлов»** (`/file-archive`) переносит в веб-клиент логику
проекта Transat_Archive (`Move_To_Archive.py`, `Set_FIles_Archive_Attribute.py`,
`FUNC_DATA.add_to_Archie`): файлы установок отправляются в архив и возвращаются
обратно, с автоматизацией по расписанию, обязательным журналированием и
отправкой ошибок.

## 1. Что такое «файл в архиве»

Файл установки в базе измерений (coordinator) - это:

- строка журнала `saunders` (`File_ID`, `FileName`, `Date`, `Machine`, `Archive`);
- строка метаданных `files` (`ID` = File_ID, `Name`, `Machine_Type`, `Archive`, `Size`);
- строки данных в таблицах типа установки: `transat`/`KH7700`/`crystal data`/
  `configuration`/`setup data`/`setup file headers`/`temperature table`/
  `post process data`/`tch2200_measurement_data`.

**Отправка в архив** (как `add_to_Archie` + `Update saunders set Archive='1'`):

1. строки данных копируются `INSERT INTO <таблица>_archive SELECT ... FROM <таблица>`
   по `File_ID` (колонка-счетчик `ID`/`RecordID` не переносится - архивная таблица
   назначает свои значения);
2. строки удаляются из основных таблиц;
3. журнал и метаданные получают `Archive = 1` (saunders + files, как
   `Set_FIles_Archive_Attribute.py`).

Файл остается в журнале; вкладка «Файлы измерений» читает его данные из
архивной таблицы (`Archive <> 0` - см. `measure_files._resolve_data_table`).

**Возврат из архива** выполняет обратное перемещение: строки из
`<таблица>_archive` возвращаются в основные таблицы, флаг `Archive` сбрасывается
в 0.

Таблицы по типу установки (пары «основная -> архивная», как
`measure_files.TYPE_DATA_TABLES` + `_deletion_data_tables`):

| Тип установки | Пары таблиц |
|---|---|
| Transat / TTS-100 / CNA-300 | `transat` -> `tts100_archive`, `TTS100` -> `TTS100_archive` |
| Saunders / W2200 | все таблицы файла: `crystal data`, `configuration`, `setup data`, `setup file headers`, `temperature table`, `post process data` -> `<имя>_archive` |
| KH7700 | `KH7700` -> `KH7700_archive` |
| ТЧХ2200 | одна таблица `tch2200_measurement_data` - строки не переносятся, переключается только флаг |

Копия файла в `MS_Files` не переносится (как в Transat_Archive). В базах без
учета регистра имен таблиц (SQLite, MySQL с `lower_case_table_names`)
`tts100_archive` и `TTS100_archive` - одна таблица: пары дедуплицируются по
каноническим именам.

## 2. Параметры отбора и автоматизация

- **Старше, месяцев** (`older_than_months`) - архивировать файлы, у которых
  дата в `saunders.Date` раньше границы «сейчас минус N месяцев». 0 - не
  учитывать. Дата сравнивается на сервере (парсинг `YYYY-MM-DD[ HH:MM:SS]`);
  нераспознанная дата считается старой. **Для возврата не применяется** -
  вернуться могут все архивные файлы.
- **Оставить свежих файлов** (`keep_last`) - у каждой установки защищаются N
  самых свежих файлов по дате (как `len(files) - 500` в `Move_To_Archive.py`).
  0 - не ограничивать. **Для возврата не применяется**.
- **Установка / тип установки** - фильтр по справочнику `machines`
  (Name -> IP -> `saunders.Machine`).
- **file_ids** - явный список File_ID (ручной режим): возраст и keep_last не
  применяются.

Оба параметра отбора можно комбинировать: «старше 12 месяцев, оставить 500
свежих» - классический сценарий Transat_Archive.

Задание планировщика типа **`file_archive`** запускает архивацию по расписанию
(cron/интервал/однократно). payload:

```json
{
  "database": null,
  "older_than_months": 12,
  "keep_last": 500,
  "machine_name": "",
  "machine_type": "",
  "tables": {},
  "auto_create": false,
  "stop_on_error": false
}
```

Подключение берется из `connection_id` задания и должно быть MySQL/MSSQL/SQLite
(иначе ошибка `invalid_job_connection`). Задание без `older_than_months` и
`keep_last` отклоняется (`invalid_job_payload`) - иначе оно заархивировало бы
все файлы установки. Сводка прогона (moved/failed/rows) пишется в job_runs,
сами операции - в журналы (ниже).

## 3. Безопасность и наблюдаемость

- Перемещение одного файла = одна транзакция: сбой откатывает только этот файл,
  прогон продолжает остальные (as Transat_Archive); `stop_on_error` прерывает
  при первой ошибке.
- Все значения уходят параметрами, идентификаторы экранируются по диалекту
  источника (`sql_dialect.quote_ident`/`placeholder`).
- Подключение «только для чтения» и роль ниже editor отклоняются
  (`read_only_violation` / `forbidden`).
- Пара таблиц обрабатывается, только если в источнике есть строки файла: пустые
  таблицы (например, `TTS100` в базе только с классической `transat`) не мешают.
- `auto_create` - создать недостающую таблицу-приемник по образцу источника
  (MySQL: `CREATE TABLE ... LIKE`; SQLite: `CREATE TABLE ... AS SELECT ... WHERE 0`;
  MSSQL: `SELECT ... INTO ... WHERE 0` - копия без ключей).

Журналирование (обязательно для каждой операции):

| Событие | Куда |
|---|---|
| Прогон архивации/возврата | `operation_log`, действие `file_archive_archive` / `file_archive_restore` (details: параметры отбора, candidates/moved/failed/rows, статус ok/error) |
| Ошибка одного файла | `error_log`, источник `file_archive.archive` / `file_archive.restore` + **Rocket.Chat** (категория `file_archive`, уровень error) |
| Прогон задания планировщика | `job_runs` (сводка moved/failed/rows/message) + `operation_log` действие `job_run` |
| Ошибка предпросмотра/запуска через API | `error_log`, источник `file_archive.preview` / `file_archive.archive` / `file_archive.restore` |

Категория `file_archive` включается в рассылку Rocket.Chat как остальные
(настройки - страница «Настройки» -> «Интеграция с Rocket.Chat»,
`alerts.categories`; см. docs/rocket-chat-alerts.md).

## 4. REST API

Роутер `/api/file-archive`, тело запросов общее:

```
POST /api/file-archive/{connection_id}/preview
     {direction: "archive"|"restore", older_than_months, keep_last,
      machine_name, machine_type, file_ids, database, tables}
POST /api/file-archive/{connection_id}/archive     (роль editor)
     {..., file_ids, dry_run, auto_create, stop_on_error}
POST /api/file-archive/{connection_id}/restore     (роль editor)
     {..., file_ids, dry_run, stop_on_error}
```

Ответ (модель `FileArchiveResponse`):

```json
{
  "direction": "archive",
  "dry_run": false,
  "candidates": [
    {"file_id": 201, "filename": "T201.mdt", "date": "2024-01-10",
     "machine_name": "Установка T-1", "machine_type": "Transat",
     "machine_ip": "192.168.1.20", "archive": 0,
     "reason": "за пределами 500 свежих; старше 12 мес."}
  ],
  "outcomes": [
    {"file_id": 201, "filename": "T201.mdt", "machine_name": "Установка T-1",
     "machine_type": "Transat", "moved": true, "rows": 3,
     "tables": {"transat": 2, "TTS100": 1}, "error": null}
  ],
  "moved": 1, "failed": 0, "rows": 3,
  "older_than_months": 12, "keep_last": 500,
  "cutoff": "2025-12-14 13:00:00", "duration_ms": 42
}
```

`preview` ничего не меняет; `dry_run` у archive/restore возвращает отчет по
кандидатам без изменения БД. Коды ошибок: `file_archive_table_missing`,
`file_archive_type_unknown`, `file_archive_machine_not_found`,
`measure_files_table_missing`, `read_only_violation` и общие ошибки адаптера.

## 5. Вкладка «Архив файлов»

- выбор подключения (MySQL/MSSQL/SQLite) и базы;
- переключатель направления: «Отправка в архив» / «Возврат из архива»;
- параметры отбора (N месяцев, оставить N свежих, установка, тип) + флажки
  `auto_create` и «прерывать при первой ошибке»;
- «Предпросмотр» - таблица кандидатов с причиной отбора и галочками для
  ручного выбора file_ids;
- «Пробный прогон (dry run)» и выполнение - таблица итогов по каждому файлу
  (строки, таблицы, ошибка) со сводкой;
- «Автоматизация» - создание задания `file_archive` (cron или интервал в часах)
  по текущим параметрам отбора, список заданий с переключателем и «Запустить
  сейчас».

Тип задания `file_archive` доступен и на странице «Задания» (метка
«Архивация файлов установок»).

## 6. Структура кода

| Файл | Назначение |
|---|---|
| `backend/app/services/file_archive.py` | движок: отбор кандидатов, перенос строк, флаги, журналирование, `run_file_archive_job` |
| `backend/app/api/file_archive.py` | REST API (preview/archive/restore) |
| `backend/app/models/file_archive.py` | Pydantic-схемы |
| `backend/app/services/jobs.py` | тип задания `file_archive`: валидация payload (FILE_ARCHIVE_PAYLOAD_KEYS) |
| `backend/app/services/job_runner.py` | ветка выполнения `file_archive` |
| `backend/app/db/init_db.py` | миграция jobs: CHECK допускает `file_archive` |
| `frontend/src/pages/FileArchive.jsx` | вкладка |
| `frontend/src/api/fileArchive.js` | REST-клиент |
| `backend/tests/unit/test_file_archive.py` | тесты (10 сценариев) |
