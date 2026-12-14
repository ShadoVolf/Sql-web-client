import { useState } from 'react';

import { applyDatabaseSync, planDatabaseSync } from '../api/sync.js';

const MODE_OPTIONS = [
  { value: 'upsert', label: 'Дополнение по индексу (upsert)' },
  { value: 'insert_missing', label: 'Добавление недостающих' },
  { value: 'replace', label: 'Полная замена' },
  { value: 'track_changes', label: 'Отслеживание изменений' },
];

const MODE_LABELS_SHORT = {
  replace: 'замена',
  upsert: 'upsert',
  insert_missing: 'недостающие',
  track_changes: 'изменения',
};

// Режимы выбора таблиц для синхронизации (задача 21): все | выбранные |
// кроме заблокированных. «Заблокированная» - таблица с замечаниями issues:
// нет общих колонок источник -> приемник, не удалось прочитать структуру
// и т.п.; такие таблицы все равно пропускаются при создании задач.
const TABLE_MODE_OPTIONS = [
  { value: 'all', label: 'Все таблицы' },
  { value: 'selected', label: 'Выбранные таблицы' },
  { value: 'except_blocked', label: 'Кроме заблокированных' },
];

const TABLE_MODE_LABELS = {
  all: 'все таблицы',
  selected: 'выбранные таблицы',
  except_blocked: 'кроме заблокированных',
};

const TABLE_MODE_HINTS = {
  all: 'Переносятся все таблицы источника, включая таблицы с замечаниями.',
  selected: 'Переносятся только таблицы, отмеченные галочками в списке ниже.',
  except_blocked:
    'Заблокированные таблицы (с замечаниями: нет общих колонок, ошибки чтения структуры) пропускаются.',
};

const STATUS_BADGES = {
  missing: 'warning',
  exists: 'success',
  skipped: 'danger',
};

const STATUS_LABELS = {
  missing: 'нет в приемнике',
  exists: 'есть',
  skipped: 'пропущена',
};

function EndpointFields({ label, value, onChange, connections }) {
  return (
    <div className="col-md-6">
      <div className="fw-semibold mb-1">{label}</div>
      <select
        className="form-select form-select-sm mb-2"
        value={value.connectionId}
        onChange={(e) => onChange({ ...value, connectionId: e.target.value })}
      >
        <option value="">-- выберите подключение --</option>
        {connections.map((conn) => (
          <option key={conn.id} value={conn.id}>
            {conn.name} ({conn.kind})
          </option>
        ))}
      </select>
      <input
        type="text"
        className="form-control form-control-sm"
        placeholder="База / схема (необязательно)"
        value={value.database}
        onChange={(e) => onChange({ ...value, database: e.target.value })}
      />
    </div>
  );
}

function endpointPayload(value) {
  if (!value.connectionId) return null;
  return { connection_id: Number(value.connectionId), database: value.database || null };
}

// Пayload выбора таблиц: список имеет смысл только в режиме selected.
function selectionPayload(tableMode, selectedTables) {
  return {
    mode: tableMode,
    tables: tableMode === 'selected' ? selectedTables : [],
  };
}

// Список имен для показа: длинный список сокращается до первых N.
function formatNames(names, max = 6) {
  if (!names || names.length === 0) return '';
  if (names.length <= max) return names.join(', ');
  return names.slice(0, max).join(', ') + ' … (всего ' + names.length + ')';
}

