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
  fetchDatabases,
  fetchQueryHistory,
  fetchQueryLimits,
  rerunQueryHistory,
} from '../api/queries.js';

function createQueryId() {
  if (typeof crypto !== 'undefined' && typeof crypto.randomUUID === 'function') {
    return crypto.randomUUID().replace(/-/g, '');
  }
  return 'q_' + Date.now() + '_' + Math.random().toString(16).slice(2);
}

// Страница SQL-запросов и сценариев (P3.6 - P3.11).
export default function Queries() {
  const [connections, setConnections] = useState([]);
  const [connectionId, setConnectionId] = useState('');
  const [tree, setTree] = useState(null);
  const [database, setDatabase] = useState('');
  const [sqlText, setSqlText] = useState('SELECT 1 AS ok;');
  const [limits, setLimits] = useState({
    default_limit: 500,
    max_rows: 5000,
    default_timeout_ms: 30000,
    max_timeout_ms: 120000,
  });
  const [limit, setLimit] = useState(500);
  const [timeoutMs, setTimeoutMs] = useState(30000);
  const [running, setRunning] = useState(false);
  const [error, setError] = useState(null);
  const [pendingConfirmation, setPendingConfirmation] = useState(null);
  const [result, setResult] = useState(null);
  const [history, setHistory] = useState([]);
  const [historyLoading, setHistoryLoading] = useState(false);
  const [databases, setDatabases] = useState([]);
  const [databasesLoading, setDatabasesLoading] = useState(false);
  const activeQueryIdRef = useRef(null);
  const databasesRequestIdRef = useRef(0);

  useEffect(() => {
    fetchConnections()
      .then((items) => {
        setConnections(items);
        if (items.length > 0) {
          setConnectionId(String(items[0].id));
        }
      })
      .catch((err) => setError({ message: err.message || 'Не удалось загрузить подключения' }));

    fetchQueryLimits()
      .then((cfg) => {
        setLimits(cfg);
        setLimit(cfg.default_limit || 500);
        setTimeoutMs(cfg.default_timeout_ms || 30000);
      })
      .catch(() => {
        // Оставляем безопасные значения по умолчанию
      });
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

  // Выпадающий список БД: лёгкий эндпоинт /databases (как во вкладке
  // «Таблицы»). Раньше список строился по тяжёлому дереву /tree и не
  // сбрасывался при смене источника: пока MSSQL-дерево грузилось (на нем
  // секунды - все колонки всех таблиц), в списке оставались базы
  // предыдущего подключения (например, MySQL), их и выбирали - отсюда
  // «login failed» 18456 при выполнении запросов (Этап 22.2).
  useEffect(() => {
    if (!connectionId) {
      setDatabases([]);
      setDatabase('');
      return;
    }
    const requestId = ++databasesRequestIdRef.current;
    setDatabases([]); // чужой список не показываем ни мгновением
    setDatabasesLoading(true);
    fetchDatabases(connectionId)
      .then((names) => {
        if (requestId !== databasesRequestIdRef.current) return; // ответ устарел
        const available = (names || []).filter((name) => typeof name === 'string');
        setDatabases(available);
        // Автовыбор: БД, сохранённая в параметрах подключения, если она
        // доступна; иначе первая доступная база выбранного источника
        const savedDb = selectedConn?.params?.database || '';
        const firstDb =
          (savedDb && available.includes(savedDb) && savedDb) || available[0] || '';
        setDatabase(firstDb);
      })
      .catch(() => {
        if (requestId !== databasesRequestIdRef.current) return;
        setDatabases([]);
        setDatabase('');
      })
      .finally(() => {
        if (requestId === databasesRequestIdRef.current) setDatabasesLoading(false);
      });
  }, [connectionId, selectedConn]);

  // Дерево метаданных грузим только ради автодополнения таблиц/колонок в
  // редакторе - на выбор БД оно больше не влияет. Старое дерево сбрасываем
  // сразу, ответ с чужого подключения не может затереть свежий.
  useEffect(() => {
    if (!connectionId) {
      setTree(null);
      return;
    }
    let cancelled = false;
    setTree(null);
    fetchConnectionTree(connectionId)
      .then((data) => {
        if (!cancelled) setTree(data);
      })
      .catch(() => {
        if (!cancelled) setTree(null);
      });
    return () => {
      cancelled = true;
    };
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
    async (mode = 'query', confirmNoWhere = false) => {
      if (!connectionId || !sqlText.trim()) return;
      const queryId = createQueryId();
      activeQueryIdRef.current = queryId;
      setRunning(true);
      setError(null);
      setPendingConfirmation(null);
      try {
        const payload = {
          database: database || null,
          sql: sqlText,
          limit: Number(limit) || limits.default_limit,
          timeout_ms: Number(timeoutMs) || limits.default_timeout_ms,
          query_id: queryId,
          confirm_no_where: confirmNoWhere,
        };
        if (mode === 'script') {
          const data = await executeScript(connectionId, payload);
          setResult({ mode: 'script', data });
        } else {
          const data = await executeQuery(connectionId, payload);
          setResult({ mode: 'query', data });
        }
      } catch (err) {
        if (err.code === 'missing_where_confirmation') {
          setPendingConfirmation({
            mode,
            message: err.message,
            statements: err.details?.statements || [],
          });
        } else {
          setError({
            message: err.message || 'Ошибка выполнения SQL',
            statementIndex: err.details?.statement_index || null,
            sql: err.details?.sql || null,
          });
        }
      } finally {
        activeQueryIdRef.current = null;
        setRunning(false);
        loadHistory(connectionId);
      }
    },
    [connectionId, database, sqlText, limit, timeoutMs, limits, loadHistory]
  );

  const handleLoadFromHistory = useCallback((item) => {
    if (item.connection_id) setConnectionId(String(item.connection_id));
    setSqlText(item.sql_text || '');
    setPendingConfirmation(null);
  }, []);

  const handleRerunFromHistory = useCallback(
    async (item, confirmNoWhere = false) => {
      setRunning(true);
      setError(null);
      setPendingConfirmation(null);
      try {
        if (item.connection_id) setConnectionId(String(item.connection_id));
        setSqlText(item.sql_text || '');
        const rerun = await rerunQueryHistory(item.id, {
          limit: Number(limit) || limits.default_limit,
          timeout_ms: Number(timeoutMs) || limits.default_timeout_ms,
          confirm_no_where: confirmNoWhere,
        });
        if (rerun.mode === 'script' && rerun.script) {
          setResult({ mode: 'script', data: rerun.script });
        } else if (rerun.query) {
          setResult({ mode: 'query', data: rerun.query });
        }
      } catch (err) {
        if (err.code === 'missing_where_confirmation') {
          setPendingConfirmation({
            mode: 'rerun',
            item,
            message: err.message,
            statements: err.details?.statements || [],
          });
        } else {
          setError({
            message: err.message || 'Ошибка повторного запуска из истории',
            statementIndex: err.details?.statement_index || null,
            sql: err.details?.sql || null,
          });
        }
      } finally {
        setRunning(false);
        loadHistory(connectionId);
      }
    },
    [connectionId, limit, timeoutMs, limits, loadHistory]
  );

  const handleConfirmWithoutWhere = useCallback(() => {
    if (!pendingConfirmation) return;
    if (pendingConfirmation.mode === 'rerun' && pendingConfirmation.item) {
      handleRerunFromHistory(pendingConfirmation.item, true);
    } else {
      runSql(pendingConfirmation.mode, true);
    }
  }, [pendingConfirmation, handleRerunFromHistory, runSql]);

  const handleExplain = useCallback(async () => {
    if (!connectionId || !sqlText.trim()) return;
    setRunning(true);
    setError(null);
    setPendingConfirmation(null);
    try {
      const data = await explainQuery(connectionId, {
        database: database || null,
        sql: sqlText,
        timeout_ms: Number(timeoutMs) || limits.default_timeout_ms,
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
  }, [connectionId, database, sqlText, timeoutMs, limits]);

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

          {connectionId && databases.length > 0 && (
            <select
              className="form-select form-select-sm"
              style={{ width: 170 }}
              value={database}
              onChange={(e) => setDatabase(e.target.value)}
              aria-label="База данных"
            >
              {databases.map((name) => (
                <option key={name} value={name}>
                  {name}
                </option>
              ))}
            </select>
          )}
          {connectionId && databasesLoading && (
            <span className="small text-muted">базы загружаются…</span>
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

        <div
          className="input-group input-group-sm"
          style={{ width: 175 }}
          title={`Максимум строк: ${limits.max_rows}`}
        >
          <span className="input-group-text">Лимит</span>
          <input
            type="number"
            className="form-control"
            min={1}
            max={limits.max_rows}
            value={limit}
            onChange={(e) => setLimit(e.target.value)}
          />
        </div>
        <div
          className="input-group input-group-sm"
          style={{ width: 205 }}
          title={`Максимальная длительность: ${limits.max_timeout_ms} мс`}
        >
          <span className="input-group-text">Таймаут, мс</span>
          <input
            type="number"
            className="form-control"
            min={100}
            max={limits.max_timeout_ms}
            step={1000}
            value={timeoutMs}
            onChange={(e) => setTimeoutMs(e.target.value)}
          />
        </div>
        <span className="small text-muted">
          Макс: {limits.max_rows} стр. / {Math.round(limits.max_timeout_ms / 1000)} с
        </span>
      </div>

      {pendingConfirmation && (
        <div className="alert alert-warning py-2 mb-0 d-flex flex-column gap-2">
          <div className="fw-semibold">Требуется подтверждение</div>
          <div>{pendingConfirmation.message}</div>
          {pendingConfirmation.statements.length > 0 && (
            <ul className="small mb-0 ps-3">
              {pendingConfirmation.statements.map((st) => (
                <li key={st.statement_index}>
                  Оператор #{st.statement_index} ({st.operation}): <code>{st.sql_preview}</code>
                </li>
              ))}
            </ul>
          )}
          <div className="d-flex gap-2">
            <button
              type="button"
              className="btn btn-sm btn-warning"
              onClick={handleConfirmWithoutWhere}
              disabled={running}
            >
              Подтвердить и выполнить без WHERE
            </button>
            <button
              type="button"
              className="btn btn-sm btn-outline-secondary"
              onClick={() => setPendingConfirmation(null)}
              disabled={running}
            >
              Отмена
            </button>
          </div>
        </div>
      )}

      {error && (
        <div className="alert alert-danger py-2 mb-0">
          {error.statementIndex && (
            <div className="fw-semibold">Ошибка на операторе #{error.statementIndex}</div>
          )}
          <div>{error.message}</div>
          {error.sql && (
            <pre className="small bg-body-tertiary border rounded p-2 mt-2 mb-0">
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
        onRerun={(item) => handleRerunFromHistory(item, false)}
      />
    </div>
  );
}
