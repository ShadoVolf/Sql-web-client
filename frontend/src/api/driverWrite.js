import { api } from './client.js';

// REST-клиент драйверной записи файлов установок в БД (Этап 19):
// KH7700/TTS100/W2200/Saunders по логике Main/servlets/SyncFiles.

// Каталог драйверов: форматы, таблицы по умолчанию (для переопределения оператором).
export async function fetchDrivers() {
  const response = await api.get('/driver-write/drivers');
  return response.data;
}

// Таблицы драйвера по умолчанию.
export async function fetchDriverTables(driver) {
  const response = await api.get(`/driver-write/drivers/${driver}/tables`);
  return response.data;
}

// Справочник установок приемника: оператор выбирает по Name,
// Machine = machines.IP, M_Type = machines.M_Type.
export async function fetchDriverMachines(dbConnectionId, machinesTable = null) {
  const response = await api.get('/driver-write/machines', {
    params: { db_connection_id: dbConnectionId, machines_table: machinesTable || undefined },
  });
  return response.data;
}

// Запуск драйверной записи файла в БД (в фоне).
export async function runDriverWrite(payload) {
  const response = await api.post('/driver-write/run', payload);
  return response.data;
}

// Остановка выполняющегося прогона.
export async function stopDriverRun(runId) {
  const response = await api.post(`/driver-write/runs/${runId}/stop`);
  return response.data;
}

// Выполняющиеся прогоны этого воркера.
export async function fetchRunningDriverRuns() {
  const response = await api.get('/driver-write/runs/running');
  return response.data;
}

// Журнал прогонов (новые первыми).
export async function fetchDriverRuns() {
  const response = await api.get('/driver-write/runs');
  return response.data;
}

// Один прогон журнала со статистикой.
export async function fetchDriverRun(runId) {
  const response = await api.get(`/driver-write/runs/${runId}`);
  return response.data;
}

// Удаление одного завершенного прогона из журнала.
export async function deleteDriverRun(runId) {
  const response = await api.delete(`/driver-write/runs/${runId}`);
  return response.data;
}

// Очистка журнала (выполняющиеся сохраняются).
export async function clearDriverRuns() {
  const response = await api.delete('/driver-write/runs');
  return response.data;
}

// Сводки прогонов в живом буфере драйверной записи.
export async function fetchDriverLiveLogRuns() {
  const response = await api.get('/driver-write/live-logs');
  return response.data;
}

// Строки живого лога одного прогона (afterSeq - инкрементальная догрузка).
export async function fetchDriverLiveLogEntries(runId, { afterSeq = 0, limit = 1000 } = {}) {
  const response = await api.get(`/driver-write/live-logs/${runId}`, {
    params: { after_seq: afterSeq, limit },
  });
  return response.data;
}

// Очистить живой лог одного прогона.
export async function clearDriverLiveLogRun(runId) {
  const response = await api.delete(`/driver-write/live-logs/${runId}`);
  return response.data;
}

// Очистить живые логи всех завершенных прогонов драйверной записи.
export async function clearDriverLiveLogs() {
  const response = await api.delete('/driver-write/live-logs');
  return response.data;
}
