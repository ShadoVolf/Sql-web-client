"""Настройка журналирования сервера."""

import logging
import sys

from app.core.config import get_settings


def setup_logging() -> None:
    """Единый формат логов в stdout для gunicorn и разработки."""
    settings = get_settings()
    level = getattr(logging, settings.log_level.upper(), logging.INFO)
    handler = logging.StreamHandler(sys.stdout)
    handler.setFormatter(
        logging.Formatter("%(asctime)s %(levelname)s %(name)s: %(message)s")
    )
    root = logging.getLogger()
    root.handlers = [handler]
    root.setLevel(level)
