import { createContext, useCallback, useContext, useMemo, useRef, useState } from 'react';

const TableSelectionContext = createContext(null);

// Открытые таблицы и состояние их редакторов (Этап 31: мульти-вкладки).
//
// Одна вкладка = одна открытая таблица конкретного подключения/базы. Вкладки
// накапливаются в провайдере, который живет в макете страницы: при уходе с
// маршрута /tables сами редакторы размонтируются, но их состояние (фильтры,
// сортировка, поиск, загруженные строки и несохраненные правки) сохраняется
// в снапшот - и восстанавливается при возврате на вкладку «Таблицы» в той же
// сессии. Дерево слева открывает таблицу как вкладку; на одной странице
// могут быть открыты таблицы из разных подключений и баз.
export function tabKeyOf(info) {
  return String(info.connectionId) + ':' + (info.database || '') + ':' + info.table;
}

export function TableSelectionProvider({ children }) {
  const [tabs, setTabs] = useState([]);
  const [activeKey, setActiveKey] = useState('');
  // Снапшоты редакторов по ключу вкладки: { search, sort, filters,
  // pagesLoaded, serverRows, rows, total, selectedKeys }
  const [snapshots, setSnapshots] = useState({});
  const tabsRef = useRef([]);
  const snapshotsRef = useRef({});
  tabsRef.current = tabs;
  snapshotsRef.current = snapshots;

  const openTable = useCallback((info) => {
    const key = tabKeyOf(info);
    setTabs((prev) => {
      const existing = prev.find((item) => item.key === key);
      if (existing) {
        // обновляем метаинформацию (имя подключения, readOnly и т.п.)
        return prev.map((item) =>
          item.key === key ? { ...info, key } : item
        );
      }
      return [...prev, { ...info, key }];
    });
    setActiveKey(key);
  }, []);

  const closeTab = useCallback((key) => {
    const current = tabsRef.current;
    const index = current.findIndex((item) => item.key === key);
    if (index < 0) return;
    const next = current.filter((item) => item.key !== key);
    setTabs(next);
    if (key in snapshotsRef.current) {
      const nextSnapshots = { ...snapshotsRef.current };
      delete nextSnapshots[key];
      setSnapshots(nextSnapshots);
    }
    setActiveKey((prevActive) => {
      if (prevActive !== key) return prevActive;
      if (next.length === 0) return '';
      const fallback = next[Math.min(index, next.length - 1)];
      return fallback.key;
    });
  }, []);

  const closeAllTabs = useCallback(() => {
    setTabs([]);
    setActiveKey('');
    setSnapshots({});
  }, []);

  const setActiveTab = useCallback((key) => setActiveKey(key), []);

  const saveSnapshot = useCallback((key, snapshot) => {
    setSnapshots((prev) => ({ ...prev, [key]: snapshot }));
  }, []);

  // Совместимость со старым API: выбор = активная вкладка.
  const selection = useMemo(
    () => tabs.find((item) => item.key === activeKey) || null,
    [tabs, activeKey]
  );

  const value = useMemo(
    () => ({
      selection,
      selectTable: openTable,
      tabs,
      activeKey,
      openTable,
      closeTab,
      closeAllTabs,
      setActiveTab,
      snapshots,
      saveSnapshot,
    }),
    [selection, tabs, activeKey, snapshots, openTable, closeTab, closeAllTabs, setActiveTab, saveSnapshot]
  );

  return <TableSelectionContext.Provider value={value}>{children}</TableSelectionContext.Provider>;
}

export function useTableSelection() {
  const context = useContext(TableSelectionContext);
  if (!context) {
    throw new Error('Дерево таблиц смонтировано вне TableSelectionProvider');
  }
  return context;
}
