import { useTableSelection } from '../state/table-selection.jsx';

// Страница таблиц: выбор приходит из дерева в сайдбаре.
export default function Tables() {
  const { selection } = useTableSelection();

  if (!selection) {
    return (
      <div>
        <h1 className="h4">Таблицы</h1>
        <p className="text-muted mb-0">
          Откройте подключение в дереве слева, затем базу и выберите таблицу.
        </p>
      </div>
    );
  }

  return (
    <div>
      <h1 className="h4 mb-1">{selection.table}</h1>
      <p className="text-muted mb-0">
        {selection.connectionName} ({selection.kind}) / {selection.database}
        {selection.tableType === 'view' ? ' / представление' : ''}
        {selection.readOnly ? ' / только чтение' : ''}
      </p>
    </div>
  );
}
