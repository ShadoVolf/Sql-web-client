import { api } from './client.js';

// REST-клиент просмотра файлов измерений с установок (этап 20).
// Выборка повторяет паттерн Temperature_Measure: список установок
// (machines), журнал файлов (saunders), строки данных по File_ID.

export async function fetchMachines(connectionId, { database } = {}) {
  const response = await api.get(`/measure-files/${connectionId}/machines`, {
    params: database ? { database } : {},
  });
  return response.data;
}

export async function fetchMeasureFiles(
  connectionId,
  { database, machineName, machineType, filename, fileId, page, pageSize, sortOrder }
) {
  const params = {
    page: page || 1,
    page_size: pageSize || 50,
    // Задача 7: сортировка журнала по File_ID - 'desc' (по умолчанию,
    // новые первыми) или 'asc' (по возрастанию)
    sort_order: sortOrder === 'asc' ? 'asc' : 'desc',
  };
  if (database) params.database = database;
  if (machineName) params.machine_name = machineName;
  if (machineType) params.machine_type = machineType;
  if (filename) params.filename = filename;
  if (fileId !== undefined && fileId !== null && fileId !== '') params.file_id = fileId;
  const response = await api.get(`/measure-files/${connectionId}/files`, { params });
  return response.data;
}

export async function fetchFileDetail(connectionId, fileId, { database, dataTable } = {}) {
  const params = {};
  if (database) params.database = database;
  if (dataTable) params.data_table = dataTable;
  const response = await api.get(`/measure-files/${connectionId}/files/${fileId}`, { params });
  return response.data;
}

export async function fetchFileRows(
  connectionId,
  fileId,
  { database, page, pageSize, dataTable }
) {
  const params = {
    page: page || 1,
    page_size: pageSize || 100,
  };
  if (database) params.database = database;
  if (dataTable) params.data_table = dataTable;
  const response = await api.get(`/measure-files/${connectionId}/files/${fileId}/rows`, {
    params,
  });
  return response.data;
}

// Формирование файла по данным БД: выборка по filename / file_id /
// machine_name / machine_type (csv или xlsx, строки данных или список файлов)
export async function exportMeasureData(
  connectionId,
  { database, machineName, machineType, filename, fileId, includeRows, format }
) {
  const response = await api.post(
    `/measure-files/${connectionId}/export`,
    {
      database: database || null,
      machine_name: machineName || '',
      machine_type: machineType || '',
      filename: filename || '',
      file_id: fileId === undefined || fileId === null || fileId === '' ? null : fileId,
      include_rows: includeRows !== false,
      format: format || 'csv',
    },
    { responseType: 'blob', timeout: 120000 }
  );
  return response;
}

// Экспорт одного выбранного файла в желаемый формат (Этап 25 + Этап 28):
// format = 'native' (по умолчанию) - файл формата его установки:
// KH7700 -> .dbf, TTS-100/CNA-300 -> .mdt, W2200/Saunders -> .mdb,
// ТЧХ2200 -> .db (SQLite); format = dbf/mdt/mdb/sqlite/csv/xlsx/json -
// файл ЛЮБОЙ установки (включая ТЧХ2200) сохраняется в выбранном
// формате: DBF/MDT - основная таблица данных, MDB/SQLite - все таблицы,
// CSV/XLSX/JSON - все таблицы. Выбирается строго файл с указанным
// fileId; список файлов не выгружается.
export async function exportFileNative(connectionId, fileId, { database, format } = {}) {
  const response = await api.post(
    `/measure-files/${connectionId}/files/${fileId}/export-native`,
    {
      database: database || null,
      format: format || 'native',
    },
    { responseType: 'blob', timeout: 300000 }
  );
  return response;
}

// Удаление всех данных выбранного файла из БД по File_ID (Этап 25):
// строки таблиц данных установки (включая архивные), MS_Files, files, saunders.
export async function deleteFileData(connectionId, fileId, { database } = {}) {
  const params = {};
  if (database) params.database = database;
  const response = await api.delete(`/measure-files/${connectionId}/files/${fileId}`, {
    params,
    timeout: 120000,
  });
  return response.data;
}
