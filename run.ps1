$ErrorActionPreference = 'Stop'
$env:WAREHOUSE_OCR_MODEL_HOME = "$env:USERPROFILE\.warehouse-ocr-models"
$env:PADDLE_HOME = "$env:WAREHOUSE_OCR_MODEL_HOME\paddle"
$env:PADDLE_PDX_CACHE_HOME = "$env:WAREHOUSE_OCR_MODEL_HOME\paddlex"
$Python = "$PSScriptRoot\.venv\Scripts\python.exe"
if (-not (Test-Path $Python)) { $Python = 'C:\Users\<user>\.cache\codex-runtimes\codex-primary-runtime\dependencies\python\python.exe' }
if (-not (Test-Path $Python)) { $Python = 'python' }
& $Python "$PSScriptRoot\app\server.py"
