@echo off
cd /d "%~dp0"
:loop
python -m uvicorn backend.main:app --host 127.0.0.1 --port 8765
echo [supervisor] server exited, restarting in 3s...
timeout /t 3 /nobreak >nul
goto loop
