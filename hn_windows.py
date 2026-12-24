"""Windows 11 network measurements. The UI and report format live in homenetlens."""
import base64
import ctypes as ct
from functools import lru_cache
import http.client
import ipaddress
import json
import os
from pathlib import Path
import socket
import ssl
import struct
import threading
from time import monotonic
from urllib.parse import urlsplit
from uuid import UUID


def powershell(runner, script):
    exe = Path(os.environ.get('SystemRoot', r'C:\Windows')) / 'System32/WindowsPowerShell/v1.0/powershell.exe'
    script = ("$ErrorActionPreference = 'Stop'; $ProgressPreference = 'SilentlyContinue'; "
              "[Console]::OutputEncoding = [System.Text.UTF8Encoding]::new($false); " + script)
    encoded = base64.b64encode(script.encode('utf-16-le')).decode('ascii')
    rc, out, err = runner([str(exe), '-NoProfile', '-NonInteractive', '-EncodedCommand', encoded], 15)
    try:
        if rc == 0:
            return json.loads(out.lstrip('\ufeff')), (out + '\n' + err).strip()
    except ValueError:
        pass
    return None, (out + '\n' + err).strip()


SNAPSHOT = """
$sort = @{Expression = 'RouteMetric'; Ascending = $true}
ConvertTo-Json -Depth 5 -InputObject @{
    interfaces = @(Get-NetAdapter | ForEach-Object {
        @{
            index = [int]$_.ifIndex; name = [string]$_.Name
            medium = [int]$_.InterfaceType; physicalMedium = [int]$_.NdisPhysicalMedium
            hardware = [bool]$_.HardwareInterface; operational = [int]$_.InterfaceOperationalStatus
            admin = [int]$_.InterfaceAdminStatus
            guid = [string]$_.InterfaceGuid
        }
    })
    addresses = @(Get-NetIPAddress -PolicyStore ActiveStore | Where-Object {
        [string]$_.AddressState -in @('Preferred','Deprecated') -and -not $_.SkipAsSource
    } | Select-Object InterfaceIndex, IPAddress, PrefixLength)
    defaults = @(Get-NetRoute -PolicyStore ActiveStore | Where-Object {
        $_.DestinationPrefix -in @('0.0.0.0/0', '::/0') -and [string]$_.State -ne 'Dead'
    } | Sort-Object -Property $sort | Select-Object InterfaceIndex, DestinationPrefix, NextHop)
}
"""


def number_index(dev):
    index = int(dev)
    if not 0 < index < 2**32:
        raise ValueError('Invalid Windows interface index')
    return index


