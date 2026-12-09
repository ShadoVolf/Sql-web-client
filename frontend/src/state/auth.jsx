import { createContext, useContext, useEffect, useMemo, useState } from 'react';

import * as authApi from '../api/auth.js';

// Контекст авторизации: пользователь и готовность сессии (P8.1).
// При старте восстанавливает сессию по токенам; страницы приложения
// оборачиваются в RequireAuth (App.jsx).

const AuthContext = createContext({ user: null, ready: false });

export function AuthProvider({ children }) {
  const [user, setUser] = useState(null);
  const [ready, setReady] = useState(false);

  useEffect(() => {
    let cancelled = false;
    async function restore() {
      if (!authApi.getAccessToken() && !authApi.getRefreshToken()) {
        setReady(true);
        return;
      }
      try {
        const me = await authApi.fetchMe();
        if (!cancelled) setUser(me);
      } catch {
        // Сессия не восстановлена (axios-клиент уже попробовал refresh и
        // при неудаче очистил токены): пользователь увидит страницу входа
        authApi.clearTokens();
      } finally {
        if (!cancelled) setReady(true);
      }
    }
    restore();
    return () => {
      cancelled = true;
    };
  }, []);

  const value = useMemo(
    () => ({
      user,
      ready,
      async login(loginValue, password) {
        const me = await authApi.login(loginValue, password);
        setUser(me);
        return me;
      },
      async logout() {
        await authApi.logout();
        setUser(null);
      },
    }),
    [user, ready]
  );

  return <AuthContext.Provider value={value}>{children}</AuthContext.Provider>;
}

export function useAuth() {
  return useContext(AuthContext);
}
