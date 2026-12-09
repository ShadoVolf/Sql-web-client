import axios from 'axios';

import { clearTokens, getAccessToken, getRefreshToken, setTokens } from './tokens.js';

// Единый REST-клиент: все запросы идут через /api.
export const api = axios.create({ baseURL: '/api', timeout: 30000 });

// Access-токен сессии добавляется к каждому запросу (P8.1).
api.interceptors.request.use((config) => {
  const token = getAccessToken();
  if (token) {
    config.headers = { ...(config.headers || {}), Authorization: 'Bearer ' + token };
  }
  return config;
});

// Обновление сессии по refresh-токену через "чистый" axios: без интерцепторов,
// чтобы не зациклиться на 401 ответа самого обновления.
async function refreshSession() {
  const refreshToken = getRefreshToken();
  if (!refreshToken) throw new Error('Нет refresh-токена');
  const response = await axios.post('/api/auth/refresh', { refresh_token: refreshToken });
  const { access_token: access, refresh_token: refresh } = response.data;
  setTokens(access, refresh);
  return access;
}

let refreshInFlight = null;

api.interceptors.response.use(
  (response) => response,
  async (error) => {
    const config = error.config || {};
    const serverError = error.response && error.response.data && error.response.data.error;
    const status = error.response ? error.response.status : 0;
    const path = String(config.url || '');
    const isAuthPath = path.indexOf('/auth/login') >= 0 || path.indexOf('/auth/refresh') >= 0;

    // Истек access-токен: одно обновление сессии и повтор исходного запроса.
    // Редирект на страницу входа - конец сессии (P8.2).
    if (status === 401 && !isAuthPath && !config.__retried && getRefreshToken()) {
      config.__retried = true;
      try {
        refreshInFlight = refreshInFlight || refreshSession();
        await refreshInFlight;
        refreshInFlight = null;
        return api(config);
      } catch (refreshError) {
        refreshInFlight = null;
        clearTokens();
        if (!window.location.pathname.startsWith('/login')) {
          window.location.assign('/login');
        }
        return Promise.reject(serverError || refreshError);
      }
    }

    if (status === 401 && !isAuthPath) {
      clearTokens();
      if (!window.location.pathname.startsWith('/login')) {
        window.location.assign('/login');
      }
    }

    // Единый формат ошибки от сервера: error.code, error.message
    return Promise.reject(serverError || error);
  }
);
