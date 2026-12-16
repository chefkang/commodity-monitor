param(
  [ValidateSet("auto", "morning", "afternoon")]
  [string]$Slot = "auto",
  [string]$SlotTimeIso = "",
  [int]$StaleRunMinutes = 45,
  [int]$PublishLagToleranceMinutes = 3,
  [switch]$ForceDispatch,
  [int]$WaitForPublicSyncMinutes = 8,
  [int]$PollIntervalSeconds = 20
)

$ErrorActionPreference = "Stop"

$RepoRoot = Split-Path -Parent (Split-Path -Parent $MyInvocation.MyCommand.Path)
$Gh = Join-Path $RepoRoot "tools\gh\bin\gh.exe"
$WorkflowName = "Daily Commodity Monitor"
$WorkflowFile = "daily-pages.yml"
$LatestJson = Join-Path $RepoRoot "data\latest.json"
$PublicDataUrl = "https://chefkang.github.io/commodity-monitor/data.js"
$LogDir = Join-Path $RepoRoot "runtime"
$LogFile = Join-Path $LogDir "github-trigger.log"

function Write-Log {
  param([string]$Message)
  if (-not (Test-Path -LiteralPath $LogDir)) {
    New-Item -ItemType Directory -Path $LogDir | Out-Null
  }
  $stamp = Get-Date -Format "yyyy-MM-dd HH:mm:ss"
  Add-Content -LiteralPath $LogFile -Encoding UTF8 -Value "[$stamp] $Message"
}

function Parse-DateValue {
  param($Value)

  if (-not $Value) {
    return $null
  }

  try {
    return [DateTimeOffset]::Parse([string]$Value)
  } catch {
    return $null
  }
}

function Resolve-SlotReferenceTime {
  param(
    [datetime]$Now,
    [string]$ResolvedSlot,
    [string]$ExplicitSlotTimeIso
  )

  if ($ExplicitSlotTimeIso) {
    $parsed = Parse-DateValue $ExplicitSlotTimeIso
    if (-not $parsed) {
      throw "Failed to parse SlotTimeIso: $ExplicitSlotTimeIso"
    }
    return $parsed.ToLocalTime().DateTime
  }

  $candidate = if ($ResolvedSlot -eq "morning") {
    Get-Date -Year $Now.Year -Month $Now.Month -Day $Now.Day -Hour 10 -Minute 0 -Second 0
  } else {
    Get-Date -Year $Now.Year -Month $Now.Month -Day $Now.Day -Hour 15 -Minute 0 -Second 0
  }

  if ($Now -lt $candidate) {
    return $candidate.AddDays(-1)
  }

  return $candidate
}

function Get-RefreshWindowContext {
  param([datetime]$Now)

  $todayMorning = Get-Date -Year $Now.Year -Month $Now.Month -Day $Now.Day -Hour 10 -Minute 0 -Second 0
  $todayAfternoon = Get-Date -Year $Now.Year -Month $Now.Month -Day $Now.Day -Hour 15 -Minute 0 -Second 0

  return [pscustomobject]@{
    today_morning = $todayMorning
    today_afternoon = $todayAfternoon
    before_first_refresh_of_day = ($Now -lt $todayMorning)
  }
}

# Keep this content comparison identical in the health check and publish trigger.
# Market dates are compared with the other payload, never with today's calendar date.
function ConvertTo-TradeDateKey {
  param($Value)

  $text = ([string]$Value).Trim()
  $parsed = [datetime]::MinValue
  if ([datetime]::TryParseExact($text, "yyyy-MM-dd", [Globalization.CultureInfo]::InvariantCulture, [Globalization.DateTimeStyles]::None, [ref]$parsed)) {
    return $parsed.ToString("yyyy-MM-dd")
  }
  return $null
}

function Get-TradeDateIndex {
  param($Payload)

  $index = @{}
  if ($Payload) {
    foreach ($item in @($Payload.latest)) {
      $id = ([string]$item.material_id).Trim()
      $date = ConvertTo-TradeDateKey $item.date
      if ($id -and $date -and (-not $index.ContainsKey($id) -or $date -gt $index[$id])) {
        $index[$id] = $date
      }
    }
  }
  return $index
}

