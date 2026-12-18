@echo off
setlocal
cd /d "%~dp0"
call powershell -NoProfile -ExecutionPolicy Bypass -File "%~dp0scripts\common.ps1" -RunTests %*
endlocal ^& exit /b %ERRORLEVEL%
