@echo off
chcp 65001 >nul
cd /d "%~dp0"

REM Live console - DEMO mode: fake danmaku, no browser, never sends.
REM Double-click this file. Remove --demo below to use a real live room.

".venv\Scripts\python.exe" -X utf8 -m agent.main --demo --shadow --port 8902

echo.
echo [exited]
pause
