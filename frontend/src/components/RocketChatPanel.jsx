import { useCallback, useEffect, useState } from 'react';

import {
  checkAlertServer,
  fetchAlertSettings,
  fetchAlertStats,
  testAlert,
  updateAlertSettings,
} from '../api/alerts.js';
import { useAuth } from '../state/auth.jsx';

// Панель «Rocket.Chat: уведомления об ошибках» (Этап 12).
// Интеграция отправляет сообщения об ошибках по типам (sync, cross_sync, job,
// query, connection, system) в Rocket.Chat: напрямую через Incoming Webhook
// или через alert-сервер RoketBot. Отключается галочкой «Включить» -
// по умолчанию выключена. Настройки хранятся в служебной БД и действуют
// сразу во всех воркерах, без перезапуска сервера.
// Задача 9: поля редактирует администратор (user.role === 'admin');
// кнопка «Проверить доступность» пингует сервер чата без отправки
// сообщения.

const EMPTY_FORM = {
  enabled: false,
  mode: 'webhook',
  url: '',
  token: '',
  token_set: false,
  channel: '',
  source: 'sql-web-client',
  min_level: 'error',
  categories: 'all',
  dedup_seconds: 60,
  rate_limit_per_minute: 30,
  timeout_seconds: 5,
  retries: 2,
};

const LEVELS = ['info', 'warning', 'error', 'critical'];

