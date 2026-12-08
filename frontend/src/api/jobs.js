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

// Включение или выключение задания без изменения остальных полей (P5.7).
export async function setJobEnabled(jobId, enabled) {
  return updateJob(jobId, { enabled });
}

// Удаление задания.
export async function deleteJob(jobId) {
  await api.delete('/jobs/' + jobId);
  return true;
}

// Ручной запуск задания (P5.7).
export async function runJobNow(jobId) {
  const response = await api.post('/jobs/' + jobId + '/run');
  return response.data;
}

// Журнал запусков: всех заданий или одного задания (P5.4, P5.7).
export async function fetchJobRuns(jobId) {
  const response = await api.get('/jobs/runs', {
    params: jobId ? { job_id: jobId } : {},
  });
  return response.data;
}

// Ближайшие запуски по всем заданиям (P5.8).
export async function fetchNextRuns(limit) {
  const response = await api.get('/jobs/next-runs', {
    params: limit ? { limit } : {},
  });
  return response.data;
}
