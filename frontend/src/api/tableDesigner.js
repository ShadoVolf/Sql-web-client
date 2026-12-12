import { api } from './client.js';

// Слой доступа к API создания таблиц из визуального редактора (Этап 23).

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

// Существующие таблицы базы - чтобы предупредить о конфликте имен до отправки.
export async function fetchExistingTables(connectionId, database) {
  const response = await api.get('/connections/' + connectionId + '/tables', {
    params: database ? { database } : {},
  });
  return response.data;
}
