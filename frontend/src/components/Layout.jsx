import { NavLink, Outlet } from 'react-router-dom';
import ConnectionStatus from './ConnectionStatus.jsx';

const sections = [
  { to: '/', label: 'Дашборд', end: true },
  { to: '/tables', label: 'Таблицы' },
  { to: '/queries', label: 'SQL-запросы' },
  { to: '/jobs', label: 'Задания' },
  { to: '/sync', label: 'Синхронизации' },
  { to: '/logs', label: 'Журналы' },
];

// Макет: сайдбар слева, верхняя панель сверху, содержимое в центре.
export default function Layout() {
  return (
    <div className="d-flex vh-100">
      <nav className="d-flex flex-column bg-dark text-white p-3" style={{ width: 230 }}>
        <span className="h5 mb-4">Sql-web-client</span>
        {sections.map((item) => (
          <NavLink
            key={item.to}
            to={item.to}
            end={item.end}
            className={({ isActive }) =>
              'nav-link text-white' + (isActive ? ' active fw-bold' : '')
            }
          >
            {item.label}
          </NavLink>
        ))}
      </nav>
      <div className="flex-grow-1 d-flex flex-column">
        <header className="d-flex justify-content-between align-items-center border-bottom px-4 py-2 bg-light">
          <span className="fw-semibold">Sql-web-client</span>
          <ConnectionStatus />
        </header>
        <main className="flex-grow-1 overflow-auto p-4">
          <Outlet />
        </main>
      </div>
    </div>
  );
}
