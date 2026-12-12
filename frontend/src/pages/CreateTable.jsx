import { useCallback, useEffect, useMemo, useRef, useState } from 'react';

import { COLUMN_TYPES, createTable } from '../api/tableDesigner.js';
import { fetchConnections, fetchDatabases } from '../api/queries.js';

// Вкладка «Создание таблиц» (Этап 23): визуальный редактор колонок.
//
// Оператор выбирает подключение и базу, задает имя таблицы и описывает
// колонки (имя, тип, длина/точность, PK, NOT NULL, UNIQUE, автоинкремент,
// DEFAULT). Бэкенд превращает описание в CREATE TABLE под диалект выбранной
// СУБД и выполняет его; сгенерированный DDL показывается для проверки
// до отправки (предпросмотр строится тем же сервисом на сервере при
// попытке создать; поле «выполненный DDL» отображается по ответу).

const DIALECT_HINTS = {
  sqlite: 'SQLite',
  mysql: 'MySQL',
  mssql: 'MSSQL',
  db2: 'Db2',
  dbf: 'DBF-зеркало',
  mdb: 'MS Access',
};

const KINDS_WITH_AI = new Set(['sqlite', 'mysql', 'mssql', 'db2']);

function uid() {
  if (typeof crypto !== 'undefined' && typeof crypto.randomUUID === 'function') {
    return crypto.randomUUID();
  }
  return 'c_' + Date.now() + '_' + Math.random().toString(16).slice(2);
}

function emptyColumn() {
  return {
    uid: uid(),
    name: '',
    base_type: 'int',
    length: 255,
    precision: 10,
    scale: 2,
    primary_key: false,
    nullable: true,
    unique: false,
    autoincrement: false,
    default: '',
  };
}

function errorMessage(err, fallback) {
  return err?.response?.data?.error?.message || err?.message || fallback;
}

// Подсказка типа в терминах выбранной СУБД (краткая, только для ориентра).
function typeHint(baseType) {
  const item = COLUMN_TYPES.find((entry) => entry.value === baseType);
  return item ? item.label : baseType;
}

