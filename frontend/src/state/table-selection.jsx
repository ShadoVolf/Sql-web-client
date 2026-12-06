import { createContext, useContext, useMemo, useState } from 'react';

const TableSelectionContext = createContext(null);

// Выбранная в дереве таблица: сайдбар и страница делят одно состояние.
export function TableSelectionProvider({ children }) {
  const [selection, setSelection] = useState(null);
  const value = useMemo(() => ({ selection, selectTable: setSelection }), [selection]);
  return <TableSelectionContext.Provider value={value}>{children}</TableSelectionContext.Provider>;
}

export function useTableSelection() {
  const context = useContext(TableSelectionContext);
  if (!context) {
    throw new Error('Дерево таблиц смонтировано вне TableSelectionProvider');
  }
  return context;
}
