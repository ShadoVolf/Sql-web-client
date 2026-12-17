import { useEffect, useMemo, useState } from 'react';
import { saveTablesToArchive } from '../api/tableArchive.js';
import { fetchConnections, fetchDatabases } from '../api/queries.js';

// Диалог «Записать таблицы в БД» (Этап 30): структура открытых таблиц
// (при желании с данными) записывается в таблицу-архив другой БД - например,
// sql_db_tables с колонками ID/Name/Create/Data. Источники и приёмник могут
// находиться в разных подключениях.
export default function TableArchiveDialog({ open, tabs, onClose }) {
  const [connections, setConnections] = useState([]);
  const [targetConnectionId, setTargetConnectionId] = useState('');
  const [targetDatabases, setTargetDatabases] = useState([]);
  const [targetDatabase, setTargetDatabase] = useState('');
  const [targetTable, setTargetTable] = useState('sql_db_tables');
  const [mode, setMode] = useState('replace');
  const [autoCreate, setAutoCreate] = useState(true);
  const [selected, setSelected] = useState(() => new Map());
  const [saving, setSaving] = useState(false);
  const [error, setError] = useState(null);
  const [result, setResult] = useState(null);

  useEffect(() => {
    if (!open) return;
    fetchConnections()
      .then((items) => {
        setConnections(items);
        const writable = items.find((item) => !item.read_only);
        if (writable) setTargetConnectionId(String(writable.id));
      })
      .catch((err) => setError(err.message || 'Не удалось загрузить подключения'));
  }, [open]);

  useEffect(() => {
    if (!open || !targetConnectionId) {
      setTargetDatabases([]);
      setTargetDatabase('');
      return;
    }
    fetchDatabases(Number(targetConnectionId))
      .then((items) => {
        setTargetDatabases(Array.isArray(items) ? items : []);
        setTargetDatabase(Array.isArray(items) && items.length > 0 ? String(items[0]) : '');
      })
      .catch(() => {
        setTargetDatabases([]);
        setTargetDatabase('');
      });
  }, [open, targetConnectionId]);

  // Выбор таблиц-источников: по умолчанию все открытые, «с данными» выключено.
  useEffect(() => {
    if (!open) {
      setSelected(new Map());
      setResult(null);
      setError(null);
      return;
    }
    const initial = new Map();
    for (const tab of tabs) {
      initial.set(tab.key, { ...tab, include_data: false });
    }
    setSelected(initial);
  }, [open, tabs]);

  const writableConnections = useMemo(
    () => connections.filter((item) => !item.read_only),
    [connections]
  );

  const selectedCount = [...selected.values()].filter((item) => item.checked !== false).length;

  function toggleTab(key) {
    setSelected((prev) => {
      const next = new Map(prev);
      const item = next.get(key);
      if (item) next.set(key, { ...item, checked: item.checked === false });
      return next;
    });
  }

  function toggleData(key) {
    setSelected((prev) => {
      const next = new Map(prev);
      const item = next.get(key);
      if (item) next.set(key, { ...item, include_data: !item.include_data });
      return next;
    });
  }

  async function submit() {
    const sources = [...selected.values()]
      .filter((item) => item.checked !== false)
      .map((item) => ({
        connection_id: Number(item.connectionId),
        database: item.database || null,
        table: item.table,
        include_data: Boolean(item.include_data),
      }));
    if (sources.length === 0 || !targetConnectionId) return;
    setSaving(true);
    setError(null);
    setResult(null);
    try {
      const response = await saveTablesToArchive({
        sources,
        target: {
          connection_id: Number(targetConnectionId),
          database: targetDatabase || null,
          table: targetTable.trim(),
          mode,
          auto_create: Boolean(autoCreate),
        },
      });
      setResult(response);
    } catch (err) {
      setError(
        err?.response?.data?.error?.message || err?.message || 'Не удалось записать таблицы в БД'
      );
    } finally {
      setSaving(false);
    }
  }

  if (!open) return null;

  return (
    <div
      className="modal d-block"
      tabIndex={-1}
      role="dialog"
      aria-modal="true"
      style={{ backgroundColor: 'rgba(0,0,0,0.5)' }}
    >
      <div className="modal-dialog modal-lg modal-dialog-scrollable">
        <div className="modal-content">
          <div className="modal-header py-2">
            <h5 className="modal-title h6">Записать таблицы в БД</h5>
            <button type="button" className="btn-close" onClick={onClose} aria-label="Закрыть" />
          </div>
          <div className="modal-body">
            <p className="text-muted small mb-3">
              Структура выбранных таблиц (DDL) записывается в таблицу-приёмник вида
              sql_db_tables (Name - имя таблицы, Create - скрипт создания, Data - INSERT-операторы
              данных). Источник и приёмник могут находиться в разных подключениях и базах.
            </p>

            <div className="mb-3">
              <div className="fw-semibold mb-1">Таблицы-источники ({selectedCount} из {tabs.length}):</div>
              {tabs.length === 0 && (
                <div className="text-muted small">Нет открытых таблиц. Откройте таблицы в дереве слева.</div>
              )}
              <div className="border rounded p-2" style={{ maxHeight: 180, overflowY: 'auto' }}>
                {tabs.map((tab) => {
                  const item = selected.get(tab.key) || tab;
                  const checked = item.checked !== false;
                  return (
                    <div
                      key={tab.key}
                      className="d-flex align-items-center gap-2 py-1"
                    >
                      <input
                        className="form-check-input"
                        type="checkbox"
                        checked={checked}
                        onChange={() => toggleTab(tab.key)}
                        aria-label={'Выбрать таблицу ' + tab.table}
                      />
                      <span className="text-truncate" style={{ minWidth: 0 }}>
                        {tab.table}
                      </span>
                      <span className="badge text-bg-secondary ms-auto text-truncate" style={{ maxWidth: 220 }}>
                        {tab.connectionName} / {tab.database}
                      </span>
                      <div className="form-check form-switch m-0">
                        <input
                          className="form-check-input"
                          type="checkbox"
                          role="switch"
                          checked={Boolean(item.include_data)}
                          disabled={!checked}
                          onChange={() => toggleData(tab.key)}
                          title="Записать также данные таблицы (INSERT-операторы)"
                          aria-label={'С данными: ' + tab.table}
                        />
                      </div>
                      <span className="small text-muted text-nowrap">с данными</span>
                    </div>
                  );
                })}
              </div>
            </div>

            <div className="row g-3 mb-2">
              <div className="col-md-4">
                <label className="form-label mb-1">Подключение-приёмник</label>
                <select
                  className="form-select form-select-sm"
                  value={targetConnectionId}
                  onChange={(e) => setTargetConnectionId(e.target.value)}
                >
                  {writableConnections.map((item) => (
                    <option key={item.id} value={item.id}>
                      {item.name} ({item.kind})
                    </option>
                  ))}
                </select>
              </div>
              <div className="col-md-4">
                <label className="form-label mb-1">База приёмника</label>
                <select
                  className="form-select form-select-sm"
                  value={targetDatabase}
                  onChange={(e) => setTargetDatabase(e.target.value)}
                  disabled={targetDatabases.length === 0}
                >
                  {targetDatabases.length === 0 && <option value="">—</option>}
                  {targetDatabases.map((item) => (
                    <option key={item} value={item}>{item}</option>
                  ))}
                </select>
              </div>
              <div className="col-md-4">
                <label className="form-label mb-1">Таблица-архив</label>
                <input
                  className="form-control form-control-sm"
                  value={targetTable}
                  onChange={(e) => setTargetTable(e.target.value)}
                  placeholder="sql_db_tables"
                  maxLength={128}
                />
              </div>
            </div>

            <div className="d-flex flex-wrap gap-3 align-items-center mb-2">
              <div className="btn-group btn-group-sm" role="group" aria-label="Режим записи">
                <button
                  type="button"
                  className={'btn ' + (mode === 'replace' ? 'btn-primary' : 'btn-outline-primary')}
                  onClick={() => setMode('replace')}
                  title="Удалить из архива строки с теми же именами таблиц, затем вставить новые"
                >
                  Заменить
                </button>
                <button
                  type="button"
                  className={'btn ' + (mode === 'append' ? 'btn-primary' : 'btn-outline-primary')}
                  onClick={() => setMode('append')}
                  title="Добавить строки к существующим записям архива"
                >
                  Добавить
                </button>
              </div>
              <div className="form-check form-switch">
                <input
                  className="form-check-input"
                  type="checkbox"
                  role="switch"
                  id="archive-auto-create"
                  checked={autoCreate}
                  onChange={(e) => setAutoCreate(e.target.checked)}
                />
                <label className="form-check-label small" htmlFor="archive-auto-create">
                  создать таблицу, если её нет
                </label>
              </div>
            </div>

            {error && <div className="alert alert-danger py-2 mb-2">{error}</div>}
            {result && (
              <div className="alert alert-success py-2 mb-2">
                <div>
                  Записано таблиц: {result.inserted}
                  {result.deleted > 0 && ', заменено строк: ' + result.deleted}
                  {' '}в «{result.target_table}» ({result.duration_ms} мс)
                </div>
                {result.archived.map((item) => (
                  <div key={item.table} className="small text-muted">
                    {item.table}: DDL {item.ddl_length} симв.
                    {item.data_rows > 0 && ', строк данных: ' + item.data_rows}
                  </div>
                ))}
              </div>
            )}
          </div>
          <div className="modal-footer py-2">
            <button type="button" className="btn btn-sm btn-outline-secondary" onClick={onClose}>
              Закрыть
            </button>
            <button
              type="button"
              className="btn btn-sm btn-primary"
              onClick={submit}
              disabled={saving || selectedCount === 0 || !targetConnectionId || !targetTable.trim()}
            >
              {saving ? 'Запись...' : 'Записать в БД'}
            </button>
          </div>
        </div>
      </div>
    </div>
  );
}
