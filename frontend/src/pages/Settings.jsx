import { useCallback, useEffect, useMemo, useState } from 'react';
import { Link } from 'react-router-dom';

import {
  createConnection,
  deleteConnection,
  fetchConnections,
  testDraftConnection,
  testSavedConnection,
  updateConnection,
} from '../api/connections.js';
import { browseFileSystem } from '../api/files.js';
import { useAuth } from '../state/auth.jsx';
import { useTheme } from '../state/theme.jsx';
import FileSystemBrowser from '../components/FileSystemBrowser.jsx';
import HttpServersPanel from '../components/HttpServersPanel.jsx';
import RocketChatPanel from '../components/RocketChatPanel.jsx';

// Страница «Настройки» (этап 11): управление подключениями ко всем типам
// источников через интерфейс (раньше - только через Swagger) и выбор темы.

const KINDS = [
  { value: 'mysql', label: 'MySQL', server: true, defaultPort: 3306 },
  { value: 'mssql', label: 'Microsoft SQL Server', server: true, defaultPort: 1433 },
  { value: 'sqlite', label: 'SQLite (файл или папка)', file: true },
  { value: 'db2', label: 'IBM Db2', server: true, defaultPort: 50000 },
  { value: 'mdb', label: 'Microsoft Access (файл или папка)', file: true },
  { value: 'dbf', label: 'dBase / FoxPro .dbf (файл или папка)', file: true, dbf: true },
];

const EMPTY_FORM = {
  name: '',
  kind: 'mysql',
  host: '',
  port: '',
  database: '',
  username: '',
  password: '',
  path: '',
  pathMode: 'file',
  createNew: false,
  newDbName: '',
  encoding: 'cp866',
  readOnly: false,
  minRole: 'viewer',
};

function kindInfo(kind) {
  return KINDS.find((item) => item.value === kind) || KINDS[0];
}

function describeConnection(conn) {
  const p = conn.params || {};
  if (p.folder_path) return p.folder_path + (p.encoding ? ` (${p.encoding})` : '');
  if (p.file_path) return p.file_path;
  if (p.host) {
    const port = p.port ? `:${p.port}` : '';
    return `${p.host}${port}${p.database ? ` / ${p.database}` : ''}`;
  }
  if (p.database) return String(p.database);
  return '—';
}

// ----------------------- Форма подключения -----------------------

