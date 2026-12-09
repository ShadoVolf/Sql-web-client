import { useCallback, useEffect, useState } from 'react';
import { Link } from 'react-router-dom';

import {
  cleanupStaging,
  createDbfConnection,
  fetchConnections,
  fetchMdbCapabilities,
  fetchMdbLimits,
  fetchStagingInfo,
  importDbfToStaging,
  importMdbToStaging,
  uploadMdbFile,
  inspectDbfFolder,
  testDbfConnection,
} from '../api/files.js';

// Страница подключения и обслуживания файловых источников (.dbf и .mdb) (Этап 4).
export default function Files() {
  const [connections, setConnections] = useState([]);
  const [dbfName, setDbfName] = useState('');
  const [dbfFolder, setDbfFolder] = useState('');
  const [dbfEncoding, setDbfEncoding] = useState('cp866');
  const [dbfReadOnly, setDbfReadOnly] = useState(false);
  const [preview, setPreview] = useState(null);
  const [statusMsg, setStatusMsg] = useState(null);
  const [error, setError] = useState(null);
  const [busy, setBusy] = useState(false);
  const [mdbLimits, setMdbLimits] = useState(null);
  const [mdbCaps, setMdbCaps] = useState(null);
  const [stagingInfo, setStagingInfo] = useState(null);
  const [mdbFile, setMdbFile] = useState(null);
  const [mdbName, setMdbName] = useState('');
  const [mdbReadOnly, setMdbReadOnly] = useState(true);

  const loadFileConnections = useCallback(async () => {
    try {
      const items = await fetchConnections();
      setConnections(items.filter((item) => item.kind === 'dbf' || item.kind === 'mdb' || item.params?.staging));
      const stg = await fetchStagingInfo();
      setStagingInfo(stg);
    } catch {
      // Игнорируем временную ошибку загрузки
    }
  }, []);

  useEffect(() => {
    loadFileConnections();
    fetchMdbLimits().then(setMdbLimits).catch(() => {});
    fetchMdbCapabilities().then(setMdbCaps).catch(() => {});
  }, [loadFileConnections]);

  async function handleInspectFolder() {
    if (!dbfFolder.trim()) return;
    setBusy(true);
    setError(null);
    setStatusMsg(null);
    try {
      const data = await inspectDbfFolder(dbfFolder.trim(), dbfEncoding);
      setPreview(data);
    } catch (err) {
      setPreview(null);
      setError(err.message || 'Не удалось просканировать папку DBF');
    } finally {
      setBusy(false);
    }
  }

  async function handleTestDbf() {
    if (!dbfFolder.trim()) return;
    setBusy(true);
    setError(null);
    setStatusMsg(null);
    try {
      const res = await testDbfConnection(dbfFolder.trim(), dbfEncoding);
      if (res.ok) {
        setStatusMsg(`Подключение успешно: ${res.server_version} (${res.latency_ms} мс)`);
      } else {
        setError(res.error || 'Проверка подключения не пройдена');
      }
    } catch (err) {
      setError(err.message || 'Ошибка проверки подключения');
    } finally {
      setBusy(false);
    }
  }

  async function handleCreateDbf(e) {
    e.preventDefault();
    if (!dbfName.trim() || !dbfFolder.trim()) return;
    setBusy(true);
    setError(null);
    setStatusMsg(null);
    try {
      const created = await createDbfConnection({
        name: dbfName.trim(),
        folderPath: dbfFolder.trim(),
        encoding: dbfEncoding,
        readOnly: dbfReadOnly,
      });
      setStatusMsg(`Подключение DBF "${created.name}" создано (id=${created.id})`);
      setDbfName('');
      await loadFileConnections();
    } catch (err) {
      setError(err.message || 'Не удалось создать DBF-подключение');
    } finally {
      setBusy(false);
    }
  }

  return (
    <div className="d-flex flex-column gap-3">
      <h1 className="h4 mb-0">Файловые источники (.dbf / .mdb)</h1>

      {error && <div className="alert alert-danger py-2 mb-0">{error}</div>}
      {statusMsg && <div className="alert alert-success py-2 mb-0">{statusMsg}</div>}

      <div className="card">
        <div className="card-header fw-semibold">Подключение папки DBF (dBase / FoxPro)</div>
        <div className="card-body">
          <form onSubmit={handleCreateDbf} className="row g-3 align-items-end">
            <div className="col-md-3">
              <label className="form-label form-label-sm">Имя подключения</label>
              <input
                type="text"
                className="form-control form-control-sm"
                placeholder="Например: База 1С DBF"
                value={dbfName}
                onChange={(e) => setDbfName(e.target.value)}
                required
              />
            </div>
            <div className="col-md-4">
              <label className="form-label form-label-sm">Папка с файлами .dbf</label>
              <input
                type="text"
                className="form-control form-control-sm"
                placeholder="/data/dbf"
                value={dbfFolder}
                onChange={(e) => setDbfFolder(e.target.value)}
                required
              />
            </div>
            <div className="col-md-2">
              <label className="form-label form-label-sm">Кодировка</label>
              <select
                className="form-select form-select-sm"
                value={dbfEncoding}
                onChange={(e) => setDbfEncoding(e.target.value)}
              >
                <option value="cp866">cp866 (DOS)</option>
                <option value="cp1251">cp1251 (Windows)</option>
              </select>
            </div>
            <div className="col-md-3 d-flex flex-wrap gap-2 align-items-center">
              <div className="form-check me-2">
                <input
                  id="dbf-ro"
                  type="checkbox"
                  className="form-check-input"
                  checked={dbfReadOnly}
                  onChange={(e) => setDbfReadOnly(e.target.checked)}
                />
                <label className="form-check-label small" htmlFor="dbf-ro">
                  Только чтение
                </label>
              </div>
              <button
                type="button"
                className="btn btn-sm btn-outline-secondary"
                disabled={busy || !dbfFolder.trim()}
                onClick={handleInspectFolder}
              >
                Файлы
              </button>
              <button
                type="button"
                className="btn btn-sm btn-outline-primary"
                disabled={busy || !dbfFolder.trim()}
                onClick={handleTestDbf}
              >
                Тест
              </button>
              <button
                type="submit"
                className="btn btn-sm btn-primary"
                disabled={busy || !dbfName.trim() || !dbfFolder.trim()}
              >
                Создать
              </button>
            </div>
          </form>

          {preview && (
            <div className="mt-3">
              <div className="small fw-semibold mb-1">
                Найдено таблиц: {preview.tables.length} (кодировка {preview.encoding})
              </div>
              {preview.tables.length === 0 ? (
                <div className="small text-muted">В папке нет файлов .dbf.</div>
              ) : (
                <ul className="list-group list-group-flush small border rounded">
                  {preview.tables.map((t) => (
                    <li key={t.name} className="list-group-item py-1 d-flex justify-content-between">
                      <span>
                        <strong>{t.name}</strong> ({t.file})
                      </span>
                      <span className="text-muted">Колонок: {t.columns.length}</span>
                    </li>
                  ))}
                </ul>
              )}
            </div>
          )}
        </div>
      </div>

      <div className="card">
        <div className="card-header d-flex justify-content-between align-items-center">
          <div className="d-flex flex-wrap align-items-center gap-2">
            <span className="fw-semibold">Загрузка файла Microsoft Access (.mdb / .accdb)</span>
            {mdbCaps && (
              <span className="badge text-bg-secondary border">
                {mdbCaps.platform}: {mdbCaps.backend} ({mdbCaps.read_write_supported ? 'чтение и запись' : 'только чтение'})
              </span>
            )}
          </div>
          {mdbLimits && (
            <span className="small text-muted">
              Лимит: {mdbLimits.max_upload_mb} МБ · Свободно: {mdbLimits.free_space_mb} МБ
            </span>
          )}
        </div>
        <div className="card-body">
          <form
            className="row g-3 align-items-end"
            onSubmit={async (e) => {
              e.preventDefault();
              if (!mdbFile) return;
              setBusy(true);
              setError(null);
              setStatusMsg(null);
              try {
                const res = await uploadMdbFile(mdbFile, {
                  name: mdbName,
                  readOnly: mdbReadOnly,
                });
                setStatusMsg(
                  `Файл ${res.filename} (${Math.round(res.size_bytes / 1024)} КБ) загружен как "${res.connection_name}"`
                );
                setMdbName('');
                setMdbFile(null);
                await loadFileConnections();
                fetchMdbLimits().then(setMdbLimits).catch(() => {});
              } catch (err) {
                setError(err.message || 'Ошибка загрузки файла .mdb');
              } finally {
                setBusy(false);
              }
            }}
          >
            <div className="col-md-4">
              <label className="form-label form-label-sm">Файл .mdb / .accdb</label>
              <input
                type="file"
                accept=".mdb,.accdb"
                className="form-control form-control-sm"
                onChange={(e) => setMdbFile(e.target.files?.[0] || null)}
                required
              />
            </div>
            <div className="col-md-4">
              <label className="form-label form-label-sm">Имя подключения (необязательно)</label>
              <input
                type="text"
                className="form-control form-control-sm"
                placeholder="По имени файла"
                value={mdbName}
                onChange={(e) => setMdbName(e.target.value)}
              />
            </div>
            <div className="col-md-4 d-flex flex-wrap gap-2 align-items-center">
              <div className="form-check me-2">
                <input
                  id="mdb-ro"
                  type="checkbox"
                  className="form-check-input"
                  checked={mdbReadOnly}
                  onChange={(e) => setMdbReadOnly(e.target.checked)}
                />
                <label className="form-check-label small" htmlFor="mdb-ro">
                  Только чтение
                </label>
              </div>
              <button type="submit" className="btn btn-sm btn-primary" disabled={busy || !mdbFile}>
                Загрузить .mdb
              </button>
            </div>
          </form>
        </div>
      </div>

      <div className="card">
        <div className="card-header d-flex flex-wrap justify-content-between align-items-center gap-2">
          <div>
            <span className="fw-semibold">Подключенные файловые источники</span>
            {stagingInfo && (
              <span className="small text-muted ms-2">
                (Staging TTL: {stagingInfo.ttl_hours} ч, автоочистка каждые{' '}
                {Math.round(stagingInfo.cleanup_interval_seconds / 60)} мин)
              </span>
            )}
          </div>
          <div className="d-flex gap-2">
            <button
              type="button"
              className="btn btn-sm btn-outline-secondary py-0"
              disabled={busy}
              onClick={async () => {
                setBusy(true);
                setError(null);
                setStatusMsg(null);
                try {
                  const res = await cleanupStaging({ expiredOnly: true });
                  setStatusMsg(
                    `Удалено устаревших staging-подключений: ${res.deleted_count} (освобождено ${Math.round(res.freed_bytes / 1024)} КБ)`
                  );
                  await loadFileConnections();
                } catch (err) {
                  setError(err.message || 'Ошибка очистки устаревшего staging');
                } finally {
                  setBusy(false);
                }
              }}
            >
              Очистить устаревшие
            </button>
            <button
              type="button"
              className="btn btn-sm btn-outline-danger py-0"
              disabled={busy}
              onClick={async () => {
                setBusy(true);
                setError(null);
                setStatusMsg(null);
                try {
                  const res = await cleanupStaging({ expiredOnly: false });
                  setStatusMsg(
                    `Очищено staging-подключений: ${res.deleted_count} (освобождено ${Math.round(res.freed_bytes / 1024)} КБ)`
                  );
                  await loadFileConnections();
                } catch (err) {
                  setError(err.message || 'Ошибка очистки staging');
                } finally {
                  setBusy(false);
                }
              }}
            >
              Очистить весь staging
            </button>
          </div>
        </div>
        <div className="card-body p-0">
          {connections.length === 0 ? (
            <div className="p-3 small text-muted">Файловых подключений пока нет.</div>
          ) : (
            <table className="table table-sm mb-0 align-middle">
              <thead>
                <tr>
                  <th>ID</th>
                  <th>Название</th>
                  <th>Тип</th>
                  <th>Путь / параметры</th>
                  <th>Режим</th>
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
                    <td className="small text-muted">
                      {conn.params?.folder_path || conn.params?.file_path || '—'}{' '}
                      {conn.params?.encoding ? `(${conn.params.encoding})` : ''}
                    </td>
                    <td className="small">
                      {conn.params?.staging ? 'Staging SQLite' : conn.read_only ? 'Только чтение' : 'Чтение/запись'}
                    </td>
                    <td className="text-end">
                      <div className="d-inline-flex gap-2">
                        {(conn.kind === 'dbf' || conn.kind === 'mdb') && (
                          <button
                            type="button"
                            className="btn btn-sm btn-outline-primary py-0"
                            disabled={busy}
                            onClick={async () => {
                              setBusy(true);
                              setError(null);
                              setStatusMsg(null);
                              try {
                                const fn =
                                  conn.kind === 'mdb' ? importMdbToStaging : importDbfToStaging;
                                const res = await fn(conn.id);
                                setStatusMsg(
                                  `Импортировано таблиц: ${res.tables.length}, строк: ${res.total_rows} -> "${res.staging_connection_name}"`
                                );
                                await loadFileConnections();
                              } catch (err) {
                                setError(err.message || 'Ошибка импорта в staging SQLite');
                              } finally {
                                setBusy(false);
                              }
                            }}
                          >
                            В staging SQLite
                          </button>
                        )}
                        {conn.params?.staging && (
                          <>
                            <Link to="/tables" className="btn btn-sm btn-outline-secondary py-0">
                              Открыть в гриде
                            </Link>
                            <button
                              type="button"
                              className="btn btn-sm btn-outline-danger py-0"
                              disabled={busy}
                              onClick={async () => {
                                setBusy(true);
                                setError(null);
                                setStatusMsg(null);
                                try {
                                  const res = await cleanupStaging({ connectionId: conn.id });
                                  setStatusMsg(
                                    `Staging "${conn.name}" удален (освобождено ${Math.round(res.freed_bytes / 1024)} КБ)`
                                  );
                                  await loadFileConnections();
                                } catch (err) {
                                  setError(err.message || 'Ошибка удаления staging');
                                } finally {
                                  setBusy(false);
                                }
                              }}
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
    </div>
  );
}
