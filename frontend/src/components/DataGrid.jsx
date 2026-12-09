import { useMemo } from 'react';
import { AgGridReact } from 'ag-grid-react';
import 'ag-grid-community/styles/ag-grid.css';
import 'ag-grid-community/styles/ag-theme-quartz.css';

import { useTheme } from '../state/theme.jsx';

// Обертка над AG Grid Community (P2.6).
// Виртуальная прокрутка у AG Grid включена по умолчанию и работает
// на любом числе загруженных строк.
// Этап 11: в темной теме грид остается ag-theme-quartz, но CSS-переменные
// --ag-* переопределяются под [data-bs-theme='dark'] в styles.css.
export default function DataGrid({
  columnDefs,
  rowData,
  getRowId,
  rowClassRules,
  onCellValueChanged,
  onSelectionChanged,
  onGridReady,
  readOnly,
  ...rest
}) {
  useTheme(); // подписка на смену темы (переопределения применяются через CSS)

  const defaultColDef = useMemo(
    () => ({
      resizable: true,
      // сортировка и фильтры по колонкам подключаются к серверу в P2.7
      sortable: false,
      filter: false,
      editable: !readOnly,
      flex: 1,
      minWidth: 110,
    }),
    [readOnly]
  );

  return (
    <div className="ag-theme-quartz data-grid">
      <AgGridReact
        columnDefs={columnDefs}
        rowData={rowData}
        defaultColDef={defaultColDef}
        rowSelection="multiple"
        suppressRowClickSelection={true}
        getRowId={getRowId}
        rowClassRules={rowClassRules}
        onCellValueChanged={onCellValueChanged}
        onSelectionChanged={onSelectionChanged}
        onGridReady={onGridReady}
        animateRows={true}
        rowBuffer={10}
        {...rest}
      />
    </div>
  );
}
