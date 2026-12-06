import { Route, Routes } from 'react-router-dom';
import Layout from './components/Layout.jsx';
import Dashboard from './pages/Dashboard.jsx';
import Placeholder from './pages/Placeholder.jsx';

// Разделы приложения: на следующих этапах вместо заглушек появятся страницы.
export default function App() {
  return (
    <Routes>
      <Route element={<Layout />}>
        <Route path="/" element={<Dashboard />} />
        <Route path="/tables" element={<Placeholder title="Таблицы" />} />
        <Route path="/queries" element={<Placeholder title="SQL-запросы" />} />
        <Route path="/jobs" element={<Placeholder title="Задания" />} />
        <Route path="/sync" element={<Placeholder title="Синхронизации" />} />
        <Route path="/logs" element={<Placeholder title="Журналы" />} />
        <Route path="*" element={<Placeholder title="Страница не найдена" />} />
      </Route>
    </Routes>
  );
}
