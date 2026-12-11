$ErrorActionPreference = 'Stop'
$editorScript = 'C:\Projects\comfy\simple-qwen\app.py'
$supervisorScript = 'C:\Projects\comfy\scripts\start-comfy-tunnel.ps1'
$ideogramRunner = 'C:\Projects\comfy\simple-qwen\ideogram_runner.py'
$ideogramJobs = @(Get-CimInstance Win32_Process | Where-Object { $_.Name -match '^python(w)?\.exe$' -and $_.CommandLine -and $_.CommandLine.IndexOf($ideogramRunner,[StringComparison]::OrdinalIgnoreCase) -ge 0 })
if ($ideogramJobs.Count -gt 0) { throw 'Ideogram is generating an image. Wait for it to finish and try again.' }
try {
    $queue = Invoke-RestMethod 'http://127.0.0.1:8188/queue' -TimeoutSec 3
    if (@($queue.queue_running).Count -gt 0 -or @($queue.queue_pending).Count -gt 0) {
        throw 'ComfyUI has running or queued jobs. Wait for them to finish and try again.'
    }
} catch {
    if ($_.Exception.Message -like 'ComfyUI has*') { throw }
}
$supervisors = @(Get-CimInstance Win32_Process | Where-Object { $_.Name -match '^powershell(\.exe)?$' -and $_.CommandLine -and $_.CommandLine.IndexOf($supervisorScript,[StringComparison]::OrdinalIgnoreCase) -ge 0 })
$supervisorIds = @($supervisors | ForEach-Object { $_.ProcessId })
$tunnels = @(Get-CimInstance Win32_Process -Filter "Name = 'ssh.exe'" | Where-Object { $supervisorIds -contains $_.ParentProcessId -and $_.CommandLine -match '127\.0\.0\.1:(18188|18189):127\.0\.0\.1:8188' })
$task = Get-ScheduledTask -TaskName 'ComfyUI local and tunnel' -ErrorAction SilentlyContinue
if ($task -and $task.State -eq 'Running') { Stop-ScheduledTask -TaskName 'ComfyUI local and tunnel' -ErrorAction Stop }
foreach ($p in $supervisors) { Stop-Process -Id $p.ProcessId -Force -ErrorAction SilentlyContinue }
foreach ($p in $tunnels) { Stop-Process -Id $p.ProcessId -Force -ErrorAction SilentlyContinue }
Get-CimInstance Win32_Process -Filter "Name = 'pythonw.exe'" | Where-Object { $_.CommandLine -and $_.CommandLine.IndexOf($editorScript,[StringComparison]::OrdinalIgnoreCase) -ge 0 } | ForEach-Object { Stop-Process -Id $_.ProcessId -Force -ErrorAction SilentlyContinue }
& 'C:\Projects\comfy\scripts\stop-comfy.ps1'
Write-Output 'Qwen editor, ComfyUI and its tunnels stopped.'
