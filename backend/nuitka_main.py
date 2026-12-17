"""Точка входа для Nuitka-сборки (build_nuitka.cmd): run.py + регистрация clidriver Db2.

В standalone-сборке Nuitka, как и в exe PyInstaller, .pth-файлы пакета ibm_db
не выполняются (в обычном Python путь к clidriver/bin регистрирует
_ibm_db_register_dll.py из комплекта ibm_db через ibm_db_dll.pth). Регистрацию
повторяем здесь до старта приложения - аналог runtime hook pyi_rth_ibm_db.py:
без нее C-расширение ibm_db не находит зависимости (db2app64.dll и др.) и
`import ibm_db` падает с WinError 126. Каталог clidriver кладет в dist
build_nuitka.cmd (копия из пакета ibm_db в .venv-build).

Дальше логика идентична run.py: config.ini в директории исполняемого файла,
uvicorn без аргументов командной строки.
"""

from __future__ import annotations

import ctypes
import glob
import os
import sys


def _register_clidriver() -> None:
    """Добавить clidriver из каталога сборки в пути поиска DLL/библиотек."""
    # __file__ у главного модуля Nuitka может указывать и на каталог dist,
    # и на путь компиляции - проверяем оба кандидата, ищем фактический dist.
    candidates = [
        os.path.dirname(os.path.abspath(__file__)),
        os.path.dirname(os.path.abspath(sys.executable)),
    ]
    base = next(
        (c for c in candidates if os.path.isdir(os.path.join(c, "clidriver", "bin"))),
        None,
    )
    if base is None:
        return  # clidriver не собран - Db2 недоступен, остальные СУБД работают
    bin_dir = os.path.join(base, "clidriver", "bin")
    # Windows: зависимости ibm_db.cpXXX-win_amd64.pyd ищутся по PATH,
    # os.add_dll_directory - как в _ibm_db_register_dll.py из wheel.
    os.environ["PATH"] = bin_dir + os.pathsep + os.environ.get("PATH", "")
    if hasattr(os, "add_dll_directory"):
        try:
            os.add_dll_directory(bin_dir)
        except OSError:
            pass
    # Linux/macOS (не целевая платформа сборки, оставляем запас):
    # загрузка клиентской библиотеки Db2 с RTLD_GLOBAL, чтобы зависимости
    # .so разрешились из clidriver/lib.
    lib_dir = os.path.join(base, "clidriver", "lib")
    if os.path.isdir(lib_dir):
        os.environ["LD_LIBRARY_PATH"] = lib_dir + os.pathsep + os.environ.get(
            "LD_LIBRARY_PATH", ""
        )
        try:
            for lib in sorted(glob.glob(os.path.join(lib_dir, "libdb2.so*"))):
                ctypes.CDLL(lib, mode=ctypes.RTLD_GLOBAL)
                break
        except OSError:
            pass


_register_clidriver()

if "__compiled__" in globals() and not hasattr(sys, "frozen"):
    # Nuitka standalone: как в exe PyInstaller, config.py берет config.ini,
    # schema.sql и frontend-dist из каталога исполняемого файла (_base_dir).
    sys.frozen = True

from run import main  # noqa: E402 - после регистрации clidriver и sys.frozen

if __name__ == "__main__":
    main()
