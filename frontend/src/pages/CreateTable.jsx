import { useCallback, useEffect, useMemo, useRef, useState } from 'react';

import {
  COLUMN_TYPES,
  alterTable,
  baseTypeFromSqlType,
  copyTextToClipboard,
  createTable,
  downloadTextFile,
  dropTable,
  fetchExistingTables,
  fetchTableStructure,
  previewCreateDdl,
  selectElementText,
  stripDefaultQuotes,
  truncateTable,
} from '../api/tableDesigner.js';
import { fetchConnections, fetchDatabases } from '../api/queries.js';

// Вкладка «Создание таблиц» (Этап 23 + Этап 29): визуальный редактор колонок.
//
// Два режима:
// - «Создать»: оператор задает имя таблицы и описывает колонки (имя, тип,
//   длина/точность, PK, NOT NULL, UNIQUE, автоинкремент, DEFAULT). Бэкенд
//   превращает описание в CREATE TABLE под диалект выбранной СУБД; DDL можно
//   посмотреть заранее (предпросмотр) и выполнить.
// - «Изменить»: выбирается существующая таблица, её структура загружается в
//   тот же редактор. После правок сервер сравнивает структуру с текущей и
//   выполняет только нужные ALTER-операторы (добавление/удаление/изменение
//   колонок, переименование таблицы); операторы можно посмотреть заранее.
//
// В обоих режимах доступен SQL-скрипт: скопировать в буфер обмена или
// скачать текстовым файлом .sql (скрипт CREATE TABLE текущей/проектируемой
// таблицы).
//
// Дополнение к задаче 18 - обслуживание выбранной таблицы в режиме «Изменить»:
// - «Очистить таблицу» - все строки удаляются (TRUNCATE TABLE на MySQL/MSSQL,
//   DELETE FROM на остальных СУБД), структура сохраняется; подтверждение в
//   модальном окне с опцией принудительного DELETE (MSSQL с внешними ключами);
// - «Удалить таблицу» - DROP TABLE целиком, подтверждение вводом имени таблицы.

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

// Структура таблицы с сервера -> колонки редактора (режим «Изменить»).
function structureToColumns(structure) {
  const pkNames = new Set((structure.primary_key || []).map((name) => name.toLowerCase()));
  const ddlText = String(structure.ddl || '');
  const autoincrementHint = /auto_increment|\bidentity\b|autoincrement/i.test(ddlText);
  const uniqueColumns = new Set();
  for (const index of structure.indexes || []) {
    if (index.unique && !index.primary && (index.columns || []).length === 1) {
      uniqueColumns.add(String(index.columns[0]).toLowerCase());
    }
  }
  return (structure.columns || []).map((column) => {
    const lower = String(column.name).toLowerCase();
    const mapped = baseTypeFromSqlType(column.data_type);
    const isPk = pkNames.has(lower);
    return {
      uid: uid(),
      name: column.name,
      base_type: mapped.base_type,
      length: mapped.length || (column.max_length || 255),
      precision: mapped.precision || 10,
      scale: mapped.scale === null || mapped.scale === undefined ? 0 : mapped.scale,
      primary_key: isPk,
      nullable: isPk ? false : Boolean(column.nullable),
      unique: uniqueColumns.has(lower),
      autoincrement: isPk && autoincrementHint && ['int', 'bigint'].includes(mapped.base_type),
      default: stripDefaultQuotes(column.default),
    };
  });
}

