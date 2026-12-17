"""Тесты фильтра шума access_parser в журнале (app/core/logging.py).

Библиотека access-parser пишет ERROR для некритичных ситуаций метаданных
(куски LvProp, unknown jet_version) и повторяет их по многу раз на файл.
Фильтр понижает первое вхождение до WARNING с пояснением, подавляет повторы
и расшифровывает "DataBase version 0" (Jet 3 / Access 97); прочие записи
access_parser и чужие logger'ы проходят без изменений.
"""

from __future__ import annotations

import logging

from app.core.logging import AccessParserNoiseFilter, setup_logging


def make_record(message, level=logging.ERROR, name="access_parser"):
    """LogRecord как их создает access_parser (msg без аргументов)."""
    return logging.LogRecord(
        name=name,
        level=level,
        pathname="access_parser.py",
        lineno=1,
        msg=message,
        args=None,
        exc_info=None,
    )


def test_chunk_error_downgraded_and_explained():
    filt = AccessParserNoiseFilter()
    record = make_record("Error while parsing MSysObjects table chunk.")
    assert filt.filter(record) is True
    assert record.levelno == logging.WARNING
    assert record.levelname == "WARNING"
    text = record.getMessage()
    assert "LvProp" in text and "некритично" in text
    assert "Error while parsing MSysObjects table chunk." in text


def test_chunk_error_repeats_suppressed():
    filt = AccessParserNoiseFilter()
    first = make_record("Error while parsing MSysObjects table chunk.")
    assert filt.filter(first) is True
    for _ in range(10):
        repeat = make_record("Error while parsing MSysObjects table chunk.")
        assert filt.filter(repeat) is False
    # каждый 25-й повтор печатается со счетчиком подавленных (счетчик 25)
    passed = 0
    last = None
    for _ in range(20):
        record = make_record("Error while parsing MSysObjects table chunk.")
        if filt.filter(record):
            passed += 1
            last = record
    assert passed == 1  # из 20 повторов прошел только 25-й
    assert last is not None
    assert "повторов подавлено: 24" in last.getMessage()


def test_unknown_version_downgraded():
    filt = AccessParserNoiseFilter()
    record = make_record("Unknown database version 0 Trying to parse database as version 3")
    assert filt.filter(record) is True
    assert record.levelno == logging.WARNING
    assert "Jet 3 (Access 97)" in record.getMessage()


def test_database_version_zero_annotated():
    filt = AccessParserNoiseFilter()
    record = make_record("DataBase version 0", level=logging.INFO)
    assert filt.filter(record) is True
    assert record.levelno == logging.INFO
    assert record.getMessage() == "DataBase version 0 (Jet 3 / Access 97)"


def test_other_access_parser_records_pass_unchanged():
    filt = AccessParserNoiseFilter()
    record = make_record("Could not find table Foo in DataBase")
    assert filt.filter(record) is True
    assert record.levelno == logging.ERROR
    assert record.getMessage() == "Could not find table Foo in DataBase"


def test_other_loggers_untouched():
    filt = AccessParserNoiseFilter()
    record = make_record("Error while parsing MSysObjects table chunk.", name="app.db")
    assert filt.filter(record) is True
    assert record.levelno == logging.ERROR
    assert record.getMessage() == "Error while parsing MSysObjects table chunk."


def test_setup_logging_attaches_filter_once():
    logger = logging.getLogger("access_parser")
    # очистить возможные следы ранее выполненных тестов (порядок не важен)
    for stale in [f for f in logger.filters if isinstance(f, AccessParserNoiseFilter)]:
        logger.filters.remove(stale)
    setup_logging()
    setup_logging()
    noise_filters = [f for f in logger.filters if isinstance(f, AccessParserNoiseFilter)]
    assert len(noise_filters) == 1
    # прибраться, чтобы не влиял на другие тесты
    logger.filters.remove(noise_filters[0])
