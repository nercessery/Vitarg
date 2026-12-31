# One-step build: venv -> dependencies -> tools -> tests -> PyInstaller -> self-test -> Inno Setup Installer
$ErrorActionPreference = "Stop"
$root = Split-Path $PSScriptRoot -Parent
Set-Location $root

function Use-Venv($pythonExe) {
    $ErrorActionPreference = "Continue"
    $vp = Join-Path $root ".venv\Scripts\python.exe"
    if (Test-Path $vp) {
        & $vp -c "import PIL, PySide6, fitz, docx, py7zr, win32com, PyInstaller" 2>&1 | Out-Host
        if ($LASTEXITCODE -eq 0) { return $true }
    }
    Remove-Item -Recurse -Force .venv -ErrorAction SilentlyContinue
    & $pythonExe -m venv .venv | Out-Host
    if ($LASTEXITCODE -ne 0) { return $false }
    & $vp -c "import PIL, PySide6, fitz, docx, py7zr, win32com, PyInstaller" 2>&1 | Out-Host
    if ($LASTEXITCODE -eq 0) { return $true }
    & $vp -m pip install --upgrade pip --quiet | Out-Host
    if (Test-Path "$root\requirements.txt") {
        & $vp -m pip install -r requirements.txt --quiet | Out-Host
    } else {
        & $vp -m pip install PySide6 pillow pillow_heif py7zr python-docx pymupdf pywin32 pyinstaller --quiet | Out-Host
    }
    $installOk = ($LASTEXITCODE -eq 0)
    & $vp -c "import PIL, PySide6, fitz, docx, py7zr, win32com, PyInstaller" 2>&1 | Out-Host
    $importOk = ($LASTEXITCODE -eq 0)
    return [bool]($installOk -and $importOk)
}

# Try installed Python first
$sysPy = (Get-Command python -ErrorAction SilentlyContinue).Source
if (-not $sysPy) { $sysPy = (Get-Command py -ErrorAction SilentlyContinue).Source }
$ok = $false
if ($sysPy) {
    Write-Host "Trying installed Python: $(& $sysPy --version)"
    $ok = [bool](Use-Venv $sysPy | Select-Object -Last 1)
}

# Fallback: fetch uv + Python 3.12
if (-not $ok) {
    Write-Warning "Falling back to Python 3.12 via uv."
    $sysUv = (Get-Command uv -ErrorAction SilentlyContinue).Source
    if (-not $sysUv) {
        $localUv = Join-Path $env:USERPROFILE ".local\bin\uv.exe"
        if (Test-Path $localUv) { $sysUv = $localUv }
    }
    if ($sysUv) {
        $uv = $sysUv
    } else {
        $uvDir = Join-Path $root ".uv"
        New-Item -ItemType Directory -Force $uvDir | Out-Null
        $uv = Join-Path $uvDir "uv.exe"
        if (-not (Test-Path $uv)) {
            $ProgressPreference = "SilentlyContinue"
            Invoke-WebRequest "https://github.com/astral-sh/uv/releases/latest/download/uv-x86_64-pc-windows-msvc.zip" -OutFile "$uvDir\uv.zip" -UseBasicParsing
            Expand-Archive -Force "$uvDir\uv.zip" $uvDir
            $found = Get-ChildItem $uvDir -Recurse -Filter uv.exe | Select-Object -First 1
            if ($found.FullName -ne $uv) { Copy-Item $found.FullName $uv -Force }
        }
    }
    $uvInstallDir = Join-Path $env:TEMP "uv-python"
    $env:UV_PYTHON_INSTALL_DIR = $uvInstallDir
    & $uv python install 3.12
    if ($LASTEXITCODE -ne 0) { throw "uv could not install Python 3.12" }
    $py312 = (& $uv python find 3.12).Trim()
    $ok = [bool](Use-Venv $py312 | Select-Object -Last 1)
}
if (-not $ok) { throw "Could not install the required libraries." }
$py = Join-Path $root ".venv\Scripts\python.exe"

& $py "$PSScriptRoot\fetch_tools.py" --platform windows
if ($LASTEXITCODE -ne 0) {
    Write-Error "fetch_tools.py failed with exit code $LASTEXITCODE"
    exit 1
}

if (Test-Path "$root\tests") {
    Write-Host "=== Running tests ==="
    $env:PATH = "$root\tools;$env:PATH"
    $ErrorActionPreference = "Continue"
    & $py -m unittest discover -s tests -p "test_*.py" -v 2>&1 | Tee-Object -FilePath test-results.txt
    $testExitCode = $LASTEXITCODE
    $testsOk = ($testExitCode -eq 0)
    $ErrorActionPreference = "Stop"
    if (-not $testsOk -or $testExitCode -ne 0) {
        Write-Error "Unit tests failed with exit code $testExitCode (see test-results.txt). Halting build."
        exit 1
    }
} else {
    Write-Host "=== Tests directory not found, skipping tests ==="
}

