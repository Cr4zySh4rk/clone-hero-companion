@echo off
rem Used by the other .bat files:  job.bat <job or all> [extra arguments]
setlocal EnableExtensions
cd /d "%~dp0"
set "PY=%~dp0.venv\Scripts\python.exe"
set "PYTHONUTF8=1"
set "PYTHONHOME="
set "PYTHONPATH="
if not exist "%PY%" goto nosetup
call "%~dp0settings.bat"
echo Running %1. Logs are in the logs folder, progress in status.json.
echo Closing this window stops it; start it again to continue where it stopped.
"%PY%" -u "%~dp0winkit\pipeline.py" --jobs %1 %2 %3 %4 %5
if errorlevel 1 goto failed
echo.
echo SUCCESS: %1
pause
exit /b 0
:nosetup
echo FAIL: run setup.bat first.
echo FAIL: run setup.bat first. >> "%~dp0pipeline.log"
pause
exit /b 1
:failed
echo.
echo FAIL: %1. See logs\%1.log and pipeline.log. Running it again retries what failed.
pause
exit /b 1
