import { useCallback, useEffect, useMemo, useState } from 'react';
import DataGrid from '../components/DataGrid.jsx';
import { fetchConnections } from '../api/connections.js';
import { fetchFileSourceData, fetchFileSourceTables } from '../api/fileSources.js';

// Страница «Файлы просмотр» (Этап 21): содержимое подключенных файлов-источников
// (MDB - данные W2200, MDT - данные TTS100, DBF - данные KH7700) в удобном
// для оператора виде. Основные параметры - как таблица рабочей обработки
// Temperature_Measure (DashBoard_New): Позиции | Temp | Freq (F) | R | Q |
// C0 | C1 | L | Rsp1 | Frsp1.

const ROWS_LIMIT = 500;

const FILE_TYPE_BADGES = {
  w2200: { label: 'W2200', cls: 'text-bg-primary', title: 'Файлы данных W2200 (Saunders, .mdb)' },
  kh7700: { label: 'KH7700', cls: 'text-bg-success', title: 'Файлы данных KH7700 (.dbf)' },
  tts100: { label: 'TTS100', cls: 'text-bg-info', title: 'Файлы данных TTS100 (Transat, .mdt)' },
};

// Основные параметры файла: колонки таблицы просмотра
const MAIN_COLUMNS = [
  { field: 'position', headerName: 'Позиции', minWidth: 90 },
  { field: 'temp', headerName: 'Temp', minWidth: 90 },
  { field: 'freq', headerName: 'Freq (F)', minWidth: 120 },
  { field: 'r', headerName: 'R', minWidth: 90 },
  { field: 'q', headerName: 'Q', minWidth: 90 },
  { field: 'c0', headerName: 'C0', minWidth: 90 },
  { field: 'c1', headerName: 'C1', minWidth: 90 },
  { field: 'l', headerName: 'L', minWidth: 90 },
  { field: 'rsp1', headerName: 'Rsp1', minWidth: 90 },
  { field: 'frsp1', headerName: 'Frsp1', minWidth: 90 },
];

function errorMessage(err, fallback) {
  return err?.response?.data?.error?.message || err?.message || fallback;
}

// Число с фиксированной точностью или прочерк (как таблицы Temperature_Measure)
function fmt(value, digits = 6) {
  if (value === null || value === undefined || value === '') return '—';
  const num = Number(value);
  if (Number.isNaN(num)) return String(value);
  return num.toFixed(digits).replace(/\.?0+$/, '');
}

