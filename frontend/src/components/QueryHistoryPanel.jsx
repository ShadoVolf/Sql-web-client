// Панель истории SQL-запросов (P3.8): просмотр, подстановка в редактор и перезапуск.
export default function QueryHistoryPanel({
  items,
  loading,
  disabled,
  onRefresh,
  onLoadSql,
  onRerun,
}) {
  return (
    <div className="border rounded p-3 bg-body-tertiary">
      <div className="d-flex justify-content-between align-items-center mb-2">
        <h2 className="h6 mb-0">История запросов</h2>
        <button
          type="button"
          className="btn btn-sm btn-outline-secondary"
          onClick={onRefresh}
          disabled={loading}
        >
          {loading ? 'Обновление...' : 'Обновить'}
        </button>
      </div>

      {items.length === 0 ? (
        <div className="text-muted small">Выполненных запросов пока нет.</div>
      ) : (
        <div className="list-group list-group-flush" style={{ maxHeight: 240, overflowY: 'auto' }}>
          {items.map((item) => {
            const badgeClass =
              item.status === 'ok'
                ? 'bg-success'
                : item.status === 'cancelled'
                  ? 'bg-warning text-dark'
                  : 'bg-danger';
            return (
              <div
                key={item.id}
                className="list-group-item px-2 py-2 d-flex justify-content-between align-items-start gap-2 bg-body"
              >
                <div className="min-w-0 flex-grow-1">
                  <div className="d-flex flex-wrap align-items-center gap-2 small text-muted mb-1">
                    <span className={`badge ${badgeClass}`}>{item.status}</span>
                    <span>{item.ts}</span>
                    {item.connection_name && <span>{item.connection_name}</span>}
                    {item.duration_ms !== null && <span>{item.duration_ms} мс</span>}
                    {item.row_count !== null && <span>{item.row_count} стр.</span>}
                  </div>
                  <pre
                    className="small mb-0 text-truncate"
                    style={{ maxWidth: '100%' }}
                    title={item.sql_text}
                  >
                    {item.sql_text}
                  </pre>
                </div>
                <div className="d-flex gap-1 flex-shrink-0">
                  <button
                    type="button"
                    className="btn btn-sm btn-outline-secondary"
                    onClick={() => onLoadSql(item)}
                  >
                    В редактор
                  </button>
                  <button
                    type="button"
                    className="btn btn-sm btn-outline-primary"
                    onClick={() => onRerun(item)}
                    disabled={disabled}
                  >
                    Повторить
                  </button>
                </div>
              </div>
            );
          })}
        </div>
      )}
    </div>
  );
}
