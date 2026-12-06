import { useCallback, useEffect, useMemo, useRef, useState } from 'react';
import SqlEditor, { SQL_TEMPLATES } from '../components/SqlEditor.jsx';
import QueryHistoryPanel from '../components/QueryHistoryPanel.jsx';
import QueryResults from '../components/QueryResults.jsx';
import {
  cancelQuery,
  executeQuery,
  executeScript,
  explainQuery,
  fetchConnectionTree,
  fetchConnections,
  fetchQueryHistory,
  rerunQueryHistory,
} from '../api/queries.js';

function createQueryId() {
  if (typeof crypto !== 'undefined' && typeof crypto.randomUUID === 'function') {
    return crypto.randomUUID().replace(/-/g, '');
  }
  return 'q_' + Date.now() + '_' + Math.random().toString(16).slice(2);
}

// Страница SQL-запросов и сценариев (P3.6, P3.7).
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
  const [history, setHistory] = useState([]);
  const [historyLoading, setHistoryLoading] = useState(false);
  const activeQueryIdRef = useRef(null);

  useEffect(() => {
    fetchConnections()
      .then((items) => {
        setConnections(items);
        if (items.length > 0) {
          setConnectionId(String(items[0].id));
        }
      })
      .catch((err) => setError({ message: err.message || 'Не удалось загрузить подключения' }));
  }, []);

  const selectedConn = useMemo(
    () => connections.find((item) => String(item.id) === String(connectionId)) || null,
    [connections, connectionId]
  );

  const loadHistory = useCallback(async (connId) => {
    setHistoryLoading(true);
    try {
      const items = await fetchQueryHistory(connId || null);
      setHistory(items);
    } catch {
      // Игнорируем временную ошибку загрузки истории
    } finally {
      setHistoryLoading(false);
    }
  }, []);

  useEffect(() => {
    loadHistory(connectionId);
  }, [connectionId, loadHistory]);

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
      const queryId = createQueryId();
      activeQueryIdRef.current = queryId;
      setRunning(true);
      setError(null);
      try {
        const payload = {
          database: database || null,
          sql: sqlText,
          limit: Number(limit) || 500,
          timeout_ms: Number(timeoutMs) || 30000,
          query_id: queryId,
        };
        if (mode === 'script') {
          const data = await executeScript(connectionId, payload);
          setResult({ mode: 'script', data });
        } else {
          const data = await executeQuery(connectionId, payload);
          setResult({ mode: 'query', data });
        }
      } catch (err) {
        setError({
          message: err.message || 'Ошибка выполнения SQL',
          statementIndex: err.details?.statement_index || null,
          sql: err.details?.sql || null,
        });
      } finally {
        activeQueryIdRef.current = null;
        setRunning(false);
        loadHistory(connectionId);
      }
    },
    [connectionId, database, sqlText, limit, timeoutMs]
  );

  const handleLoadFromHistory = useCallback((item) => {
    if (item.connection_id) setConnectionId(String(item.connection_id));
    setSqlText(item.sql_text || '');
  }, []);

  const handleRerunFromHistory = useCallback(
    async (item) => {
      setRunning(true);
      setError(null);
      try {
        if (item.connection_id) setConnectionId(String(item.connection_id));
        setSqlText(item.sql_text || '');
        const rerun = await rerunQueryHistory(item.id, {
          limit: Number(limit) || 500,
          timeout_ms: Number(timeoutMs) || 30000,
        });
        if (rerun.mode === 'script' && rerun.script) {
          setResult({ mode: 'script', data: rerun.script });
        } else if (rerun.query) {
          setResult({ mode: 'query', data: rerun.query });
        }
      } catch (err) {
        setError({
          message: err.message || 'Ошибка повторного запуска из истории',
          statementIndex: err.details?.statement_index || null,
          sql: err.details?.sql || null,
        });
      } finally {
        setRunning(false);
        loadHistory(connectionId);
      }
    },
    [connectionId, limit, timeoutMs, loadHistory]
  );

  const handleExplain = useCallback(async () => {
    if (!connectionId || !sqlText.trim()) return;
    setRunning(true);
    setError(null);
    try {
      const data = await explainQuery(connectionId, {
        database: database || null,
        sql: sqlText,
        timeout_ms: Number(timeoutMs) || 30000,
      });
      setResult({
        mode: 'query',
        data: {
          query_id: 'explain',
          status: 'ok',
          kind: 'select',
          columns: data.columns,
          rows: data.rows,
          row_count: data.row_count,
          truncated: false,
          duration_ms: data.duration_ms,
        },
      });
    } catch (err) {
      setError({ message: err.message || 'Не удалось построить план запроса (EXPLAIN)' });
    } finally {
      setRunning(false);
    }
  }, [connectionId, database, sqlText, timeoutMs]);

  const handleCancel = useCallback(async () => {
    if (!activeQueryIdRef.current) return;
    try {
      await cancelQuery(activeQueryIdRef.current);
    } catch {
      // Игнорируем ошибку отмены, если запрос уже завершился
    }
  }, []);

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
        <button
          type="button"
          className="btn btn-sm btn-outline-secondary"
          onClick={handleExplain}
          disabled={!connectionId || running}
        >
          План (EXPLAIN)
        </button>
        {running && (
          <button type="button" className="btn btn-sm btn-danger" onClick={handleCancel}>
            Отменить
          </button>
        )}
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

      {error && (
        <div className="alert alert-danger py-2 mb-0">
          {error.statementIndex && (
            <div className="fw-semibold">Ошибка на операторе #{error.statementIndex}</div>
          )}
          <div>{error.message}</div>
          {error.sql && (
            <pre className="small bg-white text-dark border rounded p-2 mt-2 mb-0">
              {error.sql}
            </pre>
          )}
        </div>
      )}

      <QueryResults result={result} connectionId={connectionId} />

      <QueryHistoryPanel
        items={history}
        loading={historyLoading}
        disabled={running}
        onRefresh={() => loadHistory(connectionId)}
        onLoadSql={handleLoadFromHistory}
        onRerun={handleRerunFromHistory}
      />
    </div>
  );
}
