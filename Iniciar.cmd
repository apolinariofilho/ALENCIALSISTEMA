@echo off
setlocal
cd /d "%~dp0"
if not defined FINANCE_OS_PORT set FINANCE_OS_PORT=56219
where py >nul 2>nul
if errorlevel 1 (
  python -B app.py
) else (
  py -3 -B app.py
)
if errorlevel 1 pause
