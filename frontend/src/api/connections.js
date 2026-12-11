import { api } from './client.js';

// REST-клиент подключений к источникам данных (этап 11: страница «Настройки»).

export async function fetchConnections() {
  const response = await api.get('/connections');
  return response.data;
}

export async function fetchConnection(id) {
  const response = await api.get(`/connections/${id}`);
  return response.data;
}

export async function createConnection({ name, kind, params, password, readOnly, minRole }) {
  const response = await api.post('/connections', {
    name,
    kind,
    params,
    password: password || '',
    read_only: Boolean(readOnly),
    min_role: minRole || 'viewer',
  });
  return response.data;
}

export async function updateConnection(
  id,
  { name, kind, params, password, readOnly, minRole }
) {
  const payload = {
    name,
    kind,
    params,
    read_only: Boolean(readOnly),
    min_role: minRole || 'viewer',
  };
  // Пустой пароль означает "не менять" - поле не отправляем
  if (password !== undefined && password !== null && password !== '') {
    payload.password = password;
  }
  const response = await api.put(`/connections/${id}`, payload);
  return response.data;
}

// Удаление подключения: вместе с записью сервер удаляет загруженный на него
// файл из upload_dir (Этап 17); ответ содержит итог удаления файла
export async function deleteConnection(id) {
  const response = await api.delete(`/connections/${id}`);
  return response.data;
}

// Проверка связи для несохраненного подключения (до создания)
export async function testDraftConnection({ kind, params, password, readOnly }) {
  const response = await api.post('/connections/test', {
    kind,
    params,
    password: password || '',
    read_only: Boolean(readOnly),
  });
  return response.data;
}

// Проверка связи сохраненного подключения
export async function testSavedConnection(id) {
  const response = await api.post(`/connections/${id}/test`);
  return response.data;
}
