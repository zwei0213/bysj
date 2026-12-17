# 智能学习平台 — Windows 本地三服务启动脚本
$ErrorActionPreference = "Stop"
$Root = Split-Path -Parent $PSScriptRoot
$PythonExe = Join-Path $Root ".venv\Scripts\python.exe"
$InitScript = Join-Path $PSScriptRoot "init-prod-env.py"
$AiDir = Join-Path $Root "ai-tutor-service"
$BackendDir = Join-Path $Root "platform-backend"
$FrontendDir = Join-Path $Root "platform-frontend"

Write-Host "[0/3] 校验并初始化安全配置 (.env) ..." -ForegroundColor Yellow
& $PythonExe $InitScript --local
if ($LASTEXITCODE -ne 0) { throw "安全配置 (.env) 初始化失败 (exit code: $LASTEXITCODE)" }

Write-Host "[1/3] 启动 AI 助教与推理服务 (ai-tutor-service -> http://127.0.0.1:8001) ..." -ForegroundColor Cyan
Start-Process powershell -WorkingDirectory $AiDir -ArgumentList "-NoExit", "-Command", "..\.venv\Scripts\python.exe -m uvicorn app.main:app --host 127.0.0.1 --port 8001"

[System.Net.WebRequest]::DefaultWebProxy = New-Object System.Net.WebProxy

$aiReady = $false
$deadline = (Get-Date).AddSeconds(25)
while ((Get-Date) -lt $deadline) {
    try {
        $resp = Invoke-WebRequest -Uri "http://127.0.0.1:8001/healthz" -UseBasicParsing -TimeoutSec 2 -ErrorAction Stop
        if ($resp.StatusCode -eq 200) {
            $aiReady = $true
            break
        }
    } catch {
        Start-Sleep -Milliseconds 500
    }
}
if (-not $aiReady) {
    Write-Warning "ai-tutor-service 在 25 秒内未就绪，将继续启动 platform-backend（请检查 8001 端口窗口日志）。"
}

Write-Host "[2/3] 启动智能学习业务后端 (platform-backend -> http://127.0.0.1:8000) ..." -ForegroundColor Cyan
Start-Process powershell -WorkingDirectory $BackendDir -ArgumentList "-NoExit", "-Command", "..\.venv\Scripts\python.exe -m uvicorn app.main:app --host 127.0.0.1 --port 8000"

$backendReady = $false
$backendDeadline = (Get-Date).AddSeconds(20)
while ((Get-Date) -lt $backendDeadline) {
    try {
        $resp = Invoke-WebRequest -Uri "http://127.0.0.1:8000/healthz" -UseBasicParsing -TimeoutSec 2 -ErrorAction Stop
        if ($resp.StatusCode -eq 200) {
            $backendReady = $true
            break
        }
    } catch {
        Start-Sleep -Milliseconds 500
    }
}
if (-not $backendReady) {
    Write-Warning "platform-backend 在 20 秒内未就绪，请检查 8000 端口窗口日志。"
}

Write-Host "[3/3] 启动智能学习前端门户 (platform-frontend -> http://127.0.0.1:5173) ..." -ForegroundColor Green
Start-Process powershell -WorkingDirectory $FrontendDir -ArgumentList "-NoExit", "-Command", "pnpm run dev"

Write-Host ""
Write-Host "三端服务已启动！请访问: http://127.0.0.1:5173" -ForegroundColor Green
Write-Host "首次部署请使用上方输出的初始超级管理员账号登录管理端，或在登录页自助注册教师/学生账号。" -ForegroundColor Cyan
