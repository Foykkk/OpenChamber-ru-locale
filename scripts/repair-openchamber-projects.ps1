<#
.SYNOPSIS
Checks and safely repairs OpenChamber project records.

.DESCRIPTION
Reads settings.json and the newest valid settings.json.bak-* from the
OpenChamber configuration directory. It never touches chat data. Repair modes
append only records that are present in the backup, point to an existing
directory, and have a matching project store.

.PARAMETER Mode
check only reports the state; auto and apply may restore eligible records.

.PARAMETER Json
Returns one machine-readable result object.
#>
# =============================================================================
# repair-openchamber-projects.ps1 - audit and safely restore project records
#   in settings.json (the metadata list; chat data is never touched)
#
# RESPONSIBILITY: compare settings.json projects against the newest valid
#   settings.json.bak-*; a record is repairable only when its id/store file
#   exists in ~/.config/openchamber/projects, the directory exists, and the id
#   is absent from the current list. Append-only repair after a verified backup.
#   MUST NOT delete or rewrite existing records, MUST NOT touch chat stores.
# CALLED BY:      ru-fix.ps1 (Project folders and metadata step; check or auto
#   mode depending on -Mode) and manually.
# ENTRY POINTS:   -Mode check|auto|apply (check = report only; auto/apply may
#   append eligible records); -Json for machine output.
# KEY OUTPUT:     marker PROJECTS_OK / PROJECTS_REPAIRED / PROJECTS_INCOMPLETE
#   + PROJECTS_COUNT/HEALTHY/INCOMPLETE_COUNT/REPAIRED_COUNT; exit 0 ok,
#   2 incomplete, 1 check failed. ru-fix.ps1 gates on ok/incompleteCount.
# STATE:          reads settings.json + newest *.bak-*, reads
#   ~/.config/openchamber/projects/*.json names; writes settings.json (only in
#   repair modes, after New-BackupCopy) and one new *.bak-<stamp> copy.
# INVARIANTS:     settings.json is written BOM-less UTF-8 with trailing newline;
#   repair is append-only from backup records that pass New-RecordCheck; a hash
#   mismatch after backup aborts the run (no half-written settings).
# MAINTENANCE:    see locale/notes/script-annotations.md.
# =============================================================================
[CmdletBinding()]
param(
    [ValidateSet('check', 'auto', 'apply')]
    [string]$Mode = 'check',

    [switch]$Json
)

Set-StrictMode -Version Latest
$ErrorActionPreference = 'Stop'

function Read-JsonFile {
    param([Parameter(Mandatory = $true)][string]$Path)

    $raw = [IO.File]::ReadAllText($Path, [Text.Encoding]::UTF8)
    return ($raw | ConvertFrom-Json)
}

function Get-ProjectStoreName {
    param([AllowNull()][string]$Id)

    if ([string]::IsNullOrWhiteSpace($Id)) {
        return $null
    }

    if ($Id -notmatch '^path_[A-Za-z0-9_-]+$') {
        return $null
    }

    return "$Id.json"
}

function Get-ProjectList {
    param([Parameter(Mandatory = $true)]$Settings)

    if ($Settings.PSObject.Properties['projects'] -and $null -ne $Settings.projects) {
        return @($Settings.projects)
    }

    return @()
}

function New-RecordCheck {
    param(
        [Parameter(Mandatory = $true)]$Record,
        [Parameter(Mandatory = $true)][string]$StoreDirectory
    )

    $id = $null
    $path = $null
    if ($Record.PSObject.Properties['id']) {
        $id = [string]$Record.id
    }
    if ($Record.PSObject.Properties['path']) {
        $path = [string]$Record.path
    }

    $storeName = Get-ProjectStoreName -Id $id
    $directoryExists = (-not [string]::IsNullOrWhiteSpace($path)) -and
        (Test-Path -LiteralPath $path -PathType Container)
    $storeExists = (-not [string]::IsNullOrWhiteSpace($storeName)) -and
        (Test-Path -LiteralPath (Join-Path $StoreDirectory $storeName) -PathType Leaf)

    return [pscustomobject]@{
        validId         = (-not [string]::IsNullOrWhiteSpace($storeName))
        directoryExists = [bool]$directoryExists
        storeExists     = [bool]$storeExists
        healthy         = ((-not [string]::IsNullOrWhiteSpace($storeName)) -and
            [bool]$directoryExists -and [bool]$storeExists)
    }
}

function Get-IdSet {
    param([Parameter(Mandatory = $true)][object[]]$Records)

    $set = @{}
    foreach ($record in $Records) {
        if ($record.PSObject.Properties['id']) {
            $id = [string]$record.id
            if (-not [string]::IsNullOrWhiteSpace($id)) {
                $set[$id] = $true
            }
        }
    }
    return $set
}

