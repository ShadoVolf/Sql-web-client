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
