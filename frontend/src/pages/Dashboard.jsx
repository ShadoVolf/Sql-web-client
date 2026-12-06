import { useEffect, useState } from 'react';
import { api } from '../api/client.js';

// Дашборд-заглушка: пока показывает ответ сервера.
export default function Dashboard() {
  const [info, setInfo] = useState(null);
  const [error, setError] = useState(null);

  useEffect(() => {
    api
      .get('/')
      .then((response) => setInfo(response.data))
      .catch((err) => setError(err.message || 'Сервер недоступен'));
  }, []);

  if (error) return <div className="alert alert-warning">Сервер недоступен: {error}</div>;
  if (!info) return <div className="text-muted">Загрузка...</div>;
  return (
    <div>
      <h1 className="h4">Дашборд</h1>
      <p className="text-muted">
        Сервер отвечает: {info.app} версии {info.version}, статус {info.status}.
      </p>
    </div>
  );
}
