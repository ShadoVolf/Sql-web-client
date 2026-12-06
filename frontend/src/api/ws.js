// WebSocket-клиент с автоматическим переподключением.
//
// Клиент при обрыве соединения автоматически переподключается
// с нарастающей задержкой (экспоненциальная задержка с ограничением).

const RECONNECT_BASE_MS = 1000; // начальная задержка
const RECONNECT_MAX_MS = 30000; // потолок задержки

class Connection {
  constructor() {
    this.url = this.#buildUrl();
    this.socket = null;
    this.attempt = 0;
    this.timer = null;
    this.listeners = new Set();
  }

  #buildUrl() {
    const proto = window.location.protocol === 'https:' ? 'wss:' : 'ws:';
    return proto + '//' + window.location.host + '/ws/events';
  }

  isConnected() {
    return this.socket !== null && this.socket.readyState === WebSocket.OPEN;
  }

  #notify() {
    const online = this.isConnected();
    this.listeners.forEach((listener) => listener(online));
  }

  connect() {
    if (this.socket) {
      this.socket.onclose = null;
      this.socket.close();
    }
    this.socket = new WebSocket(this.url);
    this.#notify();

    this.socket.onopen = () => {
      this.attempt = 0;
      this.#notify();
    };

    this.socket.onclose = () => {
      this.#notify();
      this.#scheduleReconnect();
    };

    this.socket.onerror = () => {
      this.socket.close();
    };
  }

  #scheduleReconnect() {
    if (this.timer) return;
    const delay = Math.min(RECONNECT_BASE_MS * 2 ** this.attempt, RECONNECT_MAX_MS);
    this.attempt += 1;
    this.timer = setTimeout(() => {
      this.timer = null;
      this.connect();
    }, delay);
  }

  subscribe(listener) {
    this.listeners.add(listener);
    listener(this.isConnected());
    if (!this.socket) this.connect();
    return () => this.listeners.delete(listener);
  }
}

export const connection = new Connection();
