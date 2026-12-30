"""用 PowerShell 模拟 Windows 系统进程，不启动或结束真实服务。"""

import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
POWERSHELL = shutil.which("powershell.exe") or shutil.which("pwsh")
pytestmark = pytest.mark.skipif(not POWERSHELL, reason="缺少 PowerShell")


@pytest.mark.parametrize("mode,exit_code,stopped", [("absent", 0, False), ("other", 1, False), ("similar_path", 1, False), ("owned", 0, True)])
def test_stop_only_owns_project_process(tmp_path, mode, exit_code, stopped):
    """作用：核对停止的进程归属；tmp_path：隔离目录；mode：模拟状态；exit_code：预期退出码；stopped：是否应停止。"""
    harness = tmp_path / "harness.ps1"
    marker = tmp_path / "stopped.txt"
    harness.write_text(r'''
param([string]$TargetScript, [string]$Mode, [string]$Marker)
$script:Stopped = $false
# 作用：模拟端口状态；参数为端口、监听状态和错误处理；返回：模拟监听对象或空值。
function Get-NetTCPConnection {
    param($LocalPort, $State, $ErrorAction)
    if ($Mode -ne 'absent' -and -not $script:Stopped) { [pscustomobject]@{ OwningProcess = 123456 } }
}
# 作用：模拟进程信息；ClassName 为查询类，Filter 为进程条件；返回：可控的启动参数。
function Get-CimInstance {
    param($ClassName, $Filter)
    $pythonPath = Join-Path (Split-Path -Parent (Split-Path -Parent $TargetScript)) '.venv\Scripts\python.exe'
    $command = '"' + $pythonPath + '" -m uvicorn knowledge_qa.main:app --host 127.0.0.1 --port 8000'
    if ($Mode -eq 'other') { $command = 'python -m http.server 8000' }
    if ($Mode -eq 'similar_path') { $command = $command.Replace('python.exe', 'python.exe.backup') }
    [pscustomobject]@{ ProcessId = 123456; CommandLine = $command }
}
# 作用：记录模拟停止；Id 为目标进程号；返回：无，不停止任何真实进程。
function Stop-Process {
    param($Id)
    Set-Content -LiteralPath $Marker -Value $Id
    $script:Stopped = $true
}
& $TargetScript -Action stop
exit $LASTEXITCODE
''', encoding="utf-8-sig")
    result = subprocess.run(
        [POWERSHELL, "-NoProfile", "-ExecutionPolicy", "Bypass", "-File", str(harness),
         "-TargetScript", str(ROOT / "scripts/service.ps1"), "-Mode", mode, "-Marker", str(marker)],
        capture_output=True, encoding="utf-8", errors="replace", timeout=20, check=False,
    )
    assert result.returncode == exit_code, result.stdout + result.stderr
    assert marker.exists() == stopped
    if stopped:
        assert marker.read_text(encoding="utf-8-sig").strip() == "123456"


@pytest.mark.parametrize(("mode", "key"), [(None, ""), ("lexical", "dummy-secret"), ("hybrid", "")])
def test_start_only_launches_api(tmp_path, mode, key):
    """用隔离配置运行真实入口，仅允许模拟启动 uvicorn、检查本项目健康端点。"""
    target = tmp_path / "scripts" / "service.ps1"
    target.parent.mkdir()
    shutil.copyfile(ROOT / "scripts/service.ps1", target)
    settings = tmp_path / "src/knowledge_qa/core/settings.py"
    settings.parent.mkdir(parents=True)
    for module in (settings.parent, settings.parent.parent):
        (module / "__init__.py").touch()
    shutil.copyfile(ROOT / "src/knowledge_qa/core/settings.py", settings)
    harness = tmp_path / "start.ps1"
    harness.write_text(r'''
param([string]$TargetScript, [string]$TestPython)
function Join-Path {
    param($Path, $ChildPath)
    if ($ChildPath -eq '.venv\Scripts\python.exe') { return $TestPython }
    Microsoft.PowerShell.Management\Join-Path $Path $ChildPath
}
function Get-NetTCPConnection { return $null }
function Start-Process {
    param($FilePath, $ArgumentList, $WorkingDirectory, $WindowStyle, $RedirectStandardOutput, $RedirectStandardError)
    if ($FilePath -ne $TestPython) { throw 'unexpected executable' }
    Write-Host ('START ' + ($ArgumentList -join ' '))
}
function Invoke-RestMethod {
    param($Uri, $TimeoutSec)
    Write-Host ('REQUEST ' + $Uri)
    [pscustomobject]@{ service = 'enterprise-knowledge-qa' }
}
& $TargetScript -Action start
exit $LASTEXITCODE
''', encoding="utf-8-sig")
    env = {**os.environ, "PYTHONPATH": str(tmp_path / "src"), "DEEPSEEK_API_KEY": key}
    if mode is None:
        env.pop("RETRIEVAL_MODE", None)
    else:
        env["RETRIEVAL_MODE"] = mode
    result = subprocess.run(
        [POWERSHELL, "-NoProfile", "-ExecutionPolicy", "Bypass", "-File", str(harness),
         "-TargetScript", str(target), "-TestPython", sys.executable],
        capture_output=True, encoding="utf-8", errors="replace", timeout=20, check=False, env=env,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    assert "dummy-secret" not in result.stdout + result.stderr
    assert ("DEEPSEEK_API_KEY" in result.stdout) == (not key)
    assert ("Ollama" in result.stdout) == (mode == "hybrid")
    assert [line for line in result.stdout.splitlines() if line.startswith(("START ", "REQUEST "))] == [
        "START -m uvicorn knowledge_qa.main:app --host 127.0.0.1 --port 8000",
        "REQUEST http://127.0.0.1:8000/health",
    ]
