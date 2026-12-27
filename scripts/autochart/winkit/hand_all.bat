@echo off
rem Lead guitar hand position: train it on top of fret v2, tune its strength, A/B it. One shot, resumable.
rem Needs: frets_v2_all.bat (models_ab_frets_v2) and the cached corpus. Run it when no other job is running.
rem Uses the extra official charts too when they are cached; set CHC_AC_FRETS_V2_EXTRA=0 to leave them out.
rem Log: D:\chc-winkit\logs\ab_hand.log. End: ab_out\hand\ALL_DONE.txt or FAILED.txt.
rem Verdict: D:\chc-winkit\ab_out\compare_hand.txt
setlocal EnableExtensions
set "KIT=D:\chc-winkit"
if exist "%KIT%\settings.bat" call "%KIT%\settings.bat"
set "PYTHONUTF8=1"
set "PYTHONHOME="
set "PYTHONPATH="
set "WINKIT_ROOT=%KIT%"
set "WINKIT_APP=%KIT%\app2"
set "PY=%KIT%\.venv\Scripts\python.exe"
set "OUT=%KIT%\ab_out\hand"
if not exist "%OUT%" mkdir "%OUT%"
if exist "%OUT%\ALL_DONE.txt" del "%OUT%\ALL_DONE.txt"
if exist "%OUT%\FAILED.txt" del "%OUT%\FAILED.txt"
"%PY%" -u "%WINKIT_APP%\scripts\autochart\winkit\pipeline.py" --jobs ab_hand
if errorlevel 1 goto failed
echo %DATE% %TIME% ALL DONE. Verdict: %KIT%\ab_out\compare_hand.txt > "%OUT%\ALL_DONE.txt"
echo ALL DONE. Verdict: %KIT%\ab_out\compare_hand.txt
exit /b 0
:failed
echo %DATE% %TIME% FAILED. See %KIT%\logs\ab_hand.log. Running hand_all.bat again continues. > "%OUT%\FAILED.txt"
echo FAIL. See %KIT%\logs\ab_hand.log. Running it again continues.
exit /b 1
