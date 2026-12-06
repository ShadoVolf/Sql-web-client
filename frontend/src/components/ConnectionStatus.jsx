import { useEffect, useState } from 'react';
import { connection } from '../api/ws.js';

// Верхняя панель показывает состояние WebSocket-соединения.
export default function ConnectionStatus() {
  const [online, setOnline] = useState(connection.isConnected());

  useEffect(() => connection.subscribe(setOnline), []);

  return online ? (
    <span className="badge bg-success">На связи</span>
  ) : (
    <span className="badge bg-danger">Нет соединения</span>
  );
}