export default function RocketChatPanel() {
  // Задача 9: раньше здесь читалось несуществующее поле isAdmin из
  // контекста (всегда undefined) - из-за этого ВСЕ поля формы были
  // заблокированы даже для администратора. Роль вычисляется так же,
  // как на странице «Настройки».
  const { user } = useAuth();
  const isAdmin = user?.role === 'admin';
  const [form, setForm] = useState(EMPTY_FORM);
  const [loading, setLoading] = useState(false);
  const [busy, setBusy] = useState(false);
  const [checking, setChecking] = useState(false);
  const [error, setError] = useState(null);
  const [message, setMessage] = useState(null);
  const [stats, setStats] = useState(null);

  const set = (field, value) => setForm((prev) => ({ ...prev, [field]: value }));

  const load = useCallback(async () => {
    setLoading(true);
    setError(null);
    try {
      const data = await fetchAlertSettings();
      setForm({ ...EMPTY_FORM, ...data, token: '' });
    } catch (err) {
      setError((err && (err.message || err.code)) || 'Не удалось загрузить настройки');
    } finally {
      setLoading(false);
    }
  }, []);

  useEffect(() => {
    load();
  }, [load]);

  const loadStats = useCallback(async () => {
    try {
      setStats(await fetchAlertStats());
    } catch {
      setStats(null);
    }
  }, []);

  useEffect(() => {
    loadStats();
    const timer = setInterval(loadStats, 10000);
    return () => clearInterval(timer);
  }, [loadStats]);

  async function handleSave(event) {
    event.preventDefault();
    setBusy(true);
    setError(null);
    setMessage(null);
    try {
      const saved = await updateAlertSettings({
        enabled: form.enabled,
        mode: form.mode,
        url: form.url.trim(),
        // Маска «******» означает «токен не меняли»
        token: form.token.trim() || (form.token_set ? '******' : ''),
        channel: form.channel.trim(),
        source: form.source.trim() || 'sql-web-client',
        min_level: form.min_level,
        categories: form.categories.trim() || 'all',
        dedup_seconds: Number(form.dedup_seconds) || 0,
        rate_limit_per_minute: Number(form.rate_limit_per_minute) || 0,
        timeout_seconds: Number(form.timeout_seconds) || 5,
        retries: Number(form.retries) || 0,
      });
      setForm({ ...EMPTY_FORM, ...saved, token: '' });
      setMessage(
        saved.enabled
          ? 'Настройки сохранены: интеграция включена, действует сразу'
          : 'Настройки сохранены: интеграция выключена'
      );
    } catch (err) {
      setError((err && (err.message || err.code)) || 'Не удалось сохранить настройки');
    } finally {
      setBusy(false);
    }
  }

  async function handleTest() {
    setBusy(true);
    setError(null);
    setMessage(null);
    try {
      const result = await testAlert('info');
      if (result.ok) {
        setMessage(result.detail || 'Тестовое сообщение отправлено');
      } else {
        setError(
          (result.error || 'Тест не пройден') + (result.hint ? ' · ' + result.hint : '')
        );
      }
      loadStats();
    } catch (err) {
      setError((err && (err.message || err.code)) || 'Не удалось отправить тест');
    } finally {
      setBusy(false);
    }
  }

  // Задача 9: проверка доступности сервера чата по адресу из формы
  // (или сохраненным настройкам, если поле пустое) - без отправки
  // сообщения в чат
  async function handleCheckServer() {
    setChecking(true);
    setError(null);
    setMessage(null);
    try {
      const result = await checkAlertServer({
        mode: form.mode,
        url: form.url.trim(),
        timeout_seconds: Number(form.timeout_seconds) || 5,
      });
      if (result.reachable) {
        setMessage(
          (result.detail || `Сервер доступен (HTTP ${result.status ?? 200})`) +
            ` · режим: ${result.mode === 'alert_server' ? 'alert-сервер RoketBot' : 'webhook Rocket.Chat'}`
        );
      } else {
        setError(
          (result.error || 'Сервер недоступен') + (result.hint ? ' · ' + result.hint : '')
        );
      }
    } catch (err) {
      setError((err && (err.message || err.code)) || 'Не удалось проверить доступность сервера');
    } finally {
      setChecking(false);
    }
  }

  return (
    <div className="card">
      <div className="card-header d-flex flex-wrap justify-content-between align-items-center gap-2">
        <span className="fw-semibold">Rocket.Chat: уведомления об ошибках</span>
        <span
          className={
            'badge ' + (form.enabled ? 'text-bg-success' : 'text-bg-secondary')
          }
        >
          {form.enabled ? 'включено' : 'выключено'}
        </span>
      </div>
      <div className="card-body">
        {loading ? (
          <div className="small text-muted">Загрузка настроек...</div>
        ) : (
          <form className="row g-3" onSubmit={handleSave}>
            <div className="col-md-3">
              <div className="form-check form-switch">
                <input
                  className="form-check-input"
                  type="checkbox"
                  role="switch"
                  id="alerts-enabled"
                  checked={form.enabled}
                  onChange={(e) => set('enabled', e.target.checked)}
                />
                <label className="form-check-label" htmlFor="alerts-enabled">
                  Включить уведомления
                </label>
              </div>
            </div>
            <div className="col-md-3">
              <label className="form-label form-label-sm">Режим доставки</label>
              <select
                className="form-select form-select-sm"
                value={form.mode}
                onChange={(e) => set('mode', e.target.value)}
              >
                <option value="webhook">Webhook Rocket.Chat</option>
                <option value="alert_server">Alert-сервер RoketBot</option>
              </select>
            </div>
            <div className="col-md-6">
              <label className="form-label form-label-sm">URL</label>
              <input
                className="form-control form-control-sm"
                value={form.url}
                onChange={(e) => set('url', e.target.value)}
                placeholder="https://chat.example.com/hooks/XXXXXXXX"
                disabled={!isAdmin}
              />
            </div>
            <div className="col-md-3">
              <label className="form-label form-label-sm">
                Токен {form.token_set ? '(задан, введите новый для замены)' : ''}
              </label>
              <input
                className="form-control form-control-sm"
                type="password"
                value={form.token}
                onChange={(e) => set('token', e.target.value)}
                placeholder={form.token_set ? '******' : 'не задан'}
                disabled={!isAdmin}
              />
            </div>
            <div className="col-md-3">
              <label className="form-label form-label-sm">Канал (опционально)</label>
              <input
                className="form-control form-control-sm"
                value={form.channel}
                onChange={(e) => set('channel', e.target.value)}
                placeholder="operations"
                disabled={!isAdmin}
              />
            </div>
            <div className="col-md-3">
              <label className="form-label form-label-sm">Источник (source)</label>
              <input
                className="form-control form-control-sm"
                value={form.source}
                onChange={(e) => set('source', e.target.value)}
                disabled={!isAdmin}
              />
            </div>
            <div className="col-md-3">
              <label className="form-label form-label-sm">Минимальный уровень</label>
              <select
                className="form-select form-select-sm"
                value={form.min_level}
                onChange={(e) => set('min_level', e.target.value)}
                disabled={!isAdmin}
              >
                {LEVELS.map((level) => (
                  <option key={level} value={level}>
                    {level}
                  </option>
                ))}
              </select>
            </div>
            <div className="col-md-6">
              <label className="form-label form-label-sm">
                Типы ошибок (через запятую; all - все)
              </label>
              <input
                className="form-control form-control-sm"
                value={form.categories}
                onChange={(e) => set('categories', e.target.value)}
                placeholder="all или sync, cross_sync, job"
                disabled={!isAdmin}
              />
            </div>
            <div className="col-md-2">
              <label className="form-label form-label-sm">Дедуп, с</label>
              <input
                className="form-control form-control-sm"
                type="number"
                min="0"
                value={form.dedup_seconds}
                onChange={(e) => set('dedup_seconds', e.target.value)}
                disabled={!isAdmin}
              />
            </div>
            <div className="col-md-2">
              <label className="form-label form-label-sm">Лимит/мин</label>
              <input
                className="form-control form-control-sm"
                type="number"
                min="0"
                value={form.rate_limit_per_minute}
                onChange={(e) => set('rate_limit_per_minute', e.target.value)}
                disabled={!isAdmin}
              />
            </div>
            <div className="col-md-2">
              <label className="form-label form-label-sm">Таймаут, с</label>
              <input
                className="form-control form-control-sm"
                type="number"
                min="1"
                value={form.timeout_seconds}
                onChange={(e) => set('timeout_seconds', e.target.value)}
                disabled={!isAdmin}
              />
            </div>
            <div className="col-md-2">
              <label className="form-label form-label-sm">Повторы</label>
              <input
                className="form-control form-control-sm"
                type="number"
                min="0"
                max="5"
                value={form.retries}
                onChange={(e) => set('retries', e.target.value)}
                disabled={!isAdmin}
              />
            </div>
            <div className="col-12 d-flex flex-wrap align-items-center gap-2">
              {isAdmin && (
                <>
                  <button type="submit" className="btn btn-sm btn-primary" disabled={busy}>
                    Сохранить
                  </button>
                  <button
                    type="button"
                    className="btn btn-sm btn-outline-secondary"
                    disabled={busy}
                    onClick={handleTest}
                  >
                    Проверить
                  </button>
                  <button
                    type="button"
                    className="btn btn-sm btn-outline-secondary"
                    disabled={busy || checking || loading}
                    onClick={handleCheckServer}
                    title={
                      'Проверяет, отвечает ли сервер чата по указанному адресу ' +
                      '(любой HTTP-ответ считается доступностью; сообщение в чат не отправляется)'
                    }
                  >
                    {checking ? 'Проверка...' : 'Проверить доступность'}
                  </button>
                  <button
                    type="button"
                    className="btn btn-sm btn-outline-secondary"
                    disabled={busy || loading}
                    onClick={load}
                  >
                    Перезагрузить
                  </button>
                </>
              )}
              {!isAdmin && (
                <span className="small text-muted">
                  Изменение настроек доступно администратору.
                </span>
              )}
              {stats && (
                <span className="small text-muted ms-auto">
                  отправлено: {stats.sent} · сбоев: {stats.failed} · дедуп: {stats.suppressed} ·
                  отброшено: {stats.dropped} · в очереди: {stats.queued}
                </span>
              )}
            </div>
          </form>
        )}
        {error && <div className="alert alert-danger py-2 mt-3 mb-0">{error}</div>}
        {message && <div className="alert alert-success py-2 mt-3 mb-0">{message}</div>}
      </div>
    </div>
  );
}
