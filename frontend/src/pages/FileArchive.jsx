import { useCallback, useEffect, useMemo, useState } from 'react';
import {
  archiveFiles,
  createFileArchiveJob,
  fetchFileArchiveJobs,
  previewFileArchive,
  restoreFiles,
  runJobNow,
  setJobEnabled,
} from '../api/fileArchive.js';
import { fetchConnections } from '../api/connections.js';
import { fetchMachines } from '../api/measureFiles.js';

// Страница «Архив файлов» (по образцу Transat_Archive): отправка файлов
// установок в архив (строки данных -> <таблица>_archive, флаг Archive = 1 в
// saunders/files) и возврат обратно. Автоматизация: старше N месяцев и/или
// оставить N свежих файлов установки, запуск вручную или заданием
// планировщика (тип file_archive). Каждая операция журналируется
// (operation_log), ошибки идут в error_log и Rocket.Chat.

function errorMessage(err, fallback) {
  return err?.response?.data?.error?.message || err?.message || fallback;
}

function outcomeBadge(outcome, direction) {
  if (outcome.moved) {
    return (
      <span className="badge text-bg-success">
        {direction === 'restore' ? 'возвращено' : 'в архиве ок'}
      </span>
    );
  }
  return <span className="badge text-bg-danger">ошибка</span>;
}

