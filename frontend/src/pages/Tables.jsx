import { useState } from 'react';
import TableEditor from '../components/TableEditor.jsx';
import TableArchiveDialog from '../components/TableArchiveDialog.jsx';
import { useTableSelection } from '../state/table-selection.jsx';

// Вкладка «Таблицы» (Этап 31): несколько таблиц на одной странице.
//
// Каждая таблица, выбранная в дереве слева, открывается отдельной мини-вкладкой
// сверху - таблицы могут быть из разных подключений и баз. Все редакторы
// остаются смонтированными: переключение вкладок ничего не перезагружает.
// При уходе со страницы состояние каждого редактора (фильтры, сортировка,
// поиск, открытые таблицы и несохраненные правки) сохраняется в провайдере
// и восстанавливается при возврате в той же сессии.

export default function Tables() {
  const { tabs, activeKey, setActiveTab, closeTab, closeAllTabs, snapshots, saveSnapshot } =
    useTableSelection();
  const [archiveOpen, setArchiveOpen] = useState(false);

  const activeTab = tabs.find((tab) => tab.key === activeKey) || null;

  if (tabs.length === 0) {
    return (
      <div>
        <h1 className="h4">Таблицы</h1>
        <p className="text-muted mb-0">
          Откройте подключение в дереве слева, затем базу и выберите таблицу.
          Можно открыть сразу несколько таблиц - они появятся здесь вкладками
          и могут быть из разных источников.
        </p>
      </div>
    );
  }

  return (
    <div className="d-flex flex-column" style={{ height: 'calc(100vh - 130px)' }}>
      <div className="d-flex justify-content-between align-items-center mb-2">
        <div>
          <h1 className="h4 mb-0">Таблицы</h1>
          <p className="text-muted small mb-0">
            Открыто таблиц: {tabs.length} из разных источников
            {activeTab && ': ' + activeTab.connectionName + ' / ' + activeTab.database}
          </p>
        </div>
        <div className="d-flex gap-2">
          <button
            type="button"
            className="btn btn-sm btn-outline-primary"
            onClick={() => setArchiveOpen(true)}
            title="Записать структуру открытых таблиц (с данными или без) в таблицу БД"
          >
            Записать в БД
          </button>
          <button
            type="button"
            className="btn btn-sm btn-outline-secondary"
            onClick={closeAllTabs}
            title="Закрыть все открытые таблицы"
          >
            Закрыть все
          </button>
        </div>
      </div>

      <ul className="nav nav-tabs flex-nowrap overflow-auto mb-2" role="tablist">
        {tabs.map((tab) => {
          const active = tab.key === activeKey;
          return (
            <li className="nav-item" key={tab.key} role="presentation">
              <button
                type="button"
                role="tab"
                aria-selected={active}
                className={'nav-link text-nowrap py-1' + (active ? ' active' : '')}
                onClick={() => setActiveTab(tab.key)}
                title={tab.connectionName + ' / ' + tab.database + ' / ' + tab.table}
              >
                {tab.table}
                <span className="badge text-bg-secondary ms-2 align-middle">{tab.connectionName}</span>
                <button
                  type="button"
                  className="btn-close btn-sm ms-2"
                  style={{ fontSize: '0.55em' }}
                  onClick={(e) => {
                    e.stopPropagation();
                    closeTab(tab.key);
                  }}
                  aria-label={'Закрыть таблицу ' + tab.table}
                />
              </button>
            </li>
          );
        })}
      </ul>

      <div className="flex-grow-1 d-flex flex-column" style={{ minHeight: 0 }}>
        {tabs.map((tab) => (
          <div
            key={tab.key}
            // Баг наложения при 3+ открытых таблицах: раньше видимость вкладки
            // выключалась инлайн-стилем display:none, но Bootstrap-класс d-flex
            // объявлен как display:flex !important и по каскаду перебивал его -
            // все редакторы оставались видимыми, делили высоту контейнера, и их
            // гриды/панели наезжали друг на друга. Теперь неактивная вкладка
            // скрывается классом d-none (display:none !important), активная
            // показывается классом d-flex (display:flex !important) - оба с
            // !important, конфликта с инлайн-стилем нет.
            className={
              (tab.key === activeKey ? 'd-flex' : 'd-none') + ' flex-column flex-grow-1'
            }
            style={{ minHeight: 0 }}
          >
            <TableEditor
              tab={tab}
              snapshot={snapshots[tab.key] || null}
              saveSnapshot={saveSnapshot}
              active={tab.key === activeKey}
            />
          </div>
        ))}
      </div>

      <TableArchiveDialog
        open={archiveOpen}
        tabs={tabs}
        onClose={() => setArchiveOpen(false)}
      />
    </div>
  );
}
