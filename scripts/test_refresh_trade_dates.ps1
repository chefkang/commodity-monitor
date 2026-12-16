# Synthetic regression tests. Import function definitions through the AST only:
# never execute either script's main body, scheduled tasks, refresh, or network I/O.
$ErrorActionPreference = "Stop"
$scriptRoot = Split-Path -Parent $MyInvocation.MyCommand.Path
$script:Assertions = 0

function Assert-Equal {
  param($Actual, $Expected, [string]$Message)
  if ($Actual -ne $Expected) { throw "${Message}: expected=[$Expected], actual=[$Actual]" }
  $script:Assertions += 1
}

function New-SyntheticPayload {
  param([string]$GeneratedAt, [string[]]$Dates, [string]$DeclaredDate = "")
  $items = @()
  for ($index = 0; $index -lt $Dates.Count; $index++) {
    $items += [pscustomobject]@{ material_id = "material-$index"; date = $Dates[$index] }
  }
  if (-not $DeclaredDate) { $DeclaredDate = @($Dates | Sort-Object -Descending)[0] }
  return [pscustomobject]@{
    generated_at = $GeneratedAt
    latest_trade_date = $DeclaredDate
    latest = $items
    news = @()
    summary = [pscustomobject]@{ refresh_warnings = @() }
  }
}

$healthPath = Join-Path $scriptRoot "check_refresh_health.ps1"
$triggerPath = Join-Path $scriptRoot "trigger_github_update.ps1"
$localDates = @((1..14 | ForEach-Object { "2026-12-01" }) + (1..22 | ForEach-Object { "2026-11-30" }))
$regressedDates = @((1..28 | ForEach-Object { "2026-11-25" }) + (1..8 | ForEach-Object { "2026-06-19" }))
$localFixture = New-SyntheticPayload "2026-12-01T10:04:00+08:00" $localDates
$regressedFixture = New-SyntheticPayload "2026-12-01T10:09:00+08:00" $regressedDates

