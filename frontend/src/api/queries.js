import { api } from './client.js';

// REST-клиент режима SQL-запросов, сценариев и истории (Этап 3).

function requestTimeoutConfig(payload) {
  const ms = Number(payload?.timeout_ms);
  return {
    timeout: Number.isFinite(ms) && ms > 0 ? Math.max(30000, ms + 5000) : 35000,
  };
}

export async function fetchConnections() {
  const response = await api.get('/connections');
  return response.data;
}

// Лёгкий список баз выбранного подключения (без таблиц и колонок):
// питает выпадающий список БД на странице запросов. Дерево /tree
// тяжёлое (все колонки всех таблиц всех баз), на MSSQL грузится
// секунды - держать на нём выбор БД нельзя (Этап 22.2).
export async function fetchDatabases(connectionId) {
  const response = await api.get('/connections/' + connectionId + '/databases');
  return response.data;
}

// Дерево подключения: базы -> таблицы -> колонки. includeColumns=false -
// легкий вариант без колонок (1 запрос на базу): мастеру синхронизации
// колонки не нужны (их дает «Сравнить структуры»), а полное дерево на
// MSSQL грузится дольше таймаута запроса (задача 6.2).
export async function fetchConnectionTree(connectionId, { includeColumns = true, timeout } = {}) {
  const response = await api.get('/connections/' + connectionId + '/tree', {
    params: { include_columns: includeColumns !== false },
    ...(timeout ? { timeout } : {}),
  });
  return response.data;
}

export async function fetchQueryLimits() {
  const response = await api.get('/queries/limits');
  return response.data;
}

export async function executeQuery(connectionId, payload) {
  const response = await api.post(
    '/connections/' + connectionId + '/query',
    payload,
    requestTimeoutConfig(payload)
  );
  return response.data;
}

export async function executeScript(connectionId, payload) {
  const response = await api.post(
    '/connections/' + connectionId + '/script',
    payload,
    requestTimeoutConfig(payload)
  );
  return response.data;
}

export async function cancelQuery(queryId) {
  const response = await api.post('/queries/' + queryId + '/cancel');
  return response.data;
}

export async function fetchQueryHistory(connectionId) {
  const response = await api.get('/queries/history', {
    params: {
      connection_id: connectionId || undefined,
      limit: 50,
    },
  });
  return response.data;
}

export async function rerunQueryHistory(historyId, payload = {}) {
  const response = await api.post(
    '/queries/history/' + historyId + '/rerun',
    payload,
    requestTimeoutConfig(payload)
  );
  return response.data;
}

export async function explainQuery(connectionId, payload) {
  const response = await api.post(
    '/connections/' + connectionId + '/explain',
    payload,
    requestTimeoutConfig(payload)
  );
  return response.data;
}

export async function exportQueryResult(format, payload) {
  const response = await api.post(
    '/queries/export',
    {
      format,
      columns: payload.columns || [],
      rows: payload.rows || [],
      filename: payload.filename || 'query_result',
      connection_id: payload.connectionId ? Number(payload.connectionId) : null,
    },
    { responseType: 'blob' }
  );

  const mime =
    format === 'xlsx'
      ? 'application/vnd.openxmlformats-officedocument.spreadsheetml.sheet'
      : 'text/csv;charset=utf-8;';
  const blob = new Blob([response.data], { type: mime });
  const url = window.URL.createObjectURL(blob);
  const link = document.createElement('a');
  link.href = url;
  link.download = (payload.filename || 'query_result') + '.' + format;
  document.body.appendChild(link);
  link.click();
  document.body.removeChild(link);
  window.URL.revokeObjectURL(url);
}
