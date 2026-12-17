import { useCallback, useEffect, useMemo, useRef, useState } from 'react';
import DataGrid from './DataGrid.jsx';
import TableToolbar from './TableToolbar.jsx';
import BlobEditorDialog from './BlobEditorDialog.jsx';
import { exportTableCsv, exportTableXlsx, fetchRows, saveChanges } from '../api/tables.js';

// Редактор одной открытой таблицы (Этап 31). Каждая вкладка страницы
// «Таблицы» держит свой экземпляр: свои колонки, строки, фильтры, сортировка
// и несохраненные правки. Все открытые редакторы остаются смонтированными
// (неактивные скрыты через display:none), поэтому переключение вкладок
// ничего не перезагружает. При уходе со страницы /tables редактор кладет
// свое состояние в снапшот провайдера и восстанавливает его при возврате
// в той же сессии.
//
// Этап 36: BLOB-колонки сервер не читает при загрузке (заглушки
// __blob__ / __blob_null__), ячейка показывает кнопку «Открыть», которая
// вызывает диалог BlobEditorDialog с точечной загрузкой содержимого.

const PAGE_SIZE = 200;

// Заглушки BLOB-полей из ответа /rows (см. backend/app/services/tables.py,
// BLOB_PLACEHOLDER / BLOB_NULL_PLACEHOLDER).
const BLOB_PLACEHOLDER = '__blob__';
const BLOB_NULL_PLACEHOLDER = '__blob_null__';

function isBlobValue(value) {
  return value === BLOB_PLACEHOLDER || value === BLOB_NULL_PLACEHOLDER;
}

// Ключ строки: значения первичного ключа, а без ключа - вся строка
// (сервер ищет строку по колонкам из key).
function computeRowKey(row, primaryKey) {
  if (primaryKey.length > 0) {
    return 'pk:' + JSON.stringify(primaryKey.map((name) => row[name] === null ? null : String(row[name])));
  }
  return 'row:' + JSON.stringify(
    Object.entries(row)
      .filter(([name]) => !name.startsWith('__'))
      .map(([name, value]) => [name, value === null ? null : String(value)])
  );
}

// Ключ для пакета изменений: берется из исходной строки с сервера.
function buildChangeKey(originalRow, primaryKey, columns) {
  if (primaryKey.length > 0) {
    return Object.fromEntries(primaryKey.map((name) => [name, originalRow[name]]));
  }
  return Object.fromEntries(columns.map((column) => [column.name, originalRow[column.name]]));
}

function insertValues(row, columns, primaryKey) {
  // Пустые значения (и null у первичного ключа) не отправляются: СУБД
  // подставит DEFAULT/IDENTITY. Заглушки BLOB (Этап 36) тоже не
  // отправляются: BLOB-поля записываются отдельным точечным API
  // (BlobEditorDialog), а не пакетом изменений.
  const pkNames = new Set(primaryKey);
  const values = {};
  for (const column of columns) {
    const value = row[column.name];
    if (value === '' || value === undefined) continue;
    if (value === null && pkNames.has(column.name)) continue;
    if (isBlobValue(value)) continue;
    values[column.name] = value;
  }
  return values;
}

function isNumberType(dataType) {
  return /int|decimal|numeric|float|double|real|money/i.test(dataType || '');
}

function isBoolType(dataType) {
  return /bool|bit/i.test(dataType || '');
}

function isBlobType(dataType) {
  // Семейство binary как в backend/app/services/values.py (_BINARY_TYPES и
  // типы, содержащие "blob"): blob/tinyblob/mediumblob/longblob, binary,
  // varbinary, image, bytea, raw, rowversion.
  return /blob|binary|bytea|raw|image|rowversion/i.test(dataType || '');
}

// Кнопка «Открыть» в ячейке BLOB-колонки (Этап 36, задача 2). Значение
// ячейки - заглушка (содержимое не загружается со страницей строк), поэтому
// единственный способ увидеть и изменить BLOB - открыть редактор. AG Grid
// передает компоненту параметры ячейки (value, data) вместе с
// cellRendererParams.onOpen.
function BlobCellButton(props) {
  const isNull = props.value === BLOB_NULL_PLACEHOLDER;
  return (
    <button
      type="button"
      className={
        'btn btn-sm py-0 w-100 text-start blob-cell-btn ' +
        (isNull ? 'btn-outline-secondary' : 'btn-outline-primary')
      }
      onClick={() => props.onOpen(props.data)}
      title={isNull ? 'BLOB: NULL - открыть редактор' : 'BLOB: открыть редактор'}
    >
      {isNull ? 'NULL · Открыть' : 'BLOB · Открыть'}
    </button>
  );
}

