import { useCallback, useEffect, useMemo, useRef, useState } from 'react';

import { fetchSystemResources } from '../api/system.js';
import { connection } from '../api/ws.js';

const REFRESH_MS = 3000;

// Страница «Монитор ресурсов» (Этап 12, как в RoketBot): CPU, память,
// диск и процесс сервера с историей для графиков. Данные собираются
// фоновым потоком бэкенда (psutil или /proc/meminfo + loadavg) и
// опрашиваются REST GET /api/system/resources.

function pct(value) {
  if (value == null || Number.isNaN(Number(value))) return '—';
  return Number(value).toFixed(1) + '%';
}

function mb(value) {
  if (value == null || Number.isNaN(Number(value))) return '—';
  return Number(value).toLocaleString('ru-RU') + ' МБ';
}

// Простая SVG-линия истории без внешних библиотек.
function Sparkline({ points, max = 100, color = '#0d6efd', height = 90, label }) {
  const path = useMemo(() => {
    if (!points || points.length < 2) return null;
    const width = 100;
    const step = width / (points.length - 1);
    return points
      .map((value, index) => {
        const clamped = Math.max(0, Math.min(max, Number(value) || 0));
        const y = height - (clamped / max) * height;
        const x = index * step;
        return (index === 0 ? 'M' : 'L') + x.toFixed(2) + ',' + y.toFixed(2);
      })
      .join(' ');
  }, [points, max, height]);

  return (
    <div className="border rounded p-2 bg-body">
      <div className="d-flex justify-content-between small text-muted mb-1">
        <span>{label}</span>
        <span className="fw-semibold text-body">
          {points && points.length ? pct(points[points.length - 1]) : '—'}
        </span>
      </div>
      <svg viewBox={`0 0 100 ${height}`} preserveAspectRatio="none" style={{ width: '100%', height }}>
        <line x1="0" y1={height} x2="100" y2={height} stroke="var(--bs-border-color)" strokeWidth="0.5" />
        <line x1="0" y1={height / 2} x2="100" y2={height / 2} stroke="var(--bs-border-color)" strokeWidth="0.5" strokeDasharray="2 2" />
        <line x1="0" y1="0" x2="100" y2="0" stroke="var(--bs-border-color)" strokeWidth="0.5" />
        {path && <path d={path} fill="none" stroke={color} strokeWidth="1.5" vectorEffect="non-scaling-stroke" />}
      </svg>
    </div>
  );
}

function Gauge({ label, percent, detail }) {
  const value = Math.max(0, Math.min(100, Number(percent) || 0));
  const barClass = value >= 90 ? 'bg-danger' : value >= 70 ? 'bg-warning text-dark' : 'bg-success';
  return (
    <div className="border rounded p-2 bg-body">
      <div className="d-flex justify-content-between small">
        <span className="text-muted">{label}</span>
        <span className="fw-semibold">{pct(percent)}</span>
      </div>
      <div className="progress mt-1" style={{ height: 8 }}>
        <div className={`progress-bar ${barClass}`} style={{ width: value + '%' }} role="progressbar" />
      </div>
      {detail && <div className="small text-muted mt-1">{detail}</div>}
    </div>
  );
}

