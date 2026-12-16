<#
.SYNOPSIS
    Install the AuctionGoblin addon into the WoW Forever AddOns folder.

.DESCRIPTION
    Mirrors addon/AuctionGoblin into <WoW>/_forever_/Interface/AddOns/AuctionGoblin:
    new and changed files are copied, files no longer in the repo are removed,
    and an existing Data.lua (the collector's real prices) is always kept.

.PARAMETER WowPath
    The World of Warcraft folder (the one containing _forever_), or the AddOns
    folder itself. Found automatically when omitted.

.EXAMPLE
    powershell -ExecutionPolicy Bypass -File scripts\install-addon.ps1
.EXAMPLE
    powershell -ExecutionPolicy Bypass -File scripts\install-addon.ps1 -WowPath "D:\Games\World of Warcraft"
#>
param([string]$WowPath)

$ErrorActionPreference = 'Stop'
$source = Join-Path $PSScriptRoot '..\addon\AuctionGoblin' | Resolve-Path

function Get-AddOnsDir([string]$dir) {
    if ((Split-Path $dir -Leaf) -eq 'AddOns') { return (Resolve-Path $dir).Path }
    $candidate = Join-Path $dir '_forever_\Interface\AddOns'
    if (Test-Path $candidate -PathType Container) { return (Resolve-Path $candidate).Path }
    return $null
}

$roots = @()
if ($WowPath) {
    $roots += $WowPath
} else {
    foreach ($key in 'HKLM:\SOFTWARE\WOW6432Node\Blizzard Entertainment\World of Warcraft',
                     'HKLM:\SOFTWARE\Blizzard Entertainment\World of Warcraft') {
        $install = (Get-ItemProperty $key -ErrorAction SilentlyContinue).InstallPath
        if ($install) { $roots += $install, (Split-Path $install.TrimEnd('\')) }  # may point at a _flavor_ subfolder
    }
    $roots += "${env:ProgramFiles(x86)}\World of Warcraft", "$env:ProgramFiles\World of Warcraft"
    foreach ($drive in Get-PSDrive -PSProvider FileSystem) {
        $roots += "$($drive.Root)World of Warcraft", "$($drive.Root)Games\World of Warcraft"
    }
}

$addons = $null
foreach ($root in $roots | Select-Object -Unique) {
    if ($root -and (Test-Path $root)) {
        $addons = Get-AddOnsDir $root
        if ($addons) { break }
    }
}
if (-not $addons) {
    Write-Error "Could not find the WoW Forever AddOns folder. Pass it with -WowPath `"<path to World of Warcraft>`"."
}

$target = Join-Path $addons 'AuctionGoblin'
New-Item -ItemType Directory -Force $target | Out-Null

$copied = 0
foreach ($file in Get-ChildItem $source -Recurse -File) {
    $rel = $file.FullName.Substring($source.Path.Length).TrimStart('\')
    $dest = Join-Path $target $rel
    if ($rel -eq 'Data.lua' -and (Test-Path $dest)) { continue }  # keep the collector's real prices
    New-Item -ItemType Directory -Force (Split-Path $dest) | Out-Null
    Copy-Item $file.FullName $dest -Force
    $copied++
}

$removed = 0
foreach ($file in Get-ChildItem $target -Recurse -File) {
    $rel = $file.FullName.Substring($target.Length).TrimStart('\')
    if ($rel -ne 'Data.lua' -and -not (Test-Path (Join-Path $source $rel))) {
        Remove-Item $file.FullName -Force
        $removed++
    }
}

Write-Host "Installed AuctionGoblin to $target ($copied copied, $removed stale removed, Data.lua kept)."
Write-Host "Type /reload in game to load it."
