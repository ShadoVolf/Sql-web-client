import { useCallback, useEffect, useMemo, useRef, useState } from 'react';
import { useNavigate } from 'react-router-dom';

import { createJob, fetchJobs } from '../api/jobs.js';
import { fetchConnections, fetchConnectionTree } from '../api/queries.js';
import {
  compareStructures,
  clearSyncRuns,
  createSyncTask,
  createSyncTasksBatch,
  deleteSyncRun,
  deleteSyncTask,
  dryRunSyncTask,
  fetchRunningSyncRuns,
  fetchSyncRun,
  fetchSyncRunDetails,
  fetchSyncRuns,
  fetchSyncTasks,
  runSyncTask,
  setSyncTaskEnabled,
  stopSyncRun,
  updateSyncTask,
} from '../api/sync.js';
import { connection as wsConnection } from '../api/ws.js';
import { DatabaseSyncPanel } from '../components/DatabaseSyncPanel.jsx';

const MODE_LABELS = {
  replace: 'Полная замена',
  upsert: 'Дополнение по индексу (upsert)',
  insert_missing: 'Добавление недостающих',
  track_changes: 'Отслеживание изменений',
};

const MODE_HINTS = {
  replace: 'Все данные приемника заменяются данными источника в одной транзакции.',
  upsert: 'Существующие строки обновляются по ключу, отсутствующие вставляются.',
  insert_missing: 'Вставляются только строки, которых нет в приемнике по ключу.',
  track_changes:
    'Обновляются только измененные строки: контрольная сумма или колонка модификации; ' +
    'каждое изменение пишется в журнал по строкам.',
};

const RUN_STATUS_BADGES = {
  ok: 'success',
  error: 'danger',
  running: 'primary',
  dry_run: 'info',
  stopped: 'warning',
};

const RUN_STATUS_LABELS = {
  ok: 'успех',
  error: 'ошибка',
  running: 'выполняется',
  dry_run: 'пробный',
  stopped: 'остановлен',
};

const DETAIL_ACTION_LABELS = {
  insert: 'вставка',
  update: 'обновление',
  skip: 'пропуск',
  convert: 'преобразование',
  dry_run: 'сводка',
  add_columns: 'создание колонок',
  would_add_columns: 'создание колонок',
  would_insert: 'вставка (план)',
  would_update: 'обновление (план)',
  target_only: 'нет в источнике',
};

const LEVEL_BADGES = { info: 'secondary', warning: 'warning', error: 'danger' };

const EMPTY_WIZARD = {
  id: null,
  name: '',
  source: { connectionId: '', database: '', tables: [] },
  target: { connectionId: '', database: '', table: '' },
  // Мультирежим (несколько таблиц): ручной выбор таблиц приемника,
  // перекрывающий автовыбор по совпадению имени базы и таблицы.
  overrides: {},
  mode: 'upsert',
  keyColumns: [],
  autoMap: true,
  columnMap: {},
  autoAddColumns: true,
  batchSize: 500,
  changeDetection: 'checksum',
  modColumn: '',
  // Остановка при ошибке (Этап 12): первая ошибка строки прерывает прогон
  stopOnError: false,
  // Этап 26: автокоррекция типов колонок приемника (бинарные источники ->
  // VARBINARY) при первичной проверке колонок до переноса данных
  autoFixTypes: true,
  // Этап 24: создавать отсутствующие таблицы приемника по структуре источника
  createTargetTable: false,
  // Этап 24: имя новой таблицы приемника в одиночном режиме (пусто - как у источника)
  newTargetName: '',
  scheduleType: 'none',
  onceValue: '',
  cronValue: '0 3 * * *',
  intervalSeconds: 3600,
  enabled: true,
  // Мультирежим: сразу запустить созданные задачи после сохранения.
  runAfter: false,
};

function formatDateTime(iso) {
  if (!iso) return '—';
  const d = new Date(iso);
  return Number.isNaN(d.getTime()) ? String(iso) : d.toLocaleString();
}

function formatDuration(ms) {
  if (ms == null) return '—';
  if (ms < 1000) return ms + ' мс';
  return (ms / 1000).toFixed(2) + ' с';
}

function endpointText(task, side) {
  const endpoint = task[side] || {};
  const name = side === 'source' ? task.source_name : task.target_name;
  const database = endpoint.database ? endpoint.database + '.' : '';
  return `${name || 'подключение #' + (endpoint.connection_id || '?')} : ${database}${endpoint.table || '?'}`;
}

// Значение таблицы для API синхронизации. Префикс схемы нужен только когда
// схема - не имя базы (как dbo.users в MSSQL); для папок SQLite имя базы
// ("main.db.users") префиксом быть не должно - API такое имя не находит.
function tableValue(node, database) {
  if (!node) return '';
  if (node.schema && node.schema !== node.name && node.schema !== database) {
    return node.schema + '.' + node.name;
  }
  return node.name;
}

// Имя таблицы без схемы: "dbo.users" -> "users" (для автовыбора приемника).
function plainTableName(name) {
  return String(name || '').split('.').pop();
}

// Быстрый фильтр списка таблиц мастера по части имени (без учета регистра).
function valueMatchesFilter(value, needle) {
  if (!needle) return true;
  return value.toLowerCase().includes(needle.toLowerCase());
}

