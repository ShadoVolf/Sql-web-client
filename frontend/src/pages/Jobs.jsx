import { useCallback, useEffect, useMemo, useState } from 'react';

import { fetchConnections } from '../api/queries.js';
import {
  createJob,
  deleteJob,
  fetchJobRuns,
  fetchJobs,
  fetchNextRuns,
  runJobNow,
  setJobEnabled,
  updateJob,
} from '../api/jobs.js';
import SqlEditor from '../components/SqlEditor.jsx';
import { connection as wsConnection } from '../api/ws.js';

const TYPE_LABELS = {
  query: 'Запрос',
  script: 'Сценарий',
  sync: 'Синхронизация',
  cross_sync: 'Перекрестная (MSSQL ↔ MySQL)',
  file_archive: 'Архивация файлов установок',
};

const RUN_STATUS_BADGES = {
  ok: 'success',
  error: 'danger',
  running: 'primary',
  cancelled: 'secondary',
};

const RUN_STATUS_LABELS = {
  ok: 'успех',
  error: 'ошибка',
  running: 'выполняется',
  cancelled: 'отменен',
};

const EMPTY_FORM = {
  id: null,
  name: '',
  type: 'query',
  connectionId: '',
  sql: '',
  script: '',
  syncTaskId: '',
  confirmNoWhere: false,
  // Этап 14: перекрестная синхронизация MSSQL <-> MySQL в планировщике
  csSourceId: '',
  csTargetId: '',
  csSourceDb: '',
  csTargetDb: '',
  csTables: '',
  csMode: 'addrows',
  csStopOnError: false,
  csBatchSize: 2000,
  // Архивация файлов установок (вкладка «Архив файлов», Transat_Archive)
  faMonths: 12,
  faKeepLast: 500,
  faMachineName: '',
  faMachineType: '',
  faStopOnError: false,
  faAutoCreate: false,
  scheduleType: 'interval',
  onceValue: '',
  cronValue: '0 3 * * *',
  intervalSeconds: 3600,
  enabled: true,
};

// datetime-local (локальное время браузера) -> ISO 8601 UTC
function fromLocalInputValue(value) {
  return new Date(value).toISOString();
}

// ISO 8601 -> значение для input[type=datetime-local]
function toLocalInputValue(iso) {
  if (!iso) return '';
  const d = new Date(iso);
  if (Number.isNaN(d.getTime())) return '';
  const pad = (n) => String(n).padStart(2, '0');
  return (
    d.getFullYear() +
    '-' +
    pad(d.getMonth() + 1) +
    '-' +
    pad(d.getDate()) +
    'T' +
    pad(d.getHours()) +
    ':' +
    pad(d.getMinutes())
  );
}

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

function scheduleText(job) {
  if (job.schedule_type === 'once') return 'Однократно: ' + formatDateTime(job.schedule_value);
  if (job.schedule_type === 'cron') return 'Cron: ' + job.schedule_value;
  const seconds = Number(job.schedule_value);
  if (!Number.isFinite(seconds)) return 'Интервал: ' + job.schedule_value;
  if (seconds % 86400 === 0) return 'Каждые ' + seconds / 86400 + ' дн.';
  if (seconds % 3600 === 0) return 'Каждые ' + seconds / 3600 + ' ч.';
  if (seconds % 60 === 0) return 'Каждые ' + seconds / 60 + ' мин.';
  return 'Каждые ' + seconds + ' сек.';
}

function runStatusBadge(run) {
  const kind = RUN_STATUS_BADGES[run.status] || 'secondary';
  const label = RUN_STATUS_LABELS[run.status] || run.status;
  return <span className={'badge text-bg-' + kind}>{label}</span>;
}

function runStatsText(run) {
  const stats = run.stats || {};
  const parts = [];
  if (stats.row_count != null) parts.push('строк: ' + stats.row_count);
  if (stats.rows_affected != null) parts.push('изменено: ' + stats.rows_affected);
  if (stats.moved != null) {
    parts.push(
      'в архив: ' + stats.moved + ', ошибок: ' + (stats.failed || 0) + ', строк: ' + (stats.rows || 0)
    );
  }
  if (stats.total_statements != null) {
    parts.push('операторов: ' + stats.executed_statements + ' из ' + stats.total_statements);
  }
  return parts.join(', ');
}

