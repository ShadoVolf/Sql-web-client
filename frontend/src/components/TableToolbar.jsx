import { useEffect, useState } from 'react';

const FILTER_OPS = [
  { value: 'contains', label: 'содержит' },
  { value: 'starts', label: 'начинается с' },
  { value: 'eq', label: '=' },
  { value: 'neq', label: '≠' },
  { value: 'gt', label: '>' },
  { value: 'gte', label: '≥' },
  { value: 'lt', label: '<' },
  { value: 'lte', label: '≤' },
  { value: 'isnull', label: 'пусто (NULL)' },
  { value: 'notnull', label: 'не пусто' },
];

const OP_LABELS = Object.fromEntries(FILTER_OPS.map((op) => [op.value, op.label]));

// Панель сортировки, фильтров по колонкам и полнотекстового поиска (P2.7).
export default function TableToolbar({
  columns,
  search,
  sort,
  filters,
  disabled,
  onApply,
  onReset,
}) {
  const [draftSearch, setDraftSearch] = useState(search);
  const [sortCol, setSortCol] = useState('');
  const [sortDir, setSortDir] = useState('asc');
  const [filterCol, setFilterCol] = useState('');
  const [filterOp, setFilterOp] = useState('contains');
  const [filterValue, setFilterValue] = useState('');

  useEffect(() => {
    setDraftSearch(search);
  }, [search]);

  useEffect(() => {
    const first = columns[0]?.name || '';
    setSortCol((prev) => (columns.some((c) => c.name === prev) ? prev : first));
    setFilterCol((prev) => (columns.some((c) => c.name === prev) ? prev : first));
  }, [columns]);

  const needsValue = filterOp !== 'isnull' && filterOp !== 'notnull';
  const hasActiveQuery = Boolean(search) || sort.length > 0 || filters.length > 0;

  function handleSearchSubmit(event) {
    event.preventDefault();
    onApply({ search: draftSearch.trim(), sort, filters });
  }

  function addSortRule() {
    if (!sortCol) return;
    const filtered = sort.filter((item) => item.column !== sortCol);
    const nextSort = [...filtered, { column: sortCol, direction: sortDir }];
    onApply({ search: draftSearch.trim(), sort: nextSort, filters });
  }

  function removeSortRule(column) {
    const nextSort = sort.filter((item) => item.column !== column);
    onApply({ search: draftSearch.trim(), sort: nextSort, filters });
  }

  function addFilterRule(event) {
    event.preventDefault();
    if (!filterCol) return;
    if (needsValue && filterValue === '') return;
    const nextFilter = {
      column: filterCol,
      op: filterOp,
      value: needsValue ? filterValue : null,
    };
    const nextFilters = [...filters, nextFilter];
    setFilterValue('');
    onApply({ search: draftSearch.trim(), sort, filters: nextFilters });
  }

  function removeFilterRule(index) {
    const nextFilters = filters.filter((_, idx) => idx !== index);
    onApply({ search: draftSearch.trim(), sort, filters: nextFilters });
  }

  return (
    <div className="border rounded p-2 mb-2 bg-body-tertiary">
      <div className="row g-2 align-items-center">
        <div className="col-md-4">
          <form className="input-group input-group-sm" onSubmit={handleSearchSubmit}>
            <input
              type="text"
              className="form-control"
              placeholder="Полнотекстовый поиск..."
              value={draftSearch}
              onChange={(e) => setDraftSearch(e.target.value)}
              disabled={disabled}
            />
            <button type="submit" className="btn btn-outline-primary" disabled={disabled}>
              Найти
            </button>
          </form>
        </div>

        <div className="col-md-4">
          <div className="input-group input-group-sm">
            <select
              className="form-select"
              value={sortCol}
              onChange={(e) => setSortCol(e.target.value)}
              disabled={disabled || columns.length === 0}
              aria-label="Колонка сортировки"
            >
              {columns.map((col) => (
                <option key={col.name} value={col.name}>
                  {col.name}
                </option>
              ))}
            </select>
            <select
              className="form-select"
              style={{ maxWidth: 115 }}
              value={sortDir}
              onChange={(e) => setSortDir(e.target.value)}
              disabled={disabled}
              aria-label="Направление сортировки"
            >
              <option value="asc">По возр.</option>
              <option value="desc">По убыв.</option>
            </select>
            <button
              type="button"
              className="btn btn-outline-secondary"
              onClick={addSortRule}
              disabled={disabled || !sortCol}
            >
              Сорт.
            </button>
          </div>
        </div>

        <div className="col-md-4">
          <form className="input-group input-group-sm" onSubmit={addFilterRule}>
            <select
              className="form-select"
              value={filterCol}
              onChange={(e) => setFilterCol(e.target.value)}
              disabled={disabled || columns.length === 0}
              aria-label="Колонка фильтра"
            >
              {columns.map((col) => (
                <option key={col.name} value={col.name}>
                  {col.name}
                </option>
              ))}
            </select>
            <select
              className="form-select"
              value={filterOp}
              onChange={(e) => setFilterOp(e.target.value)}
              disabled={disabled}
              aria-label="Оператор фильтра"
            >
              {FILTER_OPS.map((op) => (
                <option key={op.value} value={op.value}>
                  {op.label}
                </option>
              ))}
            </select>
            {needsValue && (
              <input
                type="text"
                className="form-control"
                placeholder="Значение"
                value={filterValue}
                onChange={(e) => setFilterValue(e.target.value)}
                disabled={disabled}
              />
            )}
            <button
              type="submit"
              className="btn btn-outline-secondary"
              disabled={disabled || !filterCol || (needsValue && filterValue === '')}
            >
              Фильтр
            </button>
          </form>
        </div>
      </div>

      {hasActiveQuery && (
        <div className="d-flex flex-wrap align-items-center gap-2 mt-2">
          {search && (
            <span className="badge text-bg-info">
              Поиск: {search}{' '}
              <button
                type="button"
                className="btn-close btn-close-white ms-1"
                style={{ fontSize: '0.6em' }}
                aria-label="Сбросить поиск"
                disabled={disabled}
                onClick={() => {
                  setDraftSearch('');
                  onApply({ search: '', sort, filters });
                }}
              />
            </span>
          )}
          {sort.map((item) => (
            <span key={item.column} className="badge text-bg-secondary">
              Сорт: {item.column} {item.direction === 'desc' ? '↓' : '↑'}{' '}
              <button
                type="button"
                className="btn-close btn-close-white ms-1"
                style={{ fontSize: '0.6em' }}
                aria-label="Удалить сортировку"
                disabled={disabled}
                onClick={() => removeSortRule(item.column)}
              />
            </span>
          ))}
          {filters.map((item, index) => (
            <span key={`${item.column}-${item.op}-${index}`} className="badge text-bg-primary">
              {item.column} {OP_LABELS[item.op] || item.op}
              {item.value !== null && item.value !== undefined ? ` ${item.value}` : ''}{' '}
              <button
                type="button"
                className="btn-close btn-close-white ms-1"
                style={{ fontSize: '0.6em' }}
                aria-label="Удалить фильтр"
                disabled={disabled}
                onClick={() => removeFilterRule(index)}
              />
            </span>
          ))}
          <button
            type="button"
            className="btn btn-link btn-sm py-0 text-decoration-none"
            disabled={disabled}
            onClick={() => {
              setDraftSearch('');
              onReset();
            }}
          >
            Сбросить всё
          </button>
        </div>
      )}
    </div>
  );
}