export default function FileArchive() {
  const [connections, setConnections] = useState([]);
  const [connectionId, setConnectionId] = useState('');
  const [database, setDatabase] = useState('');

  // Направление: 'archive' - отправка в архив, 'restore' - возврат
  const [direction, setDirection] = useState('archive');

  // Параметры отбора: старше N месяцев / оставить N свежих файлов
  const [olderThanMonths, setOlderThanMonths] = useState(12);
  const [keepLast, setKeepLast] = useState(500);
  const [machineName, setMachineName] = useState('');
  const [machineType, setMachineType] = useState('');
  const [autoCreate, setAutoCreate] = useState(false);
  const [stopOnError, setStopOnError] = useState(false);

  const [machines, setMachines] = useState([]);
  const [machineTypes, setMachineTypes] = useState([]);

  // Предпросмотр / результат прогона
  const [preview, setPreview] = useState(null);
  const [selectedIds, setSelectedIds] = useState(new Set());
  const [result, setResult] = useState(null);

  // Автоматизация: задание планировщика
  const [jobs, setJobs] = useState([]);
  const [jobName, setJobName] = useState('');
  const [jobScheduleType, setJobScheduleType] = useState('cron');
  const [jobCron, setJobCron] = useState('0 3 * * *');
  const [jobIntervalHours, setJobIntervalHours] = useState(24);

  const [loading, setLoading] = useState(false);
  const [running, setRunning] = useState(false);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState('');
  const [notice, setNotice] = useState('');

  const serverConnections = useMemo(
    () =>
      connections.filter(
        (item) =>
          (item.kind === 'mysql' || item.kind === 'mssql' || item.kind === 'sqlite') &&
          !item.params?.staging
      ),
    [connections]
  );

  const loadConnections = useCallback(async () => {
    try {
      const items = await fetchConnections();
      setConnections(items);
      const first = items.find(
        (item) =>
          (item.kind === 'mysql' || item.kind === 'mssql' || item.kind === 'sqlite') &&
          !item.params?.staging
      );
      if (first) setConnectionId((current) => current || String(first.id));
    } catch (err) {
      setError(errorMessage(err, 'Не удалось загрузить список подключений'));
    }
  }, []);

  const loadMachines = useCallback(async (connId, db) => {
    if (!connId) {
      setMachines([]);
      setMachineTypes([]);
      return;
    }
    try {
      const data = await fetchMachines(connId, { database: db || undefined });
      setMachines(data.items || []);
      const types = [];
      for (const machine of data.items || []) {
        if (machine.type && !types.includes(machine.type)) types.push(machine.type);
      }
      setMachineTypes(types);
    } catch {
      setMachines([]);
      setMachineTypes([]);
    }
  }, []);

  const loadJobs = useCallback(async () => {
    try {
      setJobs(await fetchFileArchiveJobs());
    } catch {
      setJobs([]);
    }
  }, []);

  useEffect(() => {
    loadConnections();
    loadJobs();
  }, [loadConnections, loadJobs]);

  useEffect(() => {
    loadMachines(connectionId, database);
    setPreview(null);
    setResult(null);
    setSelectedIds(new Set());
  }, [connectionId, database, loadMachines]);

  const toggleSelected = (fileId) => {
    setSelectedIds((current) => {
      const next = new Set(current);
      const key = String(fileId);
      if (next.has(key)) next.delete(key);
      else next.add(key);
      return next;
    });
  };

  const refreshPreview = useCallback(
    async (connId, db, directionValue) => {
      // Обновление предпросмотра после прогона: не трогает панель результатов
      try {
        const data = await previewFileArchive(connId, {
          database: db,
          olderThanMonths,
          keepLast,
          machineName,
          machineType,
          direction: directionValue,
        });
        setPreview(data);
        setSelectedIds(new Set());
      } catch {
        setPreview(null);
      }
    },
    [olderThanMonths, keepLast, machineName, machineType]
  );

  const handlePreview = async () => {
    if (!connectionId) return;
    setLoading(true);
    setError('');
    setNotice('');
    setResult(null);
    try {
      const data = await previewFileArchive(connectionId, {
        database,
        olderThanMonths,
        keepLast,
        machineName,
        machineType,
        direction,
      });
      setPreview(data);
      setSelectedIds(new Set());
      if (!data.candidates.length) {
        setNotice(
          direction === 'archive'
            ? 'Нет файлов, попадающих под параметры (учтите фильтры и флаги Archive)'
            : 'Архивных файлов под фильтрами не найдено'
        );
      }
    } catch (err) {
      setError(errorMessage(err, 'Не удалось получить предпросмотр'));
    } finally {
      setLoading(false);
    }
  };

  const handleRun = async (dryRun) => {
    if (!connectionId) return;
    setRunning(true);
    setError('');
    setNotice('');
    try {
      const fileIds = [...selectedIds];
      const common = {
        database,
        olderThanMonths,
        keepLast,
        machineName,
        machineType,
        fileIds,
        stopOnError,
      };
      const data =
        direction === 'archive'
          ? await archiveFiles(connectionId, { ...common, dryRun, autoCreate })
          : await restoreFiles(connectionId, { ...common, dryRun });
      setResult(data);
      const failedText = data.failed ? `, ошибок: ${data.failed}` : '';
      setNotice(
        dryRun
          ? `Пробный прогон: кандидатов ${data.candidates.length}, строк данных ${data.rows}${failedText}`
          : `Готово: перемещено ${data.moved} файлов, строк данных ${data.rows}${failedText}`
      );
      // Состояние БД изменилось - обновляем справочник и предпросмотр,
      // панель результатов сохраняется
      loadMachines(connectionId, database);
      if (preview && !dryRun) {
        refreshPreview(connectionId, database, direction);
      }
      if (!dryRun) {
        loadJobs();
      }
    } catch (err) {
      setError(errorMessage(err, 'Не удалось выполнить операцию'));
    } finally {
      setRunning(false);
    }
  };

  const handleCreateJob = async () => {
    if (!connectionId) return;
    setBusy(true);
    setError('');
    setNotice('');
    try {
      const name =
        jobName.trim() ||
        `Архивация файлов (подключение ${connectionId})`;
      const scheduleValue =
        jobScheduleType === 'cron'
          ? jobCron.trim()
          : String(Math.max(300, Math.round(Number(jobIntervalHours) * 3600) || 86400));
      await createFileArchiveJob(connectionId, {
        name,
        scheduleType: jobScheduleType === 'cron' ? 'cron' : 'interval',
        scheduleValue,
        database,
        olderThanMonths,
        keepLast,
        machineName,
        machineType,
        autoCreate,
        stopOnError,
        enabled: true,
      });
      setNotice(`Задание "${name}" создано: расписание ${jobScheduleType === 'cron' ? jobCron : jobIntervalHours + ' ч'}`);
      setJobName('');
      loadJobs();
    } catch (err) {
      setError(errorMessage(err, 'Не удалось создать задание'));
    } finally {
      setBusy(false);
    }
  };

  const handleRunJob = async (jobId) => {
    setBusy(true);
    setError('');
    try {
      await runJobNow(jobId);
      setNotice('Задание запущено; ход выполнения - на вкладке «Задания»');
    } catch (err) {
      setError(errorMessage(err, 'Не удалось запустить задание'));
    } finally {
      setBusy(false);
    }
  };

  const handleToggleJob = async (job, enabled) => {
    setBusy(true);
    try {
      await setJobEnabled(job.id, enabled);
      loadJobs();
    } catch (err) {
      setError(errorMessage(err, 'Не удалось переключить задание'));
    } finally {
      setBusy(false);
    }
  };

  const candidates = preview?.candidates || [];
  const outcomes = result?.outcomes || [];

  return (
    <div className="d-flex flex-column gap-3">
      <div className="card">
        <div className="card-header fw-semibold">Архив файлов установок</div>
        <div className="card-body">
          <p className="text-muted small mb-3">
            Перенос файлов установок в архив по образцу Transat_Archive: строки данных файла
            копируются в таблицы <code>&lt;таблица&gt;_archive</code> и удаляются из основных, журнал
            <code> saunders</code> и метаданные <code>files</code> получают флаг <code>Archive = 1</code>.
            Возврат выполняет обратное перемещение. Saunders (W2200) переносит все таблицы файла,
            Transat - transat и таблицы драйвера TTS100. Каждая операция журналируется, ошибки
            отправляются в журнал ошибок и Rocket.Chat (категория <code>file_archive</code>).
          </p>
          <div className="row g-2 align-items-end">
            <div className="col-md-3">
              <label className="form-label form-label-sm mb-1">Подключение</label>
              <select
                className="form-select form-select-sm"
                value={connectionId}
                onChange={(event) => setConnectionId(event.target.value)}
              >
                <option value="">Выберите подключение</option>
                {serverConnections.map((item) => (
                  <option key={item.id} value={String(item.id)}>
                    {item.name} ({item.kind})
                  </option>
                ))}
              </select>
            </div>
            <div className="col-md-2">
              <label className="form-label form-label-sm mb-1">База (опционально)</label>
              <input
                type="text"
                className="form-control form-control-sm"
                value={database}
                placeholder="имя БД"
                onChange={(event) => setDatabase(event.target.value)}
              />
            </div>
            <div className="col-md-7">
              <div className="btn-group btn-group-sm" role="group" aria-label="Направление перемещения">
                <button
                  type="button"
                  className={'btn btn-outline-primary' + (direction === 'archive' ? ' active' : '')}
                  onClick={() => setDirection('archive')}
                >
                  Отправка в архив
                </button>
                <button
                  type="button"
                  className={'btn btn-outline-primary' + (direction === 'restore' ? ' active' : '')}
                  onClick={() => setDirection('restore')}
                >
                  Возврат из архива
                </button>
              </div>
            </div>
          </div>
        </div>
      </div>

      <div className="card">
        <div className="card-header fw-semibold">Параметры отбора</div>
        <div className="card-body">
          <div className="row g-2 align-items-end mb-2">
            <div className="col-md-2">
              <label className="form-label form-label-sm mb-1">Старше, месяцев</label>
              <input
                type="number"
                min="0"
                max="1200"
                className="form-control form-control-sm"
                value={olderThanMonths}
                onChange={(event) => setOlderThanMonths(event.target.value)}
                title="0 - возраст не учитывается"
                disabled={direction === 'restore'}
              />
            </div>
            <div className="col-md-2">
              <label className="form-label form-label-sm mb-1">Оставить свежих файлов</label>
              <input
                type="number"
                min="0"
                max="1000000"
                className="form-control form-control-sm"
                value={keepLast}
                onChange={(event) => setKeepLast(event.target.value)}
                title="0 - не ограничивать; N - оставить N свежих файлов каждой установки в основной таблице"
                disabled={direction === 'restore'}
              />
            </div>
            <div className="col-md-3">
              <label className="form-label form-label-sm mb-1">Установка</label>
              <select
                className="form-select form-select-sm"
                value={machineName}
                onChange={(event) => setMachineName(event.target.value)}
              >
                <option value="">Все установки</option>
                {machines.map((machine) => (
                  <option key={machine.name} value={machine.name}>
                    {machine.name}
                  </option>
                ))}
              </select>
            </div>
            <div className="col-md-2">
              <label className="form-label form-label-sm mb-1">Тип установки</label>
              <select
                className="form-select form-select-sm"
                value={machineType}
                onChange={(event) => setMachineType(event.target.value)}
              >
                <option value="">Все типы</option>
                {machineTypes.map((type) => (
                  <option key={type} value={type}>
                    {type}
                  </option>
                ))}
              </select>
            </div>
            <div className="col-md-3 d-flex flex-column gap-1">
              {direction === 'archive' && (
                <div className="form-check form-check-sm m-0">
                  <input
                    id="auto-create"
                    type="checkbox"
                    className="form-check-input"
                    checked={autoCreate}
                    onChange={(event) => setAutoCreate(event.target.checked)}
                  />
                  <label className="form-check-label small" htmlFor="auto-create">
                    Создавать недостающие таблицы _archive
                  </label>
                </div>
              )}
              <div className="form-check form-check-sm m-0">
                <input
                  id="stop-on-error"
                  type="checkbox"
                  className="form-check-input"
                  checked={stopOnError}
                  onChange={(event) => setStopOnError(event.target.checked)}
                />
                <label className="form-check-label small" htmlFor="stop-on-error">
                  Прерывать при первой ошибке файла
                </label>
              </div>
            </div>
          </div>

          {error && <div className="alert alert-danger py-2 mb-2">{error}</div>}
          {notice && !error && <div className="alert alert-success py-2 mb-2">{notice}</div>}
          {direction === 'restore' && (
            <p className="text-muted small mb-2">
              Возврат: возраст и «оставить свежих» не применяются - вернуться могут все архивные
              файлы (Archive ≠ 0) под фильтрами установки; отметьте нужные галочками или верните
              всех.
            </p>
          )}

          <div className="d-flex flex-wrap gap-2">
            <button
              type="button"
              className="btn btn-sm btn-outline-secondary"
              onClick={handlePreview}
              disabled={!connectionId || loading || running}
            >
              {loading ? 'Загрузка...' : 'Предпросмотр'}
            </button>
            <button
              type="button"
              className="btn btn-sm btn-outline-primary"
              onClick={() => handleRun(true)}
              disabled={!connectionId || running}
              title="Пробный прогон: только отчет, без изменения БД"
            >
              Пробный прогон (dry run)
            </button>
            <button
              type="button"
              className={
                'btn btn-sm ' + (direction === 'archive' ? 'btn-primary' : 'btn-outline-success')
              }
              onClick={() => handleRun(false)}
              disabled={!connectionId || running}
            >
              {running
                ? 'Выполнение...'
                : direction === 'archive'
                  ? 'Отправить в архив'
                  : 'Вернуть из архива'}
            </button>
          </div>
        </div>
      </div>

      {candidates.length > 0 && (
        <div className="card">
          <div className="card-header d-flex justify-content-between align-items-center">
            <span className="fw-semibold">
              Кандидаты ({direction === 'archive' ? 'в архив' : 'из архива'})
            </span>
            <span className="badge text-bg-secondary">{candidates.length} файлов</span>
          </div>
          <div className="card-body">
            <p className="text-muted small">
              Отметьте файлы для ручного выбора (параметры возраста и «оставить свежих» тогда не
              применяются к отмеченным); без отметки операция выполняется по параметрам отбора
              для всех кандидатов.
            </p>
            <div className="table-responsive" style={{ maxHeight: 360, overflowY: 'auto' }}>
              <table className="table table-sm table-hover align-middle mb-0">
                <thead>
                  <tr>
                    <th style={{ width: 34 }}></th>
                    <th>File_ID</th>
                    <th>Имя файла</th>
                    <th>Дата</th>
                    <th>Установка</th>
                    <th>Тип</th>
                    <th>Причина отбора</th>
                  </tr>
                </thead>
                <tbody>
                  {candidates.map((item, index) => {
                    const key = String(item.file_id);
                    return (
                      <tr key={`${key}-${index}`}>
                        <td>
                          <input
                            type="checkbox"
                            className="form-check-input"
                            checked={selectedIds.has(key)}
                            onChange={() => toggleSelected(item.file_id)}
                            aria-label={`Выбрать файл ${item.filename}`}
                          />
                        </td>
                        <td className="font-monospace">{item.file_id}</td>
                        <td className="fw-semibold">{item.filename}</td>
                        <td>{item.date || '—'}</td>
                        <td>{item.machine_name || '—'}</td>
                        <td>{item.machine_type || '—'}</td>
                        <td className="small text-muted">{item.reason || '—'}</td>
                      </tr>
                    );
                  })}
                </tbody>
              </table>
            </div>
          </div>
        </div>
      )}

      {result && (
        <div className="card">
          <div className="card-header d-flex justify-content-between align-items-center">
            <span className="fw-semibold">Результат операции</span>
            <span className="d-flex gap-2">
              <span className="badge text-bg-secondary">
                {result.dry_run ? 'пробный прогон' : 'выполнено'}
              </span>
              <span className="badge text-bg-primary">перемещено: {result.moved}</span>
              <span className="badge text-bg-danger">ошибок: {result.failed}</span>
              <span className="badge text-bg-secondary">строк: {result.rows}</span>
              <span className="badge text-bg-secondary">{result.duration_ms} мс</span>
            </span>
          </div>
          <div className="card-body">
            {outcomes.length === 0 ? (
              <p className="text-muted small mb-0">
                Кандидатов не было - менять нечего. Проверьте параметры отбора и фильтры установки.
              </p>
            ) : (
              <div className="table-responsive" style={{ maxHeight: 360, overflowY: 'auto' }}>
                <table className="table table-sm table-hover align-middle mb-0">
                  <thead>
                    <tr>
                      <th>File_ID</th>
                      <th>Имя файла</th>
                      <th>Установка</th>
                      <th>Тип</th>
                      <th>Строк</th>
                      <th>Таблицы (строк)</th>
                      <th>Статус</th>
                      <th>Ошибка</th>
                    </tr>
                  </thead>
                  <tbody>
                    {outcomes.map((item, index) => (
                      <tr key={`${String(item.file_id)}-${index}`}>
                        <td className="font-monospace">{item.file_id}</td>
                        <td className="fw-semibold">{item.filename}</td>
                        <td>{item.machine_name || '—'}</td>
                        <td>{item.machine_type || '—'}</td>
                        <td>{item.rows}</td>
                        <td className="small">
                          {Object.entries(item.tables || {})
                            .map(([table, rows]) => `${table}: ${rows}`)
                            .join(', ') || '—'}
                        </td>
                        <td>{outcomeBadge(item, result.direction)}</td>
                        <td className="small text-danger">{item.error || ''}</td>
                      </tr>
                    ))}
                  </tbody>
                </table>
              </div>
            )}
          </div>
        </div>
      )}

      <div className="card">
        <div className="card-header fw-semibold">Автоматизация</div>
        <div className="card-body">
          <p className="text-muted small">
            Задание планировщика (тип <code>file_archive</code>) отправляет в архив файлы по
            текущим параметрам отбора по расписанию: например, «старше {olderThanMonths || 0} мес.,
            оставить {keepLast || 0} свежих». Прогон пишет журнал операций и журнал ошибок,
            сводка - в запусках задания (вкладка «Задания»).
          </p>
          <div className="row g-2 align-items-end mb-2">
            <div className="col-md-3">
              <label className="form-label form-label-sm mb-1">Имя задания</label>
              <input
                type="text"
                className="form-control form-control-sm"
                value={jobName}
                placeholder="Архивация файлов установок"
                onChange={(event) => setJobName(event.target.value)}
              />
            </div>
            <div className="col-md-2">
              <label className="form-label form-label-sm mb-1">Расписание</label>
              <select
                className="form-select form-select-sm"
                value={jobScheduleType}
                onChange={(event) => setJobScheduleType(event.target.value)}
              >
                <option value="cron">Cron-выражение</option>
                <option value="interval">Интервал</option>
              </select>
            </div>
            {jobScheduleType === 'cron' ? (
              <div className="col-md-3">
                <label className="form-label form-label-sm mb-1">Cron</label>
                <input
                  type="text"
                  className="form-control form-control-sm font-monospace"
                  value={jobCron}
                  onChange={(event) => setJobCron(event.target.value)}
                  title="Например: 0 3 * * * - ежедневно в 03:00"
                />
              </div>
            ) : (
              <div className="col-md-3">
                <label className="form-label form-label-sm mb-1">Интервал, часов</label>
                <input
                  type="number"
                  min="1"
                  className="form-control form-control-sm"
                  value={jobIntervalHours}
                  onChange={(event) => setJobIntervalHours(event.target.value)}
                />
              </div>
            )}
            <div className="col-md-2 d-flex align-items-end">
              <button
                type="button"
                className="btn btn-sm btn-primary w-100"
                onClick={handleCreateJob}
                disabled={!connectionId || busy}
              >
                {busy ? 'Сохранение...' : 'Создать задание'}
              </button>
            </div>
          </div>

          {jobs.length > 0 && (
            <div className="table-responsive">
              <table className="table table-sm table-hover align-middle mb-0">
                <thead>
                  <tr>
                    <th>Имя</th>
                    <th>Расписание</th>
                    <th>Параметры отбора</th>
                    <th>Следующий запуск</th>
                    <th>Вкл.</th>
                    <th></th>
                  </tr>
                </thead>
                <tbody>
                  {jobs.map((job) => (
                    <tr key={job.id}>
                      <td className="fw-semibold">{job.name}</td>
                      <td className="font-monospace small">
                        {job.schedule_type === 'cron'
                          ? job.schedule_value
                          : `каждые ${Math.round(Number(job.schedule_value) / 3600)} ч`}
                      </td>
                      <td className="small text-muted">
                        старше {job.payload?.older_than_months ?? 0} мес., оставить{' '}
                        {job.payload?.keep_last ?? 0}
                        {job.payload?.machine_name ? `, ${job.payload.machine_name}` : ''}
                        {job.payload?.machine_type ? `, тип ${job.payload.machine_type}` : ''}
                      </td>
                      <td className="small">{job.next_run || '—'}</td>
                      <td>
                        <div className="form-check form-switch m-0">
                          <input
                            type="checkbox"
                            className="form-check-input"
                            checked={job.enabled}
                            onChange={(event) => handleToggleJob(job, event.target.checked)}
                            aria-label={`Включить задание ${job.name}`}
                          />
                        </div>
                      </td>
                      <td className="text-end">
                        <button
                          type="button"
                          className="btn btn-sm btn-outline-secondary"
                          onClick={() => handleRunJob(job.id)}
                          disabled={busy}
                        >
                          Запустить сейчас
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
    </div>
  );
}
