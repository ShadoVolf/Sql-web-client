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

// Панель синхронизации баз целиком: сравнение списков таблиц, структурная
// синхронизация (создание недостающих таблиц) и задачи на перенос данных (P6.15).
export function DatabaseSyncPanel({ connections, onChanged }) {
  const [source, setSource] = useState({ connectionId: '', database: '' });
  const [target, setTarget] = useState({ connectionId: '', database: '' });
  const [mode, setMode] = useState('upsert');
  const [autoAddColumns, setAutoAddColumns] = useState(true);
  const [createTasks, setCreateTasks] = useState(true);
  const [runAfter, setRunAfter] = useState(false);
  const [plan, setPlan] = useState(null);
  const [report, setReport] = useState(null);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState(null);
  const [statusMsg, setStatusMsg] = useState(null);

  async function handlePlan() {
    const src = endpointPayload(source);
    const dst = endpointPayload(target);
    if (!src || !dst) {
      setError('Выберите подключения источника и приемника');
      return;
    }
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
      });
      setPlan(result);
      setStatusMsg(
        'Сравнение выполнено: таблиц ' + result.summary.tables +
          ', отсутствует в приемнике ' + result.summary.missing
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
    setBusy(true);
    setError(null);
    setStatusMsg(null);
    try {
      const result = await applyDatabaseSync({
        source: src,
        target: dst,
        mode,
        auto_add_columns: autoAddColumns,
        create_tasks: createTasks,
        run: runAfter && !dryRun,
        dry_run: dryRun,
      });
      setReport(result);
      setStatusMsg(
        dryRun ? 'Пробный прогон готов: изменений не внесено' : 'Синхронизация баз выполнена'
      );
      try {
        setPlan(
          await planDatabaseSync({ source: src, target: dst, mode, auto_add_columns: autoAddColumns })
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
  const tableRemarks = (item) => item.issues.concat(item.notes || []).join('; ');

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
        <div className="row g-2 align-items-center mb-3">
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
            disabled={busy}
          >
            Пробный прогон
          </button>
          <button
            type="button"
            className="btn btn-sm btn-primary"
            onClick={() => handleApply(false)}
            disabled={busy}
          >
            {busy ? 'Выполняется...' : 'Применить'}
          </button>
        </div>

        {error && <div className="alert alert-danger py-2 mb-2">{error}</div>}
        {statusMsg && <div className="alert alert-success py-2 mb-2">{statusMsg}</div>}

        {summary && (
          <div className="small text-muted mb-2">
            Таблиц источника: {summary.tables}, отсутствует в приемнике: {summary.missing}, уже
            есть: {summary.existing}, пропущено: {summary.skipped}.
          </div>
        )}

        {plan && plan.tables.length > 0 && (
          <div className="table-responsive">
            <table className="table table-sm table-hover align-middle mb-0">
              <thead>
                <tr>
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
                  <tr key={item.table}>
                    <td className="fw-semibold">{item.table}</td>
                    <td>
                      <span
                        className={'badge text-bg-' + (STATUS_BADGES[item.status] || 'secondary')}
                      >
                        {STATUS_LABELS[item.status] || item.status}
                      </span>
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
