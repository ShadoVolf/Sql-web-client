import { api } from './client.js';

// Слой доступа к API записи структуры таблиц в таблицу БД (Этап 30).

// Запись выбранных таблиц (с данными или без) в таблицу-приёмник другой БД.
// payload: {
//   sources: [{ connection_id, database, table, include_data }],
//   target: { connection_id, database, table, mode: 'append'|'replace', auto_create }
// }
export async function saveTablesToArchive(payload) {
  const response = await api.post('/table-archive/save', {
    sources: payload.sources,
    target: payload.target,
  });
  return response.data;
}