def decode_snapshot(snapshot, wireless_info):
    for interface in snapshot['interfaces']:
        index = interface['index']
        medium = interface['medium']
        wireless = medium == 71 or interface['physicalMedium'] in (1, 9)
        kind = ('Virtuell (Windows)' if not interface['hardware'] else
                'WLAN' if wireless else 'LAN' if medium == 6 else 'Sonstiges')
        up = interface['operational'] == 1
        addresses = [ipaddress.ip_interface(f"{a['IPAddress'].split('%')[0]}/{a['PrefixLength']}")
                     for a in snapshot['addresses'] if a['InterfaceIndex'] == index]
        ipv4 = [a for a in addresses if a.version == 4 and not a.ip.is_loopback]
        ipv6 = [str(a.ip) for a in addresses if a.version == 6 and
                not (a.ip.is_link_local or a.ip.is_loopback or a.ip.is_unspecified)]
        defaults = {}
        for route in snapshot['defaults']:
            if up and route['InterfaceIndex'] == index:
                defaults.setdefault(route['DestinationPrefix'], route['NextHop'].split('%')[0])
        gw4 = defaults.get('0.0.0.0/0', '')
        gw6 = defaults.get('::/0', '')
        gw4 = '' if gw4 == '0.0.0.0' else gw4
        gw6 = '' if gw6 == '::' else gw6
        primary = next((a for a in ipv4 if gw4 and ipaddress.IPv4Address(gw4) in a.network),
                       ipv4[0] if ipv4 else None)
        v4 = bool(primary and '0.0.0.0/0' in defaults)
        v6 = bool(ipv6 and '::/0' in defaults)
        wi = wireless_info(interface['guid']) if kind == 'WLAN' and up else {}
        if not up:
            status = 'Deaktiviert' if interface['admin'] == 2 else 'Kein Link / nicht verbunden'
        elif not primary:
            status = 'Nur IPv6' if v6 else 'Keine IPv4 (DHCP prüfen)'
        else:
            status = ('IPv4 + IPv6' if v6 else 'IPv4-Route') if v4 else (
                'Nur IPv6-Route' if v6 else 'Keine Standardroute')
        yield dict(dev=str(index), interface_name=interface['name'], guid=interface['guid'],
                   type=kind, ips=[str(a.ip) for a in ipv4], source=str(primary.ip) if primary else '',
                   network4=str(primary.network) if primary else '', gateway=gw4, gateway6=gw6,
                   default4=v4, default6=v6, ips6=ipv6, ready=up, dhcp_gateway='',
                   ssid=wi.get('ssid', ''), bssid=wi.get('bssid', ''), status=status)


def adapters(runner):
    snapshot, raw = powershell(runner, SNAPSHOT)
    if not isinstance(snapshot, dict):
        raise OSError(raw or 'Get-NetAdapter returned no data')
    return list(decode_snapshot(snapshot, wlan_connection))


def lookup_route(runner, dev, target, src, *, constrain=True):
    """Use numeric inputs only and confirm the interface in both returned rows."""
    index = number_index(dev)
    destination = ipaddress.ip_address(target.split('%')[0])
    scoped = str(destination)
    if destination.version == 6 and destination.is_link_local:
        scoped = f"{scoped.split('%')[0]}%{index}"
    local = ipaddress.ip_address(src.split('%')[0]) if src else None
    local_text = f'{local}%{index}' if local and local.version == 6 and local.is_link_local else str(local)
    source = f" -LocalIPAddress '{local_text}'" if local else ''
    result, raw = powershell(
        runner,
        f"$r = @(Find-NetRoute -RemoteIPAddress '{scoped}'{source}" +
        (f" -InterfaceIndex {index}" if constrain else '') + """)
        ConvertTo-Json -Compress -InputObject @($r | Select-Object InterfaceIndex,IPAddress,NextHop)
        """,
    )
    if not isinstance(result, list):
        return {}, raw
    address = next((r for r in result if r.get('IPAddress')), {})
    route = next((r for r in result if r.get('NextHop')), {})
    if address.get('InterfaceIndex') != index or route.get('InterfaceIndex') != index:
        return {}, raw
    local = address['IPAddress'].split('%')[0]
    if src and ipaddress.ip_address(local) != ipaddress.ip_address(src.split('%')[0]):
        return {}, raw
    hop = route['NextHop'].split('%')[0]
    return dict(dev=dev, prefsrc=local, gateway='' if hop in ('0.0.0.0', '::') else hop,
                type='unicast'), raw


def wifi_details(runner, dev):
    index = number_index(dev)
    guid, _ = powershell(runner, f"""
    Get-NetAdapter | Where-Object InterfaceIndex -eq {index} |
        ForEach-Object {{ [string]$_.InterfaceGuid }} | ConvertTo-Json -Compress
    """)
    return wlan_connection(guid) if isinstance(guid, str) else {}