// Панель синхронизации баз целиком: сравнение списков таблиц, структурная
// синхронизация (создание недостающих таблиц) и задачи на перенос данных
// (P6.15). Задача 21 добавила выбор таблиц: режимы «все | выбранные |
// кроме заблокированных».
export function DatabaseSyncPanel({ connections, onChanged }) {
  const [source, setSource] = useState({ connectionId: '', database: '' });
  const [target, setTarget] = useState({ connectionId: '', database: '' });
  const [mode, setMode] = useState('upsert');
  const [autoAddColumns, setAutoAddColumns] = useState(true);
  const [createTasks, setCreateTasks] = useState(true);
  const [runAfter, setRunAfter] = useState(false);
  const [tableMode, setTableMode] = useState('all');
  const [selectedTables, setSelectedTables] = useState([]);
  const [plan, setPlan] = useState(null);
  const [report, setReport] = useState(null);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState(null);
  const [statusMsg, setStatusMsg] = useState(null);

  const isBlocked = (item) => (item.issues || []).length > 0;
  const selectionEmpty = tableMode === 'selected' && selectedTables.length === 0;

  function toggleTable(name) {
    setSelectedTables((prev) =>
      prev.includes(name) ? prev.filter((item) => item !== name) : [...prev, name]
    );
    // Отметка галочкой в другом режиме означает переход к «выбранным»
    setTableMode((prevMode) => (prevMode === 'selected' ? prevMode : 'selected'));
  }

  function selectAll() {
    if (!plan) return;
    setTableMode('selected');
    setSelectedTables(plan.tables.map((item) => item.table));
  }

  function selectUnblocked() {
    if (!plan) return;
    setTableMode('selected');
    setSelectedTables(plan.tables.filter((item) => !isBlocked(item)).map((item) => item.table));
  }

  function clearSelection() {
    setSelectedTables([]);
  }

  async function handlePlan() {
    const src = endpointPayload(source);
    const dst = endpointPayload(target);
    if (!src || !dst) {
      setError('Выберите подключения источника и приемника');
      return;
    }
    // В режиме «выбранные» без отметок показываем полный список,
    // чтобы было что отметить; серверный план фильтруется, когда выбор есть.
    const effectiveMode =
      tableMode === 'selected' && selectedTables.length === 0 ? 'all' : tableMode;
    setBusy(true);
    setError(null);
    setStatusMsg(null);
    setReport(null);
    try {
      const result = await planDatabaseSync({
        source: src,
        target: dst,
        mode,
        auto_add_columns: autoAddColumns,
        table_selection: selectionPayload(effectiveMode, selectedTables),
      });
      setPlan(result);
      const excluded = result.excluded_tables || [];
      setStatusMsg(
        'Сравнение выполнено: таблиц ' + result.summary.tables +
          ', отсутствует в приемнике ' + result.summary.missing +
          (excluded.length > 0
            ? ', исключено режимом «' + (TABLE_MODE_LABELS[result.table_selection?.mode] || effectiveMode) + '»: ' + excluded.length
            : '')
      );
    } catch (err) {
      setError(err.message || 'Не удалось сравнить базы');
    } finally {
      setBusy(false);
    }
  }

  async function handleApply(dryRun) {
    const src = endpointPayload(source);
    const dst = endpointPayload(target);
    if (!src || !dst) {
      setError('Выберите подключения источника и приемника');
      return;
    }
    if (selectionEmpty) {
      setError('Режим «выбранные таблицы»: отметьте хотя бы одну таблицу галочкой');
      return;
    }
    setBusy(true);
    setError(null);
    setStatusMsg(null);
    try {
      const result = await applyDatabaseSync({
        source: src,
        target: dst,
        mode,
        auto_add_columns: autoAddColumns,
        table_selection: selectionPayload(tableMode, selectedTables),
        create_tasks: createTasks,
        run: runAfter && !dryRun,
        dry_run: dryRun,
      });
      setReport(result);
      const excluded = result.excluded_tables || [];
      setStatusMsg(
        (dryRun ? 'Пробный прогон готов: изменений не внесено' : 'Синхронизация баз выполнена') +
          (excluded.length > 0 ? '; исключено выбором таблиц: ' + excluded.length : '')
      );
      try {
        setPlan(
          await planDatabaseSync({
            source: src,
            target: dst,
            mode,
            auto_add_columns: autoAddColumns,
            table_selection: selectionPayload(tableMode, selectedTables),
          })
        );
      } catch {
        /* обновление плана не критично */
      }
      if (!dryRun && onChanged) await onChanged();
    } catch (err) {
      setError(err.message || 'Не удалось выполнить синхронизацию баз');
    } finally {
      setBusy(false);
    }
  }

  const summary = plan ? plan.summary : null;
  const excludedFromPlan = plan ? plan.excluded_tables || [] : [];
  const tableRemarks = (item) => item.issues.concat(item.notes || []).join('; ');
  const allChecked =
    plan && plan.tables.length > 0 && plan.tables.every((item) => selectedTables.includes(item.table));

  return (
    <div className="card">
      <div className="card-header fw-semibold">Синхронизация баз целиком</div>
      <div className="card-body">
        <div className="form-text mb-2">
          Сравнивает списки таблиц двух подключений, создает в приемнике недостающие
          таблицы (структурная синхронизация) и, при желании, задачи синхронизации
          с немедленным запуском. Представления не переносятся.
        </div>
        <div className="row g-2 mb-2">
          <EndpointFields label="Источник" value={source} onChange={setSource} connections={connections} />
          <EndpointFields label="Приемник" value={target} onChange={setTarget} connections={connections} />
        </div>
        <div className="row g-2 align-items-center mb-2">
          <div className="col-md-3">
            <select className="form-select form-select-sm" value={mode} onChange={(e) => setMode(e.target.value)}>
              {MODE_OPTIONS.map((item) => (
                <option key={item.value} value={item.value}>
                  {item.label}
                </option>
              ))}
            </select>
          </div>
          <div className="col-md-9 d-flex flex-wrap gap-3">
            <div className="form-check">
              <input
                className="form-check-input"
                type="checkbox"
                id="db-sync-auto-add"
                checked={autoAddColumns}
                onChange={(e) => setAutoAddColumns(e.target.checked)}
              />
              <label className="form-check-label small" htmlFor="db-sync-auto-add">
                Добавлять недостающие колонки
              </label>
            </div>
            <div className="form-check">
              <input
                className="form-check-input"
                type="checkbox"
                id="db-sync-create-tasks"
                checked={createTasks}
                onChange={(e) => setCreateTasks(e.target.checked)}
              />
              <label className="form-check-label small" htmlFor="db-sync-create-tasks">
                Создавать задачи синхронизации
              </label>
            </div>
            <div className="form-check">
              <input
                className="form-check-input"
                type="checkbox"
                id="db-sync-run"
                checked={runAfter}
                onChange={(e) => setRunAfter(e.target.checked)}
              />
              <label className="form-check-label small" htmlFor="db-sync-run">
                Сразу запустить перенос данных
              </label>
            </div>
          </div>
        </div>
        <div className="row g-2 align-items-center mb-2">
          <div className="col-md-3">
            <select
              className="form-select form-select-sm"
              value={tableMode}
              onChange={(e) => setTableMode(e.target.value)}
              aria-label="Какие таблицы синхронизировать"
            >
              {TABLE_MODE_OPTIONS.map((item) => (
                <option key={item.value} value={item.value}>
                  {item.label}
                </option>
              ))}
            </select>
          </div>
          <div className="col-md-9">
            <div className="form-text mb-0">{TABLE_MODE_HINTS[tableMode]}</div>
          </div>
        </div>
        <div className="d-flex gap-2 mb-3">
          <button
            type="button"
            className="btn btn-sm btn-outline-primary"
            onClick={handlePlan}
            disabled={busy}
          >
            Сравнить базы
          </button>
          <button
            type="button"
            className="btn btn-sm btn-outline-secondary"
            onClick={() => handleApply(true)}
            disabled={busy || selectionEmpty}
            title={selectionEmpty ? 'Отметьте хотя бы одну таблицу' : undefined}
          >
            Пробный прогон
          </button>
          <button
            type="button"
            className="btn btn-sm btn-primary"
            onClick={() => handleApply(false)}
            disabled={busy || selectionEmpty}
            title={selectionEmpty ? 'Отметьте хотя бы одну таблицу' : undefined}
          >
            {busy ? 'Выполняется...' : 'Применить'}
          </button>
        </div>

        {selectionEmpty && (
          <div className="alert alert-warning py-2 mb-2 small">
            Режим «выбранные таблицы»: отметьте хотя бы одну таблицу галочкой
            в списке ниже (кнопки «Отметить» позволяют выделить все сразу).
          </div>
        )}
        {error && <div className="alert alert-danger py-2 mb-2">{error}</div>}
        {statusMsg && <div className="alert alert-success py-2 mb-2">{statusMsg}</div>}

        {summary && (
          <div className="small text-muted mb-2">
            Таблиц источника: {summary.tables}, отсутствует в приемнике: {summary.missing}, уже
            есть: {summary.existing}, пропущено: {summary.skipped}.
            {excludedFromPlan.length > 0 && (
              <>
                {' '}Исключено режимом «{TABLE_MODE_LABELS[plan.table_selection?.mode] || tableMode}»:{' '}
                {formatNames(excludedFromPlan)}.
              </>
            )}
          </div>
        )}

        {plan && plan.tables.length > 0 && (
          <>
            <div className="d-flex flex-wrap gap-2 align-items-center mb-2">
              <span className="small text-muted">Отметить:</span>
              <button
                type="button"
                className="btn btn-sm btn-outline-secondary py-0"
                onClick={selectAll}
                disabled={busy}
              >
                все
              </button>
              <button
                type="button"
                className="btn btn-sm btn-outline-secondary py-0"
                onClick={selectUnblocked}
                disabled={busy}
                title="Отметить таблицы без замечаний"
              >
                только без замечаний
              </button>
              <button
                type="button"
                className="btn btn-sm btn-outline-secondary py-0"
                onClick={clearSelection}
                disabled={busy}
              >
                снять выделение
              </button>
              <span className="small text-muted ms-auto">
                Выбрано: {selectedTables.length} из {plan.tables.length}
              </span>
            </div>
            <div className="table-responsive">
              <table className="table table-sm table-hover align-middle mb-0">
                <thead>
                  <tr>
                    <th style={{ width: '2.5rem' }}>
                      <input
                        type="checkbox"
                        className="form-check-input mt-0"
                        title="Выбрать все таблицы в списке"
                        aria-label="Выбрать все таблицы"
                        checked={Boolean(allChecked)}
                        onChange={(e) => (e.target.checked ? selectAll() : clearSelection())}
                      />
                    </th>
                    <th>Таблица</th>
                    <th>Статус</th>
                    <th>Колонок</th>
                    <th>Ключ</th>
                    <th>Режим</th>
                    <th>Замечания</th>
                  </tr>
                </thead>
                <tbody>
                  {plan.tables.map((item) => (
                    <tr key={item.table} className={isBlocked(item) ? 'table-danger' : undefined}>
                      <td>
                        <input
                          type="checkbox"
                          className="form-check-input mt-0"
                          aria-label={'Синхронизировать таблицу ' + item.table}
                          checked={selectedTables.includes(item.table)}
                          onChange={() => toggleTable(item.table)}
                        />
                      </td>
                      <td className="fw-semibold">{item.table}</td>
                      <td>
                        <span
                          className={'badge text-bg-' + (STATUS_BADGES[item.status] || 'secondary')}
                        >
                          {STATUS_LABELS[item.status] || item.status}
                        </span>
                        {isBlocked(item) && (
                          <span
                            className="badge text-bg-danger ms-1"
                            title="Таблица заблокирована: есть замечания, задача синхронизации для нее не создается"
                          >
                            заблокирована
                          </span>
                        )}
                      </td>
                      <td>{item.columns.length}</td>
                      <td className="font-monospace small">{item.key_columns.join(', ') || '—'}</td>
                      <td className="small">{MODE_LABELS_SHORT[item.mode] || item.mode}</td>
                      <td className="small text-danger">{tableRemarks(item)}</td>
                    </tr>
                  ))}
                </tbody>
              </table>
            </div>
          </>
        )}

        {plan && plan.tables.some((item) => item.ddl) && (
          <div className="mt-2">
            {plan.tables
              .filter((item) => item.ddl)
              .map((item) => (
                <details key={item.table} className="mb-1">
                  <summary className="small">DDL: {item.table}</summary>
                  <pre className="small p-2 rounded mb-0 border">{item.ddl}</pre>
                </details>
              ))}
          </div>
        )}

        {report && (
          <div className="mt-3 border-top pt-2">
            <div className="fw-semibold small mb-1">Отчет применения</div>
            <div className="small">
              Создано таблиц: {report.created_tables.length}
              {report.created_tables.length > 0 && ': ' + report.created_tables.join(', ')}.
              Задач создано: {report.tasks_created.length}, переиспользовано:{' '}
              {report.tasks_reused.length}.
            </div>
            {(report.excluded_tables || []).length > 0 && (
              <div className="small text-muted mt-1">
                Исключено режимом «{TABLE_MODE_LABELS[report.table_selection?.mode] || tableMode}»:{' '}
                {formatNames(report.excluded_tables)}.
              </div>
            )}
            {report.runs.length > 0 && (
              <table className="table table-sm mt-2 mb-0">
                <thead>
                  <tr>
                    <th>Таблица</th>
                    <th>Статус</th>
                    <th>Вставлено</th>
                    <th>Обновлено</th>
                    <th>Ошибок</th>
                  </tr>
                </thead>
                <tbody>
                  {report.runs.map((item) => (
                    <tr key={item.table}>
                      <td>{item.table}</td>
                      <td>{item.status}</td>
                      <td>{item.inserted ?? '—'}</td>
                      <td>{item.updated ?? '—'}</td>
                      <td>{item.failed ?? (item.error ? '—' : 0)}</td>
                    </tr>
                  ))}
                </tbody>
              </table>
            )}
          </div>
        )}
      </div>
    </div>
  );
}
