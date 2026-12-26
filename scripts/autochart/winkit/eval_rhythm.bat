@echo off
rem The woven rhythm guitar against official rhythm parts (scripts\autochart\eval_rhythm.py), from official
rem lead and bass (chart) and from the app's own transcription of separated stems (audio).
rem Uses the model train_rhythm_weave.bat wrote, else the shipped one.
set "CHC_AC_DATA=D:\chc-winkit\data"
set "PYTHONUTF8=1"
set "OUT=D:\chc-winkit\rhythm_out"
if not exist "%OUT%" mkdir "%OUT%"
cd /d "D:\chc-winkit\app2\scripts\autochart"
set "PY=D:\chc-winkit\.venv\Scripts\python.exe"
set "CHC_AC_SEP=D:\chc-winkit\data\sep"
set "CHC_AC_CACHE=D:\chc-winkit\work\cache_eval"
set "CHC_FFMPEG=D:\chc-winkit\tools\ffmpeg\bin\ffmpeg.exe"
set "PATH=D:\chc-winkit\tools\ffmpeg\bin;%PATH%"
set "MODEL="
if exist "%OUT%\rhythm_weave.json" set MODEL=--model "%OUT%\rhythm_weave.json"
"%PY%" -u eval_rhythm.py --mode chart %MODEL% --json "%OUT%\eval_chart.json" > "%OUT%\eval_chart.log" 2>&1
echo Chart mode done (exit code %errorlevel%). Log: %OUT%\eval_chart.log
"%PY%" -u eval_rhythm.py --mode audio %MODEL% --json "%OUT%\eval_audio.json" > "%OUT%\eval_audio.log" 2>&1
echo Audio mode done (exit code %errorlevel%). Log: %OUT%\eval_audio.log
pause
