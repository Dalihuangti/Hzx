@echo off
setlocal
cd /d "%~dp0"
chcp 65001 >nul
set "PYTHONIOENCODING=utf-8"

if exist "runtime\python\python.exe" (
  "runtime\python\python.exe" run_brief.py %*
  exit /b %errorlevel%
)

where py >nul 2>nul
if %errorlevel%==0 (
  py -3 run_brief.py %*
  exit /b %errorlevel%
)

python run_brief.py %*
exit /b %errorlevel%
