import { useCallback, useEffect, useMemo, useState } from 'react';

import { fetchConnections } from '../api/queries.js';
import {
  clearAllLogs,
  clearErrorLog,
  clearLoginLog,
  clearOperationLog,
  errorsCsvUrl,
  fetchErrors,
  fetchLogins,
  fetchLogsMeta,
  fetchOperations,
  loginsCsvUrl,
  operationsCsvUrl,
  rotateLogs,
} from '../api/logs.js';

const PAGE_SIZE = 50;

const EMPTY_FILTERS = {
  user: '',
  connectionId: '',
  action: '',
  source: '',
  status: '',
  event: '',
  dateFrom: '',
  dateTo: '',
};

const LOGIN_EVENTS = [
  { value: 'login', label: 'Вход' },
  { value: 'logout', label: 'Выход' },
  { value: 'refresh', label: 'Обновление сессии' },
  { value: 'login_failed', label: 'Неудачный вход' },
];

// Названия журналов для сообщений очистки (Этап 12)
const JOURNAL_NAMES = {
  operations: 'журнал операций',
  errors: 'журнал ошибок',
  logins: 'журнал входов',
};

// Отрисовывает длинный текст с переносами; пустое значение - прочерк.
function LongText({ value, max = 120 }) {
  if (value === null || value === undefined || value === '') return <span className="text-muted">-</span>;
  const text = String(value);
  const short = text.length > max ? text.slice(0, max) + '…' : text;
  return (
    <span title={text} style={{ wordBreak: 'break-word' }}>
      {short}
    </span>
  );
}

