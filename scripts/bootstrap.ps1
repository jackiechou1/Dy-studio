$ErrorActionPreference='Stop'
if (-not [Environment]::Is64BitOperatingSystem) {throw 'Windows x64 required.'}
$manifest=Get-Content -Raw -LiteralPath "$PSScriptRoot\dependencies.json" | ConvertFrom-Json
$py=$manifest.python
$base=$env:DY_STUDIO_HOME
$dest=Join-Path $base 'runtime\py31210'
$cache=Join-Path $base 'downloads'
[IO.Directory]::CreateDirectory($cache) | Out-Null
[IO.Directory]::CreateDirectory((Split-Path $dest)) | Out-Null
$zip=Join-Path $cache ($py.sha+'.zip')
$stage=$dest+'.'+[guid]::NewGuid().ToString('N')
if (!(Test-Path -LiteralPath $zip)) {
  Write-Host 'Dy Studio: fetching private Python 3.12 runtime from python.org ...'
  $part=$stage+'.zip'
  & "$env:SystemRoot\System32\curl.exe" -q -fLsS --proto '=https' --proto-redir '=https' --retry 2 --connect-timeout 20 --max-time 750 -o $part $py.url
  if ($LASTEXITCODE -ne 0) {throw 'Python download failed. Check connection and retry.'}
  if ((Get-FileHash -LiteralPath $part).Hash -ne $py.sha) {throw 'Python SHA256 mismatch.'}
  [IO.File]::Move($part,$zip)
}
if ((Get-FileHash -LiteralPath $zip).Hash -ne $py.sha) {throw "Corrupt file: $zip"}
Add-Type -AssemblyName System.IO.Compression.FileSystem
[IO.Compression.ZipFile]::ExtractToDirectory($zip,$stage)
& "$stage\python.exe" -I -c 'import sqlite3,ssl,hashlib,ctypes,zipfile'
if ($LASTEXITCODE -ne 0) {throw 'Embedded Python failed to start. Check Windows x64 and VC++ runtime.'}
[IO.Directory]::Move($stage,$dest)
