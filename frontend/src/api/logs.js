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

// Журнал входов: события login/logout/refresh/login_failed (P8.7).
export async function fetchLogins(filters = {}) {
  const { user, event, dateFrom, dateTo, limit, offset } = filters;
  const response = await api.get(
    '/logs/logins' +
      toQuery({
        user,
        event,
        date_from: dateFrom,
        date_to: dateTo,
        limit,
        offset,
      })
  );
  return response.data;
}

// Ссылка на CSV-экспорт журнала входов с теми же фильтрами (P8.7).
export function loginsCsvUrl(filters = {}) {
  return '/api/logs/logins/export' + toQuery(filters);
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

// Очистка журнала операций; before='YYYY-MM-DD' - только записи старше даты (Этап 12).
export async function clearOperationLog(before = null) {
  const response = await api.delete('/logs/operations', {
    params: before ? { before } : {},
  });
  return response.data;
}

// Очистка журнала ошибок (Этап 12).
export async function clearErrorLog(before = null) {
  const response = await api.delete('/logs/errors', {
    params: before ? { before } : {},
  });
  return response.data;
}

// Очистка журнала входов (Этап 12).
export async function clearLoginLog(before = null) {
  const response = await api.delete('/logs/logins', {
    params: before ? { before } : {},
  });
  return response.data;
}

// Очистка всех журналов одним действием (Этап 12).
export async function clearAllLogs(before = null) {
  const response = await api.delete('/logs/all', {
    params: before ? { before } : {},
  });
  return response.data;
}
