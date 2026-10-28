@echo off
setlocal
set "PYTHON=C:\Users\<user>\.cache\codex-runtimes\codex-primary-runtime\dependencies\python\python.exe"
if not exist "%PYTHON%" set "PYTHON=python"
if not exist "%~dp0.venv\Scripts\python.exe" "%PYTHON%" -m venv "%~dp0.venv"
"%~dp0.venv\Scripts\python.exe" -m pip install --upgrade pip
"%~dp0.venv\Scripts\python.exe" -m pip install paddlepaddle==3.2.0 -i https://www.paddlepaddle.org.cn/packages/stable/cpu/
"%~dp0.venv\Scripts\python.exe" -m pip install paddleocr==3.7.0
if errorlevel 1 (
  echo.
  echo OCR installation failed. Check the network connection and try again.
  pause
  exit /b 1
)
echo.
echo PaddleOCR installation completed.
pause
endlocal
