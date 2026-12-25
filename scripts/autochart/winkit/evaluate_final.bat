@echo off
echo The final test set is for judging a model you intend to ship, ONCE. Never tune on it.
set "ANSWER="
set /p "ANSWER=Type YES to run it: "
if /i not "%ANSWER%"=="YES" exit /b 0
call "%~dp0job.bat" evaluate final
