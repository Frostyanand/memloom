@echo off
setlocal
cd /d "%~dp0"
rem Opens the owner UI: issues a one-time login code (valid 60 s) and opens it in the default browser.
powershell -NoProfile -ExecutionPolicy Bypass -File "%~dp0scripts\ui.ps1" %*
set RC=%ERRORLEVEL%
endlocal ^& exit /b %RC%
