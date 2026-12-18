@echo off
setlocal
cd /d "%~dp0"
powershell -NoProfile -ExecutionPolicy Bypass -File "%~dp0scripts\stop.ps1" %*
set RC=%ERRORLEVEL%
endlocal ^& exit /b %RC%
