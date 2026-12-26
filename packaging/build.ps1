param([string]$Compiler = "ISCC.exe", [string]$Wheels = "", [switch]$SkipGpuBundle, [switch]$SkipGpuTest)
$ErrorActionPreference = "Stop"
# A folder of wheels is named from where this script is called, not from the repository.
if ($Wheels) { $Wheels = (Resolve-Path -LiteralPath $Wheels).Path }
Push-Location -LiteralPath (Split-Path -Parent $PSScriptRoot)
try {
    $python = ".\.venv\Scripts\python.exe"
    $version = & $python -c "from spd_dc import __version__; print(__version__)"
    if ($LASTEXITCODE -ne 0) { throw "Missing local build environment" }
    # The installer carries the Python packages of GPU factorization (pip install -e ".[dev,bundle]").
    & $python -c "import nvmath.sparse.advanced, cuda.core"
    if ($LASTEXITCODE -ne 0) { throw "Missing GPU packages in the build environment (extra: bundle)" }
    # cuDSS orders the equations on several threads through the OpenMP runtime of Microsoft, which
    # Windows has only where the Visual C++ Redistributable is installed. The application brings
    # the copy of the build machine, so that the computer of its user needs none.
    $openmp = Join-Path $env:SystemRoot "System32\vcomp140.dll"
    if (-not (Test-Path -LiteralPath $openmp)) {
        throw "vcomp140.dll is not on this computer: install the Microsoft Visual C++ Redistributable (x64)"
    }
    $prepare = @("packaging/prepare.py")
    if (-not $SkipGpuBundle) { $prepare += "--gpu-libraries" }
    & $python @prepare
    if ($LASTEXITCODE -ne 0) { throw "Resource preparation failed" }
    & $python -m PyInstaller --noconfirm --windowed --onedir --noupx --name "SPD DC Calculator" `
        --paths . --specpath build --icon "$PWD\build\calculator.ico" --collect-data spd_dc `
        --additional-hooks-dir "$PWD\packaging\hooks" --add-binary "$openmp;." `
        --hidden-import scipy._external.array_api_compat.numpy.fft --copy-metadata pyamg `
        --exclude-module PySide6.QtPdf --exclude-module tkinter --exclude-module pytest `
        --exclude-module matplotlib --exclude-module IPython `
        --exclude-module cupy --exclude-module torch --exclude-module numba `
        --exclude-module mpi4py packaging/launcher.py
    if ($LASTEXITCODE -ne 0) { throw "PyInstaller failed" }
    $app = ".\dist\SPD DC Calculator"
    if (-not (Test-Path -LiteralPath "$app\_internal\vcomp140.dll")) { throw "vcomp140.dll is not in the packaged app" }
    # The libraries of NVIDIA (cuDSS, cuBLAS, NVRTC) come with the application, so that it fetches
    # nothing on the computer of its user. They are fetched here from PyPI (0.85 GB), or taken
    # from the folder -Wheels, checked against their hashes and unpacked where the application
    # looks for what came with it. -SkipGpuBundle builds an installer without them, whose
    # application offers to fetch them.
    $libraries = Join-Path (Resolve-Path -LiteralPath $app).Path "_internal\gpu"
    if (-not $SkipGpuBundle) {
        $stage = @("packaging/stage.py", $app, "build\notices")
        if ($Wheels) { $stage += $Wheels }
        & $python @stage
        if ($LASTEXITCODE -ne 0) { throw "Unable to put the NVIDIA libraries into the packaged app" }
    }
    # None of them may be anywhere else in the installer, whatever the build environment has installed.
    $foreign = Get-ChildItem -LiteralPath $app -Recurse -File | Where-Object {
        $_.Extension -eq '.dll' -and
        $_.Name -match '^(cudss|cublas|nvrtc|cudart|cusparse|cusolver|cufft|curand|nvjitlink)' -and
        -not ((-not $SkipGpuBundle) -and $_.FullName.StartsWith("$libraries\", [StringComparison]::OrdinalIgnoreCase))
    }
    if ($foreign) { throw "NVIDIA libraries out of place in the packaged app: $($foreign.FullName -join ', ')" }
    $files = Get-ChildItem -LiteralPath $app -Recurse -File
    Write-Host ("Packaged app: {0:N0} bytes in {1:N0} files" -f ($files | Measure-Object -Property Length -Sum).Sum, @($files).Count)

    function Test-App([string]$Mode, [int]$Seconds, [switch]$Offline) {
        # The self-tests start other processes, so a hang must not hold the build.
        $log = Join-Path $PWD "build\$($Mode.TrimStart('-')).log"
        Remove-Item -LiteralPath $log -ErrorAction SilentlyContinue
        # An application that came with all it needs asks the network for nothing. With a proxy
        # that is not there, whatever it asked for would fail at once.
        $proxies = @("HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY")
        $before = @{}
        foreach ($name in $proxies) { $before[$name] = [Environment]::GetEnvironmentVariable($name) }
        try {
            if ($Offline) {
                foreach ($name in $proxies) { [Environment]::SetEnvironmentVariable($name, "http://127.0.0.1:9") }
            }
            $run = Start-Process -FilePath "$app\SPD DC Calculator.exe" -ArgumentList @($Mode, "`"$log`"") `
                -WindowStyle Hidden -PassThru
            if (-not $run.WaitForExit(1000 * $Seconds)) {
                & taskkill.exe /PID $run.Id /T /F | Out-Null
                throw "Packaged app $Mode timed out"
            }
        } finally {
            foreach ($name in $proxies) { [Environment]::SetEnvironmentVariable($name, $before[$name]) }
        }
        if (Test-Path -LiteralPath $log) { Get-Content -Encoding utf8 -LiteralPath $log | Write-Host }
        if ($run.ExitCode -ne 0) { throw "Packaged app $Mode failed (exit code $($run.ExitCode))" }
        # The application notes the proxy it was given: it did run without a network to reach.
        $dead = "proxy of this process: http://127.0.0.1:9"
        if ($Offline -and -not (Select-String -LiteralPath $log -SimpleMatch $dead -Quiet)) {
            throw "Packaged app $Mode did not run with the proxy that is not there"
        }
    }
    Test-App "--self-test" 300 -Offline:(-not $SkipGpuBundle)
    # Loads the libraries of NVIDIA that came with the application, and looks for a GPU. Without
    # them the application fetches them first from PyPI (0.85 GB), as its user would.
    if (-not $SkipGpuTest) { Test-App "--self-test-gpu" 1500 -Offline:(-not $SkipGpuBundle) }
    & $Compiler "/DAppVersion=$version" "packaging\setup.iss"
    if ($LASTEXITCODE -ne 0) { throw "Inno Setup failed" }
    $setup = "dist\installer\SPD-DC-Calculator-Setup-$version-x64.exe"
    $hash = (Get-FileHash -Algorithm SHA256 -LiteralPath $setup).Hash.ToLowerInvariant()
    "$hash  $(Split-Path -Leaf $setup)" | Set-Content -Encoding ascii -LiteralPath "$setup.sha256"
    Write-Host ("Installer: {0:N0} bytes, SHA-256 {1}" -f (Get-Item -LiteralPath $setup).Length, $hash)
} finally {
    Pop-Location
}
