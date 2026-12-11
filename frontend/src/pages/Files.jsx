import { useCallback, useEffect, useState } from 'react';
import { Link } from 'react-router-dom';

import FileSystemBrowser from '../components/FileSystemBrowser.jsx';
import { deleteConnection } from '../api/connections.js';
import {
  cleanupStaging,
  createDbfConnection,
  fetchConnections,
  fetchMdbCapabilities,
  fetchMdbLimits,
  fetchStagingInfo,
  importDbfToStaging,
  importMdbToStaging,
  uploadDbfFile,
  uploadMdbFile,
  inspectDbfFolder,
  testDbfConnection,
} from '../api/files.js';

// Страница подключения и обслуживания файловых источников (.dbf, .mdt и .mdb) (Этап 4).

// Имя файла без расширения - кандидат для имени MDT/DBF-подключения;
// работает и для серверного пути, и для выбранного локального файла
function mdtNameFromFile(pathOrName) {
  const base = String(pathOrName || '').replace(/\\/g, '/').split('/').pop() || '';
  return base.replace(/\.(mdt|dbf)$/i, '');
}

// Имя файла Access без расширения (.mdb/.accdb/.qcc/.run) - кандидат
// для имени mdb-подключения (Этап 17, аналогично MDT из Этапа 15)
function mdbNameFromFile(pathOrName) {
  const base = String(pathOrName || '').replace(/\\/g, '/').split('/').pop() || '';
  return base.replace(/\.(mdb|accdb|qcc|run)$/i, '');
}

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
  // false - имя mdb-подключения не правилось вручную, обновляется при смене
  // файла; очистка поля возвращает автоимя (Этап 17, как у MDT)
  const [mdbNameDirty, setMdbNameDirty] = useState(false);
  const [mdbReadOnly, setMdbReadOnly] = useState(true);
  // Обозреватель файловой системы сервера (папка DBF или файл MDT)
  const [browserOpen, setBrowserOpen] = useState(false);
  const [browserMode, setBrowserMode] = useState('folders'); // folders | dbf_files
  // Карточка MDT (аналог dBase IV): файл на сервере или загрузка с клиента.
  // Имя подключения генерируется по имени файла автоматически и остается
  // редактируемым для оператора; при дубликате сервер добавит числовой
  // индекс: 010211-1a4, 010211-1a4 (2), ... (Этап 15)
  const [mdtName, setMdtName] = useState('');
  // false - имя не правилось вручную, автообновляется при смене файла;
  // очистка поля возвращает автоимя
  const [mdtNameDirty, setMdtNameDirty] = useState(false);
  const [mdtPath, setMdtPath] = useState('');
  const [mdtEncoding, setMdtEncoding] = useState('cp866');
  const [mdtReadOnly, setMdtReadOnly] = useState(true);
  const [mdtUploadFile, setMdtUploadFile] = useState(null);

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

  // Открытие обозревателя файловой системы сервера
  function openBrowser(mode) {
    setBrowserMode(mode);
    setBrowserOpen(true);
  }

  // Ввод пути к файлу на сервере: пока имя не правили - подставляем имя файла
  function handleMdtPathChange(e) {
    const { value } = e.target;
    setMdtPath(value);
    if (!mdtNameDirty) setMdtName(mdtNameFromFile(value));
  }

  function handleMdtNameChange(e) {
    const { value } = e.target;
    setMdtName(value);
    // имя считается авторучным, пока не пусто; очистка возвращает автоимя
    setMdtNameDirty(value.trim() !== '');
  }

  function handleBrowserSelect(path) {
    setBrowserOpen(false);
    if (!path) return;
    if (browserMode === 'folders') {
      setDbfFolder(path);
    } else {
      setMdtPath(path);
      if (!mdtNameDirty) setMdtName(mdtNameFromFile(path));
    }
  }

  // Создание подключения к файлу MDT (аналог dBase IV), лежащему на сервере.
  // Имя можно оставить пустым - сервер сгенерирует его по имени файла
  // и добавит числовой индекс при дубликате.
  async function handleCreateMdt() {
    if (!mdtPath.trim()) return;
    setBusy(true);
    setError(null);
    setStatusMsg(null);
    try {
      const created = await createDbfConnection({
        name: mdtName.trim(),
        folderPath: mdtPath.trim(),
        encoding: mdtEncoding,
        readOnly: mdtReadOnly,
      });
      setStatusMsg(
        `Подключение MDT "${created.name}" создано (id=${created.id})` +
          (created.name !== mdtName.trim() && mdtName.trim()
            ? ' - имя занято, добавлен числовой индекс'
            : '')
      );
      setMdtName('');
      setMdtNameDirty(false);
      setMdtPath('');
      await loadFileConnections();
    } catch (err) {
      setError(err.message || 'Не удалось создать MDT-подключение');
    } finally {
      setBusy(false);
    }
  }

  // Тест подключения к файлу MDT на сервере
  async function handleTestMdt() {
    if (!mdtPath.trim()) return;
    setBusy(true);
    setError(null);
    setStatusMsg(null);
    try {
      const res = await testDbfConnection(mdtPath.trim(), mdtEncoding);
      if (res.ok) {
        setStatusMsg(`MDT-файл доступен: ${res.server_version} (${res.latency_ms} мс)`);
      } else {
        setError(res.error || 'Проверка MDT-файла не пройдена');
      }
    } catch (err) {
      setError(err.message || 'Ошибка проверки MDT-файла');
    } finally {
      setBusy(false);
    }
  }

  // Загрузка .mdt/.dbf файла с клиента на сервер: имя из выбранного файла,
  // при дубликате сервер добавит числовой индекс
  function handleMdtUploadFileChange(e) {
    const picked = e.target.files?.[0] || null;
    setMdtUploadFile(picked);
    if (!mdtNameDirty && picked) setMdtName(mdtNameFromFile(picked.name));
  }

  async function handleUploadMdt(e) {
    e.preventDefault();
    if (!mdtUploadFile) return;
    setBusy(true);
    setError(null);
    setStatusMsg(null);
    try {
      const res = await uploadDbfFile(mdtUploadFile, {
        name: mdtName,
        encoding: mdtEncoding,
        readOnly: mdtReadOnly,
      });
      setStatusMsg(
        `Файл ${res.filename} (${Math.round(res.size_bytes / 1024)} КБ) загружен как "${res.connection_name}"`
      );
      setMdtName('');
      setMdtNameDirty(false);
      setMdtUploadFile(null);
      await loadFileConnections();
    } catch (err) {
      setError(err.message || 'Ошибка загрузки файла MDT');
    } finally {
      setBusy(false);
    }
  }

  // Загрузка файла Access с клиента: имя подключения подставляется по имени
  // файла автоматически и остается редактируемым для оператора; при дубликате
  // сервер добавит числовой индекс - sales, sales (2), ... (Этап 17)
  function handleMdbFileChange(e) {
    const picked = e.target.files?.[0] || null;
    setMdbFile(picked);
    if (!mdbNameDirty && picked) setMdbName(mdbNameFromFile(picked.name));
  }

  function handleMdbNameChange(e) {
    const { value } = e.target;
    setMdbName(value);
    // имя считается авторучным, пока не пусто; очистка возвращает автоимя
    setMdbNameDirty(value.trim() !== '');
  }

  async function handleUploadMdb(e) {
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
      const requested = mdbName.trim();
      setStatusMsg(
        `Файл ${res.filename} (${Math.round(res.size_bytes / 1024)} КБ) загружен как "${res.connection_name}"` +
          (requested && res.connection_name !== requested
            ? ' - имя занято, добавлен числовой индекс'
            : '')
      );
      setMdbName('');
      setMdbNameDirty(false);
      setMdbFile(null);
      await loadFileConnections();
      fetchMdbLimits().then(setMdbLimits).catch(() => {});
    } catch (err) {
      setError(err.message || 'Ошибка загрузки файла Access');
    } finally {
      setBusy(false);
    }
  }

  // Ручное удаление файлового подключения вместе с загруженным на сервер
  // файлом (Этап 17): раньше файл убирала только плановая очистка по расписанию
  async function handleDeleteFileConnection(conn) {
    const hasUploadedFile = Boolean(conn.params?.original_filename);
    const question = hasUploadedFile
      ? `Удалить подключение "${conn.name}"? Загруженный на сервер файл также будет удален.`
      : `Удалить подключение "${conn.name}"?`;
    if (!window.confirm(question)) return;
    setBusy(true);
    setError(null);
    setStatusMsg(null);
    try {
      const res = await deleteConnection(conn.id);
      setStatusMsg(
        `Подключение "${conn.name}" удалено` +
          (res?.file_deleted
            ? `, файл удален (освобождено ${Math.round((res.freed_bytes || 0) / 1024)} КБ)`
            : '')
      );
      await loadFileConnections();
    } catch (err) {
      setError(err.message || 'Не удалось удалить подключение');
    } finally {
      setBusy(false);
    }
  }

  return (
    <div className="d-flex flex-column gap-3">
      <h1 className="h4 mb-0">Файловые источники (.dbf / .mdt / .mdb)</h1>

      {error && <div className="alert alert-danger py-2 mb-0">{error}</div>}
      {statusMsg && <div className="alert alert-success py-2 mb-0">{statusMsg}</div>}

      <div className="card">
        <div className="card-header fw-semibold">
          Подключение папки DBF (dBase / FoxPro; файлы .dbf и .mdt видны как таблицы)
        </div>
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
              <label className="form-label form-label-sm">Папка с файлами .dbf / .mdt</label>
              <div className="input-group input-group-sm">
                <input
                  type="text"
                  className="form-control"
                  placeholder="/data/dbf"
                  value={dbfFolder}
                  onChange={(e) => setDbfFolder(e.target.value)}
                  required
                />
                <button
                  type="button"
                  className="btn btn-outline-secondary"
                  onClick={() => openBrowser('folders')}
                  title="Выбрать папку на сервере"
                >
                  Обзор...
                </button>
              </div>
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
                <div className="small text-muted">В папке нет файлов .dbf / .mdt.</div>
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
        <div className="card-header fw-semibold">
          Открытие файла MDT (аналог dBase IV / DBF) с кнопкой выбора файла
        </div>
        <div className="card-body">
          <div className="row g-3 align-items-end">
            <div className="col-md-3">
              <label className="form-label form-label-sm">
                Имя подключения (автоматически по имени файла, можно изменить)
              </label>
              <input
                type="text"
                className="form-control form-control-sm"
                placeholder="По имени файла; при дубликате - числовой индекс"
                value={mdtName}
                onChange={handleMdtNameChange}
              />
            </div>
            <div className="col-md-5">
              <label className="form-label form-label-sm">Файл .mdt (или .dbf) на сервере</label>
              <div className="input-group input-group-sm">
                <input
                  type="text"
                  className="form-control font-monospace"
                  placeholder="/data/meas/010211-1a4.MDT"
                  value={mdtPath}
                  onChange={handleMdtPathChange}
                />
                <button
                  type="button"
                  className="btn btn-outline-secondary"
                  onClick={() => openBrowser('dbf_files')}
                  title="Выбрать файл на сервере"
                >
                  Выбрать файл...
                </button>
              </div>
            </div>
            <div className="col-md-2">
              <label className="form-label form-label-sm">Кодировка</label>
              <select
                className="form-select form-select-sm"
                value={mdtEncoding}
                onChange={(e) => setMdtEncoding(e.target.value)}
              >
                <option value="cp866">cp866 (DOS)</option>
                <option value="cp1251">cp1251 (Windows)</option>
              </select>
            </div>
            <div className="col-md-2 d-flex flex-wrap gap-2 align-items-center">
              <div className="form-check me-2">
                <input
                  id="mdt-ro"
                  type="checkbox"
                  className="form-check-input"
                  checked={mdtReadOnly}
                  onChange={(e) => setMdtReadOnly(e.target.checked)}
                />
                <label className="form-check-label small" htmlFor="mdt-ro">
                  Только чтение
                </label>
              </div>
              <button
                type="button"
                className="btn btn-sm btn-outline-primary"
                disabled={busy || !mdtPath.trim()}
                onClick={handleTestMdt}
              >
                Тест
              </button>
              <button
                type="button"
                className="btn btn-sm btn-primary"
                disabled={busy || !mdtPath.trim()}
                onClick={handleCreateMdt}
              >
                Открыть
              </button>
            </div>
          </div>

          <hr className="my-3" />
          <form className="row g-3 align-items-end" onSubmit={handleUploadMdt}>
            <div className="col-md-5">
              <label className="form-label form-label-sm">
                Либо загрузите файл .mdt / .dbf с компьютера
              </label>
              <input
                type="file"
                accept=".mdt,.dbf"
                className="form-control form-control-sm"
                onChange={handleMdtUploadFileChange}
              />
            </div>
            <div className="col-md-3 d-flex align-items-end">
              <button
                type="submit"
                className="btn btn-sm btn-outline-primary"
                disabled={busy || !mdtUploadFile}
              >
                Загрузить файл
              </button>
            </div>
            <div className="col-12 small text-muted">
              MDT открывается как обычная DBF-таблица: имя файла (без расширения) становится именем
              таблицы. Имя подключения подставляется по имени файла автоматически (поле можно
              исправить вручную); если такое имя уже занято, сервер добавит числовой индекс —
              010211-1a4 (2), 010211-1a4 (3) и т.д. Дальше файл доступен в SQL-запросах, таблицах
              и синхронизациях наравне с .dbf: в запросах можно писать и просто "имя таблицы",
              и с префиксом псевдобазы dbf."имя таблицы".
            </div>
          </form>
        </div>
      </div>

      <div className="card">
        <div className="card-header d-flex justify-content-between align-items-center">
          <div className="d-flex flex-wrap align-items-center gap-2">
            <span className="fw-semibold">Загрузка файла Microsoft Access (.mdb / .accdb / .qcc / .run)</span>
            {mdbCaps && (
              <span className="badge text-bg-secondary border">
                {mdbCaps.platform}: {{
                  pyodbc: 'pyodbc + Access Engine',
                  mdbtools: 'mdbtools',
                  python: 'чистый Python (access-parser)',
                }[mdbCaps.backend] || mdbCaps.backend} ({mdbCaps.read_write_supported ? 'чтение и запись' : 'только чтение'})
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
          <form className="row g-3 align-items-end" onSubmit={handleUploadMdb}>
            <div className="col-md-4">
              <label className="form-label form-label-sm">Файл .mdb / .accdb / .qcc / .run</label>
              <input
                type="file"
                accept=".mdb,.accdb,.qcc,.run"
                className="form-control form-control-sm"
                onChange={handleMdbFileChange}
                required
              />
            </div>
            <div className="col-md-4">
              <label className="form-label form-label-sm">
                Имя подключения (автоматически по имени файла, можно изменить)
              </label>
              <input
                type="text"
                className="form-control form-control-sm"
                placeholder="По имени файла; при дубликате - числовой индекс"
                value={mdbName}
                onChange={handleMdbNameChange}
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
                Загрузить файл Access
              </button>
            </div>
            <div className="col-12 small text-muted">
              Имя подключения подставляется по имени загруженного файла (без расширения) и его
              можно исправить перед загрузкой; если такое имя уже занято, сервер добавит числовой
              индекс — sales, sales (2), sales (3) и т.д.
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
                          <>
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
                            <button
                              type="button"
                              className="btn btn-sm btn-outline-danger py-0"
                              disabled={busy}
                              title={
                                conn.params?.original_filename
                                  ? 'Удалить подключение и загруженный на сервер файл'
                                  : 'Удалить подключение (файлы на сервере не изменяются)'
                              }
                              onClick={() => handleDeleteFileConnection(conn)}
                            >
                              Удалить
                            </button>
                          </>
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

      <FileSystemBrowser
        open={browserOpen}
        mode={browserMode}
        title={
          browserMode === 'folders'
            ? 'Выбор папки с файлами .dbf / .mdt на сервере'
            : 'Выбор файла .mdt / .dbf на сервере'
        }
        onCancel={() => setBrowserOpen(false)}
        onSelect={handleBrowserSelect}
      />
    </div>
  );
}
