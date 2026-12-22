# 将 kObsidian 注册为 Windows 开机自启任务（当前用户，无需管理员）
# 用法：powershell -ExecutionPolicy Bypass -File scripts\install-task.ps1
$ErrorActionPreference = 'Stop'
$root = Split-Path -Parent (Split-Path -Parent $MyInvocation.MyCommand.Path)
$python = Join-Path $root '.venv\Scripts\python.exe'
if (-not (Test-Path $python)) { throw "未找到 $python，请先运行 start-manager.cmd 完成依赖安装" }

$action = New-ScheduledTaskAction -Execute $python -Argument '-m kobs.cli serve' -WorkingDirectory $root
$trigger = New-ScheduledTaskTrigger -AtStartup
$settings = New-ScheduledTaskSettingsSet -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries `
  -RestartCount 3 -RestartInterval (New-TimeSpan -Minutes 1) -ExecutionTimeLimit (New-TimeSpan -Days 0)
$principal = New-ScheduledTaskPrincipal -UserId "$env:USERDOMAIN\$env:USERNAME" -LogonType Interactive -RunLevel Limited

Register-ScheduledTask -TaskName 'kObsidianManager' -Action $action -Trigger $trigger `
  -Settings $settings -Principal $principal -Description 'kObsidian 知识库管理后台（后台守护 + 管理界面）' -Force | Out-Null

Write-Host '已注册计划任务 kObsidianManager（开机启动）。'
Write-Host '立即启动： Start-ScheduledTask -TaskName kObsidianManager'
Write-Host '查看状态： Get-ScheduledTask -TaskName kObsidianManager | Get-ScheduledTaskInfo'
