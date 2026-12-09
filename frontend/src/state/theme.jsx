import { createContext, useContext, useEffect, useMemo, useState } from 'react';

// Тема интерфейса (этап 11): тёмная по умолчанию, переключается кнопкой в
// шапке и на странице «Настройки», выбор сохраняется в localStorage и
// применяется через data-bs-theme у <html> (Bootstrap 5.3 Color Modes).

const STORAGE_KEY = 'sqlweb-theme';
const ThemeContext = createContext({ theme: 'dark', ready: false, toggleTheme: () => {} });

function readInitialTheme() {
  try {
    const saved = window.localStorage.getItem(STORAGE_KEY);
    if (saved === 'dark' || saved === 'light') return saved;
  } catch {
    // localStorage может быть недоступен - остаемся на теме по умолчанию
  }
  return 'dark';
}

export function ThemeProvider({ children }) {
  const [theme, setTheme] = useState(readInitialTheme);

  useEffect(() => {
    document.documentElement.setAttribute('data-bs-theme', theme);
    try {
      window.localStorage.setItem(STORAGE_KEY, theme);
    } catch {
      // Игнорируем ошибку записи (приватный режим и т.п.)
    }
  }, [theme]);

  const value = useMemo(
    () => ({
      theme,
      ready: true,
      setTheme,
      toggleTheme: () => setTheme((prev) => (prev === 'dark' ? 'light' : 'dark')),
    }),
    [theme]
  );

  return <ThemeContext.Provider value={value}>{children}</ThemeContext.Provider>;
}

export function useTheme() {
  return useContext(ThemeContext);
}
