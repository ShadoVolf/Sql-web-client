import { api } from './client.js';

// REST-клиент просмотра QCC (Настройки + Спецификации).
// Источник файла: путь на сервере, загрузка с компьютера или подключение
// mdb с file_path на .qcc. Чтение - бэкендами mdb-адаптера.

// Список загруженных .qcc + лимиты загрузки (data/uploads/qcc).
export async function fetchQccList() {
  const response = await api.get('/qcc-viewer/list');
  return response.data;
}

// Просмотр файла QCC по пути на сервере.
export async function viewQccFile(path) {
  const response = await api.get('/qcc-viewer/view', {
    params: { path },
    timeout: 60000,
  });
  return response.data;
}

// Загрузка .qcc с компьютера: файл сохраняется в data/uploads/qcc
// (без создания подключения) и сразу возвращается представление.
export async function uploadQccFile(file) {
  const formData = new FormData();
  formData.append('file', file);
  const response = await api.post('/qcc-viewer/upload', formData, {
    headers: { 'Content-Type': 'multipart/form-data' },
    timeout: 120000,
  });
  return response.data;
}

// Просмотр QCC через подключение mdb, чей file_path указывает на .qcc
// (файлы, загруженные ранее через страницу «Файлы (.dbf / .mdb)»).
export async function viewQccConnection(connectionId) {
  const response = await api.get(`/qcc-viewer/view-connection/${connectionId}`, {
    timeout: 60000,
  });
  return response.data;
}
