import { api } from './client.js';

// Слой доступа к перекрестной синхронизации MSSQL <-> MySQL (Этап 12).
// Логика - перенос Admin/DB/Sync из Java-проекта Main: статусы таблиц по
// числу строк, дозаливка новых строк (addrows), полная перезаливка (full),
// upsert по ключу; живой лог, журнал прогонов, остановка в процессе.

// Статус синхронизации таблиц: строки, процент, рекомендованный режим.
// tables=[] - проверить все таблицы источника.
export async function fetchCrossStatus(source, target, tables = []) {
  const response = await api.post('/cross-sync/status', { source, target, tables }, {
    timeout: 120000,
  });
  return response.data;
}

// Запуск перекрестной синхронизации списка таблиц (фоновый прогон).
export async function runCrossSync(payload) {
  const response = await api.post('/cross-sync/run', payload, { timeout: 60000 });
  return response.data;
}

// Остановка активного прогона в процессе.
export async function stopCrossRun(runId) {
  const response = await api.post('/cross-sync/runs/' + runId + '/stop');
  return response.data;
}

// Журнал прогонов перекрестной синхронизации (новые первыми).
export async function fetchCrossRuns(limit = 50) {
  const response = await api.get('/cross-sync/runs', { params: { limit } });
  return response.data;
}

// Очистка журнала прогонов; выполняющиеся прогоны сохраняются.
export async function clearCrossRuns() {
  const response = await api.delete('/cross-sync/runs');
  return response.data;
}

// Сводки прогонов в живом буфере.
export async function fetchCrossLiveLogs() {
  const response = await api.get('/cross-sync/live-logs');
  return response.data;
}

// Строки живого лога прогона (afterSeq - инкрементальная дозагрузка).
export async function fetchCrossLiveLogEntries(runId, { afterSeq = 0, limit = 1000 } = {}) {
  const response = await api.get('/cross-sync/live-logs/' + runId, {
    params: { after_seq: afterSeq, limit },
  });
  return response.data;
}

// Очистить живой лог одного прогона.
export async function clearCrossLiveLog(runId) {
  const response = await api.delete('/cross-sync/live-logs/' + runId);
  return response.data;
}

// Сопоставление полей таблицы без запуска прогона (Этап 14): map-таблица
// с полями в одной из баз, встроенная карта LotsFields (LotRK), позиционное
// слияние по колонкам (getTableFields из SyncLots.java), по именам.
export async function fetchCrossFieldMap({ sourceId, targetId, table, targetTable, sourceDb, targetDb }) {
  const response = await api.get('/cross-sync/field-map', {
    params: {
      source_id: sourceId,
      target_id: targetId,
      table,
      target_table: targetTable || undefined,
      source_db: sourceDb || undefined,
      target_db: targetDb || undefined,
    },
  });
  return response.data;
}
