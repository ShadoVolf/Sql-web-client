"""Runtime hook PyInstaller: регистрация клиентских библиотек Db2 (clidriver).

В обычном Python путь к clidriver/bin регистрирует модуль
_ibm_db_register_dll.py, который запускается .pth-файлом ibm_db_dll.pth из
комплекта ibm_db (>= 3.4) при старте интерпретатора. В exe PyInstaller
.pth-файлы не выполняются, поэтому регистрацию повторяем здесь, до старта
приложения: без нее C-расширение ibm_db.cpXXX-win_amd64.pyd не находит
зависимости (db2app64.dll и др.) в clidriver/bin и `import ibm_db` падает
с WinError 126. Каталог clidriver кладет в бандл sqlweb.spec (issue #72).
"""

import os
import sys


def _register_clidriver():
    """Добавить clidriver из бандла в пути поиска DLL/разделяемых библиотек."""
    base = getattr(sys, "_MEIPASS", None) or os.path.dirname(os.path.abspath(__file__))
    bin_dir = os.path.join(base, "clidriver", "bin")
    if not os.path.isdir(bin_dir):
        return  # ibm_db не собран в exe - ничего делать не нужно
    # Windows: зависимости ibm_db.cpXXX-win_amd64.pyd ищутся по PATH,
    # os.add_dll_directory - как в _ibm_db_register_dll.py из wheel.
    os.environ["PATH"] = bin_dir + os.pathsep + os.environ.get("PATH", "")
    if hasattr(os, "add_dll_directory"):
        try:
            os.add_dll_directory(bin_dir)
        except OSError:
            pass
    # Linux/macOS (exe - не целевая платформа, но оставляем запас):
    # загрузка клиентской библиотеки Db2 до импорта ibm_db с RTLD_GLOBAL,
    # чтобы зависимости .so разрешились из clidriver/lib.
    lib_dir = os.path.join(base, "clidriver", "lib")
    if os.path.isdir(lib_dir):
        os.environ["LD_LIBRARY_PATH"] = lib_dir + os.pathsep + os.environ.get("LD_LIBRARY_PATH", "")
        try:
            import ctypes
            import glob

            for lib in sorted(glob.glob(os.path.join(lib_dir, "libdb2.so*"))):
                ctypes.CDLL(lib, mode=ctypes.RTLD_GLOBAL)
                break
        except OSError:
            pass


_register_clidriver()
