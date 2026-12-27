@echo off
setlocal EnableExtensions
cd /d "%~dp0"
set "KIT=%~dp0"
set "LOG=%KIT%setup.log"
set "UV=%KIT%tools\uv\uv.exe"
set "PY=%KIT%.venv\Scripts\python.exe"
set "UV_CACHE_DIR=%KIT%cache\uv"
set "UV_PYTHON_INSTALL_DIR=%KIT%tools\python"
set "UV_TOOL_DIR=%KIT%tools\uvtools"
set "UV_PYTHON_PREFERENCE=only-managed"
set "UV_PYTHON_INSTALL_BIN=0"
set "UV_PYTHON_INSTALL_REGISTRY=0"
set "UV_NO_CONFIG=1"
set "UV_HTTP_TIMEOUT=600"
set "PYTHONUTF8=1"
set "PYTHONHOME="
set "PYTHONPATH="
set "PS=powershell -NoProfile -ExecutionPolicy Bypass -Command"

echo Clone Hero auto-chart training kit: setup. Everything is installed inside this folder.
echo The details go to setup.log. The downloads are several GB and can take a while.
echo %DATE% %TIME% setup started > "%LOG%"

if not exist "%KIT%tools\uv" mkdir "%KIT%tools\uv"

set "STEP=download uv"
echo [1/6] %STEP% ...
if exist "%UV%" goto have_uv
%PS% "$ErrorActionPreference='Stop'; $ProgressPreference='SilentlyContinue'; [Net.ServicePointManager]::SecurityProtocol='Tls12'; Invoke-WebRequest -UseBasicParsing -Uri 'https://github.com/astral-sh/uv/releases/latest/download/uv-x86_64-pc-windows-msvc.zip' -OutFile 'tools\uv.zip'; Expand-Archive -Force -Path 'tools\uv.zip' -DestinationPath 'tools\uv'; Remove-Item 'tools\uv.zip'" >> "%LOG%" 2>&1
if errorlevel 1 goto fail
if not exist "%UV%" goto fail
:have_uv
echo SUCCESS: %STEP% >> "%LOG%"

set "STEP=install Python 3.12"
echo [2/6] %STEP% ...
"%UV%" python install 3.12 >> "%LOG%" 2>&1
if errorlevel 1 goto fail
echo SUCCESS: %STEP% >> "%LOG%"

set "STEP=create .venv"
echo [3/6] %STEP% ...
if exist "%PY%" goto have_venv
"%UV%" venv --python 3.12 "%KIT%.venv" >> "%LOG%" 2>&1
if errorlevel 1 goto fail
:have_venv
echo SUCCESS: %STEP% >> "%LOG%"

set "STEP=install PyTorch with CUDA 12.6"
echo [4/6] %STEP% ...
"%UV%" pip install --python "%PY%" torch==2.7.1 torchaudio==2.7.1 --index-url https://download.pytorch.org/whl/cu126 >> "%LOG%" 2>&1
if errorlevel 1 goto fail
echo SUCCESS: %STEP% >> "%LOG%"

set "STEP=install the other Python packages"
echo [5/6] %STEP% ...
"%UV%" pip install --python "%PY%" torch==2.7.1 torchaudio==2.7.1 demucs==4.1.0 numpy onnx==1.17.0 onnxruntime==1.19.2 soundfile tqdm scikit-learn py7zr --extra-index-url https://download.pytorch.org/whl/cu126 --index-strategy unsafe-best-match >> "%LOG%" 2>&1
if errorlevel 1 goto fail
echo SUCCESS: %STEP% >> "%LOG%"

set "STEP=download ffmpeg"
echo [6/6] %STEP% ...
if exist "%KIT%tools\ffmpeg\bin\ffmpeg.exe" goto have_ffmpeg
%PS% "$ErrorActionPreference='Stop'; $ProgressPreference='SilentlyContinue'; [Net.ServicePointManager]::SecurityProtocol='Tls12'; try { Invoke-WebRequest -UseBasicParsing -Uri 'https://www.gyan.dev/ffmpeg/builds/ffmpeg-release-essentials.zip' -OutFile 'tools\ffmpeg.zip' } catch { Write-Output ('gyan.dev failed: ' + $_); Invoke-WebRequest -UseBasicParsing -Uri 'https://github.com/BtbN/FFmpeg-Builds/releases/download/latest/ffmpeg-master-latest-win64-gpl.zip' -OutFile 'tools\ffmpeg.zip' }; if (Test-Path 'tools\ffmpeg_tmp') { Remove-Item -Recurse -Force 'tools\ffmpeg_tmp' }; Expand-Archive -Force -Path 'tools\ffmpeg.zip' -DestinationPath 'tools\ffmpeg_tmp'; $exe = Get-ChildItem -Recurse -Path 'tools\ffmpeg_tmp' -Filter ffmpeg.exe | Select-Object -First 1; New-Item -ItemType Directory -Force 'tools\ffmpeg\bin' | Out-Null; Copy-Item (Join-Path $exe.DirectoryName '*') 'tools\ffmpeg\bin' -Force; Remove-Item -Recurse -Force 'tools\ffmpeg_tmp','tools\ffmpeg.zip'" >> "%LOG%" 2>&1
if errorlevel 1 goto fail
:have_ffmpeg
"%KIT%tools\ffmpeg\bin\ffmpeg.exe" -hide_banner -encoders 2>nul | findstr /c:"libopus" >nul
if errorlevel 1 goto fail
echo SUCCESS: %STEP% >> "%LOG%"

set "STEP=check the GPU and the packages"
echo Checking the GPU ...
"%PY%" "%KIT%winkit\check_env.py" >> "%LOG%" 2>&1
if errorlevel 1 goto fail
echo SUCCESS: %STEP% >> "%LOG%"

echo SUCCESS: setup complete >> "%LOG%"
findstr /b /c:"GPU:" "%LOG%"
echo.
echo SUCCESS: setup complete. Now double-click run_all.bat, or the jobs one by one; see README.md
pause
exit /b 0

:fail
echo FAIL: %STEP% >> "%LOG%"
echo.
echo FAIL: %STEP%. See setup.log in this folder. Running setup.bat again retries.
pause
exit /b 1
