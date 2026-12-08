#requires -Version 5.1
[CmdletBinding()]
param(
    [ValidateSet('Prepare', 'Finalize', 'Validate')]
    [string]$Stage = 'Prepare',
    [ValidateSet('Auto', 'Managed', 'External')]
    [string]$Mode = 'Auto',
    [string]$ConfigPath
)

Set-StrictMode -Version Latest
$ErrorActionPreference = 'Stop'
$ProgressPreference = 'SilentlyContinue'

$DefaultPrivatePort = 55432
$PostgresPackageId = 'PostgreSQL.PostgreSQL.16'

function Write-Step([string]$Message) {
    Write-Host $Message -ForegroundColor Cyan
}

function Write-WarningStep([string]$Message) {
    Write-Host $Message -ForegroundColor Yellow
}

function Fail([string]$Message) {
    throw "LightHouse database bootstrap: $Message"
}

function Get-InstallRoot {
    if ($env:LIGHTHOUSE_HOME) {
        return [IO.Path]::GetFullPath($env:LIGHTHOUSE_HOME)
    }
    return Join-Path $HOME '.lighthouse'
}

function Read-JsonConfig([string]$Path) {
    $result = @{}
    if (-not (Test-Path -LiteralPath $Path -PathType Leaf)) { return $result }
    try {
        $value = Get-Content -LiteralPath $Path -Raw -Encoding UTF8 | ConvertFrom-Json
        foreach ($property in $value.PSObject.Properties) {
            $result[$property.Name] = $property.Value
        }
    }
    catch {
        Fail "existing config.json is invalid: $($_.Exception.Message)"
    }
    return $result
}

function Write-Utf8NoBom([string]$Path, [string]$Content) {
    $encoding = New-Object Text.UTF8Encoding($false)
    [IO.File]::WriteAllText($Path, $Content, $encoding)
}

function Protect-CurrentUserFile([string]$Path) {
    if (-not (Test-Path -LiteralPath $Path)) { return }
    $identity = [Security.Principal.WindowsIdentity]::GetCurrent().Name
    & icacls.exe $Path /inheritance:r /grant:r "${identity}:(F)" | Out-Null
    if ($LASTEXITCODE -ne 0) { Fail "failed to protect the database configuration file $Path" }
}

function Save-Config([string]$Path, [hashtable]$Config) {
    $parent = Split-Path -Parent $Path
    New-Item -ItemType Directory -Force -Path $parent | Out-Null
    $temporary = Join-Path $parent ('.database-config-{0}.tmp' -f [guid]::NewGuid().ToString('N'))
    try {
        New-Item -ItemType File -Path $temporary | Out-Null
        Protect-CurrentUserFile $temporary
        Write-Utf8NoBom $temporary (($Config | ConvertTo-Json -Depth 20) + "`n")
        if (Test-Path -LiteralPath $Path -PathType Leaf) {
            Protect-CurrentUserFile $Path
            [IO.File]::Replace($temporary, $Path, [NullString]::Value)
        }
        else {
            [IO.File]::Move($temporary, $Path)
        }
    }
    finally {
        Remove-Item -LiteralPath $temporary -Force -ErrorAction SilentlyContinue
    }
}

function Get-ExternalDatabaseUrl([hashtable]$Config) {
    if ($Mode -eq 'Managed') { return '' }
    $environmentValue = [string]$env:LIGHTHOUSE_DATABASE_URL
    if ($environmentValue) {
        $environmentValue = $environmentValue.Trim()
        if ($environmentValue -notmatch '^postgres(?:ql)?://') {
            Fail 'LIGHTHOUSE_DATABASE_URL must be a postgresql:// or postgres:// URL'
        }
        return $environmentValue
    }
    if ($Mode -eq 'External') { Fail 'set LIGHTHOUSE_DATABASE_URL to the chosen PostgreSQL connection URL' }

    $managed = $Config.ContainsKey('database_managed') -and [bool]$Config['database_managed']
    if (-not $managed -and $Config.ContainsKey('database_url')) {
        $configured = ([string]$Config['database_url']).Trim()
        if ($configured) { return $configured }
    }
    return ''
}

