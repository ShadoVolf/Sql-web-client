import { api } from './client.js';

// REST-клиент файловых источников .dbf/.mdt и .mdb (Этап 4).

export async function fetchConnections() {
  const response = await api.get('/connections');
  return response.data;
}

// Обозреватель файловой системы сервера: выбор папки DBF или файла .mdt/.dbf.
// mode: 'folders' - только папки; 'dbf_files' - папки и файлы .dbf/.mdt;
// 'sqlite_files' - файлы БД SQLite; 'qcc_files' - файлы .qcc (QCC-просмотр).
export async function browseFileSystem(path = '', mode = 'folders') {
  const response = await api.get('/files/browse', {
    params: { path: path || undefined, mode },
  });
  return response.data;
}

export async function inspectDbfFolder(folderPath, encoding = 'cp866') {
  const response = await api.get('/files/dbf/inspect', {
    params: { folder_path: folderPath, encoding },
  });
  return response.data;
}

// Загрузка файла .dbf/.mdt (аналог dBase IV) с клиента на сервер.
export async function uploadDbfFile(file, { name = '', encoding = 'cp866', readOnly = true } = {}) {
  const formData = new FormData();
  formData.append('file', file);
  if (name.trim()) formData.append('name', name.trim());
  formData.append('encoding', encoding);
  formData.append('read_only', String(Boolean(readOnly)));
  const response = await api.post('/files/dbf/upload', formData, {
    headers: { 'Content-Type': 'multipart/form-data' },
    timeout: 120000,
  });
  return response.data;
}

export async function createDbfConnection(payload) {
  const response = await api.post('/connections', {
    name: payload.name,
    kind: 'dbf',
    params: {
      folder_path: payload.folderPath,
      encoding: payload.encoding || 'cp866',
    },
    read_only: Boolean(payload.readOnly),
  });
  return response.data;
}

export async function testDbfConnection(folderPath, encoding = 'cp866') {
  const response = await api.post('/connections/test', {
    kind: 'dbf',
    params: {
      folder_path: folderPath,
      encoding,
    },
  });
  return response.data;
}

export async function importDbfToStaging(connectionId, payload = {}) {
  const response = await api.post('/files/dbf/' + connectionId + '/import-staging', payload, {
    timeout: 120000,
  });
  return response.data;
}

export async function fetchMdbLimits() {
  const response = await api.get('/files/mdb/limits');
  return response.data;
}

export async function uploadMdbFile(file, { name = '', readOnly = true } = {}) {
  const formData = new FormData();
  formData.append('file', file);
  if (name.trim()) formData.append('name', name.trim());
  formData.append('read_only', String(Boolean(readOnly)));
  const response = await api.post('/files/mdb/upload', formData, {
    headers: { 'Content-Type': 'multipart/form-data' },
    timeout: 120000,
  });
  return response.data;
}

export async function importMdbToStaging(connectionId, payload = {}) {
  const response = await api.post('/files/mdb/' + connectionId + '/import-staging', payload, {
    timeout: 120000,
  });
  return response.data;
}

export async function fetchMdbCapabilities() {
  const response = await api.get('/files/mdb/capabilities');
  return response.data;
}

export async function fetchStagingInfo() {
  const response = await api.get('/files/staging');
  return response.data;
}

export async function cleanupStaging({ connectionId = null, expiredOnly = false } = {}) {
  const response = await api.post('/files/staging/cleanup', {
    connection_id: connectionId,
    expired_only: Boolean(expiredOnly),
  });
  return response.data;
}
