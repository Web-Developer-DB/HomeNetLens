# HomeNetLens

[What's new in 3.1.1](docs/releases/v3.1.1.md)

HomeNetLens is a desktop app for troubleshooting home networks on Ubuntu and Windows. Check the connection from your laptop to the router, compare Ethernet with Wi-Fi and see whether the internet is reachable.

**English** is the default. For **Deutsch**, choose **Settings → Language → Deutsch → Apply and restart**. [Zur deutschen Anleitung](README.de.md)

![HomeNetLens network map showing a successful Ethernet test with 50 of 50 router replies and a download of 19.5 Mbit/s](docs/screenshots/network-map-en.png)

*The screenshots use simulated measurements.*

## Understanding results on Windows

Starting with 3.1.0, a completed test on the network map opens a local results page. Open a previous test in History to review it. In Details, select **ⓘ** next to a reading to learn what it means, or choose **Explain results** to return to the overview.

**Confirmed** identifies direct observations. **Likely** indicates a possible explanation supported by the readings. **Unclear** means the available information is inconclusive. Missing ping replies alone cannot identify a fault at the provider.

The local comparison uses the latest earlier valid test with matching location, adapter, network and test settings. Ping comparisons require matching targets, counts and timeouts. Download comparisons require the same successful servers and IP version. The three fixed internet targets now have a two-second timeout per ping on Windows. Repeated timeouts can increase test duration. Interpreting a report makes no additional network requests and leaves stored tests unchanged.

## Reference availability

Starting with 3.1.1, a small HTTPS range request checks each selected reference file before the full download. Only suitable, reachable references receive a full test. Failed attempts are listed separately in **Details → Reference servers** and excluded from the median. Internet ping targets are checked with three pings first. If a target does not reply during preflight, its reading is left open. The router is tested independently.

## Open HomeNetLens

| Download | Target system |
| --- | --- |
| `HomeNetLens-…-linux-x86_64.AppImage` | Ubuntu 24.04 or 26.04 LTS |
| `HomeNetLens-…-windows-x64.exe` | Windows 11 on 64-bit Intel or AMD PCs |

The packaged app includes its Python runtime. On Ubuntu, allow the AppImage to run as a program and open it. If FUSE is unavailable, run `./HomeNetLens-…-linux-x86_64.AppImage --appimage-extract-and-run` with the actual filename. On Windows, double-click the EXE.

On Ubuntu, **Settings → Tools** shows which system network tools are available and can install missing tools with your approval. The Windows package includes iPerf2 and iPerf3. If Windows restricts access to Wi-Fi details, the app may still test reachability and show the available measurements.

## Check a slow connection

1. Enter a location such as **Home office**. Choose **Wi-Fi** or **Ethernet** and start a **Quick check**. Use **Home network only** to keep the test local.
2. Check the router response time, missing replies and signal strength or Ethernet link speed. **Technical details** shows separate IPv4 and IPv6 results, latency charts and raw output.
3. Repeat with the other connection at the same location, using the same test and download options. Use the comparison button or select both tests in **History**.
4. For an internet speed check, save the download speed in your plan under **Settings** and select **Include download test**. The initial comparison value is 20 Mbit/s. Download tests can use substantial data.

![A weak Wi-Fi signal with a suggestion to repeat the test near the router](docs/screenshots/weak-wifi-en.png)

An Ethernet link speed of 1000 Mbit/s describes the connection to the next device. It does not predict your internet speed. If a cable is suspect, compare with a short cable at the router and change one thing at a time. A router may limit ping replies even when it forwards traffic normally.

## Local throughput

- **Test FRITZ!Box** uses iPerf2 to send data from the laptop to a compatible FRITZ!Box for ten seconds. Follow the in-app instructions to enable the home network measurement point on port 4711. Leave internet access to that service disabled.
- **Local throughput (iPerf3)** measures both directions with a second device running an iPerf3 server. Open **Advanced test options** to enter its local IPv4 address.

[Advanced diagnostics](docs/screenshots/advanced-en.png) · [Settings](docs/screenshots/settings-en.png) · [Screenshot gallery](docs/screenshots/)

## Data and privacy

Quick checks send pings to the router and, when available, public internet targets. Optional downloads contact the selected HTTPS servers. HomeNetLens keeps settings and test history under `~/.local/share/netzdiagnose/` on Ubuntu and `%LOCALAPPDATA%\HomeNetLens` on Windows. The Windows data stays in the user profile when the EXE is moved. Review exported reports before sharing them. They can contain network names, IP addresses, device identifiers, location labels and command output.

## Build and test

See [building and verifying the packages](packaging/README.md) for the automated builds and the release checks.

Run the test suite with a graphical display for the interface tests. It uses simulated measurements and temporary settings.

```sh
python3 -B -m unittest -v
```
