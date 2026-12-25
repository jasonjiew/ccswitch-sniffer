@echo off
setlocal
chcp 65001 >nul
cd /d "%~dp0"
if not defined CODEX_BENCH_PORT set "CODEX_BENCH_PORT=18923"
set "PID_FILE=%~dp0server.pid"

powershell -NoProfile -Command "$p=$env:CODEX_BENCH_PORT; if ($p -notmatch '^\d+$' -or [int]$p -lt 1 -or [int]$p -gt 65535) { exit 2 }; try { $req=[System.Net.HttpWebRequest]::Create('http://127.0.0.1:' + $p + '/api/shutdown'); $req.Method='POST'; $req.Proxy=$null; $req.Timeout=1500; $req.ContentLength=0; $res=$req.GetResponse(); $res.Close(); Start-Sleep -Milliseconds 300 } catch {}; $pf=$env:PID_FILE; if ($pf -and (Test-Path -LiteralPath $pf)) { $raw=(Get-Content -LiteralPath $pf -Raw -ErrorAction SilentlyContinue); if ($raw) { $t=$raw.Trim(); if ($t -match '^\d+$') { $proc=Get-CimInstance Win32_Process -Filter ('ProcessId=' + $t) -ErrorAction SilentlyContinue; if ($proc -and (($proc.Name -in @('python.exe','pythonw.exe') -and $proc.CommandLine -like '*server.py*') -or $proc.Name -eq 'ccswitch-sniffer.exe')) { Stop-Process -Id ([int]$t) -Force -ErrorAction SilentlyContinue } } }; Remove-Item -LiteralPath $pf -Force -ErrorAction SilentlyContinue }; Get-NetTCPConnection -LocalPort ([int]$p) -State Listen -ErrorAction SilentlyContinue | Select-Object -ExpandProperty OwningProcess -Unique | ForEach-Object { $proc=Get-CimInstance Win32_Process -Filter ('ProcessId=' + $_) -ErrorAction SilentlyContinue; if ($proc -and (($proc.Name -in @('python.exe','pythonw.exe') -and $proc.CommandLine -like '*server.py*') -or $proc.Name -eq 'ccswitch-sniffer.exe')) { Stop-Process -Id ([int]$_) -Force -ErrorAction SilentlyContinue } }" >nul 2>&1
if errorlevel 2 (
    echo 无效的 CODEX_BENCH_PORT 环境变量（需为 1-65535 的整数）。
    exit /b 1
)
echo ccswitch-sniffer 本地服务已停止。
timeout /t 2 /nobreak >nul 2>&1
exit /b 0
