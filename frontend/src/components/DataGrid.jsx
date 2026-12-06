import { useMemo } from 'react';
import { AllCommunityModule, ModuleRegistry } from 'ag-grid-community';
import { AgGridReact } from 'ag-grid-react';
import 'ag-grid-community/styles/ag-grid.css';
import 'ag-grid-community/styles/ag-theme-quartz.css';

ModuleRegistry.registerModules([AllCommunityModule]);

// Обертка над AG Grid Community (P2.6).
// Виртуальная прокрутка у AG Grid включена по умолчанию и работает
// на любом числе загруженных строк.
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
