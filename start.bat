@echo off
setlocal
chcp 65001 >nul
cd /d "%~dp0"
if not defined CODEX_BENCH_PORT set "CODEX_BENCH_PORT=18923"
set "URL=http://127.0.0.1:%CODEX_BENCH_PORT%/"

powershell -NoProfile -Command "$p=$env:CODEX_BENCH_PORT; if ($p -notmatch '^\d+$' -or [int]$p -lt 1 -or [int]$p -gt 65535) { exit 2 }; try { $req=[System.Net.HttpWebRequest]::Create('http://127.0.0.1:' + $p + '/api/health'); $req.Proxy=$null; $req.Timeout=1000; $res=$req.GetResponse(); $ok=([int]$res.StatusCode -eq 200); $res.Close(); if ($ok) { exit 0 } else { exit 1 } } catch { exit 1 }" >nul 2>&1
if errorlevel 2 (
    echo 无效的 CODEX_BENCH_PORT 环境变量（需为 1-65535 的整数）。
    exit /b 1
)
if not errorlevel 1 (
    start "" "%URL%"
    exit /b 0
)

where pythonw >nul 2>&1
if not errorlevel 1 (
    start "" pythonw "%~dp0server.py"
    goto :wait_ready
)
where python >nul 2>&1
if not errorlevel 1 (
    start "" /min python "%~dp0server.py"
    goto :wait_ready
)
where py >nul 2>&1
if not errorlevel 1 (
    start "" /min py -3 "%~dp0server.py"
    goto :wait_ready
)
echo 未找到 Python 运行环境（pythonw / python / py）。
exit /b 1

:wait_ready
powershell -NoProfile -Command "$p=$env:CODEX_BENCH_PORT; for ($i=0; $i -lt 40; $i++) { try { $req=[System.Net.HttpWebRequest]::Create('http://127.0.0.1:' + $p + '/api/health'); $req.Proxy=$null; $req.Timeout=1000; $res=$req.GetResponse(); $ok=([int]$res.StatusCode -eq 200); $res.Close(); if ($ok) { exit 0 } } catch {}; Start-Sleep -Milliseconds 250 }; exit 1" >nul 2>&1
if errorlevel 1 (
    echo 服务启动超时，请检查 "%~dp0server.log" 或依赖是否已安装。
    exit /b 1
)
start "" "%URL%"
exit /b 0