foreach ($path in @($healthPath, $triggerPath)) {
  & {
    param($Path)
    $tokens = $null
    $parseErrors = $null
    $ast = [System.Management.Automation.Language.Parser]::ParseFile($Path, [ref]$tokens, [ref]$parseErrors)
    Assert-Equal @($parseErrors).Count 0 "PowerShell syntax: $Path"
    $functions = @($ast.FindAll({ param($node) $node -is [System.Management.Automation.Language.FunctionDefinitionAst] }, $false))
    foreach ($definition in $functions) { Invoke-Expression $definition.Extent.Text }
    # These tests never perform I/O; even accidental logs fail closed to a no-op.
    function Write-Log { param([string]$Message) }

    $comparison = Compare-TradeDateContent $localFixture $regressedFixture
    Assert-Equal $comparison.public_regressed $true "Later generated_at cannot hide older market dates"
    Assert-Equal $comparison.regressed_item_count 36 "All regressed material dates are counted"
    Assert-Equal $comparison.public_advanced $false "Regressed payload cannot also be advanced"

    $same = New-SyntheticPayload "2026-12-01T10:09:00+08:00" $localDates
    $same.latest[0].date = "2026-11-30"
    $comparison = Compare-TradeDateContent $localFixture $same
    Assert-Equal $comparison.public_regressed $true "Same declared latest date does not hide a single item regression"
    Assert-Equal $comparison.regressed_item_count 1 "Single-item regression is counted precisely"

    $same = New-SyntheticPayload "2026-12-01T10:09:00+08:00" $localDates
    $comparison = Compare-TradeDateContent $localFixture $same
    Assert-Equal $comparison.public_regressed $false "Equal mixed-date content is normal"
    Assert-Equal $comparison.same_item_count 36 "Equal dates remain comparable"

    $full = New-SyntheticPayload "2026-12-01T10:00:00+08:00" $localDates
    $thin = New-SyntheticPayload "2026-12-01T10:15:00+08:00" $localDates
    $full | Add-Member NoteProperty history @([pscustomobject]@{material_id="abs"; date="2026-11-01"})
    $thin | Add-Member NoteProperty history @([pscustomobject]@{material_id="abs"; date="2026-11-30"})
    Assert-Equal (Compare-TradeDateContent $full $thin).public_regressed $true "Older missing base cannot be hidden by same row count"
    $thin.history = $full.history
    Assert-Equal (Compare-TradeDateContent $full $thin).public_regressed $false "Equal history is comparable"
    $full | Add-Member NoteProperty quality_version 2
    Assert-Equal (Compare-TradeDateContent $full $thin).public_regressed $true "No rollback to legacy calculations"

    $weekendLocal = New-SyntheticPayload "2026-11-29T09:10:00+08:00" @("2026-11-27", "2026-11-26")
    $weekendPublic = New-SyntheticPayload "2026-11-29T09:15:00+08:00" @("2026-11-27", "2026-11-26")
    Assert-Equal (Compare-TradeDateContent $weekendLocal $weekendPublic).public_regressed $false "Weekend dates are compared to peer content, not calendar today"

    $earlyLocal = New-SyntheticPayload "2026-12-01T09:10:00+08:00" @("2026-11-30", "2026-11-30") "2026-12-01"
    $earlyPublic = New-SyntheticPayload "2026-12-01T09:15:00+08:00" @("2026-11-30", "2026-11-30") "2026-11-30"
    Assert-Equal (Compare-TradeDateContent $earlyLocal $earlyPublic).public_regressed $false "Early declared rollover alone does not imply actual content regression"

    $badDeclaration = New-SyntheticPayload "2026-12-01T10:09:00+08:00" $localDates "2026-11-25"
    Assert-Equal (Compare-TradeDateContent $localFixture $badDeclaration).public_regressed $true "Declared trade date cannot fall behind already observed actual item dates"

    $advanced = New-SyntheticPayload "2026-12-01T10:03:00+08:00" $localDates
    $advanced.latest[-1].date = "2026-12-01"
    $comparison = Compare-TradeDateContent $localFixture $advanced
    Assert-Equal $comparison.public_advanced $true "Actual item-date advancement beats a slightly older generation stamp"
    Assert-Equal $comparison.public_regressed $false "Only advancing equal-or-newer content is not regression"

    $mixedAdvance = New-SyntheticPayload "2026-12-01T10:10:00+08:00" $localDates
    $mixedAdvance.latest[0].date = "2026-11-29"
    $mixedAdvance.latest[-1].date = "2026-12-01"
    $comparison = Compare-TradeDateContent $localFixture $mixedAdvance
    Assert-Equal $comparison.public_regressed $true "One advancement cannot compensate for another material's regression"
    Assert-Equal $comparison.public_advanced $false "Incomparable mixed advances cannot replace the baseline"

    $missing = New-SyntheticPayload "2026-12-01T10:10:00+08:00" $localDates
    $missing.latest = @($missing.latest | Select-Object -Skip 1)
    Assert-Equal (Compare-TradeDateContent $localFixture $missing).missing_item_count 1 "A missing previously dated material requires repair"
    $missing.latest[0].date = "2026-02-30"
    Assert-Equal (Compare-TradeDateContent $localFixture $missing).missing_item_count 2 "Invalid calendar dates cannot masquerade as valid coverage"

    $noDates = [pscustomobject]@{ latest_trade_date = "2026-12-01"; latest = @() }
    $oldNoDates = [pscustomobject]@{ latest_trade_date = "2026-11-25"; latest = @() }
    Assert-Equal (Compare-TradeDateContent $noDates $oldNoDates).public_regressed $true "Declared-date fallback works when legacy payloads have no material map"

    if ([IO.Path]::GetFileName($Path) -eq "check_refresh_health.ps1") {
      $localState = $localFixture
      $publicState = $regressedFixture
      $publicState | Add-Member NoteProperty ok $true
      $publicState.generated_at = Parse-DateValue $publicState.generated_at
      $preference = Get-OpenPreference -LocalGeneratedAt (Parse-DateValue $localState.generated_at) -LocalLatestTradeDate $localState.latest_trade_date -PublicState $publicState -ToleranceMinutes 3 -LocalState $localState
      Assert-Equal $preference.preferred_source "local" "Open preference refuses newer-stamped regressed public data"
      Assert-Equal $preference.public_ahead_local $false "Regression cannot claim public ahead in status"

      $publicState = New-SyntheticPayload "2026-12-01T10:09:00+08:00" $localDates
      $publicState | Add-Member NoteProperty ok $true
      $publicState.generated_at = Parse-DateValue $publicState.generated_at
      Assert-Equal (Get-OpenPreference -LocalGeneratedAt (Parse-DateValue $localState.generated_at) -LocalLatestTradeDate $localState.latest_trade_date -PublicState $publicState -ToleranceMinutes 3 -LocalState $localState).preferred_source "public" "Equal content still permits a genuinely later generated payload"

      $schedule = [pscustomobject]@{ now = "2026-12-01T09:20:00+08:00"; before_first_refresh_of_day = $true; next_slot = "morning"; next_slot_time = "2026-12-01T10:00:00+08:00" }
      Assert-Equal (Test-FreshForSlot -GeneratedAt (Parse-DateValue "2026-12-01T09:10:00+08:00") -SlotTime (Parse-DateValue "2026-12-01T10:00:00+08:00") -LatestTradeDate "2026-12-01" -Slot "morning" -Schedule $schedule) $true "Existing early-refresh grace is preserved"
      $schedule.now = "2026-12-01T10:25:00+08:00"
      Assert-Equal (Test-FreshForSlot -GeneratedAt (Parse-DateValue "2026-12-01T09:10:00+08:00") -SlotTime (Parse-DateValue "2026-12-01T10:00:00+08:00") -LatestTradeDate "2026-12-01" -Slot "morning" -Schedule $schedule) $false "Early refresh does not skip post-slot refresh"

      # Evaluate only the owning script's pure assignments and conditional guards.
      # No main body, repair command, sync, status writer or external command runs.
      $local = New-SyntheticPayload "2026-12-01T10:04:00+08:00" $localDates
      $public = New-SyntheticPayload "2026-12-01T10:09:00+08:00" $regressedDates
      $local.generated_at = Parse-DateValue $local.generated_at
      $public.generated_at = Parse-DateValue $public.generated_at
      foreach ($payload in @($local, $public)) {
        $coverage = Get-TradeDateCoverage $payload
        foreach ($property in $coverage.PSObject.Properties) {
          $payload | Add-Member NoteProperty $property.Name $property.Value -Force
        }
        $payload | Add-Member NoteProperty ok $true
        $payload | Add-Member NoteProperty refresh_warning_count 0
      }
      $public | Add-Member NoteProperty content "synthetic-public-script"
      $slotContext = [pscustomobject]@{ now = Parse-DateValue "2026-12-01T10:25:00+08:00"; slot = "morning"; slot_time = Parse-DateValue "2026-12-01T10:00:00+08:00" }
      $PublishLagToleranceMinutes = 3
      $names = @('$localFresh', '$publicFresh', '$tradeDateComparison', '$publicBehindLocal', '$publicAheadLocal')
      foreach ($statement in $ast.EndBlock.Statements) {
        if ($statement -is [System.Management.Automation.Language.AssignmentStatementAst] -and $names -contains $statement.Left.Extent.Text) { Invoke-Expression $statement.Extent.Text }
      }
      Assert-Equal $publicBehindLocal $true "Health main decision includes content regression in public-behind state"
      Assert-Equal $publicAheadLocal $false "Health main decision forbids sync eligibility for regressed public data"
      $repairAllowed = $true
      $localRepaired = $false
      $repairGuard = @($ast.EndBlock.Statements | Where-Object { $_ -is [System.Management.Automation.Language.IfStatementAst] -and $_.Clauses[0].Item1.Extent.Text -like '*$repairAllowed -and $localFresh*' })[0].Clauses[0].Item1.Extent.Text
      Assert-Equal ([scriptblock]::Create($repairGuard).InvokeReturnAsIs()) $true "A fresh-stamped old public payload activates the actual repair guard"
      $repairAllowed = $false
      Assert-Equal ([scriptblock]::Create($repairGuard).InvokeReturnAsIs()) $false "Repair gate still suppresses action when repair is not allowed"
      $syncGuard = @($ast.EndBlock.Statements | Where-Object { $_ -is [System.Management.Automation.Language.IfStatementAst] -and $_.Clauses[0].Item1.Extent.Text -like '*$public.ok -and $publicAheadLocal*' })[0].Clauses[0].Item1.Extent.Text
      Assert-Equal ([scriptblock]::Create($syncGuard).InvokeReturnAsIs()) $false "The actual dashboard sync guard rejects regressed public content"
      $localMismatch = $false
      $taskIssues = @()
      $verdictStatement = @($ast.EndBlock.Statements | Where-Object { $_ -is [System.Management.Automation.Language.IfStatementAst] -and $_.Clauses[0].Item1.Extent.Text -eq '-not $localFresh -or $localMismatch' })[0]
      Invoke-Expression $verdictStatement.Extent.Text
      Assert-Equal $verdict "public_needs_attention" "Actual health verdict cannot report a regressed public payload healthy"
    } else {
      $localGeneratedAt = Parse-DateValue $localFixture.generated_at
      Assert-Equal (Test-PublicBehindLocal -LocalGeneratedAt $localGeneratedAt -PublicGeneratedAt (Parse-DateValue $regressedFixture.generated_at) -ToleranceMinutes 3 -LocalPayload $localFixture -PublicPayload $regressedFixture) $true "Trigger sees date regression despite a later generation stamp"

      $script:PollReadCount = 0
      $script:PollPayloads = @($regressedFixture, (New-SyntheticPayload "2026-12-01T10:10:00+08:00" $localDates))
      function Get-PublicPayload {
        $value = $script:PollPayloads[[math]::Min($script:PollReadCount, $script:PollPayloads.Count - 1)]
        $script:PollReadCount += 1
        return $value
      }
      function Start-Sleep { param([int]$Seconds) }
      $PublishLagToleranceMinutes = 3
      Assert-Equal (Wait-ForPublicCatchUp -LocalGeneratedAt $localGeneratedAt -LocalPayload $localFixture -TimeoutMinutes 1 -PollSeconds 0) $true "Catch-up succeeds only after market content is restored"
      Assert-Equal $script:PollReadCount 2 "Wait does not exit on first newer-stamped but regressed payload"

      $script:Clock = [datetime]"2026-12-01T10:10:00"
      function Get-Date { return $script:Clock }
      function Start-Sleep { param([int]$Seconds) $script:Clock = $script:Clock.AddMinutes(2) }
      $script:PollReadCount = 0
      $script:PollPayloads = @($regressedFixture)
      Assert-Equal (Wait-ForPublicCatchUp -LocalGeneratedAt $localGeneratedAt -LocalPayload $localFixture -TimeoutMinutes 1 -PollSeconds 0) $false "Timeout cannot be reported as caught up while dates still regress"

      $success = Get-RunPublishState ([pscustomobject]@{ jobs = @([pscustomobject]@{ name = "build"; status = "completed"; conclusion = "success" }, [pscustomobject]@{ name = "deploy"; status = "completed"; conclusion = "success" }) })
      Assert-Equal $success.published_success $true "Successful build and deploy recognition is preserved"
      $skipped = Get-RunPublishState ([pscustomobject]@{ jobs = @([pscustomobject]@{ name = "check"; status = "completed"; conclusion = "success" }) })
      Assert-Equal $skipped.published_success $false "Check-only workflow success still does not count as a publish"
    }
  } $path
}

Write-Host "PASS: $script:Assertions synthetic freshness assertions; no main bodies, network, refresh, publish, tasks, or internal data were used."
