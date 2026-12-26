@echo off
rem Fit the rhythm guitar selector (scripts\autochart\train_rhythm_weave.py). Run rhythm_analysis.bat first.
set "CHC_AC_DATA=D:\chc-winkit\data"
set "PYTHONUTF8=1"
set "OUT=D:\chc-winkit\rhythm_out"
if not exist "%OUT%" mkdir "%OUT%"
cd /d "D:\chc-winkit\app2\scripts\autochart"
set "PY=D:\chc-winkit\.venv\Scripts\python.exe"
"%PY%" -u train_rhythm_weave.py --bars "%OUT%\bars.jsonl" --analysis "%OUT%\analysis.json" --out "%OUT%\rhythm_weave.json" > "%OUT%\train_weave.log" 2>&1
echo Done (exit code %errorlevel%). Log: %OUT%\train_weave.log
echo Model: %OUT%\rhythm_weave.json
pause
