import { api } from './client.js';
import { createJob, fetchJobs, runJobNow, setJobEnabled } from './jobs.js';

// REST-клиент архивации файлов установок (по образцу Transat_Archive):
// предпросмотр кандидатов, отправка в архив, возврат из архива и задания
// автоматизации (тип file_archive: старше N месяцев / оставить N свежих).

function baseParams({ database, olderThanMonths, keepLast, machineName, machineType, fileIds }) {
  const params = {
    older_than_months: Number(olderThanMonths) || 0,
    keep_last: Number(keepLast) || 0,
    machine_name: machineName || '',
    machine_type: machineType || '',
  };
  if (database) params.database = database;
  if (Array.isArray(fileIds) && fileIds.length > 0) params.file_ids = fileIds;
  return params;
}

// Предпросмотр: список файлов, попадающих под параметры, без изменений БД.
// direction: 'archive' - неархивные файлы, 'restore' - архивные.
export async function previewFileArchive(
  connectionId,
  { database, olderThanMonths, keepLast, machineName, machineType, fileIds, direction }
) {
  const response = await api.post(`/file-archive/${connectionId}/preview`, {
    ...baseParams({ database, olderThanMonths, keepLast, machineName, machineType, fileIds }),
    direction: direction === 'restore' ? 'restore' : 'archive',
  });
  return response.data;
}

// Отправка файлов в архив: строки данных -> <таблица>_archive, Archive = 1.
export async function archiveFiles(
  connectionId,
  { database, olderThanMonths, keepLast, machineName, machineType, fileIds, dryRun, autoCreate, stopOnError }
) {
  const response = await api.post(
    `/file-archive/${connectionId}/archive`,
    {
      ...baseParams({ database, olderThanMonths, keepLast, machineName, machineType, fileIds }),
      dry_run: dryRun === true,
      auto_create: autoCreate === true,
      stop_on_error: stopOnError === true,
    },
    { timeout: 300000 }
  );
  return response.data;
}

// Возврат файлов из архива: строки данных -> основные таблицы, Archive = 0.
export async function restoreFiles(
  connectionId,
  { database, olderThanMonths, keepLast, machineName, machineType, fileIds, dryRun, stopOnError }
) {
  const response = await api.post(
    `/file-archive/${connectionId}/restore`,
    {
      ...baseParams({ database, olderThanMonths, keepLast, machineName, machineType, fileIds }),
      dry_run: dryRun === true,
      stop_on_error: stopOnError === true,
    },
    { timeout: 300000 }
  );
  return response.data;
}

// Создание задания автоматизации (тип file_archive): POST /api/jobs.
// scheduleType: 'once' | 'cron' | 'interval'; scheduleValue - ISO-дата,
// cron-выражение или интервал в секундах.
export async function createFileArchiveJob(
  connectionId,
  {
    name,
    scheduleType,
    scheduleValue,
    database,
    olderThanMonths,
    keepLast,
    machineName,
    machineType,
    autoCreate,
    stopOnError,
    enabled,
  }
) {
  const payload = {
    older_than_months: Number(olderThanMonths) || 0,
    keep_last: Number(keepLast) || 0,
    machine_name: machineName || '',
    machine_type: machineType || '',
    auto_create: autoCreate === true,
    stop_on_error: stopOnError === true,
  };
  if (database) payload.database = database;
  return createJob({
    name,
    type: 'file_archive',
    connection_id: Number(connectionId),
    payload,
    schedule_type: scheduleType,
    schedule_value: String(scheduleValue),
    enabled: enabled !== false,
  });
}

// Существующие задания архивации (тип file_archive) для карточки автоматизации.
export async function fetchFileArchiveJobs() {
  const jobs = await fetchJobs();
  return jobs.filter((job) => job.type === 'file_archive');
}

export { runJobNow, setJobEnabled };
