@echo off
rem Community charts for timing / rhythm training (scripts\autochart\fetch_community.py).
rem Run it again to continue where it stopped. Log: D:\chc-winkit\data\community\fetch.log
setlocal
set "CHC_AC_DATA=D:\chc-winkit\data"
set "PYTHONUTF8=1"
if exist "D:\chc-winkit\tools\ffmpeg\bin\ffmpeg.exe" set "CHC_FFMPEG=D:\chc-winkit\tools\ffmpeg\bin\ffmpeg.exe"
rem RhythmVerse's robots.txt forbids automated access, so it is skipped. ONLY if its owners have agreed,
rem remove "rem " from the second line below.
set "RV="
rem set "RV=--rhythmverse-permission"
rem Filter overrides (JSON), used if the file exists. The default bar is 20+ votes and above 4.5 stars;
rem neither site has star ratings, so without overrides nothing is selected. See fetch_community.py.
set "CFG="
if exist "D:\chc-winkit\data\community\filters.json" set CFG=--config "D:\chc-winkit\data\community\filters.json"
if not exist "D:\chc-winkit\data\community" mkdir "D:\chc-winkit\data\community"
cd /d "D:\chc-winkit\app2\scripts\autochart"
set "PY=D:\chc-winkit\.venv\Scripts\python.exe"
"%PY%" -u fetch_community.py enumerate %RV% %CFG%
if errorlevel 1 goto failed
"%PY%" -u fetch_community.py select --target 2000 --rhythm-quota 500 %CFG%
if errorlevel 1 goto failed
"%PY%" -u fetch_community.py download %RV% %CFG% --workers 4 --max-gb 60 --keep-free-gb 8
if errorlevel 1 goto failed
"%PY%" -u fetch_community.py check %CFG%
if errorlevel 1 goto failed
echo Done. Log: D:\chc-winkit\data\community\fetch.log
pause
exit /b 0
:failed
echo FAIL. See the messages above and D:\chc-winkit\data\community\fetch.log. Running it again continues.
pause
exit /b 1