export default function CreateTable() {
  const [connections, setConnections] = useState([]);
  const [connectionId, setConnectionId] = useState('');
  const [databases, setDatabases] = useState([]);
  const [database, setDatabase] = useState('');
  const [table, setTable] = useState('');
  const [columns, setColumns] = useState([emptyColumn()]);
  const [creating, setCreating] = useState(false);
  const [error, setError] = useState(null);
  const [created, setCreated] = useState(null);
  const loadDatabasesIdRef = useRef(0);

  const selectedConnection = useMemo(
    () => connections.find((item) => String(item.id) === String(connectionId)) || null,
    [connections, connectionId]
  );

  const writableConnections = useMemo(
    () => connections.filter((item) => !item.read_only),
    [connections]
  );

  useEffect(() => {
    fetchConnections()
      .then((items) => {
        setConnections(items);
        const firstWritable = items.find((item) => !item.read_only);
        if (firstWritable) {
          setConnectionId(String(firstWritable.id));
        }
      })
      .catch((err) => setError(errorMessage(err, 'Не удалось загрузить подключения')));
  }, []);

  // Базы выбранного подключения (лёгкий эндпоинт /databases, как в «Таблицах»).
  useEffect(() => {
    if (!connectionId) {
      setDatabases([]);
      setDatabase('');
      return;
    }
    const requestId = ++loadDatabasesIdRef.current;
    fetchDatabases(Number(connectionId))
      .then((items) => {
        if (requestId !== loadDatabasesIdRef.current) return;
        setDatabases(Array.isArray(items) ? items : []);
        setDatabase(Array.isArray(items) && items.length > 0 ? String(items[0]) : '');
      })
      .catch((err) => {
        if (requestId !== loadDatabasesIdRef.current) return;
        setDatabases([]);
        setDatabase('');
        setError(errorMessage(err, 'Не удалось загрузить список баз'));
      });
  }, [connectionId]);

  const updateColumn = useCallback((columnUid, patch) => {
    setColumns((prev) =>
      prev.map((column) => (column.uid === columnUid ? { ...column, ...patch } : column))
    );
  }, []);

  const addColumn = useCallback(() => {
    setColumns((prev) => [...prev, emptyColumn()]);
  }, []);

  const removeColumn = useCallback((columnUid) => {
    setColumns((prev) => {
      const next = prev.filter((column) => column.uid !== columnUid);
      return next.length > 0 ? next : [emptyColumn()];
    });
  }, []);

  const moveColumn = useCallback((columnUid, direction) => {
    setColumns((prev) => {
      const index = prev.findIndex((column) => column.uid === columnUid);
      if (index < 0) return prev;
      const target = index + direction;
      if (target < 0 || target >= prev.length) return prev;
      const next = [...prev];
      const [item] = next.splice(index, 1);
      next.splice(target, 0, item);
      return next;
    });
  }, []);

  const aiSupported = selectedConnection
    ? KINDS_WITH_AI.has(selectedConnection.kind)
    : false;

  const hasPrimaryKey = columns.some((column) => column.primary_key);

  // Локальная валидация перед отправкой: пустые имена, дубли, PK.
  const localProblems = useMemo(() => {
    const problems = [];
    const seen = new Set();
    columns.forEach((column, index) => {
      const name = (column.name || '').trim();
      if (!name) {
        problems.push(`Колонка №${index + 1}: имя не заполнено`);
      } else if (seen.has(name.casefold ? name.toLowerCase() : name)) {
        problems.push(`Колонка «${name}» встречается дважды`);
      } else {
        seen.add(name.toLowerCase());
      }
      if (column.base_type === 'varchar' && (!column.length || column.length < 1)) {
        problems.push(`Колонка «${name || '№' + (index + 1)}»: длина VARCHAR должна быть ≥ 1`);
      }
      if (column.autoincrement && !['int', 'bigint'].includes(column.base_type)) {
        problems.push(
          `Колонка «${name || '№' + (index + 1)}»: автоинкремент доступен только для целых типов`
        );
      }
    });
    if (columns.length === 0) {
      problems.push('Нужна хотя бы одна колонка');
    }
    if (!hasPrimaryKey) {
      problems.push('Хотя бы одна колонка должна быть первичным ключом');
    }
    return problems;
  }, [columns, hasPrimaryKey]);

  const payload = useMemo(
    () => ({
      database: database || null,
      table: table.trim(),
      columns: columns.map((column) => ({
        name: (column.name || '').trim(),
        base_type: column.base_type,
        length: column.base_type === 'varchar' ? Number(column.length) || 255 : null,
        precision: Number(column.precision) || 10,
        scale: Number(column.scale) || 0,
        primary_key: Boolean(column.primary_key),
        nullable: Boolean(column.nullable),
        unique: Boolean(column.unique),
        autoincrement: Boolean(column.autoincrement),
        default: (column.default || '').trim() === '' ? null : column.default.trim(),
      })),
    }),
    [database, table, columns]
  );

  const canSubmit =
    !creating &&
    payload.table !== '' &&
    localProblems.length === 0 &&
    Boolean(connectionId) &&
    (selectedConnection ? selectedConnection.kind !== 'dbf' : true);

  const submit = useCallback(async () => {
    if (!canSubmit) return;
    setCreating(true);
    setError(null);
    setCreated(null);
    try {
      const result = await createTable(Number(connectionId), payload);
      setCreated(result);
    } catch (err) {
      setError(errorMessage(err, 'Не удалось создать таблицу'));
    } finally {
      setCreating(false);
    }
  }, [canSubmit, connectionId, payload]);

  const reset = useCallback(() => {
    setTable('');
    setColumns([emptyColumn()]);
    setError(null);
    setCreated(null);
  }, []);

  return (
    <div>
      <div className="d-flex justify-content-between align-items-center mb-3">
        <div>
          <h1 className="h4 mb-1">Создание таблиц</h1>
          <p className="text-muted mb-0">
            Визуальный редактор колонок: опишите структуру, сервер соберет CREATE TABLE
            под диалект выбранной СУБД и выполнит его.
          </p>
        </div>
      </div>

      {writableConnections.length === 0 && (
        <div className="alert alert-warning py-2">
          Нет подключений с правом записи. Создайте подключение без флага «только чтение»
          на странице «Настройки».
        </div>
      )}

      <div className="row g-3 mb-3">
        <div className="col-md-4">
          <label className="form-label" htmlFor="td-connection">Подключение</label>
          <select
            id="td-connection"
            className="form-select"
            value={connectionId}
            onChange={(e) => setConnectionId(e.target.value)}
          >
            {writableConnections.map((item) => (
              <option key={item.id} value={item.id}>
                {item.name} ({DIALECT_HINTS[item.kind] || item.kind})
              </option>
            ))}
          </select>
        </div>
        <div className="col-md-4">
          <label className="form-label" htmlFor="td-database">База данных</label>
          <select
            id="td-database"
            className="form-select"
            value={database}
            onChange={(e) => setDatabase(e.target.value)}
            disabled={databases.length === 0}
          >
            {databases.length === 0 && <option value="">—</option>}
            {databases.map((item) => (
              <option key={item} value={item}>
                {item}
              </option>
            ))}
          </select>
        </div>
        <div className="col-md-4">
          <label className="form-label" htmlFor="td-table">Имя таблицы</label>
          <input
            id="td-table"
            className="form-control"
            value={table}
            onChange={(e) => setTable(e.target.value)}
            placeholder="например, orders"
            maxLength={128}
          />
        </div>
      </div>

      {selectedConnection && selectedConnection.kind === 'dbf' && (
        <div className="alert alert-warning py-2">
          Подключение DBF хранит файлы как зеркало SQLite: создавать таблицы в нем
          не поддерживается. Выберите SQLite/MySQL/MSSQL/Db2 подключение.
        </div>
      )}

      <div className="table-responsive">
        <table className="table table-bordered align-middle mb-2">
          <thead className="table-light">
            <tr>
              <th style={{ width: 40 }}>№</th>
              <th style={{ minWidth: 160 }}>Имя</th>
              <th style={{ minWidth: 200 }}>Тип</th>
              <th style={{ width: 90 }} title="Длина VARCHAR">Длина</th>
              <th style={{ width: 70 }} title="Точность DECIMAL">Точн.</th>
              <th style={{ width: 70 }} title="Масштаб DECIMAL">Масшт.</th>
              <th className="text-center" title="Первичный ключ">PK</th>
              <th className="text-center" title="Разрешить NULL">NULL</th>
              <th className="text-center" title="Уникальные значения">UNIQ</th>
              <th className="text-center" title="Автоинкремент">AI</th>
              <th style={{ minWidth: 140 }}>DEFAULT</th>
              <th style={{ width: 90 }}>Порядок</th>
              <th style={{ width: 44 }} />
            </tr>
          </thead>
          <tbody>
            {columns.map((column, index) => {
              const typeMeta = COLUMN_TYPES.find((entry) => entry.value === column.base_type);
              return (
                <tr key={column.uid}>
                  <td className="text-muted">{index + 1}</td>
                  <td>
                    <input
                      className="form-control form-control-sm"
                      value={column.name}
                      onChange={(e) => updateColumn(column.uid, { name: e.target.value })}
                      placeholder="имя_колонки"
                      maxLength={128}
                      aria-label="Имя колонки"
                    />
                  </td>
                  <td>
                    <select
                      className="form-select form-select-sm"
                      value={column.base_type}
                      onChange={(e) => {
                        const nextType = e.target.value;
                        updateColumn(column.uid, {
                          base_type: nextType,
                          // автоинкремент доступен только целым типам
                          autoincrement:
                            nextType === 'int' || nextType === 'bigint'
                              ? column.autoincrement
                              : false,
                        });
                      }}
                      aria-label="Тип колонки"
                    >
                      {COLUMN_TYPES.map((entry) => (
                        <option key={entry.value} value={entry.value}>
                          {entry.label}
                        </option>
                      ))}
                    </select>
                  </td>
                  <td>
                    <input
                      className="form-control form-control-sm"
                      type="number"
                      min={1}
                      max={10000}
                      value={column.length}
                      onChange={(e) => updateColumn(column.uid, { length: e.target.value })}
                      disabled={!(typeMeta && typeMeta.hasLength)}
                      aria-label="Длина"
                    />
                  </td>
                  <td>
                    <input
                      className="form-control form-control-sm"
                      type="number"
                      min={1}
                      max={38}
                      value={column.precision}
                      onChange={(e) => updateColumn(column.uid, { precision: e.target.value })}
                      disabled={!(typeMeta && typeMeta.hasPrecision)}
                      aria-label="Точность"
                    />
                  </td>
                  <td>
                    <input
                      className="form-control form-control-sm"
                      type="number"
                      min={0}
                      max={18}
                      value={column.scale}
                      onChange={(e) => updateColumn(column.uid, { scale: e.target.value })}
                      disabled={!(typeMeta && typeMeta.hasPrecision)}
                      aria-label="Масштаб"
                    />
                  </td>
                  <td className="text-center">
                    <input
                      className="form-check-input"
                      type="checkbox"
                      checked={column.primary_key}
                      onChange={(e) =>
                        updateColumn(column.uid, {
                          primary_key: e.target.checked,
                          // PK-колонка не бывает nullable в любом диалекте
                          nullable: e.target.checked ? false : column.nullable,
                        })
                      }
                      aria-label="Первичный ключ"
                    />
                  </td>
                  <td className="text-center">
                    <input
                      className="form-check-input"
                      type="checkbox"
                      checked={column.nullable}
                      onChange={(e) => updateColumn(column.uid, { nullable: e.target.checked })}
                      disabled={column.primary_key}
                      aria-label="Разрешить NULL"
                    />
                  </td>
                  <td className="text-center">
                    <input
                      className="form-check-input"
                      type="checkbox"
                      checked={column.unique}
                      onChange={(e) => updateColumn(column.uid, { unique: e.target.checked })}
                      disabled={column.primary_key}
                      aria-label="Уникальность"
                    />
                  </td>
                  <td className="text-center">
                    <input
                      className="form-check-input"
                      type="checkbox"
                      checked={column.autoincrement}
                      onChange={(e) => updateColumn(column.uid, { autoincrement: e.target.checked })}
                      disabled={
                        !['int', 'bigint'].includes(column.base_type) ||
                        !column.primary_key ||
                        !aiSupported
                      }
                      title={
                        aiSupported
                          ? 'Автоинкремент'
                          : 'Автоинкремент не поддерживается этим источником'
                      }
                      aria-label="Автоинкремент"
                    />
                  </td>
                  <td>
                    <input
                      className="form-control form-control-sm"
                      value={column.default || ''}
                      onChange={(e) => updateColumn(column.uid, { default: e.target.value })}
                      placeholder="значение"
                      maxLength={255}
                      aria-label="Значение по умолчанию"
                    />
                  </td>
                  <td className="text-nowrap">
                    <button
                      type="button"
                      className="btn btn-sm btn-outline-secondary py-0 px-1"
                      onClick={() => moveColumn(column.uid, -1)}
                      disabled={index === 0}
                      aria-label="Выше"
                    >
                      ↑
                    </button>{' '}
                    <button
                      type="button"
                      className="btn btn-sm btn-outline-secondary py-0 px-1"
                      onClick={() => moveColumn(column.uid, 1)}
                      disabled={index === columns.length - 1}
                      aria-label="Ниже"
                    >
                      ↓
                    </button>
                  </td>
                  <td className="text-center">
                    <button
                      type="button"
                      className="btn btn-sm btn-outline-danger py-0 px-2"
                      onClick={() => removeColumn(column.uid)}
                      aria-label="Удалить колонку"
                    >
                      ✕
                    </button>
                  </td>
                </tr>
              );
            })}
          </tbody>
        </table>
      </div>

      <div className="d-flex flex-wrap gap-2 mb-3">
        <button type="button" className="btn btn-sm btn-outline-primary" onClick={addColumn}>
          + Добавить колонку
        </button>
        <button type="button" className="btn btn-sm btn-outline-secondary" onClick={reset}>
          Очистить
        </button>
        <button
          type="button"
          className="btn btn-sm btn-primary ms-auto"
          onClick={submit}
          disabled={!canSubmit}
          title={
            localProblems.length > 0
              ? localProblems[0]
              : payload.table === ''
                  ? 'Задайте имя таблицы'
                  : 'Создать таблицу'
          }
        >
          {creating ? 'Создание...' : 'Создать таблицу'}
        </button>
      </div>

      {localProblems.length > 0 && (
        <div className="alert alert-warning py-2 mb-3">
          {localProblems.map((problem) => (
            <div key={problem}>{problem}</div>
          ))}
        </div>
      )}

      {error && <div className="alert alert-danger py-2 mb-3">{error}</div>}

      {created && (
        <div className="alert alert-success py-2 mb-2">
          Таблица «{created.table}» создана ({created.duration_ms} мс). Откройте вкладку
          «Таблицы» и выберите её в дереве слева.
        </div>
      )}

      {created && (
        <div className="mb-3">
          <div className="fw-semibold mb-1">Выполненный DDL:</div>
          <pre className="border rounded p-2 mb-0 bg-body-tertiary" style={{ whiteSpace: 'pre-wrap' }}>
            {created.ddl}
          </pre>
        </div>
      )}
    </div>
  );
}