// Текст уведомления о событии задания, приходящем по WebSocket (P5.9)
function jobEventText(event) {
  if (event.type === 'job_started') {
    return (
      'Задание "' +
      (event.job_name || '') +
      '" запущено' +
      (event.manual ? ' вручную' : ' по расписанию')
    );
  }
  const status =
    event.status === 'ok' ? 'завершено успешно' : 'завершено со статусом: ' + event.status;
  const seconds =
    event.duration_ms != null ? ' (' + (event.duration_ms / 1000).toFixed(1) + ' с)' : '';
  return 'Задание "' + (event.job_name || '') + '" ' + status + seconds;
}

function buildPayload(form) {
  if (form.type === 'query') {
    return {
      sql: form.sql,
      // Подтверждение UPDATE/DELETE без WHERE (P8.4): без него сервер
      // отклоняет задание с ошибкой missing_where_confirmation
      confirm_no_where: form.confirmNoWhere,
    };
  }
  if (form.type === 'script') {
    return {
      script: form.script,
      confirm_no_where: form.confirmNoWhere,
    };
  }
  if (form.type === 'cross_sync') {
    // Этап 14: структура совпадает с телом POST /api/cross-sync/run;
    // элемент списка таблиц - имя либо пара «источник|приемник» (lot_rk)
    return {
      source: { connection_id: Number(form.csSourceId), database: form.csSourceDb || null },
      target: { connection_id: Number(form.csTargetId), database: form.csTargetDb || null },
      tables: parseTablesText(form.csTables),
      mode: form.csMode,
      stop_on_error: form.csStopOnError,
      batch_size: Number(form.csBatchSize) || 2000,
    };
  }
  if (form.type === 'file_archive') {
    // Архивация файлов установок: параметры отбора как на вкладке «Архив
    // файлов»; connection_id берется из самого задания
    return {
      older_than_months: Number(form.faMonths) || 0,
      keep_last: Number(form.faKeepLast) || 0,
      machine_name: form.faMachineName || '',
      machine_type: form.faMachineType || '',
      auto_create: form.faAutoCreate,
      stop_on_error: form.faStopOnError,
    };
  }
  return { sync_task_id: Number(form.syncTaskId) };
}

// Разбор textarea: по строке на таблицу; «источник|приемник» - пара для lot_rk
function parseTablesText(text) {
  return String(text || '')
    .split(/[\n;]+/)
    .map((line) => line.trim())
    .filter(Boolean)
    .map((line) => {
      const parts = line.split('|').map((part) => part.trim());
      return parts.length > 1 && parts[0] && parts[1]
        ? { source: parts[0], target: parts[1] }
        : line;
    });
}

function buildScheduleValue(form) {
  if (form.scheduleType === 'once') return fromLocalInputValue(form.onceValue);
  if (form.scheduleType === 'cron') return form.cronValue.trim();
  return String(Math.max(1, Math.floor(Number(form.intervalSeconds) || 0)));
}

function formFromJob(job) {
  const payload = job.payload || {};
  const form = { ...EMPTY_FORM };
  form.id = job.id;
  form.name = job.name;
  form.type = job.type;
  form.connectionId = job.connection_id != null ? String(job.connection_id) : '';
  form.sql = payload.sql || '';
  form.script = payload.script || '';
  form.confirmNoWhere = Boolean(payload.confirm_no_where);
  form.syncTaskId = payload.sync_task_id != null ? String(payload.sync_task_id) : '';
  if (job.type === 'cross_sync') {
    form.csSourceId = payload.source?.connection_id != null ? String(payload.source.connection_id) : '';
    form.csTargetId = payload.target?.connection_id != null ? String(payload.target.connection_id) : '';
    form.csSourceDb = payload.source?.database || '';
    form.csTargetDb = payload.target?.database || '';
    form.csMode = payload.mode || 'addrows';
    form.csStopOnError = Boolean(payload.stop_on_error);
    form.csBatchSize = payload.batch_size || 2000;
    form.csTables = (payload.tables || [])
      .map((item) =>
        item && typeof item === 'object'
          ? String(item.source || '') + '|' + String(item.target || '')
          : String(item)
      )
      .join('\n');
  }
  if (job.type === 'file_archive') {
    form.faMonths = payload.older_than_months != null ? payload.older_than_months : 12;
    form.faKeepLast = payload.keep_last != null ? payload.keep_last : 500;
    form.faMachineName = payload.machine_name || '';
    form.faMachineType = payload.machine_type || '';
    form.faStopOnError = Boolean(payload.stop_on_error);
    form.faAutoCreate = Boolean(payload.auto_create);
  }
  form.scheduleType = job.schedule_type;
  if (job.schedule_type === 'once') form.onceValue = toLocalInputValue(job.schedule_value);
  if (job.schedule_type === 'cron') form.cronValue = job.schedule_value;
  if (job.schedule_type === 'interval') form.intervalSeconds = Number(job.schedule_value) || 60;
  form.enabled = job.enabled;
  return form;
}