function Test-HistoryRegression {
  param($LocalPayload, $PublicPayload)
  if (-not $LocalPayload -or -not $PublicPayload) { return $false }
  if ([int]$LocalPayload.quality_version -gt [int]$PublicPayload.quality_version) { return $true }
  if (-not $LocalPayload.history) { return $false }
  if (-not $PublicPayload.history) { return $true }
  $cutoff = ConvertTo-TradeDateKey $PublicPayload.summary.history_start_date
  $stamp = Parse-DateValue $PublicPayload.generated_at
  if ($stamp) {
    $window = $stamp.AddDays(-180).ToString("yyyy-MM-dd")
    if (-not $cutoff -or $cutoff -gt $window) { $cutoff = $window }
  } else { $cutoff = "" }
  $keys = @{}
  foreach ($r in $PublicPayload.history) {
    if ($r.material_id -and $r.date) { $keys["$($r.material_id)|$($r.date)"] = $true }
  }
  foreach ($r in $LocalPayload.history) {
    if ($r.date -ge $cutoff -and -not $keys.ContainsKey("$($r.material_id)|$($r.date)")) { return $true }
  }
  return $false
}

function Compare-TradeDateContent {
  param($LocalPayload, $PublicPayload)

  $localDates = Get-TradeDateIndex -Payload $LocalPayload
  $publicDates = Get-TradeDateIndex -Payload $PublicPayload
  $regressed = @()
  $missing = @()
  $advanced = @()
  $sameCount = 0
  foreach ($id in @($localDates.Keys | Sort-Object)) {
    if (-not $publicDates.ContainsKey($id)) {
      $missing += $id
    } elseif ($publicDates[$id] -lt $localDates[$id]) {
      $regressed += [pscustomobject]@{ material_id = $id; local_date = $localDates[$id]; public_date = $publicDates[$id] }
    } elseif ($publicDates[$id] -gt $localDates[$id]) {
      $advanced += [pscustomobject]@{ material_id = $id; local_date = $localDates[$id]; public_date = $publicDates[$id] }
    } else {
      $sameCount += 1
    }
  }

  $localLatest = ConvertTo-TradeDateKey $LocalPayload.latest_trade_date
  $publicLatest = ConvertTo-TradeDateKey $PublicPayload.latest_trade_date
  $declaredBehind = [bool]($localLatest -and $publicLatest -and $publicLatest -lt $localLatest)
  $declaredAhead = [bool]($localLatest -and $publicLatest -and $publicLatest -gt $localLatest)
  # A declared current trade date may precede individual source rollover in the
  # morning. When material dates are available, their actual content is decisive.
  $localActualLatest = @($localDates.Values | Sort-Object -Descending | Select-Object -First 1)
  $declaredContentBehind = ($declaredBehind -and ($localDates.Count -eq 0 -or ($localActualLatest.Count -gt 0 -and $localActualLatest[0] -gt $publicLatest)))
  $lostHistory = Test-HistoryRegression $LocalPayload $PublicPayload
  $isRegressed = ($lostHistory -or $regressed.Count -gt 0 -or $missing.Count -gt 0 -or $declaredContentBehind)
  $isAdvanced = (-not $isRegressed -and ($advanced.Count -gt 0 -or ($localDates.Count -eq 0 -and $declaredAhead)))
  return [pscustomobject]@{
    history_regressed = $lostHistory
    public_regressed = $isRegressed
    public_advanced = $isAdvanced
    local_dated_item_count = $localDates.Count
    public_dated_item_count = $publicDates.Count
    compared_item_count = $sameCount + $regressed.Count + $advanced.Count
    regressed_item_count = $regressed.Count
    missing_item_count = $missing.Count
    advanced_item_count = $advanced.Count
    same_item_count = $sameCount
    declared_latest_trade_date_behind = $declaredBehind
    regressed_items = @($regressed)
    missing_material_ids = @($missing)
    advanced_items = @($advanced)
  }
}

