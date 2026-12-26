@echo off
rem Rhythm guitar study over the official charts (scripts\autochart\rhythm_analysis.py).
set "CHC_AC_DATA=D:\chc-winkit\data"
set "PYTHONUTF8=1"
if not exist "D:\chc-winkit\rhythm_out" mkdir "D:\chc-winkit\rhythm_out"
cd /d "D:\chc-winkit\app2\scripts\autochart"
"D:\chc-winkit\.venv\Scripts\python.exe" -u rhythm_analysis.py --json "D:\chc-winkit\rhythm_out\analysis.json" --bars "D:\chc-winkit\rhythm_out\bars.jsonl" > "D:\chc-winkit\rhythm_out\analysis.log" 2>&1
echo Done (exit code %errorlevel%). Log: D:\chc-winkit\rhythm_out\analysis.log
pause
