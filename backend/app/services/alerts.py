"""Отправка сообщений об ошибках в Rocket.Chat по типам (Этап 12).

Реализация повторяет проверенную схему из P_Mail_Server_console
(mail_server/alerts.py): fire-and-forget отправка из фоновой очереди,
никогда не блокирует основной поток и никогда не поднимает исключение
наверх - сбой доставки считается наблюдаемой статистикой, а не аварией
приложения.

Два режима доставки:
- ``webhook``: Incoming Webhook Rocket.Chat - POST JSON ``{"text": ...}``
  на URL вида https://<host>/hooks/<token>/...; уровень и тип ошибки
  оформляются префиксом эмодзи и приставкой источника;
- ``alert_server``: alert-сервер RoketBot - POST ``{"level", "source",
  "text"}`` с необязательным заголовком ``X-Alert-Token``; бот сам
  переотправляет сообщение в канал Rocket.Chat.

Фильтрация «по типам»:
- level: info/warning/error/critical; порог min_level отсекает менее
  значимые события;
- категория (тип источника ошибки): sync, cross_sync, job, query,
  connection, system и т.п.; параметр categories задает список
  разрешенных категорий или 'all'.

Защита от потока: дедупликация одинаковых сообщений (dedup_seconds) и
лимит частоты (rate_limit_per_minute). Интеграция отключается в
настройках (alerts.enabled=false по умолчанию) - раздел «Rocket.Chat»
на странице «Настройки».
"""

from __future__ import annotations

import json
import logging
import queue
import threading
import time
import urllib.error
import urllib.request
from collections import deque
from typing import Any
from urllib.parse import urlparse

logger = logging.getLogger(__name__)

#: уровень события -> ранг для порога min_level
LEVEL_RANK: dict[str, int] = {"info": 0, "warning": 1, "error": 2, "critical": 3}

#: иконка уровня для текста сообщения в чате
LEVEL_EMOJI: dict[str, str] = {
    "info": ":information_source:",
    "warning": ":warning:",
    "error": ":x:",
    "critical": ":rotating_light:",
}

MAX_TEXT = 3500
MAX_QUEUE = 500
DEFAULT_CATEGORIES = ("all",)


class AlertSettings:
    """Снимок настроек интеграции (из app_settings + config.ini)."""

    def __init__(self, values: dict[str, str]) -> None:
        self.enabled = str(values.get("alerts.enabled", "false")).strip().lower() in (
            "1",
            "true",
            "yes",
            "on",
        )
        self.mode = str(values.get("alerts.mode", "webhook")).strip().lower()
        if self.mode not in ("webhook", "alert_server"):
            self.mode = "webhook"
        self.url = str(values.get("alerts.url", "")).strip()
        self.token = str(values.get("alerts.token", "")).strip()
        self.source = str(values.get("alerts.source", "")).strip() or "sql-web-client"
        self.min_level = str(values.get("alerts.min_level", "error")).strip().lower()
        if self.min_level not in LEVEL_RANK:
            self.min_level = "error"
        raw_categories = str(values.get("alerts.categories", "all")).strip()
        self.categories: tuple[str, ...] = (
            tuple(part.strip().lower() for part in raw_categories.split(",") if part.strip())
            or DEFAULT_CATEGORIES
        )
        self.channel = str(values.get("alerts.channel", "")).strip()
        try:
            self.dedup_seconds = max(0.0, float(values.get("alerts.dedup_seconds", 60) or 0))
        except (TypeError, ValueError):
            self.dedup_seconds = 60.0
        try:
            self.rate_limit_per_minute = max(
                0, int(float(values.get("alerts.rate_limit_per_minute", 30) or 0))
            )
        except (TypeError, ValueError):
            self.rate_limit_per_minute = 30
        try:
            self.timeout_seconds = max(1.0, float(values.get("alerts.timeout_seconds", 5) or 5))
        except (TypeError, ValueError):
            self.timeout_seconds = 5.0
        try:
            self.retries = max(0, int(float(values.get("alerts.retries", 2) or 0)))
        except (TypeError, ValueError):
            self.retries = 2

    def as_dict(self) -> dict[str, Any]:
        return {
            "enabled": self.enabled,
            "mode": self.mode,
            "url": self.url,
            "token_set": bool(self.token),
            "source": self.source,
            "min_level": self.min_level,
            "categories": ",".join(self.categories),
            "channel": self.channel,
            "dedup_seconds": self.dedup_seconds,
            "rate_limit_per_minute": self.rate_limit_per_minute,
            "timeout_seconds": self.timeout_seconds,
            "retries": self.retries,
        }