function Get-LocalPayload {
  if (-not (Test-Path -LiteralPath $LatestJson)) {
    return $null
  }

  try {
    $payload = Get-Content -LiteralPath $LatestJson -Raw -Encoding UTF8 | ConvertFrom-Json
    return $payload
  } catch {
    Write-Log "WARN: failed to parse local latest.json payload: $($_.Exception.Message)"
    return $null
  }
}

function Get-PublicPayload {
  try {
    $stamp = Get-Date -Format "yyyyMMddHHmmss"
    $response = Invoke-WebRequest -Uri "${PublicDataUrl}?ts=$stamp" -UseBasicParsing -TimeoutSec 30
    $match = [regex]::Match($response.Content, "(?s)window\.COMMODITY_MONITOR_DATA\s*=\s*(\{.*\})\s*;")
    if (-not $match.Success) {
      return $null
    }
    $payload = $match.Groups[1].Value | ConvertFrom-Json
    return $payload
  } catch {
    Write-Log "WARN: failed to read public payload: $($_.Exception.Message)"
    return $null
  }
}

function Get-LocalGeneratedAt {
  return Parse-DateValue (Get-LocalPayload).generated_at
}

function Get-PublicGeneratedAt {
  return Parse-DateValue (Get-PublicPayload).generated_at
}

function Test-PublicBehindLocal {
  param(
    $LocalGeneratedAt,
    $PublicGeneratedAt,
    [int]$ToleranceMinutes,
    $LocalPayload = $null,
    $PublicPayload = $null
  )

  $contentComparison = Compare-TradeDateContent -LocalPayload $LocalPayload -PublicPayload $PublicPayload
  if ($contentComparison.public_regressed) { return $true }
  if ($contentComparison.public_advanced) { return $false }

  if (-not $LocalGeneratedAt) {
    return $false
  }

  if (-not $PublicGeneratedAt) {
    return $true
  }

  return $PublicGeneratedAt.UtcDateTime -lt $LocalGeneratedAt.UtcDateTime.AddMinutes(-$ToleranceMinutes)
}

function Get-SlotRuns {
  param([datetime]$SlotUtc)

  $runsJson = & $Gh run list --workflow $WorkflowName --limit 20 --json databaseId,status,conclusion,createdAt,updatedAt,event,url
  if ($LASTEXITCODE -ne 0) {
    Write-Log "ERROR: failed to query workflow runs."
    throw "Failed to query workflow runs."
  }

  $runs = @()
  foreach ($run in ($runsJson | ConvertFrom-Json)) {
    $runs += $run
  }

  return @(
    $runs | Where-Object {
      ([DateTimeOffset]::Parse([string]$_.createdAt)).UtcDateTime -ge $SlotUtc -and
      ($_.event -eq "schedule" -or $_.event -eq "workflow_dispatch")
    }
  )
}

function Get-RunDetails {
  param([long]$RunId)

  $runJson = & $Gh run view $RunId --json databaseId,status,conclusion,createdAt,updatedAt,event,url,jobs
  if ($LASTEXITCODE -ne 0) {
    Write-Log "WARN: failed to inspect workflow run $RunId."
    return $null
  }

  try {
    return $runJson | ConvertFrom-Json
  } catch {
    Write-Log "WARN: failed to parse workflow run details for ${RunId}: $($_.Exception.Message)"
    return $null
  }
}

function Get-RunPublishState {
  param($Run)

  $jobs = @($Run.jobs)
  $build = $jobs | Where-Object { $_.name -eq "build" } | Select-Object -First 1
  $deploy = $jobs | Where-Object { $_.name -eq "deploy" } | Select-Object -First 1

  $buildSuccess = [bool]($build -and $build.status -eq "completed" -and $build.conclusion -eq "success")
  $deploySuccess = [bool]($deploy -and $deploy.status -eq "completed" -and $deploy.conclusion -eq "success")

  return [pscustomobject]@{
    build_status = if ($build) { "$($build.status)/$($build.conclusion)" } else { "missing" }
    deploy_status = if ($deploy) { "$($deploy.status)/$($deploy.conclusion)" } else { "missing" }
    published_success = ($buildSuccess -and $deploySuccess)
  }
}