function Get-PostgresRuntimeReport([string]$Bin) {
    $missing = New-Object System.Collections.Generic.List[string]
    $root = if ($Bin) { Split-Path -Parent $Bin } else { '' }
    $version = ''
    $pkglibDir = ''
    $shareDir = ''

    if (-not $Bin -or -not (Test-Path -LiteralPath $Bin -PathType Container)) {
        return @{
            Valid = $false
            Bin = $Bin
            Root = $root
            Version = ''
            PkglibDir = ''
            ShareDir = ''
            Missing = @('PostgreSQL 16 bin directory')
        }
    }

    foreach ($name in @(
        'psql.exe',
        'initdb.exe',
        'pg_ctl.exe',
        'pg_isready.exe',
        'createdb.exe',
        'postgres.exe',
        'pg_config.exe'
    )) {
        $path = Join-Path $Bin $name
        if (-not (Test-Path -LiteralPath $path -PathType Leaf)) {
            $missing.Add($path)
        }
    }

    $psql = Join-Path $Bin 'psql.exe'
    if (Test-Path -LiteralPath $psql -PathType Leaf) {
        try { $version = (& $psql --version 2>$null | Out-String).Trim() } catch { $version = '' }
        if ($version -notmatch 'PostgreSQL\) 16\.') {
            $missing.Add("PostgreSQL 16 psql runtime (found: $version)")
        }
    }

    $pgConfig = Join-Path $Bin 'pg_config.exe'
    if (Test-Path -LiteralPath $pgConfig -PathType Leaf) {
        try { $pkglibDir = (& $pgConfig --pkglibdir 2>$null | Out-String).Trim() } catch { $pkglibDir = '' }
        try { $shareDir = (& $pgConfig --sharedir 2>$null | Out-String).Trim() } catch { $shareDir = '' }
    }
    if (-not $pkglibDir) { $pkglibDir = Join-Path $root 'lib' }
    if (-not $shareDir) { $shareDir = Join-Path $root 'share' }

    foreach ($path in @(
        (Join-Path $pkglibDir 'dict_snowball.dll'),
        (Join-Path $pkglibDir 'plpgsql.dll'),
        (Join-Path $shareDir 'postgres.bki'),
        (Join-Path $shareDir 'postgresql.conf.sample')
    )) {
        if (-not (Test-Path -LiteralPath $path -PathType Leaf)) {
            $missing.Add($path)
        }
    }

    return @{
        Valid = ($missing.Count -eq 0)
        Bin = $Bin
        Root = $root
        Version = $version
        PkglibDir = $pkglibDir
        ShareDir = $shareDir
        Missing = @($missing)
    }
}

function Test-Postgres16([string]$Bin) {
    return [bool](Get-PostgresRuntimeReport $Bin).Valid
}

function Get-PostgresCandidateBins {
    $candidates = New-Object System.Collections.Generic.List[string]
    $psql = Get-Command psql.exe -ErrorAction SilentlyContinue
    if ($psql -and $psql.Source) {
        $candidates.Add((Split-Path -Parent $psql.Source))
    }
    if ($env:ProgramFiles) {
        $candidates.Add((Join-Path $env:ProgramFiles 'PostgreSQL\16\bin'))
    }
    if (${env:ProgramFiles(x86)}) {
        $candidates.Add((Join-Path ${env:ProgramFiles(x86)} 'PostgreSQL\16\bin'))
    }

    foreach ($registryRoot in @(
        'HKLM:\SOFTWARE\Microsoft\Windows\CurrentVersion\Uninstall\*',
        'HKLM:\SOFTWARE\WOW6432Node\Microsoft\Windows\CurrentVersion\Uninstall\*'
    )) {
        try {
            foreach ($entry in @(Get-ItemProperty $registryRoot -ErrorAction SilentlyContinue)) {
                $displayName = [string]$entry.DisplayName
                $installLocation = [string]$entry.InstallLocation
                if ($displayName -match '^PostgreSQL 16' -and $installLocation) {
                    $candidates.Add((Join-Path $installLocation 'bin'))
                }
            }
        }
        catch { }
    }

    return @($candidates | Where-Object { $_ } | Select-Object -Unique)
}

