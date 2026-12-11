import { api } from './client.js';

// REST-клиент моста «файл <-> БД» (Этап 18): запись открытого файла в MySQL
// и обратное преобразование таблицы MySQL в файл, живой лог и журнал.

// Запись открытого файла в таблицу MySQL (в фоне).
export async function runFileToDb(payload) {
  const response = await api.post('/file-bridge/file-to-db', payload);
  return response.data;
}

// Преобразование таблицы MySQL в файл .dbf на сервере (в фоне).
export async function runDbToFile(payload) {
  const response = await api.post('/file-bridge/db-to-file', payload);
  return response.data;
}

// Остановка выполняющегося прогона моста.
export async function stopBridgeRun(runId) {
  const response = await api.post(`/file-bridge/runs/${runId}/stop`);
  return response.data;
}

// Выполняющиеся прогоны моста этого воркера.
export async function fetchRunningBridgeRuns() {
  const response = await api.get('/file-bridge/runs/running');
  return response.data;
}

// Журнал прогонов моста (новые первыми).
export async function fetchBridgeRuns(direction = null) {
  const response = await api.get('/file-bridge/runs', {
    params: direction ? { direction } : {},
  });
  return response.data;
}

// Один прогон журнала со статистикой.
export async function fetchBridgeRun(runId) {
  const response = await api.get(`/file-bridge/runs/${runId}`);
  return response.data;
}

// Удаление одного завершенного прогона из журнала.
export async function deleteBridgeRun(runId) {
  const response = await api.delete(`/file-bridge/runs/${runId}`);
  return response.data;
}

// Очистка журнала прогонов моста (выполняющиеся сохраняются).
export async function clearBridgeRuns() {
  const response = await api.delete('/file-bridge/runs');
  return response.data;
}

// Сводки прогонов в живом буфере моста.
export async function fetchBridgeLiveLogRuns() {
  const response = await api.get('/file-bridge/live-logs');
  return response.data;
}

// Строки живого лога одного прогона (afterSeq - инкрементальная догрузка).
export async function fetchBridgeLiveLogEntries(runId, { afterSeq = 0, limit = 1000 } = {}) {
  const response = await api.get(`/file-bridge/live-logs/${runId}`, {
    params: { after_seq: afterSeq, limit },
  });
  return response.data;
}

// Очистить живой лог одного прогона.
export async function clearBridgeLiveLogRun(runId) {
  const response = await api.delete(`/file-bridge/live-logs/${runId}`);
  return response.data;
}

// Очистить живые логи всех завершенных прогонов моста.
export async function clearBridgeLiveLogs() {
  const response = await api.delete('/file-bridge/live-logs');
  return response.data;
}
