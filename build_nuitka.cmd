@echo off
setlocal EnableExtensions
REM ====================================================================
REM Sql-web-client: one-command Nuitka standalone build, no IDE needed.
REM
REM Uses the SAME isolated venv ".venv-build" as build_exe.bat - see that
REM script for the C:/D: environment-mismatch explanation. Every
REM pip/python call goes through .venv-build\Scripts\python.exe.
REM
REM First run is SLOW (15-45 minutes): Nuitka compiles Python to C and,
REM if no MSVC is found, downloads the MinGW64 compiler automatically
REM (--assume-yes-for-downloads). --lto=no trades some exe size/speed
REM for a much shorter build. Later runs reuse the ccache in the build
REM dir and are faster.
REM
REM Entry point: backend\nuitka_main.py = run.py + Db2 clidriver
REM registration (analog of the PyInstaller runtime hook
REM pyi_rth_ibm_db.py) + sys.frozen=True so config.py resolves
REM config.ini/schema.sql/frontend-dist next to the exe.
REM
REM Usage:
REM   build_nuitka.cmd          build standalone dist
REM   build_nuitka.cmd clean    delete .venv-build and backend\dist-nuitka
REM
REM Result: backend\dist-nuitka\nuitka_main.dist\SqlWebClient.exe with
REM docs\schema.sql, frontend-dist\, config.ini.example, README.md,
REM tools\ and (if ibm_db installed) clidriver\ next to it.
REM ====================================================================

cd /d "%~dp0"
set "ROOT=%cd%"
set "VENV=%ROOT%\.venv-build"
set "VPY=%VENV%\Scripts\python.exe"
set "BACKEND=%ROOT%\backend"
set "NOUT=%BACKEND%\dist-nuitka"
set "DIST=%NOUT%\nuitka_main.dist"

if /i "%~1"=="clean" goto :clean

