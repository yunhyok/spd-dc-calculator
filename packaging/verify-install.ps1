param(
    [Parameter(Mandatory = $true)][string]$Installer,
    [string]$Previous = "",
    [switch]$WithoutGpuLibraries
)
$ErrorActionPreference = "Stop"
# For a build machine: installs the application as its installer does when it asks nothing, runs
# the self-tests of the installed program, uninstalls it, and looks at what that leaves behind.
# The installed program is to load the libraries of NVIDIA that came with it, with no network
# to fetch anything from. -WithoutGpuLibraries is for an installer that was built without them.
# -Previous is the installer of a version before: it is installed first, and the new one over it,
# as on the computer of a user who has that version.
$name = "SPD DC Calculator"
$registered = "HKLM:\SOFTWARE\Microsoft\Windows\CurrentVersion\Uninstall\{833AB6D7-26D9-42DA-9ABB-298A3BD67837}_is1"
$target = Join-Path $env:ProgramFiles $name
$kept = Join-Path $env:LOCALAPPDATA $name
if ((Test-Path -LiteralPath $target) -or (Test-Path -LiteralPath $kept)) {
    throw "This check installs and removes the application, and is not for a computer that has it: $target, $kept"
}

function Wait-Program($Process, [int]$Seconds, [string]$What) {
    $null = $Process.Handle  # without it the exit code is not kept
    if (-not $Process.WaitForExit(1000 * $Seconds)) {
        & taskkill.exe /PID $Process.Id /T /F | Out-Null
        throw "$What timed out"
    }
    return $Process.ExitCode
}

function Install-Quietly([string]$Path, [string]$What) {
    $log = Join-Path $env:TEMP "spd-dc-$What.log"
    $run = Start-Process -FilePath $Path -PassThru `
        -ArgumentList @("/SP-", "/VERYSILENT", "/SUPPRESSMSGBOXES", "/NORESTART", "/LOG=`"$log`"")
    $code = Wait-Program $run 600 $What
    if ($code -ne 0) {
        if (Test-Path -LiteralPath $log) { Get-Content -LiteralPath $log -Tail 40 | Write-Host }
        throw "$What failed (exit code $code)"
    }
    # The version that Windows lists for the application.
    return (Get-ItemProperty -LiteralPath $registered).DisplayVersion
}

$setup = (Resolve-Path -LiteralPath $Installer).Path
if ((Split-Path -Leaf $setup) -notmatch '^SPD-DC-Calculator-Setup-(.+)-x64\.exe$') {
    throw "Not named as the build names an installer: $setup"
}
$version = $Matches[1]
$app = Join-Path $target "$name.exe"
$over = ""
if ($Previous) {
    $before = Install-Quietly (Resolve-Path -LiteralPath $Previous).Path "installer-before"
    if (-not (Test-Path -LiteralPath $app)) { throw "The version before is not installed: $app" }
    Write-Host "Installed the version before: $before"
    $over = " over version $before"
}
$found = Install-Quietly $setup "installer"
if ($found -ne $version) { throw "Windows lists version '$found' after installing $version" }
foreach ($path in @($app, (Join-Path $target "README.md"), (Join-Path $target "notices"))) {
    if (-not (Test-Path -LiteralPath $path)) { throw "Not installed: $path" }
}

$modes = @("--self-test")
if (-not $WithoutGpuLibraries) {
    $library = Join-Path $target "_internal\gpu\cu12-1\cudss64_1.dll"
    if (-not (Test-Path -LiteralPath $library)) { throw "Not installed: $library" }
    $modes += "--self-test-gpu"
    # With a proxy that is not there, whatever the program asked the network for would fail at once.
    foreach ($variable in @("HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY")) {
        [Environment]::SetEnvironmentVariable($variable, "http://127.0.0.1:9")
    }
}
foreach ($mode in $modes) {
    $note = Join-Path $env:TEMP "spd-dc-installed$mode.log"
    Remove-Item -LiteralPath $note -ErrorAction SilentlyContinue
    $run = Start-Process -FilePath $app -ArgumentList @($mode, "`"$note`"") -WindowStyle Hidden -PassThru
    $code = Wait-Program $run 480 "Installed application $mode"
    if (Test-Path -LiteralPath $note) { Get-Content -Encoding utf8 -LiteralPath $note | Write-Host }
    if ($code -ne 0) { throw "Installed application failed $mode (exit code $code)" }
    # The application notes the proxy it was given: it did run without a network to reach.
    $dead = "proxy of this process: http://127.0.0.1:9"
    if (-not $WithoutGpuLibraries -and -not (Select-String -LiteralPath $note -SimpleMatch $dead -Quiet)) {
        throw "Installed application $mode did not run with the proxy that is not there"
    }
}

# What the application keeps for its user: the settings, and the libraries of NVIDIA that a
# version before this one fetched, or one that was built without them.
$libraries = Join-Path $kept "gpu\cu12-1"
New-Item -ItemType Directory -Force -Path $libraries | Out-Null
Set-Content -LiteralPath (Join-Path $libraries "cudss64_1.dll") -Value "in the place of a library"
Set-Content -LiteralPath (Join-Path $kept "settings.json") -Value "{}"
$remover = Get-ChildItem -LiteralPath $target -Filter "unins*.exe" | Select-Object -First 1
if (-not $remover) { throw "No uninstaller in $target" }
$run = Start-Process -FilePath $remover.FullName -PassThru `
    -ArgumentList @("/VERYSILENT", "/SUPPRESSMSGBOXES", "/NORESTART")
$code = Wait-Program $run 300 "Uninstaller"
if ($code -ne 0) { throw "Uninstaller failed (exit code $code)" }
# The uninstaller works from a copy of itself, which may still be deleting when the first one ends.
$deadline = (Get-Date).AddSeconds(300)
while ((Test-Path -LiteralPath $target) -and ((Get-Date) -lt $deadline)) { Start-Sleep -Milliseconds 500 }
if (Test-Path -LiteralPath $target) {
    $left = Get-ChildItem -LiteralPath $target -Recurse -Name | Select-Object -First 20
    throw "Uninstalling left files behind in ${target}: $($left -join ', ')"
}
if (Test-Path -LiteralPath (Join-Path $kept "gpu")) { throw "Uninstalling left the fetched libraries: $kept\gpu" }
if (-not (Test-Path -LiteralPath (Join-Path $kept "settings.json"))) {
    throw "Uninstalling removed the settings of the user"
}
Remove-Item -LiteralPath $kept -Recurse -Force
Write-Host "Installed$over, ran $($modes -join ' and ') and uninstalled: $setup"
