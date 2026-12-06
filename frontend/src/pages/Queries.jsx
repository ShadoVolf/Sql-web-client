import { useCallback, useEffect, useMemo, useState } from 'react';
import SqlEditor, { SQL_TEMPLATES } from '../components/SqlEditor.jsx';
import DataGrid from '../components/DataGrid.jsx';
import {
  executeQuery,
  executeScript,
  fetchConnectionTree,
  fetchConnections,
} from '../api/queries.js';

// Страница SQL-запросов и сценариев (P3.6+).
export default function Queries() {
  const [connections, setConnections] = useState([]);
  const [connectionId, setConnectionId] = useState('');
  const [tree, setTree] = useState(null);
  const [database, setDatabase] = useState('');
  const [sqlText, setSqlText] = useState('SELECT 1 AS ok;');
  const [limit, setLimit] = useState(500);
  const [timeoutMs, setTimeoutMs] = useState(30000);
  const [running, setRunning] = useState(false);
  const [error, setError] = useState(null);
  const [result, setResult] = useState(null);

  useEffect(() => {
    fetchConnections()
      .then((items) => {
        setConnections(items);
        if (items.length > 0) {
          setConnectionId(String(items[0].id));
        }
      })
      .catch((err) => setError(err.message || 'Не удалось загрузить подключения'));
  }, []);

  const selectedConn = useMemo(
    () => connections.find((item) => String(item.id) === String(connectionId)) || null,
    [connections, connectionId]
  );

  useEffect(() => {
    if (!connectionId) {
      setTree(null);
      setDatabase('');
      return;
    }
    fetchConnectionTree(connectionId)
      .then((data) => {
        setTree(data);
        const firstDb = data.databases?.[0]?.database || '';
        setDatabase(firstDb);
      })
      .catch(() => {
        setTree(null);
      });
  }, [connectionId]);

  const { editorSchema, firstTableName } = useMemo(() => {
    const schemaMap = {};
    let firstTable = '';
    if (!tree || !Array.isArray(tree.databases)) {
      return { editorSchema: schemaMap, firstTableName: firstTable };
    }
    for (const dbNode of tree.databases) {
      if (database && dbNode.database !== database) continue;
      for (const tbl of dbNode.tables || []) {
        if (!firstTable) firstTable = tbl.name;
        schemaMap[tbl.name] = (tbl.columns || []).map((col) => col.name);
      }
    }
    return { editorSchema: schemaMap, firstTableName: firstTable };
  }, [tree, database]);

  const runSql = useCallback(
    async (mode = 'query') => {
      if (!connectionId || !sqlText.trim()) return;
      setRunning(true);
      setError(null);
      try {
        const payload = {
          database: database || null,
          sql: sqlText,
          limit: Number(limit) || 500,
          timeout_ms: Number(timeoutMs) || 30000,
        };
        if (mode === 'script') {
          const data = await executeScript(connectionId, payload);
          setResult({ mode: 'script', data });
        } else {
          const data = await executeQuery(connectionId, payload);
          setResult({ mode: 'query', data });
        }
      } catch (err) {
        setError(err.message || 'Ошибка выполнения SQL');
      } finally {
        setRunning(false);
      }
    },
    [connectionId, database, sqlText, limit, timeoutMs]
  );

  const singleGrid = useMemo(() => {
    if (!result || result.mode !== 'query' || result.data.kind !== 'select') return null;
    const cols = result.data.columns || [];
    const columnDefs = cols.map((name) => ({ field: name, headerName: name, editable: false }));
    const rowData = (result.data.rows || []).map((row, idx) => {
      const obj = { __idx: idx };
      cols.forEach((col, i) => {
        obj[col] = row[i];
      });
      return obj;
    });
    return { columnDefs, rowData };
  }, [result]);

  return (
    <div className="d-flex flex-column gap-3">
      <div className="d-flex flex-wrap justify-content-between align-items-center gap-2">
        <h1 className="h4 mb-0">SQL-запросы</h1>
        <div className="d-flex flex-wrap gap-2 align-items-center">
          <select
            className="form-select form-select-sm"
            style={{ width: 220 }}
            value={connectionId}
            onChange={(e) => setConnectionId(e.target.value)}
            aria-label="Подключение"
          >
            <option value="">Выберите подключение...</option>
            {connections.map((conn) => (
              <option key={conn.id} value={conn.id}>
                {conn.name} ({conn.kind})
              </option>
            ))}
          </select>
          {tree && tree.databases?.length > 0 && (
            <select
              className="form-select form-select-sm"
              style={{ width: 170 }}
              value={database}
              onChange={(e) => setDatabase(e.target.value)}
              aria-label="База данных"
            >
              {tree.databases.map((dbNode) => (
                <option key={dbNode.database} value={dbNode.database}>
                  {dbNode.database}
                </option>
              ))}
            </select>
          )}
        </div>
      </div>

      <div className="d-flex flex-wrap gap-2 align-items-center">
        <span className="small text-muted">Шаблоны:</span>
        {SQL_TEMPLATES.map((tpl) => (
          <button
            key={tpl.id}
            type="button"
            className="btn btn-sm btn-outline-secondary"
            onClick={() => setSqlText(tpl.build(firstTableName))}
          >
            {tpl.label}
          </button>
        ))}
      </div>

      <SqlEditor
        value={sqlText}
        onChange={setSqlText}
        onRun={() => runSql('query')}
        kind={selectedConn?.kind || ''}
        schema={editorSchema}
      />

      <div className="d-flex flex-wrap gap-2 align-items-center">
        <button
          type="button"
          className="btn btn-sm btn-primary"
          onClick={() => runSql('query')}
          disabled={!connectionId || running}
        >
          {running ? 'Выполнение...' : 'Выполнить запрос (Ctrl+Enter)'}
        </button>
        <button
          type="button"
          className="btn btn-sm btn-outline-primary"
          onClick={() => runSql('script')}
          disabled={!connectionId || running}
        >
          Выполнить сценарий
        </button>
        <div className="input-group input-group-sm" style={{ width: 160 }}>
          <span className="input-group-text">Лимит</span>
          <input
            type="number"
            className="form-control"
            min={1}
            value={limit}
            onChange={(e) => setLimit(e.target.value)}
          />
        </div>
        <div className="input-group input-group-sm" style={{ width: 190 }}>
          <span className="input-group-text">Таймаут, мс</span>
          <input
            type="number"
            className="form-control"
            min={100}
            step={1000}
            value={timeoutMs}
            onChange={(e) => setTimeoutMs(e.target.value)}
          />
        </div>
      </div>

      {error && <div className="alert alert-danger py-2 mb-0">{error}</div>}

      {singleGrid && (
        <div style={{ height: 340 }}>
          <DataGrid
            columnDefs={singleGrid.columnDefs}
            rowData={singleGrid.rowData}
            getRowId={(params) => String(params.data.__idx)}
            readOnly={true}
          />
        </div>
      )}
    </div>
  );
}
