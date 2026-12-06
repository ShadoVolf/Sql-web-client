import { api } from './client.js';

// REST-клиент файловых источников .dbf и .mdb (Этап 4).

export async function fetchConnections() {
  const response = await api.get('/connections');
  return response.data;
}

export async function inspectDbfFolder(folderPath, encoding = 'cp866') {
  const response = await api.get('/files/dbf/inspect', {
    params: { folder_path: folderPath, encoding },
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
