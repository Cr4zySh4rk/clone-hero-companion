@echo off
rem A/B of the timing networks: official charts only against official + community charts.
rem Needs separate.bat (official corpus) and fetch_community.bat (community charts) first. Resumable.
rem Verdict: D:\chc-winkit\ab_out\compare.txt
setlocal
set "KIT=D:\chc-winkit"
if exist "%KIT%\settings.bat" call "%KIT%\settings.bat"
set "PYTHONUTF8=1"
set "PYTHONHOME="
set "PYTHONPATH="
rem The job runner and scripts of the repo checkout (app2), with data and results in the kit folder.
set "WINKIT_ROOT=%KIT%"
set "WINKIT_APP=%KIT%\app2"
"%KIT%\.venv\Scripts\python.exe" -u "%WINKIT_APP%\scripts\autochart\winkit\pipeline.py" --jobs ab_community %1 %2 %3
if errorlevel 1 goto failed
echo SUCCESS: ab_community
pause
exit /b 0
:failed
echo FAIL: ab_community. See %KIT%\logs\ab_community.log. Running it again continues where it stopped.
pause
exit /b 1
