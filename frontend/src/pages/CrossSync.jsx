import { useCallback, useEffect, useMemo, useRef, useState } from 'react';

import { fetchConnections } from '../api/connections.js';
import { createJob } from '../api/jobs.js';
import {
  clearCrossLiveLog,
  clearCrossRuns,
  fetchCrossFieldMap,
  fetchCrossLiveLogEntries,
  fetchCrossLiveLogs,
  fetchCrossRuns,
  fetchCrossStatus,
  runCrossSync,
  stopCrossRun,
} from '../api/crossSync.js';
import { connection } from '../api/ws.js';

const POLL_INTERVAL_MS = 1000;
const RUNS_REFRESH_MS = 4000;
const MAX_LINES_IN_VIEW = 1500;

const LEVEL_BADGES = {
  info: 'text-bg-secondary',
  warning: 'text-bg-warning',
  error: 'text-bg-danger',
  debug: 'text-bg-light border',
};

const RUN_STATUS_BADGES = {
  running: 'text-bg-primary',
  ok: 'text-bg-success',
  error: 'text-bg-danger',
  stopped: 'text-bg-warning',
};

const RUN_STATUS_LABELS = {
  running: 'выполняется',
  ok: 'успех',
  error: 'ошибка',
  stopped: 'остановлен',
};

const MODE_HINTS = {
  addrows: 'Дозаливка новых строк: переносятся строки с ключом больше максимума приемника (AddRows из Java-версии).',
  full: 'Полная перезаливка: приемник очищается, данные переносятся пакетами (FULL из Java-версии).',
  upsert: 'Обновление существующих и вставка отсутствующих строк по ключу.',
  lot_rk: 'Только для пары LotRK <-> ИзвещенияЗаказыНомераИзделий: двустороннее слияние партий (LotsRKSyncRun.java).',
};

// Режим lot_rk (Этап 14) - только для пары LotRK <-> ИзвещенияЗаказыНомераИзделий
function isLotRkPair(mysqlTable, mssqlTable) {
  return String(mysqlTable || '').trim().toLowerCase() === 'lotrk';
}

