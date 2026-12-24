# Build and verify HomeNetLens packages

The [package workflow](../.github/workflows/build-packages.yml) builds both x64 packages and saves them as GitHub Actions artifacts. Complete the checks below before attaching the binaries and their SHA-256 files to GitHub Releases.

## Linux AppImage

Build on Ubuntu 24.04 with Docker.

```sh
docker build --file packaging/Dockerfile.ubuntu24 --output type=local,dest=dist .
```

The build bundles CPython, Tk and Pillow. Linux diagnostic commands continue to come from Ubuntu. **Settings → Tools** identifies missing packages. The automated test boots the packaged GUI in a clean Ubuntu container using extraction mode. For the release, also check the normal AppImage launch with FUSE in a graphical Ubuntu 24.04 and 26.04 session.

## Portable Windows EXE

On x64 Windows, use Windows CPython with Tcl/Tk, PowerShell and an up-to-date MSYS2 installation. In an MSYS2 shell, install the `iperf` and `iperf3` packages with pacman. Run the following in PowerShell from the project directory.

```powershell
python -m pip install -r packaging/requirements-windows.txt
python -B -m unittest -v
./packaging/build-windows.ps1 -MsysRoot C:\msys64
```

The Windows spec (`windows-portable.spec`) keeps the signed iPerf dependencies beside the two clients. It removes only byte-identical extra MSYS2 DLLs at the archive root and verifies all staged tool hashes and the absence of duplicate root MSYS2 DLLs in the actual one-file EXE. The build also runs the packaged UI benchmark and produces `windows-ui-benchmark.json` alongside the startup check and SHA-256 checksum.

To measure the visible interface on the same Windows PC without reading real settings, run the packaged benchmark from PowerShell (it briefly opens and closes a window containing only simulated data):

```powershell
$report = Join-Path $env:TEMP 'homenetlens-benchmark.json'
$exe = (Resolve-Path .\HomeNetLens-3.1.1-windows-x64.exe).Path
$p = Start-Process -FilePath $exe -ArgumentList "--benchmark-ui `"$report`"" -PassThru
$p.WaitForExit()
Get-Content -LiteralPath $report
```

The report contains ten samples per action, the median and maximum times, and in-process UI construction time (not cold EXE startup). The benchmark makes no network requests and leaves the normal settings and history untouched. Compare the same resolution and Windows scaling, and assess cold-start time separately. An Actions runner result is not proof of responsiveness on a particular Windows 11 PC.

The build includes both MSYS2 client executables from the signed packages and their required MSYS2 DLLs. It tests iPerf3 in both directions over loopback and records file hashes, package versions and available notices next to the EXE. For public distribution, review every entry in `windows-third-party-manifest.json` and make the corresponding sources and notices available for the exact versions shipped. In particular, see [MSYS2 iPerf3](https://packages.msys2.org/packages/iperf3), [MSYS2 iPerf2](https://packages.msys2.org/packages/iperf) and the [MSYS2 runtime's license and source tarball](https://packages.msys2.org/packages/msys2-runtime). GitHub Actions verifies startup on a Windows Server runner. The Windows 11 hardware tests below cover client-specific networking and driver behavior.

## Release checks

For the 3.1.0 Windows release, use the [bilingual release notes](../docs/releases/v3.1.0.md). Run **Build desktop packages** manually on the intended commit if needed. A push to `main` alone does not start the workflow.

1. Match the EXE filename and SHA-256 digest against `SHA256SUMS-windows.txt` after the final build. In PowerShell, use `Get-FileHash .\HomeNetLens-3.1.0-windows-x64.exe -Algorithm SHA256`.
2. Attach the EXE, checksum file, third-party notices and component manifest. Verify the matching source archives against the component versions before publication. The generated notices ZIP alone does not contain those source archives.
3. Keep the benchmark JSON for internal comparisons. Only list an AppImage as a download after building and testing it separately.

| Test | Expected result |
| --- | --- |
| Include valid HTTPS references and an unavailable or HTTP-error reference | Preflights finish before the download series. Only valid reference results contribute to the median. Skipped servers stay visible in Details. |
| Test an HTTPS server that does not answer ICMP and a previously responsive target that stops replying | The HTTPS download can remain valid without an ICMP reading. Missing replies during a started regular ping measurement remain visible. |
| Disconnect a download server after a successful preflight | An unexpectedly interrupted transfer produces no speed reading. Other reachable references continue to be measured. |
| Complete a Windows test from the network map, then reopen it from History | Both show the explanation. Open a reading via ⓘ in Details and return with Explain results. |
| Compare two otherwise identical tests with different ping timeouts | The app skips the mismatched ping comparison. Missing internet replies alone do not identify a router or provider fault. |
| Cancel Windows adapter discovery with Esc | Navigation remains available and another check can start after cancellation. |
| Launch the packages on Ubuntu 24.04, Ubuntu 26.04 and Windows 11 x64 without a separate Python installation | The network map opens. English is the default, and German persists after a restart. |
| Connect LAN and Wi-Fi at the same time and run a test on each | Each router ping and HTTPS download uses the selected interface. An unavailable route produces a clear error or missing result. |
| Test a known Ethernet link and a weak Wi-Fi connection | Link rates and counters are shown when the driver supplies them. Windows can hide Wi-Fi details when location access is restricted. |
| Test an IPv6-only connection | Reachability and download work when the selected adapter has a usable IPv6 route and the test server offers IPv6. |
| Measure against a real FRITZ!Box | iPerf2 connects to the enabled LAN measurement point on TCP port 4711 and returns a positive throughput reading. |
| Run a local iPerf3 test against a second device | Forward and reverse throughput complete. Stopping a test ends the client, and a missing server leaves the measurement unavailable. |
| Move the EXE to another folder on the same PC and open it again | Language, settings and history are loaded from the same user profile. The EXE can also be started from a removable drive. |
| Open earlier test results on Ubuntu | Existing measurements remain readable with the AppImage. |
