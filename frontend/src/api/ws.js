// WebSocket-клиент с автоматическим переподключением.
//
// Клиент при обрыве соединения автоматически переподключается
// с нарастающей задержкой (экспоненциальная задержка с ограничением).
// subscribe отслеживает состояние соединения, subscribeMessages -
// события сервера (job_started, job_finished, server_status и другие, P5.9).
// Access-токен сессии передается параметром ?token=... (P8.1); при каждом
// подключении берется актуальный токен.

import { getAccessToken } from './tokens.js';

const RECONNECT_BASE_MS = 1000; // начальная задержка
const RECONNECT_MAX_MS = 30000; // потолок задержки

class Connection {
  constructor() {
    this.url = this.#buildUrl();
    this.socket = null;
    this.attempt = 0;
    this.timer = null;
    this.listeners = new Set();
    this.messageListeners = new Set();
  }

  #buildUrl() {
    const proto = window.location.protocol === 'https:' ? 'wss:' : 'ws:';
    let url = proto + '//' + window.location.host + '/ws/events';
    const token = getAccessToken();
    if (token) {
      url += '?token=' + encodeURIComponent(token);
    }
    return url;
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
    this.url = this.#buildUrl(); // актуальный токен при каждом подключении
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

    this.socket.onmessage = (event) => {
      let data = null;
      try {
        data = JSON.parse(event.data);
      } catch (err) {
        data = null;
      }
      if (data && typeof data === 'object') {
        this.messageListeners.forEach((listener) => listener(data));
      }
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

  // Подписка на события сервера: job_started, job_finished, server_status и другие (P5.9).
  subscribeMessages(listener) {
    this.messageListeners.add(listener);
    if (!this.socket) this.connect();
    return () => this.messageListeners.delete(listener);
  }
}

export const connection = new Connection();
