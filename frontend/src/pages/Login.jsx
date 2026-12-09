import { useState } from 'react';
import { useLocation, useNavigate } from 'react-router-dom';

import { useAuth } from '../state/auth.jsx';

// Страница входа: логин и пароль, редирект на исходную страницу (P8.1, P8.2).
export default function Login() {
  const { login } = useAuth();
  const navigate = useNavigate();
  const location = useLocation();
  const from = (location.state && location.state.from) || '/';

  const [loginValue, setLoginValue] = useState('');
  const [password, setPassword] = useState('');
  const [error, setError] = useState(null);
  const [busy, setBusy] = useState(false);

  async function submit(event) {
    event.preventDefault();
    setBusy(true);
    setError(null);
    try {
      await login(loginValue.trim(), password);
      navigate(from, { replace: true });
    } catch (err) {
      setError((err && (err.message || err.code)) || 'Не удалось войти');
    } finally {
      setBusy(false);
    }
  }

  return (
    <div className="d-flex align-items-center justify-content-center vh-100 bg-body-secondary">
      <div className="card shadow-sm" style={{ width: 380, maxWidth: '92vw' }}>
        <div className="card-body">
          <h1 className="h4 card-title mb-1">Sql-web-client</h1>
          <p className="text-muted mb-4">Вход в систему</p>
          <form onSubmit={submit}>
            <div className="mb-3">
              <label className="form-label" htmlFor="login-input">
                Логин
              </label>
              <input
                id="login-input"
                className="form-control"
                autoComplete="username"
                autoFocus
                value={loginValue}
                onChange={(e) => setLoginValue(e.target.value)}
                required
              />
            </div>
            <div className="mb-3">
              <label className="form-label" htmlFor="password-input">
                Пароль
              </label>
              <input
                id="password-input"
                type="password"
                className="form-control"
                autoComplete="current-password"
                value={password}
                onChange={(e) => setPassword(e.target.value)}
                required
              />
            </div>
            {error && <div className="alert alert-danger py-2 mb-3">{error}</div>}
            <button type="submit" className="btn btn-primary w-100" disabled={busy}>
              {busy ? 'Вход...' : 'Войти'}
            </button>
          </form>
        </div>
      </div>
    </div>
  );
}
