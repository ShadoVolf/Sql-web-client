import { useCallback, useEffect, useMemo, useRef, useState } from 'react';
import { useSearchParams } from 'react-router-dom';

import { connection } from '../api/ws.js';
import {
  clearLiveLogRun,
  clearSyncRuns,
  fetchLiveLogEntries,
  fetchLiveLogRuns,
  fetchSyncRun,
  fetchSyncTasks,
  stopSyncRun,
} from '../api/sync.js';

const POLL_INTERVAL_MS = 1000;
const RUNS_REFRESH_MS = 3000;
const MAX_LINES_IN_VIEW = 2000;

const LEVEL_CLASSES = {
  info: 'text-body',
  warning: 'text-warning-emphasis',
  error: 'text-danger fw-semibold',
  debug: 'text-secondary',
};

const LEVEL_BADGES = {
  info: 'text-bg-secondary',
  warning: 'text-bg-warning',
  error: 'text-bg-danger',
  debug: 'text-bg-light border',
};

const STATUS_BADGES = {
  running: 'text-bg-primary',
  ok: 'text-bg-success',
  error: 'text-bg-danger',
  dry_run: 'text-bg-info',
  stopped: 'text-bg-warning',
};

// Статусная точка задачи в под-вкладке: активный прогон мигает.
function TaskStatusDot({ status }) {
  const cls =
    status === 'running'
      ? 'bg-primary'
      : status === 'error'
        ? 'bg-danger'
        : status === 'dry_run'
          ? 'bg-info'
          : status === 'ok'
            ? 'bg-success'
            : 'bg-secondary';
  return (
    <span
      className={`d-inline-block rounded-circle me-1 ${cls}`}
      style={{ width: 9, height: 9, opacity: status === 'running' ? 1 : 0.75 }}
      title={status || 'нет прогонов'}
    />
  );
}

