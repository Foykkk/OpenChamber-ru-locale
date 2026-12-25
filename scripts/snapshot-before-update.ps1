<#
.SYNOPSIS
Pre-update gate: phase-aware snapshot of OpenChamber user data.

.DESCRIPTION
Run inside the scheduled task (or manually) when you see an OpenChamber update
notification. The script is state-aware: it compares the currently installed
version with gate-state.json (the version of the last snapshot) and reports the
phase, so the task knows what to do without extra logic:
  - PRE_UPDATE_OK   first gate run (no state yet): snapshot taken, okay to update.
  - GATE_ALREADY    version unchanged and a snapshot for it already exists:
                    backup in place, okay to update (skip with -Force to re-take).
  - GATE_UPDATED    version differs from gate-state: the update already happened;
                    a fresh snapshot of the new state is taken and the task should
                    run the post-update phase (ru-fix -Mode auto + debug runbook).
It copies %APPDATA%\OpenChamber\Local Storage\leveldb and
~/.config/openchamber/{settings,preferences}.json into a timestamped snapshot
folder, verifies each file by SHA-256, keeps the last N snapshots (default 5),
and writes gate-state.json (version + prevVersion + snapshot path).

.PARAMETER Keep
Number of snapshots to keep (default 5). Older snapshots are removed.

.PARAMETER Force
Take a new snapshot even when GATE_ALREADY applies.

.PARAMETER Json
Emit machine-readable JSON instead of human lines.

.EXAMPLE
powershell -NoProfile -ExecutionPolicy Bypass -File locale/scripts/snapshot-before-update.ps1
#>
# =============================================================================
# snapshot-before-update.ps1 - phase-aware pre-update gate (version + snapshot)
#
# RESPONSIBILITY: record the installed OpenChamber version, decide the gate phase
#   (PRE_UPDATE / ALREADY / UPDATED) by comparing it with gate-state.json, and on
#   any phase that needs it copy leveldb + settings.json + preferences.json into
#   ~/.config/openchamber/snapshots/pre-update-<stamp>/, verify by SHA-256, prune
#   beyond -Keep, write gate-state.json. MUST NOT modify the originals or trigger
#   the update itself.
# CALLED BY:      the scheduled task prompt (one chat, two phases) and manually.
# ENTRY POINTS:   -Keep <n>, -Force, -Json; default -> human marker lines.
# KEY OUTPUT:     PRE_UPDATE_OK / GATE_ALREADY / GATE_UPDATED markers (see
#                 $script:Phase logic below); exit 0. On error: ERROR: ... exit 1.
# STATE:          reads %APPDATA%\OpenChamber\Local Storage\leveldb,
#                 ~/.config/openchamber/*.json, OpenChamber.exe VersionInfo,
#                 snapshots/gate-state.json; writes snapshot dirs + gate-state.json.
# INVARIANTS:     every copied file hash-matches its source or the run throws;
#                 originals are never modified; pruning only removes snapshot
#                 dirs; gate-state.json reflects the latest run; GATE_ALREADY only
#                 when the referenced snapshot dir still exists.
# MAINTENANCE:    see locale/notes/script-annotations.md - keep this header
#                 truthful on behaviour changes; parse-check after edits.
# =============================================================================
[CmdletBinding()]
param(
    [int]$Keep = 5,
    [switch]$Force,
    [switch]$Json
)

Set-StrictMode -Version Latest
$ErrorActionPreference = 'Stop'

function Get-Sha256Hex {
    param([string]$Path)
    return (Get-FileHash -LiteralPath $Path -Algorithm SHA256).Hash.ToLowerInvariant()
}

function Copy-VerifiedFile {
    param([string]$Src, [string]$Dst)
    Copy-Item -LiteralPath $Src -Destination $Dst -Force
    if ((Get-Sha256Hex -Path $Src) -ne (Get-Sha256Hex -Path $Dst)) {
        throw "hash mismatch after copy: $Dst"
    }
}

function Copy-VerifiedDir {
    param([string]$Src, [string]$Dst)
    Copy-Item -LiteralPath $Src -Destination $Dst -Recurse -Force
    $srcCount = @(Get-ChildItem -LiteralPath $Src -Recurse -File -ErrorAction SilentlyContinue).Count
    $dstCount = @(Get-ChildItem -LiteralPath $Dst -Recurse -File -ErrorAction SilentlyContinue).Count
    if ($srcCount -ne $dstCount) {
        throw "file count mismatch after copy: $Dst (src=$srcCount dst=$dstCount)"
    }
}

function Get-OpenChamberVersion {
    # Read the installed desktop version from the executable's VersionInfo.
    # Falls back to 'unknown' if the exe is not at the standard per-user path.
    $exe = Join-Path $env:LOCALAPPDATA 'Programs\@openchamberelectron\OpenChamber.exe'
    if (Test-Path -LiteralPath $exe) {
        try {
            $v = (Get-Item -LiteralPath $exe).VersionInfo.FileVersion
            if ([string]::IsNullOrWhiteSpace($v)) { return 'unknown' }
            return $v
        } catch {
            return 'unknown'
        }
    }
    return 'unknown'
}