// Вкладка «MSSQL ↔ MySQL» (Этап 12): перекрестная синхронизация таблиц
// между серверными СУБД по логике Java-проекта Main (Admin/DB/Sync):
// статусы по числу строк, дозаливка новых строк, полная перезаливка,
// живой лог и журнал прогонов, остановка в процессе, «остановка при ошибке».
export default function CrossSync() {
  const [connections, setConnections] = useState([]);
  const [sourceId, setSourceId] = useState('');
  const [targetId, setTargetId] = useState('');
  const [sourceDb, setSourceDb] = useState('');
  const [targetDb, setTargetDb] = useState('');
  const [tables, setTables] = useState([]); // результат проверки статуса
  const [selected, setSelected] = useState(() => new Set());
  const [mode, setMode] = useState('addrows');
  const [stopOnError, setStopOnError] = useState(false);
  const [batchSize, setBatchSize] = useState(2000);
  // Копирование части данных (этап 20): не больше N строк на таблицу,
  // например для записи данных в тестовую таблицу
  const [limitRows, setLimitRows] = useState('');
  // Режим lot_rk (LotsRKSyncRun.java): имена таблиц по сторонам и обогащение
  // Этап 14: lot_rk доступен только для пары LotRK <-> ИзвещенияЗаказыНомераИзделий
  const [lotRkMysqlTable, setLotRkMysqlTable] = useState('LotRK');
  const [lotRkMssqlTable, setLotRkMssqlTable] = useState('ИзвещенияЗаказыНомераИзделий');
  const [lotRkLookup, setLotRkLookup] = useState(true);
  // Сопоставление полей (Этап 14): просмотр карты для выбранной таблицы
  const [fieldMap, setFieldMap] = useState(null);
  const [fieldMapTable, setFieldMapTable] = useState(null);
  const [fieldMapBusy, setFieldMapBusy] = useState(false);
  // Расписание (Этап 14): перекрестная синхронизация задается в планировщик
  const [scheduleType, setScheduleType] = useState('cron');
  const [scheduleValue, setScheduleValue] = useState('0 5 * * *');
  const [scheduling, setScheduling] = useState(false);
  const [checking, setChecking] = useState(false);
  const [running, setRunning] = useState(false);
  const [error, setError] = useState(null);
  const [info, setInfo] = useState(null);

  // Живой лог
  const [liveRuns, setLiveRuns] = useState([]);
  const [activeRunId, setActiveRunId] = useState(null);
  const [entries, setEntries] = useState([]);
  const [summary, setSummary] = useState(null);
  const lastSeqRef = useRef(0);
  const scrollRef = useRef(null);
  const [autoScroll, setAutoScroll] = useState(true);

  // Журнал
  const [runs, setRuns] = useState([]);

  // SQLite (не staging) участвует наравне с серверными СУБД - как источник
  // и как приемник (этап 20: копирование части данных в другую таблицу,
  // в том числе MySQL/MSSQL -> SQLite для тестов)
  const serverKinds = useMemo(
    () =>
      (c) =>
        c.kind === 'mssql' ||
        c.kind === 'mysql' ||
        (c.kind === 'sqlite' && !c.params?.staging),
    []
  );
  const serverConnections = useMemo(() => connections.filter(serverKinds), [connections, serverKinds]);

  const sourceConn = connections.find((c) => String(c.id) === String(sourceId));
  const targetConn = connections.find((c) => String(c.id) === String(targetId));

  useEffect(() => {
    fetchConnections()
      .then((items) => {
        setConnections(items);
        // Автовыбор: источник - MSSQL, иначе MySQL, иначе пользовательский
        // SQLite; приемник - MySQL, иначе MSSQL, иначе SQLite (этап 20)
        const firstMssql = items.find((c) => c.kind === 'mssql');
        const firstMysql = items.find((c) => c.kind === 'mysql');
        const firstSqlite = items.find((c) => c.kind === 'sqlite' && !c.params?.staging);
        const defaultSource = firstMssql || firstMysql || firstSqlite;
        const defaultTarget = firstMysql || firstMssql || firstSqlite;
        if (defaultSource) {
          setSourceId(String(defaultSource.id));
          setSourceDb(defaultSource.params?.database || '');
        }
        if (defaultTarget) {
          setTargetId(String(defaultTarget.id));
          setTargetDb(defaultTarget.params?.database || '');
        }
      })
      .catch((err) => setError(err.message || 'Не удалось загрузить подключения'));
  }, []);

  // ---------- статус таблиц ----------

  const loadStatus = useCallback(async () => {
    if (!sourceId || !targetId) {
      setError('Выберите источник и приемник');
      return;
    }
    setChecking(true);
    setError(null);
    setInfo(null);
    try {
      const report = await fetchCrossStatus(
        { connection_id: Number(sourceId), database: sourceDb || null },
        { connection_id: Number(targetId), database: targetDb || null },
        []
      );
      setTables(report.tables || []);
      setSelected(new Set());
      setInfo(
        'Проверено таблиц: ' +
          (report.tables || []).length +
          '. Отметьте таблицы и запустите синхронизацию.'
      );
    } catch (err) {
      setError((err && (err.message || err.code)) || 'Не удалось проверить статус');
    } finally {
      setChecking(false);
    }
  }, [sourceId, targetId, sourceDb, targetDb]);

  function toggleTable(name) {
    setSelected((prev) => {
      const next = new Set(prev);
      if (next.has(name)) next.delete(name);
      else next.add(name);
      return next;
    });
  }

  // ---------- сопоставление полей (Этап 14) ----------

  async function handleShowFieldMap(tableName) {
    if (!sourceId || !targetId) {
      setError('Выберите источник и приемник');
      return;
    }
    const targetName =
      mode === 'lot_rk'
        ? (sourceConn?.kind === 'mssql' ? lotRkMysqlTable : lotRkMssqlTable)
        : tableName;
    setFieldMapBusy(true);
    setError(null);
    try {
      const report = await fetchCrossFieldMap({
        sourceId: Number(sourceId),
        targetId: Number(targetId),
        table: tableName,
        targetTable: targetName,
        sourceDb: sourceDb || undefined,
        targetDb: targetDb || undefined,
      });
      setFieldMap(report);
      setFieldMapTable(tableName);
    } catch (err) {
      setError((err && (err.message || err.code)) || 'Не удалось получить сопоставление полей');
    } finally {
      setFieldMapBusy(false);
    }
  }

  // ---------- расписание (Этап 14) ----------

  function buildScheduleValue() {
    if (scheduleType === 'once') {
      const moment = new Date(scheduleValue);
      return Number.isNaN(moment.getTime()) ? '' : moment.toISOString();
    }
    return scheduleValue.trim();
  }

  async function handleSchedule() {
    if (!sourceId || !targetId) {
      setError('Выберите источник и приемник');
      return;
    }
    if (mode === 'lot_rk') {
      if (!isLotRkPair(lotRkMysqlTable, lotRkMssqlTable)) {
        setError('Режим lot_rk доступен только для таблицы LotRK (MySQL) <-> ИзвещенияЗаказыНомераИзделий (MSSQL)');
        return;
      }
    }
    const value = buildScheduleValue();
    if (!value) {
      setError('Укажите время запуска (однократно) или cron-выражение');
      return;
    }
    const tables =
      mode === 'lot_rk'
        ? [
            {
              source: sourceConn?.kind === 'mssql' ? lotRkMssqlTable : lotRkMysqlTable,
              target: sourceConn?.kind === 'mssql' ? lotRkMysqlTable : lotRkMssqlTable,
            },
          ]
        : [...selected];
    if (!tables.length) {
      setError('Отметьте хотя бы одну таблицу в статусах');
      return;
    }
    setScheduling(true);
    setError(null);
    try {
      const job = await createJob({
        name:
          'Перекрестная синхронизация ' +
          (mode === 'lot_rk' ? 'LotRK' : tables.length + ' табл.') +
          ' (' + scheduleType + ')',
        type: 'cross_sync',
        connection_id: null,
        payload: {
          source: { connection_id: Number(sourceId), database: sourceDb || null },
          target: { connection_id: Number(targetId), database: targetDb || null },
          tables,
          mode,
          stop_on_error: stopOnError,
          batch_size: Number(batchSize) || 2000,
          limit_rows: Number(limitRows) > 0 ? Number(limitRows) : null,
          ...(mode === 'lot_rk' ? { lot_rk_options: { lookup: lotRkLookup } } : {}),
        },
        schedule_type: scheduleType,
        schedule_value: value,
        enabled: true,
      });
      setInfo(
        'Задание планировщика #' + job.id + ' создано: запуск ' +
        (scheduleType === 'cron' ? 'по cron ' + scheduleValue : scheduleType === 'once' ? 'однократно' : 'по интервалу') +
        '. Управление - на странице «Задания».'
      );
    } catch (err) {
      setError((err && (err.message || err.code)) || 'Не удалось создать задание планировщика');
    } finally {
      setScheduling(false);
    }
  }

  function selectAll() {
    setSelected(new Set(tables.filter((t) => !t.issues?.length || t.recommended_mode).map((t) => t.table)));
  }

  // ---------- запуск ----------

  async function handleRun() {
    if (!sourceId || !targetId) {
      setError('Выберите источник и приемник');
      return;
    }
    if (mode === 'lot_rk') {
      // Этап 14: lot_rk - только для пары LotRK <-> ИзвещенияЗаказыНомераИзделий;
      // остальным таблицам MSSQL - стандартные режимы addrows/full/upsert
      if (!isLotRkPair(lotRkMysqlTable, lotRkMssqlTable)) {
        setError('Режим lot_rk доступен только для таблицы LotRK (MySQL) <-> ИзвещенияЗаказыНомераИзделий (MSSQL)');
        return;
      }
    } else if (selected.size === 0) {
      setError('Отметьте хотя бы одну таблицу');
      return;
    }
    setRunning(true);
    setError(null);
    setInfo(null);
    try {
      // lot_rk: пара таблиц, имена на сторонах различаются (LotRK <-> ИзвещенияЗаказыНомераИзделий)
      const tables =
        mode === 'lot_rk'
          ? [
              {
                source: sourceConn?.kind === 'mssql' ? lotRkMssqlTable : lotRkMysqlTable,
                target: sourceConn?.kind === 'mssql' ? lotRkMysqlTable : lotRkMssqlTable,
              },
            ]
          : [...selected];
      const result = await runCrossSync({
        source: { connection_id: Number(sourceId), database: sourceDb || null },
        target: { connection_id: Number(targetId), database: targetDb || null },
        tables,
        mode,
        stop_on_error: stopOnError,
        batch_size: Number(batchSize) || 2000,
        limit_rows: Number(limitRows) > 0 ? Number(limitRows) : null,
        lot_rk_options: mode === 'lot_rk' ? { lookup: lotRkLookup } : undefined,
      });
      const runIds = (result.runs || []).map((r) => r.run_id);
      setInfo(
        result.message +
          (runIds.length ? ' (прогоны #' + runIds.join(', #') + ')' : '')
      );
      if (result.skipped?.length) {
        setError(
          'Пропущены таблицы: ' +
            result.skipped.map((s) => s.table + ' — ' + s.reason).join('; ')
        );
      }
      await Promise.all([loadLiveRuns(), loadRunsJournal()]);
    } catch (err) {
      setError((err && (err.message || err.code)) || 'Не удалось запустить синхронизацию');
    } finally {
      setRunning(false);
    }
  }

  // ---------- живой лог ----------

  const loadLiveRuns = useCallback(async () => {
    try {
      const data = await fetchCrossLiveLogs();
      setLiveRuns(data.items || []);
    } catch {
      // буфер может быть пуст
    }
  }, []);

  const loadRunsJournal = useCallback(async () => {
    try {
      const data = await fetchCrossRuns();
      setRuns(data.items || []);
    } catch {
      // журнал может быть пуст
    }
  }, []);

  useEffect(() => {
    loadLiveRuns();
    loadRunsJournal();
    const timer = setInterval(() => {
      loadLiveRuns();
      loadRunsJournal();
    }, RUNS_REFRESH_MS);
    return () => clearInterval(timer);
  }, [loadLiveRuns, loadRunsJournal]);

  // Выбранный прогон: последний активный, иначе самый свежий
  useEffect(() => {
    if (activeRunId != null && liveRuns.some((r) => r.run_id === activeRunId)) return;
    const running = liveRuns.find((r) => r.status === 'running');
    setActiveRunId(running ? running.run_id : liveRuns[0]?.run_id ?? null);
  }, [liveRuns, activeRunId]);

  const pollEntries = useCallback(async (runId) => {
    if (runId == null) return;
    try {
      const data = await fetchCrossLiveLogEntries(runId, { afterSeq: lastSeqRef.current });
      lastSeqRef.current = data.summary?.last_seq ?? lastSeqRef.current;
      setSummary(data.summary);
      if (data.items.length) {
        setEntries((prev) => {
          const seen = new Set(prev.map((e) => e.seq));
          const fresh = data.items.filter((e) => !seen.has(e.seq));
          if (!fresh.length) return prev;
          return [...prev, ...fresh].slice(-4000);
        });
      }
    } catch (err) {
      if (err?.response?.status === 404 || err?.code === 'cross_live_log_not_found') {
        lastSeqRef.current = 0;
        setEntries([]);
        setSummary(null);
      }
    }
  }, []);

  useEffect(() => {
    if (activeRunId == null) return;
    lastSeqRef.current = 0;
    setEntries([]);
    setSummary(null);
    pollEntries(activeRunId);
    const timer = setInterval(() => pollEntries(activeRunId), POLL_INTERVAL_MS);
    return () => clearInterval(timer);
  }, [activeRunId, pollEntries]);

  // WebSocket: события cross_log/cross_started/cross_finished тянут строки сразу
  useEffect(() => {
    const unsubscribe = connection.subscribeMessages((event) => {
      const type = event?.type;
      if (!type || !String(type).startsWith('cross_')) return;
      loadLiveRuns();
      loadRunsJournal();
      if (event.cross_run_id != null) {
        pollEntries(event.cross_run_id);
      }
    });
    return unsubscribe;
  }, [loadLiveRuns, loadRunsJournal, pollEntries]);

  useEffect(() => {
    if (autoScroll && scrollRef.current) {
      scrollRef.current.scrollTop = scrollRef.current.scrollHeight;
    }
  }, [entries, autoScroll]);

  // ---------- действия журнала ----------

  async function handleStop(runId) {
    try {
      await stopCrossRun(runId);
      setInfo('Сигнал остановки отправлен (прогон #' + runId + ')');
      loadLiveRuns();
      loadRunsJournal();
    } catch (err) {
      setError((err && (err.message || err.code)) || 'Не удалось остановить прогон');
    }
  }

  async function handleClearJournal() {
    if (!window.confirm('Очистить журнал прогонов (выполняющиеся прогоны сохранятся)?')) return;
    try {
      const result = await clearCrossRuns();
      setInfo('Журнал очищен: удалено прогонов ' + (result.runs ?? 0));
      loadRunsJournal();
    } catch (err) {
      setError((err && (err.message || err.code)) || 'Не удалось очистить журнал');
    }
  }

  async function handleClearLog() {
    if (activeRunId == null) return;
    try {
      await clearCrossLiveLog(activeRunId);
      lastSeqRef.current = 0;
      setEntries([]);
      await loadLiveRuns();
    } catch (err) {
      setError((err && (err.message || err.code)) || 'Не удалось очистить лог');
    }
  }

  const counters = summary?.stats || {};
  const visibleEntries = entries.slice(-MAX_LINES_IN_VIEW);

  return (
    <div className="d-flex flex-column gap-3">
      <div>
        <h1 className="h4 mb-1">MSSQL ↔ MySQL ↔ SQLite: перекрестная синхронизация</h1>
      </div>

      {error && <div className="alert alert-danger py-2 mb-0">{error}</div>}
      {info && <div className="alert alert-success py-2 mb-0">{info}</div>}

      {/* Выбор направлений */}
      <div className="card">
        <div className="card-body">
          <div className="row g-3 align-items-end">
            <div className="col-md-4">
              <label className="form-label form-label-sm">Источник (MSSQL, MySQL или SQLite)</label>
              <select
                className="form-select form-select-sm"
                value={sourceId}
                onChange={(e) => {
                  setSourceId(e.target.value);
                  const conn = connections.find((c) => String(c.id) === e.target.value);
                  setSourceDb(conn?.params?.database || '');
                }}
              >
                <option value="">— выберите —</option>
                {serverConnections.map((c) => (
                  <option key={c.id} value={c.id}>
                    {c.name} ({c.kind.toUpperCase()})
                  </option>
                ))}
              </select>
              <input
                className="form-control form-control-sm mt-1"
                value={sourceDb}
                onChange={(e) => setSourceDb(e.target.value)}
                placeholder="База источника (опционально)"
              />
            </div>
            <div className="col-md-4">
              <label className="form-label form-label-sm">Приемник (MSSQL, MySQL или SQLite)</label>
              <select
                className="form-select form-select-sm"
                value={targetId}
                onChange={(e) => {
                  setTargetId(e.target.value);
                  const conn = connections.find((c) => String(c.id) === e.target.value);
                  setTargetDb(conn?.params?.database || '');
                }}
              >
                <option value="">— выберите —</option>
                {serverConnections.map((c) => (
                  <option key={c.id} value={c.id}>
                    {c.name} ({c.kind.toUpperCase()})
                  </option>
                ))}
              </select>
              <input
                className="form-control form-control-sm mt-1"
                value={targetDb}
                onChange={(e) => setTargetDb(e.target.value)}
                placeholder="База приемника (опционально)"
              />
            </div>
            <div className="col-md-4 d-grid gap-2">
              <button
                type="button"
                className="btn btn-sm btn-outline-primary"
                disabled={checking || !sourceId || !targetId}
                onClick={loadStatus}
              >
                {checking ? 'Проверка...' : 'Проверить статус таблиц'}
              </button>
              <div className="d-flex align-items-center gap-2">
                <select
                  className="form-select form-select-sm"
                  value={mode}
                  onChange={(e) => {
                    const nextMode = e.target.value;
                    setMode(nextMode);
                    // Этап 14: lot_rk - только для пары LotRK <-> ИзвещенияЗаказыНомераИзделий
                    if (nextMode === 'lot_rk') {
                      setLotRkMysqlTable('LotRK');
                      setLotRkMssqlTable('ИзвещенияЗаказыНомераИзделий');
                    }
                  }}
                  title={MODE_HINTS[mode]}
                >
                  <option value="addrows">addrows — дозаливка новых строк</option>
                  <option value="full">full — полная перезаливка</option>
                  <option value="upsert">upsert — обновление и вставка по ключу</option>
                  <option value="lot_rk">lot_rk — LotRK ↔ ИзвещенияЗаказыНомераИзделий</option>
                </select>
                <input
                  className="form-control form-control-sm"
                  type="number"
                  min="1"
                  max="20000"
                  value={batchSize}
                  onChange={(e) => setBatchSize(e.target.value)}
                  title="Размер пакета строк"
                  style={{ maxWidth: 110 }}
                />
              </div>
              <div className="form-check mb-0">
                <input
                  className="form-check-input"
                  type="checkbox"
                  id="cross-stop-on-error"
                  checked={stopOnError}
                  onChange={(e) => setStopOnError(e.target.checked)}
                />
                <label className="form-check-label small" htmlFor="cross-stop-on-error">
                  Остановить при ошибке (первая ошибка строки прерывает прогон)
                </label>
              </div>
              <div className="d-flex align-items-center gap-2">
                <input
                  id="cross-limit-rows"
                  className="form-control form-control-sm"
                  type="number"
                  min="1"
                  value={limitRows}
                  onChange={(e) => setLimitRows(e.target.value)}
                  placeholder="все строки"
                  title="Максимум строк на таблицу (часть данных, например для тестовой таблицы)"
                  style={{ maxWidth: 110 }}
                />
                <label
                  className="form-label small mb-0"
                  htmlFor="cross-limit-rows"
                  title="Максимум строк на таблицу (часть данных, например для тестовой таблицы)"
                >
                  строк на таблицу (часть данных)
                </label>
              </div>
            </div>
          </div>
          {mode === 'lot_rk' && (
            <div className="border rounded p-2 mt-3 small">
              <div className="row g-2 align-items-end">
                <div className="col-md-4">
                  <label className="form-label form-label-sm mb-1" htmlFor="lotrk-mysql-table">
                    Таблица на стороне MySQL (Журнал: ID, LotCode, Numbers, Count, Извещение, Use)
                  </label>
                  <input
                    id="lotrk-mysql-table"
                    className="form-control form-control-sm"
                    value={lotRkMysqlTable}
                    onChange={(e) => setLotRkMysqlTable(e.target.value)}
                  />
                </div>
                <div className="col-md-4">
                  <label className="form-label form-label-sm mb-1" htmlFor="lotrk-mssql-table">
                    Таблица на стороне MSSQL (Код, КодПартииЗаказаRQ, НомераИзделий, Количество)
                  </label>
                  <input
                    id="lotrk-mssql-table"
                    className="form-control form-control-sm"
                    value={lotRkMssqlTable}
                    onChange={(e) => setLotRkMssqlTable(e.target.value)}
                  />
                </div>
                <div className="col-md-4">
                  <div className="form-check mb-0">
                    <input
                      className="form-check-input"
                      type="checkbox"
                      id="lotrk-lookup"
                      checked={lotRkLookup}
                      onChange={(e) => setLotRkLookup(e.target.checked)}
                    />
                    <label className="form-check-label" htmlFor="lotrk-lookup">
                      Обогащение из таблицы «Извещение» (Name→Lot, Customer→Customer, Spc→Nomeklature)
                    </label>
                  </div>
                </div>
              </div>
              <div className="text-muted mt-2">
                Слияние по ключу ID ↔ Код: новые строки переносятся в обе стороны; расхождение
                «Извещение» ↔ «КодПартииИзвещенияRQ» обновляется в MySQL (вместе с Use ← Включить);
                после прогона обновляется контрольная таблица synctablesrq (Sync_Status=100,
                LastSync, Work=false), если она есть на MySQL-сервере.
              </div>
            </div>
          )}
          {sourceConn && targetConn && (
            <div className="small text-muted mt-2">
              Направление: <b>{sourceConn.name}</b> ({sourceConn.kind.toUpperCase()}) →{' '}
              <b>{targetConn.name}</b> ({targetConn.kind.toUpperCase()}).
              {targetConn.read_only && (
                <span className="text-danger"> Приемник открыт в режиме «только чтение».</span>
              )}
            </div>
          )}
        </div>
      </div>

      {/* Статусы таблиц */}
      {tables.length > 0 && (
        <div className="card">
          <div className="card-header d-flex justify-content-between align-items-center gap-2">
            <span className="fw-semibold">Статус таблиц</span>
            <div className="d-flex gap-2">
              <button type="button" className="btn btn-sm btn-outline-secondary" onClick={selectAll}>
                Выбрать все
              </button>
              <button
                type="button"
                className="btn btn-sm btn-outline-secondary"
                onClick={() => setSelected(new Set())}
              >
                Снять выбор
              </button>
              <button
                type="button"
                className="btn btn-sm btn-primary"
                disabled={running || (mode === 'lot_rk' ? !isLotRkPair(lotRkMysqlTable, lotRkMssqlTable) : selected.size === 0)}
                onClick={handleRun}
              >
                {running
                  ? 'Запуск...'
                  : 'Запустить синхронизацию (' + (mode === 'lot_rk' ? 1 : selected.size) + ')'}
              </button>
            </div>
          </div>
          <div className="card-body p-0" style={{ maxHeight: 320, overflow: 'auto' }}>
            <table className="table table-sm table-hover align-middle mb-0">
              <thead>
                <tr>
                  <th style={{ width: 36 }} />
                  <th>Таблица</th>
                  <th>Источник, строк</th>
                  <th>Приемник, строк</th>
                  <th>Статус</th>
                  <th>Режим</th>
                  <th style={{ width: 90 }}>Поля</th>
                  <th>Примечания</th>
                </tr>
              </thead>
              <tbody>
                {tables.map((table) => (
                  <tr key={table.table}>
                    <td>
                      <input
                        className="form-check-input"
                        type="checkbox"
                        checked={selected.has(table.table)}
                        onChange={() => toggleTable(table.table)}
                      />
                    </td>
                    <td className="fw-semibold">{table.table}</td>
                    <td>{table.source_rows ?? '—'}</td>
                    <td>{table.target_rows ?? '—'}</td>
                    <td>
                      {table.sync_percent != null ? (
                        <span
                          className={
                            'badge ' +
                            (table.sync_percent >= 100 && table.sync_percent <= 100.2
                              ? 'text-bg-success'
                              : table.sync_percent > 100.2
                                ? 'text-bg-warning'
                                : 'text-bg-info')
                          }
                        >
                          {table.sync_percent}%
                        </span>
                      ) : (
                        '—'
                      )}
                    </td>
                    <td>
                      {table.recommended_mode ? (
                        <span className="small">{table.recommended_mode}</span>
                      ) : (
                        <span className="small text-success">ok</span>
                      )}
                    </td>
                    <td>
                      <button
                        type="button"
                        className="btn btn-sm btn-outline-secondary"
                        disabled={fieldMapBusy}
                        title="Показать сопоставление полей для этой таблицы"
                        onClick={() => handleShowFieldMap(table.table)}
                      >
                        Поля
                      </button>
                    </td>
                    <td className="small text-muted">
                      {table.issues?.length ? table.issues.join('; ') : ''}
                    </td>
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
        </div>
      )}

      {/* Сопоставление полей (Этап 14): карта полей выбранной таблицы */}
      {fieldMap && (
        <div className="card">
          <div className="card-header d-flex justify-content-between align-items-center gap-2">
            <span className="fw-semibold">
              Сопоставление полей: {fieldMapTable}
              {fieldMap.table && fieldMapTable !== fieldMap.table ? ' (' + fieldMap.table + ')' : ''}
            </span>
            <button
              type="button"
              className="btn-close"
              aria-label="Закрыть"
              onClick={() => setFieldMap(null)}
            />
          </div>
          <div className="card-body">
            <div className="small mb-2">
              Стратегия при прогоне:
              {fieldMap.map_table?.found ? (
                <span className="badge text-bg-success ms-1">map-таблица «{fieldMap.map_table.table}» ({fieldMap.map_table.side === 'source' ? 'источник' : 'приемник'})</span>
              ) : fieldMap.table && String(fieldMap.table).toLowerCase() === 'lotrk' ? (
                <span className="badge text-bg-info ms-1">встроенная карта LotsFields</span>
              ) : fieldMap.positional?.possible ? (
                <span className="badge text-bg-info ms-1">позиционное слияние (getTableFields)</span>
              ) : (
                <span className="badge text-bg-secondary ms-1">по именам колонок</span>
              )}
              {fieldMap.positional?.reason && !fieldMap.positional.possible && (
                <span className="text-warning ms-2">{fieldMap.positional.reason}</span>
              )}
            </div>
            <table className="table table-sm mb-0" style={{ maxWidth: 640 }}>
              <thead>
                <tr>
                  <th>Колонка источника</th>
                  <th>Колонка приемника</th>
                </tr>
              </thead>
              <tbody>
                {(fieldMap.map_table?.found
                  ? Object.entries(fieldMap.map_table.map)
                  : fieldMap.positional?.possible
                    ? Object.entries(fieldMap.positional.map || {})
                    : fieldMap.source_columns.map((name) => {
                        const target = fieldMap.target_columns.find(
                          (t) => t.toLowerCase() === name.toLowerCase()
                        );
                        return [name, target || name];
                      })
                ).map(([source, target]) => (
                  <tr key={source}>
                    <td>{source}</td>
                    <td>{target}</td>
                  </tr>
                ))}
              </tbody>
            </table>
            {!fieldMap.map_table?.found && fieldMap.map_table?.reason && (
              <div className="small text-muted mt-2">
                Map-таблица полей «{fieldMap.map_table.table}»: {fieldMap.map_table.reason}. Задать
                карту можно таблицей с колонками (table_name, source, target) в одной из баз — имя
                задается ключом app_settings cross_sync.field_map_table.
              </div>
            )}
          </div>
        </div>
      )}

      {/* Расписание (Этап 14): перекрестная синхронизация задается в планировщик */}
      <div className="card">
        <div className="card-header fw-semibold">Запуск по расписанию</div>
        <div className="card-body">
          <div className="row g-2 align-items-end">
            <div className="col-md-3">
              <label className="form-label form-label-sm mb-1">Тип расписания</label>
              <select
                className="form-select form-select-sm"
                value={scheduleType}
                onChange={(e) => setScheduleType(e.target.value)}
              >
                <option value="once">Однократно</option>
                <option value="cron">Cron-выражение</option>
                <option value="interval">Интервал</option>
              </select>
            </div>
            <div className="col-md-4">
              {scheduleType === 'once' && (
                <>
                  <label className="form-label form-label-sm mb-1">Дата и время запуска</label>
                  <input
                    type="datetime-local"
                    className="form-control form-control-sm"
                    value={scheduleValue}
                    onChange={(e) => setScheduleValue(e.target.value)}
                  />
                </>
              )}
              {scheduleType === 'cron' && (
                <>
                  <label className="form-label form-label-sm mb-1">Cron (мин час день месяц день недели)</label>
                  <input
                    className="form-control form-control-sm font-monospace"
                    value={scheduleValue}
                    onChange={(e) => setScheduleValue(e.target.value)}
                    placeholder="0 5 * * *"
                  />
                </>
              )}
              {scheduleType === 'interval' && (
                <>
                  <label className="form-label form-label-sm mb-1">Интервал, секунд</label>
                  <input
                    type="number"
                    min="1"
                    className="form-control form-control-sm"
                    value={scheduleValue}
                    onChange={(e) => setScheduleValue(e.target.value)}
                  />
                </>
              )}
            </div>
            <div className="col-md-5">
              <button
                type="button"
                className="btn btn-sm btn-outline-primary"
                disabled={scheduling || !sourceId || !targetId || (mode === 'lot_rk' ? false : selected.size === 0)}
                title="Создать задание планировщика с текущими параметрами (режим, таблицы, режим и batchSize)"
                onClick={handleSchedule}
              >
                {scheduling ? 'Создание...' : 'Создать задание в планировщике'}
              </button>
              <div className="form-text">
                Задание типа cross_sync запускает синхронизацию выбранных таблиц с текущими
                параметрами (режим {mode}{mode === 'lot_rk' ? ', пара LotRK' : ', таблиц: ' + selected.size});
                прогон каждой таблицы пишет отдельную запись журнала.
              </div>
            </div>
          </div>
        </div>
      </div>

      {/* Живой лог */}
      <div className="d-flex flex-column gap-2">
        <div className="d-flex flex-wrap align-items-center gap-2">
          <h2 className="h5 mb-0">Живой лог</h2>
          <select
            className="form-select form-select-sm w-auto"
            value={activeRunId ?? ''}
            onChange={(e) => setActiveRunId(Number(e.target.value) || null)}
          >
            {liveRuns.length === 0 && <option value="">Прогонов нет</option>}
            {liveRuns.map((run) => (
              <option key={run.run_id} value={run.run_id}>
                Прогон #{run.run_id} · {run.task_name} · {run.status}
              </option>
            ))}
          </select>
          {summary?.status && (
            <span className={`badge ${RUN_STATUS_BADGES[summary.status] || 'text-bg-secondary'}`}>
              {RUN_STATUS_LABELS[summary.status] || summary.status}
            </span>
          )}
          {summary?.status === 'running' && activeRunId != null && (
            <button
              type="button"
              className="btn btn-sm btn-outline-danger"
              onClick={() => handleStop(activeRunId)}
            >
              Остановить
            </button>
          )}
          {counters.processed != null && (
            <>
              <span className="badge text-bg-light border">обработано: {counters.processed}</span>
              <span className="badge text-bg-light border">вставлено: {counters.inserted}</span>
              <span className="badge text-bg-light border">обновлено: {counters.updated}</span>
              <span
                className={'badge ' + (counters.failed ? 'text-bg-danger' : 'text-bg-light border')}
              >
                ошибок: {counters.failed}
              </span>
            </>
          )}
          <div className="ms-auto d-flex gap-2">
            <button
              type="button"
              className="btn btn-sm btn-outline-secondary"
              onClick={handleClearLog}
              disabled={activeRunId == null}
            >
              Очистить
            </button>
          </div>
        </div>
        <div
          ref={scrollRef}
          className="border rounded p-2 bg-body font-monospace overflow-auto"
          style={{ fontSize: '0.82rem', minHeight: 160, maxHeight: 300 }}
        >
          {visibleEntries.length === 0 ? (
            <div className="text-muted small p-2">
              Строк пока нет. Запустите перекрестную синхронизацию — процесс появится здесь
              построчно.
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
                <span>
                  {entry.phase ? `[${entry.phase}] ` : ''}
                  {entry.message}
                </span>
              </div>
            ))
          )}
        </div>
        <div className="form-check form-switch ms-1">
          <input
            className="form-check-input"
            type="checkbox"
            role="switch"
            id="cross-autoscroll"
            checked={autoScroll}
            onChange={(e) => setAutoScroll(e.target.checked)}
          />
          <label className="form-check-label small" htmlFor="cross-autoscroll">
            Автопрокрутка
          </label>
        </div>
      </div>

      {/* Журнал прогонов */}
      <div className="card">
        <div className="card-header d-flex justify-content-between align-items-center gap-2">
          <span className="fw-semibold">Журнал прогонов</span>
          <div className="d-flex gap-2">
            <button
              type="button"
              className="btn btn-sm btn-outline-secondary"
              onClick={loadRunsJournal}
            >
              Обновить
            </button>
            <button
              type="button"
              className="btn btn-sm btn-outline-danger"
              onClick={handleClearJournal}
            >
              Очистить журнал
            </button>
          </div>
        </div>
        <div className="card-body p-0">
          {runs.length === 0 ? (
            <div className="p-3 text-muted small">Прогонов пока нет.</div>
          ) : (
            <div className="table-responsive" style={{ maxHeight: 320 }}>
              <table className="table table-sm table-hover align-middle mb-0">
                <thead>
                  <tr>
                    <th>#</th>
                    <th>Таблица</th>
                    <th>Направление</th>
                    <th>Режим</th>
                    <th>Начало</th>
                    <th>Статус</th>
                    <th>Итог</th>
                    <th className="text-end">Действия</th>
                  </tr>
                </thead>
                <tbody>
                  {runs.map((run) => (
                    <tr key={run.id}>
                      <td>{run.id}</td>
                      <td className="fw-semibold">
                        {run.source_table}
                        {run.target_table && run.target_table !== run.source_table
                          ? ' → ' + run.target_table
                          : ''}
                      </td>
                      <td className="small">
                        {run.source_name || '#' + run.source_connection_id} →{' '}
                        {run.target_name || '#' + run.target_connection_id}
                      </td>
                      <td className="small">{run.mode}</td>
                      <td className="small text-nowrap">
                        {run.started_at ? new Date(run.started_at).toLocaleString('ru-RU') : '—'}
                      </td>
                      <td>
                        <span
                          className={'badge ' + (RUN_STATUS_BADGES[run.status] || 'text-bg-secondary')}
                        >
                          {RUN_STATUS_LABELS[run.status] || run.status}
                        </span>
                      </td>
                      <td className="small text-truncate" style={{ maxWidth: 220 }}>
                        {run.message || '—'}
                      </td>
                      <td className="text-end text-nowrap">
                        {run.status === 'running' && (
                          <button
                            type="button"
                            className="btn btn-sm btn-outline-danger me-1"
                            onClick={() => handleStop(run.id)}
                          >
                            Остановить
                          </button>
                        )}
                        {run.id === activeRunId && (
                          <span className="small text-muted">открыт в логе</span>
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
    </div>
  );
}