// Вкладка «Лог синхронизации»: живой поток строк по каждой задаче (под-вкладки).
// Строки доставляются по WebSocket (sync_log) + инкрементальный REST-догруз
// (after_seq) - работает и после обрыва соединения, и для истории прогона.
export default function SyncLogs() {
  const [searchParams, setSearchParams] = useSearchParams();
  const [runs, setRuns] = useState([]);
  const [tasks, setTasks] = useState([]);
  const [activeTaskId, setActiveTaskId] = useState(
    searchParams.get('task') ? Number(searchParams.get('task')) : null
  );
  const [runByTask, setRunByTask] = useState({}); // taskId -> runId (выбранный прогон)
  const [entriesByRun, setEntriesByRun] = useState({}); // runId -> [{seq, ts, level, message, phase}]
  const [summaryByRun, setSummaryByRun] = useState({});
  const [levels, setLevels] = useState({ info: true, warning: true, error: true, debug: false });
  const [search, setSearch] = useState('');
  const [autoScroll, setAutoScroll] = useState(true);
  const [liveEnabled, setLiveEnabled] = useState(true);
  const [error, setError] = useState(null);
  const [info, setInfo] = useState(null);
  const [busy, setBusy] = useState(false);

  const scrollRef = useRef(null);
  const lastSeqRef = useRef({}); // runId -> последний загруженный seq
  const wsQueueRef = useRef([]); // runId, требующие немедленной догрузки

  // ---------- загрузка данных ----------

  const loadRuns = useCallback(async () => {
    try {
      const data = await fetchLiveLogRuns();
      setRuns(data.items || []);
    } catch {
      // молча: вкладка обновится на следующем тике
    }
  }, []);

  useEffect(() => {
    fetchSyncTasks()
      .then(setTasks)
      .catch(() => {});
    loadRuns();
    const t = setInterval(loadRuns, RUNS_REFRESH_MS);
    return () => clearInterval(t);
  }, [loadRuns]);

  // Выбранный прогон активной задачи: последний активный, иначе самый свежий
  const activeTaskRuns = useMemo(
    () =>
      activeTaskId == null
        ? []
        : runs.filter((run) => run.sync_task_id === activeTaskId),
    [runs, activeTaskId]
  );
  const activeRunId = activeTaskId == null ? null : runByTask[activeTaskId] || activeTaskRuns[0]?.run_id || null;
  const activeRun = activeTaskRuns.find((run) => run.run_id === activeRunId) || null;

  // История выбранного прогона из журнала (если буфер живого лога уже очищен)
  useEffect(() => {
    if (activeRunId == null) return;
    let cancelled = false;
    (async () => {
      try {
        const summary = await fetchSyncRun(activeRunId);
        if (!cancelled) {
          setSummaryByRun((prev) => ({
            ...prev,
            [activeRunId]: { ...prev[activeRunId], ...summary, from_history: true },
          }));
        }
      } catch {
        // прогона нет в журнале - берем только сводку буфера
      }
    })();
    return () => {
      cancelled = true;
    };
  }, [activeRunId]);

  // Инкрементальная догрузка строк выбранного прогона
  const pollEntries = useCallback(async (runId, force = false) => {
    if (runId == null) return;
    if (!force && !liveEnabled) return;
    try {
      const after = lastSeqRef.current[runId] || 0;
      const data = await fetchLiveLogEntries(runId, { afterSeq: after });
      lastSeqRef.current[runId] = data.summary?.last_seq ?? after;
      setSummaryByRun((prev) => ({
        ...prev,
        [runId]: { ...prev[runId], ...data.summary },
      }));
      if (data.items.length) {
        setEntriesByRun((prev) => {
          const existing = prev[runId] || [];
          const seen = new Set(existing.map((e) => e.seq));
          const fresh = data.items.filter((e) => !seen.has(e.seq));
          if (!fresh.length) return prev;
          const merged = [...existing, ...fresh].slice(-4000);
          return { ...prev, [runId]: merged };
        });
      }
    } catch (err) {
      if (err?.response?.status === 404) {
        // буфер очищен/перезапуск: сброс локальной истории этого прогона
        lastSeqRef.current[runId] = 0;
        setEntriesByRun((prev) => ({ ...prev, [runId]: [] }));
      }
    }
  }, [liveEnabled]);

  // Опрос выбранного прогона + немедленная догрузка по событиям WS
  useEffect(() => {
    if (activeRunId == null) return;
    pollEntries(activeRunId, true);
    const timer = setInterval(() => pollEntries(activeRunId), POLL_INTERVAL_MS);
    return () => clearInterval(timer);
  }, [activeRunId, pollEntries]);

  // WebSocket: события sync_log/sync_started/sync_finished мгновенно дергают догрузку
  useEffect(() => {
    const unsubscribe = connection.subscribeMessages((event) => {
      const type = event?.type;
      if (!type || !String(type).startsWith('sync_')) return;
      loadRuns();
      if (event.sync_run_id != null) {
        wsQueueRef.current.push(event.sync_run_id);
        if (event.sync_run_id === activeRunId && !liveEnabled) return;
        pollEntries(event.sync_run_id);
      }
    });
    return unsubscribe;
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [activeRunId, loadRuns, pollEntries, liveEnabled]);

  // Автопрокрутка к низу
  useEffect(() => {
    if (autoScroll && scrollRef.current) {
      scrollRef.current.scrollTop = scrollRef.current.scrollHeight;
    }
  }, [entriesByRun, autoScroll]);

  // ---------- производные данные ----------

  const taskNameById = useMemo(() => {
    const map = {};
    tasks.forEach((task) => {
      map[task.id] = task.name;
    });
    return map;
  }, [tasks]);

  // Под-вкладки: задачи из списка задач + задачи, найденные в живом буфере
  const tabTaskIds = useMemo(() => {
    const ids = new Set(runs.map((run) => run.sync_task_id));
    tasks.forEach((task) => ids.add(task.id));
    return [...ids].sort((a, b) => a - b);
  }, [runs, tasks]);

  const taskStatus = useMemo(() => {
    const map = {};
    runs.forEach((run) => {
      const prev = map[run.sync_task_id];
      // приоритет: running > error > dry_run > ok > прочее
      const rank = { running: 4, error: 3, dry_run: 2, ok: 1 };
      if (!prev || (rank[run.status] || 0) > (rank[prev] || 0)) {
        map[run.sync_task_id] = run.status;
      }
    });
    return map;
  }, [runs]);

  const entries = activeRunId == null ? [] : entriesByRun[activeRunId] || [];
  const summary = activeRunId == null ? null : summaryByRun[activeRunId] || null;

  const visibleEntries = useMemo(() => {
    const query = search.trim().toLowerCase();
    return entries
      .filter((entry) => levels[entry.level] !== false)
      .filter((entry) =>
        query
          ? (entry.message || '').toLowerCase().includes(query) ||
            (entry.phase || '').toLowerCase().includes(query)
          : true
      )
      .slice(-MAX_LINES_IN_VIEW);
  }, [entries, levels, search]);

  const counters = useMemo(() => {
    const stats = summary?.stats || {};
    return [
      { label: 'обработано', value: stats.processed ?? 0 },
      { label: 'вставлено', value: stats.inserted ?? 0 },
      { label: 'обновлено', value: stats.updated ?? 0 },
      { label: 'удалено', value: stats.deleted ?? 0 },
      { label: 'без изм.', value: stats.unchanged ?? 0 },
      { label: 'ошибок', value: stats.failed ?? 0 },
    ];
  }, [summary]);

  // ---------- действия ----------

  function selectTask(taskId) {
    setActiveTaskId(taskId);
    setEntriesByRun((prev) => {
      const next = { ...prev };
      return next;
    });
    if (taskId == null) {
      setSearchParams({}, { replace: true });
    } else {
      setSearchParams({ task: String(taskId) }, { replace: true });
    }
  }

  async function handleClearRun() {
    if (activeRunId == null) return;
    setBusy(true);
    setError(null);
    try {
      await clearLiveLogRun(activeRunId);
      lastSeqRef.current[activeRunId] = 0;
      setEntriesByRun((prev) => ({ ...prev, [activeRunId]: [] }));
      await loadRuns();
    } catch (err) {
      setError(err.message || 'Не удалось очистить лог');
    } finally {
      setBusy(false);
    }
  }

  // Остановка прогона в процессе (Этап 12)
  async function handleStopRun() {
    if (activeRunId == null || activeTaskId == null) return;
    setBusy(true);
    setError(null);
    try {
      await stopSyncRun(activeRunId);
      // Статус остановки придет с событием sync_finished; уведомим сразу
      setSummaryByRun((prev) => ({
        ...prev,
        [activeRunId]: { ...prev[activeRunId], stop_requested: true },
      }));
    } catch (err) {
      setError(
        (err && (err.message || err.code)) || 'Не удалось отправить сигнал остановки'
      );
    } finally {
      setBusy(false);
    }
  }

  // Очистка журнала прогонов активной задачи (Этап 12): выполняющиеся прогоны сохраняются
  async function handleClearJournal() {
    if (activeTaskId == null) return;
    if (!window.confirm('Очистить журнал прогонов задачи (выполняющиеся прогоны сохранятся)?')) {
      return;
    }
    setBusy(true);
    setError(null);
    try {
      const result = await clearSyncRuns(activeTaskId);
      setInfo(`Журнал прогонов очищен: удалено прогонов ${result.runs ?? 0}`);
    } catch (err) {
      setError(err.message || 'Не удалось очистить журнал прогонов');
    } finally {
      setBusy(false);
    }
  }

  function handleDownload() {
    if (activeRunId == null) return;
    const lines = entries
      .map((entry) => `${entry.ts} [${String(entry.level).toUpperCase()}] ${entry.message}`)
      .join('\n');
    const header = `# Лог синхронизации: задача #${activeTaskId} ${taskNameById[activeTaskId] || ''}, прогон #${activeRunId}\n`;
    const blob = new Blob([header + lines + '\n'], { type: 'text/plain;charset=utf-8' });
    const url = URL.createObjectURL(blob);
    const link = document.createElement('a');
    link.href = url;
    link.download = `sync-log-task${activeTaskId}-run${activeRunId}.log`;
    link.click();
    URL.revokeObjectURL(url);
  }

  return (
    <div className="d-flex flex-column gap-3 h-100">
      <div className="d-flex justify-content-between align-items-center flex-wrap gap-2">
        <h1 className="h4 mb-0">Лог синхронизации (живой)</h1>
        <div className="d-flex align-items-center gap-3 flex-wrap">
          <div className="form-check form-switch mb-0">
            <input
              className="form-check-input"
              type="checkbox"
              role="switch"
              id="live-switch"
              checked={liveEnabled}
              onChange={(e) => setLiveEnabled(e.target.checked)}
            />
            <label className="form-check-label small" htmlFor="live-switch">
              Обновление в реальном времени
            </label>
          </div>
          <span className={`badge ${connection.isConnected() ? 'text-bg-success' : 'text-bg-secondary'}`}>
            WS
          </span>
        </div>
      </div>

      {error && <div className="alert alert-danger py-2 mb-0">{error}</div>}
      {info && <div className="alert alert-success py-2 mb-0">{info}</div>}

      {/* Под-вкладки на каждую задачу синхронизации */}
      <ul className="nav nav-tabs flex-nowrap overflow-auto">
        {tabTaskIds.length === 0 && (
          <li className="nav-item">
            <span className="nav-link active">Нет задач синхронизации</span>
          </li>
        )}
        {tabTaskIds.map((taskId) => {
          const status = taskStatus[taskId];
          const isActive = activeTaskId === taskId;
          const label = taskNameById[taskId] || `Задача #${taskId}`;
          const runCount = runs.filter((run) => run.sync_task_id === taskId).length;
          return (
            <li className="nav-item" key={taskId}>
              <button
                type="button"
                className={'nav-link' + (isActive ? ' active fw-semibold' : '')}
                onClick={() => selectTask(taskId)}
              >
                <TaskStatusDot status={status} />
                {label}
                {runCount > 0 && (
                  <span className="badge text-bg-light border ms-1">{runCount}</span>
                )}
              </button>
            </li>
          );
        })}
      </ul>

      {activeTaskId == null || tabTaskIds.length === 0 ? (
        <div className="alert alert-light border mb-0">
          Выберите задачу на под-вкладке выше. Живой лог наполняется во время выполнения
          синхронизации: строки появляются в реальном времени, история хранится в буфере сервера.
          Запустить синхронизацию можно на странице «Синхронизации».
        </div>
      ) : (
        <>
          {/* Панель состояния выбранного прогона */}
          <div className="d-flex flex-wrap align-items-center gap-2 border rounded p-2 bg-body-tertiary">
            <select
              className="form-select form-select-sm w-auto"
              value={activeRunId ?? ''}
              onChange={(e) => {
                const runId = Number(e.target.value);
                setRunByTask((prev) => ({ ...prev, [activeTaskId]: runId }));
              }}
            >
              {activeTaskRuns.map((run) => (
                <option key={run.run_id} value={run.run_id}>
                  Прогон #{run.run_id} · {run.dry_run ? 'пробный' : run.status} ·{' '}
                  {new Date(run.created_at).toLocaleString('ru-RU')}
                </option>
              ))}
            </select>
            {activeRun?.status && (
              <span className={`badge ${STATUS_BADGES[activeRun.status] || 'text-bg-secondary'}`}>
                {activeRun.status === 'running'
                  ? 'выполняется'
                  : activeRun.status === 'dry_run'
                    ? 'пробный прогон'
                    : activeRun.status === 'stopped'
                      ? 'остановлен'
                      : activeRun.status}
              </span>
            )}
            {activeRun?.status === 'running' && (
              <button
                type="button"
                className="btn btn-sm btn-outline-danger"
                disabled={busy || summary?.stop_requested}
                onClick={handleStopRun}
                title="Остановить прогон: движок завершит его между пакетами"
              >
                {summary?.stop_requested ? 'Остановка...' : 'Остановить'}
              </button>
            )}
            {counters.map((counter) => (
              <span
                key={counter.label}
                className={`badge ${counter.label === 'ошибок' && counter.value > 0 ? 'text-bg-danger' : 'text-bg-light border'}`}
              >
                {counter.label}: {counter.value}
              </span>
            ))}
            {summary?.from_history && (
              <span className="small text-muted">статус из журнала прогонов</span>
            )}
            <div className="ms-auto d-flex gap-2 flex-wrap">
              {activeTaskId != null && (
                <button
                  type="button"
                  className="btn btn-sm btn-outline-danger"
                  disabled={busy}
                  onClick={handleClearJournal}
                  title="Очистить журнал прогонов задачи (выполняющиеся прогоны сохранятся)"
                >
                  Очистить журнал
                </button>
              )}
              <button
                type="button"
                className="btn btn-sm btn-outline-secondary"
                disabled={busy}
                onClick={handleClearRun}
              >
                Очистить
              </button>
              <button
                type="button"
                className="btn btn-sm btn-outline-secondary"
                onClick={handleDownload}
              >
                Скачать .log
              </button>
            </div>
          </div>

          {/* Фильтры */}
          <div className="d-flex flex-wrap align-items-center gap-2">
            {['info', 'warning', 'error', 'debug'].map((level) => (
              <div className="form-check form-check-inline mb-0" key={level}>
                <input
                  className="form-check-input"
                  type="checkbox"
                  id={`level-${level}`}
                  checked={Boolean(levels[level])}
                  onChange={(e) => setLevels((prev) => ({ ...prev, [level]: e.target.checked }))}
                />
                <label className="form-check-label small" htmlFor={`level-${level}`}>
                  {level}
                </label>
              </div>
            ))}
            <input
              type="search"
              className="form-control form-control-sm w-auto"
              placeholder="Поиск по логу..."
              value={search}
              onChange={(e) => setSearch(e.target.value)}
            />
            <div className="form-check form-switch mb-0 ms-auto">
              <input
                className="form-check-input"
                type="checkbox"
                role="switch"
                id="autoscroll-switch"
                checked={autoScroll}
                onChange={(e) => setAutoScroll(e.target.checked)}
              />
              <label className="form-check-label small" htmlFor="autoscroll-switch">
                Автопрокрутка
              </label>
            </div>
          </div>

          {/* Поток строк лога */}
          <div
            ref={scrollRef}
            className="border rounded p-2 bg-body flex-grow-1 overflow-auto font-monospace"
            style={{ fontSize: '0.82rem', minHeight: 320, maxHeight: 'calc(100vh - 360px)' }}
          >
            {visibleEntries.length === 0 ? (
              <div className="text-muted small p-2">
                Строк пока нет. Запустите синхронизацию задачи на странице «Синхронизации» - процесс
                появится здесь построчно.
              </div>
            ) : (
              visibleEntries.map((entry) => (
                <div key={entry.seq} className="d-flex gap-2 align-items-baseline">
                  <span className="text-secondary text-nowrap" style={{ fontSize: '0.78rem' }}>
                    {entry.ts}
                  </span>
                  <span className={`badge ${LEVEL_BADGES[entry.level] || 'text-bg-secondary'}`}>
                    {entry.level}
                  </span>
                  <span className={LEVEL_CLASSES[entry.level] || ''}>
                    {entry.phase ? `[${entry.phase}] ` : ''}
                    {entry.message}
                  </span>
                </div>
              ))
            )}
          </div>
          <div className="small text-muted">
            Показано строк: {visibleEntries.length} из {entries.length}
            {entries.length > MAX_LINES_IN_VIEW && ' (в окне - последние)'} · буфер сервера:
            до 4000 строк на прогон
          </div>
        </>
      )}
    </div>
  );
}
