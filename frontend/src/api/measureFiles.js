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
  { database, machineName, machineType, filename, fileId, page, pageSize }
) {
  const params = {
    page: page || 1,
    page_size: pageSize || 50,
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
