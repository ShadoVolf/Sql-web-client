"""Настройка журналирования сервера."""

import logging
import sys

from app.core.config import get_settings


class AccessParserNoiseFilter(logging.Filter):
    """Фильтр некритичного шума библиотеки access-parser (mdb_adapter).

    access_parser пишет на свой logger ERROR для ситуаций, которые не
    влияют на чтение данных, и повторяет одну и ту же строку по многу раз
    на файл (в журнале сервера это выглядело как поток «ERROR access_parser:
    Error while parsing MSysObjects table chunk», воспринимаемый как поломка
    базы, хотя данные таблиц парсятся нормально):

    - "Error while parsing MSysObjects table chunk." - в parse_lvprop() не
      разобрался кусок доп. метаданных LvProp (форматы колонок и подобное);
      библиотека сама пропускает такой кусок (continue) и продолжает разбор,
      пишется на каждый плохой кусок;
    - "Unknown database version N Trying to parse database as version 3" -
      jet_version 0 это Jet 3 (Access 97): VERSION_3 = 0x00, поэтому
      «Unknown version 0 ... as version 3» - штатный разбор старой базы.

    Первое вхождение понижается до WARNING с пояснением, повторы
    подавляются (каждый 25-й печатается со счетчиком повторов). Строка
    INFO "DataBase version 0" снабжается расшифровкой (Jet 3 / Access 97),
    чтобы version 0 не читалась как «база не распознана». Прочие записи
    access_parser проходят без изменений.
    """

    # Сообщения access_parser, которые не являются ошибкой чтения данных.
    _EXPLANATIONS = {
        "Error while parsing MSysObjects table chunk.":
            "некритично: пропущен кусок доп. метаданных LvProp, "
            "данные таблиц читаются",
    }
    _UNKNOWN_VERSION_PREFIX = "Unknown database version"
    _REPEAT_EVERY = 25

    def __init__(self) -> None:
        super().__init__()
        self._counts: dict[str, int] = {}

    def filter(self, record: logging.LogRecord) -> bool:
        if record.name != "access_parser":
            return True
        message = record.getMessage()
        if message == "DataBase version 0":
            # jet_version 0 = Jet 3 (Access 97), VERSION_3 в access_parser.
            record.msg = "DataBase version 0 (Jet 3 / Access 97)"
            record.args = None
            return True
        explanation = self._EXPLANATIONS.get(message)
        is_unknown_version = message.startswith(self._UNKNOWN_VERSION_PREFIX)
        if explanation is None and not is_unknown_version:
            return True
        count = self._counts.get(message, 0) + 1
        self._counts[message] = count
        if count > 1 and count % self._REPEAT_EVERY != 0:
            return False  # повтор уже напечатанного - подавить
        if record.levelno >= logging.ERROR:
            record.levelno = logging.WARNING
            record.levelname = "WARNING"
        if explanation is None:
            explanation = (
                "некритично: jet_version 0 - это Jet 3 (Access 97), "
                "база разбирается как версия 3"
            )
        if count > 1:
            explanation += f" [повторов подавлено: {count - 1}]"
        record.msg = message + f" ({explanation})"
        record.args = None
        return True


def setup_logging() -> None:
    """Единый формат логов в stdout для gunicorn и разработки."""
    settings = get_settings()
    level = getattr(logging, settings.log_level.upper(), logging.INFO)
    handler = logging.StreamHandler(sys.stdout)
    handler.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(name)s: %(message)s"))
    root = logging.getLogger()
    root.handlers = [handler]
    root.setLevel(level)
    # Шум access_parser (mdb_adapter) глушится на уровне logger'а - записи
    # проходят через корневой handler без изменений, но некритичные
    # повторяющиеся ERROR не засоряют журнал (см. AccessParserNoiseFilter).
    access_parser_logger = logging.getLogger("access_parser")
    if not any(isinstance(f, AccessParserNoiseFilter) for f in access_parser_logger.filters):
        access_parser_logger.addFilter(AccessParserNoiseFilter())
