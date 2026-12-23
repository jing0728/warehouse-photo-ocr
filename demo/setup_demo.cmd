@echo off
rem One-time setup on Windows: creates demo\.venv and installs PaddleOCR (large download).
setlocal
cd /d "%~dp0"
if not exist ".venv\Scripts\python.exe" python -m venv .venv || goto :fail
".venv\Scripts\python.exe" -m pip install --upgrade pip || goto :fail
".venv\Scripts\python.exe" -m pip install paddlepaddle==3.2.0 -i https://www.paddlepaddle.org.cn/packages/stable/cpu/ || goto :fail
".venv\Scripts\python.exe" -m pip install paddleocr==3.7.0 pillow-heif==1.5.0 zxing-cpp==3.1.1 openpyxl || goto :fail
".venv\Scripts\python.exe" make_demo_data.py || goto :fail
echo.
echo Setup done. Run start_demo.cmd
pause
exit /b 0
:fail
echo.
echo Setup failed. Check Python 3.9-3.13 is installed and the network is up.
pause
exit /b 1
