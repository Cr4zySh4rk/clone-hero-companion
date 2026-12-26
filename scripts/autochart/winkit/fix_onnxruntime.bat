@echo off
rem onnxruntime 1.19 with numpy 2.x crashed in reduce.py (SystemError); 1.32 fixed it.
"%~dp0.venv\Scripts\python.exe" -m pip install --upgrade "onnxruntime==1.32.0"
pause
