# Register the finAgent scheduled tasks in Windows Task Scheduler (run once, in a normal PowerShell window).
#   Weekly : every Tuesday 09:30   (the CUR contains the full previous Mon-Sun by then)
#   Monthly: 3rd of each month 09:30 (AWS finalizes the previous month in the first ~2 days)
# Tasks run as you, only while you are signed in to Windows, and need a valid AWS SSO login
# (see README: SSO session length). Remove them with:  .\schedule_tasks.ps1 -Remove
param([switch]$Remove, [string]$WeeklyTime = "09:30", [string]$MonthlyTime = "09:30")

$runner = Join-Path $PSScriptRoot "run_report.ps1"
$tasks = @{
    "finAgent\Weekly report"  = @("/SC", "WEEKLY", "/D", "TUE", "/ST", $WeeklyTime, "weekly")
    "finAgent\Monthly report" = @("/SC", "MONTHLY", "/D", "3", "/ST", $MonthlyTime, "monthly")
}

foreach ($name in $tasks.Keys) {
    if ($Remove) {
        schtasks /Delete /TN $name /F | Out-Null
        Write-Host "removed $name"
        continue
    }
    $t = $tasks[$name]
    $kind = $t[-1]
    # schtasks needs \" around a path with spaces (Windows PowerShell 5.1 passes the argument as-is)
    $runnerArg = if ($runner -match ' ') { '\"' + $runner + '\"' } else { $runner }
    $cmd = "powershell.exe -NoProfile -ExecutionPolicy Bypass -File $runnerArg -Kind $kind -Unattended"
    schtasks /Create /TN $name $t[0] $t[1] $t[2] $t[3] $t[4] $t[5] /TR $cmd /F | Out-Null
    if ($LASTEXITCODE -eq 0) { Write-Host "scheduled $name ($($t[1]) $($t[3]) at $($t[5]))" -ForegroundColor Green }
    else { Write-Host "could not create $name" -ForegroundColor Red }
}

if (-not $Remove) {
    if (-not [Environment]::GetEnvironmentVariable("FINAGENT_GCHAT_WEBHOOK", "User")) {
        Write-Host "`nGoogle Chat webhook not set yet. Run once (then open a new window):" -ForegroundColor Yellow
        Write-Host '  setx FINAGENT_GCHAT_WEBHOOK "https://chat.googleapis.com/v1/spaces/...&token=..."'
    }
    Write-Host "Test now:  schtasks /Run /TN `"finAgent\Weekly report`"   (log in out\logs\)"
}