function New-BackupCopy {
    param([Parameter(Mandatory = $true)][string]$SettingsPath)

    $stamp = Get-Date -Format 'yyyyMMdd-HHmmssfff'
    $destination = "$SettingsPath.bak-$stamp"
    $suffix = 0
    while (Test-Path -LiteralPath $destination -PathType Leaf) {
        $suffix++
        $destination = "$SettingsPath.bak-$stamp-$suffix"
    }
    Copy-Item -LiteralPath $SettingsPath -Destination $destination

    $sourceHash = (Get-FileHash -LiteralPath $SettingsPath -Algorithm SHA256).Hash
    $backupHash = (Get-FileHash -LiteralPath $destination -Algorithm SHA256).Hash
    if ($sourceHash -ne $backupHash) {
        throw 'backup verification failed'
    }
}

function Write-Result {
    param([Parameter(Mandatory = $true)]$Result)

    if ($Json) {
        $Result | ConvertTo-Json -Depth 6
        return
    }

    Write-Output $Result.marker
    Write-Output ("PROJECTS_COUNT: {0}" -f $Result.projectCount)
    Write-Output ("PROJECTS_HEALTHY: {0}" -f $Result.healthyCount)
    Write-Output ("PROJECTS_INCOMPLETE_COUNT: {0}" -f $Result.incompleteCount)
    Write-Output ("PROJECTS_REPAIRED_COUNT: {0}" -f $Result.repairedCount)
}

try {
    $configDirectory = Join-Path $env:USERPROFILE '.config\openchamber'
    $settingsPath = Join-Path $configDirectory 'settings.json'
    $storeDirectory = Join-Path $configDirectory 'projects'

    if (-not (Test-Path -LiteralPath $settingsPath -PathType Leaf)) {
        throw 'settings file is missing'
    }

    $settings = Read-JsonFile -Path $settingsPath
    $currentRecords = Get-ProjectList -Settings $settings
    $backupFile = Get-ChildItem -LiteralPath $configDirectory -Filter 'settings.json.bak-*' -File -ErrorAction SilentlyContinue |
        Sort-Object LastWriteTime -Descending |
        Select-Object -First 1
    $backupSettings = $null
    if ($backupFile) {
        try {
            $backupSettings = Read-JsonFile -Path $backupFile.FullName
        } catch {
            $backupSettings = $null
        }
    }

    $healthyCount = 0
    foreach ($record in $currentRecords) {
        if ((New-RecordCheck -Record $record -StoreDirectory $storeDirectory).healthy) {
            $healthyCount++
        }
    }

    $currentIds = Get-IdSet -Records $currentRecords
    $eligibleRepairs = @()
    if ($backupSettings) {
        foreach ($backupRecord in (Get-ProjectList -Settings $backupSettings)) {
            $backupId = $null
            if ($backupRecord.PSObject.Properties['id']) {
                $backupId = [string]$backupRecord.id
            }
            if ([string]::IsNullOrWhiteSpace($backupId) -or $currentIds.ContainsKey($backupId)) {
                continue
            }

            $backupCheck = New-RecordCheck -Record $backupRecord -StoreDirectory $storeDirectory
            if ($backupCheck.healthy) {
                $eligibleRepairs += $backupRecord
                $currentIds[$backupId] = $true
            }
        }
    }

    $repairedCount = 0
    if ($Mode -ne 'check' -and $eligibleRepairs.Count -gt 0) {
        New-BackupCopy -SettingsPath $settingsPath
        $settings.projects = @($currentRecords) + @($eligibleRepairs)
        $jsonText = $settings | ConvertTo-Json -Depth 20
        [IO.File]::WriteAllText(
            $settingsPath,
            $jsonText + "`n",
            (New-Object Text.UTF8Encoding($false))
        )
        $repairedCount = $eligibleRepairs.Count
        $currentRecords = Get-ProjectList -Settings (Read-JsonFile -Path $settingsPath)
        $healthyCount = 0
        foreach ($record in $currentRecords) {
            if ((New-RecordCheck -Record $record -StoreDirectory $storeDirectory).healthy) {
                $healthyCount++
            }
        }
    }

    $incompleteCount = $currentRecords.Count - $healthyCount
    $marker = 'PROJECTS_OK'
    if ($incompleteCount -gt 0) {
        $marker = 'PROJECTS_INCOMPLETE'
    } elseif ($repairedCount -gt 0) {
        $marker = 'PROJECTS_REPAIRED'
    }

    $result = [ordered]@{
        ok                = ($incompleteCount -eq 0)
        marker            = $marker
        mode              = $Mode
        projectCount      = $currentRecords.Count
        healthyCount      = $healthyCount
        incompleteCount   = $incompleteCount
        eligibleRepairCount = $eligibleRepairs.Count
        repairedCount     = $repairedCount
        backupAvailable   = ($null -ne $backupSettings)
    }
    Write-Result -Result $result
    if ($incompleteCount -gt 0) {
        exit 2
    }
    exit 0
} catch {
    $result = [ordered]@{
        ok     = $false
        marker = 'PROJECTS_INCOMPLETE'
        error  = 'project check failed'
    }
    Write-Result -Result $result
    exit 1
}
