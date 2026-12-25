param([string]$Compiler = "ISCC.exe", [switch]$SkipGpuTest)
$ErrorActionPreference = "Stop"
Push-Location -LiteralPath (Split-Path -Parent $PSScriptRoot)
try {
    $python = ".\.venv\Scripts\python.exe"
    $version = & $python -c "from spd_dc import __version__; print(__version__)"
    if ($LASTEXITCODE -ne 0) { throw "Missing local build environment" }
    # The installer carries the Python packages of GPU factorization (pip install -e ".[dev,bundle]").
    & $python -c "import nvmath.sparse.advanced, cuda.core"
    if ($LASTEXITCODE -ne 0) { throw "Missing GPU packages in the build environment (extra: bundle)" }
    & $python packaging/prepare.py
    if ($LASTEXITCODE -ne 0) { throw "Resource preparation failed" }
    & $python -m PyInstaller --noconfirm --windowed --onedir --noupx --name "SPD DC Calculator" `
        --paths . --specpath build --icon "$PWD\build\calculator.ico" --collect-data spd_dc `
        --additional-hooks-dir "$PWD\packaging\hooks" `
        --hidden-import scipy._external.array_api_compat.numpy.fft `
        --exclude-module PySide6.QtPdf --exclude-module tkinter --exclude-module pytest `
        --exclude-module matplotlib --exclude-module IPython `
        --exclude-module cupy --exclude-module torch --exclude-module numba `
        --exclude-module mpi4py packaging/launcher.py
    if ($LASTEXITCODE -ne 0) { throw "PyInstaller failed" }
    $app = ".\dist\SPD DC Calculator"
    # The libraries of NVIDIA are fetched on the computer of the user, under the terms of NVIDIA.
    # None of them may end up in the installer, whatever the build environment has installed.
    $foreign = Get-ChildItem -LiteralPath $app -Recurse -File | Where-Object {
        $_.Extension -eq '.dll' -and
        $_.Name -match '^(cudss|cublas|nvrtc|cudart|cusparse|cusolver|cufft|curand|nvjitlink)'
    }
    if ($foreign) { throw "NVIDIA libraries in the packaged app: $($foreign.Name -join ', ')" }

    function Test-App([string]$Mode, [int]$Seconds) {
        # The self-tests start other processes, so a hang must not hold the build.
        $log = Join-Path $PWD "build\$($Mode.TrimStart('-')).log"
        Remove-Item -LiteralPath $log -ErrorAction SilentlyContinue
        $run = Start-Process -FilePath "$app\SPD DC Calculator.exe" -ArgumentList @($Mode, "`"$log`"") `
            -WindowStyle Hidden -PassThru
        if (-not $run.WaitForExit(1000 * $Seconds)) {
            & taskkill.exe /PID $run.Id /T /F | Out-Null
            throw "Packaged app $Mode timed out"
        }
        if (Test-Path -LiteralPath $log) { Get-Content -Encoding utf8 -LiteralPath $log | Write-Host }
        if ($run.ExitCode -ne 0) { throw "Packaged app $Mode failed (exit code $($run.ExitCode))" }
    }
    Test-App "--self-test" 300
    # Fetches the libraries of NVIDIA from PyPI (0.85 GB) as a user would, and loads them.
    if (-not $SkipGpuTest) { Test-App "--self-test-gpu" 1500 }
    & $Compiler "/DAppVersion=$version" "packaging\setup.iss"
    if ($LASTEXITCODE -ne 0) { throw "Inno Setup failed" }
    $setup = "dist\installer\SPD-DC-Calculator-Setup-$version-x64.exe"
    $hash = (Get-FileHash -Algorithm SHA256 -LiteralPath $setup).Hash.ToLowerInvariant()
    "$hash  $(Split-Path -Leaf $setup)" | Set-Content -Encoding ascii -LiteralPath "$setup.sha256"
} finally {
    Pop-Location
}
