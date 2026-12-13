import { useCallback, useEffect, useMemo, useState } from 'react';
import DataGrid from '../components/DataGrid.jsx';
import { fetchConnections } from '../api/connections.js';
import {
  deleteFileData,
  exportFileNative,
  exportMeasureData,
  fetchFileDetail,
  fetchFileRows,
  fetchMachines,
  fetchMeasureFiles,
} from '../api/measureFiles.js';

// Страница «Файлы измерений» (этап 20): просмотр файлов с установок по
// паттерну Temperature_Measure (DashBoard_New) - выбор файла, карточка
// установки, строки данных файла и формирование файла по данным БД с
// выборкой по filename / file_id / machine_name / machine_type.
// Этап 25: экспорт выбранного файла в формат его установки (.dbf/.mdt/.mdb,
// ТЧХ2200 - единый .db SQLite, задача 6.4) и удаление всех данных файла
// из БД строго по File_ID.
// Задача 6.5: при выбранном файле «Сформировать файл» выгружает данные
// этого файла (как нативный экспорт, без служебных полей) в CSV/XLSX.
// Задача 7: журнал файлов сортируется по File_ID в прямом (asc) и
// обратном (desc) порядке - клик по заголовку «File_ID».
// Этап 28: «Сформировать файл» при выбранном файле сохраняет его в
// ЛЮБОМ желаемом формате (csv/xlsx/dbf/mdt/mdb/sqlite/json) - файл
// любой установки, включая ТЧХ2200; конвертер отдельных файлов -
// страница «Конвертер файлов» (/file-convert).

const PAGE_SIZE = 50;
const ROWS_PAGE_SIZE = 200;

// Расширение файла результата по формату выгрузки (Этап 28):
// sqlite - файл .db (остальные - одноименные)
const FORMAT_EXTENSIONS = {
  csv: 'csv',
  xlsx: 'xlsx',
  dbf: 'dbf',
  mdt: 'mdt',
  mdb: 'mdb',
  sqlite: 'db',
  json: 'json',
};

// Канонический ключ типа установки - как _fold_type бэкенда: без
// регистра, пробелов, дефисов и подчеркиваний + псевдонимы
// (W2200 -> Saunders, CNA-300/TTS-100 -> Transat, TCH2200 -> ТЧХ2200).
const TYPE_ALIASES = {
  w2200: 'saunders',
  saunders: 'saunders',
  cna300: 'transat',
  tts100: 'transat',
  transat: 'transat',
  tchx2200: 'тчх2200',
  tch2200: 'тчх2200',
};

// Нативные форматы файлов установок (как в native_export.py бэкенда,
// задача 6.4: ТЧХ2200 -> единый файл SQLite .db)
const NATIVE_FORMATS = {
  kh7700: { ext: '.dbf', label: 'KH7700 (.dbf)' },
  transat: { ext: '.mdt', label: 'TTS-100 / CNA-300 (.mdt)' },
  saunders: { ext: '.mdb', label: 'W2200 / Saunders (.mdb)' },
  'тчх2200': { ext: '.db', label: 'ТЧХ2200 (.db, SQLite)' },
};

function foldMachineType(machineType) {
  const folded = String(machineType || '').trim().toLowerCase().replace(/[\s\-_]+/g, '');
  return TYPE_ALIASES[folded] || folded;
}

// Нативный формат по типу установки в любом написании (TTS-100, TTS 100,
// Transat, CNA-300... - задача 6.3)
function nativeFormat(machineType) {
  return NATIVE_FORMATS[foldMachineType(machineType)] || null;
}

function errorMessage(err, fallback) {
  return (
    err?.response?.data?.error?.message ||
    (err?.response?.data instanceof Blob ? null : err?.message) ||
    fallback
  );
}

