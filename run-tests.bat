@echo off
cd /d "%~dp0"
set "PY="
if exist "%~dp0.venv\Scripts\python.exe" set "PY=%~dp0.venv\Scripts\python.exe"
if exist "%~dp0.venv\bin\python.exe" set "PY=%~dp0.venv\bin\python.exe"
if not defined PY set "PY=python"

echo.
echo  ============================================
echo   PAC-PhotoFinder  -  Test Suite
echo  ============================================
echo.

echo  [1/3] Installing dependencies...
"%PY%" -m pip install -q -r requirements.txt
if errorlevel 1 (
    echo  ERROR: pip install failed. Run setup.bat first.
    pause
    exit /b 1
)

echo.
echo  [2/4] Running metadata reading tests...
echo  --------------------------------------------
"%PY%" test_metadata_reading.py
set META_ERR=%errorlevel%
echo.

echo  [3/4] Running match tests...
echo  --------------------------------------------
"%PY%" test_match.py
set MATCH_ERR=%errorlevel%
echo.

echo  [4/4] Running existing tests...
echo  --------------------------------------------
"%PY%" test_smoke.py
set SMOKE_ERR=%errorlevel%
echo.
"%PY%" test_api.py
set API_ERR=%errorlevel%

echo.
echo  ============================================
if %META_ERR% equ 0 if %MATCH_ERR% equ 0 if %SMOKE_ERR% equ 0 if %API_ERR% equ 0 (
    echo   ALL TESTS PASSED
    echo  ============================================
    echo.
    echo  Ready to start the server:
    echo      run.bat
    echo  Then open http://localhost:8000
    echo  Try the match endpoint:
    echo      http://localhost:8000/api/match?id=PAC12345
    echo      http://localhost:8000/api/match?name=sok+dara
    echo.
    pause
    exit /b 0
)
echo   SOME TESTS FAILED  -  check output above
echo  ============================================
pause
exit /b 1

