# finAgent report runner (Windows PowerShell) - used by hand and by the scheduled tasks.
#   .\run_report.ps1 -Kind weekly     -> weekly leadership report (+ Google Chat card if enabled)
#   .\run_report.ps1 -Kind monthly    -> 6-month Excel + monthly dashboard (+ Google Chat card if enabled)
#   add -DryRun to only write files (never posts to Chat or sends email)
#   add -Unattended (scheduled tasks) to never open a browser: if the SSO login has expired it logs that,
#       posts a short note to Google Chat (if enabled) and exits.
param(
    [ValidateSet("weekly", "monthly")][string]$Kind = "monthly",
    [switch]$DryRun,
    [switch]$Unattended,
    [string]$SsoProfile = "finagent"
)

$ErrorActionPreference = "Continue"
Set-Location -Path $PSScriptRoot
New-Item -ItemType Directory -Force -Path .\out\logs | Out-Null
$log = ".\out\logs\$Kind`_$(Get-Date -Format yyyyMMdd_HHmm).log"
Start-Transcript -Path $log -Append | Out-Null

try {
    # 1. SSO only: stray access keys in the environment would override it
    Remove-Item Env:AWS_ACCESS_KEY_ID, Env:AWS_SECRET_ACCESS_KEY, Env:AWS_SESSION_TOKEN -ErrorAction SilentlyContinue
    $env:AWS_PROFILE = $SsoProfile

    # 2. Check the SSO login
    aws sts get-caller-identity --profile $SsoProfile *> $null
    if ($LASTEXITCODE -ne 0) {
        if ($Unattended) {
            $msg = "finAgent $Kind report skipped: the AWS SSO login for profile '$SsoProfile' has expired. Run 'aws sso login --profile $SsoProfile' on the report PC, then '.\run_report.ps1 -Kind $Kind'."
            Write-Host $msg -ForegroundColor Red
            python -m finagent.main chat --message $msg | Out-Null
            exit 2
        }
        Write-Host "SSO session expired: opening the browser to sign in..." -ForegroundColor Yellow
        aws sso login --profile $SsoProfile
        if ($LASTEXITCODE -ne 0) { throw "SSO login failed" }
    }

    # 3. Run (closed months come from cache\aggregates; only new months are downloaded)
    $jobs = if ($Kind -eq "weekly") { "weekly" } else { "history,dashboard" }
    $pyArgs = @("-m", "finagent.main", "run", "--job", $jobs)
    if ($DryRun) { $pyArgs += "--dry-run" }
    python @pyArgs
    if ($LASTEXITCODE -ne 0) { throw "finAgent $Kind run failed - see $log" }

    # 4. Show the result
    $pattern = if ($Kind -eq "weekly") { "finops_weekly_2*.html" } else { "finops_dashboard_*.html" }
    $page = Get-ChildItem .\out\$pattern | Sort-Object LastWriteTime -Descending | Select-Object -First 1
    Write-Host "`nReport: $($page.FullName)" -ForegroundColor Green
    if (-not $Unattended) { Start-Process $page.FullName }
}
catch {
    Write-Host $_ -ForegroundColor Red
    if ($Unattended) { python -m finagent.main chat --message "finAgent $Kind report failed on ${env:COMPUTERNAME}: $($_.Exception.Message). Log: $log" | Out-Null }
    exit 1
}
finally {
    Stop-Transcript | Out-Null
}
