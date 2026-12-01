@echo off
chcp 65001 >nul
cd /d "%~dp0"

REM Live console - REAL room, read-only: real danmaku, replies generated but never sent.
REM Double-click, then type or paste the room URL when asked.
REM You can also pass the room as an argument; that skips the prompt.

if "%~1"=="" (
    ".venv\Scripts\python.exe" -X utf8 -m agent.main --shadow --port 8902
) else (
    ".venv\Scripts\python.exe" -X utf8 -m agent.main --shadow --port 8902 "%~1"
)

echo.
echo [exited]
pause
