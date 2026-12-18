@echo off
setlocal
cd /d "%~dp0"
if "%MEMFAB_CLIENT%"=="" if "%~1"=="" (echo usage: MCP_SERVER.bat --client ^<client_id^> 1^>^&2 ^& exit /b 2)
powershell -NoProfile -ExecutionPolicy Bypass -File "%~dp0scripts\mcp.ps1" %*
set RC=%ERRORLEVEL%
endlocal ^& exit /b %RC%
