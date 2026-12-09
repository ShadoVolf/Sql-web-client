import { api } from './client.js';
import { clearTokens, getAccessToken, getRefreshToken, setTokens } from './tokens.js';

// Слой авторизации: вход, выход, текущий пользователь, смена пароля (P8.1).

export { clearTokens, getAccessToken, getRefreshToken };

// Вход: сохраняет пару токенов и возвращает данные пользователя.
export async function login(loginValue, password) {
  const response = await api.post('/auth/login', { login: loginValue, password });
  const data = response.data;
  setTokens(data.access_token, data.refresh_token);
  return data.user;
}

// Выход: отзывает refresh-сессию на сервере и чистит хранилище.
export async function logout() {
  try {
    await api.post('/auth/logout', { refresh_token: getRefreshToken() });
  } catch {
    // выход локально выполняется в любом случае
  } finally {
    clearTokens();
  }
}

// Текущий пользователь по access-токену.
export async function fetchMe() {
  const response = await api.get('/auth/me');
  return response.data;
}

// Смена собственного пароля: сервер отзывает все сессии пользователя.
export async function changePassword(oldPassword, newPassword) {
  await api.post('/auth/password', {
    old_password: oldPassword,
    new_password: newPassword,
  });
  clearTokens();
}
