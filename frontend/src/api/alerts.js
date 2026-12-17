import { api } from './client.js';

// Слой доступа к настройкам Rocket.Chat (Этап 12).

// Настройки интеграции (токен маскируется; token_set - задан ли токен).
export async function fetchAlertSettings() {
  const response = await api.get('/alerts/settings');
  return response.data;
}

// Сохранение настроек; действует сразу, перезапуск не нужен.
export async function updateAlertSettings(payload) {
  const response = await api.put('/alerts/settings', payload);
  return response.data;
}

// Синхронное тестовое сообщение (кнопка «Проверить»).
export async function testAlert(level = 'info') {
  const response = await api.post('/alerts/test', { level });
  return response.data;
}

// Проверка доступности сервера чата (задача 9, кнопка «Проверить
// доступность»): доступен = сервер отвечает на HTTP (любой код,
// включая 4xx/5xx); сообщение в чат не отправляется. Пустые поля
// берутся из сохраненных настроек, заполненные проверяют адрес
// из формы до сохранения.
export async function checkAlertServer(payload = {}) {
  const response = await api.post('/alerts/check', payload);
  return response.data;
}

// Счетчики доставки: отправлено, сбои, дедуп, лимит, очередь.
export async function fetchAlertStats() {
  const response = await api.get('/alerts/stats');
  return response.data;
}
