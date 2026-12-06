import { api } from './client.js';

// REST-клиент режима SQL-запросов, сценариев и истории (Этап 3).
export async function fetchConnections() {
  const response = await api.get('/connections');
  return response.data;
}

export async function fetchConnectionTree(connectionId) {
  const response = await api.get('/connections/' + connectionId + '/tree', {
    params: { include_columns: true },
  });
  return response.data;
}

export async function executeQuery(connectionId, payload) {
  const response = await api.post('/connections/' + connectionId + '/query', payload);
  return response.data;
}

export async function executeScript(connectionId, payload) {
  const response = await api.post('/connections/' + connectionId + '/script', payload);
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
  const response = await api.post('/queries/history/' + historyId + '/rerun', payload);
  return response.data;
}

export async function explainQuery(connectionId, payload) {
  const response = await api.post('/connections/' + connectionId + '/explain', payload);
  return response.data;
}
