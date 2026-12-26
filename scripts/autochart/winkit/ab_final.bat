@echo off
rem Timing nets on the final set, once, only after ab_community.bat said community better.
setlocal
set "KIT=D:\chc-winkit"
if exist "%KIT%\settings.bat" call "%KIT%\settings.bat"
set "PYTHONUTF8=1"
set "PYTHONHOME="
set "PYTHONPATH="
rem The job runner and scripts of the repo checkout (app2), with data and results in the kit folder.
set "WINKIT_ROOT=%KIT%"
set "WINKIT_APP=%KIT%\app2"
"%KIT%\.venv\Scripts\python.exe" -u "%WINKIT_APP%\scripts\autochart\winkit\pipeline.py" --jobs ab_final %1 %2 %3
if errorlevel 1 goto failed
echo SUCCESS: ab_final
pause
exit /b 0
:failed
echo FAIL: ab_final. See %KIT%\logs\ab_final.log. Running it again continues where it stopped.
pause
exit /b 1
