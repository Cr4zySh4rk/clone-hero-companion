@echo off
rem Extra official charts from Encore / RhythmVerse, then the whole-generator A/B. One shot, resumable.
rem   select -> download -> check -> ab_official_extra
rem Needs: the community listing (fetch_community.bat, enumerate), separate.bat and ab_community.bat (base arm).
rem Progress: D:\chc-winkit\data\official_extra\steps.log, logs in D:\chc-winkit\logs.
rem End: data\official_extra\ALL_DONE.txt or FAILED.txt. Verdict: D:\chc-winkit\ab_out\compare_extra.txt
setlocal EnableExtensions
set "KIT=D:\chc-winkit"
if exist "%KIT%\settings.bat" call "%KIT%\settings.bat"
set "PYTHONUTF8=1"
set "PYTHONHOME="
set "PYTHONPATH="
set "CHC_AC_DATA=%KIT%\data"
set "WINKIT_ROOT=%KIT%"
set "WINKIT_APP=%KIT%\app2"
if exist "%KIT%\tools\ffmpeg\bin\ffmpeg.exe" set "CHC_FFMPEG=%KIT%\tools\ffmpeg\bin\ffmpeg.exe"
set "PY=%KIT%\.venv\Scripts\python.exe"
set "OUT=%KIT%\data\official_extra"
set "LOG=%OUT%\steps.log"
set "FETCH=%WINKIT_APP%\scripts\autochart\fetch_official_extra.py"
if not exist "%OUT%" mkdir "%OUT%"
if not exist "%KIT%\logs" mkdir "%KIT%\logs"
if exist "%OUT%\ALL_DONE.txt" del "%OUT%\ALL_DONE.txt"
if exist "%OUT%\FAILED.txt" del "%OUT%\FAILED.txt"
rem RhythmVerse's robots.txt forbids automated access, so its charts are not downloaded. ONLY if its owners
rem have agreed, remove "rem " from the second line below.
set "RV="
rem set "RV=--rhythmverse-permission"

"%PY%" -c "import py7zr" >nul 2>&1
if errorlevel 1 (
  echo %DATE% %TIME% installing py7zr >> "%LOG%"
  call "%~dp0fix_archives.bat" >> "%KIT%\logs\official_extra_setup.log" 2>&1
)

set "STEP=select"
call :begin
"%PY%" -u "%FETCH%" select >> "%KIT%\logs\official_extra_select.log" 2>&1
if errorlevel 1 goto failed
call :ok
set "STEP=download"
call :begin
"%PY%" -u "%FETCH%" download %RV% --workers 4 --max-gb 80 --keep-free-gb 75 >> "%KIT%\logs\official_extra_download.log" 2>&1
if errorlevel 1 goto failed
call :ok
set "STEP=check"
call :begin
"%PY%" -u "%FETCH%" check >> "%KIT%\logs\official_extra_check.log" 2>&1
if errorlevel 1 goto failed
call :ok
set "STEP=ab_official_extra"
call :begin
"%PY%" -u "%WINKIT_APP%\scripts\autochart\winkit\pipeline.py" --jobs ab_official_extra
if errorlevel 1 goto failed
call :ok
echo %DATE% %TIME% ALL DONE >> "%LOG%"
echo %DATE% %TIME% ALL DONE. Verdict: %KIT%\ab_out\compare_extra.txt > "%OUT%\ALL_DONE.txt"
echo ALL DONE. Verdict: %KIT%\ab_out\compare_extra.txt
exit /b 0

:begin
echo %DATE% %TIME% START %STEP% >> "%LOG%"
echo %STEP% ...
exit /b 0
:ok
echo %DATE% %TIME% OK %STEP% >> "%LOG%"
exit /b 0
:failed
echo %DATE% %TIME% FAIL %STEP% >> "%LOG%"
echo %DATE% %TIME% FAIL %STEP%. See %KIT%\logs. Running official_extra_all.bat again continues. > "%OUT%\FAILED.txt"
echo FAIL %STEP%. See %KIT%\logs. Running it again continues.
exit /b 1
