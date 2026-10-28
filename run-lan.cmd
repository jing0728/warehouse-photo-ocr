@echo off
rem 双击启动并开放到局域网（手机与电脑连同一 Wi-Fi 后访问 http://<电脑IP>:8080）。
rem 仅在可信的内部网络使用；仅本机调试请用 run.cmd。
set "WAREHOUSE_OCR_HOST=0.0.0.0"
start "" /b cmd /c "timeout /t 3 >nul & start "" http://127.0.0.1:8080/"
call "%~dp0run.cmd"