echo.
echo === [1/5] Base Python 3.11+ detection ===
set "BASEPY="
py -3 -c "import sys; sys.exit(0 if sys.version_info >= (3, 11) else 1)" >nul 2>nul && set "BASEPY=py -3"
if not defined BASEPY (
    python -c "import sys; sys.exit(0 if sys.version_info >= (3, 11) else 1)" >nul 2>nul && set "BASEPY=python"
)
if not defined BASEPY (
    echo ERROR: Python 3.11+ not found. Install Python 3.11 or newer
    echo ^(https://www.python.org/downloads/^) and re-run this script.
    exit /b 1
)
echo Base interpreter: %BASEPY%

echo.
echo === [2/5] Isolated build venv: .venv-build ===
if exist "%VPY%" (
    echo .venv-build already exists, reusing it. ^(build_nuitka.cmd clean recreates it^)
) else (
    echo Creating venv from %BASEPY% ...
    %BASEPY% -m venv "%VENV%"
    if errorlevel 1 (
        echo ERROR: failed to create venv. Fix/remove .venv-build and re-run.
        exit /b 1
    )
)

echo.
echo === [3/5] Installing dependencies into .venv-build ===
echo requirements.txt + nuitka + ibm_db ^(Db2 client, ~85 MB^). Internet required.
"%VPY%" -m pip install --disable-pip-version-check -r "%BACKEND%\requirements.txt" nuitka ibm_db setuptools wheel
if errorlevel 1 (
    echo ERROR: pip install failed - check internet access to pypi.org and re-run.
    exit /b 1
)

echo.
echo === [4/5] Nuitka standalone build ^(15-45 min on the first run^) ===
REM Included packages mirror backend/sqlweb.spec (docs/build-exe.md, section 3):
REM dynamic imports and lazy drivers that static analysis alone would miss.
REM 'multipart' is the legacy python-multipart alias - present only in some
REM versions, so it is added conditionally below.
set "EXTRA_INCLUDES="
"%VPY%" -c "import multipart" >nul 2>nul && set "EXTRA_INCLUDES=--include-package=multipart"
pushd "%BACKEND%"
"%VPY%" -m nuitka ^
    --standalone ^
    --assume-yes-for-downloads ^
    --lto=no ^
    --output-dir=dist-nuitka ^
    --output-filename=SqlWebClient.exe ^
    --nofollow-import-to=tkinter ^
    --include-package=app ^
    --include-package=uvicorn ^
    --include-package=sqlalchemy ^
    --include-package=apscheduler ^
    --include-package=passlib ^
    --include-package=bcrypt ^
    --include-package=anyio ^
    --include-package=tzdata ^
    --include-package-data=tzdata ^
    --include-package=pydantic ^
    --include-package=pydantic_core ^
    --include-package=pydantic_settings ^
    --include-package=jwt ^
    --include-package=cryptography ^
    --include-package=pymysql ^
    --include-package=dbf ^
    --include-package=openpyxl ^
    --include-package=setuptools ^
    --include-module=pkg_resources ^
    --include-package=pymssql ^
    --include-package=access_parser ^
    --include-package=psutil ^
    --include-package=websockets ^
    --include-package=httptools ^
    --include-package=python_multipart ^
    --include-module=ibm_db ^
    --include-module=ibm_db_dbi ^
    --include-module=ibm_db_otel ^
    %EXTRA_INCLUDES% ^
    nuitka_main.py
if errorlevel 1 (
    popd
    echo ERROR: Nuitka build failed - see the log above.
    exit /b 1
)
popd

echo.
echo === [5/5] Runtime files next to exe ^(same set as release.yml^) ===
if not exist "%DIST%\SqlWebClient.exe" (
    echo ERROR: %DIST%\SqlWebClient.exe not found - build failed silently?
    exit /b 1
)
if not exist "%DIST%\docs" mkdir "%DIST%\docs"
copy /y "%ROOT%\docs\schema.sql" "%DIST%\docs\schema.sql" >nul
if exist "%ROOT%\frontend\dist" (
    xcopy "%ROOT%\frontend\dist" "%DIST%\frontend-dist\" /e /i /y >nul
) else (
    echo WARNING: frontend\dist not found - web UI statics are missing. git pull restores it.
)
copy /y "%BACKEND%\config.ini.example" "%DIST%\config.ini.example" >nul
copy /y "%ROOT%\README.md" "%DIST%\README.md" >nul
xcopy "%BACKEND%\tools" "%DIST%\tools\" /e /i /y >nul
REM Db2 client libraries from ibm_db in .venv-build - analog of the
REM PyInstaller bundle: nuitka_main.py registers clidriver\bin at startup.
set "IBM_DIR="
"%VPY%" -c "import os, ibm_db; print(os.path.dirname(os.path.abspath(ibm_db.__file__)))" >"%TEMP%\swc_ibm_dir.txt" 2>nul
set /p IBM_DIR=<"%TEMP%\swc_ibm_dir.txt"
if defined IBM_DIR if exist "%IBM_DIR%\clidriver" (
    echo Copying Db2 clidriver ^(~85 MB^) into the dist...
    xcopy "%IBM_DIR%\clidriver" "%DIST%\clidriver\" /e /i /y >nul
    if exist "%IBM_DIR%\certs" xcopy "%IBM_DIR%\certs" "%DIST%\certs\" /e /i /y >nul
)

echo.
echo === BUILD OK ===
echo Result:   %DIST%\SqlWebClient.exe
echo 1st run:  SqlWebClient.exe creates config.ini and data\ next to itself.
echo Smoke test: GET http://localhost:8000/api/health ^(port from config.ini^)
exit /b 0

:clean
echo Removing .venv-build and Nuitka build output...
if exist "%VENV%" rmdir /s /q "%VENV%"
if exist "%NOUT%" rmdir /s /q "%NOUT%"
echo Clean done.
exit /b 0
