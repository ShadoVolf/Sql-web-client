import { useCallback, useEffect, useMemo, useState } from 'react';
import {
  archiveProtocols,
  previewPsiArchive,
  restoreProtocols,
} from '../api/psiArchive.js';
import { fetchConnections } from '../api/connections.js';

// Страница «Архив ПСИ | Протоколы»: перенос выбранных протоколов
// приемо-сдаточных испытаний из psidata/psidatatemp в архивные таблицы
// и возврат обратно (по образцу Transat_Archive, но в архив идут ТОЛЬКО
// выбранные протоколы - авто-отбора по возрасту нет). Обе таблицы
// архивируются одновременно по одному ключу. Каждая операция
// журналируется (operation_log), ошибки идут в error_log и Rocket.Chat.

function errorMessage(err, fallback) {
  return err?.response?.data?.error?.message || err?.message || fallback;
}

function outcomeBadge(outcome, dryRun) {
  if (dryRun) {
    return <span className="badge text-bg-secondary">пробный прогон</span>;
  }
  if (outcome.moved) {
    return <span className="badge text-bg-success">перенесено</span>;
  }
  if (outcome.error) {
    return <span className="badge text-bg-danger">ошибка</span>;
  }
  return <span className="badge text-bg-secondary">—</span>;
}