function fileSizeText(value) {
  if (value === null || value === undefined || value === '') return '—';
  const size = Number(value);
  if (Number.isNaN(size)) return String(value);
  if (size < 1024) return `${size} Б`;
  if (size < 1024 * 1024) return `${(size / 1024).toFixed(1)} КБ`;
  return `${(size / 1024 / 1024).toFixed(1)} МБ`;
}

function downloadBlob(response, fallbackName) {
  const type = response.headers?.['content-type'] || 'application/octet-stream';
  const disposition = response.headers?.['content-disposition'] || '';
  // имя из Content-Disposition: сначала RFC 5987 (filename*=UTF-8''), затем filename="..."
  const star = /filename\*=UTF-8''([^;]+)/i.exec(disposition);
  let name = null;
  if (star) {
    try {
      name = decodeURIComponent(star[1]);
    } catch {
      name = null;
    }
  }
  if (!name) {
    const match = /filename="?([^";]+)"?/.exec(disposition);
    name = match ? match[1] : null;
  }
  const blob = new Blob([response.data], { type });
  const url = window.URL.createObjectURL(blob);
  const link = document.createElement('a');
  link.href = url;
  link.download = name || fallbackName;
  document.body.appendChild(link);
  link.click();
  document.body.removeChild(link);
  window.URL.revokeObjectURL(url);
}

// Ошибка из blob-ответа: сервер при ошибке отвечает JSON, axios вернет Blob
async function blobErrorMessage(err, fallback) {
  if (err?.response?.data instanceof Blob) {
    try {
      const parsed = JSON.parse(await err.response.data.text());
      return parsed?.error?.message || fallback;
    } catch {
      return fallback;
    }
  }
  return errorMessage(err, fallback);
}

