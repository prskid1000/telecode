# tools/bench_sampler.ps1 <dir>: every 2 s GPU power W, util %, temp C, SM clock, llama-server CPU seconds and pid -> <dir>/samples.csv
param([Parameter(Mandatory=$true)][string]$Dir)
$out = Join-Path $Dir "samples.csv"
if (-not (Test-Path $out)) { "time,power_w,gpu_util,temp_c,sm_mhz,srv_cpu_s,srv_pid" | Out-File -Encoding ascii $out }
while ($true) {
    $g = (& nvidia-smi --query-gpu=power.draw,utilization.gpu,temperature.gpu,clocks.sm --format=csv,noheader,nounits) -replace ' ', ''
    $p = Get-Process llama-server -ErrorAction SilentlyContinue | Select-Object -First 1
    $cpu = if ($p) { [math]::Round($p.CPU, 1) } else { "" }
    $id = if ($p) { $p.Id } else { "" }
    "$((Get-Date).ToString('yyyy-MM-ddTHH:mm:ss')),$g,$cpu,$id" | Out-File -Append -Encoding ascii $out
    Start-Sleep -Seconds 2
}
