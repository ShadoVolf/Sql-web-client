import { NavLink, Outlet, useLocation, useNavigate } from 'react-router-dom';
import ConnectionStatus from './ConnectionStatus.jsx';
import ConnectionTree from './ConnectionTree.jsx';
import { useAuth } from '../state/auth.jsx';
import { useTheme } from '../state/theme.jsx';
import { TableSelectionProvider } from '../state/table-selection.jsx';

const sections = [
  { to: '/', label: 'Дашборд', end: true },
  { to: '/tables', label: 'Таблицы' },
  { to: '/create-table', label: 'Создание таблиц' },
  { to: '/queries', label: 'SQL-запросы' },
  { to: '/files', label: 'Файлы (.dbf / .mdb)' },
  { to: '/measure-files', label: 'Файлы измерений' },
  { to: '/http-files', label: 'Файлы с HTTP-сервера' },
  { to: '/file-archive', label: 'Архив файлов' },
  { to: '/spec-archive', label: 'Архив спецификаций' },
  { to: '/psi-archive', label: 'Архив ПСИ | Протоколы' },
  { to: '/file-sources', label: 'Файлы просмотр' },
  { to: '/qcc-viewer', label: 'QCC — настройки и спецификации' },
  { to: '/file-bridge', label: 'Файл ↔ БД' },
  { to: '/file-convert', label: 'Конвертер файлов' },
  { to: '/driver-write', label: 'Запись файлов' },
  { to: '/jobs', label: 'Задания' },
  { to: '/sync', label: 'Синхронизации' },
  { to: '/sync-logs', label: 'Лог синхронизации' },
  { to: '/cross-sync', label: 'MSSQL ↔ MySQL ↔ SQLite' },
  { to: '/logs', label: 'Журналы' },
  { to: '/resources', label: 'Монитор ресурсов' },
  { to: '/settings', label: 'Настройки' },
];

function LayoutFrame() {
  const onTables = useLocation().pathname.startsWith('/tables');
  const { user, logout } = useAuth();
  const { theme, toggleTheme } = useTheme();
  const navigate = useNavigate();

  async function handleLogout() {
    await logout();
    navigate('/login', { replace: true });
  }

  return (
    <div className="d-flex vh-100">
      <nav
        className="d-flex flex-column bg-dark text-white p-3"
        style={{ width: onTables ? 300 : 230, minWidth: onTables ? 300 : 230 }}
      >
        <span className="h5 mb-3">Sql-web-client</span>
        {sections.map((item) => (
          <NavLink
            key={item.to}
            to={item.to}
            end={item.end}
            className={({ isActive }) => 'nav-link text-white' + (isActive ? ' active fw-bold' : '')}
          >
            {item.label}
          </NavLink>
        ))}
        {onTables && (
          <div className="mt-3 pt-3 border-top border-secondary flex-grow-1 overflow-auto">
            <ConnectionTree />
          </div>
        )}
      </nav>
      <div className="flex-grow-1 d-flex flex-column min-w-0">
        <header className="d-flex justify-content-between align-items-center border-bottom px-4 py-2 bg-body-tertiary">
          <span className="fw-semibold">Sql-web-client</span>
          <div className="d-flex align-items-center gap-3">
            <button
              type="button"
              className="btn btn-sm btn-outline-secondary"
              onClick={toggleTheme}
              title={theme === 'dark' ? 'Переключить на светлую тему' : 'Переключить на тёмную тему'}
              aria-label="Переключить тему"
            >
              {theme === 'dark' ? 'Светлая тема' : 'Тёмная тема'}
            </button>
            <ConnectionStatus />
            {user && (
              <div className="d-flex align-items-center gap-2">
                <span className="badge bg-secondary">{user.role}</span>
                <span>{user.login}</span>
                <button
                  type="button"
                  className="btn btn-outline-secondary btn-sm"
                  onClick={handleLogout}
                >
                  Выйти
                </button>
              </div>
            )}
          </div>
        </header>
        <main className="flex-grow-1 overflow-auto p-4">
          <Outlet />
        </main>
      </div>
    </div>
  );
}

// Макет: сайдбар слева, верхняя панель сверху, содержимое в центре.
export default function Layout() {
  return (
    <TableSelectionProvider>
      <LayoutFrame />
    </TableSelectionProvider>
  );
}
