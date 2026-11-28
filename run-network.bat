@echo off
cd /d "%~dp0"
rem Lets other PCs on the same network use this one. A password is required.
set "PY="
if exist "%~dp0.venv\Scripts\python.exe" set "PY=%~dp0.venv\Scripts\python.exe"
if not defined PY if exist "%~dp0.venv\bin\python.exe" set "PY=%~dp0.venv\bin\python.exe"
if not defined PY if exist "C:\msys64\ucrt64\bin\python.exe" set "PY=C:\msys64\ucrt64\bin\python.exe"
if not defined PY if exist "%LocalAppData%\Programs\Python\Python312\python.exe" set "PY=%LocalAppData%\Programs\Python\Python312\python.exe"
if not defined PY set "PY=python"
set /p PAC_PASSWORD=Choose a password for this session: 
if "%PAC_PASSWORD%"=="" (
  echo A password is required for network mode.
  pause
  exit /b 1
)
echo.
echo  Other PCs open  http://THIS-PC-IP:8000   (find the IP with: ipconfig)
echo  Browser asks for a login: leave the username empty or type anything, password = the one you just chose.
echo.
"%PY%" -m uvicorn app:app --host 0.0.0.0 --port 8000
if errorlevel 1 pause
