import { api } from './client.js';

// Слой доступа к данным синхронизаций (Этап 6).

// Список задач синхронизации.
export async function fetchSyncTasks() {
  const response = await api.get('/sync/tasks');
  return response.data;
}

// Создание задачи синхронизации (P6.1).
export async function createSyncTask(payload) {
  const response = await api.post('/sync/tasks', payload);
  return response.data;
}

// Пакетное создание задач по нескольким таблицам (мультивыбор).
// Пустая таблица приемника подбирается автоматически по совпадению имени базы
// и таблицы; при run=true созданные задачи сразу прогоняются.
export async function createSyncTasksBatch(payload) {
  const response = await api.post('/sync/tasks/batch', payload, { timeout: 600000 });
  return response.data;
}

// Частичное обновление задачи.
export async function updateSyncTask(taskId, payload) {
  const response = await api.patch('/sync/tasks/' + taskId, payload);
  return response.data;
}

// Включение или выключение задачи.
export async function setSyncTaskEnabled(taskId, enabled) {
  return updateSyncTask(taskId, { enabled });
}

// Удаление задачи.
export async function deleteSyncTask(taskId) {
  await api.delete('/sync/tasks/' + taskId);
  return true;
}

// Сравнение структур таблиц до сохранения задачи (P6.2).
export async function compareStructures(payload) {
  const response = await api.post('/sync/compare', payload, { timeout: 60000 });
  return response.data;
}

// Сравнение структур сохраненной задачи.
export async function compareSyncTask(taskId) {
  const response = await api.post('/sync/tasks/' + taskId + '/compare', undefined, {
    timeout: 60000,
  });
  return response.data;
}

// Ручной запуск синхронизации (P6.4-P6.7). options.stop_on_error - переопределение
// опции задачи «остановка при ошибке» для этого прогона (Этап 12).
export async function runSyncTask(taskId, options = undefined) {
  const response = await api.post('/sync/tasks/' + taskId + '/run', options || undefined);
  return response.data;
}

// Пробный прогон без записи в приемник (P6.13).
export async function dryRunSyncTask(taskId, options = undefined) {
  const response = await api.post('/sync/tasks/' + taskId + '/dry-run', options || undefined);
  return response.data;
}

// Остановка прогона в процессе (Этап 12): движок завершает прогон между пакетами.
export async function stopSyncRun(runId) {
  const response = await api.post('/sync/runs/' + runId + '/stop');
  return response.data;
}

// Активные прогоны этого воркера (для кнопки «Остановить»).
export async function fetchRunningSyncRuns() {
  const response = await api.get('/sync/runs/running');
  return response.data;
}

// Удаление одного прогона из журнала вместе со строками деталей (Этап 12).
export async function deleteSyncRun(runId) {
  const response = await api.delete('/sync/runs/' + runId);
  return response.data;
}

// Очистка журнала прогонов синхронизации; выполняющиеся прогоны сохраняются (Этап 12).
export async function clearSyncRuns(syncTaskId = null) {
  const response = await api.delete('/sync/runs', {
    params: syncTaskId ? { sync_task_id: syncTaskId } : {},
  });
  return response.data;
}

// Журнал прогонов: всех задач или одной (P6.10, P6.12).
export async function fetchSyncRuns(syncTaskId) {
  const response = await api.get('/sync/runs', {
    params: syncTaskId ? { sync_task_id: syncTaskId } : {},
  });
  return response.data;
}

// Один прогон со статистикой.
export async function fetchSyncRun(runId) {
  const response = await api.get('/sync/runs/' + runId);
  return response.data;
}

// Детальный журнал прогона по строкам и операциям (P6.10, P6.12).
export async function fetchSyncRunDetails(runId, params = {}) {
  const response = await api.get('/sync/runs/' + runId + '/details', {
    params: {
      level: params.level || undefined,
      action: params.action || undefined,
      limit: params.limit || 200,
      offset: params.offset || 0,
    },
  });
  return response.data;
}



// ---------- Живой лог процессов синхронизации ----------

// Сводки прогонов в живом журнале (для под-вкладок по задачам).
export async function fetchLiveLogRuns(syncTaskId = null) {
  const response = await api.get('/sync/live-logs', {
    params: syncTaskId ? { sync_task_id: syncTaskId } : {},
  });
  return response.data;
}

// Строки живого лога одного прогона (after_seq - инкрементальная дозагрузка).
export async function fetchLiveLogEntries(runId, { afterSeq = 0, limit = 1000 } = {}) {
  const response = await api.get('/sync/live-logs/' + runId, {
    params: { after_seq: afterSeq, limit },
  });
  return response.data;
}

// Очистить живой лог одного прогона.
export async function clearLiveLogRun(runId) {
  const response = await api.delete('/sync/live-logs/' + runId);
  return response.data;
}

// Очистить живые логи всех прогонов задачи.
export async function clearLiveLogTask(taskId) {
  const response = await api.delete('/sync/live-logs/task/' + taskId);
  return response.data;
}


// ---------- Синхронизация баз целиком (P6.15) ----------

// План синхронизации баз: сравнение списков таблиц без изменений (P6.15).
export async function planDatabaseSync(payload) {
  const response = await api.post('/sync/database/plan', payload, { timeout: 120000 });
  return response.data;
}

// Применение: создание таблиц, задач и (опционально) перенос данных (P6.15).
export async function applyDatabaseSync(payload) {
  const response = await api.post('/sync/database/apply', payload, { timeout: 600000 });
  return response.data;
}

