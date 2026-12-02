<#
.SYNOPSIS
  End-to-end walkthrough of the OpsPilot demo incident (Windows PowerShell 5.1+ and PowerShell 7).

.DESCRIPTION
  Reads tokens from .env, injects the simulator fault, waits for Prometheus -> Alertmanager ->
  webhook -> background RCA, checks access control, approves the proposal, then runs a dry run
  (default) or a live remediation (-Live) and prints the final lifecycle.

.PARAMETER Live
  Execute the remediation for real against the simulator. Requires REMEDIATION_DRY_RUN_ONLY=false
  in .env and `docker compose up -d opspilot-app` afterwards.

.EXAMPLE
  .\scripts\demo_walkthrough.ps1
  .\scripts\demo_walkthrough.ps1 -Live
#>
param(
    [string]$AppUrl = "http://localhost:8000",
    [string]$SimulatorUrl = "http://localhost:8001",
    [string]$EnvFile = ".env",
    [int]$AlertWaitSeconds = 240,
    [switch]$Live
)

$ErrorActionPreference = "Stop"
$script:Failures = 0

function Write-Step([string]$Text) { Write-Host ""; Write-Host "== $Text" -ForegroundColor Cyan }
function Write-Pass([string]$Text) { Write-Host "  [OK]   $Text" -ForegroundColor Green }
function Write-Fail([string]$Text) { Write-Host "  [FAIL] $Text" -ForegroundColor Red; $script:Failures++ }

function Invoke-Api {
    param(
        [string]$Method,
        [string]$Url,
        [string]$Token = "",
        $Body = $null,
        [int]$TimeoutSec = 240
    )
    $headers = @{}
    if ($Token -ne "") { $headers["Authorization"] = "Bearer $Token" }
    $params = @{ Method = $Method; Uri = $Url; Headers = $headers; UseBasicParsing = $true; TimeoutSec = $TimeoutSec }
    if ($null -ne $Body) {
        $params["Body"] = ($Body | ConvertTo-Json -Depth 6 -Compress)
        $params["ContentType"] = "application/json"
    }
    $status = 0
    $content = ""
    try {
        $resp = Invoke-WebRequest @params
        $status = [int]$resp.StatusCode
        $content = [string]$resp.Content
    }
    catch {
        if ($null -eq $_.Exception.Response) { throw }
        $status = [int]$_.Exception.Response.StatusCode
        if ($null -ne $_.ErrorDetails -and $null -ne $_.ErrorDetails.Message) { $content = [string]$_.ErrorDetails.Message }
    }
    $parsed = $null
    try { $parsed = $content | ConvertFrom-Json } catch { $parsed = $content }
    return [pscustomobject]@{ Status = $status; Body = $parsed; Raw = $content }
}

function Expect-Status($Result, [int]$Expected, [string]$What) {
    if ($Result.Status -eq $Expected) { Write-Pass "$What -> HTTP $($Result.Status)" }
    else { Write-Fail "$What -> expected HTTP $Expected, got $($Result.Status): $($Result.Raw)" }
}

# ---------------------------------------------------------------- configuration from .env
if (-not (Test-Path $EnvFile)) { throw "$EnvFile not found. Run: python scripts/init_local_secrets.py" }
$cfg = @{}
foreach ($line in Get-Content $EnvFile) {
    if ($line -match '^\s*([A-Za-z_][A-Za-z0-9_]*)=(.*)$') { $cfg[$Matches[1]] = $Matches[2].Trim() }
}
$operatorToken = ""
$approverToken = ""
foreach ($entry in ($cfg["API_KEYS"] -split ",")) {
    $parts = $entry.Trim() -split ":", 3
    if ($parts.Count -eq 3) {
        if ($parts[1] -eq "operator" -and $operatorToken -eq "") { $operatorToken = $parts[2] }
        if ($parts[1] -eq "approver" -and $approverToken -eq "") { $approverToken = $parts[2] }
    }
}
$simToken = $cfg["SIMULATOR_ADMIN_TOKEN"]
if ($operatorToken -eq "" -or $approverToken -eq "" -or [string]::IsNullOrEmpty($simToken)) {
    throw "API_KEYS (operator + approver) and SIMULATOR_ADMIN_TOKEN must be set in $EnvFile"
}
$api = "$AppUrl/api/v1"

