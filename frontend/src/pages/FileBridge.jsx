import { useCallback, useEffect, useMemo, useRef, useState } from 'react';

import { connection as wsConnection } from '../api/ws.js';
import {
  clearBridgeLiveLogRun,
  clearBridgeLiveLogs,
  clearBridgeRuns,
  deleteBridgeRun,
  fetchBridgeLiveLogEntries,
  fetchBridgeLiveLogRuns,
  fetchBridgeRuns,
  runDbToFile,
  runFileToDb,
  stopBridgeRun,
} from '../api/fileBridge.js';
import { fetchConnections } from '../api/connections.js';
import { fetchConnectionTree } from '../api/queries.js';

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

// Под-вкладка страницы: формы запуска | живой лог | журнал прогонов
const SUBTABS = [
  { key: 'run', label: 'Запуск' },
  { key: 'log', label: 'Живой лог' },
  { key: 'journal', label: 'Журнал' },
];

function errorMessage(err, fallback) {
  return err?.response?.data?.error?.message || err?.message || fallback;
}

// Вкладка «Файл ↔ БД»: мост между открытым файлом (.dbf/.mdt/staging) и MySQL
// в обе стороны, с живым логом и журналом прогонов - оба с очисткой.
export default function FileBridge() {
  const [subtab, setSubtab] = useState('run');

  // ---------- общие данные ----------
  const [connections, setConnections] = useState([]);
  const [error, setError] = useState(null);
  const [info, setInfo] = useState(null);
  const [busy, setBusy] = useState(false);

  // ---------- формы запуска ----------
  // файл -> БД
  const [fileConnId, setFileConnId] = useState('');
  const [fileTables, setFileTables] = useState([]);
  const [fileTable, setFileTable] = useState('');
  const [dbConnId, setDbConnId] = useState('');
  const [dbTable, setDbTable] = useState('');
  const [mode, setMode] = useState('replace');
  const [createTable, setCreateTable] = useState(true);
  // БД -> файл
  const [dbConnId2, setDbConnId2] = useState('');
  const [dbTables2, setDbTables2] = useState([]);
  const [dbTable2, setDbTable2] = useState('');
  const [fileName, setFileName] = useState('');

  const fileConnections = useMemo(
    () =>
      connections.filter(
        (item) =>
          item.kind === 'dbf' ||
          (item.kind === 'sqlite' && item.params && item.params.staging)
      ),
    [connections]
  );
  const mysqlConnections = useMemo(
    () => connections.filter((item) => item.kind === 'mysql'),
    [connections]
  );

  const loadConnections = useCallback(async () => {
    try {
      const items = await fetchConnections();
      setConnections(items);
    } catch {
      // молча: страница обновится при следующем действии
    }
  }, []);

  useEffect(() => {
    loadConnections();
  }, [loadConnections]);

  // Таблицы файлового подключения (дерево: staging - базы/таблицы)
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
            tables.push({
              name: dbNode.database === 'dbf' ? tbl.name : `${dbNode.database}.${tbl.name}`,
              rows: null,
            });
          });
        });
        if (!cancelled) {
          setFileTables(tables);
          setFileTable(tables.length ? tables[0].name : '');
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

  // Таблицы MySQL-подключения для формы «БД -> файл»
  useEffect(() => {
    if (!dbConnId2) {
      setDbTables2([]);
      setDbTable2('');
      return;
    }
    let cancelled = false;
    (async () => {
      try {
        // Дерево без колонок: вкладке нужны только имена таблиц (задача 6.2)
        const tree = await fetchConnectionTree(Number(dbConnId2), { includeColumns: false });
        const tables = [];
        (tree.databases || []).forEach((dbNode) => {
          (dbNode.tables || []).forEach((tbl) => {
            tables.push(`${dbNode.database}.${tbl.name}`);
          });
        });
        if (!cancelled) {
          setDbTables2(tables);
          setDbTable2(tables.length ? tables[0] : '');
        }
      } catch (err) {
        if (!cancelled) {
          setDbTables2([]);
          setError(errorMessage(err, 'Не удалось получить таблицы MySQL'));
        }
      }
    })();
    return () => {
      cancelled = true;
    };
  }, [dbConnId2]);

  // ---------- прогон/лог/журнал ----------
  const [runs, setRuns] = useState([]); // журнал bridge_runs
  const [liveRuns, setLiveRuns] = useState([]); // буфер живого лога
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
      const data = await fetchBridgeRuns();
      setRuns(data.items || []);
    } catch {
      // молча: обновится на следующем тике
    }
  }, []);

  const loadLiveRuns = useCallback(async () => {
    try {
      const data = await fetchBridgeLiveLogRuns();
      setLiveRuns(data.items || []);
    } catch {
      // молча
    }
  }, []);

  // Инкрементальная догрузка строк активного прогона
  const pollEntries = useCallback(
    async (runId, force = false) => {
      if (runId == null) return;
      if (!force && !liveEnabled) return;
      try {
        const after = lastSeqRef.current[runId] || 0;
        const data = await fetchBridgeLiveLogEntries(runId, { afterSeq: after });
        lastSeqRef.current[runId] = data.summary?.last_seq ?? after;
        setSummary((prev) => (prev && prev.run_id === runId ? { ...prev, ...data.summary } : data.summary));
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
          // буфер очищен/перезапуск: сброс локальной истории
          lastSeqRef.current[runId] = 0;
          setEntries([]);
        }
      }
    },
    [liveEnabled]
  );

  // Активный прогон по умолчанию: последний из живого буфера
  useEffect(() => {
    if (liveRuns.length && activeRunId == null) {
      setActiveRunId(liveRuns[0].run_id);
    }
  }, [liveRuns, activeRunId]);

  // Опрос лога активного прогона
  useEffect(() => {
    if (activeRunId == null) return;
    pollEntries(activeRunId, true);
    const timer = setInterval(() => pollEntries(activeRunId), POLL_INTERVAL_MS);
    return () => clearInterval(timer);
  }, [activeRunId, pollEntries]);

  // Обновление списков журнала и живого буфера + WS-события bridge_log
  useEffect(() => {
    loadRuns();
    loadLiveRuns();
    const timer = setInterval(() => {
      loadRuns();
      loadLiveRuns();
    }, RUNS_REFRESH_MS);
    const unsubscribe = wsConnection.subscribeMessages((event) => {
      if (event?.type === 'bridge_log' && event.bridge_run_id != null) {
        loadLiveRuns();
        loadRuns();
        if (event.bridge_run_id === activeRunId && !liveEnabled) return;
        pollEntries(event.bridge_run_id);
      }
    });
    return () => {
      clearInterval(timer);
      unsubscribe();
    };
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [activeRunId, loadRuns, loadLiveRuns, pollEntries, liveEnabled]);

  // Автопрокрутка
  useEffect(() => {
    if (autoScroll && scrollRef.current) {
      scrollRef.current.scrollTop = scrollRef.current.scrollHeight;
    }
  }, [entries, autoScroll]);

  // ---------- действия ----------

  async function handleFileToDb(e) {
    e.preventDefault();
    setError(null);
    setInfo(null);
    if (!fileConnId || !fileTable || !dbConnId || !dbTable.trim()) {
      setError('Заполните файл-источник, MySQL-подключение и имя таблицы приемника');
      return;
    }
    setBusy(true);
    try {
      const result = await runFileToDb({
        file_connection_id: Number(fileConnId),
        file_table: fileTable,
        db_connection_id: Number(dbConnId),
        db_table: dbTable.trim(),
        mode,
        create_table: createTable,
      });
      setInfo(`Запись файла в БД запущена (прогон #${result.run_id}); смотрите «Живой лог»`);
      setActiveRunId(result.run_id);
      setSubtab('log');
      loadLiveRuns();
      loadRuns();
    } catch (err) {
      setError(errorMessage(err, 'Не удалось запустить запись файла в БД'));
    } finally {
      setBusy(false);
    }
  }

  async function handleDbToFile(e) {
    e.preventDefault();
    setError(null);
    setInfo(null);
    if (!dbConnId2 || !dbTable2) {
      setError('Выберите MySQL-подключение и таблицу для выгрузки');
      return;
    }
    setBusy(true);
    try {
      const result = await runDbToFile({
        db_connection_id: Number(dbConnId2),
        db_table: dbTable2.split('.').pop(),
        file_table: fileName.trim() || null,
      });
      setInfo(`Выгрузка таблицы в файл запущена (прогон #${result.run_id}); смотрите «Живой лог»`);
      setActiveRunId(result.run_id);
      setSubtab('log');
      loadLiveRuns();
      loadRuns();
    } catch (err) {
      setError(errorMessage(err, 'Не удалось запустить выгрузку таблицы в файл'));
    } finally {
      setBusy(false);
    }
  }

  async function handleStopRun() {
    if (activeRunId == null) return;
    setBusy(true);
    setError(null);
    try {
      await stopBridgeRun(activeRunId);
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
      await clearBridgeLiveLogRun(activeRunId);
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
    if (!window.confirm('Очистить живые логи всех завершенных прогонов моста?')) return;
    setBusy(true);
    setError(null);
    try {
      const result = await clearBridgeLiveLogs();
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
    if (!window.confirm('Очистить журнал прогонов моста (выполняющиеся прогоны сохранятся)?')) {
      return;
    }
    setBusy(true);
    setError(null);
    try {
      const result = await clearBridgeRuns();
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
      await deleteBridgeRun(runId);
      await loadRuns();
    } catch (err) {
      setError(errorMessage(err, 'Не удалось удалить прогон'));
    } finally {
      setBusy(false);
    }
  }

  function handleDownloadLog() {
    if (!entries.length) return;
    const header = `# Лог моста файл↔БД: прогон #${activeRunId}\n`;
    const lines = entries
      .map((entry) => `${entry.ts} [${String(entry.level).toUpperCase()}] ${entry.message}`)
      .join('\n');
    const blob = new Blob([header + lines + '\n'], { type: 'text/plain;charset=utf-8' });
    const url = URL.createObjectURL(blob);
    const link = document.createElement('a');
    link.href = url;
    link.download = `bridge-log-run${activeRunId}.log`;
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

  const runById = useMemo(() => {
    const map = {};
    runs.forEach((run) => {
      map[run.id] = run;
    });
    return map;
  }, [runs]);

  const counters = useMemo(() => {
    const stats = summary?.stats || {};
    return [
      { label: 'обработано', value: stats.processed ?? 0 },
      { label: stats.written != null ? 'выгружено' : 'вставлено', value: stats.inserted ?? stats.written ?? 0 },
      { label: 'ошибок', value: stats.failed ?? 0 },
    ];
  }, [summary]);

  // ---------- рендер ----------

  return (
    <div className="d-flex flex-column gap-3 h-100">
      <div className="d-flex justify-content-between align-items-center flex-wrap gap-2">
        <h1 className="h4 mb-0">Файл ↔ БД (мост)</h1>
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

      {/* Под-вкладки страницы */}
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
          {/* Форма: файл -> БД */}
          <div className="col-12 col-lg-6">
            <form className="border rounded p-3 h-100" onSubmit={handleFileToDb}>
              <h2 className="h6 mb-3">Записать открытый файл в БД MySQL</h2>
              <div className="mb-2 small text-muted">
                Источник - подключение файла (.dbf/.mdt) или staging; приемник - MySQL. Таблица
                создается по колонкам файла, если ее нет (как MdtWrite в Main).
              </div>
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
              <label className="form-label small mb-1">Таблица/файл источника</label>
              <select
                className="form-select form-select-sm mb-2"
                value={fileTable}
                onChange={(e) => setFileTable(e.target.value)}
                disabled={!fileTables.length}
              >
                {fileTables.map((t) => (
                  <option key={t.name} value={t.name}>
                    {t.name}
                  </option>
                ))}
              </select>
              <label className="form-label small mb-1">Подключение MySQL (приемник)</label>
              <select
                className="form-select form-select-sm mb-2"
                value={dbConnId}
                onChange={(e) => setDbConnId(e.target.value)}
              >
                <option value="">— выберите MySQL —</option>
                {mysqlConnections.map((item) => (
                  <option key={item.id} value={item.id}>
                    {item.name}
                  </option>
                ))}
              </select>
              <label className="form-label small mb-1">Таблица приемника</label>
              <input
                type="text"
                className="form-control form-control-sm mb-2"
                placeholder="имя таблицы в MySQL"
                value={dbTable}
                onChange={(e) => setDbTable(e.target.value)}
              />
              <div className="d-flex flex-wrap gap-3 align-items-center mb-3">
                <div className="form-check form-check-inline mb-0">
                  <input
                    className="form-check-input"
                    type="radio"
                    name="bridge-mode"
                    id="mode-replace"
                    checked={mode === 'replace'}
                    onChange={() => setMode('replace')}
                  />
                  <label className="form-check-label small" htmlFor="mode-replace">
                    Заменить (очистить таблицу)
                  </label>
                </div>
                <div className="form-check form-check-inline mb-0">
                  <input
                    className="form-check-input"
                    type="radio"
                    name="bridge-mode"
                    id="mode-append"
                    checked={mode === 'append'}
                    onChange={() => setMode('append')}
                  />
                  <label className="form-check-label small" htmlFor="mode-append">
                    Дописать
                  </label>
                </div>
                <div className="form-check mb-0">
                  <input
                    className="form-check-input"
                    type="checkbox"
                    id="bridge-create"
                    checked={createTable}
                    onChange={(e) => setCreateTable(e.target.checked)}
                  />
                  <label className="form-check-label small" htmlFor="bridge-create">
                    Создать таблицу, если нет
                  </label>
                </div>
              </div>
              <button type="submit" className="btn btn-sm btn-primary" disabled={busy}>
                Записать в БД
              </button>
            </form>
          </div>

          {/* Форма: БД -> файл */}
          <div className="col-12 col-lg-6">
            <form className="border rounded p-3 h-100" onSubmit={handleDbToFile}>
              <h2 className="h6 mb-3">Превратить таблицу БД в файл</h2>
              <div className="mb-2 small text-muted">
                Таблица MySQL выгружается в новый .dbf на сервере (каталог bridge_dir) и
                автоматически открывается как dbf-подключение (как CSVWrite/DBFWrite в Main).
              </div>
              <label className="form-label small mb-1">Подключение MySQL</label>
              <select
                className="form-select form-select-sm mb-2"
                value={dbConnId2}
                onChange={(e) => setDbConnId2(e.target.value)}
              >
                <option value="">— выберите MySQL —</option>
                {mysqlConnections.map((item) => (
                  <option key={item.id} value={item.id}>
                    {item.name}
                  </option>
                ))}
              </select>
              <label className="form-label small mb-1">Таблица MySQL</label>
              <select
                className="form-select form-select-sm mb-2"
                value={dbTable2}
                onChange={(e) => setDbTable2(e.target.value)}
                disabled={!dbTables2.length}
              >
                {dbTables2.map((t) => (
                  <option key={t} value={t}>
                    {t}
                  </option>
                ))}
              </select>
              <label className="form-label small mb-1">Имя файла (необязательно)</label>
              <input
                type="text"
                className="form-control form-control-sm mb-3"
                placeholder="по умолчанию - имя таблицы"
                value={fileName}
                onChange={(e) => setFileName(e.target.value)}
              />
              <button type="submit" className="btn btn-sm btn-primary" disabled={busy}>
                Выгрузить в файл
              </button>
            </form>
          </div>
        </div>
      )}

      {subtab === 'log' && (
        <>
          {/* Панель выбранного прогона */}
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
              <span
                key={counter.label}
                className={`badge ${counter.label === 'ошибок' && counter.value > 0 ? 'text-bg-danger' : 'text-bg-light border'}`}
              >
                {counter.label}: {counter.value}
              </span>
            ))}
            <div className="ms-auto d-flex gap-2 flex-wrap">
              <button
                type="button"
                className="btn btn-sm btn-outline-danger"
                disabled={busy}
                onClick={handleClearAllLiveLogs}
                title="Очистить живые логи всех завершенных прогонов моста"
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

          {/* Фильтры */}
          <div className="d-flex flex-wrap align-items-center gap-2">
            {['info', 'warning', 'error', 'debug'].map((level) => (
              <div className="form-check form-check-inline mb-0" key={level}>
                <input
                  className="form-check-input"
                  type="checkbox"
                  id={`bridge-level-${level}`}
                  checked={Boolean(levels[level])}
                  onChange={(e) => setLevels((prev) => ({ ...prev, [level]: e.target.checked }))}
                />
                <label className="form-check-label small" htmlFor={`bridge-level-${level}`}>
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
                id="bridge-autoscroll"
                checked={autoScroll}
                onChange={(e) => setAutoScroll(e.target.checked)}
              />
              <label className="form-check-label small" htmlFor="bridge-autoscroll">
                Автопрокрутка
              </label>
            </div>
            <div className="form-check form-switch mb-0">
              <input
                className="form-check-input"
                type="checkbox"
                role="switch"
                id="bridge-live"
                checked={liveEnabled}
                onChange={(e) => setLiveEnabled(e.target.checked)}
              />
              <label className="form-check-label small" htmlFor="bridge-live">
                Live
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
                {activeRunId == null
                  ? 'Запустите перенос на под-вкладке «Запуск»: строки появятся здесь в реальном времени.'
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
            Показано строк: {visibleEntries.length} из {entries.length} · буфер сервера: до 4000
            строк на прогон · история прогонов - на под-вкладке «Журнал»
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
            <span className="small text-muted">
              Прогонов: {runs.length} (новые первыми)
            </span>
          </div>

          {runs.length === 0 ? (
            <div className="alert alert-light border mb-0">
              Журнал пуст. Запустите перенос на под-вкладке «Запуск»: каждый прогон попадет сюда
              со статистикой и итоговым статусом.
            </div>
          ) : (
            <div className="table-responsive border rounded">
              <table className="table table-sm table-hover align-middle mb-0">
                <thead>
                  <tr>
                    <th>#</th>
                    <th>Направление</th>
                    <th>Файл</th>
                    <th>Таблица БД</th>
                    <th>Режим</th>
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
                      <td className="text-nowrap">
                        {run.direction === 'file_to_db' ? 'файл → БД' : 'БД → файл'}
                      </td>
                      <td className="text-nowrap">{run.file_table || '—'}</td>
                      <td className="text-nowrap">
                        {run.db_table || '—'}
                        {run.output_path && (
                          <div className="small text-muted">{run.output_path}</div>
                        )}
                      </td>
                      <td className="text-nowrap">{run.mode}</td>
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
                            (вставлено {run.stats.inserted ?? run.stats.written ?? 0}, ошибок{' '}
                            {run.stats.failed ?? 0})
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
