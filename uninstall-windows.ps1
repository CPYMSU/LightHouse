#requires -Version 5.1
[CmdletBinding()]
param(
    [switch]$KeepConfig
)

Set-StrictMode -Version Latest
$ErrorActionPreference = 'Stop'

$TaskName = 'LightHouse'
$InstallRoot = if ($env:LIGHTHOUSE_HOME) { [IO.Path]::GetFullPath($env:LIGHTHOUSE_HOME) } else { Join-Path $HOME '.lighthouse' }
$BinDir = Join-Path $InstallRoot 'bin'
$ConfigFile = Join-Path $InstallRoot 'config.json'
$VenvPython = Join-Path $InstallRoot 'venv\Scripts\python.exe'

function Read-ManagedDatabaseConfig([string]$Path) {
    if (-not (Test-Path -LiteralPath $Path -PathType Leaf)) { return $null }
    $config = Get-Content -LiteralPath $Path -Raw -Encoding UTF8 | ConvertFrom-Json
    $managed = $config.PSObject.Properties['database_managed']
    if ($managed -and $managed.Value -eq $true) { return $config }
    return $null
}

function Stop-ManagedDatabase($Config) {
    # Windows PowerShell 5.1 may turn native stderr into a terminating error.
    $ErrorActionPreference = 'Continue'
    $dataDir = [string]$Config.postgres_data_dir
    if (-not $dataDir -or -not (Test-Path -LiteralPath $dataDir -PathType Container)) { return }
    $hasPidFile = Test-Path -LiteralPath (Join-Path $dataDir 'postmaster.pid')
    if (-not $hasPidFile -and -not (Test-Path -LiteralPath (Join-Path $dataDir 'PG_VERSION'))) { return }
    $pgCtl = Join-Path ([string]$Config.postgres_bin) 'pg_ctl.exe'
    if (-not (Test-Path -LiteralPath $pgCtl -PathType Leaf)) {
        if ($hasPidFile) {
            throw 'The private database may still be running and pg_ctl.exe is missing.'
        }
        return
    }
    & $pgCtl status -D $dataDir *> $null
    if ($LASTEXITCODE -eq 3) { return }
    if ($LASTEXITCODE -ne 0) { throw 'Could not determine whether the private database is running.' }
    Write-Host 'Stopping the private LightHouse PostgreSQL cluster' -ForegroundColor Cyan
    & $pgCtl stop -D $dataDir -m fast -w *> $null
    if ($LASTEXITCODE -ne 0) { throw 'The private database did not stop cleanly.' }
}

if (Test-Path -LiteralPath $VenvPython -PathType Leaf) {
    Write-Host 'Stopping additional managed LightHouse instances' -ForegroundColor Cyan
    $previousHome = $env:LIGHTHOUSE_HOME
    try {
        $env:LIGHTHOUSE_HOME = $InstallRoot
        & $VenvPython -c "from lighthouse.instances import list_instances, stop_instance; [stop_instance(item.id, force=True) for item in list_instances() if item.id != 'default']" 2>$null
    }
    catch {
        Write-Warning "Could not stop every additional instance cleanly: $($_.Exception.Message)"
    }
    finally {
        if ($null -eq $previousHome) {
            Remove-Item Env:LIGHTHOUSE_HOME -ErrorAction SilentlyContinue
        }
        else {
            $env:LIGHTHOUSE_HOME = $previousHome
        }
    }
}

Write-Host 'Removing the LightHouse Windows background task' -ForegroundColor Cyan
try { Stop-ScheduledTask -TaskName $TaskName -ErrorAction SilentlyContinue } catch { }
try { Unregister-ScheduledTask -TaskName $TaskName -Confirm:$false -ErrorAction SilentlyContinue } catch { }

# A former private cluster may still be running after switching to an external database.
try {
    $managedConfig = Read-ManagedDatabaseConfig $ConfigFile
    if (-not $managedConfig -and -not $KeepConfig) {
        $postgresRoot = Join-Path $InstallRoot 'postgres'
        $ownedDataDir = Join-Path $postgresRoot 'data'
        $previous = Read-ManagedDatabaseConfig (Join-Path $postgresRoot 'managed.json')
        if ($previous -and (Test-Path -LiteralPath $ownedDataDir -PathType Container)) {
            $storedDataDir = [IO.Path]::GetFullPath([string]$previous.postgres_data_dir)
            if ($storedDataDir -ine [IO.Path]::GetFullPath($ownedDataDir)) {
                throw 'The former private database is outside the expected LightHouse data path.'
            }
            foreach ($path in @($InstallRoot, $postgresRoot, $ownedDataDir)) {
                if ((Get-Item -LiteralPath $path -Force).Attributes -band [IO.FileAttributes]::ReparsePoint) {
                    throw 'The former private database path contains a link.'
                }
            }
            $managedConfig = $previous
        }
    }
    if ($managedConfig) { Stop-ManagedDatabase $managedConfig }
}
catch {
    if (-not $KeepConfig) {
        throw "LightHouse preserved the installation directory because the private database could not be checked or stopped: $($_.Exception.Message)"
    }
    Write-Warning "Could not inspect or stop the private database cleanly: $($_.Exception.Message)"
}

$userPath = [Environment]::GetEnvironmentVariable('Path', 'User')
if ($userPath) {
    $filtered = @($userPath -split ';' | Where-Object {
        $_ -and $_.TrimEnd('\') -ine $BinDir.TrimEnd('\')
    }) -join ';'
    [Environment]::SetEnvironmentVariable('Path', $filtered, 'User')
}

if ($KeepConfig) {
    Write-Host 'Removing application files while preserving config, encrypted secrets, instance records and private database data' -ForegroundColor Cyan
    foreach ($name in @('app', 'venv', 'bin', 'logs', 'start-server.ps1')) {
        Remove-Item -LiteralPath (Join-Path $InstallRoot $name) -Recurse -Force -ErrorAction SilentlyContinue
    }
}
else {
    Write-Host 'Removing LightHouse application files, managed instances, private database and user-bound encrypted secrets' -ForegroundColor Cyan
    Remove-Item -LiteralPath $InstallRoot -Recurse -Force -ErrorAction SilentlyContinue
    $secretRoot = Join-Path $env:LOCALAPPDATA 'LightHouse\secrets'
    Remove-Item -LiteralPath $secretRoot -Recurse -Force -ErrorAction SilentlyContinue
}

Write-Host 'LightHouse was removed. External PostgreSQL installations and databases were left untouched.' -ForegroundColor Green
