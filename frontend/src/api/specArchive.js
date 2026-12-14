import { api } from './client.js';

// REST-клиент архива спецификаций (по образцу Transat_Archive, но в архив
// уходят только выбранные строки): предпросмотр карточек, отправка
// выбранных спецификаций в specification_archive и возврат обратно.

function baseParams({ database, tables, keyColumn }) {
  const params = {};
  if (database) params.database = database;
  if (tables && Object.keys(tables).length > 0) params.tables = tables;
  if (keyColumn) params.key_column = keyColumn;
  return params;
}

// Предпросмотр: карточки строк без изменений БД.
// direction: 'archive' - строки основной таблицы, 'restore' - архивные.
export async function previewSpecArchive(
  connectionId,
  { database, tables, keyColumn, direction, limit }
) {
  const response = await api.post(`/spec-archive/${connectionId}/preview`, {
    ...baseParams({ database, tables, keyColumn }),
    direction: direction === 'restore' ? 'restore' : 'archive',
    limit: Number(limit) || 1000,
  });
  return response.data;
}

// Отправка выбранных спецификаций в архив: строки -> specification_archive.
export async function archiveSpecifications(
  connectionId,
  { database, tables, keyColumn, rowIds, dryRun, autoCreate, stopOnError }
) {
  const response = await api.post(
    `/spec-archive/${connectionId}/archive`,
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

// Возврат выбранных спецификаций из архива: строки -> основная таблица.
export async function restoreSpecifications(
  connectionId,
  { database, tables, keyColumn, rowIds, dryRun, stopOnError }
) {
  const response = await api.post(
    `/spec-archive/${connectionId}/restore`,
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
