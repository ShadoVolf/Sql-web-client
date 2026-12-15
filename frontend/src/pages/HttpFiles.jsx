import { useCallback, useEffect, useMemo, useState } from 'react';
import { Link } from 'react-router-dom';

import { fetchConnections, fetchDatabases } from '../api/queries.js';
import {
  checkFileInDb,
  downloadArchiveFile,
  fetchDbFiles,
  fetchHttpDownloadLimits,
  fetchHttpServers,
} from '../api/httpServers.js';

// Страница «Файлы с HTTP-сервера» (задача 17): перенос файлового архива
// НПК-2 (Main/ArchiveFiles.jsp) в веб-клиент.
//
// - список файлов берется из таблицы Files выбранной БД (ID, Название,
//   Дата изменения, Размер, Установка, Path - как ArchiveData.getTable);
// - колонка «Установка» показывает имя установки: machine_name из таблицы
//   machines по числовому Machine (machines.Name, как GetMachineByID в
//   ArchiveFiles.jsp: Machine = 8 -> Saunders2), нечисловое Machine -
//   как есть;
// - колонка «Ссылка» - прямая ссылка на zip-архив файла, как колонка
//   «Ссылка» в ArchiveFiles.jsp: с Path - <base_url>/<Path>/<Name>.zip
//   (Path из БД пишется двойными слэшами «//Archive//<Dir>» в
//   CompressFile.WriteToArchiveTable, ссылка нормализуется -
//   http://mes1:8080/Archive/Saunders1/261225_L.zip); без Path (таблица
//   files Main колонки Path не имеет) - <base_url>/Archive/<Dir>/
//   <имя-до-точки>.zip, где Dir - папка архива машины из machines
//   (updateServerDir -> CompressFile: Dir не Name - Name = «W2200(72739)»
//   это подпись, Dir = «W2200» - папка на сервере: 141226-2ch1.mdb ->
//   http://mes1:8080/Archive/W2200/141226-2ch1.zip); кириллица в имени
//   кодируется байтами UTF-8 (RFC 3986, баг-фикс 3 задачи 22: после ->
//   %D0%BF%D0%BE%D1%81%D0%BB%D0%B5, а не cp1251 %EF%EE%F1%EB%E5 - такие
//   ссылки UTF-8-серверы (Tomcat 8+) отвергают с ошибкой); открывается
//   в новой вкладке браузером, как «Скачать» в Main - авторизация на
//   сайте не нужна: в web.xml Main нет security-constraint, архив
//   /Archive/... отдается как статика (ссылки, открытые прямо в
//   браузере, не проверяются; при отказе сервера или странице ошибки
//   «Скачать и подключить» повторяет запрос с cp1251-кодировкой -
//   запас для старых серверов Main в Windows-1251);
// - выбранный файл скачивается с сервера приложений по той же ссылке,
//   распаковывается (zip) и подключается как источник данных
//   (.db - SQLite, .dbf/.mdt - DBF, .mdb - Access);
// - кнопка «Проверить в БД» ищет файл в выбранной БД (журнал saunders +
//   таблица files) - до скачивания; та же проверка выполняется автоматически
//   при скачивании (итог в поле db_check).

const PAGE_SIZE = 50;

const SORTS = [
  { value: 'id', label: '№' },
  { value: 'name', label: 'Название' },
  { value: 'date', label: 'Дата изменения' },
  { value: 'machine', label: 'Установка' },
  { value: 'size', label: 'Размер' },
];

function errorMessage(err, fallback) {
  return err?.response?.data?.error?.message || err?.message || fallback;
}

function fileSizeText(value) {
  if (value === null || value === undefined || value === '') return '—';
  const size = Number(value);
  if (Number.isNaN(size)) return String(value);
  if (size < 1024) return `${size} Б`;
  if (size < 1024 * 1024) return `${(size / 1024).toFixed(1)} КБ`;
  return `${(size / 1024 / 1024).toFixed(1)} МБ`;
}

function textValue(value) {
  if (value === null || value === undefined || value === '') return '—';
  return String(value);
}

