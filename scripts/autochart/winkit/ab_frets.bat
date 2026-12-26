@echo off
rem A/B of the bass and lead fret networks, with the style guard. After ab_community.bat.
rem Verdict: D:\chc-winkit\ab_out\compare.txt (fret section) and compare_frets.txt
setlocal
set "KIT=D:\chc-winkit"
if exist "%KIT%\settings.bat" call "%KIT%\settings.bat"
set "PYTHONUTF8=1"
set "PYTHONHOME="
set "PYTHONPATH="
rem The job runner and scripts of the repo checkout (app2), with data and results in the kit folder.
set "WINKIT_ROOT=%KIT%"
set "WINKIT_APP=%KIT%\app2"
"%KIT%\.venv\Scripts\python.exe" -u "%WINKIT_APP%\scripts\autochart\winkit\pipeline.py" --jobs ab_frets %1 %2 %3
if errorlevel 1 goto failed
echo SUCCESS: ab_frets
pause
exit /b 0
:failed
echo FAIL: ab_frets. See %KIT%\logs\ab_frets.log. Running it again continues where it stopped.
pause
exit /b 1