// Блок SQL-скрипта: текст DDL + копирование в буфер + скачивание .sql.
// Если браузер запретил доступ к буферу (например, http-страница без https),
// текст выделяется - остается нажать Ctrl+C.
function DdlBlock({ title, ddl, fileName }) {
  const [copied, setCopied] = useState(null);
  const preRef = useRef(null);

  async function handleCopy() {
    const ok = await copyTextToClipboard(ddl);
    if (ok) {
      setCopied('Скопировано');
    } else if (preRef.current && selectElementText(preRef.current)) {
      setCopied('Буфер недоступен: текст выделен - нажмите Ctrl+C');
    } else {
      setCopied('Не удалось скопировать');
    }
    setTimeout(() => setCopied(null), 3000);
  }

  function handleDownload() {
    downloadTextFile(ddl, fileName, 'application/sql;charset=utf-8');
  }

  if (!ddl) return null;

  return (
    <div className="mb-3">
      <div className="d-flex align-items-center gap-2 mb-1">
        <span className="fw-semibold">{title}</span>
        <button
          type="button"
          className="btn btn-sm btn-outline-secondary py-0 px-2"
          onClick={handleCopy}
          title="Скопировать SQL-скрипт в буфер обмена"
        >
          {copied || 'В буфер'}
        </button>
        <button
          type="button"
          className="btn btn-sm btn-outline-secondary py-0 px-2"
          onClick={handleDownload}
          title="Скачать SQL-скрипт текстовым файлом .sql"
        >
          Скачать .sql
        </button>
      </div>
      <pre
        ref={preRef}
        className="border rounded p-2 mb-0 bg-body-tertiary"
        style={{ whiteSpace: 'pre-wrap' }}
      >
        {ddl}
      </pre>
    </div>
  );
}