function Resolve-PostgresBin {
    foreach ($bin in @(Get-PostgresCandidateBins)) {
        if (Test-Postgres16 $bin) { return $bin }
    }
    return $null
}

function Get-IncompletePostgresReport {
    foreach ($bin in @(Get-PostgresCandidateBins)) {
        $report = Get-PostgresRuntimeReport $bin
        if ($report.Version -match 'PostgreSQL\) 16\.' -and -not $report.Valid) {
            return $report
        }
    }
    return $null
}

function Wait-Postgres16([int]$Seconds = 300) {
    $deadline = (Get-Date).AddSeconds($Seconds)
    do {
        $bin = Resolve-PostgresBin
        if ($bin) { return $bin }
        Start-Sleep -Seconds 2
    } while ((Get-Date) -lt $deadline)
    return $null
}

function Invoke-WingetPostgresInstall([bool]$Force) {
    if (-not (Get-Command winget.exe -ErrorAction SilentlyContinue)) {
        Fail 'Windows Package Manager (winget) is required to install PostgreSQL 16'
    }

    try {
        & winget.exe source update --name winget --disable-interactivity *> $null
    }
    catch { }

    $installerPassword = [guid]::NewGuid().ToString('N')
    $override = "--mode unattended --unattendedmodeui none --superpassword `"$installerPassword`" --serverport 5432"
    $wingetArguments = @(
        'install',
        '--id', $PostgresPackageId,
        '--exact',
        '--source', 'winget',
        '--silent',
        '--accept-package-agreements',
        '--accept-source-agreements',
        '--disable-interactivity',
        '--override', $override
    )
    if ($Force) { $wingetArguments += '--force' }

    & winget.exe @wingetArguments | Out-Host
    return $LASTEXITCODE
}

function Repair-Postgres16 {
    if (-not (Get-Command winget.exe -ErrorAction SilentlyContinue)) { return $false }

    Write-WarningStep 'The PostgreSQL 16 installation is incomplete; attempting an in-place repair'
    $repairHelp = ''
    try { $repairHelp = (& winget.exe repair --help 2>$null | Out-String) } catch { $repairHelp = '' }
    if ($repairHelp) {
        & winget.exe repair $PostgresPackageId --exact `
            --accept-package-agreements --accept-source-agreements `
            --disable-interactivity --force | Out-Host
        if ($LASTEXITCODE -eq 0) {
            if (Wait-Postgres16 180) { return $true }
        }
    }

    Write-WarningStep 'WinGet repair was unavailable or incomplete; forcing the signed package installer to restore missing files'
    $exitCode = Invoke-WingetPostgresInstall $true
    if ($exitCode -ne 0) { return $false }
    return [bool](Wait-Postgres16 300)
}

function Ensure-Postgres16 {
    $bin = Resolve-PostgresBin
    if ($bin) { return $bin }

    $incomplete = Get-IncompletePostgresReport
    if ($incomplete) {
        if (Repair-Postgres16) {
            $bin = Resolve-PostgresBin
            if ($bin) { return $bin }
        }
        $details = (@($incomplete.Missing) -join '; ')
        Fail "PostgreSQL 16 is installed but incomplete. Missing runtime files: $details. Reinstall PostgreSQL.PostgreSQL.16 from the winget source and rerun the installer."
    }

    Write-Step 'Installing PostgreSQL 16 runtime for the private LightHouse Database Kernel'
    $exitCode = Invoke-WingetPostgresInstall $false
    if ($exitCode -ne 0) {
        Fail "winget failed to install $PostgresPackageId from the winget source (exit $exitCode)"
    }

    $bin = Wait-Postgres16 300
    if ($bin) { return $bin }

    $incomplete = Get-IncompletePostgresReport
    if ($incomplete -and (Repair-Postgres16)) {
        $bin = Resolve-PostgresBin
        if ($bin) { return $bin }
    }

    $missing = if ($incomplete) { @($incomplete.Missing) -join '; ' } else { 'runtime did not become discoverable' }
    Fail "PostgreSQL 16 installation did not complete correctly: $missing"
}

function Test-TcpListener([int]$Port) {
    $listener = Get-NetTCPConnection -State Listen -LocalPort $Port -ErrorAction SilentlyContinue | Select-Object -First 1
    return $null -ne $listener
}

function Test-PostgresReady([string]$PgIsReady, [int]$Port) {
    & $PgIsReady -h 127.0.0.1 -p $Port *> $null
    return $LASTEXITCODE -eq 0
}

function Find-PrivatePort {
    for ($port = $DefaultPrivatePort; $port -lt ($DefaultPrivatePort + 100); $port++) {
        if (-not (Test-TcpListener $port)) { return $port }
    }
    Fail "no free private PostgreSQL port was found from $DefaultPrivatePort to $($DefaultPrivatePort + 99)"
}

function Start-PrivatePostgres(
    [string]$PostgresBin,
    [string]$DataDir,
    [string]$LogFile,
    [int]$Port
) {
    # Windows PowerShell 5.1 can turn native stderr into a terminating error.
    $ErrorActionPreference = 'Continue'
    $pgCtl = Join-Path $PostgresBin 'pg_ctl.exe'
    $pgIsReady = Join-Path $PostgresBin 'pg_isready.exe'
    & $pgCtl status -D $DataDir *> $null
    if ($LASTEXITCODE -ne 0) {
        New-Item -ItemType Directory -Force -Path (Split-Path -Parent $LogFile) | Out-Null
        & $pgCtl start -D $DataDir -l $LogFile -o "-h 127.0.0.1 -p $Port" -w
        if ($LASTEXITCODE -ne 0) {
            & $pgCtl status -D $DataDir *> $null
            if ($LASTEXITCODE -ne 0) { Fail 'failed to start the private LightHouse PostgreSQL cluster' }
        }
    }
    for ($i = 0; $i -lt 60; $i++) {
        if (Test-PostgresReady $pgIsReady $Port) { return }
        Start-Sleep -Seconds 1
    }
    Fail "private LightHouse PostgreSQL did not become ready on 127.0.0.1:$Port"
}

function Read-ManagedDatabaseFields([hashtable]$Config) {
    return @{
        database_url = $Config['database_url']
        database_managed = $true
        database_port = $Config['database_port']
        postgres_bin = $Config['postgres_bin']
        postgres_data_dir = $Config['postgres_data_dir']
    }
}

function Prepare-PrivateDatabase {
    if ([Environment]::OSVersion.Platform -ne [PlatformID]::Win32NT) {
        Fail 'the private Windows database bootstrap supports Windows only'
    }

    $installRoot = Get-InstallRoot
    $configFile = if ($ConfigPath) { [IO.Path]::GetFullPath($ConfigPath) } else { Join-Path $installRoot 'config.json' }
    $postgresRoot = Join-Path $installRoot 'postgres'
    New-Item -ItemType Directory -Force -Path $postgresRoot | Out-Null

    $lockPath = Join-Path $postgresRoot 'provision.lock'
    try {
        $lock = [IO.File]::Open($lockPath, 'OpenOrCreate', 'Write', 'None')
    }
    catch {
        Fail 'another database setup is running, or the private database directory is not writable'
    }
    try {
        Invoke-DatabasePreparation $configFile $postgresRoot (Join-Path $installRoot 'logs\postgres.log')
    }
    finally {
        $lock.Dispose()
    }
}

function Invoke-DatabasePreparation([string]$ConfigFile, [string]$PostgresRoot, [string]$PostgresLog) {
    $config = Read-JsonConfig $ConfigFile
    $managedConfigFile = Join-Path $PostgresRoot 'managed.json'
    $managed = [bool]$config['database_managed']
    $externalDatabaseUrl = Get-ExternalDatabaseUrl $config
    if ($externalDatabaseUrl) {
        if ($managed) {
            $previousPrivateConfig = Read-ManagedDatabaseFields $config
            $previousPrivateConfig['database_initialized'] = $true
            Save-Config $managedConfigFile $previousPrivateConfig
        }
        $config['database_url'] = $externalDatabaseUrl
        $config['database_managed'] = $false
        foreach ($key in @('database_port', 'postgres_bin', 'postgres_data_dir')) { $config.Remove($key) }
        Save-Config $ConfigFile $config
        Write-Step 'Using LIGHTHOUSE_DATABASE_URL or the existing explicitly configured PostgreSQL database'
        return
    }

    $privateConfig = if ($managed) { Read-ManagedDatabaseFields $config } else { Read-JsonConfig $managedConfigFile }
    $dataDir = if ($privateConfig['postgres_data_dir']) { [string]$privateConfig['postgres_data_dir'] } else { Join-Path $PostgresRoot 'data' }
    $initialized = Test-Path -LiteralPath (Join-Path $dataDir 'PG_VERSION') -PathType Leaf
    if (-not $initialized -and ($managed -or $privateConfig['database_initialized'])) {
        Fail 'the configured private data directory is missing. Restore the data directory and retry'
    }
    if ($initialized -and -not $privateConfig['database_url']) {
        Fail 'the private data directory already exists. Restore its original LightHouse database configuration and retry'
    }
    if (-not $initialized -and @(Get-ChildItem -LiteralPath $dataDir -Force -ErrorAction SilentlyContinue).Count) {
        Fail "the private data directory is not empty: $dataDir"
    }

    $postgresBin = [string]$privateConfig['postgres_bin']
    if (-not $postgresBin -or -not (Test-Postgres16 $postgresBin)) {
        $postgresBin = Ensure-Postgres16
    }
    $port = if ($initialized -and $privateConfig['database_port']) { [int]$privateConfig['database_port'] } else { Find-PrivatePort }
    if ($privateConfig['database_url']) {
        # Private clusters provisioned by LightHouse use generated hexadecimal credentials.
        $storedUrl = $null
        if (-not [Uri]::TryCreate([string]$privateConfig['database_url'], [UriKind]::Absolute, [ref]$storedUrl) -or
            $storedUrl.Scheme -ne 'postgresql' -or $storedUrl.Host -ne '127.0.0.1' -or
            $storedUrl.AbsolutePath -ne '/lighthouse' -or $storedUrl.Query -or $storedUrl.Fragment) {
            Fail 'the configured private PostgreSQL connection URL is invalid'
        }
        $credentials = [UriBuilder]::new($storedUrl)
        $databasePassword = $credentials.Password
        if ($credentials.UserName -cne 'lighthouse' -or $databasePassword -cnotmatch '^[0-9a-f]{32}$') {
            Fail 'the configured private PostgreSQL credentials are invalid'
        }
    }
    else {
        $databasePassword = [guid]::NewGuid().ToString('N')
    }
    $privateUrl = [UriBuilder]::new('postgresql', '127.0.0.1', $port, '/lighthouse')
    $privateUrl.UserName = 'lighthouse'
    $privateUrl.Password = $databasePassword
    $privateConfig['database_url'] = $privateUrl.Uri.AbsoluteUri
    $privateConfig['database_managed'] = $true
    $privateConfig['database_port'] = $port
    $privateConfig['postgres_bin'] = $postgresBin
    $privateConfig['postgres_data_dir'] = $dataDir
    $privateConfig['database_initialized'] = $initialized
    Save-Config $managedConfigFile $privateConfig

    if (-not $initialized) {
        Initialize-PrivatePostgres $postgresBin $dataDir $PostgresRoot $databasePassword $port
        $privateConfig['database_initialized'] = $true
        Save-Config $managedConfigFile $privateConfig
    }

    Start-PrivatePostgres $postgresBin $dataDir $PostgresLog $port
    Initialize-LightHouseDatabase $postgresBin $databasePassword $port
    foreach ($entry in (Read-ManagedDatabaseFields $privateConfig).GetEnumerator()) {
        $config[$entry.Key] = $entry.Value
    }
    Save-Config $ConfigFile $config
    Write-Step "Private LightHouse Database Kernel ready on 127.0.0.1:$port"
}

function Initialize-PrivatePostgres(
    [string]$PostgresBin,
    [string]$DataDir,
    [string]$PostgresRoot,
    [string]$DatabasePassword,
    [int]$Port
) {
    $ErrorActionPreference = 'Continue'
    $passwordFile = Join-Path $PostgresRoot ('.init-password-{0}' -f [guid]::NewGuid().ToString('N'))
    $previousPath = $env:PATH
    try {
        New-Item -ItemType File -Path $passwordFile -ErrorAction Stop | Out-Null
        Protect-CurrentUserFile $passwordFile
        Write-Utf8NoBom $passwordFile ($DatabasePassword + "`n")
        $env:PATH = "$PostgresBin;$previousPath"
        $initdb = Join-Path $PostgresBin 'initdb.exe'
        Write-Step "Initializing the private LightHouse Database Kernel on 127.0.0.1:$Port"
        & $initdb -D $DataDir -U lighthouse "--pwfile=$passwordFile" `
            --auth-local=scram-sha-256 --auth-host=scram-sha-256 `
            --encoding=UTF8 --locale=C
        if ($LASTEXITCODE -ne 0) {
            Fail 'initdb failed for the private LightHouse database cluster; inspect the preceding PostgreSQL diagnostic'
        }
    }
    finally {
        $env:PATH = $previousPath
        Remove-Item -LiteralPath $passwordFile -Force -ErrorAction SilentlyContinue
    }
}

