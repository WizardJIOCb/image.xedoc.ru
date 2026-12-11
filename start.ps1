param([switch]$NoBrowser)
$ErrorActionPreference = 'Stop'
try {
    $task = Get-ScheduledTask -TaskName 'ComfyUI local and tunnel' -ErrorAction Stop
    if ($task.State -ne 'Running') { Start-ScheduledTask -TaskName 'ComfyUI local and tunnel' -ErrorAction Stop }
} catch {
    Write-Output 'Could not start the ComfyUI tunnel task; starting local ComfyUI directly.'
}
try { $null = Invoke-WebRequest 'http://127.0.0.1:8188/system_stats' -TimeoutSec 2 -UseBasicParsing } catch { & 'C:\Projects\comfy\scripts\start-comfy.ps1' }
try { $null = Invoke-WebRequest 'http://127.0.0.1:8195/' -TimeoutSec 2 -UseBasicParsing } catch {
    Start-Process -FilePath 'C:\Projects\comfy\ComfyUI\.venv\Scripts\pythonw.exe' -ArgumentList 'C:\Projects\comfy\simple-qwen\app.py' -WorkingDirectory 'C:\Projects\comfy\simple-qwen' -WindowStyle Hidden
}
for ($attempt = 0; $attempt -lt 30; $attempt++) {
    try { $null = Invoke-WebRequest 'http://127.0.0.1:8195/' -TimeoutSec 2 -UseBasicParsing; break } catch { Start-Sleep -Seconds 1 }
}
if ($attempt -eq 30) { throw 'Editor did not start. Check ComfyUI.' }
if (-not $NoBrowser) { Start-Process 'http://127.0.0.1:8195/' }
