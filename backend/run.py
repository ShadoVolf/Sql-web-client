"""Запуск сервера Sql-web-client без параметров командной строки (P5.12).

python run.py (или exe, собранный PyInstaller): все настройки читаются из
config.ini в директории исполняемого файла; при первом запуске файл создается
со значениями по умолчанию. Веб-сервер - только Python: uvicorn обслуживает
и REST API, и собранную статику фронтенда.
"""

from __future__ import annotations

import uvicorn

from app.core.config import ensure_default_config_ini, get_settings


def main() -> None:
    """Старт сервера: настройки из config.ini, без аргументов командной строки."""
    ini_path = ensure_default_config_ini()
    settings = get_settings()
    print(f"Настройки: {ini_path}")
    print(f"Веб-интерфейс: http://{settings.host}:{settings.port}")
    uvicorn.run(
        "app.main:app",
        host=settings.host,
        port=settings.port,
        log_level=settings.log_level.lower(),
    )


if __name__ == "__main__":
    main()
