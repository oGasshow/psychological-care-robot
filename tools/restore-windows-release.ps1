param(
    [string]$Directory = $PSScriptRoot,
    [switch]$Download
)

$ErrorActionPreference = 'Stop'
$folder = (Resolve-Path -LiteralPath $Directory).Path
$release = 'https://github.com/oGasshow/psychological-care-robot/releases/download/windows-portable-20261222'
$expectedHash = 'd126fca21c681b69279d4a6f3910ed8f02c7f267c3d2e47016ccd84ce0e08803'
$expectedSize = 3890381483L
$partSize = 64000000L
$partCount = [int][Math]::Ceiling($expectedSize / $partSize)
$archive = 'project01-windows-complete-20261222.zip'
$output = Join-Path $folder $archive

function Download-Asset([string]$Name, [long]$Size) {
    $path = Join-Path $folder $Name
    if (Test-Path -LiteralPath $path -PathType Leaf) { return }
    $partial = "$path.download"
    $existing = Get-Item -LiteralPath $partial -ErrorAction SilentlyContinue
    if ($null -ne $existing -and $Size -gt 0 -and $existing.Length -gt $Size) {
        throw "Partial download exceeds the expected size: $partial"
    }
    if ($null -eq $existing -or $Size -le 0 -or $existing.Length -lt $Size) {
        $transfer = @('--fail', '--location', '--retry', '3', '--output', $partial)
        if ($Size -gt 0) { $transfer += @('--continue-at', '-') }
        & curl.exe @transfer "$release/$Name"
        if ($LASTEXITCODE -ne 0) { throw "Download interrupted: $Name. Run this command again to resume." }
    }
    if ($Size -gt 0 -and (Get-Item -LiteralPath $partial).Length -ne $Size) {
        throw "Incomplete download: $Name"
    }
    Move-Item -LiteralPath $partial -Destination $path
}

function Check-Archive([string]$Path) {
    return (Get-Item -LiteralPath $Path).Length -eq $expectedSize -and
        (Get-FileHash -Algorithm SHA256 -LiteralPath $Path).Hash -eq $expectedHash
}

if (Test-Path -LiteralPath $output) {
    if (!(Check-Archive $output)) { throw "Existing ZIP does not match the release: $output" }
    Write-Output "Verified: $output"
    exit 0
}

$manifestName = 'windows-complete-manifest.json'
if ($Download) { Download-Asset $manifestName 0 }
$manifest = Get-Content -LiteralPath (Join-Path $folder $manifestName) -Raw -Encoding UTF8 | ConvertFrom-Json
if ($manifest.archive -cne $archive -or $manifest.sha256 -ne $expectedHash -or
    $manifest.bytes -ne $expectedSize -or @($manifest.parts).Count -ne $partCount) {
    throw 'The manifest does not match this Windows release.'
}

$parts = for ($number = 1; $number -le $partCount; $number++) {
    $part = $manifest.parts[$number - 1]
    $name = '{0}.part{1:00}' -f $archive, $number
    $size = [Math]::Min($partSize, $expectedSize - $partSize * ($number - 1))
    if ($part.name -cne $name -or $part.bytes -ne $size -or $part.sha256 -notmatch '\A[a-fA-F0-9]{64}\z') {
        throw "Unexpected part metadata: $name"
    }
    if ($Download) { Download-Asset $name $size }
    $path = Join-Path $folder $name
    if ((Get-Item -LiteralPath $path).Length -ne $size -or
        (Get-FileHash -Algorithm SHA256 -LiteralPath $path).Hash -ne $part.sha256) {
        throw "Part failed verification: $name. Download that part again."
    }
    $path
}

$pending = "$output.assembling"
if (Test-Path -LiteralPath $pending) { throw "An unfinished assembly exists: $pending" }
$target = [IO.File]::Open($pending, [IO.FileMode]::CreateNew, [IO.FileAccess]::Write, [IO.FileShare]::None)
try {
    foreach ($path in $parts) {
        $stream = [IO.File]::OpenRead($path)
        try { $stream.CopyTo($target, 4194304) } finally { $stream.Dispose() }
    }
} finally {
    $target.Dispose()
}
if (!(Check-Archive $pending)) { throw "The reconstructed ZIP failed SHA-256 verification: $pending" }
Move-Item -LiteralPath $pending -Destination $output
Write-Output "Verified: $output"
