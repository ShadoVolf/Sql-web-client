@echo off
REM ====================================================================
REM Sql-web-client: build entry point, identical to build.bat.
REM .bat and .cmd are interchangeable on Windows (cmd.exe runs both);
REM the implementation lives in build.bat only, so the two files can
REM never drift apart. Arguments pass through unchanged:
REM   build.cmd            = build.bat           (exe + zip)
REM   build.cmd 1.2.3      = build.bat 1.2.3     (zip version "1.2.3")
REM   build.cmd clean      = build.bat clean     (remove venv and outputs)
REM ====================================================================
call "%~dp0build.bat" %*
