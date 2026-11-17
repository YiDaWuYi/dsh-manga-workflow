# Push v1.16.2 and create the GitHub release.
# Run by double-clicking the .bat next to this file.
# ASCII only on purpose: PowerShell 5.1 mis-reads UTF-8 without BOM.

$ErrorActionPreference = 'Stop'
[Net.ServicePointManager]::SecurityProtocol = [Net.SecurityProtocolType]::Tls12 -bor [Net.SecurityProtocolType]::Tls11

$repoDir  = Split-Path -Parent $MyInvocation.MyCommand.Path
$git      = 'C:\Program Files\Git\cmd\git.exe'
$owner    = 'YiDaWuYi'
$name     = 'dsh-manga-workflow'
$tag      = 'v1.16.2'
$ver      = '1.16.2'
$asset    = Join-Path $repoDir ("dsh-manga-workflow-{0}.tgz" -f $ver)
$notes    = Join-Path $repoDir 'release-notes-1.16.2.md'

function Say($msg) { Write-Host $msg }
function Stop-Here($msg) { Write-Host ''; Write-Host "ERROR: $msg" -ForegroundColor Red; Write-Host ''; Read-Host 'Press Enter to close' | Out-Null; exit 1 }

if (-not (Test-Path $asset)) { Stop-Here "missing package: $asset" }
if (-not (Test-Path $notes)) { Stop-Here "missing notes: $notes" }
Say ("package: {0} ({1:N0} bytes)" -f $asset, (Get-Item $asset).Length)

# ---------- 1. push ----------
Say ''
Say '=== [1/3] git push origin main --follow-tags ==='
Set-Location $repoDir
& $git push origin main --follow-tags
if ($LASTEXITCODE -ne 0) { Stop-Here 'git push failed (login or network problem)' }
Say 'push OK'

# ---------- 2. token ----------
Say ''
Say '=== [2/3] get GitHub token from credential manager ==='
$credLines = "protocol=https`nhost=github.com`n`n" | & $git credential fill 2>$null
$token = ($credLines | Where-Object { $_ -match '^password=' }) -replace '^password=', ''
if (-not $token) { Stop-Here 'no GitHub credential found; run git push manually once, then retry' }
Say ('token: ' + $token.Substring(0, 4) + '****')

$headers = @{ Authorization = "token $token"; 'User-Agent' = 'dsh-manga-workflow-release'; Accept = 'application/vnd.github+json' }

# ---------- 3. release ----------
Say ''
Say '=== [3/3] create release and upload asset ==='
$bodyText = [IO.File]::ReadAllText($notes, [Text.Encoding]::UTF8)
$payload = @{
  tag_name   = $tag
  name       = "$ver - auto-detect installed Python (incl. 3.15)"
  body       = $bodyText
  draft      = $false
  prerelease = $false
} | ConvertTo-Json -Depth 4
$bytes = [Text.Encoding]::UTF8.GetBytes($payload)

try {
  $rel = Invoke-RestMethod -Method Post -Uri "https://api.github.com/repos/$owner/$name/releases" -Headers $headers -Body $bytes -ContentType 'application/json; charset=utf-8'
  Say ("release created: {0}" -f $rel.html_url)
} catch {
  $resp = $_.Exception.Response
  if ($resp -and $resp.StatusCode.value__ -eq 422) {
    Stop-Here 'release or tag already exists on GitHub (check the Releases page)'
  }
  Stop-Here ("create release failed: " + $_.Exception.Message)
}

$uploadUrl = "https://uploads.github.com/repos/$owner/$name/releases/$($rel.id)/assets?name=" + [IO.Path]::GetFileName($asset)
try {
  $up = Invoke-RestMethod -Method Post -Uri $uploadUrl -Headers $headers -InFile $asset -ContentType 'application/gzip'
  Say ("asset uploaded: {0} ({1:N0} bytes)" -f $up.name, $up.size)
} catch {
  Stop-Here ("upload failed: " + $_.Exception.Message + " -- release exists, upload the tgz manually")
}

Say ''
Say '============================================'
Say ("DONE: https://github.com/$owner/$name/releases/tag/$tag")
Say '============================================'
Read-Host 'Press Enter to close' | Out-Null
