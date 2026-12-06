import { api } from './client.js';

// Слой доступа к данным таблиц: чтение страниц (P2.1) и пакетные изменения (P2.2).

export async function fetchRows(connectionId, params) {
  // params: { database, table, page, pageSize, search }
  const response = await api.post('/connections/' + connectionId + '/rows', {
    database: params.database || null,
    table: params.table,
    page: params.page,
    page_size: params.pageSize,
    sort: [],
    filters: [],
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
