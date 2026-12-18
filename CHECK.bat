@echo off
setlocal
cd /d "%~dp0"
powershell -NoProfile -ExecutionPolicy Bypass -File "%~dp0scripts\check.ps1" %*
set RC=%ERRORLEVEL%
endlocal ^& exit /b %RC%