function ConnectionForm({ initial, busy, onCancel, onSubmit, onTest }) {
  const [form, setForm] = useState(initial.form);
  const [browserOpen, setBrowserOpen] = useState(false);
  const editing = Boolean(initial.id);
  const info = kindInfo(form.kind);

  function set(field, value) {
    setForm((prev) => ({ ...prev, [field]: value }));
  }

  function switchKind(kind) {
    const next = kindInfo(kind);
    setForm((prev) => ({
      ...prev,
      kind,
      port: next.server ? String(next.defaultPort) : '',
      pathMode: next.file ? (prev.pathMode === 'folder' ? 'folder' : 'file') : 'file',
      createNew: false,
      newDbName: '',
    }));
  }

  // Обозреватель файловой системы: для sqlite - режим sqlite_files (папки и
  // файлы БД), для dbf/mdb - прежние режимы выбора папки/файла (Этап 22)
  function browserMode() {
    if (form.kind === 'sqlite') return form.pathMode === 'folder' ? 'folders' : 'sqlite_files';
    if (form.kind === 'dbf') return form.pathMode === 'folder' || !info.file ? 'folders' : 'dbf_files';
    if (form.kind === 'mdb') return 'folders';
    return 'folders';
  }

  function handleBrowserSelect(path, isDir) {
    setBrowserOpen(false);
    if (!path) return;
    setForm((prev) => {
      const next = { ...prev, path };
      if (form.kind === 'sqlite') {
        // Этап 24: обозреватель возвращает и файлы, и папки. Файл БД ->
        // режим одного файла; папка (или путь без расширения БД) -> режим
        // папки. Раньше папка молча попадала в file_path, и создание новой
        // БД заканчивалось ошибкой «Файл БД уже существует».
        if (/\.(db|sqlite|sqlite3|db3)$/i.test(path)) {
          next.pathMode = 'file';
        } else {
          next.pathMode = 'folder';
        }
      }
      return next;
    });
  }

  function buildParams() {
    if (info.server) {
      const params = {};
      if (form.host.trim()) params.host = form.host.trim();
      if (form.port !== '' && form.port !== null) params.port = Number(form.port);
      if (form.database.trim()) params.database = form.database.trim();
      if (form.username.trim()) params.username = form.username.trim();
      return params;
    }
    if (form.kind === 'dbf') {
      return { folder_path: form.path.trim(), encoding: form.encoding };
    }
    // sqlite и mdb: файл -> file_path, папка -> folder_path
    const key = form.pathMode === 'folder' ? 'folder_path' : 'file_path';
    const params = { [key]: form.path.trim() };
    // Создание нового файла БД SQLite (этап 20, Этап 22): в режиме одного
    // файла - галочка create_new (файл по указанному пути), в режиме папки -
    // create_new + new_db_name (новая БД в выбранной папке)
    if (form.kind === 'sqlite' && form.createNew) {
      if (form.pathMode === 'file') {
        params.create_new = true;
      } else {
        params.create_new = true;
        params.new_db_name = form.newDbName.trim();
      }
    }
    return params;
  }

  function valid() {
    if (!form.name.trim()) return false;
    if (info.server && !form.host.trim()) return false;
    if (info.file && !form.path.trim()) return false;
    // новая БД в папке требует имя файла
    if (
      form.kind === 'sqlite' &&
      form.createNew &&
      form.pathMode === 'folder' &&
      !form.newDbName.trim()
    ) {
      return false;
    }
    return true;
  }

  return (
    <form
      className="row g-3 align-items-end"
      onSubmit={(e) => {
        e.preventDefault();
        if (!valid()) return;
        onSubmit({ ...form, params: buildParams() });
      }}
    >
      <div className="col-md-3">
        <label className="form-label form-label-sm">Имя подключения</label>
        <input
          type="text"
          className="form-control form-control-sm"
          value={form.name}
          onChange={(e) => set('name', e.target.value)}
          placeholder="Например: Основная база"
          required
        />
      </div>
      <div className="col-md-3">
        <label className="form-label form-label-sm">Тип источника</label>
        <select
          className="form-select form-select-sm"
          value={form.kind}
          onChange={(e) => switchKind(e.target.value)}
        >
          {KINDS.map((item) => (
            <option key={item.value} value={item.value}>
              {item.label}
            </option>
          ))}
        </select>
      </div>

      {info.server && (
        <>
          <div className="col-md-2">
            <label className="form-label form-label-sm">Сервер</label>
            <input
              type="text"
              className="form-control form-control-sm"
              value={form.host}
              onChange={(e) => set('host', e.target.value)}
              placeholder="192.168.1.10"
              required
            />
          </div>
          <div className="col-md-1">
            <label className="form-label form-label-sm">Порт</label>
            <input
              type="number"
              className="form-control form-control-sm"
              value={form.port}
              onChange={(e) => set('port', e.target.value)}
              min="1"
              max="65535"
            />
          </div>
          <div className="col-md-2">
            <label className="form-label form-label-sm">База данных</label>
            <input
              type="text"
              className="form-control form-control-sm"
              value={form.database}
              onChange={(e) => set('database', e.target.value)}
            />
          </div>
          <div className="col-md-2">
            <label className="form-label form-label-sm">Пользователь</label>
            <input
              type="text"
              className="form-control form-control-sm"
              value={form.username}
              onChange={(e) => set('username', e.target.value)}
            />
          </div>
          <div className="col-md-3">
            <label className="form-label form-label-sm">
              Пароль{editing && initial.hasPassword ? ' (не менять, если пусто)' : ''}
            </label>
            <input
              type="password"
              className="form-control form-control-sm"
              value={form.password}
              onChange={(e) => set('password', e.target.value)}
              autoComplete="new-password"
            />
          </div>
        </>
      )}

      {info.file && (
        <>
          {form.kind !== 'dbf' && (
            <div className="col-md-3">
              <label className="form-label form-label-sm">Режим</label>
              <div className="d-flex gap-3 pt-1">
                <div className="form-check">
                  <input
                    id="mode-file"
                    type="radio"
                    name="pathMode"
                    className="form-check-input"
                    checked={form.pathMode === 'file'}
                    onChange={() => set('pathMode', 'file')}
                  />
                  <label className="form-check-label small" htmlFor="mode-file">
                    Один файл
                  </label>
                </div>
                <div className="form-check">
                  <input
                    id="mode-folder"
                    type="radio"
                    name="pathMode"
                    className="form-check-input"
                    checked={form.pathMode === 'folder'}
                    onChange={() => set('pathMode', 'folder')}
                  />
                  <label className="form-check-label small" htmlFor="mode-folder">
                    Папка
                  </label>
                </div>
              </div>
            </div>
          )}
          <div className="col-md-5">
            <label className="form-label form-label-sm">
              {form.kind === 'dbf'
                ? 'Файл .dbf или папка с файлами'
                : form.pathMode === 'folder'
                  ? form.kind === 'sqlite'
                    ? 'Папка с файлами БД (.db, .sqlite, .sqlite3, .db3)'
                    : 'Папка с файлами Access (.mdb / .accdb / .qcc / .run)'
                  : form.kind === 'sqlite'
                    ? 'Файл БД SQLite'
                    : 'Файл Access (.mdb / .accdb / .qcc / .run)'}
            </label>
            <div className="d-flex gap-2">
              <input
                type="text"
                className="form-control form-control-sm"
                value={form.path}
                onChange={(e) => set('path', e.target.value)}
                placeholder={
                  form.pathMode === 'folder' || form.kind === 'dbf' ? '/data/base' : '/data/base/main.db'
                }
                required
              />
              <button
                type="button"
                className="btn btn-sm btn-outline-secondary text-nowrap"
                onClick={() => setBrowserOpen(true)}
                title="Выбрать папку или файл на сервере через обозреватель"
              >
                Выбрать…
              </button>
            </div>
            <div className="form-text small">
              {form.kind === 'sqlite'
                ? 'Папка: каждый файл БД в ней показывается отдельной базой в дереве'
                : form.kind === 'mdb'
                  ? 'Папка: файлы доступны только для чтения; для записи подключите файл отдельно'
                  : 'Можно указать один файл .dbf или папку с несколькими файлами'}
            </div>
          </div>
          {form.kind === 'sqlite' && form.pathMode === 'file' && !editing && (
            <div className="col-md-4">
              <div className="form-check">
                <input
                  id="sqlite-create-new"
                  type="checkbox"
                  className="form-check-input"
                  checked={form.createNew}
                  onChange={(e) => set('createNew', e.target.checked)}
                />
                <label className="form-check-label small" htmlFor="sqlite-create-new">
                  Создать новый файл БД
                </label>
              </div>
              <div className="form-text small">
                Файл создается пустым (недостающие папки в пути создаются автоматически);
                таблицы добавляются на вкладках «Таблицы» или «SQL-запросы»
              </div>
            </div>
          )}
          {form.kind === 'sqlite' && form.pathMode === 'folder' && !editing && (
            <div className="col-md-4">
              <div className="form-check">
                <input
                  id="sqlite-create-new-folder"
                  type="checkbox"
                  className="form-check-input"
                  checked={form.createNew}
                  onChange={(e) => set('createNew', e.target.checked)}
                />
                <label className="form-check-label small" htmlFor="sqlite-create-new-folder">
                  Создать новую БД в этой папке
                </label>
              </div>
              {form.createNew && (
                <input
                  type="text"
                  className="form-control form-control-sm mt-2"
                  value={form.newDbName}
                  onChange={(e) => set('newDbName', e.target.value)}
                  placeholder="имя файла, например measurements"
                  aria-label="Имя нового файла БД"
                />
              )}
              <div className="form-text small">
                Новая БД появляется в папке (расширение .db добавляется само) и сразу
                видна в дереве как отдельная база
              </div>
            </div>
          )}
          {form.kind === 'dbf' && (
            <div className="col-md-2">
              <label className="form-label form-label-sm">Кодировка</label>
              <select
                className="form-select form-select-sm"
                value={form.encoding}
                onChange={(e) => set('encoding', e.target.value)}
              >
                <option value="cp866">cp866 (DOS)</option>
                <option value="cp1251">cp1251 (Windows)</option>
              </select>
            </div>
          )}
        </>
      )}

      <div className="col-md-3">
        <label className="form-label form-label-sm">Минимальная роль</label>
        <select
          className="form-select form-select-sm"
          value={form.minRole}
          onChange={(e) => set('minRole', e.target.value)}
        >
          <option value="viewer">viewer - видна всем</option>
          <option value="editor">editor - редакторам и админам</option>
          <option value="admin">admin - только админам</option>
        </select>
      </div>
      <div className="col-md-3 d-flex flex-wrap gap-2 align-items-center">
        <div className="form-check me-2">
          <input
            id="conn-ro"
            type="checkbox"
            className="form-check-input"
            checked={form.readOnly}
            onChange={(e) => set('readOnly', e.target.checked)}
          />
          <label className="form-check-label small" htmlFor="conn-ro">
            Только чтение
          </label>
        </div>
        <button
          type="button"
          className="btn btn-sm btn-outline-primary"
          disabled={busy || !valid()}
          onClick={() => onTest({ ...form, params: buildParams() })}
        >
          Проверить связь
        </button>
        <button type="submit" className="btn btn-sm btn-primary" disabled={busy || !valid()}>
          {editing ? 'Сохранить' : 'Создать'}
        </button>
        <button type="button" className="btn btn-sm btn-outline-secondary" onClick={onCancel}>
          Отмена
        </button>
      </div>

      <FileSystemBrowser
        open={browserOpen}
        mode={browserMode()}
        title={
          form.kind === 'sqlite'
            ? 'Выбор файла или папки БД SQLite на сервере'
            : form.kind === 'dbf'
              ? 'Выбор файла .dbf / .mdt или папки на сервере'
              : 'Выбор файла или папки Access на сервере'
        }
        onCancel={() => setBrowserOpen(false)}
        onSelect={handleBrowserSelect}
      />
    </form>
  );
}

