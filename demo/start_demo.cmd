@echo off
rem Starts the demo at http://127.0.0.1:8080 (Ctrl+C to stop).
cd /d "%~dp0"
set "WAREHOUSE_OCR_MODEL_HOME=%USERPROFILE%\.warehouse-ocr-models"
".venv\Scripts\python.exe" make_demo_data.py
".venv\Scripts\python.exe" -u demo_server.py
pause
