@echo off
rem Rhythm guitar statistics of official AND community charts, merged into a candidate weave file for review.
rem The app's rhythm_weave.json is not changed.
setlocal
set "KIT=D:\chc-winkit"
set "CHC_AC_DATA=%KIT%\data"
set "PYTHONUTF8=1"
if not exist "%KIT%\rhythm_out" mkdir "%KIT%\rhythm_out"
cd /d "%KIT%\app2\scripts\autochart"
set "PY=%KIT%\.venv\Scripts\python.exe"
"%PY%" -u rhythm_analysis.py --include-community --json "%KIT%\rhythm_out\analysis_community.json" --bars "%KIT%\rhythm_out\bars_community.jsonl" > "%KIT%\rhythm_out\analysis_community.log" 2>&1
if errorlevel 1 goto failed
"%PY%" -u merge_weave.py --analysis "%KIT%\rhythm_out\analysis_community.json" --out "%KIT%\rhythm_out\rhythm_weave_community.json" > "%KIT%\rhythm_out\merge.log" 2>&1
if errorlevel 1 goto failed
type "%KIT%\rhythm_out\merge.log"
echo Done: %KIT%\rhythm_out\rhythm_weave_community.json
pause
exit /b 0
:failed
echo FAIL. See %KIT%\rhythm_out\analysis_community.log and merge.log
pause
exit /b 1