function Wait-ForPublicCatchUp {
  param(
    $LocalGeneratedAt,
    $LocalPayload = $null,
    [int]$TimeoutMinutes,
    [int]$PollSeconds
  )

  if (-not $LocalGeneratedAt -or $TimeoutMinutes -le 0) {
    return $false
  }

  Write-Log "Waiting up to ${TimeoutMinutes}m for public market dates and generated_at to catch up with local $LocalGeneratedAt."
  $deadline = (Get-Date).AddMinutes($TimeoutMinutes)

  do {
    Start-Sleep -Seconds $PollSeconds
    $publicPayload = Get-PublicPayload
    $publicGeneratedAt = Parse-DateValue $publicPayload.generated_at
    if ($publicPayload -and -not (Test-PublicBehindLocal -LocalGeneratedAt $LocalGeneratedAt -PublicGeneratedAt $publicGeneratedAt -ToleranceMinutes $PublishLagToleranceMinutes -LocalPayload $LocalPayload -PublicPayload $publicPayload)) {
      Write-Log "Public market content caught up; generated_at: $publicGeneratedAt"
      return $true
    }
  } while ((Get-Date) -lt $deadline)

  $latestPublicGeneratedAt = $publicGeneratedAt
  Write-Log "WARN: public market dates or generated_at still have not caught up after ${TimeoutMinutes}m. public=$latestPublicGeneratedAt local=$LocalGeneratedAt"
  return $false
}

if (-not (Test-Path -LiteralPath $Gh)) {
  Write-Log "ERROR: GitHub CLI not found at $Gh"
  throw "GitHub CLI not found: $Gh"
}

$now = Get-Date
if ($Slot -eq "auto") {
  $Slot = if ($now.Hour -lt 12) { "morning" } else { "afternoon" }
}

$windowContext = Get-RefreshWindowContext -Now $now
$slotTime = Resolve-SlotReferenceTime -Now $now -ResolvedSlot $Slot -ExplicitSlotTimeIso $SlotTimeIso

$slotUtc = $slotTime.ToUniversalTime()
Set-Location -LiteralPath $RepoRoot

$localPayload = Get-LocalPayload
$publicPayload = Get-PublicPayload
$localGeneratedAt = Parse-DateValue $localPayload.generated_at
$publicGeneratedAt = Parse-DateValue $publicPayload.generated_at
$tradeDateComparison = Compare-TradeDateContent -LocalPayload $localPayload -PublicPayload $publicPayload
$publicBehindLocal = Test-PublicBehindLocal -LocalGeneratedAt $localGeneratedAt -PublicGeneratedAt $publicGeneratedAt -ToleranceMinutes $PublishLagToleranceMinutes -LocalPayload $localPayload -PublicPayload $publicPayload

if (-not $ForceDispatch -and $slotTime -gt $now) {
  Write-Log "$Slot slot reference time $($slotTime.ToString('yyyy-MM-dd HH:mm:ss')) is still in the future; skipping publish trigger."
  exit 0
}

if (-not $ForceDispatch -and $windowContext.before_first_refresh_of_day -and -not $publicBehindLocal) {
  Write-Log "Before today's first refresh window and public is not behind local; skipping publish trigger."
  exit 0
}

$slotRuns = Get-SlotRuns -SlotUtc $slotUtc
Write-Log "$Slot slot check: force_dispatch=$ForceDispatch local_generated_at=$localGeneratedAt public_generated_at=$publicGeneratedAt public_behind_local=$publicBehindLocal regressed_items=$($tradeDateComparison.regressed_item_count) missing_items=$($tradeDateComparison.missing_item_count) slot_runs=$(@($slotRuns).Count)"

$success = $null
$nonPublishingSuccess = $null
$completedSuccessRuns = @(
  $slotRuns |
    Where-Object { $_.status -eq "completed" -and $_.conclusion -eq "success" } |
    Sort-Object { [DateTimeOffset]::Parse([string]$_.createdAt) } -Descending
)

