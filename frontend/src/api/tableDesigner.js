import { api } from './client.js';

// Слой доступа к API дизайнера таблиц (Этап 23 + Этап 29: изменение структуры).

// Типы колонок, предлагаемые редактором. Отображение в SQL-тип конкретной
// СУБД выполняет бэкенд (services/create_table.py), фронт знает только
// семантические типы и параметры (длина / точность / масштаб).
export const COLUMN_TYPES = [
  { value: 'int', label: 'Целое (INT)', hasLength: false, hasPrecision: false },
  { value: 'bigint', label: 'Большое целое (BIGINT)', hasLength: false, hasPrecision: false },
  { value: 'smallint', label: 'Малое целое (SMALLINT)', hasLength: false, hasPrecision: false },
  { value: 'decimal', label: 'Точное число (DECIMAL)', hasLength: false, hasPrecision: true },
  { value: 'float', label: 'Дробное (FLOAT/DOUBLE)', hasLength: false, hasPrecision: false },
  { value: 'boolean', label: 'Логическое (BOOL)', hasLength: false, hasPrecision: false },
  { value: 'varchar', label: 'Строка ограниченной длины (VARCHAR)', hasLength: true, hasPrecision: false },
  { value: 'text', label: 'Длинный текст (TEXT)', hasLength: false, hasPrecision: false },
  { value: 'date', label: 'Дата (DATE)', hasLength: false, hasPrecision: false },
  { value: 'time', label: 'Время (TIME)', hasLength: false, hasPrecision: false },
  { value: 'datetime', label: 'Дата и время (DATETIME)', hasLength: false, hasPrecision: false },
  { value: 'blob', label: 'Двоичные данные (BLOB)', hasLength: false, hasPrecision: false },
];

// Создание таблицы: бэкенд валидирует колонки, строит DDL под диалект
// выбранного подключения и выполняет его одной транзакцией.
export async function createTable(connectionId, payload) {
  // payload: { database, table, columns: [{ name, base_type, length,
  // precision, scale, primary_key, nullable, unique, autoincrement, default }] }
  const response = await api.post('/connections/' + connectionId + '/create-table', {
    database: payload.database || null,
    table: payload.table,
    columns: payload.columns,
  });
  return response.data;
}

// Предпросмотр DDL без выполнения (Этап 29): та же валидация и сборка
// CREATE TABLE под диалект, но оператор не отправляется в СУБД.
export async function previewCreateDdl(connectionId, payload) {
  const response = await api.post('/connections/' + connectionId + '/ddl-preview', {
    database: payload.database || null,
    table: payload.table,
    columns: payload.columns,
  });
  return response.data;
}

// Изменение структуры существующей таблицы (Этап 29): сервер сравнивает
// целевую структуру с текущей и выполняет только нужные ALTER-операторы.
// payload: { database, table, new_name, columns, dry_run }
export async function alterTable(connectionId, payload) {
  const response = await api.post('/connections/' + connectionId + '/alter-table', {
    database: payload.database || null,
    table: payload.table,
    new_name: payload.new_name || null,
    columns: payload.columns,
    dry_run: Boolean(payload.dry_run),
  });
  return response.data;
}

// Очистка таблицы (задача 18, дополнение): все строки удаляются, структура
// сохраняется. MySQL/MSSQL - TRUNCATE TABLE, остальные СУБД - DELETE FROM;
// use_delete принудительно выбирает DELETE FROM (MSSQL с внешними ключами).
// payload: { database, table, use_delete, dry_run }
export async function truncateTable(connectionId, payload) {
  const response = await api.post('/connections/' + connectionId + '/truncate-table', {
    database: payload.database || null,
    table: payload.table,
    use_delete: Boolean(payload.use_delete),
    dry_run: Boolean(payload.dry_run),
  });
  return response.data;
}

// Удаление таблицы целиком (структура + данные). Необратимая операция:
// интерфейс подтверждает её вводом имени таблицы.
// payload: { database, table, dry_run }
export async function dropTable(connectionId, payload) {
  const response = await api.post('/connections/' + connectionId + '/drop-table', {
    database: payload.database || null,
    table: payload.table,
    dry_run: Boolean(payload.dry_run),
  });
  return response.data;
}

// Существующие таблицы базы - чтобы предупредить о конфликте имен до отправки.
export async function fetchExistingTables(connectionId, database) {
  const response = await api.get('/connections/' + connectionId + '/tables', {
    params: database ? { database } : {},
  });
  return response.data;
}