export default function Logs() {
  const [tab, setTab] = useState('operations');
  const [filters, setFilters] = useState(EMPTY_FILTERS);
  const [applied, setApplied] = useState(EMPTY_FILTERS);
  const [meta, setMeta] = useState({ actions: [], sources: [], statuses: [], users: [] });
  const [connections, setConnections] = useState([]);
  const [operations, setOperations] = useState({ items: [], total: 0 });
  const [errors, setErrors] = useState({ items: [], total: 0 });
  const [logins, setLogins] = useState({ items: [], total: 0 });
  const [page, setPage] = useState(0);
  const [loading, setLoading] = useState(false);
  const [error, setError] = useState(null);
  const [detail, setDetail] = useState(null);
  const [rotation, setRotation] = useState(null);
  const [clearBefore, setClearBefore] = useState('');
  const [clearing, setClearing] = useState(false);

  const connectionNames = useMemo(() => {
    const map = {};
    connections.forEach((c) => {
      map[c.id] = c.name;
    });
    return map;
  }, [connections]);

  const loadMeta = useCallback(async () => {
    try {
      setMeta(await fetchLogsMeta());
    } catch {
      // Фильтры работают и без подсказок
    }
  }, []);

  useEffect(() => {
    loadMeta();
    fetchConnections()
      .then(setConnections)
      .catch(() => {});
  }, [loadMeta]);

  const loadData = useCallback(
    async (activeTab, filterValues, pageIndex) => {
      setLoading(true);
      setError(null);
      try {
        const common = {
          user: filterValues.user || undefined,
          connectionId: filterValues.connectionId || undefined,
          dateFrom: filterValues.dateFrom || undefined,
          dateTo: filterValues.dateTo || undefined,
          limit: PAGE_SIZE,
          offset: pageIndex * PAGE_SIZE,
        };
        if (activeTab === 'operations') {
          setOperations(
            await fetchOperations({
              ...common,
              action: filterValues.action || undefined,
              status: filterValues.status || undefined,
            })
          );
        } else if (activeTab === 'logins') {
          setLogins(
            await fetchLogins({
              user: common.user,
              event: filterValues.event || undefined,
              dateFrom: common.dateFrom,
              dateTo: common.dateTo,
              limit: common.limit,
              offset: common.offset,
            })
          );
        } else {
          setErrors(
            await fetchErrors({
              ...common,
              source: filterValues.source || undefined,
            })
          );
        }
      } catch (err) {
        setError((err && (err.message || err.code)) || 'Не удалось загрузить журнал');
      } finally {
        setLoading(false);
      }
    },
    []
  );

  useEffect(() => {
    loadData(tab, applied, page);
  }, [tab, applied, page, loadData]);

  const switchTab = (nextTab) => {
    setTab(nextTab);
    setPage(0);
  };

  const submitFilters = (event) => {
    event.preventDefault();
    setApplied({ ...filters });
    setPage(0);
  };

  const resetFilters = () => {
    setFilters(EMPTY_FILTERS);
    setApplied(EMPTY_FILTERS);
    setPage(0);
  };

  const downloadCsv = () => {
    const exportFilters = {
      user: applied.user,
      connection_id: applied.connectionId,
      date_from: applied.dateFrom,
      date_to: applied.dateTo,
      action: tab === 'operations' ? applied.action : undefined,
      status: tab === 'operations' ? applied.status : undefined,
      source: tab === 'errors' ? applied.source : undefined,
      event: tab === 'logins' ? applied.event : undefined,
    };
    let url;
    if (tab === 'operations') {
      url = operationsCsvUrl(exportFilters);
    } else if (tab === 'logins') {
      url = loginsCsvUrl(exportFilters);
    } else {
      url = errorsCsvUrl(exportFilters);
    }
    const link = document.createElement('a');
    link.href = url;
    link.download = '';
    document.body.appendChild(link);
    link.click();
    link.remove();
  };

  const runRotation = async () => {
    setRotation(null);
    try {
      const result = await rotateLogs();
      setRotation(
        'Архивировано записей: ' +
          result.archived_total +
          ', удалено архивов: ' +
          result.dropped_archives.length +
          ', размер служебной БД: ' +
          result.db_size_mb +
          ' МБ'
      );
      loadData(tab, applied, page);
    } catch (err) {
      setRotation('Ошибка ротации: ' + ((err && (err.message || err.code)) || 'неизвестно'));
    }
  };

  // Очистка журналов (Этап 12): активный таб целиком или только записи старше даты.
  const runClear = async (scope) => {
    const before = clearBefore || null;
    const scopeText =
      scope === 'all' ? 'все журналы (операции, ошибки, входы)' : JOURNAL_NAMES[tab];
    const dateText = before ? ' записи старше ' + before : ' ВСЕ записи';
    if (!window.confirm('Очистить ' + scopeText + ':' + dateText + '? Действие необратимо.')) {
      return;
    }
    setClearing(true);
    setRotation(null);
    try {
      const result =
        scope === 'all'
          ? await clearAllLogs(before)
          : await (
              tab === 'operations'
                ? clearOperationLog
                : tab === 'errors'
                  ? clearErrorLog
                  : clearLoginLog
            )(before);
      const removed =
        scope === 'all' ? result.total_removed + ' всего' : result.removed + ' записей';
      setRotation('Журнал очищен' + (before ? ' (до ' + before + ')' : '') + ': удалено ' + removed);
      loadData(tab, applied, 0);
      setPage(0);
    } catch (err) {
      setRotation('Ошибка очистки: ' + ((err && (err.message || err.code)) || 'неизвестно'));
    } finally {
      setClearing(false);
    }
  };

  const total = tab === 'operations' ? operations.total : tab === 'logins' ? logins.total : errors.total;
  const totalPages = Math.max(1, Math.ceil(total / PAGE_SIZE));
  const items = tab === 'operations' ? operations.items : tab === 'logins' ? logins.items : errors.items;
  const colSpan = tab === 'operations' ? 9 : tab === 'logins' ? 6 : 7;

  return (
    <div>
      <div className="d-flex justify-content-between align-items-center mb-3">
        <h1 className="h4 mb-0">Журналы</h1>
        <div className="d-flex align-items-center gap-2 flex-wrap">
          <input
            type="date"
            className="form-control form-control-sm w-auto"
            title="Очищать только записи старше этой даты (пусто - все записи)"
            value={clearBefore}
            onChange={(e) => setClearBefore(e.target.value)}
          />
          <button
            type="button"
            className="btn btn-outline-danger btn-sm"
            disabled={clearing}
            onClick={() => runClear(tab)}
            title="Очистить активный журнал (опционально только записи старше даты)"
          >
            Очистить журнал
          </button>
          <button
            type="button"
            className="btn btn-outline-danger btn-sm"
            disabled={clearing}
            onClick={() => runClear('all')}
            title="Очистить все журналы (операции, ошибки, входы)"
          >
            Очистить все
          </button>
          <button type="button" className="btn btn-outline-secondary btn-sm me-2" onClick={runRotation}>
            Ротация журналов
          </button>
          <button type="button" className="btn btn-outline-primary btn-sm" onClick={downloadCsv}>
            Экспорт CSV
          </button>
        </div>
      </div>

      {rotation && <div className="alert alert-info py-2">{rotation}</div>}

      <ul className="nav nav-tabs">
        <li className="nav-item">
          <button
            type="button"
            className={'nav-link' + (tab === 'operations' ? ' active' : '')}
            onClick={() => switchTab('operations')}
          >
            Операции
          </button>
        </li>
        <li className="nav-item">
          <button
            type="button"
            className={'nav-link' + (tab === 'errors' ? ' active' : '')}
            onClick={() => switchTab('errors')}
          >
            Ошибки
          </button>
        </li>
        <li className="nav-item">
          <button
            type="button"
            className={'nav-link' + (tab === 'logins' ? ' active' : '')}
            onClick={() => switchTab('logins')}
          >
            Входы
          </button>
        </li>
      </ul>

      <form className="row g-2 align-items-end border border-top-0 p-3 mb-3" onSubmit={submitFilters}>
        <div className="col-6 col-md-2">
          <label className="form-label form-text">Пользователь</label>
          <input
            className="form-control form-control-sm"
            list="log-users"
            value={filters.user}
            onChange={(e) => setFilters({ ...filters, user: e.target.value })}
            placeholder="любой"
          />
          <datalist id="log-users">
            {meta.users.map((u) => (
              <option key={u} value={u} />
            ))}
          </datalist>
        </div>
        {tab !== 'logins' && (
          <div className="col-6 col-md-3">
            <label className="form-label form-text">Подключение</label>
            <select
              className="form-select form-select-sm"
              value={filters.connectionId}
              onChange={(e) => setFilters({ ...filters, connectionId: e.target.value })}
            >
              <option value="">любое</option>
              {connections.map((c) => (
                <option key={c.id} value={c.id}>
                  {c.name}
                </option>
              ))}
            </select>
          </div>
        )}
        {tab === 'operations' ? (
          <>
            <div className="col-6 col-md-2">
              <label className="form-label form-text">Тип действия</label>
              <select
                className="form-select form-select-sm"
                value={filters.action}
                onChange={(e) => setFilters({ ...filters, action: e.target.value })}
              >
                <option value="">любой</option>
                {meta.actions.map((a) => (
                  <option key={a} value={a}>
                    {a}
                  </option>
                ))}
              </select>
            </div>
            <div className="col-6 col-md-2">
              <label className="form-label form-text">Статус</label>
              <select
                className="form-select form-select-sm"
                value={filters.status}
                onChange={(e) => setFilters({ ...filters, status: e.target.value })}
              >
                <option value="">любой</option>
                {meta.statuses.map((s) => (
                  <option key={s} value={s}>
                    {s}
                  </option>
                ))}
              </select>
            </div>
          </>
        ) : tab === 'logins' ? (
          <div className="col-6 col-md-2">
            <label className="form-label form-text">Событие</label>
            <select
              className="form-select form-select-sm"
              value={filters.event}
              onChange={(e) => setFilters({ ...filters, event: e.target.value })}
            >
              <option value="">любое</option>
              {LOGIN_EVENTS.map((e) => (
                <option key={e.value} value={e.value}>
                  {e.label}
                </option>
              ))}
            </select>
          </div>
        ) : (
          <div className="col-6 col-md-2">
            <label className="form-label form-text">Источник</label>
            <select
              className="form-select form-select-sm"
              value={filters.source}
              onChange={(e) => setFilters({ ...filters, source: e.target.value })}
            >
              <option value="">любой</option>
              {meta.sources.map((s) => (
                <option key={s} value={s}>
                  {s}
                </option>
              ))}
            </select>
          </div>
        )}
        <div className="col-6 col-md-2">
          <label className="form-label form-text">С даты</label>
          <input
            type="date"
            className="form-control form-control-sm"
            value={filters.dateFrom}
            onChange={(e) => setFilters({ ...filters, dateFrom: e.target.value })}
          />
        </div>
        <div className="col-6 col-md-2">
          <label className="form-label form-text">По дату</label>
          <input
            type="date"
            className="form-control form-control-sm"
            value={filters.dateTo}
            onChange={(e) => setFilters({ ...filters, dateTo: e.target.value })}
          />
        </div>
        <div className="col-12 col-md-3 d-flex gap-2">
          <button type="submit" className="btn btn-primary btn-sm" disabled={loading}>
            Найти
          </button>
          <button type="button" className="btn btn-outline-secondary btn-sm" onClick={resetFilters}>
            Сбросить
          </button>
        </div>
      </form>

      {error && <div className="alert alert-warning py-2">{error}</div>}

      <div className="table-responsive">
        <table className="table table-sm table-hover align-middle">
          <thead className="table-light">
            {tab === 'operations' ? (
              <tr>
                <th>Время</th>
                <th>Пользователь</th>
                <th>Подключение</th>
                <th>Действие</th>
                <th>Объект</th>
                <th>Строк</th>
                <th>мс</th>
                <th>Статус</th>
                <th>Детали</th>
              </tr>
            ) : tab === 'logins' ? (
              <tr>
                <th>Время</th>
                <th>Пользователь</th>
                <th>Событие</th>
                <th>IP</th>
                <th>User-Agent</th>
                <th>Детали</th>
              </tr>
            ) : (
              <tr>
                <th>Время</th>
                <th>Пользователь</th>
                <th>Подключение</th>
                <th>Источник</th>
                <th>Код</th>
                <th>Сообщение</th>
                <th></th>
              </tr>
            )}
          </thead>
          <tbody>
            {loading && (
              <tr>
                <td colSpan={colSpan} className="text-muted">
                  Загрузка...
                </td>
              </tr>
            )}
            {!loading && items.length === 0 && (
              <tr>
                <td colSpan={colSpan} className="text-muted">
                  Записей не найдено
                </td>
              </tr>
            )}
            {!loading &&
              tab === 'operations' &&
              operations.items.map((item) => (
                <tr key={item.id}>
                  <td className="text-nowrap">{item.ts}</td>
                  <td>{item.user}</td>
                  <td>{item.connection_id ? connectionNames[item.connection_id] || item.connection_id : '-'}</td>
                  <td>{item.action}</td>
                  <td>
                    <LongText value={item.object} max={40} />
                  </td>
                  <td>{item.rows_affected ?? '-'}</td>
                  <td>{item.duration_ms ?? '-'}</td>
                  <td>
                    <span
                      className={'badge ' + (item.status === 'ok' ? 'bg-success' : 'bg-danger')}
                    >
                      {item.status}
                    </span>
                  </td>
                  <td className="text-truncate" style={{ maxWidth: 260 }}>
                    <LongText value={item.details} />
                  </td>
                </tr>
              ))}
            {!loading &&
              tab === 'logins' &&
              logins.items.map((item) => {
                const event = LOGIN_EVENTS.find((e) => e.value === item.event);
                return (
                  <tr key={item.id}>
                    <td className="text-nowrap">{item.ts}</td>
                    <td>{item.user}</td>
                    <td>
                      <span
                        className={
                          'badge ' +
                          (item.event === 'login'
                            ? 'bg-success'
                            : item.event === 'login_failed'
                              ? 'bg-danger'
                              : 'bg-secondary')
                        }
                      >
                        {event ? event.label : item.event}
                      </span>
                    </td>
                    <td>{item.ip || '-'}</td>
                    <td>
                      <LongText value={item.user_agent} max={60} />
                    </td>
                    <td>
                      <LongText value={item.details} />
                    </td>
                  </tr>
                );
              })}
            {!loading &&
              tab === 'errors' &&
              errors.items.map((item) => (
                <tr key={item.id}>
                  <td className="text-nowrap">{item.ts}</td>
                  <td>{item.user}</td>
                  <td>{item.connection_id ? connectionNames[item.connection_id] || item.connection_id : '-'}</td>
                  <td>{item.source}</td>
                  <td>{item.error_code || '-'}</td>
                  <td>
                    <LongText value={item.message} />
                  </td>
                  <td>
                    <button
                      type="button"
                      className="btn btn-outline-secondary btn-sm"
                      onClick={() => setDetail(item)}
                    >
                      Стек
                    </button>
                  </td>
                </tr>
              ))}
          </tbody>
        </table>
      </div>

      <div className="d-flex align-items-center gap-3">
        <span className="text-muted">
          Всего {total}, страница {page + 1} из {totalPages}
        </span>
        <button
          type="button"
          className="btn btn-outline-secondary btn-sm"
          disabled={page === 0 || loading}
          onClick={() => setPage(page - 1)}
        >
          Назад
        </button>
        <button
          type="button"
          className="btn btn-outline-secondary btn-sm"
          disabled={page + 1 >= totalPages || loading}
          onClick={() => setPage(page + 1)}
        >
          Далее
        </button>
      </div>

      {detail && (
        <div className="modal d-block" tabIndex={-1} role="dialog" onClick={() => setDetail(null)}>
          <div className="modal-dialog modal-lg" role="document" onClick={(e) => e.stopPropagation()}>
            <div className="modal-content">
              <div className="modal-header py-2">
                <h5 className="modal-title h6">
                  Ошибка: {detail.source}
                  {detail.error_code ? ' / ' + detail.error_code : ''}
                </h5>
                <button type="button" className="btn-close" onClick={() => setDetail(null)} />
              </div>
              <div className="modal-body">
                <p className="mb-2">
                  <strong>Время:</strong> {detail.ts} <strong>Пользователь:</strong> {detail.user}{' '}
                  <strong>Подключение:</strong>{' '}
                  {detail.connection_id
                    ? connectionNames[detail.connection_id] || detail.connection_id
                    : '-'}
                </p>
                <p className="mb-2">
                  <strong>Сообщение:</strong> {detail.message}
                </p>
                <p className="mb-2">
                  <strong>Контекст:</strong>
                </p>
                <pre className="border rounded p-2 bg-body-tertiary" style={{ maxHeight: 160, overflow: 'auto' }}>
                  {detail.context || '-'}
                </pre>
                <p className="mb-2">
                  <strong>Стек:</strong>
                </p>
                <pre className="border rounded p-2 bg-body-tertiary" style={{ maxHeight: 260, overflow: 'auto' }}>
                  {detail.stack || '-'}
                </pre>
              </div>
              <div className="modal-footer py-1">
                <button type="button" className="btn btn-secondary btn-sm" onClick={() => setDetail(null)}>
                  Закрыть
                </button>
              </div>
            </div>
          </div>
        </div>
      )}
    </div>
  );
}