export default function CreateTable() {
  const [mode, setMode] = useState('create'); // 'create' | 'edit'
  const [connections, setConnections] = useState([]);
  const [connectionId, setConnectionId] = useState('');
  const [databases, setDatabases] = useState([]);
  const [database, setDatabase] = useState('');
  const [table, setTable] = useState('');
  const [columns, setColumns] = useState([emptyColumn()]);
  const [creating, setCreating] = useState(false);
  const [error, setError] = useState(null);
  const [created, setCreated] = useState(null);
  const [previewDdl, setPreviewDdl] = useState(null);
  const [previewing, setPreviewing] = useState(false);

  // Режим «Изменить существующую таблицу»
  const [existingTables, setExistingTables] = useState([]);
  const [editingTable, setEditingTable] = useState('');
  const [structureDdl, setStructureDdl] = useState(null);
  const [structureHasPk, setStructureHasPk] = useState(true);
  const [loadingStructure, setLoadingStructure] = useState(false);
  const [altering, setAltering] = useState(false);
  const [alterResult, setAlterResult] = useState(null);
  const loadDatabasesIdRef = useRef(0);

  // Обслуживание таблицы (дополнение к задаче 18): очистка и удаление.
  // maintenanceAction - открытый диалог подтверждения: null | 'truncate' | 'drop'
  const [maintenanceAction, setMaintenanceAction] = useState(null);
  const [maintenanceBusy, setMaintenanceBusy] = useState(false);
  const [maintenanceResult, setMaintenanceResult] = useState(null);
  const [truncateUseDelete, setTruncateUseDelete] = useState(false);
  const [dropConfirmName, setDropConfirmName] = useState('');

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

  // Список существующих таблиц выбранной базы (для режима изменения).
  const refreshExistingTables = useCallback(async () => {
    if (!connectionId) {
      setExistingTables([]);
      return;
    }
    try {
      const items = await fetchExistingTables(Number(connectionId), database || null);
      setExistingTables(
        (Array.isArray(items) ? items : []).filter((item) => item.table_type !== 'view')
      );
    } catch (err) {
      setExistingTables([]);
    }
  }, [connectionId, database]);

  useEffect(() => {
    refreshExistingTables();
  }, [refreshExistingTables]);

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

  // Локальная валидация перед отправкой: пустые имена, дубли, PK.
  // В режиме изменения таблицы без первичного ключа требование PK снимается.
  const requirePk = mode === 'create' || structureHasPk;
  const hasPrimaryKey = columns.some((column) => column.primary_key);

  const localProblems = useMemo(() => {
    const problems = [];
    const seen = new Set();
    columns.forEach((column, index) => {
      const name = (column.name || '').trim();
      if (!name) {
        problems.push(`Колонка №${index + 1}: имя не заполнено`);
      } else if (seen.has(name.toLowerCase())) {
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
    if (requirePk && !hasPrimaryKey) {
      problems.push('Хотя бы одна колонка должна быть первичным ключом');
    }
    return problems;
  }, [columns, hasPrimaryKey, requirePk]);

  const payload = useMemo(
    () => ({
      database: database || null,
      table: (mode === 'edit' ? editingTable : table).trim(),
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
    [database, table, editingTable, mode, columns]
  );

  const canSubmit =
    mode === 'create'
      ? !creating &&
        payload.table !== '' &&
        localProblems.length === 0 &&
        Boolean(connectionId) &&
        (selectedConnection ? selectedConnection.kind !== 'dbf' : true)
      : !altering &&
        editingTable !== '' &&
        localProblems.length === 0 &&
        Boolean(connectionId);

  // Загрузка структуры выбранной таблицы в редактор (режим «Изменить»).
  const loadStructure = useCallback(
    async (name) => {
      if (!connectionId || !name) {
        setStructureDdl(null);
        setStructureHasPk(true);
        return;
      }
      setLoadingStructure(true);
      setError(null);
      try {
        const structure = await fetchTableStructure(Number(connectionId), {
          database,
          table: name,
        });
        setColumns(structureToColumns(structure));
        setStructureDdl(structure.ddl || null);
        setStructureHasPk((structure.primary_key || []).length > 0);
        setAlterResult(null);
      } catch (err) {
        setColumns([emptyColumn()]);
        setStructureDdl(null);
        setStructureHasPk(true);
        setError(errorMessage(err, 'Не удалось загрузить структуру таблицы'));
      } finally {
        setLoadingStructure(false);
      }
    },
    [connectionId, database]
  );

  const onEditingTableChange = useCallback(
    (name) => {
      setEditingTable(name);
      setCreated(null);
      setPreviewDdl(null);
      setMaintenanceResult(null);
      if (name) {
        loadStructure(name);
      } else {
        setColumns([emptyColumn()]);
        setStructureDdl(null);
        setStructureHasPk(true);
      }
    },
    [loadStructure]
  );

  const submit = useCallback(async () => {
    if (mode !== 'create' || !canSubmit) return;
    setCreating(true);
    setError(null);
    setCreated(null);
    try {
      const result = await createTable(Number(connectionId), payload);
      setCreated(result);
      refreshExistingTables();
    } catch (err) {
      setError(errorMessage(err, 'Не удалось создать таблицу'));
    } finally {
      setCreating(false);
    }
  }, [canSubmit, connectionId, payload, mode, refreshExistingTables]);

  // Предпросмотр CREATE TABLE без выполнения (режим «Создать»).
  const submitPreview = useCallback(async () => {
    if (mode !== 'create' || localProblems.length > 0 || !connectionId) return;
    setPreviewing(true);
    setError(null);
    setPreviewDdl(null);
    try {
      const result = await previewCreateDdl(Number(connectionId), payload);
      setPreviewDdl(result.ddl);
    } catch (err) {
      setError(errorMessage(err, 'Не удалось собрать DDL'));
    } finally {
      setPreviewing(false);
    }
  }, [mode, connectionId, payload, localProblems]);

  // Применение изменений структуры (режим «Изменить»).
  const submitAlter = useCallback(
    async (dryRun) => {
      if (mode !== 'edit' || !canSubmit) return;
      setAltering(true);
      setError(null);
      setAlterResult(null);
      try {
        const newName = table.trim() !== '' && table.trim() !== editingTable ? table.trim() : null;
        const result = await alterTable(Number(connectionId), {
          database,
          table: editingTable,
          new_name: newName,
          columns: payload.columns,
          dry_run: dryRun,
        });
        if (!dryRun) {
          // после применения: обновляем выбор и DDL (таблица могла переименоваться);
          // итог применения показываем ПОСЛЕ перезагрузки структуры
          const newNameFinal = result.new_table || editingTable;
          setEditingTable(newNameFinal);
          refreshExistingTables();
          await loadStructure(newNameFinal);
        }
        setAlterResult(result);
      } catch (err) {
        setError(errorMessage(err, 'Не удалось изменить структуру таблицы'));
      } finally {
        setAltering(false);
      }
    },
    [mode, canSubmit, connectionId, database, editingTable, table, payload, refreshExistingTables, loadStructure]
  );

  const reset = useCallback(() => {
    setTable('');
    setColumns([emptyColumn()]);
    setError(null);
    setCreated(null);
    setPreviewDdl(null);
    setAlterResult(null);
    setMaintenanceResult(null);
  }, []);

  const switchMode = useCallback((nextMode) => {
    setMode(nextMode);
    setError(null);
    setCreated(null);
    setPreviewDdl(null);
    setAlterResult(null);
    setMaintenanceResult(null);
    setTable('');
    setColumns([emptyColumn()]);
    setEditingTable('');
    setStructureDdl(null);
    setStructureHasPk(true);
  }, []);

  // Диалоги подтверждения очистки/удаления (дополнение к задаче 18).
  const openMaintenance = useCallback((action) => {
    setMaintenanceAction(action);
    setMaintenanceResult(null);
    setTruncateUseDelete(false);
    setDropConfirmName('');
  }, []);

  const closeMaintenance = useCallback(() => {
    if (maintenanceBusy) return;
    setMaintenanceAction(null);
    setDropConfirmName('');
  }, [maintenanceBusy]);

  // Очистка таблицы: DELETE/TRUNCATE выполняется на сервере, число строк
  // в ответе считается до выполнения оператора.
  const submitTruncate = useCallback(async () => {
    if (mode !== 'edit' || editingTable === '' || maintenanceBusy) return;
    setMaintenanceBusy(true);
    setError(null);
    try {
      const result = await truncateTable(Number(connectionId), {
        database,
        table: editingTable,
        use_delete: truncateUseDelete,
      });
      setMaintenanceResult({ kind: 'truncate', ...result });
      setMaintenanceAction(null);
      setDropConfirmName('');
      refreshExistingTables();
    } catch (err) {
      setError(errorMessage(err, 'Не удалось очистить таблицу'));
      setMaintenanceAction(null);
    } finally {
      setMaintenanceBusy(false);
    }
  }, [mode, editingTable, maintenanceBusy, connectionId, database, truncateUseDelete, refreshExistingTables]);

  // Удаление таблицы целиком: после успеха редактор сбрасывается, выбор
  // очищается, список таблиц обновляется (удаленной таблицы в нем больше нет).
  const submitDrop = useCallback(async () => {
    if (mode !== 'edit' || editingTable === '' || maintenanceBusy) return;
    setMaintenanceBusy(true);
    setError(null);
    try {
      const result = await dropTable(Number(connectionId), {
        database,
        table: editingTable,
      });
      setMaintenanceResult({ kind: 'drop', ...result });
      setMaintenanceAction(null);
      setDropConfirmName('');
      setEditingTable('');
      setTable('');
      setColumns([emptyColumn()]);
      setStructureDdl(null);
      setStructureHasPk(true);
      setAlterResult(null);
      refreshExistingTables();
    } catch (err) {
      setError(errorMessage(err, 'Не удалось удалить таблицу'));
      setMaintenanceAction(null);
    } finally {
      setMaintenanceBusy(false);
    }
  }, [mode, editingTable, maintenanceBusy, connectionId, database, refreshExistingTables]);

  // Предпросмотр оператора обслуживания в диалоге подтверждения: точную
  // запись по диалекту строит сервер, здесь достаточно общей формы.
  const maintenanceStatement = useMemo(() => {
    if (!maintenanceAction || editingTable === '') return '';
    if (maintenanceAction === 'truncate') {
      const nativeTruncate =
        selectedConnection && ['mysql', 'mssql'].includes(selectedConnection.kind);
      const verb = nativeTruncate && !truncateUseDelete ? 'TRUNCATE TABLE ' : 'DELETE FROM ';
      return verb + editingTable + ';';
    }
    return 'DROP TABLE ' + editingTable + ';';
  }, [maintenanceAction, editingTable, selectedConnection, truncateUseDelete]);

  const dropSupported = !(selectedConnection && selectedConnection.kind === 'dbf');

  const currentDdl = mode === 'edit' ? structureDdl : previewDdl;
  const currentDdlFile = mode === 'edit'
    ? ((editingTable || 'table') + '_create.sql')
    : ((table || 'table') + '_create.sql');

  return (
    <div>
      <div className="mb-3">
        <h1 className="h4 mb-1">Создание таблиц</h1>
        <p className="text-muted mb-0">
          Визуальный редактор колонок: создайте новую таблицу или измените структуру
          существующей. SQL-скрипт создания можно скопировать в буфер или скачать
          файлом .sql. Для выбранной таблицы доступны очистка (TRUNCATE/DELETE)
          и удаление (DROP).
        </p>
      </div>

      {writableConnections.length === 0 && (
        <div className="alert alert-warning py-2">
          Нет подключений с правом записи. Создайте подключение без флага «только чтение»
          на странице «Настройки».
        </div>
      )}

      <ul className="nav nav-tabs mb-3" role="tablist">
        <li className="nav-item" role="presentation">
          <button
            type="button"
            role="tab"
            aria-selected={mode === 'create'}
            className={'nav-link py-1' + (mode === 'create' ? ' active' : '')}
            onClick={() => switchMode('create')}
          >
            Создать таблицу
          </button>
        </li>
        <li className="nav-item" role="presentation">
          <button
            type="button"
            role="tab"
            aria-selected={mode === 'edit'}
            className={'nav-link py-1' + (mode === 'edit' ? ' active' : '')}
            onClick={() => switchMode('edit')}
          >
            Изменить существующую
          </button>
        </li>
      </ul>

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
        {mode === 'create' ? (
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
        ) : (
          <div className="col-md-2">
            <label className="form-label" htmlFor="td-existing">Таблица</label>
            <select
              id="td-existing"
              className="form-select"
              value={editingTable}
              onChange={(e) => onEditingTableChange(e.target.value)}
            >
              <option value="">— выберите таблицу —</option>
              {existingTables.map((item) => (
                <option key={(item.schema || '') + '.' + item.name} value={item.name}>
                  {item.name}
                </option>
              ))}
            </select>
          </div>
        )}
        {mode === 'edit' && (
          <div className="col-md-2">
            <label className="form-label" htmlFor="td-newname">
              Новое имя (переименование)
            </label>
            <input
              id="td-newname"
              className="form-control"
              value={table}
              onChange={(e) => setTable(e.target.value)}
              placeholder={editingTable || 'не менять'}
              maxLength={128}
              title="Заполните, чтобы переименовать таблицу"
            />
          </div>
        )}
      </div>

      {selectedConnection && selectedConnection.kind === 'dbf' && mode === 'create' && (
        <div className="alert alert-warning py-2">
          Подключение DBF хранит файлы как зеркало SQLite: создавать таблицы в нем
          не поддерживается. Выберите SQLite/MySQL/MSSQL/Db2 подключение.
        </div>
      )}

      {mode === 'edit' && loadingStructure && (
        <div className="text-muted mb-2">Загрузка структуры...</div>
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
        {mode === 'create' && (
          <>
            <button
              type="button"
              className="btn btn-sm btn-outline-secondary"
              onClick={submitPreview}
              disabled={previewing || localProblems.length > 0 || !connectionId || table.trim() === ''}
              title="Собрать CREATE TABLE под диалект СУБД без выполнения"
            >
              {previewing ? 'Сборка...' : 'Предпросмотр DDL'}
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
          </>
        )}
        {mode === 'edit' && editingTable !== '' && (
          <>
            <button
              type="button"
              className="btn btn-sm btn-outline-secondary"
              onClick={() => submitAlter(true)}
              disabled={!canSubmit}
              title="Показать ALTER-операторы без выполнения"
            >
              Предпросмотр операторов
            </button>
            <button
              type="button"
              className="btn btn-sm btn-primary ms-auto"
              onClick={() => submitAlter(false)}
              disabled={!canSubmit}
              title="Сравнить структуру с текущей и применить только нужные ALTER-операторы"
            >
              {altering ? 'Применение...' : 'Применить изменения'}
            </button>
          </>
        )}
      </div>

      {mode === 'edit' && editingTable !== '' && (
        <div className="border rounded p-2 mb-3">
          <div className="d-flex flex-wrap align-items-center gap-2">
            <span className="fw-semibold">Обслуживание таблицы:</span>
            <button
              type="button"
              className="btn btn-sm btn-outline-warning"
              onClick={() => openMaintenance('truncate')}
              title="Удалить все строки таблицы (структура сохранится)"
            >
              Очистить таблицу (TRUNCATE)
            </button>
            <button
              type="button"
              className="btn btn-sm btn-outline-danger"
              onClick={() => openMaintenance('drop')}
              disabled={!dropSupported}
              title={
                dropSupported
                  ? 'Удалить таблицу целиком (структура и данные)'
                  : 'Удаление таблиц в DBF-зеркале не поддерживается'
              }
            >
              Удалить таблицу (DROP)
            </button>
            <span className="text-muted small ms-auto">
              Очистка удаляет все строки, структура сохраняется; удаление убирает
              таблицу целиком, операция необратима.
            </span>
          </div>
        </div>
      )}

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

      {alterResult && (
        <div className="alert alert-success py-2 mb-3">
          <div>
            {alterResult.dry_run
              ? 'Предпросмотр операторов (ничего не выполнено).'
              : 'Изменения применены (' + alterResult.duration_ms + ' мс)' +
                (alterResult.new_table ? ', таблица переименована в «' + alterResult.new_table + '»' : '') +
                '.'}
            {alterResult.statements.length === 0 && ' Структура не отличается от текущей.'}
          </div>
          {alterResult.statements.length > 0 && (
            <pre className="mb-0 mt-2 border rounded p-2 bg-body-tertiary" style={{ whiteSpace: 'pre-wrap' }}>
              {alterResult.statements.join('\n')}
            </pre>
          )}
        </div>
      )}

      {maintenanceResult && maintenanceResult.kind === 'truncate' && (
        <div className="alert alert-success py-2 mb-3">
          <div>
            {maintenanceResult.dry_run
              ? 'Предпросмотр очистки (ничего не выполнено). '
              : 'Таблица «' + maintenanceResult.table + '» очищена (' + maintenanceResult.duration_ms + ' мс). '}
            Удалено строк: {maintenanceResult.deleted_rows}. Структура таблицы сохранена.
          </div>
          {maintenanceResult.statements.length > 0 && (
            <pre className="mb-0 mt-2 border rounded p-2 bg-body-tertiary" style={{ whiteSpace: 'pre-wrap' }}>
              {maintenanceResult.statements.join('\n')}
            </pre>
          )}
        </div>
      )}

      {maintenanceResult && maintenanceResult.kind === 'drop' && (
        <div className="alert alert-success py-2 mb-3">
          <div>
            {maintenanceResult.dry_run
              ? 'Предпросмотр удаления (ничего не выполнено).'
              : 'Таблица «' + maintenanceResult.table + '» удалена (' + maintenanceResult.duration_ms + ' мс).'}
          </div>
          {maintenanceResult.statements.length > 0 && (
            <pre className="mb-0 mt-2 border rounded p-2 bg-body-tertiary" style={{ whiteSpace: 'pre-wrap' }}>
              {maintenanceResult.statements.join('\n')}
            </pre>
          )}
        </div>
      )}

      {mode === 'edit' && structureDdl && (
        <DdlBlock
          title="SQL-скрипт таблицы (CREATE TABLE):"
          ddl={structureDdl}
          fileName={currentDdlFile}
        />
      )}

      {mode === 'create' && previewDdl && (
        <DdlBlock
          title="Предпросмотр CREATE TABLE (диалект выбранной СУБД):"
          ddl={previewDdl}
          fileName={currentDdlFile}
        />
      )}

      {created && (
        <div className="mb-3">
          <div className="fw-semibold mb-1">Выполненный DDL:</div>
          <pre className="border rounded p-2 mb-0 bg-body-tertiary" style={{ whiteSpace: 'pre-wrap' }}>
            {created.ddl}
          </pre>
        </div>
      )}

      {maintenanceAction === 'truncate' && (
        <div
          className="modal d-block"
          tabIndex={-1}
          role="dialog"
          aria-modal="true"
          style={{ backgroundColor: 'rgba(0,0,0,0.5)' }}
        >
          <div className="modal-dialog">
            <div className="modal-content">
              <div className="modal-header py-2">
                <h5 className="modal-title h6">Очистить таблицу «{editingTable}»?</h5>
                <button
                  type="button"
                  className="btn-close"
                  onClick={closeMaintenance}
                  aria-label="Закрыть"
                />
              </div>
              <div className="modal-body">
                <p className="mb-2">
                  Все строки таблицы будут удалены безвозвратно. Структура таблицы,
                  первичный ключ и индексы сохранятся.
                </p>
                <pre
                  className="border rounded p-2 bg-body-tertiary mb-2"
                  style={{ whiteSpace: 'pre-wrap' }}
                >
                  {maintenanceStatement}
                </pre>
                {selectedConnection && ['mysql', 'mssql'].includes(selectedConnection.kind) && (
                  <>
                    <div className="form-check">
                      <input
                        className="form-check-input"
                        type="checkbox"
                        id="td-truncate-use-delete"
                        checked={truncateUseDelete}
                        onChange={(e) => setTruncateUseDelete(e.target.checked)}
                      />
                      <label className="form-check-label" htmlFor="td-truncate-use-delete">
                        Использовать DELETE FROM вместо TRUNCATE
                      </label>
                    </div>
                    <div className="text-muted small">
                      TRUNCATE быстрее и сбрасывает счетчик автоинкремента, но запрещен
                      для таблиц, на которые ссылаются внешние ключи (MSSQL). DELETE
                      работает всегда и возвращает число удаленных строк.
                    </div>
                  </>
                )}
              </div>
              <div className="modal-footer py-2">
                <button
                  type="button"
                  className="btn btn-sm btn-outline-secondary"
                  onClick={closeMaintenance}
                  disabled={maintenanceBusy}
                >
                  Отмена
                </button>
                <button
                  type="button"
                  className="btn btn-sm btn-danger"
                  onClick={submitTruncate}
                  disabled={maintenanceBusy}
                >
                  {maintenanceBusy ? 'Очистка...' : 'Очистить таблицу'}
                </button>
              </div>
            </div>
          </div>
        </div>
      )}

      {maintenanceAction === 'drop' && (
        <div
          className="modal d-block"
          tabIndex={-1}
          role="dialog"
          aria-modal="true"
          style={{ backgroundColor: 'rgba(0,0,0,0.5)' }}
        >
          <div className="modal-dialog">
            <div className="modal-content">
              <div className="modal-header py-2">
                <h5 className="modal-title h6">Удалить таблицу «{editingTable}»?</h5>
                <button
                  type="button"
                  className="btn-close"
                  onClick={closeMaintenance}
                  aria-label="Закрыть"
                />
              </div>
              <div className="modal-body">
                <p className="mb-2">
                  Таблица будет удалена целиком: структура, данные, первичный ключ и
                  индексы. Операция необратима.
                </p>
                <pre
                  className="border rounded p-2 bg-body-tertiary mb-2"
                  style={{ whiteSpace: 'pre-wrap' }}
                >
                  {maintenanceStatement}
                </pre>
                <label className="form-label" htmlFor="td-drop-confirm">
                  Введите имя таблицы «{editingTable}» для подтверждения
                </label>
                <input
                  id="td-drop-confirm"
                  className="form-control"
                  value={dropConfirmName}
                  onChange={(e) => setDropConfirmName(e.target.value)}
                  placeholder={editingTable}
                  autoComplete="off"
                  maxLength={128}
                />
              </div>
              <div className="modal-footer py-2">
                <button
                  type="button"
                  className="btn btn-sm btn-outline-secondary"
                  onClick={closeMaintenance}
                  disabled={maintenanceBusy}
                >
                  Отмена
                </button>
                <button
                  type="button"
                  className="btn btn-sm btn-danger"
                  onClick={submitDrop}
                  disabled={maintenanceBusy || dropConfirmName.trim() !== editingTable}
                  title={
                    dropConfirmName.trim() === editingTable
                      ? 'Удалить таблицу целиком'
                      : 'Введите имя таблицы, чтобы активировать кнопку'
                  }
                >
                  {maintenanceBusy ? 'Удаление...' : 'Удалить таблицу'}
                </button>
              </div>
            </div>
          </div>
        </div>
      )}
    </div>
  );
}
