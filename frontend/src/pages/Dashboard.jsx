import { useCallback, useEffect, useState } from 'react';

import { fetchDashboard } from '../api/dashboard.js';
import { api } from '../api/client.js';

const KIND_LABELS = {
  mysql: 'MySQL',
  mssql: 'MSSQL',
  sqlite: 'SQLite',
  db2: 'Db2',
  mdb: 'MDB',
  dbf: 'DBF',
};

const STATUS_BADGES = {
  up: 'success',
  down: 'danger',
};

function fmtMs(value) {
  if (value === null || value === undefined) return '-';
  return value + ' мс';
}

function fmtTime(value) {
  return value || '-';
}

// Карточка сводки: заголовок, основное число и пояснение.
function StatCard({ title, value, subtitle }) {
  return (
    <div className="card h-100">
      <div className="card-body py-3">
        <div className="text-muted text-uppercase small">{title}</div>
        <div className="fs-4 fw-semibold">{value}</div>
        <div>
          {Array.isArray(subtitle)
            ? subtitle.map((item, idx) => (
                <span key={idx} className={'badge ' + item.badge + ' me-1'}>
                  {item.label}
                </span>
              ))
            : null}
        </div>
      </div>
    </div>
  );
}

// Дашборд мониторинга: статусы серверов, время доступа, задания, синхронизации,
// последние ошибки (P7.3). Данные - один запрос GET /api/dashboard, обновление 30 с.
export default function Dashboard() {
  const [info, setInfo] = useState(null);
  const [data, setData] = useState(null);
  const [error, setError] = useState(null);
  const [healthError, setHealthError] = useState(null);

  const load = useCallback(async () => {
    try {
      setData(await fetchDashboard());
      setError(null);
    } catch (err) {
      setError((err && (err.message || err.code)) || 'Не удалось загрузить метрики');
    }
  }, []);

  useEffect(() => {
    load();
    api
      .get('/health')
      .then((response) => setInfo(response.data))
      .catch((err) => setHealthError(err.message || 'Сервер недоступен'));
    const timer = setInterval(load, 30000);
    return () => clearInterval(timer);
  }, [load]);

  if (healthError) return <div className="alert alert-warning">Сервер недоступен: {healthError}</div>;
  if (!data) return <div className="text-muted">Загрузка...</div>;

  const runs24 = data.jobs.runs_24h || {};
  const syncRuns24 = data.syncs.runs_24h || {};
  const topActions = data.operations.top_actions_24h || [];

  return (
    <div>
      <div className="d-flex justify-content-between align-items-center mb-3">
        <h1 className="h4 mb-0">Дашборд</h1>
        <button type="button" className="btn btn-outline-secondary btn-sm" onClick={load}>
          Обновить
        </button>
      </div>

      {info && (
        <p className="text-muted">
          Сервер: {info.app} версии {info.version}, время работы {info.uptime_seconds} с.
        </p>
      )}
      {error && <div className="alert alert-warning py-2">{error}</div>}

      <div className="row g-3 mb-3">
        <div className="col-6 col-lg-3">
          <StatCard
            title="Подключения"
            value={data.servers.total}
            subtitle={[
              { label: 'up: ' + data.servers.up, badge: 'bg-success' },
              { label: 'down: ' + data.servers.down, badge: 'bg-danger' },
              { label: 'нет данных: ' + data.servers.unknown, badge: 'bg-secondary' },
            ]}
          />
        </div>
        <div className="col-6 col-lg-3">
          <StatCard
            title="Операции за 24 ч"
            value={data.operations.operations_24h}
            subtitle={[
              {
                label:
                  'успех: ' + (data.operations.operations_24h - data.operations.operations_24h_errors),
                badge: 'bg-success',
              },
              { label: 'ошибки: ' + data.operations.operations_24h_errors, badge: 'bg-danger' },
            ]}
          />
        </div>
        <div className="col-6 col-lg-3">
          <StatCard
            title="Задания"
            value={data.jobs.jobs_total + ' (вкл. ' + data.jobs.jobs_enabled + ')'}
            subtitle={[
              { label: '24ч успех: ' + (runs24.ok || 0), badge: 'bg-success' },
              { label: '24ч ошибки: ' + (runs24.error || 0), badge: 'bg-danger' },
            ]}
          />
        </div>
        <div className="col-6 col-lg-3">
          <StatCard
            title="Синхронизации"
            value={data.syncs.tasks_total + ' (вкл. ' + data.syncs.tasks_enabled + ')'}
            subtitle={[
              { label: '24ч успех: ' + (syncRuns24.ok || 0), badge: 'bg-success' },
              { label: '24ч ошибки: ' + (syncRuns24.error || 0), badge: 'bg-danger' },
            ]}
          />
        </div>
      </div>

      <div className="row g-3">
        <div className="col-lg-6">
          <div className="card h-100">
            <div className="card-header py-2">Статусы серверов</div>
            <div className="table-responsive">
              <table className="table table-sm table-hover mb-0 align-middle">
                <thead className="table-light">
                  <tr>
                    <th>Подключение</th>
                    <th>Тип</th>
                    <th>Статус</th>
                    <th>Задержка</th>
                    <th>Проверен</th>
                  </tr>
                </thead>
                <tbody>
                  {data.servers.items.length === 0 && (
                    <tr>
                      <td colSpan={5} className="text-muted">
                        Нет подключений
                      </td>
                    </tr>
                  )}
                  {data.servers.items.map((item) => (
                    <tr key={item.connection_id}>
                      <td>
                        {item.name}
                        {item.error && <div className="text-danger small">{item.error}</div>}
                      </td>
                      <td>{KIND_LABELS[item.kind] || item.kind}</td>
                      <td>
                        {item.status ? (
                          <span
                            className={'badge ' + (STATUS_BADGES[item.status] || 'bg-secondary')}
                          >
                            {item.status}
                          </span>
                        ) : (
                          <span className="badge bg-secondary">нет данных</span>
                        )}
                      </td>
                      <td>{fmtMs(item.latency_ms)}</td>
                      <td className="text-nowrap">{fmtTime(item.checked_at)}</td>
                    </tr>
                  ))}
                </tbody>
              </table>
            </div>
          </div>
        </div>

        <div className="col-lg-6">
          <div className="card h-100">
            <div className="card-header py-2">
              Время доступа по подключениям (среднее / максимум)
            </div>
            <div className="table-responsive">
              <table className="table table-sm table-hover mb-0 align-middle">
                <thead className="table-light">
                  <tr>
                    <th rowSpan={2}>Подключение</th>
                    <th colSpan={2}>За 24 часа</th>
                    <th colSpan={2}>Всего</th>
                  </tr>
                  <tr>
                    <th>Среднее</th>
                    <th>Макс.</th>
                    <th>Среднее</th>
                    <th>Макс.</th>
                  </tr>
                </thead>
                <tbody>
                  {data.access_time.length === 0 && (
                    <tr>
                      <td colSpan={5} className="text-muted">
                        Нет подключений
                      </td>
                    </tr>
                  )}
                  {data.access_time.map((item) => (
                    <tr key={item.connection_id}>
                      <td>
                        {item.name}{' '}
                        <span className="text-muted small">
                          ({KIND_LABELS[item.kind] || item.kind})
                        </span>
                      </td>
                      <td>{fmtMs(item.avg_ms_24h)}</td>
                      <td>{fmtMs(item.max_ms_24h)}</td>
                      <td>{fmtMs(item.avg_ms_total)}</td>
                      <td>{fmtMs(item.max_ms_total)}</td>
                    </tr>
                  ))}
                </tbody>
              </table>
            </div>
          </div>
        </div>

        <div className="col-lg-6">
          <div className="card h-100">
            <div className="card-header py-2">Операции за 24 часа по типам</div>
            <div className="table-responsive">
              <table className="table table-sm table-hover mb-0">
                <thead className="table-light">
                  <tr>
                    <th>Действие</th>
                    <th>Количество</th>
                  </tr>
                </thead>
                <tbody>
                  {topActions.length === 0 && (
                    <tr>
                      <td colSpan={2} className="text-muted">
                        Нет операций за сутки
                      </td>
                    </tr>
                  )}
                  {topActions.map((item) => (
                    <tr key={item.action}>
                      <td>{item.action}</td>
                      <td>{item.count}</td>
                    </tr>
                  ))}
                </tbody>
              </table>
            </div>
          </div>
        </div>

        <div className="col-lg-6">
          <div className="card h-100">
            <div className="card-header py-2">Последние ошибки</div>
            <div className="table-responsive">
              <table className="table table-sm table-hover mb-0 align-middle">
                <thead className="table-light">
                  <tr>
                    <th>Время</th>
                    <th>Источник</th>
                    <th>Сообщение</th>
                  </tr>
                </thead>
                <tbody>
                  {data.recent_errors.length === 0 && (
                    <tr>
                      <td colSpan={3} className="text-muted">
                        Ошибок нет
                      </td>
                    </tr>
                  )}
                  {data.recent_errors.map((item) => (
                    <tr key={item.id}>
                      <td className="text-nowrap">{fmtTime(item.ts)}</td>
                      <td>
                        {item.source}
                        {item.error_code && (
                          <div className="text-muted small">{item.error_code}</div>
                        )}
                      </td>
                      <td className="text-truncate" style={{ maxWidth: 320 }} title={item.message}>
                        {item.message}
                        {item.connection_name && (
                          <div className="text-muted small">{item.connection_name}</div>
                        )}
                      </td>
                    </tr>
                  ))}
                </tbody>
              </table>
            </div>
          </div>
        </div>
      </div>
    </div>
  );
}
