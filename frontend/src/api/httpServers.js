import { api } from './client.js';

// REST-клиент серверов приложений HTTP (задача 17): настройка на странице
// «Настройки», список файлов таблицы Files выбранной БД, скачивание zip,
// распаковка и подключение как источника данных, проверка файла в БД.

export async function fetchHttpServers() {
  const response = await api.get('/http-servers');
  return response.data;
}

export async function createHttpServer({ name, baseUrl, token, timeoutSeconds }) {
  const response = await api.post('/http-servers', {
    name,
    base_url: baseUrl,
    token: token || '',
    timeout_seconds: Number(timeoutSeconds) || 10,
  });
  return response.data;
}

// token: undefined - не менять, '' - удалить, значение - заменить
export async function updateHttpServer(id, { name, baseUrl, token, timeoutSeconds }) {
  const payload = {};
  if (name !== undefined) payload.name = name;
  if (baseUrl !== undefined) payload.base_url = baseUrl;
  if (token !== undefined) payload.token = token;
  if (timeoutSeconds !== undefined) payload.timeout_seconds = Number(timeoutSeconds) || 10;
  const response = await api.put(`/http-servers/${id}`, payload);
  return response.data;
}

export async function deleteHttpServer(id) {
  const response = await api.delete(`/http-servers/${id}`);
  return response.data;
}

// Проверка доступности адреса из формы (до сохранения)
export async function testDraftHttpServer({ baseUrl, token, timeoutSeconds }) {
  const response = await api.post('/http-servers/test', {
    base_url: baseUrl,
    token: token || '',
    timeout_seconds: Number(timeoutSeconds) || 5,
  });
  return response.data;
}

// Проверка доступности сохраненного сервера
export async function testSavedHttpServer(id) {
  const response = await api.post(`/http-servers/${id}/test`);
  return response.data;
}

// Лимиты скачивания: каталог, максимальные размеры, свободное место
export async function fetchHttpDownloadLimits() {
  const response = await api.get('/http-servers/limits');
  return response.data;
}

// Файлы из таблицы Files выбранной БД (как ArchiveFiles.jsp проекта Main);
// при заданном serverId каждая строка содержит ссылку <base_url>/<Path>/<Name>.zip,
// без Path - <base_url>/Archive/<установка>/<Name>.zip (установка - machine_name
// из machines по числовому Machine или нечисловое Machine, задача 22)
export async function fetchDbFiles({
  connectionId,
  serverId,
  database,
  fileMetaTable,
  search,
  page = 1,
  pageSize = 50,
  sort = 'id',
  sortOrder = 'desc',
}) {
  const response = await api.get('/http-servers/files', {
    params: {
      connection_id: connectionId,
      server_id: serverId || undefined,
      database: database || undefined,
      file_meta_table: fileMetaTable || undefined,
      search: search || undefined,
      page,
      page_size: pageSize,
      sort,
      sort_order: sortOrder,
    },
  });
  return response.data;
}

// Проверка: есть ли файл в выбранной БД (журнал saunders + таблица files)
export async function checkFileInDb({ connectionId, database, name, fileId }) {
  const response = await api.post('/http-servers/check-file', {
    connection_id: connectionId,
    database: database || null,
    name: name || '',
    file_id: fileId !== undefined && fileId !== null ? String(fileId) : null,
  });
  return response.data;
}

// Скачать выбранный файл с сервера приложений, распаковать zip и подключить
// распакованные файлы как источники данных; connectionId задает БД для
// проверки наличия файла (db_check в ответе); machine - Установка строки
// таблицы Files (значение колонки Machine): без Path ссылка строится как
// <base_url>/Archive/<Dir>/<маска>.zip, где Dir - папка архива из
// machines (Name - только подпись «Установка», Dir - папка на сервере)
export async function downloadArchiveFile({
  serverId,
  name,
  path,
  fileId,
  machine,
  connectionId,
  database,
  connect = true,
}) {
  const response = await api.post(`/http-servers/${serverId}/download`, {
    name,
    path: path || '',
    file_id: fileId !== undefined && fileId !== null ? String(fileId) : null,
    machine: machine !== undefined && machine !== null ? String(machine) : null,
    connection_id: connectionId || null,
    database: database || null,
    connect,
  });
  return response.data;
}