function buildColumnDefs(columns, primaryKey, editable, blobColumns, onOpenBlob) {
  const pkNames = new Set(primaryKey);
  const blobSet = new Set(blobColumns);
  const defs = columns.map((column) => {
    const def = {
      field: column.name,
      headerName: column.name,
      // Колонки первичного ключа (ID) редактируются наравне с остальными:
      // сервер ищет строку по исходным значениям ключа, а изменение ключа
      // уходит колонкой в values. Прежний запрет (editable: false для PK)
      // блокировал правку колонок с «ID» в имени, которые в базах
      // пользователя почти всегда первичные. Сам флаг editable не задается
      // на уровне колонки: он наследуется из defaultColDef DataGrid
      // (editable: !readOnly) и действует одинаково для всех колонок.
      headerTooltip: pkNames.has(column.name)
        ? 'Первичный ключ (редактируется; сервер найдет строку по исходному значению)'
        : isBlobSet(blobSet, column.name)
          ? 'BLOB-поле: содержимое не загружается, редактируется кнопкой «Открыть»'
          : column.data_type,
      minWidth: 120,
    };
    if (isBlobSet(blobSet, column.name)) {
      // BLOB-колонка (Этап 36): нередактируемая ячейка-кнопка. Содержимое
      // подгружается и сохраняется точечными запросами blob/blob/write,
      // мимо пакета изменений таблицы.
      def.editable = false;
      def.cellRenderer = BlobCellButton;
      def.cellRendererParams = {
        onOpen: (row) => onOpenBlob && onOpenBlob(column.name, row),
      };
      def.minWidth = 140;
      return def;
    }
    if (isNumberType(column.data_type)) {
      def.cellEditor = 'agNumberCellEditor';
      def.valueParser = (params) => {
        if (params.newValue === '' || params.newValue === null) return null;
        const parsed = Number(params.newValue);
        return Number.isNaN(parsed) ? params.oldValue : parsed;
      };
    }
    if (isBoolType(column.data_type)) {
      def.cellEditor = 'agCheckboxCellEditor';
      def.cellRenderer = 'agCheckboxCellRenderer';
    }
    return def;
  });
  if (editable && defs.length > 0) {
    defs.unshift({
      headerName: '',
      colId: '__select',
      width: 48,
      maxWidth: 48,
      minWidth: 48,
      flex: 0,
      editable: false,
      resizable: false,
      sortable: false,
      filter: false,
      checkboxSelection: true,
      headerCheckboxSelection: true,
      pinned: 'left',
    });
  }
  return defs;
}

function isBlobSet(blobSet, name) {
  return blobSet.has(name);
}

const cloneRows = (rows) => rows.map((row) => ({ ...row }));