// ----------------------- Страница -----------------------

export default function Settings() {
  const { user } = useAuth();
  const { theme, setTheme } = useTheme();
  const isAdmin = user?.role === 'admin';

  const [connections, setConnections] = useState([]);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState(null);
  const [statusMsg, setStatusMsg] = useState(null);
  const [busy, setBusy] = useState(false);
  const [testing, setTesting] = useState({});
  const [formState, setFormState] = useState(null); // { id, hasPassword, form }

  const load = useCallback(async () => {
    setLoading(true);
    setError(null);
    try {
      const items = await fetchConnections();
      setConnections(items);
    } catch (err) {
      setError(err.message || 'Не удалось загрузить подключения');
    } finally {
      setLoading(false);
    }
  }, []);

  useEffect(() => {
    load();
  }, [load]);

  function openCreateForm() {
    setError(null);
    setStatusMsg(null);
    setFormState({ id: null, hasPassword: false, form: { ...EMPTY_FORM } });
  }

  function openEditForm(conn) {
    setError(null);
    setStatusMsg(null);
    const p = conn.params || {};
    const path = p.folder_path || p.file_path || '';
    setFormState({
      id: conn.id,
      hasPassword: Boolean(conn.has_password),
      form: {
        name: conn.name,
        kind: conn.kind,
        host: p.host || '',
        port: p.port !== undefined && p.port !== null ? String(p.port) : '',
        database: p.database || '',
        username: p.username || '',
        password: '',
        path,
        pathMode: p.folder_path ? 'folder' : 'file',
        createNew: false,
        newDbName: '',
        encoding: p.encoding || 'cp866',
        readOnly: Boolean(conn.read_only),
        minRole: conn.min_role || 'viewer',
      },
    });
  }

  async function handleSubmit({ name, kind, params, password, readOnly, minRole }) {
    setBusy(true);
    setError(null);
    setStatusMsg(null);
    try {
      if (formState.id) {
        await updateConnection(formState.id, {
          name: name.trim(),
          kind,
          params,
          password,
          readOnly,
          minRole,
        });
        setStatusMsg(`Подключение "${name.trim()}" обновлено`);
      } else {
        await createConnection({
          name: name.trim(),
          kind,
          params,
          password,
          readOnly,
          minRole,
        });
        setStatusMsg(`Подключение "${name.trim()}" создано`);
      }
      setFormState(null);
      await load();
    } catch (err) {
      setError(err.message || 'Не удалось сохранить подключение');
    } finally {
      setBusy(false);
    }
  }

  async function handleDraftTest({ kind, params, password, readOnly }) {
    setBusy(true);
    setError(null);
    setStatusMsg(null);
    try {
      const res = await testDraftConnection({ kind, params, password, readOnly });
      if (res.ok) {
        setStatusMsg(`Связь есть: ${res.server_version || 'сервер отвечает'} (${res.latency_ms} мс)`);
      } else {
        setError(res.error || 'Проверка связи не пройдена');
      }
    } catch (err) {
      setError(err.message || 'Ошибка проверки связи');
    } finally {
      setBusy(false);
    }
  }

  async function handleSavedTest(conn) {
    setTesting((prev) => ({ ...prev, [conn.id]: true }));
    setError(null);
    setStatusMsg(null);
    try {
      const res = await testSavedConnection(conn.id);
      if (res.ok) {
        setStatusMsg(`${conn.name}: связь есть, ${res.server_version || ''} (${res.latency_ms} мс)`);
      } else {
        setError(`${conn.name}: ${res.error || 'нет связи'}`);
      }
      await load();
    } catch (err) {
      setError(err.message || 'Ошибка проверки связи');
    } finally {
      setTesting((prev) => ({ ...prev, [conn.id]: false }));
    }
  }

  async function handleDelete(conn) {
    if (!window.confirm(`Удалить подключение "${conn.name}"?`)) return;
    setBusy(true);
    setError(null);
    setStatusMsg(null);
    try {
      // Этап 17: вместе с подключением сервер удаляет загруженный на него файл
      const res = await deleteConnection(conn.id);
      setStatusMsg(
        `Подключение "${conn.name}" удалено` +
          (res?.file_deleted
            ? `; загруженный файл удален (освобождено ${Math.round((res.freed_bytes || 0) / 1024)} КБ)`
            : '')
      );
      await load();
    } catch (err) {
      setError(err.message || 'Не удалось удалить подключение');
    } finally {
      setBusy(false);
    }
  }

  const statusBadge = useMemo(
    () => (conn) => {
      const st = conn.latest_status;
      if (!st) return <span className="badge text-bg-secondary">не проверялось</span>;
      if (st.status === 'up')
        return (
          <span className="badge text-bg-success" title={`задержка ${st.latency_ms} мс`}>
            доступно
          </span>
        );
      if (st.status === 'down')
        return (
          <span className="badge text-bg-danger" title={st.error || ''}>
            недоступно
          </span>
        );
      return <span className="badge text-bg-secondary">{st.status}</span>;
    },
    []
  );

  return (
    <div className="d-flex flex-column gap-3">
      <h1 className="h4 mb-0">Настройки</h1>

      {error && <div className="alert alert-danger py-2 mb-0">{error}</div>}
      {statusMsg && <div className="alert alert-success py-2 mb-0">{statusMsg}</div>}

      <div className="card">
        <div className="card-header d-flex flex-wrap justify-content-between align-items-center gap-2">
          <span className="fw-semibold">Подключения к базам данных</span>
          <div className="d-flex gap-2">
            <button
              type="button"
              className="btn btn-sm btn-outline-secondary py-0"
              onClick={load}
              disabled={loading}
            >
              Обновить список
            </button>
            {isAdmin && !formState && (
              <button type="button" className="btn btn-sm btn-primary py-0" onClick={openCreateForm}>
                Добавить подключение
              </button>
            )}
          </div>
        </div>

        {formState && (
          <div className="card-body border-bottom">
            <div className="small text-muted mb-2">
              {formState.id
                ? 'Изменение подключения'
                : 'Новое подключение: MySQL, MSSQL, Db2 - сервер и порт; SQLite - файл или папка; Access и DBF - файл или папка. Подключения работают одновременно, синхронизация между ними настраивается на странице «Синхронизации».'}
            </div>
            <ConnectionForm
              initial={formState}
              busy={busy}
              onCancel={() => setFormState(null)}
              onSubmit={handleSubmit}
              onTest={handleDraftTest}
            />
          </div>
        )}

        <div className="card-body p-0">
          {loading ? (
            <div className="p-3 small text-muted">Загрузка...</div>
          ) : connections.length === 0 ? (
            <div className="p-3 small text-muted">
              Подключений нет. {isAdmin ? 'Нажмите «Добавить подключение».' : 'Попросите администратора создать подключение.'}
            </div>
          ) : (
            <table className="table table-sm table-hover mb-0 align-middle">
              <thead>
                <tr>
                  <th>ID</th>
                  <th>Название</th>
                  <th>Тип</th>
                  <th>Адрес / путь</th>
                  <th>Режим</th>
                  <th>Мин. роль</th>
                  <th>Статус</th>
                  <th className="text-end">Действия</th>
                </tr>
              </thead>
              <tbody>
                {connections.map((conn) => (
                  <tr key={conn.id}>
                    <td>{conn.id}</td>
                    <td className="fw-semibold">{conn.name}</td>
                    <td>
                      <span className="badge bg-secondary">{conn.kind.toUpperCase()}</span>
                    </td>
                    <td className="small text-muted text-truncate" style={{ maxWidth: 260 }}>
                      {describeConnection(conn)}
                    </td>
                    <td className="small">{conn.read_only ? 'только чтение' : 'чтение/запись'}</td>
                    <td className="small">{conn.min_role}</td>
                    <td>{statusBadge(conn)}</td>
                    <td className="text-end">
                      <div className="d-inline-flex gap-1">
                        <button
                          type="button"
                          className="btn btn-sm btn-outline-primary py-0"
                          disabled={Boolean(testing[conn.id])}
                          onClick={() => handleSavedTest(conn)}
                        >
                          {testing[conn.id] ? '...' : 'Тест'}
                        </button>
                        {isAdmin && (
                          <>
                            <button
                              type="button"
                              className="btn btn-sm btn-outline-secondary py-0"
                              onClick={() => openEditForm(conn)}
                            >
                              Изменить
                            </button>
                            <button
                              type="button"
                              className="btn btn-sm btn-outline-danger py-0"
                              disabled={busy}
                              onClick={() => handleDelete(conn)}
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
      </div>

      <HttpServersPanel />

      <RocketChatPanel />

      <div className="card">
        <div className="card-header fw-semibold">Внешний вид</div>
        <div className="card-body d-flex flex-wrap align-items-center gap-3">
          <div className="btn-group" role="group" aria-label="Выбор темы">
            <input
              type="radio"
              className="btn-check"
              name="theme-btn"
              id="theme-dark"
              checked={theme === 'dark'}
              onChange={() => setTheme('dark')}
            />
            <label className="btn btn-outline-secondary btn-sm" htmlFor="theme-dark">
              Тёмная тема
            </label>
            <input
              type="radio"
              className="btn-check"
              name="theme-btn"
              id="theme-light"
              checked={theme === 'light'}
              onChange={() => setTheme('light')}
            />
            <label className="btn btn-outline-secondary btn-sm" htmlFor="theme-light">
              Светлая тема
            </label>
          </div>
          <span className="small text-muted">
            Выбор сохраняется в браузере; переключать можно и кнопкой в шапке.
          </span>
        </div>
      </div>

      <div className="card">
        <div className="card-header fw-semibold">Подсказки</div>
        <div className="card-body small">
          <ul className="mb-0">
            <li>
              Все подключения работают одновременно: выберите таблицу в дереве на странице{' '}
              <Link to="/tables">«Таблицы»</Link> или выполните SQL на странице{' '}
              <Link to="/queries">«SQL-запросы»</Link>.
            </li>
            <li>
              Перенос данных между любыми подключениями (в том числе между файлами SQLite,
              Access и серверами) настраивается на странице <Link to="/sync">«Синхронизации»</Link>.
            </li>
            <li>Загрузка файлов .mdb через браузер осталась на странице «Файлы (.dbf / .mdb)».</li>
          </ul>
        </div>
      </div>
    </div>
  );
}
