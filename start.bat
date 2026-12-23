@echo off
chcp 65001 >nul
cd /d "%~dp0"
set URL=http://127.0.0.1:18923/

powershell -NoProfile -Command "try { $r = Invoke-WebRequest -UseBasicParsing -Uri 'http://127.0.0.1:18923/api/health' -TimeoutSec 1; exit 0 } catch { exit 1 }" >nul 2>&1
if %errorlevel%==0 (
    start "" "%URL%"
    exit /b 0
)

where pythonw >nul 2>&1
if %errorlevel%==0 (
    start "" /b pythonw "%~dp0server.py"
) else (
    start "" /min python "%~dp0server.py"
)

powershell -NoProfile -Command "for ($i=0; $i -lt 20; $i++) { try { $r = Invoke-WebRequest -UseBasicParsing -Uri 'http://127.0.0.1:18923/api/health' -TimeoutSec 1; exit 0 } catch { Start-Sleep -Milliseconds 250 } }; exit 1" >nul 2>&1
start "" "%URL%"
exit /b 0