class AlertDeliveryError(RuntimeError):
    """Ошибка доставки с человекочитаемой причиной и подсказкой."""

    def __init__(self, message: str, hint: str = "") -> None:
        super().__init__(message)
        self.hint = hint


def check_server_availability(
    url: str,
    *,
    mode: str = "webhook",
    timeout: float = 5.0,
    token: str = "",
) -> dict[str, Any]:
    """Проверка доступности сервера чата (задача 9, «Проверить доступность»).

    Отправляет GET на адрес вебхука / alert-сервера и смотрит, ответил ли
    хост. Доступность = любой HTTP-ответ (включая 4xx/5xx): GET на адрес
    вебхука Rocket.Chat обычно отвечает 405/404 - это значит, что сервер
    жив и слушает указанный порт. Недоступность = ошибка соединения
    (DNS, отказ, таймаут). Сообщение в чат при этом не отправляется.
    """
    checked_url = str(url or "").strip()
    base: dict[str, Any] = {
        "ok": False,
        "reachable": False,
        "status": None,
        "latency_ms": None,
        "mode": mode,
    }
    if not checked_url:
        return {
            **base,
            "error": "URL не задан",
            "hint": "укажите URL сервера чата в настройках",
        }
    parsed = urlparse(checked_url)
    if parsed.scheme not in ("http", "https") or not parsed.netloc:
        return {
            **base,
            "error": f"Некорректный URL: {checked_url}",
            "hint": "URL должен начинаться с http:// или https:// и содержать хост",
        }
    headers = {"User-Agent": "sql-web-client/availability-check"}
    # alert-сервер RoketBot может отвечать только с X-Alert-Token
    clean_token = str(token or "").strip()
    if mode == "alert_server" and clean_token and clean_token.isascii() and clean_token != "******":
        headers["X-Alert-Token"] = clean_token
    request = urllib.request.Request(checked_url, headers=headers, method="GET")
    started = time.perf_counter()
    try:
        with urllib.request.urlopen(request, timeout=max(1.0, timeout)) as response:
            try:
                response.read(256)
            except Exception:  # noqa: BLE001 - тело ответа не важно
                pass
            status = int(getattr(response, "status", None) or 200)
    except urllib.error.HTTPError as exc:
        # HTTP-ответ есть - сервер доступен (например, GET не поддерживается)
        status = int(exc.code)
        try:
            exc.read(256)
        except Exception:  # noqa: BLE001 - тело ответа не важно
            pass
    except urllib.error.URLError as exc:
        reason = exc.reason
        if isinstance(reason, TimeoutError):
            return {
                **base,
                "error": f"Сервер не ответил за {timeout:g} с",
                "hint": "проверьте загрузку хоста или увеличьте таймаут в настройках",
            }
        return {
            **base,
            "error": f"Сервер недоступен (соединение не установлено): {reason}",
            "hint": "проверьте адрес и доступность хоста с сервера Sql-web-client",
        }
    except TimeoutError:
        return {
            **base,
            "error": f"Сервер не ответил за {timeout:g} с",
            "hint": "проверьте загрузку хоста или увеличьте таймаут в настройках",
        }
    latency_ms = int((time.perf_counter() - started) * 1000)
    return {
        **base,
        "ok": True,
        "reachable": True,
        "status": status,
        "latency_ms": latency_ms,
        "detail": f"Сервер ответил HTTP {status} за {latency_ms} мс",
    }


