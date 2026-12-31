# Downloads the Windows conversion tools into .\tools (FFmpeg, FFprobe, Pandoc).
$ErrorActionPreference = "Stop"
$root  = Split-Path $PSScriptRoot -Parent
$tools = Join-Path $root "tools"
New-Item -ItemType Directory -Force -Path $tools, "$tools\licenses" | Out-Null
$tmp = Join-Path $env:TEMP ("vitarg-tools-" + [guid]::NewGuid().ToString("N"))
$ProgressPreference = "SilentlyContinue"
[Net.ServicePointManager]::SecurityProtocol = [Net.SecurityProtocolType]::Tls12

function Test-ValidWindowsPE($path) {
    if (-not (Test-Path $path -PathType Leaf)) { return $false }
    try {
        $item = Get-Item $path -ErrorAction Stop
        if ($item.Length -le 1000000) { return $false }
        $buf = New-Object byte[] 2
        $fs = [System.IO.File]::OpenRead($item.FullName)
        try {
            $read = $fs.Read($buf, 0, 2)
        } finally {
            $fs.Dispose()
        }
        return ($read -eq 2 -and $buf[0] -eq 0x4D -and $buf[1] -eq 0x5A)
    } catch {
        return $false
    }
}

function Get-File($url, $out) {
    $maxAttempts = 3
    for ($attempt = 1; $attempt -le $maxAttempts; $attempt++) {
        try {
            Write-Host "Downloading $url (attempt $attempt/$maxAttempts)"
            Invoke-WebRequest -Uri $url -OutFile $out -TimeoutSec 120 -UseBasicParsing
            return
        } catch {
            Remove-Item -Force $out -ErrorAction SilentlyContinue
            if ($attempt -ge $maxAttempts) { throw }
            Start-Sleep -Seconds 2
        }
    }
}

try {
    New-Item -ItemType Directory -Force -Path $tmp | Out-Null

    if (-not (Test-ValidWindowsPE "$tools\ffmpeg.exe") -or -not (Test-ValidWindowsPE "$tools\ffprobe.exe")) {
        $zip = "$tmp\ffmpeg.zip"
        # BtbN GPL build: includes libx264, libvpx, libopus, libvorbis, libmp3lame, libwebp
        Get-File "https://github.com/BtbN/FFmpeg-Builds/releases/download/latest/ffmpeg-master-latest-win64-gpl.zip" $zip
        Expand-Archive -Force $zip "$tmp\ffmpeg"
        $bin = Get-ChildItem "$tmp\ffmpeg" -Recurse -Filter ffmpeg.exe | Select-Object -First 1
        Copy-Item $bin.FullName "$tools\ffmpeg.exe" -Force
        Copy-Item (Join-Path $bin.DirectoryName "ffprobe.exe") "$tools\ffprobe.exe" -Force
        $lic = Get-ChildItem "$tmp\ffmpeg" -Recurse -Filter "LICENSE*" | Select-Object -First 1
        if ($lic) { Copy-Item $lic.FullName "$tools\licenses\FFmpeg-LICENSE.txt" -Force }
    }

    if (-not (Test-ValidWindowsPE "$tools\pandoc.exe")) {
        $zip = "$tmp\pandoc.zip"
        try {
            Get-File "https://github.com/jgm/pandoc/releases/download/3.6.4/pandoc-3.6.4-windows-x86_64.zip" $zip
        } catch {
            Write-Host "Pinned Pandoc URL failed; asking the GitHub API for the latest release"
            $rel = Invoke-RestMethod "https://api.github.com/repos/jgm/pandoc/releases/latest" -TimeoutSec 30
            $asset = $rel.assets | Where-Object { $_.name -like "*windows-x86_64.zip" } | Select-Object -First 1
            Get-File $asset.browser_download_url $zip
        }
        Expand-Archive -Force $zip "$tmp\pandoc"
        $p = Get-ChildItem "$tmp\pandoc" -Recurse -Filter pandoc.exe | Select-Object -First 1
        Copy-Item $p.FullName "$tools\pandoc.exe" -Force
        $c = Get-ChildItem "$tmp\pandoc" -Recurse -Filter "COPYING*" | Select-Object -First 1
        if ($c) { Copy-Item $c.FullName "$tools\licenses\Pandoc-COPYING.txt" -Force }
    }

    foreach ($f in "ffmpeg.exe", "ffprobe.exe", "pandoc.exe") {
        if (-not (Test-ValidWindowsPE "$tools\$f")) { throw "Tool missing or invalid PE binary after download: $f" }
    }

    Write-Host "Tools ready in $tools"
} finally {
    Remove-Item -Recurse -Force $tmp -ErrorAction SilentlyContinue
}
