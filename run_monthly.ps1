# Kept for convenience: same as  .\run_report.ps1 -Kind monthly  (add -Weekly to also build the weekly report)
param([switch]$Weekly, [switch]$DryRun)
$extra = @(); if ($DryRun) { $extra += "-DryRun" }
& (Join-Path $PSScriptRoot "run_report.ps1") -Kind monthly @extra
if ($Weekly) { & (Join-Path $PSScriptRoot "run_report.ps1") -Kind weekly @extra }
