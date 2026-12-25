param([string]$Compiler = "ISCC.exe")
$ErrorActionPreference = "Stop"
Push-Location -LiteralPath (Split-Path -Parent $PSScriptRoot)
try {
    $python = ".\.venv\Scripts\python.exe"
    $version = & $python -c "from spd_dc import __version__; print(__version__)"
    if ($LASTEXITCODE -ne 0) { throw "Missing local build environment" }
    & $python packaging/prepare.py
    if ($LASTEXITCODE -ne 0) { throw "Resource preparation failed" }
    & $python -m PyInstaller --noconfirm --windowed --onedir --noupx --name "SPD DC Calculator" `
        --paths . --specpath build --icon "$PWD\build\calculator.ico" --collect-data spd_dc `
        --hidden-import scipy._external.array_api_compat.numpy.fft `
        --exclude-module PySide6.QtPdf --exclude-module tkinter --exclude-module pytest `
        --exclude-module matplotlib --exclude-module IPython `
        --exclude-module nvmath --exclude-module cupy --exclude-module torch packaging/launcher.py
    if ($LASTEXITCODE -ne 0) { throw "PyInstaller failed" }
    # The self-test also measures in worker processes, so a hang must not hold the build.
    $smoke = Start-Process -FilePath ".\dist\SPD DC Calculator\SPD DC Calculator.exe" -ArgumentList "--self-test" -WindowStyle Hidden -PassThru
    if (-not $smoke.WaitForExit(300000)) {
        & taskkill.exe /PID $smoke.Id /T /F | Out-Null
        throw "Packaged app self-test timed out"
    }
    if ($smoke.ExitCode -ne 0) { throw "Packaged app self-test failed (exit code $($smoke.ExitCode))" }
    & $Compiler "/DAppVersion=$version" "packaging\setup.iss"
    if ($LASTEXITCODE -ne 0) { throw "Inno Setup failed" }
    $setup = "dist\installer\SPD-DC-Calculator-Setup-$version-x64.exe"
    $hash = (Get-FileHash -Algorithm SHA256 -LiteralPath $setup).Hash.ToLowerInvariant()
    "$hash  $(Split-Path -Leaf $setup)" | Set-Content -Encoding ascii -LiteralPath "$setup.sha256"
} finally {
    Pop-Location
}