foreach ($candidate in $completedSuccessRuns) {
  $details = Get-RunDetails -RunId ([long]$candidate.databaseId)
  if (-not $details) {
    continue
  }

  $publishState = Get-RunPublishState -Run $details
  if ($publishState.published_success) {
    $success = [pscustomobject]@{
      run = $details
      publish_state = $publishState
    }
    break
  }

  if (-not $nonPublishingSuccess) {
    $nonPublishingSuccess = [pscustomobject]@{
      run = $details
      publish_state = $publishState
    }
  }
}

if ($nonPublishingSuccess) {
  Write-Log "$Slot slot found a completed success record $($nonPublishingSuccess.run.databaseId), but publish jobs were not successful (build=$($nonPublishingSuccess.publish_state.build_status), deploy=$($nonPublishingSuccess.publish_state.deploy_status)). Ignoring it."
}

if ($success) {
  if (-not $publicBehindLocal -and -not $ForceDispatch) {
    Write-Log "$Slot slot already has a successful publish run: $($success.run.databaseId) $($success.run.url)"
    exit 0
  }

  if ($ForceDispatch) {
    Write-Log "$Slot slot already has a successful run, but a forced repair was requested. Forcing a publish retry."
  } else {
    Write-Log "$Slot slot already has a successful run, but public market dates or generated_at still lag local. Retrying publish. regressed_items=$($tradeDateComparison.regressed_item_count) missing_items=$($tradeDateComparison.missing_item_count)"
  }
}

$active = $slotRuns | Where-Object { $_.status -ne "completed" } | Select-Object -First 1
if ($active) {
  $createdAt = [DateTimeOffset]::Parse([string]$active.createdAt)
  $ageMinutes = [math]::Round(($now.ToUniversalTime() - $createdAt.UtcDateTime).TotalMinutes, 1)
  if ($ageMinutes -lt $StaleRunMinutes) {
    Write-Log "$Slot slot already has an active run: $($active.databaseId) $($active.url) age=${ageMinutes}m"
    if ($publicBehindLocal -and (Wait-ForPublicCatchUp -LocalGeneratedAt $localGeneratedAt -LocalPayload $localPayload -TimeoutMinutes $WaitForPublicSyncMinutes -PollSeconds $PollIntervalSeconds)) {
      exit 0
    }
    exit 0
  }

  Write-Log "$Slot slot has a stale active run older than ${StaleRunMinutes}m: $($active.databaseId) $($active.url). Requesting cancellation."
  & $Gh run cancel $($active.databaseId)
  if ($LASTEXITCODE -ne 0) {
    Write-Log "ERROR: failed to cancel stale run $($active.databaseId)."
    throw "Failed to cancel stale run $($active.databaseId)."
  }

  $cancelled = $false
  for ($attempt = 1; $attempt -le 6; $attempt++) {
    Start-Sleep -Seconds 10
    $stateJson = & $Gh run view $($active.databaseId) --json status,conclusion
    if ($LASTEXITCODE -ne 0) {
      Write-Log "WARN: failed to re-check stale run $($active.databaseId) after cancel request."
      continue
    }
    $state = $stateJson | ConvertFrom-Json
    if ($state.status -eq "completed") {
      $cancelled = $true
      break
    }
  }

  if (-not $cancelled) {
    Write-Log "WARN: stale run $($active.databaseId) is still active after cancel request; skip retrigger for now."
    exit 0
  }

  Write-Log "Stale run $($active.databaseId) finished after cancellation; continuing with retrigger."
}

Write-Log "$Slot slot has no successful or active run since $($slotTime.ToString('yyyy-MM-dd HH:mm:ss')); triggering $WorkflowFile."
& $Gh workflow run $WorkflowFile --ref main
if ($LASTEXITCODE -ne 0) {
  Write-Log "ERROR: failed to trigger $WorkflowFile."
  throw "Failed to trigger $WorkflowFile."
}
Write-Log "$Slot slot trigger submitted."

if ($publicBehindLocal) {
  Wait-ForPublicCatchUp -LocalGeneratedAt $localGeneratedAt -LocalPayload $localPayload -TimeoutMinutes $WaitForPublicSyncMinutes -PollSeconds $PollIntervalSeconds | Out-Null
}
