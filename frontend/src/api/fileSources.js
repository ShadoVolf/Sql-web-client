import { api } from './client.js';

// REST-клиент просмотра содержимого файлов-источников MDB/MDT/DBF (Этап 21).
// Типы файлов: MDB - данные W2200 (Saunders), MDT - данные TTS100 (Transat),
// DBF - данные KH7700; основные параметры Позиции | Temp | Freq | R | Q |
// C0 | C1 | L | Rsp1 | Frsp1.

export async function fetchFileSourceTables(connectionId) {
  const response = await api.get(`/file-sources/${connectionId}/tables`);
  return response.data;
}

export async function fetchFileSourceData(
  connectionId,
  { table, limit } = {}
) {
  const params = {};
  if (table) params.table = table;
  if (limit) params.limit = limit;
  const response = await api.get(`/file-sources/${connectionId}/data`, { params });
  return response.data;
}
