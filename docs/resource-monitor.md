# Монитор ресурсов сервера (Этап 12)

Страница «Монитор ресурсов» (`/resources`) повторяет монитор RoketBot
(bot_manager.py: collect_system_sample / system_snapshot): CPU, память,
диск и процесс сервера с кольцевой историей для графиков.

## Что собирается

Каждая выборка (services/resource_monitor.py):

- `cpu_percent` - загрузка CPU системы;
- `memory_percent`, `memory_used_mb`, `memory_total_mb` - память системы;
- `process_cpu_percent`, `process_rss_mb`, `process_threads` - процесс
  сервера Sql-web-client;
- `disk_percent`, `disk_free_gb`, `disk_total_gb` - диск рабочей директории;
- `process_io_read_mb`, `process_io_write_mb` - ввод-вывод процесса (psutil);
- `ts` - отметка времени (UTC).

Снимок `GET /api/system/resources` возвращает `current` (текущая точка),
`history` (последние точки) и `host` (hostname, платформа, архитектура,
число ядер, load average, версия Python, аптайм сервера, наличие psutil).

## psutil опционален

Как и в RoketBot, psutil подключается по возможности (requirements.txt);
при его отсутствии используется фоллбек: `os.getloadavg()` для CPU и
`/proc/meminfo` для памяти (Linux). На Windows без psutil часть метрик
возвращает нули - приложение продолжает работать.

## Настройки

config.ini, раздел `[resource_monitor]` (см. backend/config.ini.example):

| Ключ | По умолчанию | Описание |
| --- | --- | --- |
| `resource_monitor_enabled` | `true` | включить фоновый сбор |
| `resource_monitor_interval_seconds` | `5` | интервал выборок |
| `resource_monitor_history_points` | `300` | глубина истории (точек) |

## Веб-интерфейс

- текущие значения - четыре индикатора (CPU, память, диск, процесс);
- графики истории (SVG, без внешних библиотек): CPU системы, память,
  CPU процесса - последние 120 точек;
- информация о хосте и аптайм;
- обновление каждые 3 с (переключатель «Обновление») + кнопка «Обновить».

История собирается фоновым потоком каждого воркера gunicorn независимо
и хранится в памяти; перезапуск воркера обнуляет историю (текущая точка
появится сразу).
