# SPDX-License-Identifier: Apache-2.0
#
# Run ear2bw in Docker from PowerShell. Use it exactly like ear2bw.py: paths may be
# absolute or relative to the current directory, anywhere on the host.
#
#   .\scripts\ear2bw-docker.ps1 C:\path\to\MyApp.ear -o C:\path\to\out
#
# The wrapper mounts what the container needs:
#   the EAR's folder           -> /ear      (read-write, for the default <ear>-src output)
#   the output folder (-o)     -> /out      (created on the host first)
#   --classpath/--decompiler   -> /mnt/roN  (read-only; only if the path exists on the host,
#                                            otherwise passed through, e.g. /tibco/...)
#
# Environment:
#   EAR2BW_IMAGE    image to run (default: ear2bw:latest); built from this repo if missing
#   EAR2BW_REBUILD  set to 1 to rebuild the image before running
#   TIBCO_HOME      optional TIBCO install folder, mounted read-only at /tibco

$ErrorActionPreference = 'Stop'

$image = if ($env:EAR2BW_IMAGE) { $env:EAR2BW_IMAGE } else { 'ear2bw:latest' }
$repoDir = Split-Path -Parent $PSScriptRoot

function Fail([string]$msg) { [Console]::Error.WriteLine("error: $msg"); exit 2 }

# Absolute, normalised host path (relative paths resolve against the current location).
function Resolve-HostPath([string]$p) {
    $ExecutionContext.SessionState.Path.GetUnresolvedProviderPathFromPSPath($p)
}

if (-not (Get-Command docker -ErrorAction SilentlyContinue)) { Fail 'docker is not installed or not on PATH' }

$mounts = New-Object System.Collections.Generic.List[string]
$toolArgs = New-Object System.Collections.Generic.List[string]
$roCount = 0
$hostOut = $null
$earHostDir = $null
$earName = $null

function Add-Mount([string]$source, [string]$target, [switch]$ReadOnly) {
    $spec = "type=bind,source=$source,target=$target"
    if ($ReadOnly) { $spec += ',readonly' }
    $mounts.Add('--mount'); $mounts.Add($spec)
}

function Map-Ear([string]$p) {
    $full = Resolve-HostPath $p
    if (-not (Test-Path -LiteralPath $full -PathType Leaf)) { Fail "EAR not found: $p" }
    $script:earHostDir = Split-Path -Parent $full
    $script:earName = Split-Path -Leaf $full
    Add-Mount $script:earHostDir '/ear'
    "/ear/$($script:earName)"
}

function Map-Out([string]$p) {
    $full = Resolve-HostPath $p
    New-Item -ItemType Directory -Force -Path $full | Out-Null
    $script:hostOut = $full
    Add-Mount $full '/out'
    '/out'
}

function Map-ReadOnly([string]$p) {
    $full = Resolve-HostPath $p
    if (Test-Path -LiteralPath $full -PathType Leaf) {
        $script:roCount++
        Add-Mount (Split-Path -Parent $full) "/mnt/ro$($script:roCount)" -ReadOnly
        return "/mnt/ro$($script:roCount)/$(Split-Path -Leaf $full)"
    }
    if (Test-Path -LiteralPath $full -PathType Container) {
        $script:roCount++
        Add-Mount $full "/mnt/ro$($script:roCount)" -ReadOnly
        return "/mnt/ro$($script:roCount)"
    }
    return $p   # not a host path: assume it is already a container path (e.g. /tibco/...)
}

$earSeen = $false
for ($i = 0; $i -lt $args.Count; $i++) {
    $a = [string]$args[$i]
    switch -Regex ($a) {
        '^(-o|--output)$' {
            if ($i + 1 -ge $args.Count) { Fail "option $a needs a value" }
            $i++; $toolArgs.Add($a); $toolArgs.Add((Map-Out ([string]$args[$i]))); break
        }
        '^--output=' { $toolArgs.Add('--output=' + (Map-Out $a.Substring(9))); break }
        '^(--classpath|--decompiler)$' {
            if ($i + 1 -ge $args.Count) { Fail "option $a needs a value" }
            $i++; $toolArgs.Add($a); $toolArgs.Add((Map-ReadOnly ([string]$args[$i]))); break
        }
        '^(--classpath|--decompiler)=' {
            $name, $value = $a.Split('=', 2)
            $toolArgs.Add("$name=" + (Map-ReadOnly $value)); break
        }
        '^(--java|--javac)$' {
            if ($i + 1 -ge $args.Count) { Fail "option $a needs a value" }
            $toolArgs.Add($a); $i++; $toolArgs.Add([string]$args[$i]); break
        }
        '^-' { $toolArgs.Add($a); break }
        default {
            if (-not $earSeen) { $toolArgs.Add((Map-Ear $a)); $earSeen = $true }
            else { $toolArgs.Add($a) }
        }
    }
}

if ($env:TIBCO_HOME) {
    $tibco = Resolve-HostPath $env:TIBCO_HOME
    if (-not (Test-Path -LiteralPath $tibco -PathType Container)) { Fail "TIBCO_HOME folder not found: $($env:TIBCO_HOME)" }
    Add-Mount $tibco '/tibco' -ReadOnly
}

docker image inspect $image *> $null
if ($env:EAR2BW_REBUILD -eq '1' -or $LASTEXITCODE -ne 0) {
    Write-Host "Building $image from $repoDir ..."
    docker build -t $image $repoDir
    if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }
}

$dockerArgs = @('run', '--rm')
# On Linux/macOS PowerShell, write output files as the calling user.
if ($IsLinux -or $IsMacOS) { $dockerArgs += @('--user', "$(id -u):$(id -g)") }
# Let ear2bw report host paths instead of /ear and /out (display only).
if ($earSeen) {
    $displayOut = if ($hostOut) { $hostOut } else {
        Join-Path $earHostDir ([IO.Path]::GetFileNameWithoutExtension($earName) + '-src')
    }
    $dockerArgs += @('-e', "EAR2BW_DISPLAY_EAR=$(Join-Path $earHostDir $earName)")
    $dockerArgs += @('-e', "EAR2BW_DISPLAY_OUTPUT=$displayOut")
}
$dockerArgs += $mounts
$dockerArgs += $image
$dockerArgs += $toolArgs

docker @dockerArgs
exit $LASTEXITCODE
