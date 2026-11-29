param(
  [ValidateSet('Install','Start','Stop','Status','Disable','Preflight','Rollback')]
  [string]$Action = 'Status'
)
$ErrorActionPreference = 'Stop'
$pipelineRoot = $PSScriptRoot
$pipelineConfig = Join-Path $pipelineRoot 'config.json'
$pipelineSettings = Get-Content -LiteralPath $pipelineConfig -Raw | ConvertFrom-Json
$pipelinePython = $pipelineSettings.pythonExecutable
$pipelineController = Join-Path $pipelineRoot 'controller.py'
$pipelineState = $pipelineSettings.stateDir
$pipelineStartup = Join-Path ([Environment]::GetFolderPath('Startup')) 'CodexGroupPipeline.vbs'

function Get-PipelineStatus {
  $pipelineRaw = & $pipelinePython -X utf8 -B $pipelineController --config $pipelineConfig status
  if ($LASTEXITCODE -ne 0) { throw 'Unable to read pipeline status.' }
  return ($pipelineRaw | ConvertFrom-Json)
}
function Test-Pipeline {
  & $pipelinePython -X utf8 -B (Join-Path $pipelineRoot 'preflight.py') --config $pipelineConfig
  if ($LASTEXITCODE -ne 0) { throw 'Preflight blocked; no pipeline start.' }
}
function Start-Pipeline {
  $pipelineStatus = Get-PipelineStatus
  if ($pipelineStatus.running) { $pipelineStatus | ConvertTo-Json -Depth 8; return }
  Test-Pipeline
  $pipelinePythonw = Join-Path (Split-Path -Parent $pipelinePython) 'pythonw.exe'
  if (-not (Test-Path -LiteralPath $pipelinePythonw)) { throw 'Hidden Python runtime unavailable.' }
  $pipelineLogRoot = Join-Path $pipelineRoot 'logs'
  New-Item -ItemType Directory -Path $pipelineLogRoot -Force | Out-Null
  $pipelineStamp = Get-Date -Format 'yyyyMMdd-HHmmss-fff'
  $pipelineArguments = @('-X','utf8','-B',('"' + $pipelineController + '"'),'--config',('"' + $pipelineConfig + '"'),'run')
  Start-Process -FilePath $pipelinePythonw -ArgumentList $pipelineArguments -WindowStyle Hidden `
    -WorkingDirectory $pipelineRoot -RedirectStandardOutput (Join-Path $pipelineLogRoot ($pipelineStamp + '.out.log')) `
    -RedirectStandardError (Join-Path $pipelineLogRoot ($pipelineStamp + '.err.log')) | Out-Null
  Start-Sleep -Milliseconds 800
  $pipelineStarted = Get-PipelineStatus
  if (-not $pipelineStarted.running) { throw 'Pipeline did not acquire its worker lock; inspect logs.' }
  $pipelineStarted | ConvertTo-Json -Depth 8
}

switch ($Action) {
  'Status' { Get-PipelineStatus | ConvertTo-Json -Depth 8 }
  'Preflight' { Test-Pipeline }
  'Start' { Start-Pipeline }
  'Stop' {
    & $pipelinePython -X utf8 -B $pipelineController --config $pipelineConfig stop
    for ($pipelineWait = 0; $pipelineWait -lt 20; $pipelineWait++) {
      $pipelineStatus = Get-PipelineStatus
      if (-not $pipelineStatus.running) { break }
      Start-Sleep -Milliseconds 250
    }
    $pipelineStatus | ConvertTo-Json -Depth 8
  }
  'Install' {
    Test-Pipeline
    $pipelineScript = Join-Path $pipelineRoot 'manage_pipeline.ps1'
    $pipelineCommand = 'powershell.exe -NoProfile -ExecutionPolicy Bypass -File "' + $pipelineScript + '" -Action Start'
    $pipelineVbs = 'CreateObject("WScript.Shell").Run "' + $pipelineCommand.Replace('"','""') + '", 0, False'
    [IO.File]::WriteAllText($pipelineStartup,$pipelineVbs,[Text.Encoding]::ASCII)
    $pipelineRecord = @{ installedAt = (Get-Date).ToString('o'); mechanism = 'CurrentUserHiddenStartupVbs';
      startupFile = $pipelineStartup; pipelineRoot = $pipelineRoot; generateVideo = $false }
    $pipelineRecord | ConvertTo-Json | Set-Content -LiteralPath (Join-Path $pipelineRoot 'installation.json') -Encoding UTF8
    Start-Pipeline
  }
  'Disable' {
    & $pipelinePython -X utf8 -B $pipelineController --config $pipelineConfig stop
    if (Test-Path -LiteralPath $pipelineStartup) { Remove-Item -LiteralPath $pipelineStartup }
    @{ autostartDisabled = -not (Test-Path -LiteralPath $pipelineStartup); stopRequested = $true } | ConvertTo-Json
  }
  'Rollback' {
    $pipelineStatus = Get-PipelineStatus
    if ($pipelineStatus.running) { throw 'Stop the pipeline and wait for the current stage to finish before rollback.' }
    & $pipelinePython -X utf8 -B (Join-Path $pipelineRoot 'toolchain.py') rollback --manifest $pipelineSettings.toolchainManifest
    if ($LASTEXITCODE -ne 0) { throw 'Rollback refused; no completion claimed.' }
  }
}