function Write-Utf8NoBom {
    param([string]$Path, [string]$Content)
    $enc = New-Object System.Text.UTF8Encoding($false)
    [System.IO.File]::WriteAllText($Path, $Content, $enc)
}

try {
    $cfg      = Join-Path $env:USERPROFILE '.config\openchamber'
    $ldb      = Join-Path $env:APPDATA 'OpenChamber\Local Storage\leveldb'
    $snapRoot = Join-Path $cfg 'snapshots'

    if (-not (Test-Path -LiteralPath $snapRoot)) {
        New-Item -ItemType Directory -Path $snapRoot -Force | Out-Null
    }

    # 1. Record the version and the previous gate state (if any).
    $version = Get-OpenChamberVersion
    $stateFile = Join-Path $snapRoot 'gate-state.json'
    $prevVersion = $null
    $prevSnapshot = $null
    if (Test-Path -LiteralPath $stateFile) {
        $prev = [IO.File]::ReadAllText($stateFile, [Text.Encoding]::UTF8) | ConvertFrom-Json
        if ($prev.PSObject.Properties['version']) { $prevVersion = [string]$prev.version }
        if ($prev.PSObject.Properties['snapshot']) { $prevSnapshot = [string]$prev.snapshot }
    }

    # 2. Decide the phase.
    $phase = $null
    if ($null -eq $prevVersion) {
        $phase = 'PRE_UPDATE'          # first gate run, no state yet
    } elseif ($prevVersion -eq $version) {
        # Same version: is the referenced snapshot still there (not pruned)?
        if (-not $Force -and $prevSnapshot -and (Test-Path -LiteralPath $prevSnapshot)) {
            $phase = 'ALREADY'
        } else {
            $phase = 'PRE_UPDATE'      # state matches but snapshot gone (or -Force)
        }
    } else {
        $phase = 'UPDATED'             # version changed: update already happened
    }

    # 3. Take the snapshot when the phase needs it.
    $snapDir = $null
    $files = @()
    $leveldbCopied = $false
    if ($phase -ne 'ALREADY') {
        $stamp   = Get-Date -Format 'yyyyMMdd-HHmmss'
        $snapDir = Join-Path $snapRoot "pre-update-$stamp"
        New-Item -ItemType Directory -Path $snapDir -Force | Out-Null

        if (Test-Path -LiteralPath $ldb) {
            Copy-VerifiedDir -Src $ldb -Dst (Join-Path $snapDir 'leveldb')
            $leveldbCopied = $true
            $files += [ordered]@{ name = 'leveldb'; action = 'copied' }
        } else {
            $files += [ordered]@{ name = 'leveldb'; action = 'missing' }
        }

        foreach ($name in @('settings.json', 'preferences.json')) {
            $src = Join-Path $cfg $name
            if (Test-Path -LiteralPath $src) {
                Copy-VerifiedFile -Src $src -Dst (Join-Path $snapDir $name)
                $files += [ordered]@{ name = $name; action = 'copied' }
            } else {
                $files += [ordered]@{ name = $name; action = 'missing' }
            }
        }

        # Prune old snapshots (keep newest $Keep).
        $existing = @(Get-ChildItem -LiteralPath $snapRoot -Directory -Filter 'pre-update-*' -ErrorAction SilentlyContinue |
            Sort-Object Name -Descending)
        if ($existing.Count -gt $Keep) {
            foreach ($old in ($existing | Select-Object -Skip $Keep)) {
                Remove-Item -LiteralPath $old.FullName -Recurse -Force
            }
        }

        # 4. Write the gate state (latest run): current version + what it replaced.
        $state = [ordered]@{
            version      = $version
            prevVersion  = $prevVersion
            snapshot     = $snapDir
            timestamp    = (Get-Date).ToString('o')
            leveldbCopied = $leveldbCopied
        }
        Write-Utf8NoBom -Path $stateFile -Content ($state | ConvertTo-Json -Depth 5)
    } else {
        $snapDir = $prevSnapshot
    }

    # 5. Report the phase marker.
    if ($Json) {
        [ordered]@{
            ok           = $true
            phase        = $phase
            version      = $version
            prevVersion  = $prevVersion
            snapshot     = $snapDir
            leveldb      = $leveldbCopied
            files        = $files
            stateFile    = $stateFile
        } | ConvertTo-Json -Depth 5
    } else {
        switch ($phase) {
            'PRE_UPDATE' {
                Write-Output "PRE_UPDATE_OK: version $version snapshot $snapDir - okay to update"
            }
            'ALREADY' {
                Write-Output "GATE_ALREADY: version $version snapshot $snapDir already in place - okay to update"
            }
            'UPDATED' {
                Write-Output "GATE_UPDATED: version changed $prevVersion -> $version, snapshot taken at $snapDir - update already happened, run the post-update phase"
            }
        }
    }
} catch {
    if ($Json) {
        [ordered]@{ ok = $false; error = $_.Exception.Message } | ConvertTo-Json -Depth 5
    } else {
        Write-Output "ERROR: $($_.Exception.Message)"
    }
    exit 1
}