function Initialize-LightHouseDatabase([string]$PostgresBin, [string]$DatabasePassword, [int]$Port) {
    $ErrorActionPreference = 'Continue'
    $psql = Join-Path $PostgresBin 'psql.exe'
    $createdb = Join-Path $PostgresBin 'createdb.exe'
    $previousPassword = $env:PGPASSWORD
    $env:PGPASSWORD = $DatabasePassword
    try {
        $exists = (& $psql -w -h 127.0.0.1 -p $Port -U lighthouse -d postgres -tAc `
            "SELECT 1 FROM pg_database WHERE datname='lighthouse'" | Out-String).Trim()
        if ($LASTEXITCODE -ne 0) { Fail 'failed to connect to the private LightHouse PostgreSQL cluster' }
        if ($exists -ne '1') {
            & $createdb -w -h 127.0.0.1 -p $Port -U lighthouse -O lighthouse lighthouse
            if ($LASTEXITCODE -ne 0) { Fail 'failed to create the private lighthouse database' }
        }
    }
    finally {
        $env:PGPASSWORD = $previousPassword
    }
}

if ($Stage -eq 'Validate') {
    Write-Output 'LightHouse private database bootstrap OK'
    return
}
if ($Stage -eq 'Prepare') {
    Prepare-PrivateDatabase
    return
}
if ($ConfigPath) { Fail 'the service can only be restarted with the active configuration' }
$serviceInstaller = Join-Path (Get-InstallRoot) 'app\install-windows-service.ps1'
& $serviceInstaller -Stage Finalize
