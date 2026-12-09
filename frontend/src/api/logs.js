import { api } from './client.js';

// Слой доступа к данным журналов операций и ошибок (P7.4-P7.6).

// Собирает строку запроса из объекта фильтров, пропуская пустые значения.
function toQuery(filters) {
  const params = new URLSearchParams();
  Object.entries(filters || {}).forEach(([key, value]) => {
    if (value !== undefined && value !== null && value !== '') {
      params.set(key, String(value));
    }
  });
  const query = params.toString();
  return query ? '?' + query : '';
}

// Записи журнала операций с фильтрами: user, connectionId, action, status, dateFrom, dateTo.
export async function fetchOperations(filters = {}) {
  const { user, connectionId, action, status, dateFrom, dateTo, limit, offset } = filters;
  const response = await api.get(
    '/logs/operations' +
      toQuery({
        user,
        connection_id: connectionId,
        action,
        status,
        date_from: dateFrom,
        date_to: dateTo,
        limit,
        offset,
      })
  );
  return response.data;
}

// Записи журнала ошибок с фильтрами: user, connectionId, source, dateFrom, dateTo.
export async function fetchErrors(filters = {}) {
  const { user, connectionId, source, dateFrom, dateTo, limit, offset } = filters;
  const response = await api.get(
    '/logs/errors' +
      toQuery({
        user,
        connection_id: connectionId,
        source,
        date_from: dateFrom,
        date_to: dateTo,
        limit,
        offset,
      })
  );
  return response.data;
}

// Значения для выпадающих списков фильтров.
export async function fetchLogsMeta() {
  const response = await api.get('/logs/meta');
  return response.data;
}

// Ссылка на CSV-экспорт журнала операций с теми же фильтрами (P7.5).
export function operationsCsvUrl(filters = {}) {
  return '/api/logs/operations/export' + toQuery(filters);
}

// Ссылка на CSV-экспорт журнала ошибок с теми же фильтрами (P7.5).
export function errorsCsvUrl(filters = {}) {
  return '/api/logs/errors/export' + toQuery(filters);
}

// Ручной запуск ротации журналов: архивация по месяцам, лимит размера БД (P7.6).
export async function rotateLogs() {
  const response = await api.post('/logs/rotate');
  return response.data;
}
