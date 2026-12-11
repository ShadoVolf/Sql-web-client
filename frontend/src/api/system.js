import { api } from './client.js';

// Слой доступа к монитору ресурсов сервера (Этап 12, как в RoketBot).

// Снимок ресурсов: текущая выборка, история для графиков, информация о хосте.
export async function fetchSystemResources(points = 60) {
  const response = await api.get('/system/resources', { params: { points } });
  return response.data;
}
