import axios from 'axios';

// Единый REST-клиент: все запросы идут через /api.
export const api = axios.create({ baseURL: '/api', timeout: 30000 });

api.interceptors.response.use(
  (response) => response,
  (error) => {
    // Единый формат ошибки от сервера: error.code, error.message
    const serverError = error.response && error.response.data && error.response.data.error;
    return Promise.reject(serverError || error);
  }
);
