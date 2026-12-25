param([Parameter(Mandatory = $true)][string]$Installer)
$ErrorActionPreference = "Stop"
# For a build machine: installs the application as its installer does when it asks nothing, runs
# the self-test of the installed program, uninstalls it, and looks at what that leaves behind.
$name = "SPD DC Calculator"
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

$setup = (Resolve-Path -LiteralPath $Installer).Path
$log = Join-Path $env:TEMP "spd-dc-setup.log"
$run = Start-Process -FilePath $setup -PassThru `
    -ArgumentList @("/SP-", "/VERYSILENT", "/SUPPRESSMSGBOXES", "/NORESTART", "/LOG=`"$log`"")
$code = Wait-Program $run 600 "Installer"
if ($code -ne 0) {
    if (Test-Path -LiteralPath $log) { Get-Content -LiteralPath $log -Tail 40 | Write-Host }
    throw "Installer failed (exit code $code)"
}
$app = Join-Path $target "$name.exe"
foreach ($path in @($app, (Join-Path $target "README.md"), (Join-Path $target "notices"))) {
    if (-not (Test-Path -LiteralPath $path)) { throw "Not installed: $path" }
}

$note = Join-Path $env:TEMP "spd-dc-installed-self-test.log"
Remove-Item -LiteralPath $note -ErrorAction SilentlyContinue
$run = Start-Process -FilePath $app -ArgumentList @("--self-test", "`"$note`"") -WindowStyle Hidden -PassThru
$code = Wait-Program $run 300 "Installed application"
if (Test-Path -LiteralPath $note) { Get-Content -Encoding utf8 -LiteralPath $note | Write-Host }
if ($code -ne 0) { throw "Installed application failed its self-test (exit code $code)" }

# What the application keeps for its user: the settings, and the libraries of NVIDIA it fetched.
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
$deadline = (Get-Date).AddSeconds(120)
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
Write-Host "Installed, ran its self-test and uninstalled: $setup"
