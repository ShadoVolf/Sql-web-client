@echo off
setlocal EnableExtensions
REM ====================================================================
REM Sql-web-client: one-command PyInstaller build, no IDE required.
REM
REM Why this script exists:
REM   PyInstaller must run in the SAME Python environment that has the
REM   app dependencies. A common failure: "pyinstaller" resolves from the
REM   global Python (C:\...\Python312) while the project venv (e.g.
REM   D:\Python\Client\Sql-web-client) is only used by pip/IDE - pip says
REM   "Requirement already satisfied", but the build still fails with
REM   "[sqlweb.spec] ... package 'apscheduler' is not installed".
REM   This script avoids PATH luck completely: it creates an isolated
REM   venv ".venv-build" in the repo root and runs EVERY pip/python call
REM   through ".venv-build\Scripts\python.exe" explicitly. Your project
REM   venv and global Python are not touched.
REM
REM Usage:
REM   build_exe.bat          build exe (first run: creates .venv-build,
REM                          installs deps - needs internet access)
REM   build_exe.bat clean    delete .venv-build and PyInstaller build dirs
REM
REM Result: backend\dist\SqlWebClient\SqlWebClient.exe with docs\schema.sql,
REM frontend-dist\, config.ini.example, README.md and tools\ next to it
REM (the same layout as the release.yml zip).
REM ====================================================================

cd /d "%~dp0"
set "ROOT=%cd%"
set "VENV=%ROOT%\.venv-build"
set "VPY=%VENV%\Scripts\python.exe"
set "BACKEND=%ROOT%\backend"
set "DIST=%BACKEND%\dist\SqlWebClient"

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
    echo .venv-build already exists, reusing it. ^(build_exe.bat clean recreates it^)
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
echo requirements.txt + pyinstaller + ibm_db ^(Db2 client, ~85 MB^). Internet required.
"%VPY%" -m pip install --disable-pip-version-check -r "%BACKEND%\requirements.txt" pyinstaller ibm_db
if errorlevel 1 (
    echo ERROR: pip install failed - check internet access to pypi.org and re-run.
    exit /b 1
)

echo.
echo === [4/5] PyInstaller build: backend\sqlweb.spec ===
findstr /c:"ensure_packages" "%BACKEND%\sqlweb.spec" >nul 2>nul
if errorlevel 1 (
    echo WARNING: backend\sqlweb.spec looks outdated - the auto-install check
    echo          ^(ensure_packages^) was not found in it. The build still uses
    echo          the deps installed in step 3, but update the repo: git pull.
)
pushd "%BACKEND%"
"%VPY%" -m PyInstaller sqlweb.spec --noconfirm
if errorlevel 1 (
    popd
    echo ERROR: PyInstaller build failed - see the log above.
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
if errorlevel 1 (
    echo ERROR: cannot copy docs\schema.sql
    exit /b 1
)
if exist "%ROOT%\frontend\dist" (
    xcopy "%ROOT%\frontend\dist" "%DIST%\frontend-dist\" /e /i /y >nul
    if errorlevel 1 (
        echo ERROR: cannot copy frontend\dist
        exit /b 1
    )
) else (
    echo WARNING: frontend\dist not found - web UI statics are missing. git pull restores it.
)
copy /y "%BACKEND%\config.ini.example" "%DIST%\config.ini.example" >nul
copy /y "%ROOT%\README.md" "%DIST%\README.md" >nul
xcopy "%BACKEND%\tools" "%DIST%\tools\" /e /i /y >nul

echo.
echo === BUILD OK ===
echo Result:   %DIST%\SqlWebClient.exe
echo 1st run:  SqlWebClient.exe creates config.ini and data\ next to itself.
echo Smoke test: GET http://localhost:8000/api/health ^(port from config.ini^)
exit /b 0

:clean
echo Removing .venv-build and PyInstaller build output...
if exist "%VENV%" rmdir /s /q "%VENV%"
if exist "%BACKEND%\build" rmdir /s /q "%BACKEND%\build"
if exist "%DIST%" rmdir /s /q "%DIST%"
echo Clean done.
exit /b 0
