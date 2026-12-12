$b = Get-CimInstance Win32_Battery
$c = (Get-CimInstance Win32_Processor).LoadPercentage
"bat=$($b.BatteryStatus) charge=$($b.EstimatedChargeRemaining) cpu=$c"