def counters(runner, dev):
    index = number_index(dev)
    values, _ = powershell(runner, f"""
    $adapter = Get-NetAdapter | Where-Object InterfaceIndex -eq {index}
    $stats = Get-NetAdapterStatistics -Name $adapter.Name
    $stats | Select-Object ReceivedPacketErrors, OutboundPacketErrors | ConvertTo-Json -Compress
    """)
    names = {'rx_errors': 'ReceivedPacketErrors', 'tx_errors': 'OutboundPacketErrors'}
    return {key: values[name] for key, name in names.items()
            if isinstance(values, dict) and isinstance(values.get(name), int)}


def link_rate(runner, dev):
    index = number_index(dev)
    values, raw = powershell(runner, f"""
    Get-NetAdapter | Where-Object InterfaceIndex -eq {index} |
        Select-Object ReceiveLinkSpeed, TransmitLinkSpeed | ConvertTo-Json -Compress
    """)
    rates = [values.get(name) for name in ('ReceiveLinkSpeed', 'TransmitLinkSpeed')] if isinstance(values, dict) else []
    rates = [rate for rate in rates if isinstance(rate, int) and 0 < rate < 2**64 - 1]
    return (f'{round(min(rates) / 1e6)} Mbit/s' if rates else '—'), raw


DWORD = ct.c_uint32
WORD = ct.c_uint16
HANDLE = ct.c_void_p
PTR = ct.c_void_p


class Sockaddr6(ct.Structure):
    _fields_ = [('family', WORD), ('port', WORD), ('flow', DWORD),
                ('address', ct.c_ubyte * 16), ('scope', DWORD)]


class Association(ct.Structure):
    _fields_ = [('ssid_length', DWORD), ('ssid', ct.c_ubyte * 32), ('bss_type', DWORD),
                ('bssid', ct.c_ubyte * 6), ('phy_type', DWORD), ('phy_index', DWORD),
                ('quality', DWORD), ('receive', DWORD), ('transmit', DWORD)]


class Connection(ct.Structure):
    _fields_ = [('state', DWORD), ('mode', DWORD), ('profile', WORD * 256), ('association', Association)]


def configure(dll, name, result, *args):
    function = getattr(dll, name)
    function.restype = result
    function.argtypes = args
    return function


def wlan_connection(guid):
    if not guid:
        return {}
    handle = HANDLE()
    data = PTR()
    try:
        wlan = ct.WinDLL('wlanapi', use_last_error=True)
        open_handle = configure(wlan, 'WlanOpenHandle', DWORD, DWORD, PTR, PTR, PTR)
        close_handle = configure(wlan, 'WlanCloseHandle', DWORD, HANDLE, PTR)
        free = configure(wlan, 'WlanFreeMemory', None, PTR)
        query = configure(wlan, 'WlanQueryInterface', DWORD, HANDLE, PTR, DWORD, PTR, PTR, PTR, PTR)
        if open_handle(2, None, ct.byref(DWORD()), ct.byref(handle)):
            return {}
        size = DWORD()
        identifier = (ct.c_ubyte * 16).from_buffer_copy(UUID(guid).bytes_le)
        # 7 denotes the current connection. Windows can deny access to location data.
        if (query(handle, identifier, 7, None, ct.byref(size), ct.byref(data), None)
                or not data.value or size.value < ct.sizeof(Connection)):
            return {}
        a = Connection.from_address(data.value).association
        signal = -100 + a.quality / 2 if a.quality <= 100 else None
        return dict(ssid=bytes(a.ssid[:min(a.ssid_length, 32)]).decode('utf-8', 'replace'),
                    bssid=bytes(a.bssid).hex(':'), signal=signal, freq='',
                    rx=f'{a.receive / 1000:g} Mbit/s' if a.receive else '',
                    tx=f'{a.transmit / 1000:g} Mbit/s' if a.transmit else '',
                    raw=f'Windows WLAN quality: {a.quality}%')
    except (OSError, ValueError):
        return {}
    finally:
        if data.value:
            free(data)
        if handle.value:
            close_handle(handle, None)


