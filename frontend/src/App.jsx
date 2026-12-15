import { Navigate, Route, Routes, useLocation } from 'react-router-dom';
import Layout from './components/Layout.jsx';
import CreateTable from './pages/CreateTable.jsx';
import CrossSync from './pages/CrossSync.jsx';
import Dashboard from './pages/Dashboard.jsx';
import DriverWrite from './pages/DriverWrite.jsx';
import FileBridge from './pages/FileBridge.jsx';
import FileConverter from './pages/FileConverter.jsx';
import FileArchive from './pages/FileArchive.jsx';
import SpecArchive from './pages/SpecArchive.jsx';
import PsiArchive from './pages/PsiArchive.jsx';
import QccViewer from './pages/QccViewer.jsx';
import Files from './pages/Files.jsx';
import FileSourcesView from './pages/FileSourcesView.jsx';
import HttpFiles from './pages/HttpFiles.jsx';
import Jobs from './pages/Jobs.jsx';
import Login from './pages/Login.jsx';
import Logs from './pages/Logs.jsx';
import MeasurementFiles from './pages/MeasurementFiles.jsx';
import Placeholder from './pages/Placeholder.jsx';
import Queries from './pages/Queries.jsx';
import Resources from './pages/Resources.jsx';
import Settings from './pages/Settings.jsx';
import SyncLogs from './pages/SyncLogs.jsx';
import Syncs from './pages/Syncs.jsx';
import Tables from './pages/Tables.jsx';
import { AuthProvider, useAuth } from './state/auth.jsx';
import { ThemeProvider } from './state/theme.jsx';

// Защита страниц: без сессии - редирект на страницу входа (P8.2).
// Исходный путь сохраняется, чтобы вернуть пользователя после входа.
function RequireAuth({ children }) {
  const { user, ready } = useAuth();
  const location = useLocation();
  if (!ready) {
    return <div className="p-4 text-muted">Проверка сессии...</div>;
  }
  if (!user) {
    return <Navigate to="/login" replace state={{ from: location.pathname }} />;
  }
  return children;
}

export default function App() {
  return (
    <ThemeProvider>
      <AuthProvider>
        <Routes>
          <Route path="/login" element={<Login />} />
          <Route
            element={
              <RequireAuth>
                <Layout />
              </RequireAuth>
            }
          >
                <Route path="/" element={<Dashboard />} />
                <Route path="/tables" element={<Tables />} />
                <Route path="/create-table" element={<CreateTable />} />
                <Route path="/queries" element={<Queries />} />
            <Route path="/files" element={<Files />} />
            <Route path="/measure-files" element={<MeasurementFiles />} />
            <Route path="/http-files" element={<HttpFiles />} />
            <Route path="/file-archive" element={<FileArchive />} />
            <Route path="/spec-archive" element={<SpecArchive />} />
            <Route path="/psi-archive" element={<PsiArchive />} />
            <Route path="/file-sources" element={<FileSourcesView />} />
            <Route path="/file-bridge" element={<FileBridge />} />
            <Route path="/file-convert" element={<FileConverter />} />
            <Route path="/qcc-viewer" element={<QccViewer />} />
            <Route path="/driver-write" element={<DriverWrite />} />
            <Route path="/jobs" element={<Jobs />} />
            <Route path="/sync" element={<Syncs />} />
            <Route path="/sync-logs" element={<SyncLogs />} />
            <Route path="/cross-sync" element={<CrossSync />} />
            <Route path="/logs" element={<Logs />} />
            <Route path="/resources" element={<Resources />} />
            <Route path="/settings" element={<Settings />} />
            <Route path="*" element={<Placeholder title="Страница не найдена" />} />
          </Route>
        </Routes>
      </AuthProvider>
    </ThemeProvider>
  );
}