// Шаг мастера: выбор подключения, базы и нескольких таблиц источника.
// Таблицы отмечаются чекбоксами сразу несколько; список можно быстро
// фильтровать по части имени (например, "log" покажет request_logs).
function SourcePicker({
  label,
  value,
  onChange,
  onConnectionChange,
  connections,
  tree,
  treeLoading,
  treeError,
  locked,
}) {
  const [filter, setFilter] = useState('');
  const databases = tree.databases || [];
  const selectedDb = databases.find((db) => db.database === value.database);
  const tables = selectedDb ? selectedDb.tables : [];
  const selected = value.tables || [];
  const needle = filter.trim();
  // Значение каждой таблицы: без префикса имени базы (см. tableValue)
  const valueOf = (table) => tableValue(table, value.database);
  const visibleTables = needle
    ? tables.filter((table) => valueMatchesFilter(valueOf(table), needle))
    : tables;

  // После загрузки дерева автоматически выбирается первая база подключения.
  useEffect(() => {
    if (!value.connectionId || treeLoading) return;
    if (databases.length > 0 && !databases.some((db) => db.database === value.database)) {
      onChange({ ...value, database: databases[0].database, tables: [] });
    }
    if (databases.length === 0 && value.database) {
      onChange({ ...value, database: '', tables: [] });
    }
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [databases, value.connectionId, treeLoading]);

  function toggleTable(name) {
    onChange({
      ...value,
      tables: selected.includes(name)
        ? selected.filter((item) => item !== name)
        : [...selected, name],
    });
  }

  function selectAllVisible() {
    onChange({ ...value, tables: visibleTables.map((table) => valueOf(table)) });
  }

  function clearSelection() {
    onChange({ ...value, tables: [] });
  }

  return (
    <div className="vstack gap-2">
      <div className="fw-semibold">{label}</div>
      <select
        className="form-select form-select-sm"
        value={value.connectionId}
        onChange={(e) => onConnectionChange(e.target.value)}
      >
        <option value="">-- выберите подключение --</option>
        {connections.map((conn) => (
          <option key={conn.id} value={conn.id}>
            {conn.name} ({conn.kind})
          </option>
        ))}
      </select>
      {treeLoading && <div className="form-text">Загрузка таблиц...</div>}
      {treeError && <div className="text-danger small">{treeError}</div>}
      {value.connectionId && !treeLoading && !treeError && (
        <div className="vstack gap-2">
          <div className="row g-2">
            <div className="col-md-5">
              <label className="form-label small mb-0">База / схема</label>
              <select
                className="form-select form-select-sm"
                value={value.database}
                onChange={(e) => onChange({ ...value, database: e.target.value, tables: [] })}
              >
                {databases.map((db) => (
                  <option key={db.database} value={db.database}>
                    {db.database}
                  </option>
                ))}
              </select>
            </div>
            <div className="col-md-7">
              <label className="form-label small mb-0">
                Фильтр таблиц{' '}
                <span className="text-muted">
                  (выбрано: {selected.length} из {tables.length})
                </span>
              </label>
              <input
                className="form-control form-control-sm"
                value={filter}
                onChange={(e) => setFilter(e.target.value)}
                placeholder="Часть имени таблицы"
              />
            </div>
          </div>
          <div className="d-flex gap-2">
            <button
              type="button"
              className="btn btn-sm btn-outline-secondary py-0"
              onClick={selectAllVisible}
              disabled={locked || visibleTables.length === 0}
            >
              Выбрать все
            </button>
            <button
              type="button"
              className="btn btn-sm btn-outline-secondary py-0"
              onClick={clearSelection}
              disabled={selected.length === 0}
            >
              Снять выбор
            </button>
          </div>
          <div className="border rounded p-2" style={{ maxHeight: 230, overflowY: 'auto' }}>
            {visibleTables.map((table) => {
              const name = valueOf(table);
              const checked = selected.includes(name);
              return (
                <div key={name} className="form-check">
                  <input
                    className="form-check-input"
                    type="checkbox"
                    id={'src-' + name}
                    checked={checked}
                    disabled={locked}
                    onChange={() => toggleTable(name)}
                  />
                  <label className="form-check-label small" htmlFor={'src-' + name}>
                    <span className="font-monospace">{name}</span>
                    {table.table_type === 'view' ? (
                      <span className="text-muted"> (представление)</span>
                    ) : null}
                  </label>
                </div>
              );
            })}
            {visibleTables.length === 0 && (
              <div className="text-muted small">
                {tables.length === 0 ? 'В базе нет таблиц.' : 'По фильтру ничего не найдено.'}
              </div>
            )}
          </div>
          {locked && (
            <div className="form-text">
              Изменение существующей задачи работает с одной таблицей. Нужно синхронизировать
              несколько таблиц - создайте новую синхронизацию.
            </div>
          )}
        </div>
      )}
    </div>
  );
}

// Шаг мастера: выбор подключения, базы и таблицы (источник или приемник).
// allowCreate (Этап 24): приемнику разрешено оставить таблицу пустой -
// «-- создать новую таблицу --» (будет создана по структуре источника).
function EndpointPicker({
  label,
  value,
  onChange,
  connections,
  tree,
  treeLoading,
  treeError,
  onConnectionChange,
  allowCreate = false,
}) {
  const databases = tree.databases || [];
  const selectedDb = databases.find((db) => db.database === value.database);
  const tables = selectedDb ? selectedDb.tables : [];
  // Значение таблицы: без префикса имени базы (см. tableValue)
  const valueOf = (table) => tableValue(table, value.database);

  // После загрузки дерева автоматически выбирается первая база подключения.
  useEffect(() => {
    if (!value.connectionId || treeLoading) return;
    if (databases.length > 0 && !databases.some((db) => db.database === value.database)) {
      onChange({ ...value, database: databases[0].database, table: '' });
    }
    if (databases.length === 0 && value.database) {
      onChange({ ...value, database: '', table: '' });
    }
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [databases, value.connectionId, treeLoading]);

  return (
    <div className="vstack gap-2">
      <div className="fw-semibold">{label}</div>
      <select
        className="form-select form-select-sm"
        value={value.connectionId}
        onChange={(e) => onConnectionChange(e.target.value)}
      >
        <option value="">-- выберите подключение --</option>
        {connections.map((conn) => (
          <option key={conn.id} value={conn.id}>
            {conn.name} ({conn.kind})
          </option>
        ))}
      </select>
      {treeLoading && <div className="form-text">Загрузка таблиц...</div>}
      {treeError && <div className="text-danger small">{treeError}</div>}
      {value.connectionId && !treeLoading && !treeError && (
        <div className="row g-2">
          <div className="col-md-5">
            <label className="form-label small mb-0">База / схема</label>
            <select
              className="form-select form-select-sm"
              value={value.database}
              onChange={(e) => onChange({ ...value, database: e.target.value, table: '' })}
            >
              {databases.map((db) => (
                <option key={db.database} value={db.database}>
                  {db.database}
                </option>
              ))}
            </select>
          </div>
          <div className="col-md-7">
            <label className="form-label small mb-0">Таблица</label>
            <select
              className="form-select form-select-sm"
              value={value.table}
              onChange={(e) => onChange({ ...value, table: e.target.value })}
            >
              <option value="">
                {allowCreate ? '-- создать новую таблицу --' : '-- выберите таблицу --'}
              </option>
              {tables.map((table) => (
                <option key={valueOf(table)} value={valueOf(table)}>
                  {valueOf(table)}
                  {table.table_type === 'view' ? ' (представление)' : ''}
                </option>
              ))}
            </select>
          </div>
        </div>
      )}
    </div>
  );
}

// Отчет о сравнении структур источник -> приемник (P6.2).
function CompareReport({ report }) {
  if (!report) return null;
  const missing = report.missing_in_target || [];
  const mismatches = report.type_mismatches || [];
  const missingInSource = report.missing_in_source || [];
  const wouldFix = report.would_fix_columns || [];
  return (
    <div className="vstack gap-2">
      {report.key_issues.length > 0 && (
        <div className="alert alert-warning py-2 mb-0 small">
          {report.key_issues.map((issue) => (
            <div key={issue}>{issue}</div>
          ))}
        </div>
      )}
      <div className="d-flex gap-2 flex-wrap small">
        <span className={'badge ' + (report.can_sync ? 'text-bg-success' : 'text-bg-secondary')}>
          {report.can_sync ? 'синхронизация возможна' : 'синхронизация невозможна'}
        </span>
        <span className="text-muted">
          колонок в карте: {Object.keys(report.mapping || {}).length}
        </span>
      </div>
      {missing.length > 0 && (
        <div className="small">
          <div className="fw-semibold">
            Нет в приемнике ({missing.length})
            {report.auto_add_columns ? ' - будут созданы автоматически' : ''}
            :
          </div>
          <ul className="mb-0 ps-3">
            {missing.map((item) => (
              <li key={item.target_column}>
                {item.source_column} ({item.source_type}) -&gt; {item.target_column}
                {report.auto_add_columns ? ` как ${item.suggested_type}` : ''}
              </li>
            ))}
          </ul>
        </div>
      )}
      {mismatches.length > 0 && (
        <div className="small">
          <div className="fw-semibold">Различия типов ({mismatches.length}):</div>
          <ul className="mb-0 ps-3">
            {mismatches.map((item) => (
              <li key={item.target_column}>
                {item.source_column}: {item.source_type} -&gt; {item.target_type}
              </li>
            ))}
          </ul>
        </div>
      )}
      {wouldFix.length > 0 && (
        <div className="alert alert-light border py-2 mb-0 small">
          <div className="fw-semibold">
            Несовместимые типы будут исправлены автоматически (
            {wouldFix.length})
            {report.auto_fix_types === false ? ' - сейчас выключено' : ''}:
          </div>
          <ul className="mb-0 ps-3">
            {wouldFix.map((item) => (
              <li key={item.column}>
                {item.column}: {item.target_type} -&gt; {item.new_type} (источник{' '}
                {item.source_type}: двоичные данные)
              </li>
            ))}
          </ul>
        </div>
      )}
      {report.target && report.target.would_create && (
        <div className="alert alert-info py-2 mb-0 small">
          Таблицы «{report.target.table}» еще нет в приемнике - она будет создана при
          синхронизации по структуре источника
          {Array.isArray(report.target.columns) && report.target.columns.length
            ? ` (${report.target.columns.length} колонок)`
            : ''}
          .
        </div>
      )}
      {missingInSource.length > 0 && (
        <div className="small text-muted">
          Колонки приемника вне карты ({missingInSource.length}):{' '}
          {missingInSource.map((item) => item.target_column).join(', ')}
        </div>
      )}
    </div>
  );
}

// Мастер синхронизации: источник -> приемник -> режим -> ключи -> колонки -> расписание (P6.11).
// Поддержан мультивыбор таблиц источника: для каждой выбранной таблицы создается
// отдельная задача (шаги ключей и колонок пропускаются - ключи берутся из
// первичного ключа источника, карта колонок строится автоматически).
function SyncWizard({ initial, connections, onClose, onSaved }) {
  const [step, setStep] = useState(initial.id ? 4 : 0);
  const [form, setForm] = useState(initial);
  const [srcTree, setSrcTree] = useState({ databases: [] });
  const [dstTree, setDstTree] = useState({ databases: [] });
  const [treeLoading, setTreeLoading] = useState(false);
  const [treeError, setTreeError] = useState(null);
  const [report, setReport] = useState(null);
  const [comparing, setComparing] = useState(false);
  const [error, setError] = useState(null);
  const [busy, setBusy] = useState(false);

  const sourceTables = form.source.tables || [];
  // Несколько таблиц источника -> пакетное создание задач для каждой.
  const multi = sourceTables.length > 1;
  // Единственная таблица источника (обычный режим мастера).
  const singleTable = sourceTables.length === 1 ? sourceTables[0] : '';

  // Этап 24: создание отсутствующей таблицы приемника. В одиночном режиме
  // признак - выбрана опция «создать новую таблицу» (table === ''); в
  // мультирежиме - общий флажок createTargetTable для строк без совпадения.
  const createTarget = multi ? Boolean(form.createTargetTable) : !form.target.table;

  // Итоговое имя таблицы приемника в одиночном режиме: выбранная таблица,
  // ручное имя новой таблицы или имя таблицы источника (как fallback).
  function effectiveTargetTable() {
    if (form.target.table) return form.target.table;
    return form.newTargetName.trim() || plainTableName(singleTable || '');
  }

  // Таблица приемника для таблицы источника в мультирежиме: ручной выбор,
  // автовыбор или (при включенном создании) имя таблицы источника.
  function dstFor(src) {
    const resolved = resolvedTarget(src);
    if (resolved) return resolved;
    return form.createTargetTable ? plainTableName(src) : '';
  }

  const patch = (changes) => setForm((prev) => ({ ...prev, ...changes }));
  const patchEndpoint = (side, changes) =>
    setForm((prev) => ({ ...prev, [side]: { ...prev[side], ...changes } }));

  const loadTree = useCallback(async (side, connectionId) => {
    setTreeLoading(true);
    setTreeError(null);
    try {
      // Мастеру нужны только базы и таблицы (имя/схема/тип) - колонки
      // приходят из «Сравнить структуры». Полное дерево с колонками на
      // MSSQL грузится дольше таймаута axios, и список таблиц не
      // появлялся вовсе (задача 6.2); легкое дерево без колонок
      // умещается в увеличенный таймаут даже на больших серверах.
      const tree = await fetchConnectionTree(connectionId, {
        includeColumns: false,
        timeout: 120000,
      });
      if (side === 'source') setSrcTree(tree);
      else setDstTree(tree);
    } catch (err) {
      setTreeError(err.message || 'Не удалось загрузить таблицы подключения');
    } finally {
      setTreeLoading(false);
    }
  }, []);

  useEffect(() => {
    if (form.source.connectionId) loadTree('source', form.source.connectionId);
    else setSrcTree({ databases: [] });
  }, [form.source.connectionId, loadTree]);

  useEffect(() => {
    if (form.target.connectionId) loadTree('target', form.target.connectionId);
    else setDstTree({ databases: [] });
  }, [form.target.connectionId, loadTree]);

  // Автовыбор приемника (P6.16): если в подключении приемника есть база с тем
  // же именем, что и база источника, она выбирается автоматически.
  useEffect(() => {
    if (!form.target.connectionId || treeLoading) return;
    if (form.target.database) return;
    const databases = dstTree.databases || [];
    if (!databases.length) return;
    const wanted = String(form.source.database || '').trim().toLowerCase();
    if (!wanted) return;
    const same = databases.find((db) => String(db.database || '').toLowerCase() === wanted);
    if (same) patchEndpoint('target', { database: same.database, table: '' });
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [dstTree, form.target.connectionId, treeLoading]);

  // Автовыбор таблицы приемника: совпадает с именем таблицы источника
  // (без учета регистра). Пользовательский выбор не перетирается.
  useEffect(() => {
    if (multi || !form.target.connectionId || !singleTable || treeLoading) return;
    if (form.target.table) return;
    const databases = dstTree.databases || [];
    const db = databases.find((item) => item.database === form.target.database);
    if (!db) return;
    const wanted = plainTableName(singleTable).toLowerCase();
    const found = (db.tables || []).find(
      (item) =>
        (item.table_type || 'table') === 'table' &&
        String(item.name || '').toLowerCase() === wanted
    );
    if (found) patchEndpoint('target', { table: tableValue(found, form.target.database) });
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [dstTree, form.target.connectionId, form.target.database, singleTable, treeLoading]);

  // Автосоответствие таблиц приемника в мультирежиме: имя базы уже выбрано,
  // таблицы подбираются по совпадению имени (без учета регистра).
  const targetMatches = useMemo(() => {
    const result = {};
    if (!multi) return result;
    const databases = dstTree.databases || [];
    const db = databases.find((item) => item.database === form.target.database);
    const byFold = new Map();
    for (const item of (db ? db.tables : []) || []) {
      if ((item.table_type || 'table') === 'table') {
        byFold.set(String(item.name || '').toLowerCase(), tableValue(item, form.target.database));
      }
    }
    for (const src of sourceTables) {
      const hit = byFold.get(plainTableName(src).toLowerCase());
      if (hit) result[src] = hit;
    }
    return result;
  }, [multi, dstTree, form.target.database, sourceTables]);

  // Итоговая таблица приемника для таблицы источника: ручной выбор важнее авто.
  function resolvedTarget(src) {
    if (Object.prototype.hasOwnProperty.call(form.overrides, src)) {
      return form.overrides[src];
    }
    return targetMatches[src] || '';
  }

  const dstDatabaseNode = useMemo(
    () =>
      (dstTree.databases || []).find((item) => item.database === form.target.database) || null,
    [dstTree, form.target.database]
  );

  // Сравнение структур при входе в шаг ключей и колонок (P6.2).
  useEffect(() => {
    if (step !== 3 && step !== 4) return;
    if (multi || !singleTable) return;
    let cancelled = false;
    const source = {
      connection_id: Number(form.source.connectionId),
      database: form.source.database || null,
      table: singleTable,
    };
    const target = {
      connection_id: Number(form.target.connectionId),
      database: form.target.database || null,
      table: effectiveTargetTable(),
    };
    setComparing(true);
    compareStructures({
      source,
      target,
      mode: form.mode,
      key_columns: form.keyColumns,
      column_map: form.autoMap ? {} : form.columnMap,
      auto_add_columns: form.autoAddColumns,
      create_target_table: createTarget,
    })
      .then((data) => {
        if (!cancelled) {
          setReport(data);
          setError(null);
        }
      })
      .catch((err) => {
        if (!cancelled) {
          setReport(null);
          setError(err.message || 'Не удалось сравнить структуры таблиц');
        }
      })
      .finally(() => {
        if (!cancelled) setComparing(false);
      });
    return () => {
      cancelled = true;
    };
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [step]);

  const sourceColumns = report ? report.source.columns : [];
  const targetColumns = report ? report.target.columns : [];

  function validateStep(current) {
    if (current === 0) {
      if (!form.name.trim()) return 'Укажите название задачи';
      if (!form.source.connectionId) return 'Выберите подключение источника';
      if (sourceTables.length === 0) return 'Выберите хотя бы одну таблицу источника';
    }
    if (current === 1) {
      if (!form.target.connectionId) return 'Выберите подключение приемника';
      if (multi) {
        const mapped = sourceTables.filter((src) => dstFor(src));
        if (mapped.length === 0) {
          return (
            'Ни у одной выбранной таблицы нет совпадения в приемнике: выберите ' +
            'таблицы приемника вручную, включите создание отсутствующих таблиц ' +
            'или уберите лишние таблицы источника'
          );
        }
      } else {
        // Пустая таблица приемника допустима: будет создана по структуре
        // источника (Этап 24); имя берем из поля «новая таблица» или источника
        if (!form.target.table && !effectiveTargetTable()) {
          return 'Выберите таблицу приемника или имя новой таблицы';
        }
        if (
          form.source.connectionId === form.target.connectionId &&
          singleTable === effectiveTargetTable() &&
          form.source.database === form.target.database
        ) {
          return 'Источник и приемник совпадают';
        }
      }
    }
    if (current === 3 && !multi && form.mode !== 'replace' && form.keyColumns.length === 0) {
      return 'Выберите хотя бы одну ключевую колонку';
    }
    if (current === 4 && !multi && !form.autoMap && Object.keys(form.columnMap).length === 0) {
      return 'Карта колонок пуста: включите автоматическую карту или задайте колонки вручную';
    }
    if (current === 5) {
      if (form.scheduleType === 'once') {
        if (!form.onceValue) return 'Укажите дату и время запуска';
        if (Number.isNaN(new Date(form.onceValue).getTime())) return 'Некорректная дата запуска';
      }
      if (form.scheduleType === 'cron' && !form.cronValue.trim()) return 'Введите cron-выражение';
      if (form.scheduleType === 'interval' && !(Number(form.intervalSeconds) >= 1)) {
        return 'Интервал должен быть не меньше 1 секунды';
      }
    }
    return null;
  }

  function goNext() {
    const problem = validateStep(step);
    if (problem) {
      setError(problem);
      return;
    }
    setError(null);
    setStep((prev) => {
      let next = prev + 1;
      if (multi) {
        while (next === 3 || next === 4) next += 1;
      }
      return Math.min(next, 5);
    });
  }

  function goBack() {
    setError(null);
    setStep((prev) => {
      let prevStep = prev - 1;
      if (multi) {
        while (prevStep === 3 || prevStep === 4) prevStep -= 1;
      }
      return Math.max(prevStep, 0);
    });
  }

  function toggleKey(columnName) {
    setForm((prev) => ({
      ...prev,
      keyColumns: prev.keyColumns.includes(columnName)
        ? prev.keyColumns.filter((item) => item !== columnName)
        : [...prev.keyColumns, columnName],
    }));
  }

  function setMapping(sourceColumn, targetColumn) {
    setForm((prev) => {
      const map = { ...prev.columnMap };
      if (targetColumn) map[sourceColumn] = targetColumn;
      else delete map[sourceColumn];
      return { ...prev, columnMap: map };
    });
  }

  async function handleSubmit() {
    const stepsToCheck = [0, 1, 2, ...(multi ? [] : [3, 4])];
    for (const index of stepsToCheck) {
      const problem = validateStep(index);
      if (problem) {
        setError(problem);
        setStep(index);
        return;
      }
    }
    const scheduleProblem = validateStep(5);
    if (scheduleProblem) {
      setError(scheduleProblem);
      return;
    }
    setBusy(true);
    setError(null);
    const options = {
      batch_size: Number(form.batchSize) || 500,
      change_detection: form.changeDetection,
      mod_column: form.changeDetection === 'mod_column' ? form.modColumn.trim() : null,
      stop_on_error: Boolean(form.stopOnError),
      // Этап 24: создавать отсутствующую таблицу приемника
      create_target_table: createTarget,
      // Этап 26: автокоррекция несовместимых типов колонок приемника
      auto_fix_types: form.autoFixTypes !== false,
    };
    try {
      if (multi) {
        // Пакетное создание: для каждой выбранной таблицы - отдельная задача.
        // Пустой приемник при включенном создании означает «как у источника».
        const pairs = sourceTables
          .map((src) => ({
            src,
            dst: dstFor(src),
          }))
          .filter(({ dst }) => Boolean(dst))
          .map(({ src, dst }) => ({
            source: {
              connection_id: Number(form.source.connectionId),
              database: form.source.database || null,
              table: src,
            },
            target: {
              connection_id: Number(form.target.connectionId),
              database: form.target.database || null,
              table: dst,
            },
          }));
        const result = await createSyncTasksBatch({
          name_prefix: form.name.trim(),
          pairs,
          mode: form.mode,
          auto_add_columns: form.autoAddColumns,
          options,
          enabled: form.enabled,
          run: form.runAfter,
        });
        // Расписание (если задано) создается для каждой задачи пакета.
        if (form.scheduleType !== 'none') {
          const scheduleValue =
            form.scheduleType === 'once'
              ? new Date(form.onceValue).toISOString()
              : form.scheduleType === 'cron'
                ? form.cronValue.trim()
                : String(Math.max(1, Math.floor(Number(form.intervalSeconds) || 0)));
          for (const item of result.created) {
            await createJob({
              name: 'Синхронизация: ' + item.task_name,
              type: 'sync',
              connection_id: null,
              payload: { sync_task_id: item.task_id },
              schedule_type: form.scheduleType,
              schedule_value: scheduleValue,
            });
          }
        }
        const createdCount = result.created.length;
        const skippedCount = result.skipped.length;
        const parts = [
          `Создано задач: ${createdCount}`,
          skippedCount ? `пропущено таблиц: ${skippedCount}` : null,
          form.runAfter ? `запущено прогонов: ${result.runs.length}` : null,
        ].filter(Boolean);
        const failedRuns = (result.runs || []).filter((run) => run.status !== 'ok');
        if (failedRuns.length > 0) {
          parts.push(`ошибок прогонов: ${failedRuns.length}`);
        }
        const skippedNote = skippedCount
          ? ' Пропущенные: ' +
            result.skipped.map((item) => `${item.table} (${item.reason})`).join('; ')
          : '';
        onSaved(null, parts.join(', ') + '.' + skippedNote);
        return;
      }
      const body = {
        name: form.name.trim(),
        source: {
          connection_id: Number(form.source.connectionId),
          database: form.source.database || null,
          table: singleTable,
        },
        target: {
          connection_id: Number(form.target.connectionId),
          database: form.target.database || null,
          // Пустая таблица приемника превращается в имя новой таблицы
          // (из поля или от источника) - Этап 24
          table: effectiveTargetTable(),
        },
        mode: form.mode,
        key_columns: form.keyColumns,
        column_map: form.autoMap ? {} : form.columnMap,
        auto_add_columns: form.autoAddColumns,
        options,
        enabled: form.enabled,
      };
      let task;
      if (form.id) {
        task = await updateSyncTask(form.id, body);
      } else {
        task = await createSyncTask(body);
        if (form.scheduleType !== 'none') {
          const scheduleValue =
            form.scheduleType === 'once'
              ? new Date(form.onceValue).toISOString()
              : form.scheduleType === 'cron'
                ? form.cronValue.trim()
                : String(Math.max(1, Math.floor(Number(form.intervalSeconds) || 0)));
          await createJob({
            name: 'Синхронизация: ' + task.name,
            type: 'sync',
            connection_id: null,
            payload: { sync_task_id: task.id },
            schedule_type: form.scheduleType,
            schedule_value: scheduleValue,
          });
        }
      }
      onSaved(task, form.id ? 'Задача обновлена' : 'Задача создана');
    } catch (err) {
      setError(err.message || 'Не удалось сохранить задачу');
    } finally {
      setBusy(false);
    }
  }

  const steps = ['Источник', 'Приемник', 'Режим', 'Ключи', 'Колонки', 'Расписание'];
  // В мультирежиме шаги ключей и колонок пропускаются: ключи и карта
  // определяются автоматически для каждой таблицы.
  const visibleSteps = multi ? [0, 1, 2, 5] : [0, 1, 2, 3, 4, 5];

  return (
    <div className="modal d-block" style={{ backgroundColor: 'rgba(0,0,0,0.5)' }} tabIndex={-1}>
      <div className="modal-dialog modal-lg modal-dialog-scrollable">
        <div className="modal-content">
          <div className="modal-header">
            <h5 className="modal-title">
              {form.id ? 'Изменение задачи синхронизации' : 'Мастер синхронизации'}
            </h5>
            <button type="button" className="btn-close" onClick={onClose} />
          </div>
          <div className="modal-body d-flex flex-column gap-3">
            <ul className="nav nav-pills nav-fill small">
              {visibleSteps.map((stepIndex, position) => (
                <li key={steps[stepIndex]} className="nav-item">
                  <span
                    className={
                      'nav-link py-1' +
                      (stepIndex === step
                        ? ' active'
                        : stepIndex < step
                          ? ' text-success'
                          : ' text-muted')
                    }
                  >
                    {position + 1}. {steps[stepIndex]}
                  </span>
                </li>
              ))}
            </ul>

            {error && <div className="alert alert-danger py-2 mb-0">{error}</div>}

            {step === 0 && (
              <>
                <div>
                  <label className="form-label">
                    {multi ? 'Префикс названий задач' : 'Название задачи'}
                  </label>
                  <input
                    className="form-control form-control-sm"
                    value={form.name}
                    onChange={(e) => patch({ name: e.target.value })}
                    placeholder="Например: клики из MySQL в SQLite"
                  />
                  {multi ? (
                    <div className="form-text">
                      Для каждой выбранной таблицы создается отдельная задача:
                      {' «' + (form.name.trim() || 'префикс') + ': имя таблицы»'}.
                    </div>
                  ) : null}
                </div>
                <SourcePicker
                  label="Источник: подключение, база, таблицы"
                  value={form.source}
                  onChange={(changes) => patchEndpoint('source', changes)}
                  onConnectionChange={(connectionId) =>
                    patchEndpoint('source', { connectionId, database: '', tables: [] })
                  }
                  connections={connections}
                  tree={srcTree}
                  treeLoading={treeLoading}
                  treeError={treeError}
                  locked={Boolean(form.id)}
                />
              </>
            )}

            {step === 1 && !multi && (
              <>
                <EndpointPicker
                  label="Приемник: подключение, база, таблица"
                  value={form.target}
                  onChange={(changes) => patchEndpoint('target', changes)}
                  onConnectionChange={(connectionId) =>
                    patchEndpoint('target', { connectionId, database: '', table: '' })
                  }
                  connections={connections}
                  tree={dstTree}
                  treeLoading={treeLoading}
                  treeError={treeError}
                  allowCreate
                />
                {!form.target.table && (
                  <div className="row g-2">
                    <div className="col-md-7">
                      <label className="form-label small mb-0">Имя новой таблицы</label>
                      <input
                        type="text"
                        className="form-control form-control-sm"
                        value={form.newTargetName}
                        onChange={(e) => patch({ newTargetName: e.target.value })}
                        placeholder={
                          'пусто - как у источника: ' + (plainTableName(singleTable) || 'имя таблицы')
                        }
                      />
                      <div className="form-text">
                        Таблицы с таким именем нет в приемнике - она будет создана при
                        первом прогоне по структуре источника (колонки, типы и первичный
                        ключ переносятся автоматически).
                      </div>
                    </div>
                  </div>
                )}
                <div className="form-text">
                  Если в приемнике есть база и таблица с теми же именами, что и у источника,
                  они подставляются автоматически. Таблицы нет - оставьте
                  «создать новую таблицу», и она появится при синхронизации.
                </div>
              </>
            )}

            {step === 1 && multi && (
              <div className="vstack gap-2">
                <div className="fw-semibold">Приемник: подключение и база</div>
                <select
                  className="form-select form-select-sm"
                  value={form.target.connectionId}
                  onChange={(e) =>
                    patchEndpoint('target', {
                      connectionId: e.target.value,
                      database: '',
                      table: '',
                    })
                  }
                >
                  <option value="">-- выберите подключение --</option>
                  {connections.map((conn) => (
                    <option key={conn.id} value={conn.id}>
                      {conn.name} ({conn.kind})
                    </option>
                  ))}
                </select>
                {treeLoading && <div className="form-text">Загрузка таблиц...</div>}
                {treeError && <div className="text-danger small">{treeError}</div>}
                {form.target.connectionId && !treeLoading && !treeError && (
                  <div className="vstack gap-2">
                    <div className="row g-2">
                      <div className="col-md-6">
                        <label className="form-label small mb-0">База / схема</label>
                        <select
                          className="form-select form-select-sm"
                          value={form.target.database}
                          onChange={(e) =>
                            patchEndpoint('target', { database: e.target.value, table: '' })
                          }
                        >
                          {(dstTree.databases || []).map((db) => (
                            <option key={db.database} value={db.database}>
                              {db.database}
                            </option>
                          ))}
                        </select>
                      </div>
                    </div>
                    <div className="form-text">
                      Таблицы приемника подставляются автоматически по совпадению имени
                      (без учета регистра). При необходимости выберите другую таблицу —
                      строки «-- пропустить --» в пакет не попадут.
                    </div>
                    <div className="form-check">
                      <input
                        className="form-check-input"
                        type="checkbox"
                        id="sync-create-target-table"
                        checked={Boolean(form.createTargetTable)}
                        onChange={(e) => patch({ createTargetTable: e.target.checked })}
                      />
                      <label className="form-check-label small" htmlFor="sync-create-target-table">
                        Создавать отсутствующие таблицы приемника (по структуре источника)
                      </label>
                      <div className="form-text">
                        Таблицы без совпадения будут созданы в приемнике при первом
                        прогоне: колонки, типы и первичный ключ переносятся автоматически
                        (Этап 24).
                      </div>
                    </div>
                    <div className="table-responsive" style={{ maxHeight: 300 }}>
                      <table className="table table-sm align-middle mb-0">
                        <thead>
                          <tr>
                            <th>Таблица источника</th>
                            <th>Таблица приемника</th>
                            <th>Выбор</th>
                          </tr>
                        </thead>
                        <tbody>
                          {sourceTables.map((src) => {
                            const resolved = resolvedTarget(src);
                            const willCreate = !resolved && form.createTargetTable;
                            const manual = Object.prototype.hasOwnProperty.call(
                              form.overrides,
                              src
                            );
                            return (
                              <tr key={src}>
                                <td className="font-monospace small">{src}</td>
                                <td>
                                  <select
                                    className="form-select form-select-sm"
                                    value={resolved}
                                    onChange={(e) =>
                                      patch({
                                        overrides: { ...form.overrides, [src]: e.target.value },
                                      })
                                    }
                                  >
                                    <option value="">
                                      {form.createTargetTable
                                        ? '-- создать как в источнике --'
                                        : '-- пропустить --'}
                                    </option>
                                    {((dstDatabaseNode && dstDatabaseNode.tables) || []).map(
                                      (table) => (
                                        <option
                                          key={tableValue(table, form.target.database)}
                                          value={tableValue(table, form.target.database)}
                                        >
                                          {tableValue(table, form.target.database)}
                                          {table.table_type === 'view'
                                            ? ' (представление)'
                                            : ''}
                                        </option>
                                      )
                                    )}
                                  </select>
                                </td>
                                <td>
                                  {willCreate ? (
                                    <span className="badge text-bg-info">будет создана</span>
                                  ) : !resolved ? (
                                    <span className="badge text-bg-warning">нет совпадения</span>
                                  ) : manual ? (
                                    <span className="badge text-bg-secondary">вручную</span>
                                  ) : (
                                    <span className="badge text-bg-success">авто</span>
                                  )}
                                </td>
                              </tr>
                            );
                          })}
                        </tbody>
                      </table>
                    </div>
                  </div>
                )}
              </div>
            )}

            {step === 2 && (
              <>
                <div>
                  <label className="form-label">Режим синхронизации</label>
                  <select
                    className="form-select form-select-sm"
                    value={form.mode}
                    onChange={(e) => patch({ mode: e.target.value })}
                  >
                    {Object.entries(MODE_LABELS).map(([value, label]) => (
                      <option key={value} value={value}>
                        {label}
                      </option>
                    ))}
                  </select>
                  <div className="form-text">{MODE_HINTS[form.mode]}</div>
                </div>
                <div className="row g-3">
                  <div className="col-md-4">
                    <label className="form-label">Размер пакета строк</label>
                    <input
                      className="form-control form-control-sm"
                      type="number"
                      min="1"
                      max="5000"
                      value={form.batchSize}
                      onChange={(e) => patch({ batchSize: e.target.value })}
                    />
                    <div className="form-text">Чтение и запись идут пакетами (P6.9).</div>
                  </div>
                  {form.mode === 'track_changes' && (
                    <>
                      <div className="col-md-4">
                        <label className="form-label">Способ поиска изменений</label>
                        <select
                          className="form-select form-select-sm"
                          value={form.changeDetection}
                          onChange={(e) => patch({ changeDetection: e.target.value })}
                        >
                          <option value="checksum">Контрольная сумма строки</option>
                          <option value="mod_column">Колонка модификации</option>
                        </select>
                      </div>
                      {form.changeDetection === 'mod_column' && (
                        <div className="col-md-4">
                          <label className="form-label">Колонка модификации</label>
                          <input
                            className="form-control form-control-sm"
                            value={form.modColumn}
                            onChange={(e) => patch({ modColumn: e.target.value })}
                            placeholder="updated_at или version"
                          />
                          <div className="form-text">
                            Обновляется, если в источнике значение новее.
                          </div>
                        </div>
                      )}
                    </>
                  )}
                </div>
                <div className="form-check">
                  <input
                    className="form-check-input"
                    type="checkbox"
                    id="auto-add-columns"
                    checked={form.autoAddColumns}
                    onChange={(e) => patch({ autoAddColumns: e.target.checked })}
                  />
                  <label className="form-check-label" htmlFor="auto-add-columns">
                    Автоматически создавать недостающие колонки приемника (P6.3)
                  </label>
                </div>
                <div className="form-check">
                  <input
                    className="form-check-input"
                    type="checkbox"
                    id="stop-on-error"
                    checked={Boolean(form.stopOnError)}
                    onChange={(e) => patch({ stopOnError: e.target.checked })}
                  />
                  <label className="form-check-label" htmlFor="stop-on-error">
                    Остановить синхронизацию при ошибке (первая же ошибка строки прерывает прогон)
                  </label>
                </div>
                <div className="form-check">
                  <input
                    className="form-check-input"
                    type="checkbox"
                    id="auto-fix-types"
                    checked={form.autoFixTypes !== false}
                    onChange={(e) => patch({ autoFixTypes: e.target.checked })}
                  />
                  <label className="form-check-label" htmlFor="auto-fix-types">
                    Автоматически исправлять тип несовместимых колонок приемника (двоичные
                    данные источника, например rowversion MSSQL, переводят колонку в VARBINARY)
                  </label>
                </div>
              </>
            )}

            {step === 2 && multi && (
              <div className="alert alert-light border py-2 mb-0 small">
                В пакетном режиме ключевые колонки берутся из первичного ключа каждой таблицы
                источника, карта колонок строится автоматически по именам; таблицам без
                первичного ключа назначается режим полной замены. Задачи с ручными ключами
                и картами можно донастроить позже через «Изменить».
              </div>
            )}

            {step === 3 && (
              <div>
                <div className="fw-semibold mb-2">
                  Ключевые колонки{form.mode === 'replace' ? ' (необязательны)' : ''}
                </div>
                {comparing && <div className="form-text">Сравнение структур...</div>}
                {form.mode !== 'replace' && (
                  <div className="form-text">
                    Ключ определяет соответствие строк: обычно первичный ключ источника.
                  </div>
                )}
                <div className="d-flex flex-wrap gap-2">
                  {(sourceColumns.length ? sourceColumns : []).map((column) => (
                    <div key={column.name} className="form-check">
                      <input
                        className="form-check-input"
                        type="checkbox"
                        id={'key-' + column.name}
                        checked={form.keyColumns.includes(column.name)}
                        onChange={() => toggleKey(column.name)}
                      />
                      <label className="form-check-label" htmlFor={'key-' + column.name}>
                        {column.name}
                        {column.primary_key ? ' 🔑' : ''}
                        <span className="text-muted small"> ({column.type})</span>
                      </label>
                    </div>
                  ))}
                  {!comparing && sourceColumns.length === 0 && (
                    <div className="text-muted small">
                      Выберите таблицы на предыдущих шагах - здесь появятся колонки источника.
                    </div>
                  )}
                </div>
              </div>
            )}

            {step === 4 && (
              <div className="vstack gap-2">
                <div className="d-flex align-items-center gap-3">
                  <div className="form-check mb-0">
                    <input
                      className="form-check-input"
                      type="checkbox"
                      id="auto-map"
                      checked={form.autoMap}
                      onChange={(e) => patch({ autoMap: e.target.checked })}
                    />
                    <label className="form-check-label" htmlFor="auto-map">
                      Автоматическая карта по именам колонок
                    </label>
                  </div>
                </div>
                {comparing && <div className="form-text">Сравнение структур...</div>}
                {report && <CompareReport report={report} />}
                {!form.autoMap && report && (
                  <div className="table-responsive">
                    <table className="table table-sm align-middle mb-0">
                      <thead>
                        <tr>
                          <th>Колонка источника</th>
                          <th>Колонка приемника</th>
                        </tr>
                      </thead>
                      <tbody>
                        {sourceColumns.map((column) => (
                          <tr key={column.name}>
                            <td>
                              {column.name} <span className="text-muted small">({column.type})</span>
                            </td>
                            <td>
                              <select
                                className="form-select form-select-sm"
                                value={form.columnMap[column.name] || ''}
                                onChange={(e) => setMapping(column.name, e.target.value)}
                              >
                                <option value="">-- не переносить --</option>
                                {targetColumns.map((targetColumn) => (
                                  <option key={targetColumn.name} value={targetColumn.name}>
                                    {targetColumn.name}
                                  </option>
                                ))}
                                {form.autoAddColumns && (
                                  <option value={column.name}>создать &quot;{column.name}&quot;</option>
                                )}
                              </select>
                            </td>
                          </tr>
                        ))}
                      </tbody>
                    </table>
                  </div>
                )}
              </div>
            )}

            {step === 5 && (
              <div className="vstack gap-3">
                <div>
                  <label className="form-label">Расписание</label>
                  <select
                    className="form-select form-select-sm"
                    value={form.scheduleType}
                    onChange={(e) => patch({ scheduleType: e.target.value })}
                  >
                    <option value="none">Без расписания - только ручной запуск</option>
                    <option value="once">Однократно</option>
                    <option value="cron">Cron-выражение</option>
                    <option value="interval">Интервал</option>
                  </select>
                  <div className="form-text">
                    Расписание создается как задание планировщика типа &quot;синхронизация&quot;,
                    его можно изменить на странице &quot;Задания&quot;.
                  </div>
                </div>
                {form.scheduleType === 'once' && (
                  <div>
                    <label className="form-label">Дата и время запуска</label>
                    <input
                      className="form-control form-control-sm"
                      type="datetime-local"
                      value={form.onceValue}
                      onChange={(e) => patch({ onceValue: e.target.value })}
                    />
                  </div>
                )}
                {form.scheduleType === 'cron' && (
                  <div>
                    <label className="form-label">Cron-выражение (минута час день месяц день недели)</label>
                    <input
                      className="form-control form-control-sm font-monospace"
                      value={form.cronValue}
                      onChange={(e) => patch({ cronValue: e.target.value })}
                      placeholder="0 3 * * *"
                    />
                  </div>
                )}
                {form.scheduleType === 'interval' && (
                  <div>
                    <label className="form-label">Интервал, секунд</label>
                    <input
                      className="form-control form-control-sm"
                      type="number"
                      min="1"
                      value={form.intervalSeconds}
                      onChange={(e) => patch({ intervalSeconds: e.target.value })}
                    />
                    <div className="form-text">3600 - раз в час, 86400 - раз в сутки.</div>
                  </div>
                )}
                <div className="form-check">
                  <input
                    className="form-check-input"
                    type="checkbox"
                    id="task-enabled-wizard"
                    checked={form.enabled}
                    onChange={(e) => patch({ enabled: e.target.checked })}
                  />
                  <label className="form-check-label" htmlFor="task-enabled-wizard">
                    {multi ? 'Создаваемые задачи включены' : 'Задача включена'}
                  </label>
                </div>
                {multi && (
                  <div className="form-check">
                    <input
                      className="form-check-input"
                      type="checkbox"
                      id="run-after-wizard"
                      checked={form.runAfter}
                      onChange={(e) => patch({ runAfter: e.target.checked })}
                    />
                    <label className="form-check-label" htmlFor="run-after-wizard">
                      Сразу запустить созданные задачи
                    </label>
                    <div className="form-text">
                      Прогоны выполняются последовательно; ход и статистика — в журнале прогонов.
                    </div>
                  </div>
                )}
              </div>
            )}
          </div>
          <div className="modal-footer">
            <button type="button" className="btn btn-sm btn-secondary" onClick={goBack} disabled={step === 0}>
              Назад
            </button>
            {step < 5 ? (
              <button type="button" className="btn btn-sm btn-primary" onClick={goNext}>
                Далее
              </button>
            ) : (
              <button type="button" className="btn btn-sm btn-primary" onClick={handleSubmit} disabled={busy}>
                {busy ? 'Сохранение...' : form.id ? 'Сохранить' : 'Создать задачу'}
              </button>
            )}
          </div>
        </div>
      </div>
    </div>
  );
}

// Детальный просмотр прогона: статистика и журнал по строкам (P6.12, P6.10).
function RunDetailsModal({ runId, onClose }) {
  const [run, setRun] = useState(null);
  const [details, setDetails] = useState({ items: [], total: 0 });
  const [level, setLevel] = useState('');
  const [action, setAction] = useState('');
  const [loading, setLoading] = useState(false);
  const [error, setError] = useState(null);

  const loadRun = useCallback(async () => {
    try {
      setRun(await fetchSyncRun(runId));
    } catch (err) {
      setError(err.message || 'Не удалось загрузить прогон');
    }
  }, [runId]);

  const loadDetails = useCallback(
    async (offset = 0) => {
      setLoading(true);
      try {
        const page = await fetchSyncRunDetails(runId, {
          level: level || undefined,
          action: action || undefined,
          offset,
        });
        setDetails((prev) => ({
          items: offset === 0 ? page.items : [...prev.items, ...page.items],
          total: page.total,
        }));
      } catch (err) {
        setError(err.message || 'Не удалось загрузить журнал прогона');
      } finally {
        setLoading(false);
      }
    },
    [runId, level, action]
  );

  useEffect(() => {
    loadRun();
    loadDetails(0);
  }, [loadRun, loadDetails]);

  if (error && !run) {
    return (
      <div className="modal d-block" style={{ backgroundColor: 'rgba(0,0,0,0.5)' }} tabIndex={-1}>
        <div className="modal-dialog modal-lg">
          <div className="modal-content">
            <div className="modal-body">{error}</div>
            <div className="modal-footer">
              <button type="button" className="btn btn-sm btn-secondary" onClick={onClose}>
                Закрыть
              </button>
            </div>
          </div>
        </div>
      </div>
    );
  }

  const stats = (run && run.stats) || {};
  const isDry = run && run.dry_run;
  const statPairs = isDry
    ? [
        ['будет вставлено', stats.to_insert],
        ['будет обновлено', stats.to_update],
        ['будет удалено', stats.to_delete],
        ['без изменений', stats.unchanged],
        ['нет в источнике', stats.target_only],
        ['ошибок', stats.failed],
      ]
    : [
        ['вставлено', stats.inserted],
        ['обновлено', stats.updated],
        ['удалено', stats.deleted],
        ['без изменений', stats.unchanged],
        ['нет в источнике', stats.target_only],
        ['ошибок', stats.failed],
      ];

  return (
    <div className="modal d-block" style={{ backgroundColor: 'rgba(0,0,0,0.5)' }} tabIndex={-1}>
      <div className="modal-dialog modal-xl modal-dialog-scrollable">
        <div className="modal-content">
          <div className="modal-header">
            <h5 className="modal-title">
              Прогон #{runId}
              {run ? ` - ${run.task_name} (${MODE_LABELS[run.mode] || run.mode})` : ''}
            </h5>
            <button type="button" className="btn-close" onClick={onClose} />
          </div>
          <div className="modal-body d-flex flex-column gap-3">
            {run && (
              <>
                <div className="d-flex flex-wrap gap-3 align-items-center">
                  <span className={'badge ' + (RUN_STATUS_BADGES[run.status] || 'secondary')}>
                    {RUN_STATUS_LABELS[run.status] || run.status}
                  </span>
                  <span className="small text-muted">
                    начало: {formatDateTime(run.started_at)} · конец: {formatDateTime(run.finished_at)} ·{' '}
                    {formatDuration(run.duration_ms)}
                  </span>
                  <button type="button" className="btn btn-sm btn-outline-secondary" onClick={loadRun}>
                    Обновить
                  </button>
                </div>
                {run.message && <div className="small">{run.message}</div>}
                <div className="d-flex flex-wrap gap-3">
                  {statPairs
                    .filter(([, value]) => value != null)
                    .map(([label, value]) => (
                      <span key={label} className="badge text-bg-secondary border">
                        {label}: <strong>{value}</strong>
                      </span>
                    ))}
                  {stats.batch_size != null && (
                    <span className="badge text-bg-secondary border">пакет: {stats.batch_size}</span>
                  )}
                  {Array.isArray(stats.added_columns) && stats.added_columns.length > 0 && (
                    <span className="badge text-bg-secondary border">
                      созданы колонки: {stats.added_columns.join(', ')}
                    </span>
                  )}
                </div>
                {Array.isArray(stats.would_add_columns) && stats.would_add_columns.length > 0 && (
                  <div className="small">
                    Будут созданы колонки:{' '}
                    <span className="font-monospace">{stats.would_add_columns.join(', ')}</span>
                  </div>
                )}
              </>
            )}
            <div className="d-flex align-items-center gap-2 flex-wrap">
              <span className="fw-semibold small">Журнал по строкам (всего {details.total}):</span>
              <select
                className="form-select form-select-sm w-auto"
                value={level}
                onChange={(e) => setLevel(e.target.value)}
              >
                <option value="">все уровни</option>
                <option value="info">info</option>
                <option value="warning">warning</option>
                <option value="error">error</option>
              </select>
              <select
                className="form-select form-select-sm w-auto"
                value={action}
                onChange={(e) => setAction(e.target.value)}
              >
                <option value="">все действия</option>
                {['insert', 'update', 'skip', 'error', 'would_insert', 'would_update', 'target_only'].map(
                  (item) => (
                    <option key={item} value={item}>
                      {DETAIL_ACTION_LABELS[item] || item}
                    </option>
                  )
                )}
              </select>
            </div>
            <div className="table-responsive" style={{ maxHeight: 360 }}>
              <table className="table table-sm table-hover align-middle mb-0">
                <thead>
                  <tr>
                    <th>Время</th>
                    <th>Уровень</th>
                    <th>Действие</th>
                    <th>Ключ строки</th>
                    <th>Сообщение</th>
                  </tr>
                </thead>
                <tbody>
                  {details.items.map((item) => (
                    <tr key={item.id}>
                      <td className="text-nowrap small text-muted">{item.ts || '—'}</td>
                      <td>
                        <span className={'badge text-bg-' + (LEVEL_BADGES[item.level] || 'secondary')}>
                          {item.level}
                        </span>
                      </td>
                      <td className="small">{DETAIL_ACTION_LABELS[item.action] || item.action}</td>
                      <td className="font-monospace small">{item.row_key || '—'}</td>
                      <td className="small">{item.message || '—'}</td>
                    </tr>
                  ))}
                  {details.items.length === 0 && (
                    <tr>
                      <td colSpan={5} className="text-muted">
                        {loading ? 'Загрузка...' : 'Записей нет.'}
                      </td>
                    </tr>
                  )}
                </tbody>
              </table>
            </div>
            {details.items.length < details.total && (
              <div>
                <button
                  type="button"
                  className="btn btn-sm btn-outline-secondary"
                  disabled={loading}
                  onClick={() => loadDetails(details.items.length)}
                >
                  Показать еще ({details.items.length} из {details.total})
                </button>
              </div>
            )}
          </div>
          <div className="modal-footer">
            <button type="button" className="btn btn-sm btn-secondary" onClick={onClose}>
              Закрыть
            </button>
          </div>
        </div>
      </div>
    </div>
  );
}

function wizardFromTask(task) {
  return {
    id: task.id,
    name: task.name,
    source: {
      connectionId: String(task.source.connection_id),
      database: task.source.database || '',
      tables: [task.source.table],
    },
    target: {
      connectionId: String(task.target.connection_id),
      database: task.target.database || '',
      table: task.target.table,
    },
    overrides: {},
    mode: task.mode,
    keyColumns: task.key_columns || [],
    autoMap: Object.keys(task.column_map || {}).length === 0,
    columnMap: task.column_map || {},
    autoAddColumns: task.auto_add_columns,
    batchSize: (task.options && task.options.batch_size) || 500,
    changeDetection: (task.options && task.options.change_detection) || 'checksum',
    modColumn: (task.options && task.options.mod_column) || '',
    stopOnError: Boolean(task.options && task.options.stop_on_error),
    // Этап 26: автокоррекция типов (старые задачи без опции считаются включенными)
    autoFixTypes: !(task.options && task.options.auto_fix_types === false),
    // Этап 24: создание отсутствующей таблицы приемника
    createTargetTable: Boolean(task.options && task.options.create_target_table),
    newTargetName: '',
    scheduleType: 'none',
    onceValue: '',
    cronValue: '0 3 * * *',
    intervalSeconds: 3600,
    enabled: task.enabled,
    runAfter: false,
  };
}

// Страница синхронизаций: список задач, мастер, журнал прогонов, прогресс (Этап 6).
export default function Syncs() {
  const navigate = useNavigate();
  const [tasks, setTasks] = useState([]);
  const [connections, setConnections] = useState([]);
  const [runs, setRuns] = useState([]);
  const [runsFilter, setRunsFilter] = useState('');
  const [jobs, setJobs] = useState([]);
  const [error, setError] = useState(null);
  const [statusMsg, setStatusMsg] = useState(null);
  const [busy, setBusy] = useState(false);
  const [wizard, setWizard] = useState(null);
  const [runDetailsId, setRunDetailsId] = useState(null);
  const [progress, setProgress] = useState(null);
  const dryRunPoll = useRef(null);

  const loadTasks = useCallback(async () => {
    try {
      setTasks(await fetchSyncTasks());
    } catch (err) {
      setError(err.message || 'Не удалось загрузить задачи синхронизации');
    }
  }, []);

  const loadRuns = useCallback(async (taskId) => {
    try {
      setRuns(await fetchSyncRuns(taskId));
    } catch (err) {
      setError(err.message || 'Не удалось загрузить журнал прогонов');
    }
  }, []);

  const loadJobs = useCallback(async () => {
    try {
      setJobs(await fetchJobs());
    } catch (err) {
      /* задания не критичны для страницы */
    }
  }, []);

  useEffect(() => {
    loadTasks();
    loadRuns();
    loadJobs();
    fetchConnections()
      .then(setConnections)
      .catch(() => {});
  }, [loadTasks, loadRuns, loadJobs]);

  useEffect(
    () => () => {
      if (dryRunPoll.current) clearTimeout(dryRunPoll.current);
    },
    []
  );

  // Прогресс синхронизации приходит по WebSocket (P6.9).
  useEffect(() => {
    const unsubscribe = wsConnection.subscribeMessages((event) => {
      if (!event || !String(event.type || '').startsWith('sync_')) return;
      if (event.type === 'sync_progress') {
        setProgress(event);
        return;
      }
      if (event.type === 'sync_finished') {
        setProgress(null);
        if (event.status === 'error') {
          setError(
            'Синхронизация "' + (event.task_name || '') + '" завершилась ошибкой: ' +
              (event.message || 'нет описания')
          );
          setStatusMsg(null);
        } else {
          setError(null);
          setStatusMsg(
            'Синхронизация "' + (event.task_name || '') + '" завершена: ' +
              (event.message || 'готово')
          );
        }
        loadTasks();
        loadRuns(runsFilter || undefined);
      }
    });
    return () => {
      unsubscribe();
    };
  }, [loadTasks, loadRuns, runsFilter]);

  function scheduleTextForTask(task) {
    const linked = jobs.filter(
      (job) => job.type === 'sync' && job.payload && job.payload.sync_task_id === task.id
    );
    if (linked.length === 0) return '—';
    const job = linked[0];
    if (job.schedule_type === 'once') return 'Однократно: ' + formatDateTime(job.schedule_value);
    if (job.schedule_type === 'cron') return 'Cron: ' + job.schedule_value;
    return 'Каждые ' + Math.round(Number(job.schedule_value) / 60) + ' мин.';
  }

  function openCreate() {
    setError(null);
    setStatusMsg(null);
    setWizard({ ...EMPTY_WIZARD });
  }

  function openEdit(task) {
    setError(null);
    setStatusMsg(null);
    setWizard(wizardFromTask(task));
  }

  async function handleDelete(task) {
    if (!window.confirm('Удалить задачу "' + task.name + '"? Журнал прогонов будет удален.')) {
      return;
    }
    setBusy(true);
    setError(null);
    setStatusMsg(null);
    try {
      await deleteSyncTask(task.id);
      setStatusMsg('Задача "' + task.name + '" удалена');
      await Promise.all([loadTasks(), loadRuns(runsFilter || undefined)]);
    } catch (err) {
      setError(err.message || 'Не удалось удалить задачу');
    } finally {
      setBusy(false);
    }
  }

  async function handleToggleEnabled(task) {
    setBusy(true);
    setError(null);
    setStatusMsg(null);
    try {
      await setSyncTaskEnabled(task.id, !task.enabled);
      setStatusMsg('Задача "' + task.name + '" ' + (task.enabled ? 'выключена' : 'включена'));
      await loadTasks();
    } catch (err) {
      setError(err.message || 'Не удалось изменить состояние задачи');
    } finally {
      setBusy(false);
    }
  }

  async function handleRun(task) {
    setBusy(true);
    setError(null);
    setStatusMsg(null);
    try {
      const started = await runSyncTask(task.id);
      setStatusMsg('Синхронизация "' + task.name + '" запущена (прогон #' + started.run_id + ')');
      await Promise.all([loadTasks(), loadRuns(runsFilter || undefined)]);
    } catch (err) {
      setError(err.message || 'Не удалось запустить синхронизацию');
    } finally {
      setBusy(false);
    }
  }

  // Остановка выполняющейся задачи в процессе (Этап 12): находим ее активный
  // прогон в реестре и отправляем сигнал остановки
  async function handleStopTask(task) {
    setBusy(true);
    setError(null);
    setStatusMsg(null);
    try {
      const running = await fetchRunningSyncRuns();
      const item = (running || []).find((r) => r.sync_task_id === task.id);
      if (!item) {
        setStatusMsg('Активных прогонов задачи "' + task.name + '" на этом сервере нет');
        return;
      }
      await stopSyncRun(item.run_id);
      setStatusMsg(
        'Сигнал остановки отправлен (прогон #' + item.run_id + '): прогон завершится между пакетами'
      );
      await Promise.all([loadTasks(), loadRuns(runsFilter || undefined)]);
    } catch (err) {
      setError(err.message || 'Не удалось остановить синхронизацию');
    } finally {
      setBusy(false);
    }
  }

  // Остановка конкретного прогона из журнала (Этап 12)
  async function handleStopRun(run) {
    setBusy(true);
    setError(null);
    try {
      await stopSyncRun(run.id);
      setStatusMsg('Сигнал остановки отправлен (прогон #' + run.id + ')');
      await loadRuns(runsFilter || undefined);
    } catch (err) {
      setError(err.message || 'Не удалось остановить прогон');
    } finally {
      setBusy(false);
    }
  }

  // Удаление завершенного прогона из журнала (Этап 12)
  async function handleDeleteRun(run) {
    if (!window.confirm('Удалить прогон #' + run.id + ' из журнала?')) return;
    setBusy(true);
    setError(null);
    try {
      await deleteSyncRun(run.id);
      await loadRuns(runsFilter || undefined);
    } catch (err) {
      setError(err.message || 'Не удалось удалить прогон');
    } finally {
      setBusy(false);
    }
  }

  // Очистка журнала прогонов: выполняющиеся прогоны сохраняются (Этап 12)
  async function handleClearRunsJournal() {
    const scopeText = runsFilter ? 'журнал прогонов выбранной задачи' : 'весь журнал прогонов';
    if (!window.confirm('Очистить ' + scopeText + ' (выполняющиеся прогоны сохранятся)?')) return;
    setBusy(true);
    setError(null);
    try {
      const result = await clearSyncRuns(runsFilter ? Number(runsFilter) : null);
      setStatusMsg('Журнал очищен: удалено прогонов ' + (result.runs ?? 0));
      await loadRuns(runsFilter || undefined);
    } catch (err) {
      setError(err.message || 'Не удалось очистить журнал');
    } finally {
      setBusy(false);
    }
  }

  function waitForDryRun(runId) {
    const started = Date.now();
    const poll = async () => {
      try {
        const run = await fetchSyncRun(runId);
        if (run.status === 'running' && Date.now() - started < 120000) {
          dryRunPoll.current = setTimeout(poll, 1000);
          return;
        }
        setRunDetailsId(runId);
        setStatusMsg('Пробный прогон завершен: ' + (run.message || 'отчет открыт'));
      } catch (err) {
        setError(err.message || 'Не удалось дождаться пробного прогона');
      }
    };
    dryRunPoll.current = setTimeout(poll, 1000);
  }

  async function handleDryRun(task) {
    setBusy(true);
    setError(null);
    setStatusMsg(null);
    try {
      const started = await dryRunSyncTask(task.id);
      setStatusMsg('Пробный прогон "' + task.name + '" запущен (прогон #' + started.run_id + ')');
      await loadRuns(runsFilter || undefined);
      setBusy(false);
      waitForDryRun(started.run_id);
    } catch (err) {
      setError(err.message || 'Не удалось запустить пробный прогон');
      setBusy(false);
    }
  }

  function handleRunsFilterChange(value) {
    setRunsFilter(value);
    loadRuns(value || undefined);
  }

  const progressPercent = useMemo(() => {
    if (!progress || !progress.total) return null;
    return Math.min(100, Math.round((progress.processed / progress.total) * 100));
  }, [progress]);

  return (
    <div className="d-flex flex-column gap-3">
      <div className="d-flex justify-content-between align-items-center">
        <h1 className="h4 mb-0">Синхронизация данных</h1>
        <button type="button" className="btn btn-sm btn-primary" onClick={openCreate}>
          Создать синхронизацию
        </button>
      </div>

      <DatabaseSyncPanel
        connections={connections}
        onChanged={() => {
          loadTasks();
          loadRuns(runsFilter || undefined);
        }}
      />

      {error && <div className="alert alert-danger py-2 mb-0">{error}</div>}
      {statusMsg && <div className="alert alert-success py-2 mb-0">{statusMsg}</div>}

      {progress && (
        <div className="card">
          <div className="card-body py-2">
            <div className="d-flex justify-content-between small">
              <span>
                {progress.task_name}: {progress.phase === 'reading_target' ? 'чтение приемника' : 'запись'}{' '}
                - обработано {progress.processed}
                {progress.total ? ' из ' + progress.total : ''} (вставлено {progress.inserted},
                обновлено {progress.updated}, ошибок {progress.failed})
              </span>
              {progressPercent != null && <span>{progressPercent}%</span>}
            </div>
            <div className="progress mt-1" style={{ height: 6 }}>
              <div
                className="progress-bar"
                style={{ width: (progressPercent || 5) + '%' }}
                role="progressbar"
              />
            </div>
          </div>
        </div>
      )}

      <div className="card">
        <div className="card-header fw-semibold">Задачи синхронизации</div>
        <div className="card-body p-0">
          {tasks.length === 0 ? (
            <div className="p-3 text-muted">
              Задач пока нет. Создайте первую через мастер синхронизации.
            </div>
          ) : (
            <div className="table-responsive">
              <table className="table table-sm table-hover align-middle mb-0">
                <thead>
                  <tr>
                    <th>Название</th>
                    <th>Режим</th>
                    <th>Источник</th>
                    <th>Приемник</th>
                    <th>Ключи</th>
                    <th>Расписание</th>
                    <th>Включена</th>
                    <th className="text-end">Действия</th>
                  </tr>
                </thead>
                <tbody>
                  {tasks.map((task) => (
                    <tr key={task.id}>
                      <td className="fw-semibold">
                        {task.name}
                        {task.running && (
                          <span className="badge text-bg-primary ms-1">выполняется</span>
                        )}
                      </td>
                      <td>{MODE_LABELS[task.mode] || task.mode}</td>
                      <td className="small">{endpointText(task, 'source')}</td>
                      <td className="small">{endpointText(task, 'target')}</td>
                      <td className="font-monospace small">
                        {(task.key_columns || []).join(', ') || '—'}
                      </td>
                      <td className="text-nowrap small">{scheduleTextForTask(task)}</td>
                      <td>
                        <div className="form-check form-switch">
                          <input
                            className="form-check-input"
                            type="checkbox"
                            role="switch"
                            checked={task.enabled}
                            disabled={busy}
                            onChange={() => handleToggleEnabled(task)}
                            title={task.enabled ? 'Выключить задачу' : 'Включить задачу'}
                          />
                        </div>
                      </td>
                      <td className="text-end text-nowrap">
                        <button
                          type="button"
                          className="btn btn-sm btn-outline-secondary me-1"
                          disabled={busy}
                          title="Пробный прогон без записи в приемник"
                          onClick={() => handleDryRun(task)}
                        >
                          Пробный прогон
                        </button>
                        <button
                          type="button"
                          className="btn btn-sm btn-outline-primary me-1"
                          disabled={busy}
                          title="Запустить синхронизацию"
                          onClick={() => handleRun(task)}
                        >
                          Запустить
                        </button>
                        {task.running && (
                          <button
                            type="button"
                            className="btn btn-sm btn-outline-danger me-1"
                            disabled={busy}
                            title="Остановить выполняющийся прогон"
                            onClick={() => handleStopTask(task)}
                          >
                            Остановить
                          </button>
                        )}
                        <button
                          type="button"
                          className="btn btn-sm btn-outline-secondary me-1"
                          onClick={() => openEdit(task)}
                        >
                          Изменить
                        </button>
                        <button
                          type="button"
                          className="btn btn-sm btn-outline-info me-1"
                          title="Открыть живой лог процессов этой задачи"
                          onClick={() => navigate('/sync-logs?task=' + task.id)}
                        >
                          Живой лог
                        </button>
                        <button
                          type="button"
                          className="btn btn-sm btn-outline-danger"
                          disabled={busy}
                          onClick={() => handleDelete(task)}
                        >
                          Удалить
                        </button>
                      </td>
                    </tr>
                  ))}
                </tbody>
              </table>
            </div>
          )}
        </div>
      </div>

      <div className="card">
        <div className="card-header d-flex justify-content-between align-items-center gap-2 fw-semibold">
          <span>Журнал прогонов</span>
          <div className="d-flex align-items-center gap-2">
            <select
              className="form-select form-select-sm w-auto"
              value={runsFilter}
              onChange={(e) => handleRunsFilterChange(e.target.value)}
            >
              <option value="">Все задачи</option>
              {tasks.map((task) => (
                <option key={task.id} value={task.id}>
                  {task.name}
                </option>
              ))}
            </select>
            <button
              type="button"
              className="btn btn-sm btn-outline-secondary"
              onClick={() => loadRuns(runsFilter || undefined)}
            >
              Обновить
            </button>
            <button
              type="button"
              className="btn btn-sm btn-outline-danger"
              disabled={busy}
              title="Очистить журнал прогонов (выполняющиеся прогоны сохранятся)"
              onClick={handleClearRunsJournal}
            >
              Очистить журнал
            </button>
          </div>
        </div>
        <div className="card-body p-0">
          {runs.length === 0 ? (
            <div className="p-3 text-muted">Прогонов пока нет.</div>
          ) : (
            <div className="table-responsive">
              <table className="table table-sm table-hover align-middle mb-0">
                <thead>
                  <tr>
                    <th>Задача</th>
                    <th>Режим</th>
                    <th>Прогон</th>
                    <th>Начало</th>
                    <th>Статус</th>
                    <th>Длительность</th>
                    <th>Статистика</th>
                    <th />
                  </tr>
                </thead>
                <tbody>
                  {runs.map((run) => (
                    <tr key={run.id}>
                      <td className="fw-semibold">{run.task_name}</td>
                      <td>{MODE_LABELS[run.mode] || run.mode}</td>
                      <td className="small">{run.dry_run ? 'пробный' : 'рабочий'}</td>
                      <td className="text-nowrap">{formatDateTime(run.started_at)}</td>
                      <td>
                        <span
                          className={'badge text-bg-' + (RUN_STATUS_BADGES[run.status] || 'secondary')}
                        >
                          {RUN_STATUS_LABELS[run.status] || run.status}
                        </span>
                      </td>
                      <td className="text-nowrap">{formatDuration(run.duration_ms)}</td>
                      <td className="small text-nowrap">
                        {run.dry_run
                          ? `вставить ${run.stats.to_insert ?? '—'}, обновить ${run.stats.to_update ?? '—'}, удалить ${run.stats.to_delete ?? '—'}`
                          : `вставлено ${run.stats.inserted ?? '—'}, обновлено ${run.stats.updated ?? '—'}, удалено ${run.stats.deleted ?? '—'}, ошибок ${run.stats.failed ?? 0}`}
                      </td>
                      <td className="text-end text-nowrap">
                        {run.status === 'running' && (
                          <button
                            type="button"
                            className="btn btn-sm btn-outline-danger me-1"
                            disabled={busy}
                            title="Остановить прогон в процессе"
                            onClick={() => handleStopRun(run)}
                          >
                            Остановить
                          </button>
                        )}
                        <button
                          type="button"
                          className="btn btn-sm btn-outline-secondary me-1"
                          onClick={() => setRunDetailsId(run.id)}
                        >
                          Детали
                        </button>
                        {run.status !== 'running' && (
                          <button
                            type="button"
                            className="btn btn-sm btn-outline-danger"
                            disabled={busy}
                            title="Удалить прогон из журнала"
                            onClick={() => handleDeleteRun(run)}
                          >
                            Удалить
                          </button>
                        )}
                      </td>
                    </tr>
                  ))}
                </tbody>
              </table>
            </div>
          )}
        </div>
      </div>

      {wizard && (
        <SyncWizard
          initial={wizard}
          connections={connections}
          onClose={() => setWizard(null)}
          onSaved={async (_result, message) => {
            setWizard(null);
            setStatusMsg(message || 'Задача синхронизации сохранена');
            await Promise.all([loadTasks(), loadRuns(runsFilter || undefined), loadJobs()]);
          }}
        />
      )}
      {runDetailsId && (
        <RunDetailsModal runId={runDetailsId} onClose={() => setRunDetailsId(null)} />
      )}
    </div>
  );
}