export default function Resources() {
  const [snapshot, setSnapshot] = useState(null);
  const [error, setError] = useState(null);
  const [autoRefresh, setAutoRefresh] = useState(true);
  const timerRef = useRef(null);

  const load = useCallback(async () => {
    try {
      const data = await fetchSystemResources(120);
      setSnapshot(data);
      setError(null);
    } catch (err) {
      setError((err && (err.message || err.code)) || 'Не удалось получить метрики');
    }
  }, []);

  useEffect(() => {
    load();
  }, [load]);

  useEffect(() => {
    if (!autoRefresh) {
      if (timerRef.current) clearInterval(timerRef.current);
      timerRef.current = null;
      return undefined;
    }
    timerRef.current = setInterval(load, REFRESH_MS);
    return () => {
      if (timerRef.current) clearInterval(timerRef.current);
    };
  }, [autoRefresh, load]);

  const current = snapshot?.current || {};
  const host = snapshot?.host || {};
  const history = snapshot?.history || [];

  const cpuHistory = history.map((item) => item.cpu_percent ?? 0);
  const memHistory = history.map((item) => item.memory_percent ?? 0);
  const procHistory = history.map((item) => item.process_cpu_percent ?? 0);

  return (
    <div className="d-flex flex-column gap-3">
      <div className="d-flex justify-content-between align-items-center flex-wrap gap-2">
        <h1 className="h4 mb-0">Монитор ресурсов</h1>
        <div className="d-flex align-items-center gap-3 flex-wrap">
          <div className="form-check form-switch mb-0">
            <input
              className="form-check-input"
              type="checkbox"
              role="switch"
              id="res-auto"
              checked={autoRefresh}
              onChange={(e) => setAutoRefresh(e.target.checked)}
            />
            <label className="form-check-label small" htmlFor="res-auto">
              Обновление каждые {REFRESH_MS / 1000} с
            </label>
          </div>
          <span className={`badge ${connection.isConnected() ? 'text-bg-success' : 'text-bg-secondary'}`}>
            WS
          </span>
          <button type="button" className="btn btn-sm btn-outline-secondary" onClick={load}>
            Обновить
          </button>
        </div>
      </div>

      {error && <div className="alert alert-danger py-2 mb-0">{error}</div>}
      {!snapshot && !error && <div className="text-muted">Загрузка метрик...</div>}

      {snapshot && (
        <>
          <div className="row g-3">
            <div className="col-md-3">
              <Gauge
                label="CPU системы"
                percent={current.cpu_percent}
                detail={`${host.cpu_cores || '?'} ядер · load ${host.load_avg_1m ?? '—'}`}
              />
            </div>
            <div className="col-md-3">
              <Gauge
                label="Память системы"
                percent={current.memory_percent}
                detail={`${mb(current.memory_used_mb)} из ${mb(current.memory_total_mb)}`}
              />
            </div>
            <div className="col-md-3">
              <Gauge
                label="Диск"
                percent={current.disk_percent}
                detail={
                  current.disk_total_gb
                    ? `свободно ${current.disk_free_gb} ГБ из ${current.disk_total_gb} ГБ`
                    : '—'
                }
              />
            </div>
            <div className="col-md-3">
              <Gauge
                label="Процесс сервера"
                percent={current.process_cpu_percent}
                detail={`RSS ${mb(current.process_rss_mb)} · потоков ${current.process_threads ?? '—'}`}
              />
            </div>
          </div>

          <div className="row g-3">
            <div className="col-md-6">
              <Sparkline points={cpuHistory} label="CPU системы, % (история)" color="#0d6efd" />
            </div>
            <div className="col-md-6">
              <Sparkline points={memHistory} label="Память, % (история)" color="#198754" />
            </div>
            <div className="col-md-6">
              <Sparkline points={procHistory} label="CPU процесса сервера, % (история)" color="#fd7e14" />
            </div>
            <div className="col-md-6">
              <div className="border rounded p-2 bg-body h-100">
                <div className="small text-muted mb-2">Сервер</div>
                <dl className="row row-cols-2 small mb-0">
                  <dt className="col-6">Хост</dt>
                  <dd className="col-6">{host.hostname || '—'}</dd>
                  <dt className="col-6">Платформа</dt>
                  <dd className="col-6">{host.platform || '—'}</dd>
                  <dt className="col-6">Архитектура</dt>
                  <dd className="col-6">{host.arch || '—'}</dd>
                  <dt className="col-6">Python</dt>
                  <dd className="col-6">{host.python_version || '—'}</dd>
                  <dt className="col-6">Аптайм</dt>
                  <dd className="col-6">
                    {host.server_uptime_sec != null
                      ? Math.floor(host.server_uptime_sec / 3600) +
                        ' ч ' +
                        Math.floor((host.server_uptime_sec % 3600) / 60) +
                        ' мин'
                      : '—'}
                  </dd>
                  <dt className="col-6">psutil</dt>
                  <dd className="col-6">{host.psutil ? 'доступен' : 'нет (fallback)'}</dd>
                </dl>
              </div>
            </div>
          </div>

          <div className="small text-muted">
            Точек истории: {history.length}. История собирается фоновым потоком сервера
            (интервал настраивается в config.ini, раздел [resource_monitor]); графики
            показывают последние 120 точек.
          </div>
        </>
      )}
    </div>
  );
}
