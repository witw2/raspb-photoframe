# Installs the current code from this PC on the frame, in one command:
#
#   powershell -ExecutionPolicy Bypass -File tools\deploy.ps1
#
# Needs the one-time SSH setup described in README.md ("Updating from a PC"): an SSH
# alias "frame" for the admin user, whose key is allowed to run the installer with sudo.
param(
  [string]$Target = "frame",                                   # SSH host or alias
  [string]$Options = "--user slide --photos /foto --hdmi-1080p", # install.sh options
  [string]$Url = "http://192.168.1.29"                          # to check it came back
)
$ErrorActionPreference = "Stop"
$repo = Split-Path -Parent $PSScriptRoot
Set-Location $repo

$ver = (Select-String -Path photoframe\__init__.py -Pattern '__version__ = "(.+)"').Matches[0].Groups[1].Value
Write-Host "==> Packing Photo Frame $ver"
New-Item -ItemType Directory -Force dist | Out-Null
# relative paths only: Git's GNU tar reads "C:\..." as a remote host
tar --exclude=__pycache__ -czf dist/deploy.tar.gz install.sh hide-console.sh photoframe
if ($LASTEXITCODE) { throw "tar failed" }

Write-Host "==> Copying to $Target"
scp -q dist/deploy.tar.gz "${Target}:photoframe-src.tar.gz"
if ($LASTEXITCODE) { throw "scp failed" }

Write-Host "==> Installing (sudo ./install.sh $Options)"
$remote = 'set -e; rm -rf "$HOME/photoframe-src"; mkdir "$HOME/photoframe-src"; ' +
          'tar -xzf "$HOME/photoframe-src.tar.gz" -C "$HOME/photoframe-src"; rm "$HOME/photoframe-src.tar.gz"; ' +
          'chmod 755 "$HOME/photoframe-src/install.sh"; ' +
          'sudo -n "$HOME/photoframe-src/install.sh" ' + $Options
ssh $Target $remote
if ($LASTEXITCODE) { throw "install failed (exit $LASTEXITCODE)" }

Write-Host "==> Waiting for the frame to come back"
for ($i = 0; $i -lt 30; $i++) {
  try {
    $h = Invoke-RestMethod "$Url/api/health" -TimeoutSec 5
    Write-Host "Frame is up: version $($h.app.version)"
    exit 0
  } catch { Start-Sleep 2 }
}
throw "The frame did not answer at $Url within a minute"