export default function TableEditor({ tab, snapshot, saveSnapshot, active }) {
  // Восстановление состояния из снапшота при первом монтировании
  // (возврат на вкладку «Таблицы» в той же сессии) или пустое состояние.
  const restored = useRef(snapshot || null);
  const [columns, setColumns] = useState(() => (snapshot ? snapshot.columns || [] : []));
  const [primaryKey, setPrimaryKey] = useState(() => (snapshot ? snapshot.primaryKey || [] : []));
  const [blobColumns, setBlobColumns] = useState(() => (snapshot ? snapshot.blobColumns || [] : []));
  const [serverRows, setServerRows] = useState(() => (snapshot ? snapshot.serverRows || [] : []));
  const [rows, setRows] = useState(() => (snapshot ? snapshot.rows || [] : []));
  const [total, setTotal] = useState(() => (snapshot ? snapshot.total || 0 : 0));
  const [pagesLoaded, setPagesLoaded] = useState(() => (snapshot ? snapshot.pagesLoaded || 0 : 0));
  const [search, setSearch] = useState(() => (snapshot ? snapshot.search || '' : ''));
  const [sort, setSort] = useState(() => (snapshot ? snapshot.sort || [] : []));
  const [filters, setFilters] = useState(() => (snapshot ? snapshot.filters || [] : []));
  const [selectedKeys, setSelectedKeys] = useState(
    () => new Set(snapshot ? snapshot.selectedKeys || [] : [])
  );
  const [loading, setLoading] = useState(false);
  const [saving, setSaving] = useState(false);
  const [exporting, setExporting] = useState(false);
  const [exportingXlsx, setExportingXlsx] = useState(false);
  const [error, setError] = useState(null);
  const [notice, setNotice] = useState(null);
  const [gridApi, setGridApi] = useState(null);
  // Диалог редактора BLOB (Этап 36): { column, row } для открытой ячейки.
  const [blobDialog, setBlobDialog] = useState(null);
  const tempRowId = useRef(0);

  const selection = tab;
  const selectionKey = tab.key;

  const editable = Boolean(
    selection && !selection.readOnly && selection.tableType !== 'view' && columns.length > 0
  );

  const stateRef = useRef({});
  stateRef.current = {
    columns,
    primaryKey,
    blobColumns,
    serverRows,
    rows,
    total,
    pagesLoaded,
    search,
    sort,
    filters,
    selectedKeys: selectedKeys instanceof Set ? [...selectedKeys] : [],
  };

  // Снапшот при размонтировании: уход со страницы «Таблицы» или закрытие
  // вкладки - состояние редактора сохраняется в провайдере. Активные правки
  // (несохраненные строки) тоже сохраняются и восстанавливаются при возврате.
  useEffect(() => {
    return () => {
      if (saveSnapshot) {
        saveSnapshot(selectionKey, { ...stateRef.current, hasData: true });
      }
    };
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, []);

  const loadPages = useCallback(
    async (pages, { silent = false, query } = {}) => {
      if (!selection) return;
      const activeSearch = query ? query.search : search;
      const activeSort = query ? query.sort : sort;
      const activeFilters = query ? query.filters : filters;
      if (!silent) setLoading(true);
      try {
        const base = await fetchRows(selection.connectionId, {
          database: selection.database,
          table: selection.table,
          page: 1,
          pageSize: PAGE_SIZE,
          sort: activeSort,
          filters: activeFilters,
          search: activeSearch,
        });
        const pk = base.primary_key || [];
        let collected = [...base.rows];
        let loaded = 1;
        for (let page = 2; page <= pages && collected.length < base.total; page += 1) {
          const next = await fetchRows(selection.connectionId, {
            database: selection.database,
            table: selection.table,
            page,
            pageSize: PAGE_SIZE,
            sort: activeSort,
            filters: activeFilters,
            search: activeSearch,
          });
          collected = collected.concat(next.rows);
          loaded = page;
        }
        const withKeys = collected.map((row) => ({ ...row, __key: computeRowKey(row, pk) }));
        setColumns(base.columns);
        setPrimaryKey(pk);
        setBlobColumns(base.blob_columns || []);
        setServerRows(withKeys);
        setRows(cloneRows(withKeys));
        setTotal(base.total);
        setPagesLoaded(loaded);
        setSelectedKeys(new Set());
        setError(null);
      } catch (err) {
        setError(err.message || 'Не удалось загрузить данные таблицы');
      } finally {
        if (!silent) setLoading(false);
      }
    },
    [selection, search, sort, filters]
  );

  useEffect(() => {
    if (
      restored.current &&
      restored.current.hasData &&
      Array.isArray(restored.current.columns) &&
      restored.current.columns.length > 0
    ) {
      // состояние восстановлено из снапшота - не перезагружаем, чтобы
      // сохранить фильтры, сортировку и несохраненные правки пользователя
      restored.current = null;
      return;
    }
    restored.current = null;
    setColumns([]);
    setPrimaryKey([]);
    setBlobColumns([]);
    setServerRows([]);
    setRows([]);
    setTotal(0);
    setPagesLoaded(0);
    setSearch('');
    setSort([]);
    setFilters([]);
    setSelectedKeys(new Set());
    setError(null);
    setNotice(null);
    loadPages(1, { query: { search: '', sort: [], filters: [] } });
    // перезагрузка при смене таблицы вкладки
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [selectionKey]);

  // Состояние сервера по ключам: для сравнения рабочей копии с оригиналом.
  const serverByKey = useMemo(
    () => new Map(serverRows.map((row) => [row.__key, row])),
    [serverRows]
  );

  const columnNames = useMemo(() => columns.map((column) => column.name), [columns]);

  const rowDiffers = useCallback(
    (row, original) =>
      columnNames.some(
        (name) =>
          // Заглушки BLOB равны сами себе по построению, но явно исключаем
          // их из сравнения на всякий случай (Этап 36).
          !isBlobValue(row[name]) && !Object.is(row[name], original[name])
      ),
    [columnNames]
  );

  const editedCount = useMemo(() => {
    let count = 0;
    for (const row of rows) {
      const original = serverByKey.get(row.__key);
      if (original && rowDiffers(row, original)) count += 1;
    }
    return count;
  }, [rows, serverByKey, rowDiffers]);

  const insertedCount = useMemo(
    () => rows.filter((row) => !serverByKey.has(row.__key)).length,
    [rows, serverByKey]
  );

  const deletedCount = useMemo(() => {
    const present = new Set(rows.map((row) => row.__key));
    return serverRows.filter((row) => !present.has(row.__key)).length;
  }, [serverRows, rows]);

  const unsavedCount = editedCount + insertedCount + deletedCount;

  const onCellValueChanged = useCallback(() => {
    // AG Grid меняет объект строки на месте: обновляем массив, чтобы
    // пересчитались классы строк и счетчик несохраненных изменений.
    setRows((prev) => [...prev]);
  }, []);

  const onSelectionChanged = useCallback(() => {
    if (!gridApi) return;
    setSelectedKeys(new Set(gridApi.getSelectedRows().map((row) => row.__key)));
  }, [gridApi]);

  const onGridReady = useCallback((params) => setGridApi(params.api), []);

  const getRowId = useCallback((params) => params.data.__key, []);

  const rowClassRules = useMemo(
    () => ({
      'table-row-inserted': (params) => Boolean(params.data) && !serverByKey.has(params.data.__key),
      'table-row-edited': (params) => {
        if (!params.data) return false;
        const original = serverByKey.get(params.data.__key);
        return Boolean(original) && rowDiffers(params.data, original);
      },
    }),
    [serverByKey, rowDiffers]
  );

  const addRow = useCallback(() => {
    tempRowId.current += 1;
    const empty = { __key: 'new:' + tempRowId.current };
    for (const column of columns) {
      if (isBoolType(column.data_type)) empty[column.name] = false;
      else if (isNumberType(column.data_type)) empty[column.name] = null;
      // BLOB-колонки новой строки: NULL-заглушка (Этап 36); значение
      // добавляется кнопкой «Открыть» уже после вставки строки в БД.
      else if (isBlobType(column.data_type)) empty[column.name] = BLOB_NULL_PLACEHOLDER;
      else empty[column.name] = '';
    }
    setRows((prev) => [...prev, empty]);
  }, [columns]);

  const deleteSelected = useCallback(() => {
    setRows((prev) => prev.filter((row) => !selectedKeys.has(row.__key)));
    setSelectedKeys(new Set());
  }, [selectedKeys]);

  const rollback = useCallback(() => {
    setRows(cloneRows(serverRows));
    setSelectedKeys(new Set());
    setNotice('Несохраненные изменения отменены');
  }, [serverRows]);

  const save = useCallback(async () => {
    if (!selection || unsavedCount === 0) return;
    setSaving(true);
    setError(null);
    try {
      const updates = [];
      const inserts = [];
      const deletes = [];
      for (const row of rows) {
        const original = serverByKey.get(row.__key);
        if (!original) {
          inserts.push({ values: insertValues(row, columns, primaryKey) });
          continue;
        }
        if (!rowDiffers(row, original)) continue;
        const values = {};
        for (const name of columnNames) {
          // Заглушки BLOB не уходят в пакет изменений (Этап 36): BLOB
          // пишется отдельным API из редактора BLOB.
          if (isBlobValue(row[name])) continue;
          if (!Object.is(row[name], original[name])) values[name] = row[name];
        }
        updates.push({ key: buildChangeKey(original, primaryKey, columns), values });
      }
      const present = new Set(rows.map((row) => row.__key));
      for (const original of serverRows) {
        if (!present.has(original.__key)) {
          deletes.push({ key: buildChangeKey(original, primaryKey, columns) });
        }
      }

      const result = await saveChanges(selection.connectionId, {
        database: selection.database,
        table: selection.table,
        updates,
        inserts,
        deletes,
      });
      setNotice(
        'Сохранено: обновлено ' + result.updated + ', вставлено ' + result.inserted +
          ', удалено ' + result.deleted
      );
      // Перезагружаем то же число страниц с учетом вставленных строк,
      // чтобы увидеть серверные значения и сгенерированные ключи.
      const pages = Math.max(1, Math.ceil(rows.length / PAGE_SIZE));
      await loadPages(pages, { silent: true });
    } catch (err) {
      setError(err.message || 'Не удалось сохранить изменения');
    } finally {
      setSaving(false);
    }
  }, [
    selection,
    rows,
    columns,
    columnNames,
    primaryKey,
    serverByKey,
    serverRows,
    rowDiffers,
    unsavedCount,
    loadPages,
  ]);

  const applyQuery = useCallback(
    async (nextQuery) => {
      if (unsavedCount > 0) return;
      setSearch(nextQuery.search);
      setSort(nextQuery.sort);
      setFilters(nextQuery.filters);
      await loadPages(1, { query: nextQuery });
    },
    [loadPages, unsavedCount]
  );

  const resetQuery = useCallback(() => {
    applyQuery({ search: '', sort: [], filters: [] });
  }, [applyQuery]);

  const handleExportCsv = useCallback(async () => {
    if (!selection) return;
    setExporting(true);
    setError(null);
    try {
      await exportTableCsv(selection.connectionId, {
        database: selection.database,
        table: selection.table,
        sort,
        filters,
        search,
      });
      setNotice('Экспорт в CSV выполнен');
    } catch (err) {
      setError(err.message || 'Не удалось экспортировать данные в CSV');
    } finally {
      setExporting(false);
    }
  }, [selection, sort, filters, search]);

  const handleExportXlsx = useCallback(async () => {
    if (!selection) return;
    setExportingXlsx(true);
    setError(null);
    try {
      await exportTableXlsx(selection.connectionId, {
        database: selection.database,
        table: selection.table,
        sort,
        filters,
        search,
      });
      setNotice('Экспорт в XLSX выполнен');
    } catch (err) {
      setError(err.message || 'Не удалось экспортировать данные в XLSX');
    } finally {
      setExportingXlsx(false);
    }
  }, [selection, sort, filters, search]);

  const loadMore = useCallback(async () => {
    if (unsavedCount > 0) return;
    await loadPages(pagesLoaded + 1, { silent: true });
  }, [loadPages, pagesLoaded, unsavedCount]);

  // editable - третий аргумент обязателен: он управляет колонкой-селектором
  // (чекбоксы выбора строк) ниже. Удаление параметра в v1.0.4 оставило
  // использование editable в теле без определения - ReferenceError при
  // первом рендере таблицы и пустое окно вместо грида.
  const openBlobEditor = useCallback((columnName, row) => {
    // Кнопка «Открыть» в ячейке BLOB (Этап 36): row - строка грида из
    // cellRendererParams. Для чтения/записи нужен ключ строки; для новой
    // (еще не сохраненной) строки ключа в БД нет - сначала «Сохранить».
    setError(null);
    setNotice(null);
    if (!row || String(row.__key).startsWith('new:')) {
      setError('Сначала сохраните новую строку в БД (кнопка «Сохранить»), затем редактируйте BLOB-поле');
      return;
    }
    setBlobDialog({ column: columnName, row });
  }, []);

  const columnDefs = useMemo(
    () => buildColumnDefs(columns, primaryKey, editable, blobColumns, openBlobEditor),
    [columns, primaryKey, editable, blobColumns, openBlobEditor]
  );

  const closeBlobEditor = useCallback(() => setBlobDialog(null), []);

  const blobSaved = useCallback(async () => {
    // После записи BLOB перечитываем текущие страницы без сброса правок:
    // NULL/не-NULL состояние ячейки могло измениться.
    setNotice('BLOB-поле сохранено');
    const pages = Math.max(1, Math.ceil(rows.length / PAGE_SIZE));
    if (unsavedCount === 0) {
      await loadPages(pages, { silent: true });
    }
  }, [rows, unsavedCount, loadPages]);

  return (
    <div className="d-flex flex-column h-100">
      <div className="d-flex justify-content-between align-items-start mb-2">
        <div>
          <h2 className="h6 mb-1">{selection.table}</h2>
          <p className="text-muted small mb-0">
            {selection.connectionName} ({selection.kind}) / {selection.database}
            {selection.tableType === 'view' ? ' / представление' : ''}
            {selection.readOnly ? ' / только чтение' : ''}
            {columns.length > 0 && ' / строк: ' + rows.length + ' из ' + total}
          </p>
        </div>
        {unsavedCount > 0 && (
          <span className="badge bg-warning text-dark align-self-center">
            Несохраненных изменений: {unsavedCount}
          </span>
        )}
      </div>

      {columns.length > 0 && (
        <TableToolbar
          columns={columns}
          search={search}
          sort={sort}
          filters={filters}
          disabled={loading || saving || unsavedCount > 0}
          onApply={applyQuery}
          onReset={resetQuery}
        />
      )}
      {columns.length > 0 && (
        <div className="d-flex flex-wrap gap-2 mb-2">
          {editable && (
            <>
              <button type="button" className="btn btn-sm btn-outline-primary" onClick={addRow}>
                Добавить строку
              </button>
              <button
                type="button"
                className="btn btn-sm btn-outline-danger"
                onClick={deleteSelected}
                disabled={selectedKeys.size === 0}
              >
                Удалить выбранные
              </button>
              <button
                type="button"
                className="btn btn-sm btn-primary"
                onClick={save}
                disabled={unsavedCount === 0 || saving}
              >
                {saving ? 'Сохранение...' : 'Сохранить'}
              </button>
              <button
                type="button"
                className="btn btn-sm btn-outline-secondary"
                onClick={rollback}
                disabled={unsavedCount === 0 || saving}
              >
                Откатить изменения
              </button>
            </>
          )}
          <div className="btn-group btn-group-sm ms-auto" role="group" aria-label="Экспорт данных">
            <button
              type="button"
              className="btn btn-outline-success"
              onClick={handleExportCsv}
              disabled={loading || exporting || exportingXlsx}
            >
              {exporting ? 'Экспорт...' : 'Экспорт в CSV'}
            </button>
            <button
              type="button"
              className="btn btn-outline-success"
              onClick={handleExportXlsx}
              disabled={loading || exporting || exportingXlsx}
            >
              {exportingXlsx ? 'Экспорт...' : 'Экспорт в XLSX'}
            </button>
          </div>
        </div>
      )}

      {error && <div className="alert alert-danger py-2 mb-2">{error}</div>}
      {notice && !error && <div className="alert alert-success py-2 mb-2">{notice}</div>}
      {loading && <div className="text-muted mb-2">Загрузка...</div>}

      <div className="flex-grow-1" style={{ minHeight: 0 }}>
        {columns.length > 0 && (
          <DataGrid
            columnDefs={columnDefs}
            rowData={rows}
            getRowId={getRowId}
            rowClassRules={rowClassRules}
            onCellValueChanged={onCellValueChanged}
            onSelectionChanged={onSelectionChanged}
            onGridReady={onGridReady}
            readOnly={!editable}
          />
        )}
      </div>

      {total > rows.length && (
        <div className="mt-2">
          <button
            type="button"
            className="btn btn-sm btn-outline-secondary"
            onClick={loadMore}
            disabled={loading || unsavedCount > 0}
          >
            Загрузить ещё (показано {rows.length} из {total})
          </button>
          {unsavedCount > 0 && (
            <span className="text-muted small ms-2">
              Сначала сохраните или откатите изменения, чтобы дозагрузить строки.
            </span>
          )}
        </div>
      )}

      {blobDialog && (
        <BlobEditorDialog
          open={Boolean(blobDialog)}
          onClose={closeBlobEditor}
          connectionId={selection.connectionId}
          database={selection.database}
          table={selection.table}
          column={blobDialog.column}
          row={blobDialog.row}
          primaryKey={primaryKey}
          columns={columns}
          readOnly={!editable}
          onSaved={blobSaved}
        />
      )}
    </div>
  );
}
