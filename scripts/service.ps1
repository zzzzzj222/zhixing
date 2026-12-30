<#
.SYNOPSIS
启动或停止当前项目的本机 API。默认使用词法检索，不启动模型和搜索服务。
.PARAMETER Action
start 表示检查环境并后台启动；stop 表示仅停止本项目 API。成功退出码为 0，失败为 1。
#>
param(
    [Parameter(Mandatory = $true)]
    [ValidateSet('start', 'stop')]
    [string]$Action
)

$ErrorActionPreference = 'Stop'
[Console]::OutputEncoding = New-Object System.Text.UTF8Encoding
$ProjectRoot = Split-Path -Parent $PSScriptRoot
$Python = Join-Path $ProjectRoot '.venv\Scripts\python.exe'
$ApiUrl = 'http://127.0.0.1:8000'
$LogDirectory = Join-Path $ProjectRoot 'runtime\logs'

function Get-ApiProcess {
    <#
    .SYNOPSIS
    查找 8000 端口监听进程，确认它由本项目虚拟环境运行。
    .DESCRIPTION
    参数：无；读取脚本中的 Python 路径。返回：本项目进程或空值；其他进程占用时抛错。
    #>
    $listener = Get-NetTCPConnection -LocalPort 8000 -State Listen -ErrorAction SilentlyContinue |
        Select-Object -First 1
    if (-not $listener) { return $null }
    $apiProcess = Get-CimInstance Win32_Process -Filter ('ProcessId = ' + $listener.OwningProcess)
    # 精确匹配可执行文件及模块入口，避免把包含相似路径的其他命令当成本项目。
    $expectedCommand = '^(?:"' + [regex]::Escape($Python) + '"|' + [regex]::Escape($Python) + ')\s+-m\s+uvicorn\s+knowledge_qa\.main:app(?:\s|$)'
    if (-not $apiProcess -or $apiProcess.CommandLine -notmatch $expectedCommand) {
        throw '8000 端口被其他进程占用，未启动或停止任何服务。请先核对端口占用。'
    }
    return $apiProcess
}

function Wait-Http {
    <#
    .SYNOPSIS
    等待 HTTP 服务就绪，限制等待时间，失败时给出明确错误。
    .PARAMETER Uri
    需要检测的 HTTP 地址。
    .PARAMETER Seconds
    最多等待秒数，默认 30 秒；返回：接口 JSON；超时抛错。
    #>
    param([string]$Uri, [int]$Seconds = 30)
    $deadline = [DateTime]::UtcNow.AddSeconds($Seconds)
    while ([DateTime]::UtcNow -lt $deadline) {
        try { return Invoke-RestMethod -Uri $Uri -TimeoutSec 2 }
        catch { Start-Sleep -Milliseconds 500 }
    }
    throw "服务未在 $Seconds 秒内就绪：$Uri；请检查 runtime\logs 中的日志。"
}

try {
    Set-Location -LiteralPath $ProjectRoot
    $apiProcess = Get-ApiProcess
    if ($Action -eq 'stop') {
        if ($apiProcess) {
            # shortcut: 后台停止会直接结束进程；先等请求结束，需要平滑停机时再增加控制通道。
            Stop-Process -Id $apiProcess.ProcessId
            $deadline = [DateTime]::UtcNow.AddSeconds(5)
            while (Get-ApiProcess) {
                if ([DateTime]::UtcNow -gt $deadline) { throw '停止超时，请检查进程状态。' }
                Start-Sleep -Milliseconds 250
            }
            Write-Host '本项目 FastAPI 已停止。'
        } else {
            Write-Host '本项目 FastAPI 当前未运行，无需停止。'
        }
        Write-Host '知识库文件和工单记录已保留。'
        exit 0
    }

    if (-not (Test-Path -LiteralPath $Python -PathType Leaf)) {
        throw '缺少 .venv，请先在项目根目录执行 uv sync --extra dev --locked。'
    }
    # 只读取启动必需的非敏感字段及密钥是否存在，绝不输出密钥值。
    $configCode = 'from knowledge_qa.core.settings import Settings; import json; s=Settings(); print(json.dumps(dict(key_configured=bool(s.deepseek_api_key.get_secret_value()), retrieval_mode=s.retrieval_mode)))'
    $configJson = & $Python -X utf8 -c $configCode
    if ($LASTEXITCODE -ne 0) { throw '读取项目配置失败，请检查依赖安装和 .env 配置。' }
    $config = $configJson | ConvertFrom-Json
    if (-not $config.key_configured) {
        Write-Host '未配置 DEEPSEEK_API_KEY。需要 DeepSeek 的功能暂不可用，仍可使用规则分析、办事助手和服务台。' -ForegroundColor Yellow
    }
    if ($config.retrieval_mode -eq 'hybrid') {
        Write-Host '已选择旧版混合检索。使用知识库前请自行准备 Ollama、向量和重排模型、OpenSearch。' -ForegroundColor Yellow
    }

    New-Item -ItemType Directory -Path $LogDirectory -Force | Out-Null
    if ($apiProcess) {
        Write-Host '本项目 FastAPI 已运行，复用现有进程。'
    } else {
        Write-Host '正在启动本项目 FastAPI……'
        $env:PYTHONUTF8 = '1'
        Start-Process -FilePath $Python -ArgumentList @('-m', 'uvicorn', 'knowledge_qa.main:app', '--host', '127.0.0.1', '--port', '8000') `
            -WorkingDirectory $ProjectRoot -WindowStyle Hidden `
            -RedirectStandardOutput (Join-Path $LogDirectory 'service-out.log') `
            -RedirectStandardError (Join-Path $LogDirectory 'service-error.log') | Out-Null
    }
    $health = Wait-Http -Uri "$ApiUrl/health"
    if ($health.service -ne 'enterprise-knowledge-qa') { throw '接口响应不是本项目，请检查端口占用。' }
    Get-ApiProcess | Out-Null
    Write-Host "服务已就绪，浏览器打开：$ApiUrl/"
    Write-Host "接口文档：$ApiUrl/docs"
    Write-Host '关闭本窗口不会停止后台服务；停止时请双击项目根目录的 停止服务.cmd。'
    exit 0
} catch {
    Write-Host ('操作失败：' + $_.Exception.Message) -ForegroundColor Red
    exit 1
}