@lru_cache(maxsize=1)
def icmp_functions():
    dll = ct.WinDLL('iphlpapi', use_last_error=True)
    return (
        configure(dll, 'IcmpCreateFile', HANDLE),
        configure(dll, 'Icmp6CreateFile', HANDLE),
        configure(dll, 'IcmpCloseHandle', ct.c_int, HANDLE),
        configure(dll, 'IcmpSendEcho2Ex', DWORD, HANDLE, HANDLE, PTR, PTR, DWORD, DWORD,
                  PTR, WORD, PTR, PTR, DWORD, DWORD),
        configure(dll, 'Icmp6SendEcho2', DWORD, HANDLE, HANDLE, PTR, PTR, PTR, PTR,
                  PTR, WORD, PTR, PTR, DWORD, DWORD),
    )


def address6(text, index):
    addr = ipaddress.IPv6Address(text.split('%')[0])
    return Sockaddr6(socket.AF_INET6, 0, 0, (ct.c_ubyte * 16).from_buffer_copy(addr.packed),
                     index if addr.is_link_local else 0)


IP_REQ_TIMED_OUT = 11010
DEFAULT_ECHO_TIMEOUT_MS = 800
INTERNET_ECHO_TIMEOUT_MS = 2000


def echo_samples(dev, target, source, count, pause, check_cancel, *,
                 timeout_ms=DEFAULT_ECHO_TIMEOUT_MS, events=None):
    """Collect synchronous, source-bound ICMP replies and preserve loss separately from API errors."""
    index = number_index(dev)
    dest = ipaddress.ip_address(target)
    create4, create6, close, send4, send6 = icmp_functions()
    if dest.version == 4:
        handle = create4()
        source_arg = int.from_bytes(ipaddress.IPv4Address(source).packed, 'little')
        dest_arg = int.from_bytes(dest.packed, 'little')
        send, reply_fields = send4, 4
    else:
        handle = create6()
        source6, dest6 = address6(source, index), address6(str(dest), index)
        source_arg, dest_arg = ct.byref(source6), ct.byref(dest6)
        send, reply_fields = send6, 28
    if handle in (None, PTR(-1).value):
        raise OSError(ct.get_last_error(), 'ICMP handle')
    payload, reply = ct.create_string_buffer(b'HomeNetLens'), ct.create_string_buffer(1024)
    samples = []
    # Unreachable, timeout and TTL replies count as loss. Driver/API failures invalidate the test.
    no_reply = {11002, 11003, 11004, 11005, IP_REQ_TIMED_OUT, 11013, 11014,
                11040, 11041, 11042, 11043, 11045}
    try:
        for i in range(count):
            check_cancel()
            start = monotonic()
            ct.set_last_error(0)
            replies = send(handle, None, None, None, source_arg, dest_arg, payload, len(payload)-1,
                           None, reply, len(reply), timeout_ms)
            if replies:
                status, rtt = struct.unpack_from('<II', reply, reply_fields)
            else:
                status, rtt = ct.get_last_error(), None
            elapsed_ms = (monotonic() - start) * 1000
            if events is not None and (status or not replies or rtt > DEFAULT_ECHO_TIMEOUT_MS):
                events.append(dict(sequence=i+1, status=status, elapsed_ms=round(elapsed_ms, 1),
                                   result='reply' if replies else 'last_error',
                                   rtt_ms=rtt if replies and status == 0 else None))
            if (status != 0 and status not in no_reply) or (not replies and not status):
                raise OSError(status, f'ICMP echo #{i+1}')
            samples.append(float(rtt) if replies and status == 0 else None)
            remaining = .2 - (monotonic() - start)
            if i + 1 < count and remaining > 0:
                pause(remaining)
    finally:
        close(handle)
    return samples


UNICAST_IF = 31  # Winsock IP_UNICAST_IF and IPV6_UNICAST_IF