class AlertClient:
    """Потокобезопасный fire-and-forget отправитель в Rocket.Chat."""

    def __init__(self, settings: AlertSettings | None = None) -> None:
        self._lock = threading.Lock()
        self._settings = settings or AlertSettings({})
        self._queue: queue.Queue[tuple[str, str, str, str] | None] = queue.Queue(maxsize=MAX_QUEUE)
        self._thread: threading.Thread | None = None
        self._stop_event = threading.Event()
        self._dedup: dict[tuple[str, str], float] = {}
        self._rate: deque[float] = deque()
        self._last_drop_warn = 0.0
        # Счетчики для диагностики (GET /api/alerts/stats)
        self.sent = 0
        self.failed = 0
        self.dropped = 0
        self.suppressed = 0

    # ------------------------------------------------------------ настройки

    def reload(self, settings: AlertSettings) -> None:
        """Подменяет настройки на лету (сохранение формы в веб-интерфейсе)."""
        with self._lock:
            self._settings = settings

    @property
    def settings(self) -> AlertSettings:
        with self._lock:
            return self._settings

    # ------------------------------------------------------------ отправка

    def send(
        self,
        level: str,
        text: str,
        *,
        category: str = "system",
        dedup: bool = True,
    ) -> bool:
        """Ставит сообщение в очередь доставки; True - принято к отправке.

        Никогда не поднимает исключений и не блокирует надолго: очередь
        ограничена, переполнение считается отброшенным сообщением.
        """
        s = self.settings
        if not s.enabled:
            return False
        level = str(level or "info").lower()
        if level not in LEVEL_RANK:
            level = "info"
        category = str(category or "system").lower()
        if s.categories != ("all",) and category not in s.categories:
            return False
        if LEVEL_RANK[level] < LEVEL_RANK[s.min_level]:
            return False
        body = str(text or "").strip()
        if not body:
            return False
        if len(body) > MAX_TEXT:
            body = body[:MAX_TEXT] + " ... (текст обрезан)"
        now = time.monotonic()
        with self._lock:
            if dedup and s.dedup_seconds > 0:
                key = (level, category, body)
                last = self._dedup.get(key)
                if last is not None and now - last < s.dedup_seconds:
                    self.suppressed += 1
                    return False
                self._dedup[key] = now
                self._prune_dedup(now, s.dedup_seconds)
            if s.rate_limit_per_minute > 0:
                while self._rate and now - self._rate[0] >= 60.0:
                    self._rate.popleft()
                if len(self._rate) >= s.rate_limit_per_minute:
                    self.dropped += 1
                    self._warn_rate_limited()
                    return False
                self._rate.append(now)
            try:
                self._queue.put_nowait((level, category, s.source, body))
            except queue.Full:
                self.dropped += 1
                self._warn_queue_full()
                return False
        self._ensure_thread()
        return True

    def notify_error(
        self,
        category: str,
        message: str,
        *,
        level: str = "error",
        context: dict[str, Any] | None = None,
    ) -> bool:
        """Сообщение об ошибке по типу (категории) с контекстом.

        Вызывается из журналирования ошибок (audit.log_error) и из движков
        синхронизации; категория - тип источника ошибки (sync, cross_sync,
        job, query, connection, system).
        """
        body = str(message or "").strip()
        if context:
            try:
                ctx_text = json.dumps(context, ensure_ascii=False, default=str)
            except (TypeError, ValueError):
                ctx_text = str(context)
            body = f"{body}\nконтекст: {ctx_text[:400]}"
        return self.send(level, body, category=category)

    def stats(self) -> dict[str, Any]:
        """Счетчики доставки для диагностики."""
        s = self.settings
        return {
            **s.as_dict(),
            "sent": self.sent,
            "failed": self.failed,
            "dropped": self.dropped,
            "suppressed": self.suppressed,
            "queued": self._queue.qsize(),
            "thread_alive": bool(self._thread and self._thread.is_alive()),
        }

    # ------------------------------------------------------------ доставка

    def _ensure_thread(self) -> None:
        """Запускает поток-отправитель при первом сообщении."""
        with self._lock:
            if self._thread is not None and self._thread.is_alive():
                return
            self._stop_event.clear()
            self._thread = threading.Thread(
                target=self._sender_loop, name="alert-sender", daemon=True
            )
            self._thread.start()

    def stop(self) -> None:
        """Останавливает поток; накопленные сообщения доставляются best-effort."""
        self._stop_event.set()
        self._queue.put(None)
        thread = self._thread
        if thread is not None and thread.is_alive():
            thread.join(timeout=5.0)

    def _sender_loop(self) -> None:
        while True:
            try:
                item = self._queue.get(timeout=0.5)
            except queue.Empty:
                continue
            if item is None:
                break
            try:
                self._deliver(item)
            except Exception:  # noqa: BLE001 - сбой доставки не должен ронять поток
                logger.exception("Необработанная ошибка доставки alert-сообщения")

    def _deliver(self, item: tuple[str, str, str, str]) -> None:
        level, category, source, body = item
        s = self.settings
        attempts = 1 + max(0, s.retries)
        last_exc: Exception | None = None
        for attempt in range(attempts):
            if self._stop_event.is_set():
                return
            try:
                self._post(level, category, source, body)
                self.sent += 1
                return
            except AlertDeliveryError as exc:
                last_exc = exc
                logger.warning(
                    "Rocket.Chat: доставка не удалась (попытка %s/%s): %s; подсказка: %s",
                    attempt + 1,
                    attempts,
                    exc,
                    exc.hint or "-",
                )
                if attempt < attempts - 1:
                    time.sleep(min(0.5 * (2**attempt), 5.0))
            except Exception as exc:  # noqa: BLE001
                last_exc = exc
                if attempt < attempts - 1:
                    time.sleep(min(0.5 * (2**attempt), 5.0))
        self.failed += 1
        logger.error(
            "Rocket.Chat: сообщение не доставлено после %s попыток (%s): %s",
            attempts,
            last_exc,
            body[:120],
        )

    def _format_text(self, level: str, category: str, source: str, body: str) -> str:
        emoji = LEVEL_EMOJI.get(level, "")
        prefix = f"{emoji} [{level.upper()}] {source}/{category}: "
        return prefix + body

    def _post(self, level: str, category: str, source: str, body: str) -> None:
        """Один HTTP POST; любая ошибка -> AlertDeliveryError с причиной."""
        s = self.settings
        if not s.url:
            raise AlertDeliveryError(
                "alerts.url не задан",
                hint="укажите URL Incoming Webhook Rocket.Chat (.../hooks/<token>) "
                "или адрес alert-сервера RoketBot (.../alert) в настройках",
            )
        if s.mode == "webhook":
            payload: dict[str, Any] = {"text": self._format_text(level, category, source, body)}
            if s.channel:
                payload["channel"] = s.channel
            headers = {"Content-Type": "application/json"}
        else:
            payload = {"level": level, "source": f"{source}/{category}", "text": body}
            headers = {"Content-Type": "application/json"}
            if s.token:
                if not s.token.isascii():
                    raise AlertDeliveryError(
                        "alerts.token содержит не-ASCII символы",
                        hint="токен HTTP-заголовка X-Alert-Token должен быть латиницей/цифрами",
                    )
                headers["X-Alert-Token"] = s.token
        data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        request = urllib.request.Request(s.url, data=data, headers=headers, method="POST")
        try:
            with urllib.request.urlopen(request, timeout=s.timeout_seconds) as response:
                response.read()
        except urllib.error.HTTPError as exc:
            detail = ""
            try:
                parsed = json.loads(exc.read().decode("utf-8", "replace"))
                if isinstance(parsed, dict):
                    detail = str(parsed.get("error") or parsed.get("message") or "")
            except Exception:  # noqa: BLE001
                detail = ""
            raise self._http_error(exc.code, detail) from exc
        except urllib.error.URLError as exc:
            raise AlertDeliveryError(
                f"Rocket.Chat недоступен (соединение не установлено): {exc.reason}",
                hint="проверьте alerts.url и доступность хоста с сервера Sql-web-client",
            ) from exc
        except TimeoutError as exc:
            raise AlertDeliveryError(
                f"Rocket.Chat не ответил за {s.timeout_seconds} с",
                hint="увеличьте alerts.timeout_seconds или проверьте загрузку хоста",
            ) from exc

    def _http_error(self, status: int, detail: str) -> AlertDeliveryError:
        detail = detail or "текст ошибки в ответе отсутствует"
        if status in (401, 403):
            return AlertDeliveryError(
                f"Rocket.Chat отклонил токен (HTTP {status}): {detail}",
                hint="сравните alerts.token с токеном вебхука (в URL webhook-режима "
                "токен уже входит в адрес) или с ALERT_HTTP_TOKEN в .env RoketBot",
            )
        if status == 404:
            return AlertDeliveryError(
                f"Rocket.Chat вернул HTTP 404 (путь не найден): {detail}",
                hint="проверьте alerts.url: webhook-режим - .../hooks/<token>, "
                "alert-сервер - http://<хост>:8085/alert",
            )
        if 400 <= status < 500:
            return AlertDeliveryError(
                f"Rocket.Chat отклонил запрос (HTTP {status}): {detail}",
                hint="проверьте alerts.url, alerts.channel и alerts.token",
            )
        return AlertDeliveryError(
            f"Rocket.Chat принял запрос, но не смог доставить сообщение (HTTP {status}): {detail}",
            hint="проверьте, что канал существует и бот имеет права на запись",
        )

    def send_test(self, level: str = "info") -> dict[str, Any]:
        """Синхронный тест доставки для кнопки «Проверить» в настройках.

        Обходит очередь, дедупликацию и лимит частоты, чтобы оператор сразу
        увидел результат и причину сбоя.
        """
        s = self.settings
        if not s.enabled:
            return {
                "ok": False,
                "error": "Интеграция отключена (alerts.enabled=false)",
                "hint": "включите галочку «Отправлять уведомления в Rocket.Chat» и сохраните",
            }
        body = "Тестовое сообщение Sql-web-client: интеграция с Rocket.Chat работает."
        try:
            self._post(level, "test", s.source, body)
            self.sent += 1
            return {"ok": True, "detail": f"Сообщение отправлено в Rocket.Chat ({s.mode})"}
        except AlertDeliveryError as exc:
            self.failed += 1
            result = {"ok": False, "error": str(exc)}
            if exc.hint:
                result["hint"] = exc.hint
            return result
        except Exception as exc:  # noqa: BLE001
            self.failed += 1
            return {"ok": False, "error": f"{type(exc).__name__}: {exc}"}

    # ------------------------------------------------------------ служебное

    def _prune_dedup(self, now: float, window: float) -> None:
        """Чистит устаревшие ключи дедупликации; вызывается с удержанным локом."""
        if len(self._dedup) < 256:
            stale = [k for k, ts in self._dedup.items() if now - ts >= window]
            for key in stale:
                self._dedup.pop(key, None)
        else:
            self._dedup.clear()

    def _warn_rate_limited(self) -> None:
        now = time.monotonic()
        if now - self._last_drop_warn >= 60.0:
            self._last_drop_warn = now
            logger.warning("Rocket.Chat: превышен лимит отправки, сообщения отбрасываются")

    def _warn_queue_full(self) -> None:
        now = time.monotonic()
        if now - self._last_drop_warn >= 60.0:
            self._last_drop_warn = now
            logger.warning("Rocket.Chat: очередь переполнена, сообщения отбрасываются")


# Единственный клиент процесса (воркера gunicorn); настройки перечитываются
# при каждом сохранении формы и могут обновляться между доставками.
ALERT_CLIENT = AlertClient()
