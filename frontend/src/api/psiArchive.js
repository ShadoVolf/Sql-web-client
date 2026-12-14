import { api } from './client.js';

// REST-клиент архива ПСИ | Протоколы (по образцу Transat_Archive, но в
// архив уходят только выбранные протоколы): предпросмотр карточек,
// отправка выбранных протоколов из psidata/psidatatemp в
// psidata_archive/psidatatemp_archive и возврат обратно.

function baseParams({ database, tables, keyColumn }) {
  const params = {};
  if (database) params.database = database;
  if (tables && Object.keys(tables).length > 0) params.tables = tables;
  if (keyColumn) params.key_column = keyColumn;
  return params;
}

// Предпросмотр: карточки протоколов без изменений БД.
// direction: 'archive' - строки psidata, 'restore' - архивные строки.
export async function previewPsiArchive(
  connectionId,
  { database, tables, keyColumn, direction, limit }
) {
  const response = await api.post(`/psi-archive/${connectionId}/preview`, {
    ...baseParams({ database, tables, keyColumn }),
    direction: direction === 'restore' ? 'restore' : 'archive',
    limit: Number(limit) || 1000,
  });
  return response.data;
}

// Отправка выбранных протоколов в архив:
// строки psidata/psidatatemp -> psidata_archive/psidatatemp_archive.
export async function archiveProtocols(
  connectionId,
  { database, tables, keyColumn, rowIds, dryRun, autoCreate, stopOnError }
) {
  const response = await api.post(
    `/psi-archive/${connectionId}/archive`,
    {
      ...baseParams({ database, tables, keyColumn }),
      row_ids: rowIds,
      dry_run: dryRun === true,
      auto_create: autoCreate === true,
      stop_on_error: stopOnError === true,
    },
    { timeout: 300000 }
  );
  return response.data;
}

// Возврат выбранных протоколов из архива: строки -> основные таблицы.
export async function restoreProtocols(
  connectionId,
  { database, tables, keyColumn, rowIds, dryRun, stopOnError }
) {
  const response = await api.post(
    `/psi-archive/${connectionId}/restore`,
    {
      ...baseParams({ database, tables, keyColumn }),
      row_ids: rowIds,
      dry_run: dryRun === true,
      stop_on_error: stopOnError === true,
    },
    { timeout: 300000 }
  );
  return response.data;
}
