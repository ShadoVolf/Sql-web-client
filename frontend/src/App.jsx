import { Route, Routes } from 'react-router-dom';
import Layout from './components/Layout.jsx';
import Dashboard from './pages/Dashboard.jsx';
import Files from './pages/Files.jsx';
import Jobs from './pages/Jobs.jsx';
import Logs from './pages/Logs.jsx';
import Placeholder from './pages/Placeholder.jsx';
import Queries from './pages/Queries.jsx';
import Syncs from './pages/Syncs.jsx';
import Tables from './pages/Tables.jsx';

export default function App() {
  return (
    <Routes>
      <Route element={<Layout />}>
        <Route path="/" element={<Dashboard />} />
        <Route path="/tables" element={<Tables />} />
        <Route path="/queries" element={<Queries />} />
        <Route path="/files" element={<Files />} />
        <Route path="/jobs" element={<Jobs />} />
        <Route path="/sync" element={<Syncs />} />
        <Route path="/logs" element={<Logs />} />
        <Route path="*" element={<Placeholder title="Страница не найдена" />} />
      </Route>
    </Routes>
  );
}
