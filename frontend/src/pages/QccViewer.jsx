import { useCallback, useEffect, useMemo, useRef, useState } from 'react';
import DataGrid from '../components/DataGrid.jsx';
import FileSystemBrowser from '../components/FileSystemBrowser.jsx';
import { fetchConnections } from '../api/connections.js';
import { fetchQccList, uploadQccFile, viewQccConnection, viewQccFile } from '../api/qccViewer.js';

// Страница «QCC — настройки и спецификации»: просмотр файлов контроля
// качества кристаллов (.qcc, базы Access с нестандартным расширением -
// PK408 и совместимые установки Saunders).
//
// Форма просмотра - «в форме таблицы настроек и спецификации»:
// - «Настройки» (таблица Setup): одна строка файла развернута в таблицу
//   «Параметр | Значение» с разделами (Основные, Паразитные резонансы
//   1-4, ДЛД шаги 1-35); числовое «не задано» (>= 1e30) показывается
//   прочерком, как пустое значение Saunders;
// - «Спецификации» (таблица Tests): строка = тип измерения (FR, C1, Q,
//   NSPUR...), русские подписи колонок, расшифровка кодов типов.
//
// Источник файла: путь на сервере (обозреватель/загруженные), загрузка с
// компьютера (data/uploads/qcc) или подключение mdb с file_path на .qcc.

const EMPTY_THRESHOLD = 1e30;

// Форматирование значения для отображения (как format_value бэкенда):
// пустое QCC (None / >=1e30) - прочерк; логические колонки - Да/Нет;
// целые - без «.0»; строки - без рамок.
function displayValue(value, boolean = false) {
  if (value === null || value === undefined) return '—';
  if (typeof value === 'number') {
    if (Math.abs(value) >= EMPTY_THRESHOLD) return '—';
    if (boolean) {
      if (value === -1) return 'Да';
      if (value === 0) return 'Нет';
    }
    if (Number.isInteger(value)) return String(value);
    return String(value);
  }
  if (typeof value === 'string') {
    const trimmed = value.trim();
    return trimmed === '' ? '—' : trimmed;
  }
  return String(value);
}

function fileSizeText(bytes) {
  if (bytes === null || bytes === undefined) return '—';
  if (bytes < 1024) return `${bytes} Б`;
  if (bytes < 1024 * 1024) return `${(bytes / 1024).toFixed(1)} КБ`;
  return `${(bytes / 1024 / 1024).toFixed(2)} МБ`;
}

function errorMessage(err, fallback) {
  return err?.response?.data?.error?.message || err?.message || fallback;
}

// Сортировка колонок спецификаций: главные колонки первыми (№, тип,
// единицы, пределы, опорное значение), затем остальные в порядке файла.
const SPEC_COLUMN_ORDER = [
  'TestsID',
  'MeasurementType',
  'Label',
  'Unit',
  'HighLimit',
  'LowLimit',
  'ReferenceValue',
  'CL1',
  'CL2',
  'Divisor',
  'FieldWidth',
  'DecimalPlaces',
  'ShowOnPrintout',
  'Bin',
  'BinMode',
  'TestTypeID',
  'SpurSweep',
  'nSpurNumber',
];