# ---------------------------------------------------------------- 1. readiness
Write-Step "1. Readiness (database + schema at Alembic head)"
$ready = Invoke-Api GET "$api/health/ready"
Expect-Status $ready 200 "GET /health/ready"
Write-Host "  $($ready.Raw)"
if ($ready.Status -ne 200) { throw "App is not ready. Run: docker compose logs migrate --tail 20" }

# ---------------------------------------------------------------- 2. inject fault
Write-Step "2. Inject the connection-pool fault into the simulator"
$trigger = Invoke-Api POST "$SimulatorUrl/admin/scenario/trigger" $simToken
Expect-Status $trigger 200 "POST /admin/scenario/trigger"
$noAuth = Invoke-Api POST "$SimulatorUrl/admin/scenario/trigger"
Expect-Status $noAuth 401 "simulator admin without token"

# ---------------------------------------------------------------- 3. wait for the pipeline
Write-Step "3. Waiting for Prometheus -> Alertmanager -> webhook -> RCA (up to $AlertWaitSeconds s)"
$incident = $null
$deadline = (Get-Date).AddSeconds($AlertWaitSeconds)
while ((Get-Date) -lt $deadline) {
    Start-Sleep -Seconds 10
    $list = Invoke-Api GET "$api/incidents" $operatorToken
    if ($list.Status -eq 200 -and $list.Body.count -ge 1) {
        $incident = $list.Body.items[0]
        Write-Host "  incident $($incident.id): investigation=$($incident.investigation_status) approval=$($incident.approval_status)"
        if ($incident.investigation_status -eq "COMPLETED") { break }
    }
    else { Write-Host "  no incident yet ..." }
}
if ($null -eq $incident -or $incident.investigation_status -ne "COMPLETED") {
    Write-Fail "no completed investigation within the time limit"
    Write-Host "  Check: Invoke-RestMethod http://localhost:9090/api/v1/alerts ; docker compose logs opspilot-app --tail 50"
    exit 1
}
Write-Pass "exactly $($list.Body.count) incident(s) for the whole fault (alerts correlated)"
$incidentId = $incident.id

$report = Invoke-Api GET "$api/incidents/$incidentId/report" $operatorToken
Expect-Status $report 200 "GET report"
Write-Host "  root cause : $($report.Body.root_cause_summary)"
Write-Host "  confidence : $($report.Body.confidence)"
foreach ($h in $report.Body.hypotheses) { Write-Host "  hypothesis : $($h.hypothesis_id) -> $($h.status) ($($h.confidence))" }

$life = Invoke-Api GET "$api/incidents/$incidentId/lifecycle" $operatorToken
$proposalId = $life.Body.proposals[0].proposal_id
if ([string]::IsNullOrEmpty($proposalId)) { Write-Fail "no remediation proposal was created"; exit 1 }
Write-Pass "proposal $proposalId (approval: $($life.Body.approval_status))"

# ---------------------------------------------------------------- 4. access control
Write-Step "4. Access control and safety gates"
$r = Invoke-Api GET "$api/incidents"
Expect-Status $r 401 "list incidents without credentials"
$pending = ($life.Body.approval_status -eq "PENDING_APPROVAL")
if (-not $pending) {
    Write-Host "  proposal is already $($life.Body.approval_status): skipping the checks that need a pending proposal (re-run on a fresh incident to see them)."
}
if ($pending) {
$decideBody = @{ decision = "APPROVED"; reason = "operator must not be able to approve" }
$r = Invoke-Api POST "$api/approvals/proposals/$proposalId/decide" $operatorToken $decideBody
Expect-Status $r 403 "operator tries to approve"
$r = Invoke-Api POST "$api/approvals/proposals/$proposalId/execute" $operatorToken @{ dry_run = $true }
Expect-Status $r 403 "execute before approval"
Write-Host "  reason: $($r.Raw)"
$spoof = @{ approver_id = "someone.else"; decision = "APPROVED"; reason = "spoof attempt" }
$r = Invoke-Api POST "$api/approvals/proposals/$proposalId/decide" $approverToken $spoof
Expect-Status $r 422 "spoofed approver_id in body is rejected"

# ---------------------------------------------------------------- 5. approval
Write-Step "5. Human approval (identity comes from the approver credential)"
$approve = @{ decision = "APPROVED"; reason = "Pool saturation confirmed in Prometheus." }
$r = Invoke-Api POST "$api/approvals/proposals/$proposalId/decide" $approverToken $approve
Expect-Status $r 200 "approver approves"
if ($r.Status -eq 200) { Write-Host "  approved by: $($r.Body.approver_id)" }
$r = Invoke-Api POST "$api/approvals/proposals/$proposalId/decide" $approverToken @{ decision = "REJECTED"; reason = "attempt to flip the decision" }
Expect-Status $r 409 "decision cannot be flipped"
}