Write-Host "=== Building Application ==="
Remove-Item -Recurse -Force build, dist -ErrorAction SilentlyContinue
& $py -m PyInstaller --noconfirm --clean --windowed --name Vitarg `
    --icon assets\vitarg.ico `
    --add-data "assets;assets" `
    --add-data "tools\ffmpeg.exe;tools" `
    --add-data "tools\ffprobe.exe;tools" `
    --add-data "tools\pandoc.exe;tools" `
    --add-data "tools\licenses;tools\licenses" `
    --collect-submodules vitarg `
    --collect-all pillow_heif --collect-all py7zr --collect-all pymupdf `
    --exclude-module vitarg.fetcher `
    --hidden-import win32com.client --hidden-import pythoncom --hidden-import winsound `
    run_vitarg.py
if ($LASTEXITCODE -ne 0) {
    Write-Error "PyInstaller build failed with exit code $LASTEXITCODE"
    exit 1
}

# Ensure tools and assets directories are accessible at dist\Vitarg root for layout compatibility
if (Test-Path "$root\dist\Vitarg\_internal\tools") {
    if (-not (Test-Path "$root\dist\Vitarg\tools")) {
        try {
            New-Item -ItemType Junction -Path "$root\dist\Vitarg\tools" -Target "$root\dist\Vitarg\_internal\tools" -ErrorAction SilentlyContinue | Out-Null
        } catch {}
    }
}
if (Test-Path "$root\dist\Vitarg\_internal\assets") {
    if (-not (Test-Path "$root\dist\Vitarg\assets")) {
        try {
            New-Item -ItemType Junction -Path "$root\dist\Vitarg\assets" -Target "$root\dist\Vitarg\_internal\assets" -ErrorAction SilentlyContinue | Out-Null
        } catch {}
    }
}

Write-Host "=== Self-test ==="
$exe = Join-Path $root "dist\Vitarg\Vitarg.exe"
if (-not (Test-Path $exe)) {
    Write-Error "Vitarg.exe not found at $exe"
    exit 1
}
$p = Start-Process $exe -ArgumentList "--selftest" -PassThru
$exited = $p.WaitForExit(30000)
if (-not $exited) {
    Stop-Process -Id $p.Id -Force -ErrorAction SilentlyContinue
    $report = Get-Content (Join-Path $env:TEMP "vitarg-selftest.txt") -ErrorAction SilentlyContinue
    Write-Error "Self-test timed out after 30 seconds! Report: $report"
    exit 1
}
$report = Get-Content (Join-Path $env:TEMP "vitarg-selftest.txt") -ErrorAction SilentlyContinue
Write-Host "Self-test exit code $($p.ExitCode): $report"
if ($p.ExitCode -ne 0) {
    Write-Error "Self-test failed with exit code $($p.ExitCode): $report"
    exit 1
}

Write-Host "=== Generating Manifest & Lightweight Update Package (Vitarg-app.zip) ==="
& $py -c "from vitarg.updater import generate_manifest; from vitarg import __version__; import json, pathlib; m = generate_manifest(pathlib.Path('dist/Vitarg'), __version__); pathlib.Path('dist/manifest.json').write_text(json.dumps(m, indent=2), encoding='utf-8')"
if ($LASTEXITCODE -ne 0) {
    Write-Error "Manifest generation failed with exit code $LASTEXITCODE"
    exit 1
}
if (Test-Path "dist\manifest.json") {
    Write-Host "Manifest generated successfully: dist\manifest.json"
}

$appZip = Join-Path $root "dist\Vitarg-app.zip"
Remove-Item $appZip -ErrorAction SilentlyContinue
& $py -c @"
import os, pathlib, zipfile
p = pathlib.Path('dist/Vitarg')
is_junction = getattr(os.path, 'isjunction', None)
with zipfile.ZipFile('dist/Vitarg-app.zip', 'w', zipfile.ZIP_DEFLATED) as z:
    for root, dirs, files in os.walk(p, followlinks=False):
        dirs[:] = [d for d in dirs if not (is_junction and is_junction(os.path.join(root, d)))]
        for fn in files:
            fp = pathlib.Path(root) / fn
            rel = fp.relative_to(p).as_posix().lower()
            if rel.startswith(('tools/', '_internal/tools/')):
                continue
            z.write(fp, fp.relative_to(p))
"@
if ($LASTEXITCODE -ne 0) {
    Write-Error "Vitarg-app.zip packaging failed with exit code $LASTEXITCODE"
    exit 1
}
if (Test-Path $appZip) {
    Write-Host "Vitarg-app.zip packaged successfully ($([math]::Round((Get-Item $appZip).Length / 1MB, 1)) MB)"
}

Write-Host "=== Building Installer (Vitarg-Setup.exe) ==="
$iscc = @(
    (Get-Command iscc -ErrorAction SilentlyContinue).Source,
    "${env:ProgramFiles(x86)}\Inno Setup 6\ISCC.exe",
    "${env:ProgramFiles}\Inno Setup 6\ISCC.exe",
    "${env:ProgramFiles(x86)}\Inno Setup 5\ISCC.exe"
) | Where-Object { $_ -and (Test-Path $_) } | Select-Object -First 1

if ($iscc) {
    $ver = (& $py -c "from vitarg import __version__; print(__version__)").Trim()
    if ($LASTEXITCODE -ne 0 -or -not $ver) {
        Write-Error "Could not read version from vitarg/__init__.py"
        exit 1
    }
    & $iscc "/DAppVersion=$ver" installer\Vitarg.iss
    if ($LASTEXITCODE -ne 0) {
        Write-Error "Inno Setup compiler failed with exit code $LASTEXITCODE"
        exit 1
    }
    Write-Host "Installer built successfully: dist\Vitarg-Setup.exe"
} else {
    Write-Warning "Inno Setup compiler (iscc.exe) not found. Skipping installer creation. On GitHub Actions it will be installed automatically."
}

Write-Host "=== Build Completed Successfully ==="
exit 0
