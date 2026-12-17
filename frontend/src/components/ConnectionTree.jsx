import { useCallback, useEffect, useRef, useState } from 'react';
import { api } from '../api/client.js';
import { useTableSelection } from '../state/table-selection.jsx';
import './tree.css';

function dbKey(connectionId, database) {
  return `${connectionId}:${database}`;
}

// Дерево: подключение -> база -> таблицы. Уровни подгружаются по раскрытию.
// Быстрый фильтр: ввод части имени таблицы (например, "log") одним запросом
// по каждому подключению подгружает все его таблицы и показывает совпадения
// по всем базам сразу.
//
// Этап 31: выбор таблицы открывает её вкладкой на странице «Таблицы» -
// можно открыть несколько таблиц сразу, в том числе из разных подключений;
// уже открытые таблицы помечаются точкой, повторный клик активирует вкладку.
export default function ConnectionTree() {
  const { selection, tabs, openTable } = useTableSelection();
  const [connections, setConnections] = useState([]);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState(null);
  const [openConnections, setOpenConnections] = useState({});
  const [openDatabases, setOpenDatabases] = useState({});
  const [databases, setDatabases] = useState({});
  const [tables, setTables] = useState({});
  const [pending, setPending] = useState(null);
  const [filter, setFilter] = useState('');
  const [fullTrees, setFullTrees] = useState({});
  const fullTreesRef = useRef({});
  const inFlightRef = useRef(new Set());

  const loadConnections = useCallback(async () => {
    setLoading(true);
    setError(null);
    try {
      const response = await api.get('/connections');
      setConnections(response.data);
    } catch (err) {
      setError(err.message || 'Не удалось загрузить подключения');
    } finally {
      setLoading(false);
    }
  }, []);

  useEffect(() => {
    loadConnections();
  }, [loadConnections]);

  const needle = filter.trim().toLowerCase();

  // Подгружает полное дерево подключения (все базы и таблицы) одним запросом.
  const ensureFullTree = useCallback(async (connId) => {
    if (fullTreesRef.current[connId] || inFlightRef.current.has(connId)) return;
    inFlightRef.current.add(connId);
    try {
      const response = await api.get(`/connections/${connId}/tree`, {
        params: { include_columns: false },
      });
      const tree = response.data;
      fullTreesRef.current[connId] = tree;
      setFullTrees((prev) => ({ ...prev, [connId]: tree }));
    } catch (err) {
      fullTreesRef.current[connId] = {
        error: err.message || 'Ошибка поиска по таблицам',
      };
      setFullTrees((prev) => ({ ...prev, [connId]: fullTreesRef.current[connId] }));
    } finally {
      inFlightRef.current.delete(connId);
    }
  }, []);

  // Активен фильтр - раскрываем поиск по всем подключениям.
  useEffect(() => {
    if (!needle) return;
    for (const conn of connections) {
      ensureFullTree(conn.id);
    }
  }, [needle, connections, ensureFullTree]);

  async function toggleConnection(conn) {
    if (openConnections[conn.id]) {
      setOpenConnections((prev) => ({ ...prev, [conn.id]: false }));
      return;
    }
    setOpenConnections((prev) => ({ ...prev, [conn.id]: true }));
    if (databases[conn.id]) return;
    setPending(`c:${conn.id}`);
    try {
      const response = await api.get(`/connections/${conn.id}/databases`);
      setDatabases((prev) => ({ ...prev, [conn.id]: response.data }));
    } catch (err) {
      setDatabases((prev) => ({ ...prev, [conn.id]: { error: err.message || 'Ошибка загрузки баз' } }));
    } finally {
      setPending(null);
    }
  }

  async function toggleDatabase(conn, database) {
    const key = dbKey(conn.id, database);
    if (openDatabases[key]) {
      setOpenDatabases((prev) => ({ ...prev, [key]: false }));
      return;
    }
    setOpenDatabases((prev) => ({ ...prev, [key]: true }));
    if (tables[key]) return;
    setPending(`d:${key}`);
    try {
      const response = await api.get(`/connections/${conn.id}/tables`, { params: { database } });
      setTables((prev) => ({ ...prev, [key]: response.data }));
    } catch (err) {
      setTables((prev) => ({ ...prev, [key]: { error: err.message || 'Ошибка загрузки таблиц' } }));
    } finally {
      setPending(null);
    }
  }

  function onTable(conn, database, table) {
    openTable({
      connectionId: conn.id,
      connectionName: conn.name,
      kind: conn.kind,
      readOnly: Boolean(conn.read_only),
      database,
      schema: table.schema || null,
      table: table.name,
      tableType: table.table_type || 'table',
    });
  }

  const selectedKey = selection
    ? `${selection.connectionId}:${selection.database}:${selection.table}`
    : '';
  const openKeys = new Set(
    tabs.map((tab) => `${tab.connectionId}:${tab.database}:${tab.table}`)
  );

  // Совпадения фильтра в одном подключении, сгруппированные по базам.
  function filteredGroups(tree, wanted) {
    const groups = [];
    for (const dbNode of tree.databases || []) {
      const matches = (dbNode.tables || []).filter((table) =>
        String(table.name || '').toLowerCase().includes(wanted)
      );
      if (matches.length > 0) {
        groups.push({ database: dbNode.database, tables: matches });
      }
    }
    return groups;
  }

  return (
    <div className="db-tree">
      <div className="d-flex justify-content-between align-items-center mb-2 px-1">
        <span className="small text-uppercase text-secondary">Источники</span>
        <button type="button" className="btn btn-sm btn-outline-light py-0" onClick={loadConnections}>
          Обновить
        </button>
      </div>
      {/* Быстрый фильтр по части имени таблицы: ищет по таблицам всех подключений */}
      <div className="d-flex gap-1 mb-2 px-1">
        <input
          className="form-control form-control-sm tree-filter"
          value={filter}
          onChange={(e) => setFilter(e.target.value)}
          placeholder="Фильтр таблиц: часть имени"
          title="Быстрый фильтр: покажет таблицы, в имени которых есть введенный текст"
        />
        {filter && (
          <button
            type="button"
            className="btn btn-sm btn-outline-light py-0 px-1"
            onClick={() => setFilter('')}
            title="Очистить фильтр"
          >
            x
          </button>
        )}
      </div>
      {loading && <div className="small text-secondary px-1">Загрузка...</div>}
      {error && <div className="small text-warning px-1">{error}</div>}
      {!loading && connections.length === 0 && (
        <div className="small text-secondary px-1">Подключений пока нет.</div>
      )}

      {needle
        ? connections.map((conn) => {
            const tree = fullTrees[conn.id];
            return (
              <div key={conn.id} className="mb-1">
                <div className="d-flex justify-content-between align-items-center px-1">
                  <span className="small text-truncate">{conn.name}</span>
                  <span className="kind">{conn.kind}</span>
                </div>
                {!tree && <div className="small text-secondary px-1">Поиск...</div>}
                {tree && tree.error && (
                  <div className="small text-warning px-1">{tree.error}</div>
                )}
                {tree && !tree.error &&
                  (() => {
                    const groups = filteredGroups(tree, needle);
                    if (groups.length === 0) {
                      return (
                        <div className="small text-secondary px-1">Ничего не найдено</div>
                      );
                    }
                    return groups.map((group) => (
                      <div key={group.database}>
                        <div className="filter-db-name">{group.database}</div>
                        {group.tables.map((table) => {
                          const active =
                            selectedKey ===
                            `${conn.id}:${group.database}:${table.name}`;
                          const isOpen = openKeys.has(
                            `${conn.id}:${group.database}:${table.name}`
                          );
                          return (
                            <button
                              type="button"
                              key={`${table.schema || ''}.${table.name}`}
                              className={active ? 'node-btn active' : 'node-btn'}
                              onClick={() => onTable(conn, group.database, table)}
                            >
                              <span className="caret">
                                {table.table_type === 'view' ? 'вид' : 'таб'}
                              </span>
                              <span className="text-truncate">{table.name}</span>
                              {isOpen && !active && (
                                <span className="open-dot" title="Таблица открыта вкладкой на странице «Таблицы»" />
                              )}
                            </button>
                          );
                        })}
                      </div>
                    ));
                  })()}
              </div>
            );
          })
        : connections.map((conn) => {
        const open = Boolean(openConnections[conn.id]);
        const dbs = databases[conn.id];
        return (
          <div key={conn.id} className="mb-1">
            <button type="button" className="node-btn" onClick={() => toggleConnection(conn)}>
              <span className="caret">{open ? '▾' : '▸'}</span>
              <span className="text-truncate">{conn.name}</span>
              <span className="kind">{conn.kind}</span>
            </button>
            {open && (
              <div className="node">
                {pending === `c:${conn.id}` && <div className="small text-secondary">Загрузка...</div>}
                {dbs && dbs.error && <div className="small text-warning">{dbs.error}</div>}
                {Array.isArray(dbs) && dbs.length === 0 && (
                  <div className="small text-secondary">Баз нет</div>
                )}
                {Array.isArray(dbs) &&
                  dbs.map((database) => {
                    const key = dbKey(conn.id, database);
                    const dbOpen = Boolean(openDatabases[key]);
                    const tableList = tables[key];
                    return (
                      <div key={key}>
                        <button
                          type="button"
                          className="node-btn"
                          onClick={() => toggleDatabase(conn, database)}
                        >
                          <span className="caret">{dbOpen ? '▾' : '▸'}</span>
                          <span className="text-truncate">{database}</span>
                        </button>
                        {dbOpen && (
                          <div className="node">
                            {pending === `d:${key}` && (
                              <div className="small text-secondary">Загрузка...</div>
                            )}
                            {tableList && tableList.error && (
                              <div className="small text-warning">{tableList.error}</div>
                            )}
                            {Array.isArray(tableList) && tableList.length === 0 && (
                              <div className="small text-secondary">Таблиц нет</div>
                            )}
                            {Array.isArray(tableList) &&
                              tableList.map((table) => {
                                const active = selectedKey === `${conn.id}:${database}:${table.name}`;
                                const isOpen = openKeys.has(`${conn.id}:${database}:${table.name}`);
                                return (
                                  <button
                                    type="button"
                                    key={`${table.schema || ''}.${table.name}`}
                                    className={active ? 'node-btn active' : 'node-btn'}
                                    onClick={() => onTable(conn, database, table)}
                                  >
                                    <span className="caret">{table.table_type === 'view' ? 'вид' : 'таб'}</span>
                                    <span className="text-truncate">{table.name}</span>
                                    {isOpen && !active && (
                                      <span className="open-dot" title="Таблица открыта вкладкой на странице «Таблицы»" />
                                    )}
                                  </button>
                                );
                              })}
                          </div>
                        )}
                      </div>
                    );
                  })}
              </div>
            )}
          </div>
        );
      })}
    </div>
  );
}
