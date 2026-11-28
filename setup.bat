@echo off
cd /d "%~dp0"
echo Installing PAC PhotoFinder dependencies...
set "PY="
if exist "%~dp0.venv\bin\python.exe" set "PY=%~dp0.venv\bin\python.exe"
if not defined PY if exist "C:\msys64\ucrt64\bin\python.exe" set "PY=C:\msys64\ucrt64\bin\python.exe"
if not defined PY set "PY=python"
if not exist "%~dp0.venv\bin\python.exe" "%PY%" -m venv "%~dp0.venv"
if exist "%~dp0.venv\bin\python.exe" set "PY=%~dp0.venv\bin\python.exe"
"%PY%" -m pip install -r requirements.txt
if errorlevel 1 (
    echo.
    echo Installation failed. Install Python 3.9+ and run this file again.
    pause
    exit /b 1
)
echo Setup complete. Run run.bat to start the application.
pause
