# Local release driver. Shares the remote transaction with deploy-v4.sh.
param(
    [Alias("LocalCheck")][switch]$DryRun,
    [switch]$Status,
    [switch]$Rollback,
    [string]$ReleaseId = "",
    [switch]$Migrate,
    [switch]$SkipHealth,
    [switch]$MigrateStorage,
    [string]$Message = "",
    [ValidateSet('push','pull','off')][string]$ConfigSync = 'push',
    [ValidateSet('server','local')][string]$EnvSource = 'server',
    [switch]$Plan,
    [string]$HostAlias = "",
    [string]$RemoteDir = "",
    [int]$KeepReleases = 4
)
$ErrorActionPreference = "Stop"
$OutputEncoding = [System.Text.UTF8Encoding]::new($false)
function Invoke-Native([string]$Description, [scriptblock]$Command) {
    & $Command
    if ($LASTEXITCODE -ne 0) { throw "$Description (exit $LASTEXITCODE)" }
}
$Mode = "deploy"
if ($Status) { $Mode = "status" }
if ($Rollback) { $Mode = "rollback" }
if ($Migrate) { $Mode = "migrate" }
if (([int]$Status.IsPresent + [int]$Rollback.IsPresent + [int]$Migrate.IsPresent) -gt 1) { throw "Choose only one action" }
if ($DryRun -and ($Mode -ne "deploy" -or $SkipHealth)) { throw "DryRun supports deployment preview only" }
if ($SkipHealth -and $Mode -notin @("deploy", "migrate")) { throw "SkipHealth supports deploy/migrate only" }
if ($ReleaseId -and -not $Rollback) { throw "ReleaseId requires Rollback" }
if ($ReleaseId -and $ReleaseId -cnotmatch '^[0-9]{8}-[0-9]{6}(-[a-f0-9]{12})?(-baseline)?$') { throw "Invalid release id" }
if ($KeepReleases -lt 2 -or $KeepReleases -gt 100) { throw "KeepReleases must be 2..100" }
if ($Plan -and ($Mode -ne 'deploy' -or $DryRun -or $SkipHealth -or $ConfigSync -eq 'off')) { throw 'Plan requires a normal synchronization deployment' }
if ($SkipHealth -and $ConfigSync -ne 'off') { throw 'SkipHealth requires ConfigSync off' }
if ($MigrateStorage) {
    if ($Mode -notin @('deploy', 'migrate') -or $SkipHealth -or $Plan) { throw 'Storage migration requires deployment and health checks' }
    if ($PSBoundParameters.ContainsKey('ConfigSync') -and $ConfigSync -ne 'off') { throw 'Storage migration retains server configuration; use ConfigSync off' }
    $ConfigSync = 'off'
}
$SyncOperation = ''
$SyncTargetDigest = ''
$SelectedEnvSource = $EnvSource
if ($ConfigSync -ne 'off' -and $PSBoundParameters.ContainsKey('EnvSource')) {
    throw 'EnvSource is for ConfigSync off; normal synchronization includes root .env'
}
$SyncPython = ''
$Version = ""
$ScriptDir = Split-Path -Parent $MyInvocation.MyCommand.Path
$ProjectRoot = Split-Path -Parent (Split-Path -Parent $ScriptDir)
$SshArgs = @('-o', 'StrictHostKeyChecking=accept-new', '-o', 'BatchMode=yes', '-o', 'ConnectTimeout=15', '-o', 'ServerAliveInterval=15', '-o', 'ServerAliveCountMax=3')
$Id = [DateTime]::UtcNow.ToString('yyyyMMdd-HHmmss') + '-' + [Guid]::NewGuid().ToString('N').Substring(0, 12)
$Temp = Join-Path ([System.IO.Path]::GetTempPath()) "quickquip-$Id"
Push-Location $ProjectRoot
try {
    $connectionPython = @('.venv/Scripts/python.exe', '.venv/bin/python', 'python3', 'python') |
        Where-Object { Get-Command $_ -ErrorAction SilentlyContinue } | Select-Object -First 1
    if (-not $connectionPython) { throw 'Local Python environment required' }
    $connection = & $connectionPython -m quickquip.config_sync.deployment connection --root $ProjectRoot
    if ($LASTEXITCODE -ne 0) { throw 'Cannot read root .env deployment connection' }
    $defaults = "$connection".Split(' ')
    if (-not $HostAlias) { $HostAlias = $defaults[0] }
    if (-not $RemoteDir) { $RemoteDir = $defaults[1] }
    $Incoming = "$RemoteDir/.deploy/incoming/$Id"
    if ($RemoteDir -cnotmatch '^/[a-zA-Z0-9_./-]+$' -or $RemoteDir -eq '/' -or $RemoteDir.Contains('/../')) { throw "Invalid absolute deployment root" }
    if ($HostAlias -cnotmatch '^[a-zA-Z0-9_][a-zA-Z0-9_.@-]*$') { throw "Invalid SSH alias" }
    if (Test-Path -PathType Container 'prod/prod.example') { throw 'Nested prod/prod.example; initialize prod again' }
    foreach ($file in @('remote-deploy-v4.sh', 'deploy-state.py')) {
        if (-not (Test-Path (Join-Path "$ScriptDir/server" $file))) { throw "Missing $file" }
    }
    if ($Mode -in @('deploy', 'migrate')) {
        if ($EnvSource -eq 'local' -and -not (Test-Path '.env')) { throw 'Root .env missing' }
        if (-not $DryRun -and $ConfigSync -ne 'off') {
            $SyncPython = @('.venv/Scripts/python.exe', '.venv/bin/python', 'python3', 'python') |
                Where-Object { Get-Command $_ -ErrorAction SilentlyContinue } | Select-Object -First 1
            if (-not $SyncPython) { throw 'Local Python environment required for configuration sync' }
            if ($Plan) {
                Invoke-Native 'configuration plan' { & $SyncPython -m quickquip.config_sync.deployment plan --root $ProjectRoot --mode $ConfigSync --host-alias $HostAlias --remote-dir $RemoteDir }
                return
            }
        }
        $versionLine = Select-String -Path 'pyproject.toml' -Pattern '^version = "(.+)"$' | Select-Object -First 1
        if (-not $versionLine) { throw 'Cannot parse project version from pyproject.toml' }
        $Version = $versionLine.Matches[0].Groups[1].Value
        if ($Version -cnotmatch '^[0-9]+(\.[0-9]+){2}([-+][0-9A-Za-z.]+)*$') { throw "Invalid project version: $Version" }
        $pnpm = Get-Command pnpm.cmd, pnpm.exe, pnpm -ErrorAction SilentlyContinue | Select-Object -First 1
        if (-not $pnpm) { throw 'Install pnpm and put it on PATH' }
        Push-Location frontend
        try {
            Invoke-Native 'frontend dependencies' { & $pnpm.Source install --frozen-lockfile }
            Invoke-Native 'frontend build' { & $pnpm.Source build }
        } finally { Pop-Location }
        $entries = @(Get-Content (Join-Path $ScriptDir 'deploy-manifest.txt'))
        foreach ($item in $entries) {
            if ($item -cnotmatch '^[a-zA-Z0-9_./-]+$' -or $item.StartsWith('/') -or $item.Contains('..')) { throw 'Invalid manifest entry' }
            if (-not (Test-Path $item)) { throw "Missing manifest entry: $item" }
        }
        if (Test-Path -PathType Container 'skills') { $entries += 'skills' }
        if (Test-Path -PathType Container 'skills.example') {
            # Preset skill drift report (best-effort): prints missing/diverged
            # preset skills and the sync command; never blocks the deployment.
            $syncPy = $null
            foreach ($candidate in @((Join-Path '.venv' 'Scripts/python.exe'), 'python', 'py')) {
                if (Get-Command $candidate -ErrorAction SilentlyContinue) { $syncPy = $candidate; break }
            }
            if ($syncPy) {
                # Honor "never blocks" even when a profile opts into native
                # command error preference (PS 7.3+).
                & {
                    $PSNativeCommandUseErrorActionPreference = $false
                    & $syncPy scripts/maintenance/sync_preset_skills.py --check
                }
            }
        }
        if (-not $DryRun -and $ConfigSync -ne 'off') {
            $syncPrep = & $SyncPython -m quickquip.config_sync.deployment deploy-prepare --root $ProjectRoot --mode $ConfigSync --host-alias $HostAlias --remote-dir $RemoteDir --print-target-digest
            if ($LASTEXITCODE -ne 0) { throw 'Configuration preparation failed; inspect sync status' }
            $syncParts = "$syncPrep".Trim().Split(' ', [System.StringSplitOptions]::RemoveEmptyEntries)
            $SyncOperation = if ($syncParts.Count -ge 1) { $syncParts[0] } else { '' }
            $SyncTargetDigest = if ($syncParts.Count -ge 2) { $syncParts[1] } else { '' }
            if ($SyncOperation -cnotmatch '^[a-f0-9]{32}$') { throw 'Configuration preparation failed; inspect sync status' }
            if ($SyncTargetDigest -and $SyncTargetDigest -cnotmatch '^[a-f0-9]{64}$') { throw 'Invalid synchronization target digest' }
            $SelectedEnvSource = 'sync'
            Write-Host "Configuration operation: $SyncOperation"
        }
        New-Item -ItemType Directory $Temp | Out-Null
        $List = Join-Path $Temp 'manifest.txt'
        $Archive = Join-Path $Temp 'release.tar.gz'
        [System.IO.File]::WriteAllText($List, (($entries -join "`n") + "`n"), [System.Text.UTF8Encoding]::new($false))
        $tarExcludes = @(
            '--exclude=__pycache__',
            '--exclude=*.pyc',
            '--exclude=config/llm.toml',
            '--exclude=config/managed',
            '--exclude=config/managed/**',
            '--exclude=llm_about/identities.yaml',
            '--exclude=llm_about/[0-9]*/identities.yaml',
            '--exclude=*.db',
            '--exclude=*.db-wal',
            '--exclude=*.db-shm',
            '--exclude=*.egg-info',
            '--exclude=*.dist-info',
            '--exclude=*.pyo',
            '--exclude=.pytest_cache',
            '--exclude=.mypy_cache',
            '--exclude=.ruff_cache'
        )
        Invoke-Native 'release archive' { tar @tarExcludes -czf $Archive -T $List }
        if ($DryRun) {
            Invoke-Native 'archive preview' { tar -tzf $Archive }
            Write-Host 'Preview complete; frontend built locally, temporary archive removed, no remote connection or upload.'
            Write-Host "Version identity for this release: v$Version+build.<server build time>"
            return
        }
    }
    Invoke-Native 'remote prerequisites and exclusive staging' {
        ssh @SshArgs $HostAlias "command -v rsync >/dev/null && command -v flock >/dev/null && docker compose version >/dev/null && umask 077 && mkdir -p '$RemoteDir/.deploy/incoming' && chmod 700 '$RemoteDir/.deploy' '$RemoteDir/.deploy/incoming' && mkdir '$Incoming'"
    }
    Invoke-Native 'runner upload' {
        scp @SshArgs (Join-Path "$ScriptDir/server" 'remote-deploy-v4.sh') (Join-Path "$ScriptDir/server" 'deploy-state.py') "${HostAlias}:$Incoming/"
    }
    if ($Mode -in @('deploy', 'migrate')) {
        Invoke-Native 'archive upload' { scp @SshArgs $Archive "${HostAlias}:$Incoming/release.tar.gz" }
        $shared = @('scripts/ops/check_bot.sh', 'scripts/ops/cron_check_bot.sh')
        if ($SelectedEnvSource -eq 'local') {
            $shared += '.env'
        }
        foreach ($item in @('prod/sendkey.env', 'prod/hooks/deployment.sh', 'data/fonts/NotoSansSC-Regular.ttf', 'data/tieba/storage_state.json', 'scripts/ops/host_metrics_collector.py')) {
            if ($ConfigSync -ne 'off' -and $item -eq 'prod/sendkey.env') { continue }
            if (Test-Path $item) { $shared += $item }
        }
        foreach ($item in $shared) {
            $parent = if ($item.Contains('/')) { $item.Substring(0, $item.LastIndexOf('/')) } else { '' }
            Invoke-Native 'private shared staging' { ssh @SshArgs $HostAlias "umask 077; mkdir -p '$Incoming/shared/$parent'" }
            Invoke-Native 'shared upload' { scp @SshArgs $item "${HostAlias}:$Incoming/shared/$item" }
        }
    }
    $skip = if ($SkipHealth) { '1' } else { '0' }
    $storage = if ($MigrateStorage) { '1' } else { '0' }
    $encodedNote = [Convert]::ToBase64String([System.Text.Encoding]::UTF8.GetBytes($Message))
    Invoke-Native 'launch (if uncertain, inspect operation log before retrying)' {
        ssh @SshArgs $HostAlias "DEPLOY_VERSION='$Version' DEPLOY_NOTE_B64='$encodedNote' DETACH=1 MIGRATE_STORAGE=$storage SKIP_HEALTH=$skip ENV_SOURCE='$SelectedEnvSource' CONFIG_SYNC_PROTOCOL=2 CONFIG_SYNC='$ConfigSync' SYNC_OPERATION='$SyncOperation' SYNC_TARGET_DIGEST='$SyncTargetDigest' bash '$Incoming/remote-deploy-v4.sh' '$RemoteDir' '$Id' '$KeepReleases' '$Mode' '$ReleaseId'"
    }
    $Log = "$RemoteDir/.deploy/$Id.log"
    $ExitFile = "$RemoteDir/.deploy/$Id.exit"
    $attempts = 0
    while ($true) {
        ssh @SshArgs $HostAlias "while [ ! -f '$ExitFile' ]; do sleep 1; done & watcher=`$!; tail -n +1 -f --pid=`$watcher '$Log'; wait `$watcher"
        if ($LASTEXITCODE -eq 0) { break }
        $attempts++
        if ($attempts -gt 20) { throw "Connection lost; remote action may continue: $Log" }
        Start-Sleep -Seconds 5
    }
    $code = ssh @SshArgs $HostAlias "cat '$ExitFile'"
    if ($LASTEXITCODE -ne 0) { throw "Remote action failed (exit $code): $Log" }
    if ($SyncOperation) {
        Invoke-Native 'configuration acknowledgement; resume if interrupted' {
            & $SyncPython -m quickquip.config_sync.deployment deploy-finish --root $ProjectRoot --operation $SyncOperation --host-alias $HostAlias --remote-dir $RemoteDir
        }
    }
    if (-not $SyncOperation -and "$code".Trim() -ne '0') { throw "Remote action failed (exit $code): $Log" }
    Write-Host "$Mode complete. Status: scripts/deploy/deploy-v4.ps1 -Status -HostAlias $HostAlias -RemoteDir $RemoteDir"
} finally {
    if (Test-Path $Temp) { Remove-Item -Recurse -Force $Temp }
    Pop-Location
}