// Страница заданий планировщика: список, создание, редактирование (P5.6),
// журнал запусков, ручной запуск и переключение заданий (P5.7),
// список ближайших запусков (P5.8), уведомления по WebSocket (P5.9).
export default function Jobs() {
  const [jobs, setJobs] = useState([]);
  const [connections, setConnections] = useState([]);
  const [runs, setRuns] = useState([]);
  const [runsFilter, setRunsFilter] = useState('');
  const [nextRuns, setNextRuns] = useState([]);
  const [error, setError] = useState(null);
  const [statusMsg, setStatusMsg] = useState(null);
  const [showForm, setShowForm] = useState(false);
  const [form, setForm] = useState(EMPTY_FORM);
  const [busy, setBusy] = useState(false);

  const loadJobs = useCallback(async () => {
    try {
      setJobs(await fetchJobs());
    } catch (err) {
      setError(err.message || 'Не удалось загрузить задания');
    }
  }, []);

  const loadRuns = useCallback(async (jobId) => {
    try {
      setRuns(await fetchJobRuns(jobId));
    } catch (err) {
      setError(err.message || 'Не удалось загрузить журнал запусков');
    }
  }, []);

  const loadNextRuns = useCallback(async () => {
    try {
      setNextRuns(await fetchNextRuns());
    } catch (err) {
      setError(err.message || 'Не удалось загрузить ближайшие запуски');
    }
  }, []);

  useEffect(() => {
    loadJobs();
    loadRuns();
    loadNextRuns();
    fetchConnections()
      .then(setConnections)
      .catch(() => {});
  }, [loadJobs, loadRuns, loadNextRuns]);

  // Уведомления о заданиях по WebSocket: обновляем список, журнал и ближайшие запуски (P5.9)
  useEffect(() => {
    const unsubscribe = wsConnection.subscribeMessages((event) => {
      if (!event || (event.type !== 'job_started' && event.type !== 'job_finished')) {
        return;
      }
      if (event.type === 'job_finished' && event.status === 'error') {
        setError(
          'Задание "' +
            (event.job_name || '') +
            '" завершилось ошибкой: ' +
            (event.message || 'нет описания')
        );
        setStatusMsg(null);
      } else {
        setError(null);
        setStatusMsg(jobEventText(event));
      }
      loadJobs();
      loadRuns(runsFilter || undefined);
      loadNextRuns();
    });
    return () => {
      unsubscribe();
    };
  }, [loadJobs, loadRuns, loadNextRuns, runsFilter]);

  const selectedKind = useMemo(() => {
    const conn = connections.find((item) => String(item.id) === String(form.connectionId));
    return conn ? conn.kind : undefined;
  }, [connections, form.connectionId]);

  function openCreate() {
    setForm({ ...EMPTY_FORM });
    setError(null);
    setStatusMsg(null);
    setShowForm(true);
  }

  function openEdit(job) {
    setForm(formFromJob(job));
    setError(null);
    setStatusMsg(null);
    setShowForm(true);
  }

  function closeForm() {
    setShowForm(false);
  }

  function patchForm(patch) {
    setForm((prev) => ({ ...prev, ...patch }));
  }

  async function handleSubmit(event) {
    event.preventDefault();
    const validationError = validateForm(form);
    if (validationError) {
      setError(validationError);
      return;
    }
    setBusy(true);
    setError(null);
    setStatusMsg(null);
    const body = {
      name: form.name.trim(),
      type: form.type,
      connection_id:
        (form.type === 'sync' || form.type === 'cross_sync') && !form.connectionId
          ? null
          : Number(form.connectionId),
      payload: buildPayload(form),
      schedule_type: form.scheduleType,
      schedule_value: buildScheduleValue(form),
      enabled: form.enabled,
    };
    try {
      if (form.id) {
        await updateJob(form.id, body);
        setStatusMsg('Задание "' + body.name + '" обновлено');
      } else {
        await createJob(body);
        setStatusMsg('Задание "' + body.name + '" создано');
      }
      setShowForm(false);
      await loadJobs();
      await loadNextRuns();
    } catch (err) {
      setError(err.message || 'Не удалось сохранить задание');
    } finally {
      setBusy(false);
    }
  }

  async function handleDelete(job) {
    if (!window.confirm('Удалить задание "' + job.name + '"? Журнал запусков будет удален.')) {
      return;
    }
    setBusy(true);
    setError(null);
    setStatusMsg(null);
    try {
      await deleteJob(job.id);
      setStatusMsg('Задание "' + job.name + '" удалено');
      await Promise.all([loadJobs(), loadRuns(runsFilter || undefined), loadNextRuns()]);
    } catch (err) {
      setError(err.message || 'Не удалось удалить задание');
    } finally {
      setBusy(false);
    }
  }

  async function handleToggleEnabled(job) {
    setBusy(true);
    setError(null);
    setStatusMsg(null);
    try {
      await setJobEnabled(job.id, !job.enabled);
      setStatusMsg('Задание "' + job.name + '" ' + (job.enabled ? 'выключено' : 'включено'));
      await loadJobs();
      await loadNextRuns();
    } catch (err) {
      setError(err.message || 'Не удалось изменить состояние задания');
    } finally {
      setBusy(false);
    }
  }

  async function handleRunNow(job) {
    setBusy(true);
    setError(null);
    setStatusMsg(null);
    try {
      const run = await runJobNow(job.id);
      setStatusMsg('Задание "' + job.name + '" запущено вручную (запуск #' + run.run_id + ')');
      await loadRuns(runsFilter || undefined);
      await loadNextRuns();
    } catch (err) {
      setError(err.message || 'Не удалось запустить задание');
    } finally {
      setBusy(false);
    }
  }

  function handleRunsFilterChange(value) {
    setRunsFilter(value);
    loadRuns(value || undefined);
  }

  return (
    <div className="d-flex flex-column gap-3">
      <div className="d-flex justify-content-between align-items-center">
        <h1 className="h4 mb-0">Задания планировщика</h1>
        <button type="button" className="btn btn-sm btn-primary" onClick={openCreate}>
          Создать задание
        </button>
      </div>

      {error && <div className="alert alert-danger py-2 mb-0">{error}</div>}
      {statusMsg && <div className="alert alert-success py-2 mb-0">{statusMsg}</div>}

      <div className="card">
        <div className="card-header fw-semibold">Список заданий</div>
        <div className="card-body p-0">
          {jobs.length === 0 ? (
            <div className="p-3 text-muted">Заданий пока нет. Создайте первое задание.</div>
          ) : (
            <table className="table table-sm table-hover align-middle mb-0">
              <thead>
                <tr>
                  <th>Название</th>
                  <th>Тип</th>
                  <th>Подключение</th>
                  <th>Расписание</th>
                  <th>Следующий запуск</th>
                  <th>Включено</th>
                  <th className="text-end">Действия</th>
                </tr>
              </thead>
              <tbody>
                {jobs.map((job) => (
                  <tr key={job.id}>
                    <td className="fw-semibold">{job.name}</td>
                    <td>{TYPE_LABELS[job.type] || job.type}</td>
                    <td>{job.connection_name || '—'}</td>
                    <td className="text-nowrap">{scheduleText(job)}</td>
                    <td className="text-nowrap">{formatDateTime(job.next_run)}</td>
                    <td>
                      <div className="form-check form-switch">
                        <input
                          className="form-check-input"
                          type="checkbox"
                          role="switch"
                          checked={job.enabled}
                          disabled={busy}
                          onChange={() => handleToggleEnabled(job)}
                          title={job.enabled ? 'Выключить задание' : 'Включить задание'}
                        />
                      </div>
                    </td>
                    <td className="text-end text-nowrap">
                      <button
                        type="button"
                        className="btn btn-sm btn-outline-primary me-1"
                        disabled={busy}
                        title="Запустить задание сейчас"
                        onClick={() => handleRunNow(job)}
                      >
                        Запустить
                      </button>
                      <button
                        type="button"
                        className="btn btn-sm btn-outline-secondary me-1"
                        onClick={() => openEdit(job)}
                      >
                        Изменить
                      </button>
                      <button
                        type="button"
                        className="btn btn-sm btn-outline-danger"
                        disabled={busy}
                        onClick={() => handleDelete(job)}
                      >
                        Удалить
                      </button>
                    </td>
                  </tr>
                ))}
              </tbody>
            </table>
          )}
        </div>
      </div>

      <div className="card">
        <div className="card-header fw-semibold">Ближайшие запуски</div>
        <div className="card-body p-0">
          {nextRuns.length === 0 ? (
            <div className="p-3 text-muted">
              Включенных заданий с расписанием нет.
            </div>
          ) : (
            <table className="table table-sm table-hover align-middle mb-0">
              <thead>
                <tr>
                  <th>Время</th>
                  <th>Задание</th>
                  <th>Тип</th>
                  <th>Расписание</th>
                </tr>
              </thead>
              <tbody>
                {nextRuns.map((item) => (
                  <tr key={item.job_id}>
                    <td className="text-nowrap">{formatDateTime(item.next_run)}</td>
                    <td className="fw-semibold">{item.job_name}</td>
                    <td>{TYPE_LABELS[item.type] || item.type}</td>
                    <td className="text-nowrap">{scheduleText(item)}</td>
                  </tr>
                ))}
              </tbody>
            </table>
          )}
        </div>
      </div>

      <div className="card">
        <div className="card-header d-flex justify-content-between align-items-center gap-2 fw-semibold">
          <span>Журнал запусков</span>
          <div className="d-flex align-items-center gap-2">
            <select
              className="form-select form-select-sm w-auto"
              value={runsFilter}
              onChange={(e) => handleRunsFilterChange(e.target.value)}
            >
              <option value="">Все задания</option>
              {jobs.map((job) => (
                <option key={job.id} value={job.id}>
                  {job.name}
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
          </div>
        </div>
        <div className="card-body p-0">
          {runs.length === 0 ? (
            <div className="p-3 text-muted">Запусков пока нет.</div>
          ) : (
            <table className="table table-sm table-hover align-middle mb-0">
              <thead>
                <tr>
                  <th>Задание</th>
                  <th>Начало</th>
                  <th>Конец</th>
                  <th>Статус</th>
                  <th>Длительность</th>
                  <th>Статистика</th>
                  <th>Сообщение</th>
                </tr>
              </thead>
              <tbody>
                {runs.map((run) => (
                  <tr key={run.id}>
                    <td className="fw-semibold">{run.job_name}</td>
                    <td className="text-nowrap">{formatDateTime(run.started_at)}</td>
                    <td className="text-nowrap">{formatDateTime(run.finished_at)}</td>
                    <td>{runStatusBadge(run)}</td>
                    <td className="text-nowrap">{formatDuration(run.duration_ms)}</td>
                    <td className="text-nowrap">{runStatsText(run) || '—'}</td>
                    <td className="small text-muted">{run.message || '—'}</td>
                  </tr>
                ))}
              </tbody>
            </table>
          )}
        </div>
      </div>

      {showForm && (
        <div className="modal d-block" style={{ backgroundColor: 'rgba(0,0,0,0.5)' }} tabIndex={-1}>
          <div className="modal-dialog modal-lg modal-dialog-scrollable">
            <div className="modal-content">
              <form onSubmit={handleSubmit}>
                <div className="modal-header">
                  <h5 className="modal-title">
                    {form.id ? 'Изменение задания' : 'Новое задание'}
                  </h5>
                  <button type="button" className="btn-close" onClick={closeForm} />
                </div>
                <div className="modal-body d-flex flex-column gap-3">
                  <div className="row g-3">
                    <div className="col-md-6">
                      <label className="form-label">Название</label>
                      <input
                        className="form-control form-control-sm"
                        value={form.name}
                        onChange={(e) => patchForm({ name: e.target.value })}
                        placeholder="Например: ночная очистка журнала"
                        required
                      />
                    </div>
                    <div className="col-md-3">
                      <label className="form-label">Тип</label>
                      <select
                        className="form-select form-select-sm"
                        value={form.type}
                        onChange={(e) => patchForm({ type: e.target.value })}
                      >
                        <option value="query">Запрос</option>
                        <option value="script">Сценарий</option>
                        <option value="sync">Синхронизация</option>
                        <option value="cross_sync">Перекрестная (MSSQL ↔ MySQL)</option>
                        <option value="file_archive">Архивация файлов установок</option>
                      </select>
                    </div>
                    <div className="col-md-3">
                      <label className="form-label">Включено</label>
                      <div className="form-check form-switch mt-1">
                        <input
                          className="form-check-input"
                          type="checkbox"
                          role="switch"
                          id="job-enabled"
                          checked={form.enabled}
                          onChange={(e) => patchForm({ enabled: e.target.checked })}
                        />
                        <label className="form-check-label" htmlFor="job-enabled">
                          {form.enabled ? 'да' : 'нет'}
                        </label>
                      </div>
                    </div>
                  </div>

                  <div>
                    <label className="form-label">
                      Подключение{form.type === 'sync' || form.type === 'cross_sync' ? ' (не требуется)' : ''}
                    </label>
                    <select
                      className="form-select form-select-sm"
                      value={form.connectionId}
                      onChange={(e) => patchForm({ connectionId: e.target.value })}
                    >
                      <option value="">-- выберите подключение --</option>
                      {connections.map((conn) => (
                        <option key={conn.id} value={conn.id}>
                          {conn.name} ({conn.kind})
                        </option>
                      ))}
                    </select>
                    {form.type !== 'sync' && form.type !== 'cross_sync' && (
                      <div className="form-text">
                        Подключение, на котором выполняется запрос или сценарий.
                      </div>
                    )}
                  </div>

                  {form.type === 'cross_sync' && (
                    <div className="border rounded p-2 d-flex flex-column gap-2">
                      <div className="fw-semibold small">Перекрестная синхронизация MSSQL ↔ MySQL (Этап 14)</div>
                      <div className="row g-2">
                        <div className="col-md-6">
                          <label className="form-label form-label-sm mb-1">Источник (MSSQL или MySQL)</label>
                          <select
                            className="form-select form-select-sm"
                            value={form.csSourceId}
                            onChange={(e) => patchForm({ csSourceId: e.target.value })}
                          >
                            <option value="">— выберите —</option>
                            {connections
                              .filter((c) => c.kind === 'mssql' || c.kind === 'mysql')
                              .map((c) => (
                                <option key={c.id} value={c.id}>
                                  {c.name} ({c.kind.toUpperCase()})
                                </option>
                              ))}
                          </select>
                        </div>
                        <div className="col-md-6">
                          <label className="form-label form-label-sm mb-1">Приемник (MSSQL или MySQL)</label>
                          <select
                            className="form-select form-select-sm"
                            value={form.csTargetId}
                            onChange={(e) => patchForm({ csTargetId: e.target.value })}
                          >
                            <option value="">— выберите —</option>
                            {connections
                              .filter((c) => c.kind === 'mssql' || c.kind === 'mysql')
                              .map((c) => (
                                <option key={c.id} value={c.id}>
                                  {c.name} ({c.kind.toUpperCase()})
                                </option>
                              ))}
                          </select>
                        </div>
                      </div>
                      <div>
                        <label className="form-label form-label-sm mb-1">
                          Таблицы (по одной в строке; «LotRK|ИзвещенияЗаказыНомераИзделий» — пара для lot_rk)
                        </label>
                        <textarea
                          className="form-control form-control-sm font-monospace"
                          rows={4}
                          value={form.csTables}
                          onChange={(e) => patchForm({ csTables: e.target.value })}
                          placeholder={'items\norders\nLotRK|ИзвещенияЗаказыНомераИзделий'}
                        />
                      </div>
                      <div className="row g-2 align-items-end">
                        <div className="col-md-4">
                          <label className="form-label form-label-sm mb-1">Режим</label>
                          <select
                            className="form-select form-select-sm"
                            value={form.csMode}
                            onChange={(e) => patchForm({ csMode: e.target.value })}
                          >
                            <option value="addrows">addrows — дозаливка новых строк</option>
                            <option value="full">full — полная перезаливка</option>
                            <option value="upsert">upsert — по ключу</option>
                            <option value="lot_rk">lot_rk — только для пары LotRK</option>
                          </select>
                        </div>
                        <div className="col-md-3">
                          <label className="form-label form-label-sm mb-1">Пакет строк</label>
                          <input
                            className="form-control form-control-sm"
                            type="number"
                            min="1"
                            max="20000"
                            value={form.csBatchSize}
                            onChange={(e) => patchForm({ csBatchSize: e.target.value })}
                          />
                        </div>
                        <div className="col-md-5">
                          <div className="form-check mb-0">
                            <input
                              className="form-check-input"
                              type="checkbox"
                              id="cs-stop-on-error"
                              checked={form.csStopOnError}
                              onChange={(e) => patchForm({ csStopOnError: e.target.checked })}
                            />
                            <label className="form-check-label small" htmlFor="cs-stop-on-error">
                              Остановить при ошибке
                            </label>
                          </div>
                        </div>
                      </div>
                      <div className="form-text">
                        Прогон каждой таблицы пишет отдельную запись журнала cross_sync_runs;
                        живой лог и остановка — на вкладке «MSSQL ↔ MySQL».
                      </div>
                    </div>
                  )}

                  {form.type === 'file_archive' && (
                    <div className="border rounded p-2 d-flex flex-column gap-2">
                      <div className="fw-semibold small">
                        Архивация файлов установок (Transat_Archive)
                      </div>
                      <div className="row g-2">
                        <div className="col-md-3">
                          <label className="form-label form-label-sm mb-1">Старше, месяцев</label>
                          <input
                            className="form-control form-control-sm"
                            type="number"
                            min="0"
                            max="1200"
                            value={form.faMonths}
                            onChange={(e) => patchForm({ faMonths: e.target.value })}
                          />
                        </div>
                        <div className="col-md-3">
                          <label className="form-label form-label-sm mb-1">Оставить свежих файлов</label>
                          <input
                            className="form-control form-control-sm"
                            type="number"
                            min="0"
                            value={form.faKeepLast}
                            onChange={(e) => patchForm({ faKeepLast: e.target.value })}
                          />
                        </div>
                        <div className="col-md-3">
                          <label className="form-label form-label-sm mb-1">Установка</label>
                          <input
                            className="form-control form-control-sm"
                            value={form.faMachineName}
                            onChange={(e) => patchForm({ faMachineName: e.target.value })}
                            placeholder="пусто - все"
                          />
                        </div>
                        <div className="col-md-3">
                          <label className="form-label form-label-sm mb-1">Тип установки</label>
                          <input
                            className="form-control form-control-sm"
                            value={form.faMachineType}
                            onChange={(e) => patchForm({ faMachineType: e.target.value })}
                            placeholder="пусто - все"
                          />
                        </div>
                      </div>
                      <div className="row g-2">
                        <div className="col-md-6">
                          <div className="form-check mb-0">
                            <input
                              className="form-check-input"
                              type="checkbox"
                              id="fa-stop-on-error"
                              checked={form.faStopOnError}
                              onChange={(e) => patchForm({ faStopOnError: e.target.checked })}
                            />
                            <label className="form-check-label small" htmlFor="fa-stop-on-error">
                              Остановить при ошибке файла
                            </label>
                          </div>
                        </div>
                        <div className="col-md-6">
                          <div className="form-check mb-0">
                            <input
                              className="form-check-input"
                              type="checkbox"
                              id="fa-auto-create"
                              checked={form.faAutoCreate}
                              onChange={(e) => patchForm({ faAutoCreate: e.target.checked })}
                            />
                            <label className="form-check-label small" htmlFor="fa-auto-create">
                              Создавать недостающие таблицы _archive
                            </label>
                          </div>
                        </div>
                      </div>
                      <div className="form-text">
                        Отправляет в архив файлы установок выбранного подключения: строки данных
                        переезжают в &lt;таблица&gt;_archive, флаг Archive = 1. Управление и
                        предпросмотр - на вкладке «Архив файлов».
                      </div>
                    </div>
                  )}

                  {form.type === 'sync' ? (
                    <div>
                      <label className="form-label">Идентификатор задачи синхронизации</label>
                      <input
                        className="form-control form-control-sm"
                        type="number"
                        min="1"
                        value={form.syncTaskId}
                        onChange={(e) => patchForm({ syncTaskId: e.target.value })}
                        placeholder="sync_task_id со страницы Синхронизации"
                      />
                      <div className="form-text">
                        Задачи синхронизации создаются на странице «Синхронизации»; идентификатор
                        указан в списке задач. Проще всего задать расписание прямо в мастере
                        синхронизации - он создаст это задание автоматически.
                      </div>
                    </div>
                  ) : (
                    <div>
                      <label className="form-label">
                        {form.type === 'query' ? 'SQL-запрос' : 'SQL-сценарий (операторы через ; и GO)'}
                      </label>
                      <SqlEditor
                        value={form.type === 'query' ? form.sql : form.script}
                        onChange={(text) =>
                          patchForm(form.type === 'query' ? { sql: text } : { script: text })
                        }
                        kind={selectedKind}
                        schema={{}}
                      />
                      <div className="form-text">
                        Запрос выполняется от имени сервера; укажите полное имя таблицы при
                        необходимости.
                      </div>
                      <div className="form-check form-check-sm mt-2">
                        <input
                          className="form-check-input"
                          type="checkbox"
                          id="job-confirm-no-where"
                          checked={form.confirmNoWhere}
                          onChange={(e) => patchForm({ confirmNoWhere: e.target.checked })}
                        />
                        <label className="form-check-label" htmlFor="job-confirm-no-where">
                          Подтверждаю UPDATE/DELETE без WHERE (затронуты все строки таблицы)
                        </label>
                      </div>
                    </div>
                  )}

                  <div className="row g-3 align-items-end">
                    <div className="col-md-4">
                      <label className="form-label">Тип расписания</label>
                      <select
                        className="form-select form-select-sm"
                        value={form.scheduleType}
                        onChange={(e) => patchForm({ scheduleType: e.target.value })}
                      >
                        <option value="once">Однократно</option>
                        <option value="cron">Cron-выражение</option>
                        <option value="interval">Интервал</option>
                      </select>
                    </div>
                    <div className="col-md-8">
                      {form.scheduleType === 'once' && (
                        <>
                          <label className="form-label">Дата и время запуска</label>
                          <input
                            className="form-control form-control-sm"
                            type="datetime-local"
                            value={form.onceValue}
                            onChange={(e) => patchForm({ onceValue: e.target.value })}
                            required
                          />
                        </>
                      )}
                      {form.scheduleType === 'cron' && (
                        <>
                          <label className="form-label">Cron-выражение (минута час день месяц день недели)</label>
                          <input
                            className="form-control form-control-sm font-monospace"
                            value={form.cronValue}
                            onChange={(e) => patchForm({ cronValue: e.target.value })}
                            placeholder="0 3 * * *"
                            required
                          />
                          <div className="form-text">Например: 0 3 * * * - каждый день в 03:00.</div>
                        </>
                      )}
                      {form.scheduleType === 'interval' && (
                        <>
                          <label className="form-label">Интервал, секунд</label>
                          <input
                            className="form-control form-control-sm"
                            type="number"
                            min="1"
                            value={form.intervalSeconds}
                            onChange={(e) => patchForm({ intervalSeconds: e.target.value })}
                            required
                          />
                          <div className="form-text">
                            3600 - раз в час, 86400 - раз в сутки.
                          </div>
                        </>
                      )}
                    </div>
                  </div>
                </div>
                <div className="modal-footer">
                  <button type="button" className="btn btn-sm btn-secondary" onClick={closeForm}>
                    Отмена
                  </button>
                  <button type="submit" className="btn btn-sm btn-primary" disabled={busy}>
                    {busy ? 'Сохранение...' : 'Сохранить'}
                  </button>
                </div>
              </form>
            </div>
          </div>
        </div>
      )}
    </div>
  );
}

function validateForm(form) {
  if (!form.name.trim()) return 'Укажите название задания';
  if (form.type !== 'sync' && form.type !== 'cross_sync' && !form.connectionId) {
    return 'Выберите подключение';
  }
  if (form.type === 'query' && !form.sql.trim()) return 'Введите текст SQL-запроса';
  if (form.type === 'script' && !form.script.trim()) return 'Введите текст сценария';
  if (form.type === 'file_archive' && !Number(form.faMonths) && !Number(form.faKeepLast)) {
    return 'Задайте «старше, месяцев» или «оставить свежих»: без ограничений задание заархивирует все файлы';
  }
  if (form.type === 'sync' && !(Number(form.syncTaskId) > 0)) {
    return 'Укажите идентификатор задачи синхронизации';
  }
  if (form.type === 'cross_sync') {
    if (!(Number(form.csSourceId) > 0) || !(Number(form.csTargetId) > 0)) {
      return 'Выберите источник и приемник перекрестной синхронизации';
    }
    if (!parseTablesText(form.csTables).length) {
      return 'Укажите хотя бы одну таблицу (по одной в строке)';
    }
    if (form.csMode === 'lot_rk') {
      const ok = parseTablesText(form.csTables).some((item) => {
        const pair = typeof item === 'object' ? [item.source, item.target] : [item];
        return pair.some((name) => String(name || '').trim().toLowerCase() === 'lotrk');
      });
      if (!ok) {
        return 'Режим lot_rk доступен только для пары LotRK ↔ ИзвещенияЗаказыНомераИзделий';
      }
    }
  }
  if (form.scheduleType === 'once') {
    if (!form.onceValue) return 'Укажите дату и время запуска';
    const moment = new Date(form.onceValue);
    if (Number.isNaN(moment.getTime())) return 'Некорректная дата запуска';
  }
  if (form.scheduleType === 'cron' && !form.cronValue.trim()) return 'Введите cron-выражение';
  if (form.scheduleType === 'interval' && !(Number(form.intervalSeconds) >= 1)) {
    return 'Интервал должен быть не меньше 1 секунды';
  }
  return null;
}
