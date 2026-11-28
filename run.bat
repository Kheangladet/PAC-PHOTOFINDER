@echo off
cd /d "%~dp0"
set "PY="
if exist "%~dp0.venv\Scripts\python.exe" set "PY=%~dp0.venv\Scripts\python.exe"
if exist "%~dp0.venv\bin\python.exe" set "PY=%~dp0.venv\bin\python.exe"
if not defined PY set "PY=python"
echo.
echo  PAC-PhotoFinder  -  open http://localhost:8000  (this PC only)
echo  Keep this window open. Close it to stop.
echo.
"%PY%" -m uvicorn app:app --host 127.0.0.1 --port 8000
if errorlevel 1 pause
