@echo off
title Stop Arbitra
cd /d "%~dp0"
echo Looking for the dashboard server on port 8899...
set FOUND=
for /f "tokens=5" %%p in ('netstat -ano ^| findstr /r /c:"TCP.*127.0.0.1:8899.*LISTENING"') do (
    if not "%%p"=="0" (
        set FOUND=1
        echo Stopping process %%p ...
        taskkill /F /PID %%p >nul 2>&1
    )
)
if defined FOUND (
    echo Server stopped.
) else (
    echo No server was running on port 8899.
)
echo.
pause