export default function HttpFiles() {
  const [servers, setServers] = useState([]);
  const [serverId, setServerId] = useState('');
  const [connections, setConnections] = useState([]);
  const [connectionId, setConnectionId] = useState('');
  const [databases, setDatabases] = useState([]);
  const [database, setDatabase] = useState('');

  const [search, setSearch] = useState('');
  const [sort, setSort] = useState('id');
  const [sortOrder, setSortOrder] = useState('desc');

  const [files, setFiles] = useState([]);
  const [total, setTotal] = useState(0);
  const [page, setPage] = useState(1);
  const [fileMetaTable, setFileMetaTable] = useState('files');
  const [loading, setLoading] = useState(false);

  // Результаты проверки «есть ли файл в выбранной БД» по строкам
  const [checks, setChecks] = useState({});
  const [checking, setChecking] = useState({});

  // Итог скачивания: архив, распакованные файлы, созданные подключения
  const [downloading, setDownloading] = useState({});
  const [result, setResult] = useState(null);

  const [limits, setLimits] = useState(null);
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

  // Загрузка списков серверов приложений и подключений
  const loadSetup = useCallback(async () => {
    try {
      const [serverItems, connectionItems] = await Promise.all([
        fetchHttpServers(),
        fetchConnections(),
      ]);
      setServers(serverItems);
      setConnections(connectionItems);
      setServerId((current) => current || (serverItems[0] ? String(serverItems[0].id) : ''));
      const first = connectionItems.find(
        (item) =>
          (item.kind === 'mysql' || item.kind === 'mssql' || item.kind === 'sqlite') &&
          !item.params?.staging
      );
      if (first) setConnectionId((current) => current || String(first.id));
    } catch (err) {
      setError(errorMessage(err, 'Не удалось загрузить серверы и подключения'));
    }
  }, []);

  useEffect(() => {
    loadSetup();
    fetchHttpDownloadLimits()
      .then(setLimits)
      .catch(() => setLimits(null));
  }, [loadSetup]);

  // Базы выбранного подключения (для MySQL/MSSQL; SQLite - одна база)
  useEffect(() => {
    if (!connectionId) {
      setDatabases([]);
      setDatabase('');
      return;
    }
    let cancelled = false;
    fetchDatabases(connectionId)
      .then((items) => {
        if (cancelled) return;
        const list = Array.isArray(items) ? items : [];
        setDatabases(list);
        setDatabase(list.includes(database) ? database : '');
      })
      .catch(() => {
        if (!cancelled) {
          setDatabases([]);
          setDatabase('');
        }
      });
    return () => {
      cancelled = true;
    };
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [connectionId]);

  const loadFiles = useCallback(
    async (opts = {}) => {
      if (!connectionId) {
        setError('Выберите подключение к базе данных с таблицей Files');
        return;
      }
      setLoading(true);
      setError('');
      setNotice('');
      try {
        const data = await fetchDbFiles({
          connectionId,
          serverId: serverId || undefined,
          database: database || undefined,
          search: opts.search ?? search,
          page: opts.page ?? 1,
          pageSize: PAGE_SIZE,
          sort: opts.sort ?? sort,
          sortOrder: opts.sortOrder ?? sortOrder,
        });
        setFiles(data.items || []);
        setTotal(data.total || 0);
        setPage(opts.page ?? 1);
        setFileMetaTable(data.file_meta_table || 'files');
        setChecks({});
      } catch (err) {
        setFiles([]);
        setTotal(0);
        setError(errorMessage(err, 'Не удалось загрузить список файлов'));
      } finally {
        setLoading(false);
      }
    },
    [connectionId, serverId, database, search, sort, sortOrder]
  );

  // Проверка «есть ли этот файл в выбранной БД» (saunders + files)
  async function handleCheck(file) {
    setChecking((prev) => ({ ...prev, [file.name]: true }));
    setError('');
    try {
      const check = await checkFileInDb({
        connectionId,
        database,
        name: file.name,
        fileId: file.file_id,
      });
      setChecks((prev) => ({ ...prev, [file.name]: check }));
    } catch (err) {
      setError(errorMessage(err, 'Не удалось проверить файл в БД'));
    } finally {
      setChecking((prev) => ({ ...prev, [file.name]: false }));
    }
  }

  // Скачивание с сервера приложений + распаковка + подключение источников
  async function handleDownload(file) {
    setDownloading((prev) => ({ ...prev, [file.name]: true }));
    setError('');
    setNotice('');
    setResult(null);
    try {
      const data = await downloadArchiveFile({
        serverId,
        name: file.name,
        path: file.path,
        fileId: file.file_id,
        machine: file.machine,
        connectionId,
        database,
        connect: true,
      });
      setResult(data);
      if (data.db_check) {
        setChecks((prev) => ({ ...prev, [file.name]: data.db_check }));
      }
      const created = data.connections_created || 0;
      setNotice(
        `Архив "${data.filename}" скачан (${fileSizeText(data.size_bytes)}, ` +
          `${data.duration_ms} мс)` +
          (created
            ? `; подключено источников: ${created} - доступны на странице «Таблицы»`
            : '; файлы архива не подключены (нет поддерживаемых типов)')
      );
    } catch (err) {
      setError(errorMessage(err, 'Не удалось скачать и подключить файл'));
    } finally {
      setDownloading((prev) => ({ ...prev, [file.name]: false }));
    }
  }

  const totalPages = Math.max(1, Math.ceil(total / PAGE_SIZE));
  const selectedServer = servers.find((item) => String(item.id) === String(serverId));

  return (
    <div className="d-flex flex-column gap-3">
      <h1 className="h4 mb-0">Файлы с HTTP-сервера</h1>

      {error && <div className="alert alert-danger py-2 mb-0">{error}</div>}
      {notice && <div className="alert alert-success py-2 mb-0">{notice}</div>}

      <div className="card">
        <div className="card-header fw-semibold">Выбор файла из таблицы Files</div>
        <div className="card-body">
          <div className="row g-3">
            <div className="col-md-3">
              <label className="form-label form-label-sm">Сервер приложений (HTTP)</label>
              <select
                className="form-select form-select-sm"
                value={serverId}
                onChange={(e) => setServerId(e.target.value)}
              >
                <option value="">— не выбран —</option>
                {servers.map((item) => (
                  <option key={item.id} value={item.id}>
                    {item.name}
                  </option>
                ))}
              </select>
              {selectedServer && (
                <div className="small text-muted text-truncate" title={selectedServer.base_url}>
                  {selectedServer.base_url}
                </div>
              )}
              {servers.length === 0 && (
                <div className="small text-muted">
                  Серверы настраиваются на странице <Link to="/settings">«Настройки»</Link>
                </div>
              )}
            </div>
            <div className="col-md-3">
              <label className="form-label form-label-sm">База данных (таблица Files)</label>
              <select
                className="form-select form-select-sm"
                value={connectionId}
                onChange={(e) => setConnectionId(e.target.value)}
              >
                <option value="">— не выбрано —</option>
                {serverConnections.map((item) => (
                  <option key={item.id} value={item.id}>
                    {item.name}
                  </option>
                ))}
              </select>
            </div>
            <div className="col-md-2">
              <label className="form-label form-label-sm">Схема / БД</label>
              <select
                className="form-select form-select-sm"
                value={database}
                onChange={(e) => setDatabase(e.target.value)}
                disabled={databases.length === 0}
              >
                <option value="">{databases.length ? '— по умолчанию —' : '—'}</option>
                {databases.map((item) => (
                  <option key={item} value={item}>
                    {item}
                  </option>
                ))}
              </select>
            </div>
            <div className="col-md-2">
              <label className="form-label form-label-sm">Поиск по названию</label>
              <input
                className="form-control form-control-sm"
                value={search}
                onChange={(e) => setSearch(e.target.value)}
                onKeyDown={(e) => {
                  if (e.key === 'Enter') loadFiles({ search });
                }}
                placeholder="часть имени файла"
              />
            </div>
            <div className="col-md-2">
              <label className="form-label form-label-sm">Сортировка</label>
              <div className="d-flex gap-1">
                <select
                  className="form-select form-select-sm"
                  value={sort}
                  onChange={(e) => setSort(e.target.value)}
                >
                  {SORTS.map((item) => (
                    <option key={item.value} value={item.value}>
                      {item.label}
                    </option>
                  ))}
                </select>
                <select
                  className="form-select form-select-sm"
                  value={sortOrder}
                  onChange={(e) => setSortOrder(e.target.value)}
                >
                  <option value="desc">↓</option>
                  <option value="asc">↑</option>
                </select>
              </div>
            </div>
          </div>
          <div className="d-flex flex-wrap align-items-center gap-2 mt-3">
            <button
              type="button"
              className="btn btn-sm btn-primary"
              onClick={() => loadFiles()}
              disabled={loading || !connectionId}
            >
              {loading ? 'Загрузка...' : 'Загрузить список файлов'}
            </button>
            {files.length > 0 && (
              <span className="small text-muted">
                всего: {total} · таблица «{fileMetaTable}» · страница {page} из {totalPages}
              </span>
            )}
            {limits && (
              <span className="small text-muted ms-auto" title="Лимиты задаются в config.ini [files]">
                лимит архива: {limits.max_download_mb} МБ · распаковка: до {limits.max_extract_mb} МБ
                · свободно: {limits.free_space_mb} МБ
              </span>
            )}
          </div>
          {page > 1 || page < totalPages ? (
            <div className="btn-group btn-group-sm mt-2" role="group">
              <button
                type="button"
                className="btn btn-outline-secondary"
                disabled={page <= 1 || loading}
                onClick={() => loadFiles({ page: page - 1 })}
              >
                ← Назад
              </button>
              <button
                type="button"
                className="btn btn-outline-secondary"
                disabled={page >= totalPages || loading}
                onClick={() => loadFiles({ page: page + 1 })}
              >
                Вперёд →
              </button>
            </div>
          ) : null}
        </div>
      </div>

      {files.length > 0 && (
        <div className="card">
          <div className="card-header fw-semibold">
            Файлы архива ({total}) - как таблица «Файловый архив» НПК-2
          </div>
          <div className="card-body p-0">
            <div className="table-responsive">
              <table className="table table-sm table-hover mb-0 align-middle">
                <thead>
                  <tr>
                    <th>№</th>
                    <th>Название</th>
                    <th>Дата изменения</th>
                    <th>Размер</th>
                    <th>Установка</th>
                    <th>Ссылка</th>
                    <th>Архив</th>
                    <th>В БД</th>
                    <th className="text-end">Действия</th>
                  </tr>
                </thead>
                <tbody>
                  {files.map((file) => {
                    const check = checks[file.name];
                    return (
                      <tr key={`${file.file_id}-${file.name}`}>
                        <td>{textValue(file.file_id)}</td>
                        <td className="fw-semibold">
                          {file.name}
                          {file.path && (
                            <div className="small text-muted">{file.path}</div>
                          )}
                        </td>
                        <td className="small">{textValue(file.date)}</td>
                        <td className="small">{fileSizeText(file.size)}</td>
                        <td className="small">{textValue(file.machine_name || file.machine)}</td>
                        <td className="small">
                          {file.download_url ? (
                            <>
                              <a
                                href={file.download_url}
                                target="_blank"
                                rel="noreferrer"
                                title={`Открыть ${file.download_url} в новой вкладке, как «Скачать» в ArchiveFiles.jsp`}
                              >
                                Скачать
                              </a>
                              <div
                                className="small text-muted text-break"
                                title={file.download_url}
                              >
                                {file.download_url}
                              </div>
                            </>
                          ) : (
                            <span className="small text-muted" title="Выберите сервер приложений">
                              —
                            </span>
                          )}
                        </td>
                        <td>
                          {Number(file.archive) ? (
                            <span className="badge text-bg-secondary">в архиве</span>
                          ) : (
                            <span className="badge text-bg-light text-dark">активен</span>
                          )}
                        </td>
                        <td>
                          {checking[file.name] ? (
                            <span className="small text-muted">проверка...</span>
                          ) : check ? (
                            <span
                              className={
                                'badge ' + (check.exists ? 'text-bg-success' : 'text-bg-warning')
                              }
                              title={check.detail}
                            >
                              {check.exists ? 'найден' : 'нет'}
                            </span>
                          ) : (
                            <span className="small text-muted">—</span>
                          )}
                        </td>
                        <td className="text-end">
                          <div className="d-inline-flex gap-1">
                            <button
                              type="button"
                              className="btn btn-sm btn-outline-secondary py-0"
                              disabled={Boolean(checking[file.name])}
                              onClick={() => handleCheck(file)}
                              title="Проверить, есть ли этот файл в выбранной БД (журнал saunders и таблица files)"
                            >
                              Проверить в БД
                            </button>
                            <button
                              type="button"
                              className="btn btn-sm btn-primary py-0"
                              disabled={
                                Boolean(downloading[file.name]) || !serverId
                              }
                              onClick={() => handleDownload(file)}
                              title={
                                serverId
                                  ? `Скачать ${file.download_url || file.name}, распаковать zip и подключить как источник данных`
                                  : 'Сначала выберите сервер приложений'
                              }
                            >
                              {downloading[file.name] ? 'Скачивание...' : 'Скачать и подключить'}
                            </button>
                          </div>
                        </td>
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
          <div className="card-header fw-semibold">Итог скачивания: {result.filename}</div>
          <div className="card-body">
            <div className="small text-muted mb-2">
              Ссылка: <code>{result.url}</code> · размер: {fileSizeText(result.size_bytes)} · время:{' '}
              {result.duration_ms} мс
            </div>
            {result.db_check && (
              <div className={'alert py-2 mb-2 ' + (result.db_check.exists ? 'alert-success' : 'alert-warning')}>
                {result.db_check.exists ? 'Файл есть в выбранной БД' : 'Файла нет в выбранной БД'}
                {' — '}
                {result.db_check.detail}
                {result.db_check.file_meta_row && (
                  <div className="small">
                    files: ID {textValue(result.db_check.file_meta_row.id)}
                    {result.db_check.file_meta_row.machine
                      ? ` · установка ${result.db_check.file_meta_row.machine}`
                      : ''}
                    {result.db_check.file_meta_row.archive !== null &&
                    result.db_check.file_meta_row.archive !== undefined
                      ? ` · Archive=${String(result.db_check.file_meta_row.archive)}`
                      : ''}
                  </div>
                )}
                {result.db_check.file_log_rows?.map((row, index) => (
                  <div key={index} className="small">
                    saunders: File_ID {textValue(row.file_id)} · {textValue(row.date)}
                    {row.machine ? ` · ${row.machine}` : ''}
                  </div>
                ))}
              </div>
            )}
            {result.extracted?.length > 0 ? (
              <>
                <div className="small mb-1">
                  Распаковано файлов: {result.extracted.length} · подключено источников:{' '}
                  <strong>{result.connections_created}</strong> (удаляются вместе с подключением
                  на странице <Link to="/settings">«Настройки»</Link>)
                </div>
                <table className="table table-sm table-hover mb-0 align-middle">
                  <thead>
                    <tr>
                      <th>Файл</th>
                      <th>Тип</th>
                      <th>Размер</th>
                      <th>Подключение</th>
                      <th>Примечание</th>
                    </tr>
                  </thead>
                  <tbody>
                    {result.extracted.map((entry) => (
                      <tr key={entry.filename}>
                        <td>{entry.filename}</td>
                        <td>
                          <span className="badge bg-secondary">
                            {(entry.kind || '?').toUpperCase()}
                          </span>
                        </td>
                        <td className="small">{fileSizeText(entry.size_bytes)}</td>
                        <td className="small">
                          {entry.connection_id ? (
                            <Link to="/tables">{entry.connection_name}</Link>
                          ) : (
                            '—'
                          )}
                        </td>
                        <td className="small text-muted">{entry.error || 'подключено'}</td>
                      </tr>
                    ))}
                  </tbody>
                </table>
              </>
            ) : (
              <div className="small text-muted">
                Архив сохранен на сервере ({result.file_path}); подключение источников не
                выполнялось.
              </div>
            )}
          </div>
        </div>
      )}

      <div className="card">
        <div className="card-header fw-semibold">Подсказки</div>
        <div className="card-body small">
          <ul className="mb-0">
            <li>
              Список файлов читается из таблицы <code>Files</code> выбранной БД (колонки ID, Name,
              dater, Size, Machine, Path) - как «Файловый архив» НПК-2 в проекте Main.
            </li>
            <li>
              Ссылка на файл: <code>base_url/Path/ИмяФайла</code>; архив zip распаковывается на
              сервере, поддерживаемые файлы (.db, .sqlite, .dbf, .mdt, .mdb, .accdb, .qcc, .run)
              подключаются как источники данных.
            </li>
            <li>
              «Проверить в БД» ищет файл по имени и номеру в журнале <code>saunders</code> и
              таблице <code>files</code> выбранной БД - видно, загружен ли файл уже в базу.
            </li>
          </ul>
        </div>
      </div>
    </div>
  );
}
