import { api } from './client.js';

// Слой доступа к данным заданий планировщика (Этап 5).

// Список всех заданий.
export async function fetchJobs() {
  const response = await api.get('/jobs');
  return response.data;
}

// Создание задания.
export async function createJob(payload) {
  const response = await api.post('/jobs', payload);
  return response.data;
}

// Частичное обновление задания.
export async function updateJob(jobId, payload) {
  const response = await api.patch('/jobs/' + jobId, payload);
  return response.data;
}

// Удаление задания.
export async function deleteJob(jobId) {
  await api.delete('/jobs/' + jobId);
  return true;
}
