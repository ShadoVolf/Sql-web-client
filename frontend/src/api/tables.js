import { api } from './client.js';

// Слой доступа к данным таблиц: чтение страниц (P2.1, P2.7) и пакетные изменения (P2.2).
export async function fetchRows(connectionId, params) {
  // params: { database, table, page, pageSize, sort, filters, search }
  const response = await api.post('/connections/' + connectionId + '/rows', {
    database: params.database || null,
    table: params.table,
    page: params.page,
    page_size: params.pageSize,
    sort: params.sort || [],
    filters: params.filters || [],
    search: params.search || '',
  });
  return response.data;
}

export async function saveChanges(connectionId, payload) {
  // payload: { database, table, updates, inserts, deletes }
  // Пакет отправляется одной транзакцией: ошибка любой строки откатывает все.
  const response = await api.post('/connections/' + connectionId + '/changes', {
    database: payload.database || null,
    table: payload.table,
    updates: payload.updates,
    inserts: payload.inserts,
    deletes: payload.deletes,
  });
  return response.data;
}

export async function fetchTableStructure(connectionId, params) {
  const response = await api.get('/connections/' + connectionId + '/structure', {
    params: {
      table: params.table,
      database: params.database || undefined,
    },
  });
  return response.data;
}

// --- Редактор BLOB-полей (Этап 36) -------------------------------------

// Читает одну BLOB-ячейку по ключу строки: содержимое приходит как base64.
export async function readBlobCell(connectionId, payload) {
  // payload: { database, table, column, key }
  const response = await api.post(
    '/connections/' + connectionId + '/blob',
    {
      database: payload.database || null,
      table: payload.table,
      column: payload.column,
      key: payload.key,
    },
    { timeout: 120000 }
  );
  return response.data;
}

// Записывает одну BLOB-ячейку: base64 или NULL (isNull=true).
export async function writeBlobCell(connectionId, payload) {
  // payload: { database, table, column, key, isNull, dataBase64 }
  const response = await api.post(
    '/connections/' + connectionId + '/blob/write',
    {
      database: payload.database || null,
      table: payload.table,
      column: payload.column,
      key: payload.key,
      is_null: Boolean(payload.isNull),
      data_base64: payload.dataBase64 || '',
    },
    { timeout: 120000 }
  );
  return response.data;
}

export async function exportTableCsv(connectionId, params) {
  const response = await api.post(
    '/connections/' + connectionId + '/export/csv',
    {
      database: params.database || null,
      table: params.table,
      sort: params.sort || [],
      filters: params.filters || [],
      search: params.search || '',
    },
    { responseType: 'blob' }
  );
  const blob = new Blob([response.data], { type: 'text/csv;charset=utf-8;' });
  const url = window.URL.createObjectURL(blob);
  const link = document.createElement('a');
  link.href = url;
  link.download = (params.table || 'export') + '.csv';
  document.body.appendChild(link);
  link.click();
  document.body.removeChild(link);
  window.URL.revokeObjectURL(url);
}

// Экспорт текущей выборки таблицы в Excel .xlsx (Этап 25)
export async function exportTableXlsx(connectionId, params) {
  const response = await api.post(
    '/connections/' + connectionId + '/export/xlsx',
    {
      database: params.database || null,
      table: params.table,
      sort: params.sort || [],
      filters: params.filters || [],
      search: params.search || '',
    },
    { responseType: 'blob' }
  );
  const blob = new Blob(
    [response.data],
    { type: 'application/vnd.openxmlformats-officedocument.spreadsheetml.sheet' }
  );
  const url = window.URL.createObjectURL(blob);
  const link = document.createElement('a');
  link.href = url;
  link.download = (params.table || 'export') + '.xlsx';
  document.body.appendChild(link);
  link.click();
  document.body.removeChild(link);
  window.URL.revokeObjectURL(url);
}
