@echo off
chcp 65001 >nul
cd /d "%~dp0"

if exist "%~dp0server.pid" (
    set /p PID=<"%~dp0server.pid"
    taskkill /PID %PID% /F >nul 2>&1
    del /q "%~dp0server.pid" >nul 2>&1
)

powershell -NoProfile -Command "Get-NetTCPConnection -LocalPort 18923 -State Listen -ErrorAction SilentlyContinue | ForEach-Object { Stop-Process -Id $_.OwningProcess -Force -ErrorAction SilentlyContinue }" >nul 2>&1
echo Codex 测速本地服务已停止。
timeout /t 2 /nobreak >nul
