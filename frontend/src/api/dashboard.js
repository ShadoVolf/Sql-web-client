import { api } from './client.js';

// Слой доступа к данным дашборда мониторинга (P7.3).

// Все метрики одним ответом: статусы серверов, время доступа, задания, синхронизации,
// последние ошибки, сводка операций.
export async function fetchDashboard() {
  const response = await api.get('/dashboard');
  return response.data;
}