export default function QccViewer() {
  const [source, setSource] = useState('server'); // server | upload | connection
  const [serverPath, setServerPath] = useState('');
  const [browserOpen, setBrowserOpen] = useState(false);

  const [uploads, setUploads] = useState([]);
  const [limits, setLimits] = useState(null);

  const [connections, setConnections] = useState([]);
  const [connectionId, setConnectionId] = useState('');

  const [view, setView] = useState(null);
  const [loading, setLoading] = useState(false);
  const [error, setError] = useState(null);

  const [settingsSection, setSettingsSection] = useState('all');
  const [settingsSearch, setSettingsSearch] = useState('');

  const fileInputRef = useRef(null);

  const loadList = useCallback(async () => {
    try {
      const data = await fetchQccList();
      setUploads(data.files || []);
      setLimits(data.limits || null);
    } catch {
      // список необязателен для просмотра по пути
    }
  }, []);

  const loadConnections = useCallback(async () => {
    try {
      const items = await fetchConnections();
      // Подключения mdb, чей file_path указывает на .qcc
      setConnections(
        (items || []).filter(
          (item) =>
            item.kind === 'mdb' &&
            String(item.params?.file_path || '').toLowerCase().endsWith('.qcc')
        )
      );
    } catch {
      setConnections([]);
    }
  }, []);

  useEffect(() => {
    loadList();
    loadConnections();
  }, [loadList, loadConnections]);

  async function openPath(path) {
    if (!path) return;
    setLoading(true);
    setError(null);
    try {
      const data = await viewQccFile(path);
      setView(data);
      setSettingsSection('all');
      setSettingsSearch('');
    } catch (err) {
      setView(null);
      setError(errorMessage(err, 'Не удалось открыть файл QCC'));
    } finally {
      setLoading(false);
    }
  }

  async function openConnection(id) {
    if (!id) return;
    setLoading(true);
    setError(null);
    try {
      const data = await viewQccConnection(id);
      setView(data);
      setSettingsSection('all');
      setSettingsSearch('');
    } catch (err) {
      setView(null);
      setError(errorMessage(err, 'Не удалось открыть файл QCC'));
    } finally {
      setLoading(false);
    }
  }

  async function handleUploadFile(event) {
    const file = event.target.files && event.target.files[0];
    if (!file) return;
    setLoading(true);
    setError(null);
    try {
      const data = await uploadQccFile(file);
      setView(data);
      setServerPath(data.file?.path || '');
      setSettingsSection('all');
      setSettingsSearch('');
      loadList();
    } catch (err) {
      setError(errorMessage(err, 'Не удалось загрузить файл QCC'));
    } finally {
      setLoading(false);
      if (fileInputRef.current) fileInputRef.current.value = '';
    }
  }

  // Таблица настроек: строки «Параметр | Значение» с заголовками разделов
  const settingsRows = useMemo(() => {
    if (!view?.settings?.sections) return [];
    const query = settingsSearch.trim().toLowerCase();
    const rows = [];
    for (const section of view.settings.sections) {
      if (settingsSection !== 'all' && section.key !== settingsSection) continue;
      const matched = section.items.filter((item) => {
        if (!query) return true;
        const haystack = `${item.label} ${item.parameter} ${item.display}`.toLowerCase();
        return haystack.includes(query);
      });
      if (matched.length === 0) continue;
      rows.push({
        kind: 'header',
        key: `sec-${section.key}`,
        title: section.title,
        count: matched.length,
      });
      for (const item of matched) {
        rows.push({ kind: 'item', key: `${section.key}-${item.parameter}`, item });
      }
    }
    return rows;
  }, [view, settingsSection, settingsSearch]);

  const sectionOptions = useMemo(() => view?.settings?.sections || [], [view]);

  // Колонки таблицы спецификаций (AG Grid): подписи из ответа, главные
  // колонки первыми; тип измерения - с расшифровкой из measurement_type_labels.
  const specColumnDefs = useMemo(() => {
    if (!view?.specifications?.columns) return [];
    const typeLabels = view.specifications.measurement_type_labels || {};
    const byName = new Map(view.specifications.columns.map((col) => [col.name, col]));
    const main = SPEC_COLUMN_ORDER.filter((name) => byName.has(name));
    const rest = view.specifications.columns
      .map((col) => col.name)
      .filter((name) => !main.includes(name));
    return [...main, ...rest].map((name) => {
      const col = byName.get(name);
      const isType = name === 'MeasurementType';
      return {
        field: name,
        headerName: col.label,
        sortable: true,
        minWidth: name === 'MeasurementType' ? 210 : 130,
        valueFormatter: (params) => {
          if (isType) {
            const code = String(params.value ?? '').trim();
            const label = typeLabels[code];
            return label ? `${code} — ${label}` : code || '—';
          }
          return displayValue(params.value, col.boolean);
        },
      };
    });
  }, [view]);

  const specRows = useMemo(() => view?.specifications?.rows || [], [view]);
  const tablesSummary = view?.tables || [];

  return (
    <div className="d-flex flex-column gap-3">
      <div className="card">
        <div className="card-header fw-semibold">QCC — настройки и спецификации</div>
        <div className="card-body">
          <ul className="nav nav-tabs mb-3">
            <li className="nav-item">
              <button
                type="button"
                className={`nav-link ${source === 'server' ? 'active' : ''}`}
                onClick={() => setSource('server')}
              >
                Файл на сервере
              </button>
            </li>
            <li className="nav-item">
              <button
                type="button"
                className={`nav-link ${source === 'upload' ? 'active' : ''}`}
                onClick={() => setSource('upload')}
              >
                Загрузить с компьютера
              </button>
            </li>
            <li className="nav-item">
              <button
                type="button"
                className={`nav-link ${source === 'connection' ? 'active' : ''}`}
                onClick={() => setSource('connection')}
              >
                Подключение mdb
              </button>
            </li>
          </ul>

          {source === 'server' && (
            <div className="row g-2 align-items-end">
              <div className="col-md-6">
                <label className="form-label form-label-sm mb-1">Путь к файлу .qcc</label>
                <input
                  type="text"
                  className="form-control form-control-sm"
                  placeholder="/путь/к/файлу.qcc"
                  value={serverPath}
                  onChange={(event) => setServerPath(event.target.value)}
                />
              </div>
              <div className="col-md-3">
                <label className="form-label form-label-sm mb-1">Загруженные ранее</label>
                <select
                  className="form-select form-select-sm"
                  value=""
                  onChange={(event) => {
                    if (event.target.value) openPath(event.target.value);
                  }}
                >
                  <option value="">— выбрать загруженный —</option>
                  {uploads.map((item) => (
                    <option key={item.path} value={item.path}>
                      {item.name} ({fileSizeText(item.size_bytes)})
                    </option>
                  ))}
                </select>
              </div>
              <div className="col-md-3 d-flex align-items-end gap-2">
                <button
                  type="button"
                  className="btn btn-sm btn-outline-secondary"
                  onClick={() => setBrowserOpen(true)}
                >
                  Обзор…
                </button>
                <button
                  type="button"
                  className="btn btn-sm btn-primary"
                  disabled={!serverPath.trim() || loading}
                  onClick={() => openPath(serverPath.trim())}
                >
                  {loading ? 'Чтение…' : 'Просмотреть'}
                </button>
              </div>
            </div>
          )}

          {source === 'upload' && (
            <div className="row g-2 align-items-end">
              <div className="col-md-6">
                <label className="form-label form-label-sm mb-1">
                  Файл .qcc с компьютера
                  {limits && (
                    <span className="text-muted">
                      {' '}
                      (до {limits.max_upload_mb} МБ)
                    </span>
                  )}
                </label>
                <input
                  ref={fileInputRef}
                  type="file"
                  accept=".qcc"
                  className="form-control form-control-sm"
                  onChange={handleUploadFile}
                />
              </div>
              <div className="col-md-6 d-flex align-items-end">
                {limits && (
                  <span className="text-muted small">
                    Каталог загрузки: {limits.upload_dir}; свободно {limits.free_space_mb} МБ
                  </span>
                )}
              </div>
            </div>
          )}

          {source === 'connection' && (
            <div className="row g-2 align-items-end">
              <div className="col-md-8">
                <label className="form-label form-label-sm mb-1">
                  Подключение mdb с файлом .qcc
                </label>
                <select
                  className="form-select form-select-sm"
                  value={connectionId}
                  onChange={(event) => setConnectionId(event.target.value)}
                >
                  <option value="">Нет подключений с файлом .qcc</option>
                  {connections.map((item) => (
                    <option key={item.id} value={item.id}>
                      {item.name}
                    </option>
                  ))}
                </select>
              </div>
              <div className="col-md-4 d-flex align-items-end">
                <button
                  type="button"
                  className="btn btn-sm btn-primary"
                  disabled={!connectionId || loading}
                  onClick={() => openConnection(connectionId)}
                >
                  {loading ? 'Чтение…' : 'Просмотреть'}
                </button>
              </div>
            </div>
          )}
        </div>
      </div>

      {error && <div className="alert alert-danger py-2 mb-0">{error}</div>}

      {view && (
        <>
          <div className="card">
            <div className="card-header fw-semibold">Файл: {view.file.name}</div>
            <div className="card-body">
              <div className="row g-3">
                <div className="col-md-6">
                  <dl className="row mb-0">
                    <dt className="col-sm-4">Размер</dt>
                    <dd className="col-sm-8">{fileSizeText(view.file.size_bytes)}</dd>
                    <dt className="col-sm-4">Изменён</dt>
                    <dd className="col-sm-8">{view.file.modified || '—'}</dd>
                    <dt className="col-sm-4">Путь</dt>
                    <dd className="col-sm-8 text-break">{view.file.path}</dd>
                  </dl>
                </div>
                <div className="col-md-6">
                  <dl className="row mb-0">
                    <dt className="col-sm-5">Версия формата</dt>
                    <dd className="col-sm-7">
                      {view.format?.revision || '—'}
                      {view.format?.rev_id !== null && view.format?.rev_id !== undefined && (
                        <span className="text-muted"> (RevID {view.format.rev_id})</span>
                      )}
                    </dd>
                    <dt className="col-sm-5">Чтение файла</dt>
                    <dd className="col-sm-7">
                      {view.format?.backend === 'python' && 'access-parser (чистый Python)'}
                      {view.format?.backend === 'mdbtools' && 'mdbtools'}
                      {view.format?.backend === 'pyodbc' && 'pyodbc (Access, Windows)'}
                      {!view.format?.backend && '—'}
                    </dd>
                    <dt className="col-sm-5">Прочитано за</dt>
                    <dd className="col-sm-7">{view.duration_ms} мс</dd>
                  </dl>
                </div>
              </div>
              {tablesSummary.length > 0 && (
                <div className="d-flex flex-wrap gap-2 mt-3">
                  {tablesSummary.map((table) => (
                    <span key={table.name} className="badge text-bg-secondary">
                      {table.name}: {table.rows} строк × {table.columns} колонок
                    </span>
                  ))}
                </div>
              )}
            </div>
          </div>

          {view.settings?.sections?.length > 0 && (
            <div className="card">
              <div className="card-header d-flex justify-content-between align-items-center flex-wrap gap-2">
                <span className="fw-semibold">
                  Настройки{' '}
                  <span className="text-muted fw-normal">
                    (таблица «{view.settings.table}»: {view.settings.rows_in_file} строка ×{' '}
                    {view.settings.total} колонок — параметры)
                  </span>
                </span>
                <div className="d-flex gap-2">
                  <select
                    className="form-select form-select-sm"
                    style={{ width: 'auto' }}
                    value={settingsSection}
                    onChange={(event) => setSettingsSection(event.target.value)}
                  >
                    <option value="all">Все разделы ({view.settings.total})</option>
                    {sectionOptions.map((section) => (
                      <option key={section.key} value={section.key}>
                        {section.title} ({section.items.length})
                      </option>
                    ))}
                  </select>
                  <input
                    type="search"
                    className="form-control form-control-sm"
                    style={{ width: 220 }}
                    placeholder="Поиск параметра или значения…"
                    value={settingsSearch}
                    onChange={(event) => setSettingsSearch(event.target.value)}
                  />
                </div>
              </div>
              <div className="card-body p-0">
                <div className="table-responsive" style={{ maxHeight: '60vh' }}>
                  <table className="table table-sm table-hover mb-0 align-middle">
                    <thead className="table-light sticky-top">
                      <tr>
                        <th style={{ width: '46%' }}>Параметр</th>
                        <th>Значение</th>
                      </tr>
                    </thead>
                    <tbody>
                      {settingsRows.map((row) =>
                        row.kind === 'header' ? (
                          <tr key={row.key} className="table-secondary">
                            <td colSpan={2} className="fw-semibold">
                              {row.title}
                              <span className="badge text-bg-light ms-2">{row.count}</span>
                            </td>
                          </tr>
                        ) : (
                          <tr key={row.key}>
                            <td>
                              <span className="fw-semibold">{row.item.label}</span>
                              <div className="text-muted small">{row.item.parameter}</div>
                            </td>
                            <td className="text-break">{row.item.display}</td>
                          </tr>
                        )
                      )}
                      {settingsRows.length === 0 && (
                        <tr>
                          <td colSpan={2} className="text-center text-muted">
                            Ничего не найдено
                          </td>
                        </tr>
                      )}
                    </tbody>
                  </table>
                </div>
              </div>
            </div>
          )}

          {view.settings?.note && (
            <div className="alert alert-warning py-2 mb-0">{view.settings.note}</div>
          )}

          {specRows.length > 0 && (
            <div className="card">
              <div className="card-header d-flex justify-content-between align-items-center">
                <span className="fw-semibold">
                  Спецификации{' '}
                  <span className="text-muted fw-normal">
                    (таблица «{view.specifications.table}»: {specRows.length} типов измерений)
                  </span>
                </span>
                <span className="badge text-bg-secondary">
                  {specRows.length} строк × {view.specifications.columns.length} колонок
                </span>
              </div>
              <div className="card-body p-0">
                <div style={{ height: '45vh' }}>
                  <DataGrid columnDefs={specColumnDefs} rowData={specRows} readOnly />
                </div>
              </div>
            </div>
          )}

          {view.specifications?.note && (
            <div className="alert alert-warning py-2 mb-0">{view.specifications.note}</div>
          )}
        </>
      )}

      <FileSystemBrowser
        open={browserOpen}
        mode="qcc_files"
        title="Выбор файла .qcc на сервере"
        onCancel={() => setBrowserOpen(false)}
        onSelect={(path) => {
          setBrowserOpen(false);
          setServerPath(path);
          openPath(path);
        }}
      />
    </div>
  );
}