// Структура существующей таблицы (колонки, ключ, индексы, DDL).
export async function fetchTableStructure(connectionId, params) {
  const response = await api.get('/connections/' + connectionId + '/structure', {
    params: {
      table: params.table,
      database: params.database || undefined,
    },
  });
  return response.data;
}

// Обратное отображение SQL-типа СУБД в тип редактора: нужно, чтобы загрузить
// структуру существующей таблицы в визуальный редактор колонок.
export function baseTypeFromSqlType(sqlType) {
  const type = String(sqlType || '').toLowerCase();
  if (/tinyint\(1\)|bit|bool/.test(type)) return { base_type: 'boolean', length: null, precision: null, scale: null };
  if (/bigint/.test(type)) return { base_type: 'bigint', length: null, precision: null, scale: null };
  if (/smallint/.test(type)) return { base_type: 'smallint', length: null, precision: null, scale: null };
  if (/int/.test(type)) return { base_type: 'int', length: null, precision: null, scale: null };
  if (/decimal|numeric/.test(type)) {
    const match = type.match(/\((\d+)\s*,\s*(\d+)\)/);
    return {
      base_type: 'decimal',
      length: null,
      precision: match ? Number(match[1]) : 10,
      scale: match ? Number(match[2]) : 0,
    };
  }
  if (/double|float|real/.test(type)) return { base_type: 'float', length: null, precision: null, scale: null };
  if (/datetime|timestamp/.test(type)) return { base_type: 'datetime', length: null, precision: null, scale: null };
  if (/date/.test(type)) return { base_type: 'date', length: null, precision: null, scale: null };
  if (/\btime\b/.test(type)) return { base_type: 'time', length: null, precision: null, scale: null };
  if (/blob|binary|image/.test(type)) return { base_type: 'blob', length: null, precision: null, scale: null };
  if (/varchar|nvarchar|character|char/.test(type)) {
    const match = type.match(/\((\d+)\)/);
    return { base_type: 'varchar', length: match ? Number(match[1]) : 255, precision: null, scale: null };
  }
  return { base_type: 'text', length: null, precision: null, scale: null };
}

// Убирает обрамление у значения DEFAULT из метаданных СУБД: кавычки строк.
export function stripDefaultQuotes(value) {
  if (value === null || value === undefined) return '';
  let text = String(value);
  if (text.length >= 2 && text[0] === "'" && text[text.length - 1] === "'") {
    text = text.slice(1, -1);
  }
  return text.replace(/''/g, "'");
}

// Копирование текста в буфер обмена: современный API с запасными вариантами
// (скрытое поле + execCommand для старых браузеров; при полном запрете
// возвращает false - вызывающий код может выделить текст для Ctrl+C).
export async function copyTextToClipboard(text) {
  if (navigator.clipboard && window.isSecureContext) {
    try {
      await navigator.clipboard.writeText(text);
      return true;
    } catch (err) {
      // переходим к запасному варианту
    }
  }
  const area = document.createElement('textarea');
  area.value = text;
  area.style.position = 'fixed';
  area.style.opacity = '0';
  document.body.appendChild(area);
  area.focus();
  area.select();
  let ok = false;
  try {
    ok = document.execCommand('copy');
  } catch (err) {
    ok = false;
  }
  document.body.removeChild(area);
  return ok;
}

// Запасной вариант при запрете буфера обмена: выделяет текст элемента, чтобы
// пользователь скопировал его сам (Ctrl+C / Cmd+C).
export function selectElementText(element) {
  if (!element || !window.getSelection || !document.createRange) return false;
  const range = document.createRange();
  range.selectNodeContents(element);
  const selection = window.getSelection();
  selection.removeAllRanges();
  selection.addRange(range);
  return selection.toString().length > 0;
}

// Скачивание текста как файла (SQL-скрипт создания таблицы и т.п.).
export function downloadTextFile(text, filename, mime = 'text/plain;charset=utf-8') {
  const blob = new Blob([text], { type: mime });
  const url = window.URL.createObjectURL(blob);
  const link = document.createElement('a');
  link.href = url;
  link.download = filename;
  document.body.appendChild(link);
  link.click();
  document.body.removeChild(link);
  window.URL.revokeObjectURL(url);
}
