@echo off
setlocal
rem Bind to loopback only. To let phones on the same Wi-Fi reach this machine,
rem start with: set "WAREHOUSE_OCR_HOST=0.0.0.0" && run.cmd
if not defined WAREHOUSE_OCR_HOST set "WAREHOUSE_OCR_HOST=127.0.0.1"
set "WAREHOUSE_OCR_MODEL_HOME=%USERPROFILE%\.warehouse-ocr-models"
set "PADDLE_HOME=%WAREHOUSE_OCR_MODEL_HOME%\paddle"
set "PADDLE_PDX_CACHE_HOME=%WAREHOUSE_OCR_MODEL_HOME%\paddlex"
set "PROJECT_PYTHON=%~dp0.venv\Scripts\python.exe"
set "BUNDLED_PYTHON=C:\Users\<user>\.cache\codex-runtimes\codex-primary-runtime\dependencies\python\python.exe"
if exist "%PROJECT_PYTHON%" (
  "%PROJECT_PYTHON%" "%~dp0app\server.py"
) else if exist "%BUNDLED_PYTHON%" (
  "%BUNDLED_PYTHON%" "%~dp0app\server.py"
) else (
  python "%~dp0app\server.py"
)
if errorlevel 1 (
  echo.
  echo Unable to start Warehouse OCR. Make sure Python is installed.
  pause
)
endlocal