export default function PsiArchive() {
  const [connections, setConnections] = useState([]);
  const [connectionId, setConnectionId] = useState('');
  const [database, setDatabase] = useState('');

  // Таблицы и ключ: psidata | psidatatemp -> *_archive, ключ авто
  const [dataTable, setDataTable] = useState('psidata');
  const [dataArchiveTable, setDataArchiveTable] = useState('psidata_archive');
  const [tempTable, setTempTable] = useState('psidatatemp');
  const [tempArchiveTable, setTempArchiveTable] = useState('psidatatemp_archive');
  const [keyColumn, setKeyColumn] = useState('');

  // Направление: 'archive' - отправка в архив, 'restore' - возврат
  const [direction, setDirection] = useState('archive');

  const [autoCreate, setAutoCreate] = useState(false);
  const [stopOnError, setStopOnError] = useState(false);

  // Предпросмотр / результат прогона
  const [preview, setPreview] = useState(null);
  const [selectedIds, setSelectedIds] = useState(new Set());
  const [result, setResult] = useState(null);

  const [loading, setLoading] = useState(false);
  const [running, setRunning] = useState(false);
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

  useEffect(() => {
    loadConnections();
  }, [loadConnections]);

  useEffect(() => {
    setPreview(null);
    setResult(null);
    setSelectedIds(new Set());
    setError('');
    setNotice('');
  }, [
    connectionId,
    database,
    dataTable,
    dataArchiveTable,
    tempTable,
    tempArchiveTable,
    keyColumn,
    direction,
  ]);

  const tablesPayload = useMemo(() => {
    const tables = {};
    if (dataTable && dataTable !== 'psidata') tables.psidata = dataTable;
    if (dataArchiveTable && dataArchiveTable !== 'psidata_archive') {
      tables.psidata_archive = dataArchiveTable;
    }
    if (tempTable && tempTable !== 'psidatatemp') tables.psidatatemp = tempTable;
    if (tempArchiveTable && tempArchiveTable !== 'psidatatemp_archive') {
      tables.psidatatemp_archive = tempArchiveTable;
    }
    return tables;
  }, [dataTable, dataArchiveTable, tempTable, tempArchiveTable]);

  const toggleSelected = (rowId) => {
    setSelectedIds((current) => {
      const next = new Set(current);
      const key = String(rowId);
      if (next.has(key)) next.delete(key);
      else next.add(key);
      return next;
    });
  };

  const toggleSelectAll = () => {
    const candidates = preview?.candidates || [];
    setSelectedIds((current) => {
      if (current.size > 0 && current.size === candidates.length) return new Set();
      return new Set(candidates.map((item) => String(item.row_id)));
    });
  };

  const refreshPreview = useCallback(
    async (connId, db, directionValue) => {
      // Обновление предпросмотра после прогона: панель результатов сохраняется
      try {
        const data = await previewPsiArchive(connId, {
          database: db,
          tables: tablesPayload,
          keyColumn,
          direction: directionValue,
        });
        setPreview(data);
        setSelectedIds(new Set());
      } catch {
        setPreview(null);
      }
    },
    [tablesPayload, keyColumn]
  );

  const handlePreview = async () => {
    if (!connectionId) return;
    setLoading(true);
    setError('');
    setNotice('');
    setResult(null);
    try {
      const data = await previewPsiArchive(connectionId, {
        database,
        tables: tablesPayload,
        keyColumn,
        direction,
      });
      setPreview(data);
      setSelectedIds(new Set());
      if (!data.candidates.length) {
        setNotice(
          direction === 'archive'
            ? `В таблице «${dataTable}» строк не найдено (проверьте имя таблицы и базы)`
            : `Архив пуст: таблица «${dataArchiveTable}» не найдена или строк в ней нет`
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
    const rowIds = [...selectedIds];
    if (rowIds.length === 0) {
      setError('Отметьте галочками протоколы для переноса: в архив идут только выбранные протоколы');
      return;
    }
    setRunning(true);
    setError('');
    setNotice('');
    try {
      const common = {
        database,
        tables: tablesPayload,
        keyColumn,
        rowIds,
        stopOnError,
      };
      const data =
        direction === 'archive'
          ? await archiveProtocols(connectionId, { ...common, dryRun, autoCreate })
          : await restoreProtocols(connectionId, { ...common, dryRun });
      setResult(data);
      const failedText = data.failed ? `, ошибок: ${data.failed}` : '';
      setNotice(
        dryRun
          ? `Пробный прогон: выбранных ${rowIds.length}, строк данных ${data.rows}${failedText}`
          : `Готово: перемещено ${data.moved} из ${rowIds.length}, строк данных ${data.rows}${failedText}`
      );
      if (preview && !dryRun) {
        refreshPreview(connectionId, database, direction);
      }
    } catch (err) {
      setError(errorMessage(err, 'Не удалось выполнить операцию'));
    } finally {
      setRunning(false);
    }
  };

  const candidates = preview?.candidates || [];
  const outcomes = result?.outcomes || [];
  const displayColumns = useMemo(() => {
    const first = candidates[0];
    return first ? Object.keys(first.display || {}) : [];
  }, [candidates]);
  const selectedCount = selectedIds.size;
  const allSelected = candidates.length > 0 && selectedCount === candidates.length;

  return (
    <div className="d-flex flex-column gap-3">
      <div className="card">
        <div className="card-header fw-semibold">Архив ПСИ | Протоколы</div>
        <div className="card-body">
          <p className="text-muted small mb-3">
            Перенос выбранных протоколов приемо-сдаточных испытаний в архив по образцу
            Transat_Archive: строки выбранного протокола копируются из{' '}
            <code>{dataTable || 'psidata'}</code> и{' '}
            <code>{tempTable || 'psidatatemp'}</code> в{' '}
            <code>{dataArchiveTable || 'psidata_archive'}</code> и{' '}
            <code>{tempArchiveTable || 'psidatatemp_archive'}</code> и удаляются из
            основных таблиц; возврат выполняет обратное перемещение. Обе таблицы
            архивируются по одному ключу - автоопределение ищет общий естественный
            ключ psidata и psidatatemp (ProtNum / File_ID), иначе первичный ключ
            или <code>ID</code>. В архив идут только протоколы, отмеченные
            галочками, - авто-отбора по возрасту нет. Каждая операция
            журналируется, ошибки отправляются в журнал ошибок и Rocket.Chat
            (категория{' '}
            <code>psi_archive</code>).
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
          <div className="row g-2 align-items-end mt-1">
            <div className="col-md-3">
              <label className="form-label form-label-sm mb-1">Таблица данных</label>
              <input
                type="text"
                className="form-control form-control-sm"
                value={dataTable}
                onChange={(event) => setDataTable(event.target.value)}
              />
            </div>
            <div className="col-md-3">
              <label className="form-label form-label-sm mb-1">Архив данных</label>
              <input
                type="text"
                className="form-control form-control-sm"
                value={dataArchiveTable}
                onChange={(event) => setDataArchiveTable(event.target.value)}
              />
            </div>
            <div className="col-md-3">
              <label className="form-label form-label-sm mb-1">Таблица temp</label>
              <input
                type="text"
                className="form-control form-control-sm"
                value={tempTable}
                onChange={(event) => setTempTable(event.target.value)}
              />
            </div>
            <div className="col-md-3">
              <label className="form-label form-label-sm mb-1">Архив temp</label>
              <input
                type="text"
                className="form-control form-control-sm"
                value={tempArchiveTable}
                onChange={(event) => setTempArchiveTable(event.target.value)}
              />
            </div>
          </div>
          <div className="row g-2 align-items-end mt-1">
            <div className="col-md-3">
              <label className="form-label form-label-sm mb-1">Ключ (пусто = авто)</label>
              <input
                type="text"
                className="form-control form-control-sm"
                value={keyColumn}
                placeholder="авто: ProtNum / File_ID / ID"
                onChange={(event) => setKeyColumn(event.target.value)}
              />
            </div>
            <div className="col-md-9 d-flex flex-column gap-1 align-items-end">
              <div className="d-flex gap-3">
                {direction === 'archive' && (
                  <div className="form-check form-check-sm m-0">
                    <input
                      id="psi-auto-create"
                      type="checkbox"
                      className="form-check-input"
                      checked={autoCreate}
                      onChange={(event) => setAutoCreate(event.target.checked)}
                    />
                    <label className="form-check-label small" htmlFor="psi-auto-create">
                      Создавать архивные таблицы
                    </label>
                  </div>
                )}
                <div className="form-check form-check-sm m-0">
                  <input
                    id="psi-stop-on-error"
                    type="checkbox"
                    className="form-check-input"
                    checked={stopOnError}
                    onChange={(event) => setStopOnError(event.target.checked)}
                  />
                  <label className="form-check-label small" htmlFor="psi-stop-on-error">
                    Прерывать при первой ошибке
                  </label>
                </div>
              </div>
            </div>
          </div>
          {preview && (
            <p className="text-muted small mb-0 mt-2">
              Ключ: <code>{preview.key_column}</code>; пары таблиц:{' '}
              {preview.tables.map((pair) => `${pair.main} → ${pair.archive}`).join(', ')}
            </p>
          )}
        </div>
      </div>

      <div className="card">
        <div className="card-header fw-semibold">Выбор протоколов</div>
        <div className="card-body">
          {error && <div className="alert alert-danger py-2 mb-2">{error}</div>}
          {notice && !error && <div className="alert alert-success py-2 mb-2">{notice}</div>}
          {direction === 'restore' && (
            <p className="text-muted small mb-2">
              Возврат: предпросмотр показывает строки архивной таблицы{' '}
              <code>{dataArchiveTable || 'psidata_archive'}</code> - отметьте нужные
              галочками.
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
              disabled={!connectionId || running || selectedCount === 0}
              title="Пробный прогон: только отчет, без изменения БД"
            >
              Пробный прогон (dry run)
            </button>
            <button
              type="button"
              className={'btn btn-sm ' + (direction === 'archive' ? 'btn-primary' : 'btn-outline-success')}
              onClick={() => handleRun(false)}
              disabled={!connectionId || running || selectedCount === 0}
            >
              {running
                ? 'Выполнение...'
                : direction === 'archive'
                  ? 'Отправить в архив'
                  : 'Вернуть из архива'}
            </button>
            {candidates.length > 0 && (
              <span className="badge text-bg-secondary align-self-center">
                выбрано: {selectedCount} из {candidates.length}
              </span>
            )}
          </div>
        </div>
      </div>

      {candidates.length > 0 && (
        <div className="card">
          <div className="card-header d-flex justify-content-between align-items-center">
            <span className="fw-semibold">
              Протоколы ({direction === 'archive' ? 'в архив' : 'из архива'})
            </span>
            <span className="badge text-bg-secondary">{candidates.length} строк</span>
          </div>
          <div className="card-body">
            <p className="text-muted small">
              Отметьте протоколы галочками - в архив/назад уйдут только выбранные строки.
            </p>
            <div className="table-responsive" style={{ maxHeight: 360, overflowY: 'auto' }}>
              <table className="table table-sm table-hover align-middle mb-0">
                <thead>
                  <tr>
                    <th style={{ width: 34 }}>
                      <input
                        type="checkbox"
                        className="form-check-input"
                        checked={allSelected}
                        onChange={toggleSelectAll}
                        aria-label="Выбрать все протоколы"
                      />
                    </th>
                    {preview?.key_column && <th>{preview.key_column}</th>}
                    {displayColumns.map((column) => (
                      <th key={column}>{column}</th>
                    ))}
                  </tr>
                </thead>
                <tbody>
                  {candidates.map((item, index) => {
                    const key = String(item.row_id);
                    return (
                      <tr key={`${key}-${index}`}>
                        <td>
                          <input
                            type="checkbox"
                            className="form-check-input"
                            checked={selectedIds.has(key)}
                            onChange={() => toggleSelected(item.row_id)}
                            aria-label={`Выбрать протокол ${key}`}
                          />
                        </td>
                        {preview?.key_column && (
                          <td className="font-monospace">{String(item.row_id)}</td>
                        )}
                        {displayColumns.map((column) => (
                          <td key={column} className="small">
                            {String(item.display?.[column] ?? '') || '—'}
                          </td>
                        ))}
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
              <p className="text-muted small mb-0">Кандидатов не было - менять нечего.</p>
            ) : (
              <div className="table-responsive" style={{ maxHeight: 360, overflowY: 'auto' }}>
                <table className="table table-sm table-hover align-middle mb-0">
                  <thead>
                    <tr>
                      <th>{result.key_column}</th>
                      <th>Строк</th>
                      <th>Таблицы (строк)</th>
                      <th>Статус</th>
                      <th>Ошибка</th>
                    </tr>
                  </thead>
                  <tbody>
                    {outcomes.map((item, index) => (
                      <tr key={`${String(item.row_id)}-${index}`}>
                        <td className="font-monospace">{String(item.row_id)}</td>
                        <td>{item.rows}</td>
                        <td className="small">
                          {Object.entries(item.tables || {})
                            .map(([table, rows]) => `${table}: ${rows}`)
                            .join(', ') || '—'}
                        </td>
                        <td>{outcomeBadge(item, result.dry_run)}</td>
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
    </div>
  );
}
