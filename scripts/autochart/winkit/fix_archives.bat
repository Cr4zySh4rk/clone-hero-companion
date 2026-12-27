@echo off
rem py7zr for .7z community uploads (.rar needs 7-Zip, or Windows' own tar.exe, which the fetcher tries).
setlocal
set "KIT=D:\chc-winkit"
set "PY=%KIT%\.venv\Scripts\python.exe"
if exist "%KIT%\tools\uv\uv.exe" (
  "%KIT%\tools\uv\uv.exe" pip install --python "%PY%" py7zr
) else (
  "%PY%" -m pip install py7zr
)
