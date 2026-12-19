param([Parameter(Mandatory=$true)][string]$MsysRoot)

$ErrorActionPreference = 'Stop'
Set-Location (Split-Path -Parent $PSScriptRoot)
if ([System.Runtime.InteropServices.RuntimeInformation]::OSArchitecture -ne 'X64') {
    throw 'Build the portable EXE on x64 Windows.'
}
function Invoke-PythonChecked {
    & python @args
    if ($LASTEXITCODE -ne 0) { throw "Python exited with status $LASTEXITCODE." }
}

Invoke-PythonChecked packaging/icon.py
Invoke-PythonChecked packaging/stage-windows-tools.py $MsysRoot tools/windows
$version = (& python -c "from homenetlens import APP_VERSION; print(APP_VERSION)").Trim()
if ($LASTEXITCODE -ne 0 -or $version -notmatch '^\d+(\.\d+)+$') { throw 'Could not read the app version.' }
$name = "HomeNetLens-$version-windows-x64"
Invoke-PythonChecked -m PyInstaller --noconfirm --clean --onefile --windowed --name $name `
    --icon packaging/homenetlens.ico --add-data "tools/windows;tools/windows" `
    --workpath build/pyinstaller-windows --specpath build homenetlens.py
$check = Join-Path (Resolve-Path dist) 'windows-package-check.json'
if (Test-Path $check) { Remove-Item -LiteralPath $check }
$process = Start-Process -FilePath (Join-Path (Resolve-Path dist) "$name.exe") `
    -ArgumentList "--check-package `"$check`"" -PassThru
if (-not $process.WaitForExit(60000)) {
    $process.Kill()
    throw 'The packaged app did not finish its startup check.'
}
if (Test-Path $check) { Get-Content -LiteralPath $check }
if ($process.ExitCode -ne 0 -or -not (Test-Path $check)) { throw 'Packaged app startup check failed.' }
$hash = (Get-FileHash -Algorithm SHA256 "dist/$name.exe").Hash.ToLowerInvariant()
"${hash}  $name.exe" | Set-Content dist/SHA256SUMS-windows.txt -Encoding ascii
Copy-Item tools/windows/manifest.json dist/windows-third-party-manifest.json
Compress-Archive -Path tools/windows/licenses,tools/windows/manifest.json `
    -DestinationPath "dist/$name-third-party-notices.zip" -Force
