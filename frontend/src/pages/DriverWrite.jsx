import { useCallback, useEffect, useMemo, useRef, useState } from 'react';

import { connection as wsConnection } from '../api/ws.js';
import { fetchConnections, fetchConnectionTree } from '../api/queries.js';
import {
  clearDriverLiveLogRun,
  clearDriverLiveLogs,
  clearDriverRuns,
  deleteDriverRun,
  fetchDriverLiveLogEntries,
  fetchDriverLiveLogRuns,
  fetchDriverMachines,
  fetchDriverRuns,
  fetchDrivers,
  runDriverWrite,
  stopDriverRun,
} from '../api/driverWrite.js';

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
  stopped: 'text-bg-warning',
};

const SUBTABS = [
  { key: 'run', label: 'Запуск' },
  { key: 'log', label: 'Живой лог' },
  { key: 'journal', label: 'Журнал' },
];

// Человекочитаемые подписи ключей таблиц драйверов
const TABLE_LABELS = {
  data: 'Таблица данных',
  files: 'files (флаг WriteBD)',
  saunders: 'saunders (метаданные)',
  ms_files: 'MS_Files (zip копия)',
  run_files: 'Run_files (метаданные)',
  machines: 'machines (справочник установок)',
  crystal_data: 'crystal data',
  configuration: 'configuration',
  post_process_data: 'post process data',
  setup_data: 'setup data',
  setup_file_headers: 'setup file headers',
  temperature_table: 'temperature table',
};

function tableLabel(key) {
  if (TABLE_LABELS[key]) return `${TABLE_LABELS[key]} (${key})`;
  if (key.startsWith('runs_')) return `Runs_${key.slice(5).replace(/_/g, ' ')}`;
  return key;
}

function errorMessage(err, fallback) {
  return err?.response?.data?.error?.message || err?.message || fallback;
}

