@echo off
rem Optional: the same A/B for the separator fine-tune (two full fine-tunes).
rem Result: D:\chc-winkit\ab_out\compare_separator.txt
setlocal
set "KIT=D:\chc-winkit"
if exist "%KIT%\settings.bat" call "%KIT%\settings.bat"
set "PYTHONUTF8=1"
set "PYTHONHOME="
set "PYTHONPATH="
rem The job runner and scripts of the repo checkout (app2), with data and results in the kit folder.
set "WINKIT_ROOT=%KIT%"
set "WINKIT_APP=%KIT%\app2"
"%KIT%\.venv\Scripts\python.exe" -u "%WINKIT_APP%\scripts\autochart\winkit\pipeline.py" --jobs ab_separator %1 %2 %3
if errorlevel 1 goto failed
echo SUCCESS: ab_separator
pause
exit /b 0
:failed
echo FAIL: ab_separator. See %KIT%\logs\ab_separator.log. Running it again continues where it stopped.
pause
exit /b 1