export default function FileSourcesView() {
  // Подключения-файлы: kind='dbf' (в т.ч. .mdt) или kind='mdb'
  const [connections, setConnections] = useState([]);
  const [connectionId, setConnectionId] = useState('');

  // Справочник таблиц файла и его тип (w2200/kh7700/tts100)
  const [tables, setTables] = useState([]);
  const [fileType, setFileType] = useState(null);
  const [fileTypeLabel, setFileTypeLabel] = useState(null);
  const [table, setTable] = useState('');

  // Данные выбранной таблицы: сырые строки + разобранные параметры
  const [data, setData] = useState(null);
  const [rawColumns, setRawColumns] = useState([]);
  const [showRaw, setShowRaw] = useState(false);

  const [loading, setLoading] = useState(false);
  const [error, setError] = useState('');

  const fileConnections = useMemo(
    () => connections.filter((item) => item.kind === 'dbf' || item.kind === 'mdb'),
    [connections]
  );

  const loadConnections = useCallback(async () => {
    try {
      const items = await fetchConnections();
      setConnections(items);
      const first = items.find((item) => item.kind === 'dbf' || item.kind === 'mdb');
      if (first) setConnectionId((current) => current || String(first.id));
    } catch (err) {
      setError(errorMessage(err, 'Не удалось загрузить список подключений'));
    }
  }, []);

  useEffect(() => {
    loadConnections();
  }, [loadConnections]);

  // Загрузка справочника таблиц файла-источника
  const loadTables = useCallback(async (connId) => {
    if (!connId) return;
    setError('');
    try {
      const response = await fetchFileSourceTables(connId);
      setTables(response.tables || []);
      setFileType(response.file_type || null);
      setFileTypeLabel(response.file_type_label || null);
      // Автовыбор главной таблицы данных по типу файла
      const preferred = {
        w2200: 'crystal data',
        kh7700: null, // DBF-файл = одна таблица (имя файла)
        tts100: null,
      }[response.file_type];
      const found = preferred
        ? (response.tables || []).find((t) => t.name.toLowerCase() === preferred)
        : (response.tables || [])[0];
      setTable(found ? found.name : '');
    } catch (err) {
      setTables([]);
      setFileType(null);
      setError(errorMessage(err, 'Не удалось загрузить таблицы файла'));
    }
  }, []);

  // Загрузка содержимого таблицы с основными параметрами
  const loadData = useCallback(
    async (connId, tableName) => {
      if (!connId || !tableName) {
        setData(null);
        return;
      }
      setLoading(true);
      setError('');
      try {
        const response = await fetchFileSourceData(connId, {
          table: tableName,
          limit: ROWS_LIMIT,
        });
        setData(response);
        setRawColumns(response.columns || []);
      } catch (err) {
        setData(null);
        setError(errorMessage(err, 'Не удалось прочитать таблицу файла'));
      } finally {
        setLoading(false);
      }
    },
    []
  );

  // При смене подключения: справочник таблиц, сброс выбора
  useEffect(() => {
    if (!connectionId) return;
    setTable('');
    setData(null);
    loadTables(connectionId);
  }, [connectionId, loadTables]);

  // При готовности имени таблицы: загрузка данных
  useEffect(() => {
    if (connectionId && table) {
      loadData(connectionId, table);
    }
  }, [table]); // eslint-disable-line react-hooks/exhaustive-deps

  const selectedConnection = fileConnections.find(
    (item) => String(item.id) === connectionId
  );
  // Тип файла из ответа /data (по сигнатуре колонок выбранной таблицы)
  const activeFileType = data?.file_type || fileType;
  const badge = activeFileType ? FILE_TYPE_BADGES[activeFileType] : null;
  const parsedRows = data?.parsed || [];
  const total = data?.total || 0;

  const rawColumnDefs = useMemo(
    () =>
      rawColumns.map((name) => ({
        field: name,
        headerName: name,
        minWidth: 110,
      })),
    [rawColumns]
  );

  return (
    <div className="d-flex flex-column gap-3">
      <div className="card">
        <div className="card-header fw-semibold">Файлы просмотр</div>
        <div className="card-body">
          <p className="text-muted small mb-3">
            Просмотр содержимого файлов, подключённых как источники, в удобном виде по типу
            файла: MDB — файлы данных W2200, MDT — файлы данных TTS100, DBF — файлы данных
            KH7700. Основные параметры выводятся как в рабочей обработке измерений
            (Temperature_Measure): Позиции | Temp | Freq (F) | R | Q | C0 | C1 | L | Rsp1 |
            Frsp1.
          </p>
          <div className="row g-2 align-items-end">
            <div className="col-md-4">
              <label className="form-label form-label-sm mb-1">Файловое подключение</label>
              <select
                className="form-select form-select-sm"
                value={connectionId}
                onChange={(event) => setConnectionId(event.target.value)}
              >
                {fileConnections.length === 0 && (
                  <option value="">Нет файловых подключений (MDB / DBF / MDT)</option>
                )}
                {fileConnections.map((item) => (
                  <option key={item.id} value={item.id}>
                    {item.name} ({item.kind})
                  </option>
                ))}
              </select>
            </div>
            <div className="col-md-4">
              <label className="form-label form-label-sm mb-1">Таблица файла</label>
              <select
                className="form-select form-select-sm"
                value={table}
                onChange={(event) => setTable(event.target.value)}
              >
                {tables.map((item) => (
                  <option key={item.name} value={item.name}>
                    {item.name}
                    {item.rows !== null && item.rows !== undefined ? ` (${item.rows} строк)` : ''}
                  </option>
                ))}
              </select>
            </div>
            <div className="col-md-4 d-flex align-items-end gap-2">
              <button
                type="button"
                className="btn btn-sm btn-primary"
                disabled={!connectionId || !table || loading}
                onClick={() => loadData(connectionId, table)}
              >
                {loading ? 'Чтение...' : 'Обновить'}
              </button>
              {badge && (
                <span className={`badge ${badge.cls}`} title={badge.title}>
                  {badge.label}
                </span>
              )}
            </div>
          </div>
          {fileTypeLabel && (
            <div className="mt-2 text-muted small">
              Тип файла: {fileTypeLabel}
              {activeFileType && fileType !== activeFileType && (
                <span className="text-warning"> (таблица: {activeFileType})</span>
              )}
            </div>
          )}
        </div>
      </div>

      {error && <div className="alert alert-danger py-2 mb-0">{error}</div>}

      {data && (
        <div className="card">
          <div className="card-header d-flex justify-content-between align-items-center">
            <span className="fw-semibold">
              Основные параметры — таблица «{data.table}»
            </span>
            <div className="d-flex align-items-center gap-2">
              <span className="badge text-bg-secondary">
                {parsedRows.length} из {total} строк
              </span>
              <div className="form-check form-switch mb-0">
                <input
                  className="form-check-input"
                  type="checkbox"
                  role="switch"
                  id="showRawSwitch"
                  checked={showRaw}
                  onChange={(event) => setShowRaw(event.target.checked)}
                />
                <label className="form-check-label small" htmlFor="showRawSwitch">
                  Все колонки файла
                </label>
              </div>
            </div>
          </div>
          <div className="card-body">
            {parsedRows.length === 0 && (
              <div className="text-muted small mb-2">
                В таблице нет строк данных измерений. Выберите другую таблицу
                файла (например, с данными TTS100/KH7700/W2200) или включите
                «Все колонки файла», чтобы увидеть исходные строки.
              </div>
            )}
            {parsedRows.length > 0 && !showRaw && (
              <div style={{ height: 420 }}>
                <DataGrid columnDefs={MAIN_COLUMNS} rowData={parsedRows} readOnly />
              </div>
            )}
            {showRaw && rawColumns.length > 0 && (
              <div style={{ height: 420 }}>
                <DataGrid
                  columnDefs={rawColumnDefs}
                  rowData={data.rows || []}
                  readOnly
                />
              </div>
            )}
          </div>
        </div>
      )}

      <div className="card">
        <div className="card-header fw-semibold">Таблицы файла-источника</div>
        <div className="card-body p-0">
          <div className="table-responsive">
            <table className="table table-sm table-hover align-middle mb-0">
              <thead>
                <tr>
                  <th>Таблица</th>
                  <th>Тип</th>
                  <th>Строк</th>
                  <th>Тип файла</th>
                </tr>
              </thead>
              <tbody>
                {tables.map((item) => {
                  const tblBadge = item.file_type ? FILE_TYPE_BADGES[item.file_type] : null;
                  return (
                    <tr
                      key={item.name}
                      style={{ cursor: 'pointer' }}
                      className={table === item.name ? 'table-active' : ''}
                      onClick={() => setTable(item.name)}
                    >
                      <td className="fw-semibold">{item.name}</td>
                      <td>{item.table_type || 'table'}</td>
                      <td>{item.rows ?? '—'}</td>
                      <td>
                        {tblBadge && (
                          <span className={`badge ${tblBadge.cls}`} title={tblBadge.title}>
                            {tblBadge.label}
                          </span>
                        )}
                      </td>
                    </tr>
                  );
                })}
                {tables.length === 0 && (
                  <tr>
                    <td colSpan={4} className="text-muted text-center py-3">
                      {selectedConnection
                        ? 'Таблицы не найдены'
                        : 'Выберите файловое подключение (MDB / DBF / MDT)'}
                    </td>
                  </tr>
                )}
              </tbody>
            </table>
          </div>
        </div>
      </div>
    </div>
  );
}