// Вкладка «Запись файлов»: драйверная запись файлов установок в MySQL по
// логике Main (KH7700 dbf, TTS100 mdt, W2200 mdb, Saunders mdb), имена
// таблиц по умолчанию с переопределением оператором, Machine/M_Type -
// установка оператора из справочника machines (Machine = machines.IP,
// M_Type = machines.M_Type), живой лог и журнал прогонов - оба с очисткой.
export default function DriverWrite() {
  const [subtab, setSubtab] = useState('run');

  // ---------- общие данные ----------
  const [drivers, setDrivers] = useState([]);
  const [connections, setConnections] = useState([]);
  const [error, setError] = useState(null);
  const [info, setInfo] = useState(null);
  const [busy, setBusy] = useState(false);

  // ---------- форма запуска ----------
  const [driver, setDriver] = useState('');
  const [fileConnId, setFileConnId] = useState('');
  const [fileTables, setFileTables] = useState([]);
  const [fileTable, setFileTable] = useState('');
  const [dbConnId, setDbConnId] = useState('');
  const [overrides, setOverrides] = useState({});
  const [machines, setMachines] = useState([]);
  const [machineName, setMachineName] = useState('');
  const [machinesError, setMachinesError] = useState(null);

  const driverSpec = useMemo(
    () => drivers.find((item) => item.key === driver) || null,
    [drivers, driver]
  );

  // Драйверы, пишущие колонки Machine/M_Type: установка выбирается оператором
  const machineRequired = Boolean(driverSpec?.machine_columns);

  const dbConnections = useMemo(
    () =>
      connections.filter(
        (item) => item.kind === 'mysql' || item.kind === 'sqlite'
      ),
    [connections]
  );

  const fileConnections = useMemo(() => {
    if (!driverSpec) return connections.filter((item) => item.kind === 'dbf' || item.kind === 'mdb');
    return connections.filter((item) => driverSpec.file_kinds.includes(item.kind));
  }, [connections, driverSpec]);

  const loadConnections = useCallback(async () => {
    try {
      const items = await fetchConnections();
      setConnections(items);
    } catch {
      // молча: обновится при следующем действии
    }
  }, []);

  const loadDrivers = useCallback(async () => {
    try {
      const data = await fetchDrivers();
      setDrivers(data.items || []);
    } catch {
      // молча
    }
  }, []);

  useEffect(() => {
    loadDrivers();
    loadConnections();
  }, [loadDrivers, loadConnections]);

  // Таблицы/файлы выбранного файлового подключения
  useEffect(() => {
    if (!fileConnId) {
      setFileTables([]);
      setFileTable('');
      return;
    }
    let cancelled = false;
    (async () => {
      try {
        // Дерево без колонок: вкладке нужны только имена таблиц, а полное
        // дерево с колонками на MSSQL грузится дольше таймаута (задача 6.2)
        const tree = await fetchConnectionTree(Number(fileConnId), { includeColumns: false });
        const tables = [];
        (tree.databases || []).forEach((dbNode) => {
          (dbNode.tables || []).forEach((tbl) => {
            tables.push(tbl.name);
          });
        });
        if (!cancelled) {
          setFileTables(tables);
          setFileTable(tables.length ? tables[0] : '');
        }
      } catch (err) {
        if (!cancelled) {
          setFileTables([]);
          setError(errorMessage(err, 'Не удалось получить таблицы файла'));
        }
      }
    })();
    return () => {
      cancelled = true;
    };
  }, [fileConnId]);

  // Смена драйвера: сброс переопределений имен таблиц (новый набор умолчаний)
  useEffect(() => {
    setOverrides({});
  }, [driver]);

  // Установки приемника (справочник machines): оператор выбирает по Name,
  // Machine = machines.IP, M_Type = machines.M_Type
  const machinesTableOverride = String(overrides.machines || '').trim() || null;

  useEffect(() => {
    if (!dbConnId) {
      setMachines([]);
      setMachineName('');
      setMachinesError(null);
      return;
    }
    let cancelled = false;
    (async () => {
      try {
        const data = await fetchDriverMachines(Number(dbConnId), machinesTableOverride);
        if (!cancelled) {
          setMachines(data.items || []);
          setMachineName('');
          setMachinesError(null);
        }
      } catch (err) {
        if (!cancelled) {
          setMachines([]);
          setMachineName('');
          setMachinesError(errorMessage(err, 'Не удалось получить список установок'));
        }
      }
    })();
    return () => {
      cancelled = true;
    };
  }, [dbConnId, machinesTableOverride]);

  // ---------- прогон/лог/журнал ----------
  const [runs, setRuns] = useState([]);
  const [liveRuns, setLiveRuns] = useState([]);
  const [activeRunId, setActiveRunId] = useState(null);
  const [entries, setEntries] = useState([]);
  const [summary, setSummary] = useState(null);
  const [levels, setLevels] = useState({ info: true, warning: true, error: true, debug: false });
  const [search, setSearch] = useState('');
  const [autoScroll, setAutoScroll] = useState(true);
  const [liveEnabled, setLiveEnabled] = useState(true);
  const scrollRef = useRef(null);
  const lastSeqRef = useRef(0);

  const loadRuns = useCallback(async () => {
    try {
      const data = await fetchDriverRuns();
      setRuns(data.items || []);
    } catch {
      // молча
    }
  }, []);

  const loadLiveRuns = useCallback(async () => {
    try {
      const data = await fetchDriverLiveLogRuns();
      setLiveRuns(data.items || []);
    } catch {
      // молча
    }
  }, []);

  const pollEntries = useCallback(
    async (runId, force = false) => {
      if (runId == null) return;
      if (!force && !liveEnabled) return;
      try {
        const after = lastSeqRef.current[runId] || 0;
        const data = await fetchDriverLiveLogEntries(runId, { afterSeq: after });
        lastSeqRef.current[runId] = data.summary?.last_seq ?? after;
        setSummary((prev) =>
          prev && prev.run_id === runId ? { ...prev, ...data.summary } : data.summary
        );
        if (data.items.length) {
          setEntries((prev) => {
            const seen = new Set(prev.map((e) => e.seq));
            const fresh = data.items.filter((e) => !seen.has(e.seq));
            if (!fresh.length) return prev;
            return [...prev, ...fresh].slice(-4000);
          });
        }
      } catch (err) {
        if (err?.response?.status === 404) {
          lastSeqRef.current[runId] = 0;
          setEntries([]);
        }
      }
    },
    [liveEnabled]
  );

  useEffect(() => {
    if (liveRuns.length && activeRunId == null) {
      setActiveRunId(liveRuns[0].run_id);
    }
  }, [liveRuns, activeRunId]);

  useEffect(() => {
    if (activeRunId == null) return;
    pollEntries(activeRunId, true);
    const timer = setInterval(() => pollEntries(activeRunId), POLL_INTERVAL_MS);
    return () => clearInterval(timer);
  }, [activeRunId, pollEntries]);

  useEffect(() => {
    loadRuns();
    loadLiveRuns();
    const timer = setInterval(() => {
      loadRuns();
      loadLiveRuns();
    }, RUNS_REFRESH_MS);
    const unsubscribe = wsConnection.subscribeMessages((event) => {
      if (event?.type === 'bridge_log' && event.driver_run_id != null) {
        loadLiveRuns();
        loadRuns();
        if (event.driver_run_id === activeRunId && !liveEnabled) return;
        pollEntries(event.driver_run_id);
      }
    });
    return () => {
      clearInterval(timer);
      unsubscribe();
    };
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [activeRunId, loadRuns, loadLiveRuns, pollEntries, liveEnabled]);

  useEffect(() => {
    if (autoScroll && scrollRef.current) {
      scrollRef.current.scrollTop = scrollRef.current.scrollHeight;
    }
  }, [entries, autoScroll]);

  // ---------- действия ----------

  async function handleRun(e) {
    e.preventDefault();
    setError(null);
    setInfo(null);
    if (!driver || !fileConnId || !fileTable || !dbConnId) {
      setError('Выберите драйвер, файл-источник и сервер-приемник');
      return;
    }
    if (machineRequired && !machineName) {
      setError('Выберите установку: Machine (IP) и M_Type берутся из справочника machines');
      return;
    }
    setBusy(true);
    try {
      const payload = {
        driver,
        file_connection_id: Number(fileConnId),
        file_table: fileTable,
        db_connection_id: Number(dbConnId),
      };
      if (machineName) payload.machine_name = machineName;
      const cleaned = {};
      Object.entries(overrides).forEach(([key, value]) => {
        const trimmed = String(value || '').trim();
        if (trimmed) cleaned[key] = trimmed;
      });
      if (Object.keys(cleaned).length) payload.table_overrides = cleaned;
      const result = await runDriverWrite(payload);
      setInfo(
        `Драйверная запись запущена (прогон #${result.run_id}); смотрите «Живой лог»`
      );
      setActiveRunId(result.run_id);
      setSubtab('log');
      loadLiveRuns();
      loadRuns();
    } catch (err) {
      setError(errorMessage(err, 'Не удалось запустить драйверную запись'));
    } finally {
      setBusy(false);
    }
  }

  async function handleStopRun() {
    if (activeRunId == null) return;
    setBusy(true);
    setError(null);
    try {
      await stopDriverRun(activeRunId);
      setInfo('Сигнал остановки отправлен; прогон завершится между пакетами');
    } catch (err) {
      setError(errorMessage(err, 'Не удалось отправить сигнал остановки'));
    } finally {
      setBusy(false);
    }
  }

  async function handleClearLiveLog() {
    if (activeRunId == null) return;
    setBusy(true);
    setError(null);
    try {
      await clearDriverLiveLogRun(activeRunId);
      lastSeqRef.current[activeRunId] = 0;
      setEntries([]);
      setSummary(null);
      await loadLiveRuns();
    } catch (err) {
      setError(errorMessage(err, 'Не удалось очистить живой лог'));
    } finally {
      setBusy(false);
    }
  }

  async function handleClearAllLiveLogs() {
    if (!window.confirm('Очистить живые логи всех завершенных прогонов драйверной записи?')) {
      return;
    }
    setBusy(true);
    setError(null);
    try {
      const result = await clearDriverLiveLogs();
      setInfo(`Живые логи очищены: удалено ${result.deleted ?? 0}`);
      if (activeRunId != null) {
        lastSeqRef.current[activeRunId] = 0;
      }
      setEntries([]);
      await loadLiveRuns();
    } catch (err) {
      setError(errorMessage(err, 'Не удалось очистить живые логи'));
    } finally {
      setBusy(false);
    }
  }

  async function handleClearJournal() {
    if (!window.confirm('Очистить журнал драйверных прогонов (выполняющиеся сохранятся)?')) {
      return;
    }
    setBusy(true);
    setError(null);
    try {
      const result = await clearDriverRuns();
      setInfo(
        `Журнал очищен: удалено прогонов ${result.runs ?? 0}` +
          (result.kept_running ? `, выполняющихся сохранено ${result.kept_running}` : '')
      );
      await loadRuns();
    } catch (err) {
      setError(errorMessage(err, 'Не удалось очистить журнал'));
    } finally {
      setBusy(false);
    }
  }

  async function handleDeleteRun(runId) {
    if (!window.confirm(`Удалить прогон #${runId} из журнала?`)) return;
    setBusy(true);
    try {
      await deleteDriverRun(runId);
      await loadRuns();
    } catch (err) {
      setError(errorMessage(err, 'Не удалось удалить прогон'));
    } finally {
      setBusy(false);
    }
  }

  function handleDownloadLog() {
    if (!entries.length) return;
    const header = `# Лог драйверной записи: прогон #${activeRunId}\n`;
    const lines = entries
      .map((entry) => `${entry.ts} [${String(entry.level).toUpperCase()}] ${entry.message}`)
      .join('\n');
    const blob = new Blob([header + lines + '\n'], { type: 'text/plain;charset=utf-8' });
    const url = URL.createObjectURL(blob);
    const link = document.createElement('a');
    link.href = url;
    link.download = `driver-write-run${activeRunId}.log`;
    link.click();
    URL.revokeObjectURL(url);
  }

  // ---------- производные данные ----------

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
      { label: 'строк', value: stats.rows ?? 0 },
      { label: 'таблиц', value: stats.tables_written ?? 0 },
      { label: 'создано', value: (stats.tables_created || []).length },
    ];
  }, [summary]);

  // ---------- рендер ----------

  return (
    <div className="d-flex flex-column gap-3 h-100">
      <div className="d-flex justify-content-between align-items-center flex-wrap gap-2">
        <h1 className="h4 mb-0">Запись файлов установок (драйверы)</h1>
        <div className="d-flex align-items-center gap-2">
          <span
            className={`badge ${wsConnection.isConnected() ? 'text-bg-success' : 'text-bg-secondary'}`}
          >
            WS
          </span>
        </div>
      </div>

      {error && <div className="alert alert-danger py-2 mb-0">{error}</div>}
      {info && <div className="alert alert-success py-2 mb-0">{info}</div>}

      <ul className="nav nav-tabs">
        {SUBTABS.map((tab) => (
          <li className="nav-item" key={tab.key}>
            <button
              type="button"
              className={'nav-link' + (subtab === tab.key ? ' active fw-semibold' : '')}
              onClick={() => {
                setSubtab(tab.key);
                setError(null);
                setInfo(null);
                if (tab.key === 'journal') loadRuns();
                if (tab.key === 'log') loadLiveRuns();
              }}
            >
              {tab.label}
              {tab.key === 'log' && liveRuns.length > 0 && (
                <span className="badge text-bg-light border ms-1">{liveRuns.length}</span>
              )}
              {tab.key === 'journal' && runs.length > 0 && (
                <span className="badge text-bg-light border ms-1">{runs.length}</span>
              )}
            </button>
          </li>
        ))}
      </ul>

      {subtab === 'run' && (
        <div className="row g-3">
          <div className="col-12 col-lg-5">
            <form className="border rounded p-3 h-100" onSubmit={handleRun}>
              <h2 className="h6 mb-3">Записать файл результатов установки в БД</h2>
              <div className="mb-2 small text-muted">
                Драйверы перенесены из Main (SyncFiles): каждый пишет в свои таблицы,
                имена ниже можно переопределить (например, для тестовой базы).
                Несуществующие таблицы создаются автоматически.
              </div>

              <label className="form-label small mb-1">Драйвер (тип установки)</label>
              <select
                className="form-select form-select-sm mb-2"
                value={driver}
                onChange={(e) => setDriver(e.target.value)}
              >
                <option value="">— выберите драйвер —</option>
                {drivers.map((item) => (
                  <option key={item.key} value={item.key}>
                    {item.label}
                  </option>
                ))}
              </select>

              <label className="form-label small mb-1">Файл-источник (подключение)</label>
              <select
                className="form-select form-select-sm mb-2"
                value={fileConnId}
                onChange={(e) => setFileConnId(e.target.value)}
              >
                <option value="">— выберите файл —</option>
                {fileConnections.map((item) => (
                  <option key={item.id} value={item.id}>
                    {item.name} ({item.kind})
                  </option>
                ))}
              </select>

              <label className="form-label small mb-1">Файл/таблица источника</label>
              <select
                className="form-select form-select-sm mb-2"
                value={fileTable}
                onChange={(e) => setFileTable(e.target.value)}
                disabled={!fileTables.length}
              >
                {fileTables.map((t) => (
                  <option key={t} value={t}>
                    {t}
                  </option>
                ))}
              </select>

              <label className="form-label small mb-1">Сервер-приемник (MySQL / sqlite)</label>
              <select
                className="form-select form-select-sm mb-2"
                value={dbConnId}
                onChange={(e) => setDbConnId(e.target.value)}
              >
                <option value="">— выберите сервер —</option>
                {dbConnections.map((item) => (
                  <option key={item.id} value={item.id}>
                    {item.name} ({item.kind}
                    {item.read_only ? ', только чтение' : ''})
                  </option>
                ))}
              </select>

              {dbConnId && (
                <>
                  <label className="form-label small mb-1">
                    Установка (Machine / M_Type)
                    {machineRequired && <span className="text-danger"> *</span>}
                  </label>
                  <select
                    className="form-select form-select-sm mb-1"
                    value={machineName}
                    onChange={(e) => setMachineName(e.target.value)}
                  >
                    <option value="">— выберите установку —</option>
                    {machines.map((m) => (
                      <option key={`${m.name}|${m.ip}|${m.m_type}`} value={m.name}>
                        {m.name} — {m.ip || 'без IP'} · M_Type {m.m_type ?? '—'}
                      </option>
                    ))}
                  </select>
                  <div className="small text-muted mb-2">
                    Оператор выбирает установку по Name из справочника machines:
                    в колонку Machine записывается IP установки, в M_Type —
                    machines.M_Type{machineRequired ? '' : ' (для этого драйвера необязательно)'}.
                  </div>
                  {machinesError && (
                    <div className="alert alert-warning py-1 px-2 small mb-2">
                      {machinesError}
                    </div>
                  )}
                </>
              )}

              <button type="submit" className="btn btn-sm btn-primary" disabled={busy}>
                Записать в БД
              </button>
            </form>
          </div>

          <div className="col-12 col-lg-7">
            <div className="border rounded p-3 h-100">
              <h2 className="h6 mb-2">Имена таблиц (по умолчанию - как в драйвере)</h2>
              {driverSpec ? (
                <>
                  <div className="small text-muted mb-2">{driverSpec.description}</div>
                  <div className="d-flex flex-column gap-1">
                    {Object.entries(driverSpec.tables).map(([key, defaultName]) => (
                      <div key={key} className="row g-1 align-items-center">
                        <div className="col-12 col-lg-5 small text-nowrap">
                          {tableLabel(key)}
                        </div>
                        <div className="col-12 col-lg-7">
                          <input
                            type="text"
                            className="form-control form-control-sm py-1"
                            placeholder={defaultName}
                            value={overrides[key] || ''}
                            onChange={(e) =>
                              setOverrides((prev) => ({
                                ...prev,
                                [key]: e.target.value,
                              }))
                            }
                          />
                        </div>
                      </div>
                    ))}
                  </div>
                  <div className="small text-muted mt-2">
                    Пустое поле = имя по умолчанию. Для тестовых баз укажите свои имена
                    (например, test_kh7700) - таблицы будут созданы автоматически.
                  </div>
                </>
              ) : (
                <div className="text-muted small">
                  Выберите драйвер, чтобы увидеть его таблицы и при необходимости
                  переопределить имена.
                </div>
              )}
            </div>
          </div>
        </div>
      )}

      {subtab === 'log' && (
        <>
          <div className="d-flex flex-wrap align-items-center gap-2 border rounded p-2 bg-body-tertiary">
            <select
              className="form-select form-select-sm w-auto"
              value={activeRunId ?? ''}
              onChange={(e) => {
                const runId = e.target.value ? Number(e.target.value) : null;
                setActiveRunId(runId);
                setEntries([]);
                setSummary(null);
                lastSeqRef.current[runId || 0] = 0;
              }}
            >
              {liveRuns.length === 0 && <option value="">Нет прогонов в буфере</option>}
              {liveRuns.map((run) => (
                <option key={run.run_id} value={run.run_id}>
                  Прогон #{run.run_id} · {run.status} ·{' '}
                  {new Date(run.created_at).toLocaleString('ru-RU')}
                </option>
              ))}
            </select>
            {summary?.status && (
              <span className={`badge ${STATUS_BADGES[summary.status] || 'text-bg-secondary'}`}>
                {summary.status === 'running' ? 'выполняется' : summary.status}
              </span>
            )}
            {summary?.status === 'running' && (
              <button
                type="button"
                className="btn btn-sm btn-outline-danger"
                disabled={busy}
                onClick={handleStopRun}
              >
                Остановить
              </button>
            )}
            {counters.map((counter) => (
              <span key={counter.label} className="badge text-bg-light border">
                {counter.label}: {counter.value}
              </span>
            ))}
            <div className="ms-auto d-flex gap-2 flex-wrap">
              <button
                type="button"
                className="btn btn-sm btn-outline-danger"
                disabled={busy}
                onClick={handleClearAllLiveLogs}
                title="Очистить живые логи всех завершенных прогонов"
              >
                Очистить все логи
              </button>
              <button
                type="button"
                className="btn btn-sm btn-outline-secondary"
                disabled={busy || activeRunId == null}
                onClick={handleClearLiveLog}
              >
                Очистить
              </button>
              <button
                type="button"
                className="btn btn-sm btn-outline-secondary"
                disabled={!entries.length}
                onClick={handleDownloadLog}
              >
                Скачать .log
              </button>
            </div>
          </div>

          <div className="d-flex flex-wrap align-items-center gap-2">
            {['info', 'warning', 'error', 'debug'].map((level) => (
              <div className="form-check form-check-inline mb-0" key={level}>
                <input
                  className="form-check-input"
                  type="checkbox"
                  id={`driver-level-${level}`}
                  checked={Boolean(levels[level])}
                  onChange={(e) => setLevels((prev) => ({ ...prev, [level]: e.target.checked }))}
                />
                <label className="form-check-label small" htmlFor={`driver-level-${level}`}>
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
                id="driver-autoscroll"
                checked={autoScroll}
                onChange={(e) => setAutoScroll(e.target.checked)}
              />
              <label className="form-check-label small" htmlFor="driver-autoscroll">
                Автопрокрутка
              </label>
            </div>
            <div className="form-check form-switch mb-0">
              <input
                className="form-check-input"
                type="checkbox"
                role="switch"
                id="driver-live"
                checked={liveEnabled}
                onChange={(e) => setLiveEnabled(e.target.checked)}
              />
              <label className="form-check-label small" htmlFor="driver-live">
                Live
              </label>
            </div>
          </div>

          <div
            ref={scrollRef}
            className="border rounded p-2 bg-body flex-grow-1 overflow-auto font-monospace"
            style={{ fontSize: '0.82rem', minHeight: 320, maxHeight: 'calc(100vh - 360px)' }}
          >
            {visibleEntries.length === 0 ? (
              <div className="text-muted small p-2">
                {activeRunId == null
                  ? 'Запустите драйверную запись на под-вкладке «Запуск»: строки появятся здесь в реальном времени.'
                  : 'Строк пока нет: прогон мог завершиться до открытия вкладки, буфер очищен или сервер перезапущен.'}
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
            Показано строк: {visibleEntries.length} из {entries.length} · история прогонов -
            на под-вкладке «Журнал»
          </div>
        </>
      )}

      {subtab === 'journal' && (
        <>
          <div className="d-flex flex-wrap align-items-center gap-2">
            <button
              type="button"
              className="btn btn-sm btn-outline-danger"
              disabled={busy}
              onClick={handleClearJournal}
              title="Очистить журнал (выполняющиеся прогоны сохранятся)"
            >
              Очистить журнал
            </button>
            <button
              type="button"
              className="btn btn-sm btn-outline-secondary"
              disabled={busy}
              onClick={loadRuns}
            >
              Обновить
            </button>
            <span className="small text-muted">Прогонов: {runs.length} (новые первыми)</span>
          </div>

          {runs.length === 0 ? (
            <div className="alert alert-light border mb-0">
              Журнал пуст. Запустите драйверную запись на под-вкладке «Запуск»: каждый прогон
              попадет сюда со статистикой и итоговым статусом.
            </div>
          ) : (
            <div className="table-responsive border rounded">
              <table className="table table-sm table-hover align-middle mb-0">
                <thead>
                  <tr>
                    <th>#</th>
                    <th>Драйвер</th>
                    <th>Файл</th>
                    <th>Сервер</th>
                    <th>Установка</th>
                    <th>Пользователь</th>
                    <th>Начат</th>
                    <th>Статус</th>
                    <th>Итог</th>
                    <th />
                  </tr>
                </thead>
                <tbody>
                  {runs.map((run) => (
                    <tr key={run.id}>
                      <td className="text-nowrap">{run.id}</td>
                      <td className="text-nowrap">{run.driver}</td>
                      <td className="text-nowrap">{run.file_table || '—'}</td>
                      <td className="text-nowrap">
                        {run.db_connection_id != null ? `#${run.db_connection_id}` : '—'}
                      </td>
                      <td className="text-nowrap">
                        {run.stats?.machine_name ? (
                          <>
                            {run.stats.machine_name}
                            {run.stats.Machine ? (
                              <span className="text-muted"> ({run.stats.Machine})</span>
                            ) : null}
                          </>
                        ) : (
                          '—'
                        )}
                      </td>
                      <td className="text-nowrap">{run.user || '—'}</td>
                      <td className="text-nowrap small">
                        {new Date(run.started_at).toLocaleString('ru-RU')}
                      </td>
                      <td className="text-nowrap">
                        <span
                          className={`badge ${STATUS_BADGES[run.status] || 'text-bg-secondary'}`}
                        >
                          {run.status}
                        </span>
                      </td>
                      <td className="small">
                        {run.message}
                        {run.stats && (
                          <span className="text-muted">
                            {' '}
                            (строк {run.stats.rows ?? 0}, таблиц {run.stats.tables_written ?? 0},
                            создано {(run.stats.tables_created || []).length})
                          </span>
                        )}
                      </td>
                      <td className="text-nowrap">
                        {run.status !== 'running' && (
                          <button
                            type="button"
                            className="btn btn-sm btn-outline-danger py-0"
                            disabled={busy}
                            onClick={() => handleDeleteRun(run.id)}
                            title="Удалить прогон из журнала"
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
        </>
      )}
    </div>
  );
}
