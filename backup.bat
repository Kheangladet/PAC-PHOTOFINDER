@echo off
cd /d "%~dp0"
rem Copies photos, thumbnails and the database to a dated folder next to this one.
for /f "tokens=2 delims==" %%a in ('wmic os get localdatetime /value') do set DT=%%a
set STAMP=%DT:~0,8%
xcopy /E /I /Y "photos" "..\PAC-PhotoFinder-backup-%STAMP%\photos" >nul
copy /Y "pac_photos.db" "..\PAC-PhotoFinder-backup-%STAMP%\" >nul
echo Backup saved to ..\PAC-PhotoFinder-backup-%STAMP%
pause
