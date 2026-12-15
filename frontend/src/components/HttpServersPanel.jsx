import { useCallback, useEffect, useState } from 'react';
import { Link } from 'react-router-dom';

import {
  createHttpServer,
  deleteHttpServer,
  fetchHttpServers,
  testDraftHttpServer,
  testSavedHttpServer,
  updateHttpServer,
} from '../api/httpServers.js';
import { useAuth } from '../state/auth.jsx';

// Панель «Серверы приложений (HTTP)» на странице «Настройки» (задача 17).
// Серверы приложений - источники zip-архивов файлов измерений (по образцу
// ArchiveFiles.jsp проекта Main): ссылка на файл строится как
// <base_url>/<Path>/<имя-до-точки>.zip, без Path -
// <base_url>/Archive/<установка>/<имя-до-точки>.zip (задача 22) из таблицы
// Files выбранной БД. Скачивание и
// подключение распакованных файлов - на странице «Файлы с HTTP-сервера».
// Настраивает администратор; токен хранится зашифрованным (Fernet) и
// отправляется на сервер как заголовок Authorization: Bearer.

const EMPTY_FORM = {
  name: '',
  baseUrl: '',
  token: '',
  timeoutSeconds: 10,
};

export default function HttpServersPanel() {
  const { user } = useAuth();
  const isAdmin = user?.role === 'admin';
  const [servers, setServers] = useState([]);
  const [loading, setLoading] = useState(false);
  const [busy, setBusy] = useState(false);
  const [formOpen, setFormOpen] = useState(false);
  const [editingId, setEditingId] = useState(null);
  const [form, setForm] = useState(EMPTY_FORM);
  const [tokenSet, setTokenSet] = useState(false);
  const [checking, setChecking] = useState({});
  const [error, setError] = useState(null);
  const [message, setMessage] = useState(null);

  const set = (field, value) => setForm((prev) => ({ ...prev, [field]: value }));

  const load = useCallback(async () => {
    setLoading(true);
    setError(null);
    try {
      setServers(await fetchHttpServers());
    } catch (err) {
      setError((err && (err.message || err.code)) || 'Не удалось загрузить список серверов');
    } finally {
      setLoading(false);
    }
  }, []);

  useEffect(() => {
    load();
  }, [load]);

  function openCreateForm() {
    setError(null);
    setMessage(null);
    setForm(EMPTY_FORM);
    setTokenSet(false);
    setEditingId(null);
    setFormOpen(true);
  }

  function openEditForm(server) {
    setError(null);
    setMessage(null);
    setForm({
      name: server.name,
      baseUrl: server.base_url,
      token: '',
      timeoutSeconds: server.timeout_seconds,
    });
    setTokenSet(Boolean(server.has_token));
    setEditingId(server.id);
    setFormOpen(true);
  }

  async function handleSubmit(event) {
    event.preventDefault();
    setBusy(true);
    setError(null);
    setMessage(null);
    try {
      if (editingId) {
        await updateHttpServer(editingId, {
          name: form.name.trim(),
          baseUrl: form.baseUrl.trim(),
          // пустое поле = «не менять»; удалить токен нельзя случайно
          token: form.token.trim() || undefined,
          timeoutSeconds: form.timeoutSeconds,
        });
        setMessage(`Сервер "${form.name.trim()}" обновлен`);
      } else {
        await createHttpServer({
          name: form.name.trim(),
          baseUrl: form.baseUrl.trim(),
          token: form.token,
          timeoutSeconds: form.timeoutSeconds,
        });
        setMessage(`Сервер "${form.name.trim()}" добавлен`);
      }
      setFormOpen(false);
      await load();
    } catch (err) {
      setError((err && (err.message || err.code)) || 'Не удалось сохранить сервер');
    } finally {
      setBusy(false);
    }
  }

  async function handleDraftCheck() {
    setBusy(true);
    setError(null);
    setMessage(null);
    try {
      const result = await testDraftHttpServer({
        baseUrl: form.baseUrl.trim(),
        token: form.token.trim(),
        timeoutSeconds: Math.min(Number(form.timeoutSeconds) || 5, 60),
      });
      if (result.reachable) {
        setMessage(result.detail || `Сервер доступен (HTTP ${result.status ?? 200})`);
      } else {
        setError((result.error || 'Сервер недоступен') + (result.hint ? ' · ' + result.hint : ''));
      }
    } catch (err) {
      setError((err && (err.message || err.code)) || 'Не удалось проверить доступность');
    } finally {
      setBusy(false);
    }
  }

  async function handleSavedCheck(server) {
    setChecking((prev) => ({ ...prev, [server.id]: true }));
    setError(null);
    setMessage(null);
    try {
      const result = await testSavedHttpServer(server.id);
      if (result.reachable) {
        setMessage(`${server.name}: ${result.detail || `доступен (HTTP ${result.status ?? 200})`}`);
      } else {
        setError(
          `${server.name}: ${(result.error || 'недоступен') + (result.hint ? ' · ' + result.hint : '')}`
        );
      }
    } catch (err) {
      setError((err && (err.message || err.code)) || 'Не удалось проверить доступность');
    } finally {
      setChecking((prev) => ({ ...prev, [server.id]: false }));
    }
  }

  async function handleDelete(server) {
    if (!window.confirm(`Удалить сервер "${server.name}"?`)) return;
    setBusy(true);
    setError(null);
    setMessage(null);
    try {
      await deleteHttpServer(server.id);
      setMessage(`Сервер "${server.name}" удален`);
      await load();
    } catch (err) {
      setError((err && (err.message || err.code)) || 'Не удалось удалить сервер');
    } finally {
      setBusy(false);
    }
  }

  return (
    <div className="card">
      <div className="card-header d-flex flex-wrap justify-content-between align-items-center gap-2">
        <span className="fw-semibold">Серверы приложений (HTTP)</span>
        <div className="d-flex align-items-center gap-2">
          <span className="badge text-bg-secondary">{servers.length}</span>
          <button
            type="button"
            className="btn btn-sm btn-outline-secondary py-0"
            onClick={load}
            disabled={loading}
          >
            Обновить
          </button>
          {isAdmin && !formOpen && (
            <button type="button" className="btn btn-sm btn-primary py-0" onClick={openCreateForm}>
              Добавить сервер
            </button>
          )}
        </div>
      </div>

      {formOpen && (
        <div className="card-body border-bottom">
          <div className="small text-muted mb-2">
            {editingId ? 'Изменение сервера приложений' : 'Новый сервер приложений'}
            {' — '}
            адрес используется как префикс ссылок на файлы: base_url/Path/ИмяФайла
            (таблица Files выбранной БД, как в архиве НПК-2).
          </div>
          <form className="row g-3" onSubmit={handleSubmit}>
            <div className="col-md-3">
              <label className="form-label form-label-sm">Название</label>
              <input
                className="form-control form-control-sm"
                value={form.name}
                onChange={(e) => set('name', e.target.value)}
                placeholder="НПК-2 архив"
                required
                disabled={!isAdmin}
              />
            </div>
            <div className="col-md-5">
              <label className="form-label form-label-sm">Адрес (base URL)</label>
              <input
                className="form-control form-control-sm"
                value={form.baseUrl}
                onChange={(e) => set('baseUrl', e.target.value)}
                placeholder="http://192.168.1.10/Archives"
                required
                disabled={!isAdmin}
              />
            </div>
            <div className="col-md-2">
              <label className="form-label form-label-sm">
                Токен {tokenSet ? '(задан)' : '(опционально)'}
              </label>
              <input
                className="form-control form-control-sm"
                type="password"
                value={form.token}
                onChange={(e) => set('token', e.target.value)}
                placeholder={tokenSet ? 'оставьте пустым, чтобы не менять' : 'Bearer-токен'}
                disabled={!isAdmin}
              />
            </div>
            <div className="col-md-2">
              <label className="form-label form-label-sm">Таймаут, с</label>
              <input
                className="form-control form-control-sm"
                type="number"
                min="1"
                max="120"
                value={form.timeoutSeconds}
                onChange={(e) => set('timeoutSeconds', e.target.value)}
                disabled={!isAdmin}
              />
            </div>
            <div className="col-12 d-flex flex-wrap gap-2">
              <button type="submit" className="btn btn-sm btn-primary" disabled={busy}>
                {editingId ? 'Сохранить' : 'Добавить'}
              </button>
              <button
                type="button"
                className="btn btn-sm btn-outline-secondary"
                disabled={busy || !form.baseUrl.trim()}
                onClick={handleDraftCheck}
                title="Проверяет, отвечает ли сервер по указанному адресу (любой HTTP-ответ считается доступностью)"
              >
                Проверить доступность
              </button>
              <button
                type="button"
                className="btn btn-sm btn-outline-secondary"
                onClick={() => setFormOpen(false)}
                disabled={busy}
              >
                Отмена
              </button>
            </div>
          </form>
        </div>
      )}

      <div className="card-body p-0">
        {loading ? (
          <div className="p-3 small text-muted">Загрузка...</div>
        ) : servers.length === 0 ? (
          <div className="p-3 small text-muted">
            Серверов приложений нет.
            {isAdmin
              ? ' Нажмите «Добавить сервер» и укажите адрес сервера с zip-архивами файлов.'
              : ' Попросите администратора добавить сервер на странице «Настройки».'}
          </div>
        ) : (
          <table className="table table-sm table-hover mb-0 align-middle">
            <thead>
              <tr>
                <th>ID</th>
                <th>Название</th>
                <th>Адрес</th>
                <th>Токен</th>
                <th>Таймаут</th>
                <th className="text-end">Действия</th>
              </tr>
            </thead>
            <tbody>
              {servers.map((server) => (
                <tr key={server.id}>
                  <td>{server.id}</td>
                  <td className="fw-semibold">{server.name}</td>
                  <td className="small text-muted text-truncate" style={{ maxWidth: 320 }}>
                    {server.base_url}
                  </td>
                  <td className="small">{server.has_token ? 'задан' : '—'}</td>
                  <td className="small">{server.timeout_seconds} с</td>
                  <td className="text-end">
                    <div className="d-inline-flex gap-1">
                      <button
                        type="button"
                        className="btn btn-sm btn-outline-primary py-0"
                        disabled={Boolean(checking[server.id])}
                        onClick={() => handleSavedCheck(server)}
                      >
                        {checking[server.id] ? '...' : 'Проверить'}
                      </button>
                      {isAdmin && (
                        <>
                          <button
                            type="button"
                            className="btn btn-sm btn-outline-secondary py-0"
                            onClick={() => openEditForm(server)}
                          >
                            Изменить
                          </button>
                          <button
                            type="button"
                            className="btn btn-sm btn-outline-danger py-0"
                            disabled={busy}
                            onClick={() => handleDelete(server)}
                          >
                            Удалить
                          </button>
                        </>
                      )}
                    </div>
                  </td>
                </tr>
              ))}
            </tbody>
          </table>
        )}
      </div>

      <div className="card-footer small text-muted">
        Файлы с настроенного сервера скачиваются на странице{' '}
        <Link to="/http-files">«Файлы с HTTP-сервера»</Link>: выбор файла из таблицы Files,
        скачивание zip, распаковка и подключение как источника данных.
      </div>

      {error && <div className="alert alert-danger py-2 mt-3 mb-0">{error}</div>}
      {message && <div className="alert alert-success py-2 mt-3 mb-0">{message}</div>}
    </div>
  );
}