class BoundHTTPSConnection(http.client.HTTPSConnection):
    def __init__(self, host, port, index, sources, connect_timeout=8):
        super().__init__(host, port, timeout=min(5, connect_timeout), context=ssl.create_default_context())
        self.connect_timeout = connect_timeout
        self.index = index
        self.sources = sources
        self.remote_ip = ''
        self.tls_ms = None
        self.transport = None

    def connect(self):
        family = socket.AF_INET if ipaddress.ip_address(self.sources[0]).version == 4 else socket.AF_INET6
        start = monotonic()
        last_error = None
        for address in socket.getaddrinfo(self.host, self.port, family, socket.SOCK_STREAM):
            remote = address[4]
            for source in self.sources:
                remaining = self.connect_timeout - (monotonic() - start)
                if remaining <= 0:
                    raise TimeoutError('HTTPS connect')
                raw = socket.socket(family, socket.SOCK_STREAM)
                try:
                    raw.settimeout(remaining)
                    if family == socket.AF_INET:
                        raw.setsockopt(socket.IPPROTO_IP, UNICAST_IF, struct.pack('!I', self.index))
                    else:
                        raw.setsockopt(socket.IPPROTO_IPV6, UNICAST_IF, struct.pack('=I', self.index))
                    local = (source, 0) if family == socket.AF_INET else (source, 0, 0, 0)
                    raw.bind(local)
                    raw.connect(remote)
                    self.sock = self._context.wrap_socket(raw, server_hostname=self.host)
                    self.transport = self.sock
                    self.remote_ip = remote[0]
                    self.tls_ms = (monotonic() - start) * 1000
                    return
                except OSError as exc:
                    last_error = exc
                    raw.close()
        raise OSError(f'HTTPS connection unavailable: {last_error}')


def transfer(dev, sources, url, limit, check_cancel, *, timeout=20):
    """Perform a capped HTTPS transfer over one Windows interface, without redirects or proxies."""
    url = urlsplit(url)
    connection = BoundHTTPSConnection(url.hostname, url.port or 443, number_index(dev), sources,
                                      connect_timeout=min(8, timeout))
    target = url.path or '/'
    if url.query:
        target += '?' + url.query
    received = status = 0
    elapsed = 0.0
    partial = False
    acceptable = False
    interrupted = False
    deadline = monotonic() + timeout
    # Close a stalled socket even if a server continually drips HTTP header bytes.
    def abort():
        if connection.transport:
            try:
                connection.transport.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass
    timer = threading.Timer(timeout, abort)
    timer.daemon = True
    timer.start()
    try:
        check_cancel()
        connection.request('GET', target, headers={'Range': f'bytes=0-{limit-1}',
                                                    'Accept-Encoding': 'identity'})
        with connection.getresponse() as response:
            status = response.status
            content = response.getheader('Content-Type', '').lower()
            encoding = response.getheader('Content-Encoding', 'identity').lower()
            acceptable = (status in (200, 206) and encoding == 'identity' and
                          not any(x in content for x in ('text/', 'json', 'xml')))
            if acceptable:
                start = monotonic()
                try:
                    while received < limit and monotonic() < deadline:
                        check_cancel()
                        block = response.read1(min(65536, limit - received))
                        if not block:
                            # EOF before a promised Content-Length is not a successful
                            # short download. A planned deadline may also close the socket.
                            interrupted = (response.length not in (None, 0) and monotonic() < deadline)
                            break
                        received += len(block)
                except http.client.IncompleteRead:
                    interrupted = True
                except OSError:
                    partial = True
                    interrupted = monotonic() < deadline
                finally:
                    elapsed = monotonic() - start
                partial = partial or monotonic() >= deadline or (received == limit and response.length != 0)
                if interrupted:
                    acceptable = False
    finally:
        timer.cancel()
        connection.close()
    return dict(status=status, bytes=received, elapsed=elapsed, partial=partial, acceptable=acceptable,
                interrupted=interrupted,
                remote_ip=connection.remote_ip, https_ms=connection.tls_ms)