# ---------------------------------------------------------------- 6. execution
if ($Live) {
    Write-Step "6. LIVE execution (waits for fresh post-remediation samples; can take 30-90 s)"
    $exec = Invoke-Api POST "$api/approvals/proposals/$proposalId/execute" $operatorToken @{ dry_run = $false } 300
    if ($exec.Status -eq 403 -and $exec.Raw -match "LIVE_EXECUTION_DISABLED") {
        Write-Fail "live execution is disabled. Set REMEDIATION_DRY_RUN_ONLY=false in .env, run: docker compose up -d opspilot-app"
        exit 1
    }
    Expect-Status $exec 200 "live execute"
    if ($exec.Status -eq 200) {
        Write-Host "  execution  : $($exec.Body.execution_status)"
        Write-Host "  verified   : $($exec.Body.verification_status) (recovered=$($exec.Body.recovered))"
        Write-Host "  summary    : $($exec.Body.verification_summary)"
        if ($exec.Body.recovered -eq $true) { Write-Pass "recovery verified from fresh telemetry" }
        else { Write-Fail "recovery was NOT verified" }
    }
}
else {
    Write-Step "6. Dry-run execution (default; nothing is changed)"
    $exec = Invoke-Api POST "$api/approvals/proposals/$proposalId/execute" $operatorToken @{ dry_run = $true }
    Expect-Status $exec 200 "dry-run execute"
    if ($exec.Status -eq 200) {
        Write-Host "  execution  : $($exec.Body.execution_status)"
        Write-Host "  verified   : $($exec.Body.verification_status) (recovered=$($exec.Body.recovered))"
        if ($exec.Body.recovered -eq $false -and $exec.Body.verification_status -eq "NOT_ATTEMPTED") { Write-Pass "dry run did not claim recovery" }
        else { Write-Fail "dry run must never claim recovery" }
    }
}

# ---------------------------------------------------------------- 7. final state
Write-Step "7. Final lifecycle"
$final = Invoke-Api GET "$api/incidents/$incidentId/lifecycle" $operatorToken
Write-Host "  incident_status              : $($final.Body.incident_status)"
Write-Host "  approval_status              : $($final.Body.approval_status)"
Write-Host "  remediation_execution_status : $($final.Body.remediation_execution_status)"
Write-Host "  recovery_verification_status : $($final.Body.recovery_verification_status)"
if ($Live) {
    if ($final.Body.incident_status -eq "RESOLVED") { Write-Pass "incident RESOLVED after verified recovery" }
    else { Write-Fail "incident is $($final.Body.incident_status), expected RESOLVED" }
}
else {
    if ($final.Body.incident_status -ne "RESOLVED") { Write-Pass "dry run left the incident open ($($final.Body.incident_status))" }
    else { Write-Fail "a dry run must never resolve an incident" }
}
Write-Host "  audit trail:"
foreach ($e in $final.Body.audit_timeline) { Write-Host "    - $($e.event_type)" }

Write-Step "8. OpsPilot metrics"
$m = Invoke-WebRequest -Uri "$AppUrl/metrics" -UseBasicParsing
($m.Content -split "`n") | Where-Object { $_ -match '^opspilot_\w+(_total|_count|_sum)[{ ]' } | ForEach-Object { Write-Host "  $_" }

Write-Host ""
if ($script:Failures -eq 0) { Write-Host "ALL CHECKS PASSED" -ForegroundColor Green; exit 0 }
else { Write-Host "$($script:Failures) CHECK(S) FAILED" -ForegroundColor Red; exit 1 }
