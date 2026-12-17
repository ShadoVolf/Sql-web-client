@echo off
setlocal EnableExtensions
REM ====================================================================
REM Sql-web-client: local build replicating the GitHub release pipeline.
REM
REM Why: the GitHub release build (.github/workflows/release.yml, job
REM "exe (PyInstaller, Windows x64)") is the proven-working one - its
REM assets (v1.0.0-v1.0.2) run fine on machines without Python. This
REM script performs the SAME steps locally, one by one:
REM
REM   CI step                             -> build.bat step
REM   1. setup-python@v5 (Python 3.11)    -> [1/6] detect Python 3.11+
REM                                          (py -3.11 preferred, then
REM                                          py -3, then python)
REM   2. fresh runner environment         -> [2/6] isolated venv
REM                                          .venv-build (reused between
REM                                          runs; "clean" recreates it
REM                                          like a fresh runner)
REM   3. pip install -r backend/requirements.txt ibm_db pyinstaller
REM                                       -> [3/6] same command, run in
REM                                          the venv explicitly
REM   4. pyinstaller sqlweb.spec --noconfirm (cwd: backend)
REM                                       -> [4/6] same command
REM   5. pwsh Copy-Item: docs/schema.sql, frontend/dist -> frontend-dist,
REM      backend/config.ini.example, README.md, backend/tools -> tools
REM                                       -> [5/6] same set next to exe
REM   6. pwsh Compress-Archive -> SqlWebClient-<version>-windows-x64.zip
REM                                       -> [6/6] same zip in repo root
REM
REM Version for the zip name: CI takes the pushed git tag (v1.0.3 ->
REM 1.0.3). Locally there is no tag, so the 1st argument is used,
REM otherwise app_version from backend/app/core/config.py (the version
REM the exe reports on GET /api/health).
REM
REM Usage:
REM   build.bat            build exe + zip (zip version = app_version)
REM   build.bat 1.2.3      build exe + zip (zip version "1.2.3")
REM   build.bat clean      delete .venv-build, build dirs and zip files
REM
REM Result: backend\dist\SqlWebClient\SqlWebClient.exe with docs\schema.sql,
REM frontend-dist\, config.ini.example, README.md and tools\ next to it,
REM plus SqlWebClient-<version>-windows-x64.zip in the repo root.
REM First run needs internet access (pip install, ~200 MB with Db2 client).
REM ====================================================================

cd /d "%~dp0"
set "ROOT=%cd%"
set "VENV=%ROOT%\.venv-build"
set "VPY=%VENV%\Scripts\python.exe"
set "BACKEND=%ROOT%\backend"
set "DIST=%BACKEND%\dist\SqlWebClient"

if /i "%~1"=="clean" goto :clean

echo.
echo === [1/6] Base Python 3.11+ detection (CI: setup-python 3.11) ===
set "PYCHK=import sys; sys.exit(0 if sys.version_info >= (3, 11) else 1)"
set "BASEPY="
py -3.11 -c "%PYCHK%" >nul 2>nul && set "BASEPY=py -3.11"
if defined BASEPY goto :basepy_ok
py -3 -c "%PYCHK%" >nul 2>nul && set "BASEPY=py -3"
if defined BASEPY goto :basepy_ok
python -c "%PYCHK%" >nul 2>nul && set "BASEPY=python"
if defined BASEPY goto :basepy_ok
echo ERROR: Python 3.11+ not found. CI builds with Python 3.11; install it
echo from https://www.python.org/downloads/ and re-run this script.
exit /b 1
:basepy_ok
echo Base interpreter: %BASEPY%

echo.
echo === [2/6] Isolated build venv: .venv-build (CI: fresh runner env) ===
if exist "%VPY%" (
    echo .venv-build already exists, reusing it. ^(build.bat clean recreates it^)
) else (
    echo Creating venv from %BASEPY% ...
    %BASEPY% -m venv "%VENV%"
    if errorlevel 1 (
        echo ERROR: failed to create venv. Fix/remove .venv-build and re-run.
        exit /b 1
    )
)

echo.
echo === [3/6] pip install -r backend/requirements.txt ibm_db pyinstaller ===
echo Internet required ^(includes the Db2 client, ~85 MB^).
"%VPY%" -m pip install --disable-pip-version-check -r "%BACKEND%\requirements.txt" ibm_db pyinstaller
if errorlevel 1 (
    echo ERROR: pip install failed - check internet access to pypi.org and re-run.
    exit /b 1
)

echo.
echo === [4/6] PyInstaller build: backend\sqlweb.spec ===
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
if not exist "%DIST%\SqlWebClient.exe" (
    echo ERROR: %DIST%\SqlWebClient.exe not found - build failed silently?
    exit /b 1
)

echo.
echo === [5/6] Runtime files next to exe (CI: Copy-Item step of release.yml) ===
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
if errorlevel 1 (
    echo ERROR: cannot copy backend\config.ini.example
    exit /b 1
)
copy /y "%ROOT%\README.md" "%DIST%\README.md" >nul
if errorlevel 1 (
    echo ERROR: cannot copy README.md
    exit /b 1
)
xcopy "%BACKEND%\tools" "%DIST%\tools\" /e /i /y >nul
if errorlevel 1 (
    echo ERROR: cannot copy backend\tools
    exit /b 1
)

echo.
echo === [6/6] ZIP archive (CI: Compress-Archive step of release.yml) ===
set "VERSION=%~1"
if defined VERSION goto :version_resolved
for /f "tokens=3 delims=:= " %%a in ('findstr /C:"app_version: str =" "%BACKEND%\app\core\config.py"') do set "VERSION=%%~a"
if not defined VERSION (
    echo ERROR: cannot read app_version from backend\app\core\config.py.
    echo        Pass the version explicitly: build.bat 1.2.3
    exit /b 1
)
:version_resolved
echo Zip version: %VERSION%
powershell -NoProfile -ExecutionPolicy Bypass -Command "Compress-Archive -Path 'backend/dist/SqlWebClient/*' -DestinationPath 'SqlWebClient-%VERSION%-windows-x64.zip' -Force"
if errorlevel 1 (
    echo ERROR: Compress-Archive failed - see the PowerShell message above.
    exit /b 1
)
if not exist "%ROOT%\SqlWebClient-%VERSION%-windows-x64.zip" (
    echo ERROR: zip was not created - unexpected PowerShell failure?
    exit /b 1
)

echo.
echo === BUILD OK ===
echo exe : backend\dist\SqlWebClient\SqlWebClient.exe
echo zip : SqlWebClient-%VERSION%-windows-x64.zip
echo 1st run: SqlWebClient.exe creates config.ini and data\ next to itself.
echo Smoke test: GET http://localhost:8000/api/health ^(port from config.ini^)
exit /b 0

:clean
echo Removing .venv-build, PyInstaller output and zip artifacts...
if exist "%VENV%" rmdir /s /q "%VENV%"
if exist "%BACKEND%\build" rmdir /s /q "%BACKEND%\build"
if exist "%DIST%" rmdir /s /q "%DIST%"
del /q "%ROOT%\SqlWebClient-*-windows-x64.zip" 2>nul
echo Clean done.
exit /b 0