export default function MeasurementFiles() {
  // Подключения с табличными данными: MySQL / MSSQL / пользовательский SQLite
  const [connections, setConnections] = useState([]);
  const [connectionId, setConnectionId] = useState('');
  const [database, setDatabase] = useState('');

  const [machines, setMachines] = useState([]);
  const [machineTypes, setMachineTypes] = useState([]);

  // Фильтры журнала файлов: как выбор файла в Temperature_Measure
  const [machineName, setMachineName] = useState('');
  const [machineType, setMachineType] = useState('');
  const [filenameFilter, setFilenameFilter] = useState('');
  const [fileIdFilter, setFileIdFilter] = useState('');

  // Задача 7: сортировка журнала по File_ID - 'desc' (обратная, по
  // умолчанию - новые файлы первыми, как в Temperature_Measure) или 'asc'
  // (прямая, по возрастанию)
  const [fileSort, setFileSort] = useState('desc');

  const [files, setFiles] = useState([]);
  const [total, setTotal] = useState(0);
  const [page, setPage] = useState(1);

  // Выбранный файл: карточка + строки данных
  const [detail, setDetail] = useState(null);
  const [rows, setRows] = useState([]);
  const [rowsColumns, setRowsColumns] = useState([]);
  const [rowsTotal, setRowsTotal] = useState(0);
  const [rowsPage, setRowsPage] = useState(1);

  // Формирование файла
  const [exportFormat, setExportFormat] = useState('csv');
  const [includeRows, setIncludeRows] = useState(true);

  const [loading, setLoading] = useState(false);
  const [rowsLoading, setRowsLoading] = useState(false);
  const [exporting, setExporting] = useState(false);
  const [nativeExporting, setNativeExporting] = useState(false);
  const [deleting, setDeleting] = useState(false);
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

  const loadMachines = useCallback(async (connId, db) => {
    if (!connId) return;
    try {
      const data = await fetchMachines(connId, { database: db || undefined });
      setMachines(data.items || []);
    } catch (err) {
      setMachines([]);
      setError(errorMessage(err, 'Не удалось загрузить список установок'));
    }
  }, []);

  const loadFiles = useCallback(
    async (connId, db, opts = {}) => {
      if (!connId) return;
      setLoading(true);
      setError('');
      try {
        const data = await fetchMeasureFiles(connId, {
          database: db || undefined,
          machineName: opts.machineName ?? machineName,
          machineType: opts.machineType ?? machineType,
          filename: opts.filename ?? filenameFilter,
          fileId: opts.fileId ?? fileIdFilter,
          page: opts.page ?? 1,
          pageSize: PAGE_SIZE,
          sortOrder: opts.sortOrder ?? fileSort,
        });
        setFiles(data.items || []);
        setTotal(data.total || 0);
        setPage(opts.page ?? 1);
        setMachineTypes(data.machine_types || []);
      } catch (err) {
        setFiles([]);
        setTotal(0);
        setError(errorMessage(err, 'Не удалось загрузить журнал файлов'));
      } finally {
        setLoading(false);
      }
    },
    [machineName, machineType, filenameFilter, fileIdFilter, fileSort]
  );

  // При смене подключения: сброс выбора и загрузка справочников
  useEffect(() => {
    if (!connectionId) return;
    setDetail(null);
    setRows([]);
    setRowsColumns([]);
    setRowsTotal(0);
    setMachineName('');
    setMachineType('');
    setFilenameFilter('');
    setFileIdFilter('');
    setError('');
    loadMachines(connectionId, database);
    loadFiles(connectionId, database);
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [connectionId]);

  function applyFilters() {
    setDetail(null);
    setRows([]);
    loadFiles(connectionId, database, { page: 1 });
  }

  function resetFilters() {
    setMachineName('');
    setMachineType('');
    setFilenameFilter('');
    setFileIdFilter('');
    setDetail(null);
    setRows([]);
    loadFiles(connectionId, database, {
      page: 1,
      machineName: '',
      machineType: '',
      filename: '',
      fileId: '',
    });
  }

  // Задача 7: переключение сортировки журнала по File_ID (прямая /
  // обратная) - с первой страницы, карточка выбранного файла остается
  function toggleFileSort() {
    const next = fileSort === 'desc' ? 'asc' : 'desc';
    setFileSort(next);
    loadFiles(connectionId, database, { page: 1, sortOrder: next });
  }

  async function selectFile(item) {
    setRowsLoading(true);
    setError('');
    setNotice('');
    try {
      const [fileDetail, fileRows] = await Promise.all([
        fetchFileDetail(connectionId, item.file_id, { database: database || undefined }),
        fetchFileRows(connectionId, item.file_id, {
          database: database || undefined,
          page: 1,
          pageSize: ROWS_PAGE_SIZE,
        }),
      ]);
      setDetail(fileDetail);
      setRowsColumns(fileRows.columns || []);
      setRows(fileRows.rows || []);
      setRowsTotal(fileRows.total || 0);
      setRowsPage(1);
      setNotice(
        `Файл ${fileDetail.filename}: ${fileRows.total} строк данных из таблицы «${fileRows.table}»`
      );
    } catch (err) {
      setDetail(null);
      setRows([]);
      setError(errorMessage(err, 'Не удалось открыть файл'));
    } finally {
      setRowsLoading(false);
    }
  }

  async function loadMoreRows() {
    if (!detail) return;
    setRowsLoading(true);
    try {
      const next = rowsPage + 1;
      const data = await fetchFileRows(connectionId, detail.file_id, {
        database: database || undefined,
        page: next,
        pageSize: ROWS_PAGE_SIZE,
      });
      setRows((current) => [...current, ...(data.rows || [])]);
      setRowsPage(next);
    } catch (err) {
      setError(errorMessage(err, 'Не удалось дозагрузить строки'));
    } finally {
      setRowsLoading(false);
    }
  }

  async function handleExport() {
    setExporting(true);
    setError('');
    setNotice('');
    try {
      if (detail) {
        // Задача 6.5 + Этап 28: при выбранном файле кнопка выгружает
        // данные именно этого файла (только его строки, без служебных
        // полей БД) в любом желаемом формате - csv/xlsx/dbf/mdt/mdb/
        // sqlite/json; файл любой установки, включая ТЧХ2200.
        const response = await exportFileNative(connectionId, detail.file_id, {
          database: database || undefined,
          format: exportFormat,
        });
        downloadBlob(
          response,
          `file_${detail.file_id}.${FORMAT_EXTENSIONS[exportFormat] || exportFormat}`
        );
        setNotice(
          `Файл ${detail.filename}: данные файла выгружены в ${exportFormat.toUpperCase()}` +
            ' (только строки этого файла, без служебных полей БД)'
        );
      } else {
        const response = await exportMeasureData(connectionId, {
          database: database || undefined,
          machineName,
          machineType,
          filename: filenameFilter,
          fileId: fileIdFilter,
          includeRows,
          format: exportFormat,
        });
        downloadBlob(response, `measure_data.${exportFormat}`);
        setNotice(
          `Файл сформирован (${exportFormat.toUpperCase()}, текущая выборка: ${total} файлов)`
        );
      }
    } catch (err) {
      // Ошибка приходит как blob - читаем текст
      setError(await blobErrorMessage(err, 'Не удалось сформировать файл'));
    } finally {
      setExporting(false);
    }
  }

  // Экспорт одного выбранного файла в формат его установки (Этап 25)
  async function handleNativeExport() {
    if (!detail) return;
    const spec = nativeFormat(detail.machine?.type);
    if (!spec) return;
    setNativeExporting(true);
    setError('');
    setNotice('');
    try {
      const response = await exportFileNative(connectionId, detail.file_id, {
        database: database || undefined,
      });
      downloadBlob(response, `file_${detail.file_id}${spec.ext}`);
      setNotice(
        `Файл ${detail.filename} собран в формате установки ${spec.label}: ` +
          'данные только этого файла, без служебных полей БД'
      );
    } catch (err) {
      setError(await blobErrorMessage(err, 'Не удалось собрать файл в формате установки'));
    } finally {
      setNativeExporting(false);
    }
  }

  // Удаление всех данных выбранного файла из БД - строго по File_ID (Этап 25)
  async function handleDeleteFileData() {
    if (!detail) return;
    const confirmed = window.confirm(
      `Удалить все данные файла «${detail.filename}» (File_ID ${detail.file_id}) из БД?\n\n` +
        `Будут удалены: строки таблиц данных типа «${detail.machine?.type || '—'}» ` +
        '(включая архивные и все таблицы Saunders для W2200), копия в MS_Files, ' +
        'строка метаданных files и строка журнала saunders.\n' +
        `Привязка - строго по File_ID ${detail.file_id}: другие файлы, ` +
        'даже с совпадающими именами, не затрагиваются.\n\nДействие необратимо.'
    );
    if (!confirmed) return;
    setDeleting(true);
    setError('');
    setNotice('');
    try {
      const result = await deleteFileData(connectionId, detail.file_id, {
        database: database || undefined,
      });
      setNotice(
        `Файл «${result.filename}» (File_ID ${result.file_id}): удалено строк всего ` +
          `${result.total_deleted} (таблицы данных: ` +
          `${result.data_tables.map((t) => `${t.table}: ${t.deleted}`).join(', ') || '—'}; ` +
          `MS_Files: ${result.ms_files_deleted}; files: ${result.files_deleted}; ` +
          `saunders: ${result.saunders_deleted})`
      );
      setDetail(null);
      setRows([]);
      setRowsColumns([]);
      setRowsTotal(0);
      await loadFiles(connectionId, database, { page: Math.max(1, page - 1) || 1 });
    } catch (err) {
      setError(errorMessage(err, 'Не удалось удалить данные файла'));
    } finally {
      setDeleting(false);
    }
  }

  const columnDefs = useMemo(
    () =>
      rowsColumns.map((name) => ({
        field: name,
        headerName: name,
        minWidth: 110,
      })),
    [rowsColumns]
  );

  const pagesTotal = Math.max(1, Math.ceil(total / PAGE_SIZE));
  const selectedConnection = serverConnections.find((item) => String(item.id) === connectionId);
  const needsDatabase = selectedConnection && selectedConnection.kind !== 'sqlite';

  return (
    <div className="d-flex flex-column gap-3">
      <div className="card">
        <div className="card-header fw-semibold">Файлы измерений с установок</div>
        <div className="card-body">
          <p className="text-muted small mb-3">
            Выборка повторяет рабочий проект измерений: журнал файлов установок, справочник
            установок и строки данных файла из таблицы его типа (KH7700 / Transat / Saunders /
            ТЧХ2200). Формирование файла по данным БД выполняется с выборкой по filename /
            file_id / machine_name / machine_type.
          </p>
          <div className="row g-2 align-items-end">
            <div className="col-md-4">
              <label className="form-label form-label-sm mb-1">Подключение к базе данных</label>
              <select
                className="form-select form-select-sm"
                value={connectionId}
                onChange={(event) => setConnectionId(event.target.value)}
              >
                {serverConnections.length === 0 && <option value="">Нет доступных подключений</option>}
                {serverConnections.map((item) => (
                  <option key={item.id} value={item.id}>
                    {item.name} ({item.kind})
                  </option>
                ))}
              </select>
            </div>
            {needsDatabase && (
              <div className="col-md-3">
                <label className="form-label form-label-sm mb-1">База данных</label>
                <input
                  type="text"
                  className="form-control form-control-sm"
                  value={database}
                  placeholder="например, coordinator"
                  onChange={(event) => setDatabase(event.target.value)}
                  onKeyDown={(event) => {
                    if (event.key === 'Enter') {
                      setDetail(null);
                      loadMachines(connectionId, database);
                      loadFiles(connectionId, database, { page: 1 });
                    }
                  }}
                />
              </div>
            )}
            <div className="col-md-2">
              <button
                type="button"
                className="btn btn-sm btn-primary"
                disabled={!connectionId || loading}
                onClick={() => {
                  setDetail(null);
                  loadMachines(connectionId, database);
                  loadFiles(connectionId, database, { page: 1 });
                }}
              >
                Обновить
              </button>
            </div>
          </div>
        </div>
      </div>

      <div className="card">
        <div className="card-header d-flex justify-content-between align-items-center">
          <span className="fw-semibold">Установки (Function = Measure)</span>
          <span className="badge text-bg-secondary">{machines.length}</span>
        </div>
        <div className="card-body p-0">
          <div className="table-responsive">
            <table className="table table-sm table-hover align-middle mb-0">
              <thead>
                <tr>
                  <th>Установка</th>
                  <th>Тип</th>
                  <th>IP</th>
                  <th>Серийный №</th>
                  <th>M_Type</th>
                  <th>Поверка, дн.</th>
                </tr>
              </thead>
              <tbody>
                {machines.map((machine) => (
                  <tr key={`${machine.id}-${machine.name}`}>
                    <td className="fw-semibold">{machine.name}</td>
                    <td>{machine.type || '—'}</td>
                    <td className="font-monospace">{machine.ip || '—'}</td>
                    <td>{machine.serial_n || '—'}</td>
                    <td>{machine.m_type || '—'}</td>
                    <td>
                      {machine.poverka === null || machine.poverka === undefined
                        ? 'Не поверяется'
                        : machine.poverka}
                    </td>
                  </tr>
                ))}
                {machines.length === 0 && (
                  <tr>
                    <td colSpan={6} className="text-muted text-center py-3">
                      Установки не найдены (нужны таблицы machines / saunders как в базе
                      измерений)
                    </td>
                  </tr>
                )}
              </tbody>
            </table>
          </div>
        </div>
      </div>

      <div className="card">
        <div className="card-header d-flex justify-content-between align-items-center">
          <span className="fw-semibold">Журнал файлов установок</span>
          {total > 0 && (
            <span className="badge text-bg-secondary">
              Показано {files.length} из {total}
            </span>
          )}
        </div>
        <div className="card-body">
          <div className="row g-2 align-items-end mb-3">
            <div className="col-md-3">
              <label className="form-label form-label-sm mb-1">Установка</label>
              <select
                className="form-select form-select-sm"
                value={machineName}
                onChange={(event) => setMachineName(event.target.value)}
              >
                <option value="">Все установки</option>
                {machines.map((machine) => (
                  <option key={machine.name} value={machine.name}>
                    {machine.name}
                  </option>
                ))}
              </select>
            </div>
            <div className="col-md-2">
              <label className="form-label form-label-sm mb-1">Тип установки</label>
              <select
                className="form-select form-select-sm"
                value={machineType}
                onChange={(event) => setMachineType(event.target.value)}
              >
                <option value="">Все типы</option>
                {machineTypes.map((type) => (
                  <option key={type} value={type}>
                    {type}
                  </option>
                ))}
              </select>
            </div>
            <div className="col-md-3">
              <label className="form-label form-label-sm mb-1">Имя файла (часть)</label>
              <input
                type="text"
                className="form-control form-control-sm"
                value={filenameFilter}
                placeholder="поиск по имени файла"
                onChange={(event) => setFilenameFilter(event.target.value)}
                onKeyDown={(event) => {
                  if (event.key === 'Enter') applyFilters();
                }}
              />
            </div>
            <div className="col-md-2">
              <label className="form-label form-label-sm mb-1">File ID</label>
              <input
                type="text"
                className="form-control form-control-sm"
                value={fileIdFilter}
                placeholder="123"
                onChange={(event) => setFileIdFilter(event.target.value)}
                onKeyDown={(event) => {
                  if (event.key === 'Enter') applyFilters();
                }}
              />
            </div>
            <div className="col-md-2 d-flex gap-2">
              <button
                type="button"
                className="btn btn-sm btn-primary flex-grow-1"
                onClick={applyFilters}
                disabled={!connectionId || loading}
              >
                Найти
              </button>
              <button
                type="button"
                className="btn btn-sm btn-outline-secondary"
                onClick={resetFilters}
                disabled={!connectionId || loading}
              >
                Сброс
              </button>
            </div>
          </div>

          {error && <div className="alert alert-danger py-2 mb-0">{error}</div>}
          {notice && !error && <div className="alert alert-success py-2 mb-0">{notice}</div>}
          {loading && <div className="text-muted small mb-2">Загрузка...</div>}

          <div className="table-responsive">
            <table className="table table-sm table-hover align-middle mb-0">
              <thead>
                <tr>
                  <th>
                    {/* Задача 7: клик по заголовку переключает сортировку */}
                    <button
                      type="button"
                      className="btn btn-link btn-sm p-0 text-decoration-none fw-semibold text-reset"
                      style={{ boxShadow: 'none' }}
                      onClick={toggleFileSort}
                      disabled={!connectionId || loading}
                      title={
                        fileSort === 'desc'
                          ? 'Сейчас: по убыванию (новые файлы первыми). Нажмите для сортировки по возрастанию'
                          : 'Сейчас: по возрастанию. Нажмите для сортировки по убыванию (новые файлы первыми)'
                      }
                    >
                      File_ID {fileSort === 'desc' ? '▼' : '▲'}
                    </button>
                  </th>
                  <th>Имя файла</th>
                  <th>Дата</th>
                  <th>Установка</th>
                  <th>Тип</th>
                  <th>Серийный №</th>
                  <th>Размер</th>
                  <th></th>
                </tr>
              </thead>
              <tbody>
                {files.map((item, index) => (
                  <tr
                    // Задача 7.2: журнал объединяет файлы нескольких
                    // установок, и File_ID повторяется (у каждой свой
                    // счетчик). Ключ только по File_ID давал дубли ключей
                    // React - строки-артефакты при переключении сортировки;
                    // составной ключ делает его уникальным.
                    key={`${String(item.file_id)}-${item.filename}-${index}`}
                    className={detail && detail.file_id === item.file_id ? 'table-active' : ''}
                    style={{ cursor: 'pointer' }}
                    onClick={() => selectFile(item)}
                  >
                    <td className="font-monospace">{item.file_id}</td>
                    <td className="fw-semibold">{item.filename}</td>
                    <td>{item.date || '—'}</td>
                    <td>{item.machine_name || '—'}</td>
                    <td>{item.machine_type || '—'}</td>
                    <td>{item.machine_serial || '—'}</td>
                    <td>{fileSizeText(item.size)}</td>
                    <td className="text-end">
                      {Number(item.archive) !== 0 && (
                        <span className="badge text-bg-danger" title="Файл в архиве">
                          Архив
                        </span>
                      )}
                    </td>
                  </tr>
                ))}
                {files.length === 0 && !loading && (
                  <tr>
                    <td colSpan={8} className="text-muted text-center py-3">
                      Файлы не найдены
                    </td>
                  </tr>
                )}
              </tbody>
            </table>
          </div>

          {pagesTotal > 1 && (
            <div className="d-flex align-items-center gap-2 mt-2">
              <button
                type="button"
                className="btn btn-sm btn-outline-secondary"
                disabled={page <= 1 || loading}
                onClick={() => loadFiles(connectionId, database, { page: page - 1 })}
              >
                Назад
              </button>
              <span className="text-muted small">
                Страница {page} из {pagesTotal}
              </span>
              <button
                type="button"
                className="btn btn-sm btn-outline-secondary"
                disabled={page >= pagesTotal || loading}
                onClick={() => loadFiles(connectionId, database, { page: page + 1 })}
              >
                Вперёд
              </button>
            </div>
          )}
        </div>
      </div>

      {detail && (
        <div className="card">
          <div className="card-header fw-semibold">
            Данные файла {detail.filename}{' '}
            <span className="badge text-bg-secondary">File_ID {detail.file_id}</span>{' '}
            {detail.data_table && (
              <span className="badge text-bg-info">таблица: {detail.data_table}</span>
            )}
          </div>
          <div className="card-body">
            <div className="d-flex flex-wrap gap-2 mb-3">
              <span className="badge text-bg-light border">
                Установка: {detail.machine?.name || '—'}
              </span>
              <span className="badge text-bg-light border">
                Тип: {detail.machine?.type || '—'}
              </span>
              <span className="badge text-bg-light border">
                Серийный №: {detail.machine?.serial_n || '—'}
              </span>
              <span className="badge text-bg-light border">Размер: {fileSizeText(detail.size)}</span>
              <span className="badge text-bg-light border">
                Поверка, дн.: {detail.machine?.poverka ?? 'Не поверяется'}
              </span>
              {Number(detail.archive) !== 0 && (
                <span className="badge text-bg-danger">Архив (Archive ≠ 0)</span>
              )}
              <span className="badge text-bg-light border">Строк данных: {detail.data_rows_total}</span>
            </div>

            <div className="d-flex flex-wrap gap-2 mb-3">
              {nativeFormat(detail.machine?.type) ? (
                <button
                  type="button"
                  className="btn btn-sm btn-outline-success"
                  onClick={handleNativeExport}
                  disabled={nativeExporting || deleting || rowsLoading}
                  title={
                    'Собрать файл в формате его установки: данные только этого файла, ' +
                    'без полей, добавленных при записи в БД'
                  }
                >
                  {nativeExporting
                    ? 'Сборка файла...'
                    : `Экспорт в формат установки (${nativeFormat(detail.machine?.type).ext})`}
                </button>
              ) : (
                <span className="badge text-bg-secondary align-self-center">
                  Для типа «{detail.machine?.type || '—'}» нативный экспорт не поддерживается
                </span>
              )}
              <button
                type="button"
                className="btn btn-sm btn-outline-danger"
                onClick={handleDeleteFileData}
                disabled={deleting || nativeExporting}
                title="Удаляет все данные выбранного файла из БД строго по File_ID"
              >
                {deleting ? 'Удаление...' : 'Удалить данные файла из БД'}
              </button>
            </div>

            {rowsLoading && <div className="text-muted small mb-2">Загрузка строк данных...</div>}
            {rowsColumns.length > 0 && (
              <div style={{ height: 420 }}>
                <DataGrid columnDefs={columnDefs} rowData={rows} readOnly />
              </div>
            )}
            {rowsTotal > rows.length && (
              <div className="mt-2">
                <button
                  type="button"
                  className="btn btn-sm btn-outline-secondary"
                  onClick={loadMoreRows}
                  disabled={rowsLoading}
                >
                  Загрузить ещё (показано {rows.length} из {rowsTotal})
                </button>
              </div>
            )}
          </div>
        </div>
      )}

      <div className="card">
        <div className="card-header fw-semibold">Формирование файла по данным БД</div>
        <div className="card-body">
          <p className="text-muted small">
            {detail
              ? `Выбран файл «${detail.filename}» (File_ID ${detail.file_id}): кнопка выгружает данные этого файла в выбранном формате - файл любой установки (включая ТЧХ2200) сохраняется в желаемом формате (Этап 28). DBF/MDT - основная таблица данных файла, MDB/SQLite - все таблицы, CSV/XLSX/JSON - все таблицы. Только строки этого файла, без служебных полей БД.`
              : 'Файл не выбран: выгружается текущая выборка журнала по фильтрам (имя файла, File ID, установка, тип установки). Со строками данных - строки таблиц данных каждого файла; без строк - только список файлов. Выберите файл в журнале, чтобы выгрузить данные одного файла в желаемом формате.'}
          </p>
          <div className="row g-2 align-items-end">
            <div className="col-md-3">
              <label className="form-label form-label-sm mb-1">Формат</label>
              <select
                className="form-select form-select-sm"
                value={exportFormat}
                onChange={(event) => setExportFormat(event.target.value)}
              >
                <option value="csv">CSV (UTF-8)</option>
                <option value="xlsx">XLSX (Excel)</option>
                <option value="dbf">DBF (dBase III/IV, KH7700)</option>
                <option value="mdt">MDT (аналог dBase IV, TTS-100)</option>
                <option value="mdb">MDB (Access, W2200/Saunders)</option>
                <option value="sqlite">SQLite (.db, ТЧХ2200)</option>
                <option value="json">JSON</option>
              </select>
            </div>
            {!detail && (
              <div className="col-md-3">
                <div className="form-check">
                  <input
                    className="form-check-input"
                    type="checkbox"
                    id="includeRows"
                    checked={includeRows}
                    onChange={(event) => setIncludeRows(event.target.checked)}
                  />
                  <label className="form-check-label" htmlFor="includeRows">
                    Включить строки данных файлов
                  </label>
                </div>
              </div>
            )}
            <div className="col-md-3">
              <button
                type="button"
                className="btn btn-sm btn-success"
                onClick={handleExport}
                disabled={!connectionId || exporting || (!detail && total === 0)}
                title={
                  detail
                    ? 'Выгружает данные выбранного файла без служебных полей БД в выбранном формате'
                    : 'Выгружает текущую выборку журнала файлов (или строки данных файлов)'
                }
              >
                {exporting
                  ? 'Формирование...'
                  : detail
                    ? 'Сформировать файл (данные выбранного файла)'
                    : 'Сформировать файл'}
              </button>
            </div>
          </div>
        </div>
      </div>
    </div>
  );
}
