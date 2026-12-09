import { useEffect, useMemo, useState } from 'react';
import DataGrid from './DataGrid.jsx';
import { exportQueryResult } from '../api/queries.js';

function toGridModel(columns, rows) {
  const cols = columns || [];
  const columnDefs = cols.map((name, colIdx) => ({
    field: 'c_' + colIdx,
    headerName: name,
    editable: false,
    minWidth: 110,
  }));
  const rowData = (rows || []).map((row, rowIdx) => {
    const item = { __idx: rowIdx };
    cols.forEach((_, colIdx) => {
      item['c_' + colIdx] = row[colIdx];
    });
    return item;
  });
  return { columnDefs, rowData };
}

function SingleResultView({ item }) {
  const grid = useMemo(() => {
    if (!item || item.kind !== 'select') return null;
    return toGridModel(item.columns, item.rows);
  }, [item]);

  if (!item) return null;

  if (item.status === 'error' && item.error) {
    return (
      <div className="alert alert-danger py-2 mb-0">
        <strong>Оператор #{item.statement_index}:</strong> {item.error}
      </div>
    );
  }

  if (item.status === 'cancelled') {
    return (
      <div className="alert alert-warning py-2 mb-0">
        {item.message || 'Выполнение запроса отменено пользователем'}
      </div>
    );
  }

  if (item.kind !== 'select') {
    return (
      <div className="alert alert-success py-2 mb-0">
        {item.message || `Оператор выполнен, затронуто строк: ${item.row_count}`} ({item.duration_ms}{' '}
        мс)
      </div>
    );
  }

  if (grid.columnDefs.length === 0) {
    return <div className="text-muted">Запрос выполнен, колонок не возвращено.</div>;
  }

  return (
    <div style={{ height: 340 }}>
      <DataGrid
        columnDefs={grid.columnDefs}
        rowData={grid.rowData}
        getRowId={(params) => String(params.data.__idx)}
        readOnly={true}
      />
    </div>
  );
}

// Панель результатов одиночного запроса и многооператорного сценария (P3.7).
export default function QueryResults({ result, connectionId }) {
  const [activeTab, setActiveTab] = useState(0);

  useEffect(() => {
    setActiveTab(0);
  }, [result]);

  if (!result) return null;

  function renderExportButtons(item, suffix = '') {
    if (!item || item.kind !== 'select' || !item.columns?.length) return null;
    const baseName = suffix ? `script_${suffix}` : 'query_result';
    return (
      <div className="d-flex gap-1 ms-auto">
        <button
          type="button"
          className="btn btn-sm btn-outline-success py-0"
          onClick={() =>
            exportQueryResult('csv', {
              columns: item.columns,
              rows: item.rows,
              filename: baseName,
              connectionId,
            })
          }
        >
          CSV
        </button>
        <button
          type="button"
          className="btn btn-sm btn-outline-success py-0"
          onClick={() =>
            exportQueryResult('xlsx', {
              columns: item.columns,
              rows: item.rows,
              filename: baseName,
              connectionId,
            })
          }
        >
          XLSX
        </button>
      </div>
    );
  }

  if (result.mode === 'query') {
    const data = result.data;
    return (
      <div className="d-flex flex-column gap-2">
        <div className="d-flex flex-wrap align-items-center gap-2 small text-muted">
          <span className={`badge ${data.status === 'cancelled' ? 'bg-warning text-dark' : 'bg-success'}`}>
            {data.status === 'cancelled' ? 'Отменен' : 'Выполнен'}
          </span>
          <span>Строк: {data.row_count}</span>
          <span>Время: {data.duration_ms} мс</span>
          {data.truncated && (
            <span className="badge bg-info text-dark">Достигнут лимит строк</span>
          )}
          {data.warning && <span className="badge bg-warning text-dark">{data.warning}</span>}
          {renderExportButtons(data)}
        </div>
        <SingleResultView item={data} />
      </div>
    );
  }

  const script = result.data;
  const items = script.results || [];
  const current = items[activeTab] || items[0] || null;

  return (
    <div className="d-flex flex-column gap-2">
      <div className="d-flex flex-wrap align-items-center gap-2 small text-muted">
        <span className={`badge ${script.status === 'cancelled' ? 'bg-warning text-dark' : 'bg-success'}`}>
          {script.status === 'cancelled' ? 'Сценарий отменен' : 'Сценарий выполнен'}
        </span>
        <span>
          Операторов: {script.executed_statements} из {script.total_statements}
        </span>
        <span>Общее время: {script.duration_ms} мс</span>
        {script.warning && <span className="badge bg-warning text-dark">{script.warning}</span>}
        {renderExportButtons(current, current ? `stmt_${current.statement_index}` : '')}
      </div>

      {items.length > 0 && (
        <ul className="nav nav-tabs">
          {items.map((item, idx) => (
            <li className="nav-item" key={item.statement_index}>
              <button
                type="button"
                className={`nav-link py-1 px-3 ${idx === activeTab ? 'active' : ''}`}
                onClick={() => setActiveTab(idx)}
              >
                Оператор #{item.statement_index}{' '}
                <span className="badge text-bg-secondary ms-1">
                  {item.kind === 'select' ? `${item.row_count} стр.` : `${item.row_count} изм.`}
                </span>
              </button>
            </li>
          ))}
        </ul>
      )}

      {current && (
        <div className="d-flex flex-column gap-2">
          <pre className="bg-body-tertiary border rounded p-2 mb-0 small" style={{ maxHeight: 80, overflow: 'auto' }}>
            {current.sql}
          </pre>
          <SingleResultView item={current} />
        </div>
      )}
    </div>
  );
}
