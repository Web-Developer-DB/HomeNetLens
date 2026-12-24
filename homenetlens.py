#!/usr/bin/env python3
"""Home network diagnostics for Linux and Windows."""
import concurrent.futures as cf
from collections import OrderedDict
import datetime as dt
import gc
import ipaddress
import json
import os
from pathlib import Path
import queue
import re
import shutil
import statistics
import math
from urllib.parse import urlsplit
from time import sleep, monotonic
from contextvars import ContextVar, copy_context
import signal
import subprocess
import sys
import threading
import tempfile
from io import BytesIO
import http.client

import hn_windows
import hn_advice

APP_VERSION = '3.1.1'
MULTI_SERVER_VERSIONS = ('2.2','2.3','2.4','2.5','2.6','2.6.1','2.6.2','3.0','3.0.1','3.0.2','3.1.0',APP_VERSION)
WINDOWS = sys.platform == 'win32'
UI_FONT = 'Segoe UI' if WINDOWS else 'Ubuntu'


def data_directory():
    if WINDOWS:
        profile = Path(os.environ.get('LOCALAPPDATA') or Path.home() / 'AppData' / 'Local')
        return profile / 'HomeNetLens'
    return Path.home() / '.local/share/netzdiagnose'


STORE = data_directory() / 'messungen'
SERVERS = [
    ('Hetzner – Falkenstein','https://fsn1-speed.hetzner.com/100MB.bin'),
    ('Hetzner – Nürnberg','https://nbg1-speed.hetzner.com/100MB.bin'),
    ('OVHcloud – Roubaix','https://lil1-rbx.speedtest.network.ovh.net/files/100Mb.dat'),
    ('Artfiles','https://speed.af.de/files/100MB.bin'),
]
LIMIT = 104857600  # 100 MiB je Versuch
REFERENCE_PROBE_LIMIT = 65536
REFERENCE_PROBE_TIMEOUT = 5
PING_PROBE_COUNT = 3
CONFIG = STORE.parent / 'referenzserver.json'

COLORS = {'OK':'#18764a', 'WARNUNG':'#a05a00', 'KRITISCH':'#b42318', 'INFO':'#2459a6', 'OFFEN':'#667085'}
FIELDS = [
    ('local_loss', 'Verlust · Router IPv4'), ('latency', 'Ping Ø · Router IPv4'),
    ('jitter', 'Schwankung · IPv4'),
    ('local_loss6', 'Verlust · Router IPv6'), ('latency6', 'Ping Ø · Router IPv6'),
    ('jitter6', 'Schwankung · IPv6'), ('link', 'Linkrate am Notebook'),
    ('signal', 'WLAN-Signal'), ('rx_errors', 'Empfangsfehler'), ('tx_errors', 'Sendefehler'),
    ('download', 'Internet-Download'), ('internet_loss', 'Verlust · 1.1.1.1'),
    ('internet_loss2', 'Verlust · 8.8.8.8'), ('internet_latency', 'Ping Ø · 1.1.1.1'),
    ('internet_latency2', 'Ping Ø · 8.8.8.8'), ('tcp_down', 'Lokal · Download'),
    ('tcp_up', 'Lokal · Upload'), ('internet_loss6', 'Verlust · Internet IPv6'),
    ('internet_latency6', 'Ping Ø · Internet IPv6')
]
INTERNET6 = '2606:4700:4700::1111'
INTERNET_PING_TARGETS = {'Internet': '1.1.1.1', 'Internet 2': '8.8.8.8', 'Internet IPv6': INTERNET6}
MODES = {'local': 'Nur Heimnetz', 'ping': 'Heimnetz + Internet-Ping',
         'download': 'Mit Internet-Download', 'iperf': 'Lokaler Durchsatz (iPerf3)',
         'quick': 'Schnelldiagnose', 'fritz': 'FRITZ!Box messen (iPerf2)'}
PLAN_MODES = {'quick': MODES['quick'], 'local': MODES['local'], 'fritz': 'FRITZ!Box messen'}
INTERNET_MODES = ('quick', 'ping', 'download')
FRITZ_PORT = '4711'
FRITZ_SECONDS = 10
FRITZ_SETUP = (
    '1. Öffne in der FRITZ!Box „Hilfe und Info“ → „FRITZ!Box Support“ → „Durchsatzmessungen“.\n\n'
    '2. Aktiviere den Messpunkt für einen Iperf-Client im Heimnetz (Port 4711) und übernimm die Einstellung. '
    'Lass den Zugriff aus dem Internet ausgeschaltet.\n\n'
    '3. Starte die Messung. Anschließend kannst du den Messpunkt wieder ausschalten.'
)
IPERF2_VERSION = r'\biperf(?:2)?(?: version)? 2\.'
IPERF2_MISSING = 'Für diesen Test fehlt iPerf2. Öffne „Einstellungen → Werkzeuge“ oder nutze „sudo apt install iperf“.'

# Nur diese Ubuntu-Pakete dürfen an die Paketverwaltung übergeben werden.
TOOLS = {
    'iproute2': ('ip', 'Netzwerkanschlüsse und Router finden'),
    'iputils-ping': ('ping', 'Antwortzeiten und Paketverlust messen'),
    'ethtool': ('ethtool', 'Geschwindigkeit des LAN-Anschlusses lesen'),
    'iw': ('iw', 'WLAN-Signal und Funkverbindung prüfen'),
    'curl': ('curl', 'Internet-Download messen'),
    'iperf': ('iperf', 'FRITZ!Box messen (iPerf2)'),
    'iperf3': ('iperf3', 'Zweites Gerät im Heimnetz testen (iPerf3)'),
}
BASE_TOOLS = ('iproute2', 'iputils-ping')
GUI_PACKAGES = ('python3-tk', 'python3-pil')


LANGUAGES = {'en': 'English', 'de': 'Deutsch'}
LANGUAGE = 'en'


def tr(message, *args):
    """Translate application text before substituting measurements and user data."""
    template = ENGLISH.get(message, message) if LANGUAGE == 'en' else message
    return template.format(*args) if args else template


def adapter_name(kind):
    if kind.startswith('Virtuell ('):
        return tr('Virtuell (') + kind[len('Virtuell ('):]
    return tr(kind)


def read_language():
    try:
        settings = json.loads(CONFIG.with_name('einstellungen.json').read_text(encoding='utf-8'))
        language = settings['language']
        return language if language in LANGUAGES else 'en'
    except (OSError, ValueError, KeyError, TypeError):
        return 'en'


def install_packages(packages):
    """Der Systemdialog übernimmt die Anmeldung. Die App bleibt unprivilegiert."""
    packages = list(dict.fromkeys(packages))
    if not packages or not set(packages).issubset(set(TOOLS).union(GUI_PACKAGES)):
        raise ValueError(tr('Ungültige Paketauswahl'))
    manual = tr('Im Ubuntu-Terminal ausführen:\nsudo apt install ') + ' '.join(packages)
    if WINDOWS:
        return tr('Diese Windows-Ausgabe bringt die Messwerkzeuge für ihre Plattform mit.')
    if not all(os.access(path, os.X_OK) for path in ('/usr/bin/pkexec','/usr/bin/apt-get')):
        return tr('Die automatische Installation ist hier nicht verfügbar.\n\n') + manual
    args = ['/usr/bin/pkexec', '--disable-internal-agent', '/usr/bin/apt-get',
            '--yes', '--no-remove', '--no-upgrade', '--no-install-recommends', 'install', *packages]
    try:
        result = subprocess.run(args, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                                stderr=subprocess.STDOUT, text=True, errors='replace', cwd='/')
    except OSError as exc:
        return tr('Installation konnte nicht gestartet werden. {}\n\n', exc) + manual
    if result.returncode == 0:
        return ''
    if result.returncode == 126:
        return tr('Installation abgebrochen. Du kannst sie später erneut starten.')
    if result.returncode == 127:
        return tr('Ubuntu hat die Installation nicht freigegeben.\n\n') + manual
    details = result.stdout.strip()[-450:]
    return (tr('Installation fehlgeschlagen. Prüfe die Internetverbindung und warte, bis andere Softwareupdates fertig sind.\n\n') + manual + '\n\n' + details)


def load_graphics():
    global tk, ttk, messagebox, filedialog, simpledialog, tkfont, Image, ImageDraw
    missing = []
    try:
        import tkinter as tk
        from tkinter import ttk, messagebox, filedialog, simpledialog, font as tkfont
    except ImportError:
        missing.append('python3-tk')
    try:
        from PIL import Image, ImageDraw
    except ImportError:
        missing.append('python3-pil')
    return missing


def setup_graphics(missing):
    """Vor dem ersten Tk-Fenster, auch wenn Tk selbst fehlt."""
    prompt = (tr('Für die Oberfläche fehlen folgende Ubuntu-Pakete\n\n') + ', '.join(missing) +
              tr('\n\nJetzt installieren? Ubuntu fragt nach der Berechtigung.'))
    zenity = '/usr/bin/zenity'
    display = os.getenv('DISPLAY') or os.getenv('WAYLAND_DISPLAY')
    if os.access(zenity, os.X_OK) and display:
        def dialog(kind, text):
            return subprocess.run([zenity, kind, '--title=HomeNetLens', '--no-markup', '--text', text]).returncode
        if dialog('--question', prompt):
            return False
    elif display and 'python3-tk' not in missing:
        if not messagebox.askokcancel('HomeNetLens', prompt):
            return False
        def dialog(kind, text):
            messagebox.showerror('HomeNetLens', text)
    else:
        if not sys.stdin.isatty():
            raise SystemExit(tr('Bitte im Terminal installieren mit sudo apt install ') + ' '.join(missing))
        if input(prompt + tr(' [j/N] ')).strip().lower() not in ('yes','y','ja','j'):
            return False
        def dialog(kind, text):
            print(text, file=sys.stderr)
    error = install_packages(missing)
    if error or load_graphics():
        dialog('--error', error or tr('Die Oberfläche fehlt weiterhin. Starte die App mit /usr/bin/python3.'))
        return False
    return True


MISSING_GRAPHICS = load_graphics()


class MeasurementCancelled(Exception):
    """Benutzer hat die laufende Messung abgebrochen."""


CANCEL = ContextVar('measurement_cancel', default=None)


def check_cancel():
    event = CANCEL.get()
    if event is not None and event.is_set():
        raise MeasurementCancelled()


def pause(seconds):
    event = CANCEL.get()
    if event is None:
        sleep(seconds)
    elif event.wait(seconds):
        raise MeasurementCancelled()


def stop_process(p):
    if WINDOWS:
        try:
            p.terminate()
            return p.communicate(timeout=1)
        except subprocess.TimeoutExpired:
            p.kill()
            return p.communicate()
    # Nur die von diesem Programm gestartete Prozessgruppe beenden.
    try:
        os.killpg(p.pid, signal.SIGTERM)
    except ProcessLookupError:
        pass
    try:
        return p.communicate(timeout=0.4)
    except subprocess.TimeoutExpired:
        try:
            os.killpg(p.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
        return p.communicate()


def run(args, timeout=10):
    check_cancel()
    env = {**os.environ, 'LC_ALL': 'C'}
    if getattr(sys, 'frozen', False) and not WINDOWS:
        # PyInstaller's libraries are for this process. Use native libraries for host tools.
        previous = env.pop('LD_LIBRARY_PATH_ORIG', None)
        if previous is None:
            env.pop('LD_LIBRARY_PATH', None)
        else:
            env['LD_LIBRARY_PATH'] = previous
    options = ({'creationflags': subprocess.CREATE_NO_WINDOW, 'encoding': 'utf-8'}
               if WINDOWS else {'start_new_session': True})
    try:
        p = subprocess.Popen(args, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                             stdin=subprocess.DEVNULL, text=True, errors='replace', env=env, **options)
    except OSError as e:
        return -1, '', str(e)
    deadline = monotonic() + timeout
    try:
        while True:
            check_cancel()
            left = deadline - monotonic()
            if left <= 0:
                out, err = stop_process(p)
                return -1, out, (err or '') + tr('\nZeitlimit ({:g} s) überschritten', timeout)
            try:
                out, err = p.communicate(timeout=min(.15,left))
                check_cancel()
                return p.returncode, out, err
            except subprocess.TimeoutExpired:
                continue
    except BaseException:
        stop_process(p)
        raise


def data(args, timeout=10):
    rc, out, err = run(args, timeout)
    try: return json.loads(out) if rc == 0 else None
    except ValueError: return None


def route_details(dev, target='1.1.1.1', src=None):
    if WINDOWS:
        return hn_windows.lookup_route(run, dev, target, src)
    family = '-6' if ':' in target else '-4'
    args=['ip','-j',family,'route','get',target]
    if src: args+=['from',src]
    args+=['oif',dev]
    rc,out,err=run(args)
    raw=' '.join(args)+'\n'+out+'\n'+err
    try:
        r=json.loads(out)
        if rc==0 and isinstance(r,list) and r and r[0].get('dev')==dev:
            return r[0],raw
    except (ValueError,TypeError): pass
    return {},raw


def route(dev, target='1.1.1.1', src=None):
    return route_details(dev,target,src)[0]


def readfile(path):
    try: return path.read_text().strip()
    except OSError: return ''


def wifi_info(dev):
    if WINDOWS:
        wi = hn_windows.wifi_details(run, dev)
        return dict({'ssid':'', 'bssid':'', 'signal':None, 'tx':'', 'rx':'', 'freq':'', 'raw':''}, **wi)
    _, out, _ = run(['iw','dev',dev,'link'])
    def get(pattern):
        m = re.search(pattern,out,re.M); return m.group(1).strip() if m else ''
    sig = get(r'^\s*signal:\s*(-?\d+(?:\.\d+)?)\s*dBm')
    return {'ssid':get(r'^\s*SSID:\s*(.+)'), 'bssid':get(r'^Connected to\s+(\S+)'), 'signal':float(sig) if sig else None,
            'tx':get(r'^\s*tx bitrate:\s*([\d.]+\s*[MG]Bit/s)'), 'rx':get(r'^\s*rx bitrate:\s*([\d.]+\s*[MG]Bit/s)'), 'freq':get(r'^\s*freq:\s*(\d+)'), 'raw':out}


def default_route(dev, family):
    routes = data(['ip', '-j', family, 'route', 'show', 'default', 'dev', dev]) or []
    usable = [r for r in routes if r.get('type', 'unicast') == 'unicast'
              and not {'linkdown', 'dead'}.intersection(r.get('flags', []))]
    return min(usable, key=lambda r: r.get('metric', 0), default={})


def local_ipv4(a, value):
    """Erlaubt ein einzelnes anderes Gerät im IPv4-Netz der gewählten Quelle."""
    addr = ipaddress.IPv4Address(value)
    network = ipaddress.IPv4Network(a['network4'])
    if (addr not in network or str(addr) in a['ips'] or addr.is_multicast or
            addr.is_loopback or addr.is_unspecified or int(addr) == 0xffffffff or
            (network.prefixlen < 31 and addr in (network.network_address, network.broadcast_address))):
        raise ValueError(tr('Keine lokale Routeradresse'))
    return str(addr)


def dhcp_router(a):
    # Nur die Routeroption verwenden. DHCP-Server und DNS können andere Geräte sein.
    if not a.get('network4'):
        return ''
    rc, out, _ = run(['nmcli', '-g', 'DHCP4.OPTION', 'device', 'show', a['dev']], 2)
    if rc == 0:
        for option in re.split(r'[|\n]', out):
            key, _, value = option.partition('=')
            if key.strip() == 'routers':
                for candidate in value.replace(',', ' ').split():
                    try:
                        return local_ipv4(a, candidate)
                    except ValueError:
                        continue
    return ''


def router4(a):
    for key, origin in [('manual_gateway','manuell'), ('gateway','Standardroute'), ('dhcp_gateway','DHCP')]:
        if a.get(key):
            return a[key], origin
    return '', ''


def has_default4(a):
    return a.get('default4', bool(a.get('gateway')))


def internet6(a):
    return bool(a.get('default6') and a.get('ips6'))


def connection_key(a):
    return tuple(a.get(key) for key in ('dev','guid','source','network4','ssid','bssid','gateway',
                                         'dhcp_gateway','gateway6','default4','default6'))


def adapter_display(a):
    return a.get('interface_name') or a['dev']


def adapters():
    if WINDOWS:
        try:
            return hn_windows.adapters(run)
        except (OSError, ValueError, KeyError, TypeError) as exc:
            raise RuntimeError(tr('Windows konnte die Netzwerkadapter nicht lesen. {}', exc)) from exc
    interfaces = data(['ip','-j','-d','link','show'])
    addresses = data(['ip','-j','addr','show'])
    if not isinstance(interfaces,list) or not isinstance(addresses,list): raise RuntimeError(tr('Netzwerkadapter konnten nicht gelesen werden (iproute2 prüfen).'))
    by_dev={a.get('ifname'):a.get('addr_info',[]) for a in addresses}
    result=[]
    for a in interfaces:
        dev=a.get('ifname',''); flags=a.get('flags',[])
        if not dev or 'LOOPBACK' in flags: continue
        sys=Path('/sys/class/net')/dev
        kind=a.get('linkinfo',{}).get('info_kind','')
        wireless=(sys/'wireless').exists() or (sys/'phy80211').exists()
        typ='WLAN' if wireless else 'VLAN' if kind=='vlan' else 'Virtuell ('+kind+')' if kind else 'LAN' if a.get('link_type')=='ether' else 'Sonstiges'
        info = [x for x in by_dev.get(dev, []) if not x.get('tentative') and not x.get('dadfailed')]
        v4 = [x for x in info if x.get('family') == 'inet' and x.get('scope') == 'global']
        ips = [x['local'] for x in v4]
        v6 = [x for x in info if x.get('family') == 'inet6']
        ips6 = [x['local'] for x in v6 if x.get('scope') == 'global']
        link_up = 'UP' in flags and ('LOWER_UP' in flags or a.get('operstate') in ('UP','UNKNOWN'))
        default = default_route(dev, '-4') if ips and link_up else {}
        default6 = default_route(dev, '-6') if v6 and link_up else {}
        gw = default.get('gateway', '')
        r = route(dev, gw) if gw else {}
        src = r.get('prefsrc') or default.get('prefsrc')
        if src not in ips:
            src = ips[0] if ips else ''
        prefix = next((x.get('prefixlen') for x in v4 if x['local'] == src), None)
        network = str(ipaddress.IPv4Interface(f'{src}/{prefix}').network) if prefix is not None else ''
        wi = wifi_info(dev) if wireless and link_up else {}
        item = dict(dev=dev, type=typ, ips=ips, source=src, network4=network, gateway=gw,
                    default4=bool(default), gateway6=default6.get('gateway',''), default6=bool(default6),
                    ips6=ips6, ready=link_up, ssid=wi.get('ssid',''), bssid=wi.get('bssid',''))
        item['dhcp_gateway'] = dhcp_router(item) if link_up else ''
        if not link_up:
            status = 'Deaktiviert' if 'UP' not in flags else 'Kein Link / nicht verbunden'
        elif not ips:
            status = 'Nur IPv6' if default6 else 'Keine IPv4 (DHCP prüfen)'
        elif default:
            status = 'IPv4 + IPv6' if default6 else 'IPv4-Route'
        else:
            status = 'Nur IPv6-Route' if default6 else 'Keine Standardroute'
        item['status'] = status
        result.append(item)
    return result


def parse_ping(out):
    m=re.search(r'(\d+) packets transmitted,\s*(\d+) (?:packets )?received',out)
    if not m: return None
    sent,received=map(int,m.groups())
    if not sent or not 0<=received<=sent: return None
    samples=[None]*sent
    for s,t in re.findall(r'icmp_seq=(\d+).*?time[=<]([\d.]+)\s*ms',out):
        i=int(s)-1
        if 0<=i<sent: samples[i]=float(t)
    return ping_result(samples, received)


def ping_result(samples, received=None):
    sent = len(samples)
    vals=[v for v in samples if v is not None]
    if received is None:
        received = len(vals)
    differences=[abs(b-a) for a,b in zip(samples,samples[1:]) if a is not None and b is not None]
    return {'sent':sent,'received':received,'loss':100*(sent-received)/sent,'avg':statistics.mean(vals) if vals else None,'max':max(vals) if vals else None,'jitter':statistics.mean(differences) if differences else None,'samples':samples}


def ping_seconds(count):
    return math.ceil(int(count) * .8 + 4) if WINDOWS else int(count) // 5


def ping(dev,target,count,src=None):
    r,diagnostic=route_details(dev,target,src)
    if not r: return None,diagnostic+tr('\nKeine Route über den gewählten Adapter.')
    if WINDOWS:
        timeout = (hn_windows.INTERNET_ECHO_TIMEOUT_MS if target in INTERNET_PING_TARGETS.values()
                   else hn_windows.DEFAULT_ECHO_TIMEOUT_MS)
        events = []
        def trace():
            return f'\nICMP timeout_ms={timeout}\nICMP events: ' + json.dumps(events)
        try:
            effective, path = hn_windows.lookup_route(run, dev, target, r['prefsrc'], constrain=False)
            if not effective:
                return None, path + tr('\nKeine Route über den gewählten Adapter.')
            samples = hn_windows.echo_samples(dev, target, r['prefsrc'], count, pause, check_cancel,
                                              timeout_ms=timeout, events=events)
        except OSError as exc:
            return None, f'{diagnostic}\n{exc}' + trace()
        result = ping_result(samples)
        result.update(timeout_ms=timeout, icmp_events=events)
        return result, diagnostic + '\nICMP ms: ' + json.dumps(samples) + trace()
    addr = ipaddress.ip_address(target)
    scoped = f'{target}%{dev}' if addr.version == 6 and addr.is_link_local else target
    rc,out,err=run(['ping',f'-{addr.version}','-n','-I',dev,'-i','0.2','-W','2','-c',str(count),scoped],count*.2+12)
    # Ein normal abgeschlossener Ping ohne Antwort ist 100 % Verlust, kein fehlender Messwert.
    # Der Gerätename bindet den Socket; die tatsächlich gemeldete Quelle prüfen.
    source_match=re.search(r'^PING .*? from (\d+\.\d+\.\d+\.\d+)',out,re.M)
    if src and source_match and source_match.group(1)!=src:
        return None,diagnostic+'\n'+out+'\n'+err+tr('\nAbweichende Ping-Quelladresse.')
    return (parse_ping(out) if rc in (0,1) else None),diagnostic+'\n'+out+'\n'+err


def loss_status(p):
    if p is None: return 'OFFEN'
    return 'KRITISCH' if p['loss']>=2 else 'WARNUNG' if p['loss']>0 else 'OK'


def num(v,unit=''):
    return '—' if v is None else f'{v:.1f}{unit}'


def internet_ping_note(p, fallback):
    if not WINDOWS or not p or 'icmp_events' not in p:
        return fallback
    missed = p['sent'] - p['received']
    if missed:
        timeouts = sum(e['status'] == hn_windows.IP_REQ_TIMED_OUT for e in p['icmp_events'])
        if timeouts == missed:
            return tr('{} von {} ohne Antwort nach {} ms', missed, p['sent'], p['timeout_ms'])
        return tr('{} von {} ohne Echo · Zeitlimit: {} · ICMP-Fehler: {}',
                  missed, p['sent'], timeouts, missed - timeouts)
    return tr('{} von {} Pings beantwortet', p['received'], p['sent'])


def ping_preflight_note(preflight, name):
    status = (preflight or {}).get(name, {}).get('status')
    if status == 'unanswered':
        return tr('Vorprüfung ohne Ping-Antwort · nicht gemessen')
    if status == 'unavailable':
        return tr('Vorprüfung nicht auswertbar · nicht gemessen')
    return ''


def external_ping_values(pings, preflight=None):
    """RTT end-to-end from the selected adapter, not router-to-server only."""
    result={}
    for suffix,name,target in [('', 'Internet', '1.1.1.1'),('2','Internet 2','8.8.8.8')]:
        p=pings.get(name) or {}; avg=p.get('avg'); loss=p.get('loss')
        result['internet_latency'+suffix]={'value':num(avg,' ms'), 'status':'OFFEN' if avg is None else 'INFO',
            'note':tr('{} · Max. {} · Schwankung {}', target, num(p.get('max'),' ms'), num(p.get('jitter'),' ms')) if p else tr('{} · Keine auswertbare Ping-Messung', target)}
        result['internet_loss'+suffix]={'value':num(loss,' %'),'status':loss_status(p) if loss is not None else 'OFFEN',
            'note':tr('{} / {} ohne Antwort · ICMP kann gedrosselt werden', p.get('sent',0)-p.get('received',0), p.get('sent',0)) if p else tr('Keine auswertbare Ping-Messung · Rohdaten prüfen')}
        row = result['internet_loss'+suffix]
        row['note'] = internet_ping_note(p, row['note'])
        if not p and (note := ping_preflight_note(preflight, name)):
            row['note'] = note
            result['internet_latency'+suffix]['note'] = target + ' · ' + note
    return result


def enrich_report(report):
    for key,row in external_ping_values(report.get('pings',{}), report.get('ping_preflight')).items():
        report['values'].setdefault(key,row)
    return report


def reference_ping(row):
    """Pooled ICMP loss and response-weighted RTT across attempts to the same IP.
    Mixed IPs are not pooled; attempts remain available individually.
    """
    usable = [a for a in row.get('attempts',[]) if 'preflight' not in row or a.get('mbps') is not None]
    attempts=[a for a in usable if a.get('ping') is not None]
    ips = {a.get('remote_ip') for a in usable
           if a.get('remote_ip') and (a.get('ping') is not None or a.get('https_ms') is not None)}
    if len(ips)>1: return {'avg':None,'loss':None,'max':None,'https':None,'mixed':True}
    ps=[a['ping'] for a in attempts]
    sent=sum(p.get('sent',0) for p in ps); received=sum(p.get('received',0) for p in ps)
    weighted=[(p['avg'],p['received']) for p in ps if p.get('avg') is not None and p.get('received',0)>0]
    n=sum(w for _,w in weighted)
    peaks=[p['max'] for p in ps if p.get('max') is not None]
    tls=[a['https_ms'] for a in usable if a.get('https_ms') is not None]
    return {'avg':sum(v*w for v,w in weighted)/n if n else None,'loss':100*(sent-received)/sent if sent else None,
            'max':max(peaks) if peaks else None,'https':statistics.median(tls) if tls else None,'mixed':False}


def ethernet_rate(dev):
    if WINDOWS:
        return hn_windows.link_rate(run, dev)
    _,out,err=run(['ethtool',dev]); m=re.search(r'Speed:\s*(\d+)Mb/s',out)
    if m: return m.group(1)+' Mbit/s',out+err
    s=readfile(Path('/sys/class/net')/dev/'speed')
    return (s+' Mbit/s' if s.isdigit() and int(s)>0 else '—'),out+err


def valid_url(url):
    if not isinstance(url, str):
        return False
    try:
        u=urlsplit(url)
        return (u.scheme=='https' and bool(u.hostname) and not u.username and not u.password
                and not u.fragment and not any(c.isspace() or ord(c)<32 for c in url)
                and u.port in (None,443))
    except ValueError: return False


def curl_base(dev, family=4):
    return ['curl','-q',f'--ipv{family}','--interface','if!'+dev,'--noproxy','*',
            '--silent','--show-error','--connect-timeout','8','--proto','=https','--globoff']


def probe_server(dev, ips, url, src=None):
    """Check the actual HTTPS file over the selected adapter, with a small range request."""
    check_cancel()
    result = {'reachable':False, 'raw':'', 'reason':'unavailable'}
    try:
        if WINDOWS:
            reading = hn_windows.transfer(dev, [src] if src else ips, url, REFERENCE_PROBE_LIMIT,
                                          check_cancel, timeout=REFERENCE_PROBE_TIMEOUT)
            result.update(reachable=bool(reading['acceptable'] and reading['bytes'] > 0),
                          raw=json.dumps(reading))
            if reading['status'] and reading['status'] not in (200,206):
                result.update(reason='http',http_status=reading['status'])
            elif reading['status'] in (200,206):
                result['reason'] = 'invalid'
        else:
            family = ipaddress.ip_address(ips[0]).version
            fmt = '%{http_code} %{size_download} %{local_ip} %{remote_ip} %{content_type}'
            rc, out, err = run(curl_base(dev, family)+[
                '--connect-timeout',str(REFERENCE_PROBE_TIMEOUT), '--max-time',str(REFERENCE_PROBE_TIMEOUT),
                '--range',f'0-{REFERENCE_PROBE_LIMIT-1}', '--max-filesize',str(REFERENCE_PROBE_LIMIT),
                '--header','Accept-Encoding: identity','--output','/dev/null','--write-out',fmt,'--',url],
                REFERENCE_PROBE_TIMEOUT+3)
            result['raw'] = out+'\n'+err
            if rc==28:
                result['reason']='timeout'
            elif rc==6:
                result['reason']='dns'
            status, size, local, remote, *ctype = out.split()
            content = ' '.join(ctype).lower()
            if status.isdigit() and int(status)>0 and status not in ('200','206'):
                result.update(reason='http',http_status=int(status))
            elif status in ('200','206') and rc!=28:
                result['reason']='invalid'
            # Some servers ignore Range. curl can stop at the size limit after valid headers.
            result['reachable'] = (rc in (0,28,63) and status in ('200','206') and
                local in ([src] if src else ips) and ipaddress.ip_address(remote).version == family and
                not any(x in content for x in ('text/','json','xml')) and
                (float(size) > 0 or rc == 63))
    except (OSError, ValueError, TypeError, IndexError, http.client.HTTPException) as exc:
        result['raw'] += '\n'+str(exc)
        if isinstance(exc, TimeoutError):
            result['reason']='timeout'
    if result['reachable']:
        result['reason']='reachable'
    check_cancel()
    return result


def reference_preflight_note(probe):
    reason = probe.get('reason')
    if reason == 'http':
        return tr('HTTP {} · übersprungen', probe['http_status'])
    if reason == 'timeout':
        return tr('Vorprüfung: Zeitlimit · übersprungen')
    if reason == 'dns':
        return tr('Vorprüfung: DNS-Auflösung fehlgeschlagen · übersprungen')
    if reason == 'invalid':
        return tr('Keine geeignete HTTPS-Datei · übersprungen')
    return tr('Vorprüfung fehlgeschlagen · übersprungen')


def measure_reference_ping(attempt, dev, src):
    """HTTPS and ICMP reachability are separate. Preserve the probe outside loss statistics."""
    remote = attempt['remote_ip']
    if attempt['mbps'] is None or not remote:
        return
    result, raw = ping(dev, remote, PING_PROBE_COUNT, src)
    attempt['ping_preflight'] = {
        'status': 'unavailable' if result is None else 'reachable' if result['received'] else 'unanswered',
        'result': result}
    attempt['raw'] += '\nPing preflight: '+raw
    if result and result['received']:
        attempt['ping'], raw = ping(dev,remote,10,src)
        attempt['raw'] += '\nPing: '+raw


def windows_download(dev, ips, url, src):
    attempt = {'mbps':None, 'ping':None, 'https_ms':None, 'remote_ip':'', 'bytes':0,
               'note':'', 'raw':''}
    try:
        reading = hn_windows.transfer(dev, [src] if src else ips, url, LIMIT, check_cancel)
    except (OSError, ValueError, http.client.HTTPException) as exc:
        attempt.update(note=tr('HTTPS-Messung über den gewählten Adapter fehlgeschlagen.'), raw=str(exc))
        return attempt
    attempt.update(bytes=reading['bytes'], remote_ip=reading['remote_ip'], https_ms=reading['https_ms'],
                   raw=json.dumps(reading))
    size, elapsed = reading['bytes'], reading['elapsed']
    if (reading['acceptable'] and elapsed > 0 and
            (size >= 1_000_000 or (reading['partial'] and size >= 65536 and elapsed >= 5))):
        attempt['mbps'] = size * 8 / elapsed / 1e6
        attempt['note'] = tr('Teiltransfer (Zeit-/Größenlimit)' if reading['partial'] else 'Volltransfer')
        if elapsed < 1:
            attempt['note'] += tr(' · sehr kurzer Test')
    else:
        attempt['note'] = (tr('Transfer unerwartet abgebrochen · nicht gewertet') if reading.get('interrupted') else
                           tr('Keine auswertbare HTTPS-Antwort (HTTP {}, {} Bytes).', reading['status'], size))
    measure_reference_ping(attempt,dev,src)
    return attempt


def download(dev,ips,url,src=None):
    if WINDOWS:
        return windows_download(dev, ips, url, src)
    # Der GET bleibt an denselben Adapter gebunden. Ping nur zur tatsächlich verwendeten IP.
    a={'mbps':None,'ping':None,'https_ms':None,'remote_ip':'','bytes':0,'note':'','raw':''}
    family = ipaddress.ip_address(ips[0]).version
    base = curl_base(dev, family)
    def remote_address(value):
        addr = ipaddress.ip_address(value)
        if addr.version != family:
            raise ValueError()
        return str(addr)
    fmt='%{http_code} %{speed_download} %{size_download} %{local_ip} %{remote_ip} %{time_total} %{time_starttransfer} %{time_appconnect} %{content_type}'
    args=base+['--max-time','20','--max-filesize',str(LIMIT),'--range',f'0-{LIMIT-1}',
                   '--header','Accept-Encoding: identity','--output','/dev/null','--write-out',fmt,'--',url]
    rc,out,err=run(args,25); a['raw']+='\nGET: '+out+'\n'+err
    try:
        http,speed,size,local,remote,total,first,tls,*ctype=out.split()
        speed,size,total,first,tls=map(float,(speed,size,total,first,tls)); a['bytes']=int(size)
        if not all(math.isfinite(x) for x in (speed,size,total,first)): raise ValueError()
        remote = remote_address(remote)
        a['remote_ip']=remote
        content=' '.join(ctype).lower()
        if (rc in (0,28,63) and http in ('200','206') and local in ([src] if src else ips) and
            0<size<=LIMIT and speed>0 and 'text/' not in content and 'json' not in content and
            'xml' not in content and (size>=1_000_000 or (rc==28 and size>=65536 and total-first>=5))):
            a['mbps']=speed*8/1e6
            if math.isfinite(tls) and tls>0:
                a['https_ms']=tls*1000
            a['note']=tr('Volltransfer') if rc==0 else tr('Teiltransfer (Zeit-/Größenlimit)')
            if total-first<1: a['note']+=tr(' · sehr kurzer Test')
        else:
            a['note']=tr('Nicht auswertbar (HTTP {}, curl {}, {} Bytes)', http, rc, int(size))
            if local not in ([src] if src else ips): a['note']+=tr(' · Adapterbindung nicht bestätigt')
    except (ValueError,TypeError,OverflowError): a['note']=tr('Keine auswertbare HTTPS-Antwort (curl {})', rc)
    measure_reference_ping(a,dev,src)
    return a


def summarize_servers(rows):
    for r in rows:
        vals=[a['mbps'] for a in r['attempts'] if a['mbps'] is not None]
        r['median']=statistics.median(vals) if vals else None
        r['best']=max(vals) if vals else None
        r['min']=min(vals) if vals else None
    vals=[r['median'] for r in rows if r['median'] is not None]
    best=max(vals) if vals else None
    for r in rows:
        v=r['median']; attempts=r['attempts']
        if 'preflight' in r and not r['preflight']['reachable']:
            r['status']='OFFEN'; r['note']=reference_preflight_note(r['preflight'])
        elif 'preflight' in r and not attempts:
            r['status']='OFFEN'; r['note']=tr('Vorprüfung erfolgreich · Messung steht aus')
        elif v is None: r['status']='OFFEN'; r['note']=tr('Kein gültiger Download')
        elif best and v<best*.6: r['status']='WARNUNG'; r['note']=tr('Deutlich unter schnellster Referenz')
        elif len(attempts)>1 and (('preflight' not in r and any(a['mbps'] is None for a in attempts)) or r['min']<r['best']*.6):
            r['status']='WARNUNG'; r['note']=tr('Starke Schwankung / Ausfall zwischen Versuchen')
        elif 'preflight' in r and any(a['mbps'] is None for a in attempts):
            r['status']='INFO'; r['note']=tr('Nur gültige Versuche ausgewertet · weiterer Versuch ohne Messwert')
        else: r['status']='INFO'; r['note']=tr('Messwert, keine Sollgeschwindigkeit bekannt')
    stats = {'median':statistics.median(vals) if vals else None,'min':min(vals) if vals else None,
            'best':best,'valid':len(vals),'total':len(rows),
            'peak':max((r['best'] for r in rows if r['best'] is not None),default=None)}
    if any('preflight' in r for r in rows):
        stats['skipped'] = sum(not r['preflight']['reachable'] for r in rows if 'preflight' in r)
        stats['failed'] = sum(r['median'] is None and bool(r.get('preflight',{}).get('reachable'))
                              and bool(r['attempts']) for r in rows)
    return stats


def measure_servers(dev,ips,servers,repeat,auto,notify,src=None):
    rows=[{'name':name,'url':url,'attempts':[]} for name,url in servers]
    if not rows:
        return rows,summarize_servers(rows)
    notify(('status',tr('Referenzserver werden auf Erreichbarkeit geprüft …')))
    with cf.ThreadPoolExecutor(max_workers=min(4,len(rows))) as pool:
        futures = [pool.submit(copy_context().run, probe_server, dev, ips, r['url'], src) for r in rows]
        for r, f in zip(rows, futures):
            r['preflight'] = f.result()
    check_cancel()
    summarize_servers(rows)
    notify(('servers',json.loads(json.dumps(rows))))
    eligible = [r for r in rows if r['preflight']['reachable']]
    def active(r):
        return not r['attempts'] or r['attempts'][-1]['mbps'] is not None
    def attempt(r):
        check_cancel()
        notify(('status',tr('Download: {} · Versuch {} …', r['name'], len(r['attempts'])+1)))
        r['attempts'].append(download(dev,ips,r['url'],src))
        summarize_servers(rows); notify(('servers',json.loads(json.dumps(rows))))
        pause(.4)
    for _ in range(repeat):
        for r in eligible:
            if active(r): attempt(r)
    stats=summarize_servers(rows)
    if auto:
        retry=[r for r in eligible if active(r) and r['status']=='WARNUNG']
        for r in retry: attempt(r)
    return rows,summarize_servers(rows)


def iperf(dev,src,peer,reverse):
    # Explizite Gerätebindung, keine ungebundene Wiederholung bei Fehlern.
    if WINDOWS:
        client = windows_tool('iperf3')
        current, diagnostic = hn_windows.lookup_route(run, dev, peer, src, constrain=False)
        if not client or not current:
            return None, diagnostic
        args = [client, '-4', '-c', peer, '-B', src, '-t', '10', '-J']
    else:
        args = ['iperf3', '-4', '-c', peer, '-B', src+'%'+dev, '-t', '10', '-J']
    if reverse:
        args.append('-R')
    rc,out,err=run(args,25)
    if WINDOWS:
        current, after = hn_windows.lookup_route(run, dev, peer, src, constrain=False)
        if not current:
            return None, out+'\n'+err+'\n'+after
    try:
        j=json.loads(out); bps=j['end']['sum_received']['bits_per_second']
        if WINDOWS:
            sockets = j['start']['connected']
            if not sockets or any(c['local_host'] != src or c['remote_host'] != peer for c in sockets):
                return None, out+'\n'+err
        if rc==0 and not j.get('error') and isinstance(bps,(float,int)) and math.isfinite(bps) and bps>=0: return bps/1e6,out+'\n'+err
    except (ValueError,TypeError,KeyError): pass
    return None,out+'\n'+err


def fritz_target(a):
    if not a.get('source') or not a.get('network4'):
        raise ValueError(tr('Verbinde das Notebook mit dem Heimnetz der FRITZ!Box oder wähle „Nur Heimnetz“.'))
    try:
        return local_ipv4(a, router4(a)[0])
    except ValueError:
        raise ValueError(tr('Trage die Adresse der FRITZ!Box unter „Erweiterte Testoptionen“ bei „Router-IPv4“ ein.')) from None


WINDOWS_TOOLS = ('iperf', 'iperf3')


def windows_tool(name):
    bundled = Path(__file__).resolve().parent / 'tools' / 'windows' / f'{name}.exe'
    if bundled.is_file():
        return str(bundled)
    if getattr(sys, 'frozen', False):
        return None  # The release uses only its bundled, tested clients.
    return shutil.which(f'{name}.exe')


def iperf2_path():
    if WINDOWS:
        return windows_tool('iperf')
    return shutil.which('iperf') or shutil.which('iperf2') or shutil.which(str(Path.home()/'.local/bin/iperf2'))


def missing_tools(packages):
    if WINDOWS:
        return [pkg for pkg in packages if pkg in WINDOWS_TOOLS and not windows_tool(pkg)]
    return [pkg for pkg in packages
            if not (iperf2_path() if pkg == 'iperf' else shutil.which(TOOLS[pkg][0]))]


def test_tools(a, mode, quick_download=False):
    if WINDOWS:
        return {'fritz': ['iperf'], 'iperf': ['iperf3']}.get(mode, []) if a.get('ready') else []
    packages = ['iproute2']
    if not a.get('ready'):
        return packages
    if router4(a)[0] or a.get('gateway6') or (mode in INTERNET_MODES and (has_default4(a) or internet6(a))):
        packages.append('iputils-ping')
    if a['type'] in ('LAN','WLAN'):
        packages.append('iw' if a['type'] == 'WLAN' else 'ethtool')
    if mode == 'fritz':
        packages.append('iperf')
    elif mode == 'iperf':
        packages.append('iperf3')
    elif (mode == 'download' or (mode == 'quick' and quick_download)) and (has_default4(a) or internet6(a)):
        packages.append('curl')
    return packages


def parse_fritz_speed(out, src, peer):
    """Nur den vollständigen TCP-Lauf des erwarteten Clients aus iPerf2-CSV übernehmen."""
    for line in reversed(out.splitlines()):
        fields = line.strip().split(',')
        if len(fields) != 9 or (fields[1], fields[3], fields[4]) != (src, peer, FRITZ_PORT):
            continue
        try:
            start, end = map(float, fields[6].split('-'))
            transferred, bps = int(fields[7]), float(fields[8])
        except ValueError:
            continue
        if (start == 0 and FRITZ_SECONDS - .1 <= end < float('inf') and
                transferred > 0 and math.isfinite(bps) and bps > 0):
            return bps / 1e6
    return None


def fritz_throughput(a, peer):
    dev, src = a['dev'], a['source']
    client = iperf2_path()
    missing = ('iPerf2 fehlt in dieser HomeNetLens-Ausgabe.' if WINDOWS else IPERF2_MISSING)
    if not client:
        return None, tr(missing), ''
    rc, out, err = run([client, '-v'], 3)
    raw = out + err
    if rc or not re.search(IPERF2_VERSION, raw, re.I):
        return None, tr(missing), raw
    if WINDOWS:
        path, diagnostic = hn_windows.lookup_route(run, dev, peer, src, constrain=False)
    else:
        path, diagnostic = route_details(dev, peer, src)
    raw += '\n' + diagnostic
    if not path or path.get('gateway') or path.get('type', 'unicast') != 'unicast':
        return None, tr('Prüfe die Adresse der FRITZ!Box und die ausgewählte Verbindung.'), raw
    # Bei iPerf2 gehört das Gerät an -c. -B allein bindet nur die Quelladresse.
    args = [client, '-c', peer if WINDOWS else peer+'%'+dev, '-B', src, '-p', FRITZ_PORT,
            '-C', '-t', str(FRITZ_SECONDS), '-y', 'C']
    rc, out, err = run(args, FRITZ_SECONDS + 10)
    raw += '\n' + ' '.join(args) + '\n' + out + '\n' + err
    if re.search(r'bind|device|interface', err, re.I):
        return None, tr('Die gewählte Verbindung konnte nicht verwendet werden. Adapter neu erkennen.'), raw
    if WINDOWS:
        current, after = hn_windows.lookup_route(run, dev, peer, src, constrain=False)
        if not current or current.get('gateway'):
            return None, tr('Die gewählte Verbindung konnte nicht verwendet werden. Adapter neu erkennen.'), raw+'\n'+after
    speed = parse_fritz_speed(out, src, peer) if rc == 0 else None
    if speed is None:
        return None, tr('Prüfe die Routeradresse und aktiviere den Messpunkt im Heimnetz der FRITZ!Box.'), raw
    return speed, tr('Notebook → FRITZ!Box · iPerf2 TCP · {}:{}', peer, FRITZ_PORT), raw


def external_summary(pings, preflight=None):
    targets = [('1.1.1.1', pings.get('Internet')), ('8.8.8.8', pings.get('Internet 2'))]
    skipped = [ip for name, (ip,p) in zip(('Internet','Internet 2'),targets)
               if p is None and ping_preflight_note(preflight, name)]
    missing = [ip for ip, p in targets if p is None and ip not in skipped]
    affected = [ip for ip, p in targets if p is not None and p['loss'] > 0]
    notes = []
    if len(affected) == 1:
        notes.append(tr('Bei {} fehlen Antworten. Ziel oder Route prüfen, ICMP kann gedrosselt werden.', affected[0]))
    elif len(affected) == 2:
        notes.append(tr('Bei beiden Internetzielen fehlen Antworten. Mit einem Download gegenprüfen.'))
    if missing:
        notes.append(tr('Keine Ping-Messung für ') + ', '.join(missing) + tr('. Route und Rohdaten prüfen.'))
    if skipped:
        if any(p is not None for _, p in targets) and not affected:
            notes.append(tr('Die gemessenen Internetziele antworteten vollständig.'))
        notes.append(tr('Nicht gemessen nach Vorprüfung: {}.', ', '.join(skipped)))
    return ' '.join(notes) or tr('Beide Internetziele antworteten vollständig.')


def adapter_hint(a):
    if not a:
        return tr('Wähle die Verbindung aus, die du prüfen möchtest.')
    if a['ready']:
        target, origin = router4(a)
        v4 = tr('Standardroute aktiv') if has_default4(a) else tr('keine Standardroute') if a['source'] else tr('keine Adresse')
        if target:
            v4 += tr(' · Ziel {} ({})', target, tr(origin))
        if a.get('dhcp_gateway') and a['dhcp_gateway'] != target:
            v4 += f" · DHCP {a['dhcp_gateway']}"
        v6 = a.get('gateway6') or (tr('Standardroute aktiv') if a.get('default6') else tr('keine Standardroute'))
        return f'IPv4: {v4}     |     IPv6: {v6}'
    if a.get('status') == 'Deaktiviert':
        return tr('Adapter deaktiviert. In den Systemeinstellungen aktivieren und neu erkennen.')
    if 'DHCP' in a.get('status', ''):
        return tr('Verbindung vorhanden, aber keine IPv4-Adresse. DHCP am Router prüfen und neu verbinden.')
    if a['type'] == 'WLAN':
        return tr('Kein WLAN verbunden. Netzwerk auswählen und Adapter neu erkennen.')
    return tr('Kein Link. Kabel an beiden Enden prüfen, anderen Router-Port testen und neu erkennen.')


def link_counters(dev):
    """Counters cover the whole interface, including parallel traffic."""
    if WINDOWS:
        return hn_windows.counters(run, dev)
    base = Path('/sys/class/net') / dev
    counters = {}
    for key in ('rx_errors', 'tx_errors', 'carrier_changes'):
        path = base / key if key == 'carrier_changes' else base / 'statistics' / key
        value = readfile(path)
        if value.isdigit():
            counters[key] = int(value)
    return counters


def counter_changes(start, end):
    return {k: end[k] - v for k, v in start.items() if k in end and end[k] >= v}


def duplex_note(duplex):
    label = {'full': 'Vollduplex', 'half': 'Halbduplex'}.get(duplex, 'Duplex unbekannt')
    return tr(label) + tr(' · bis zum nächsten Gerät')


def router_note(address, label, result):
    note = f'{address} · {tr(label)}' if address else tr('Kein Routerziel')
    if result:
        note += tr(' · {} von {} ohne Antwort', result['sent']-result['received'], result['sent'])
    elif address:
        note += tr(' · keine auswertbare Messung')
    return note


def download_note(family, stats, target_mbps):
    note = tr('IPv{} · Median aus {}/{} Servern · Beste Referenz: {}',
              family, stats['valid'], stats['total'], num(stats['best'], ' Mbit/s'))
    if stats['median'] is not None:
        note = tr('{:.0%} von {:g} Mbit/s · ', stats['median']/target_mbps, target_mbps) + note
    excluded = stats.get('skipped',0)+stats.get('failed',0)
    if excluded:
        note += tr(' · {} ohne Messwert (ausgeschlossen)', excluded)
    return note


def saved_note(text):
    """Only for application-generated notes, never for network names or user labels."""
    return (ENGLISH if LANGUAGE == 'en' else GERMAN_NOTES).get(text, text)


def display_values(report):
    """Recreate translated card notes using stored readings, leaving raw data intact."""
    values = report['values']
    if report.get('language', 'de') == LANGUAGE:
        return values
    rows = {key: dict(row, note=saved_note(row.get('note', ''))) for key, row in values.items()}
    try:
        if 'duplex' in report and 'link' in rows:
            rows['link']['note'] = duplex_note(report['duplex'])
        pings = report.get('pings', {})
        preflight = report.get('ping_preflight')
        for key, row in external_ping_values(pings, preflight).items():
            if key in rows:
                rows[key]['note'] = row['note']
        if WINDOWS and 'internet_loss6' in rows and pings.get('Internet IPv6'):
            rows['internet_loss6']['note'] = internet_ping_note(pings.get('Internet IPv6'), INTERNET6)
        if 'internet_loss6' in rows and (note := ping_preflight_note(preflight, 'Internet IPv6')):
            rows['internet_loss6']['note'] = note
            if 'internet_latency6' in rows:
                rows['internet_latency6']['note'] = INTERNET6+' · '+note
        for suffix, name, addr, origin in [
                ('', 'Router', 'router4', report.get('router4_origin', '')),
                ('6', 'Router IPv6', 'gateway6', 'IPv6')]:
            result = pings.get(name)
            if addr in report and 'local_loss'+suffix in rows:
                rows['local_loss'+suffix]['note'] = router_note(report[addr], origin, result)
            if result and 'latency'+suffix in rows:
                rows['latency'+suffix]['note'] = tr('Maximal {}', num(result['max'], ' ms'))
        if report.get('server_stats') and 'download' in rows:
            rows['download']['note'] = download_note(report['download_family'], report['server_stats'],
                                                     report['target_mbps'])
        if report.get('mode') == 'fritz' and rows['tcp_up']['status'] != 'OFFEN':
            rows['tcp_up']['note'] = tr('Notebook → FRITZ!Box · iPerf2 TCP · {}:{}', report['router4'], FRITZ_PORT)
    except (KeyError, TypeError, ValueError, ZeroDivisionError, AttributeError):
        pass  # Older versions recorded only a subset of the fields.
    return rows


def display_summary(report):
    """Rebuild the diagnosis in the selected language without rewriting history."""
    if report.get('language', 'de') != LANGUAGE and report.get('mode') in MODES:
        try:
            return diagnose(report)
        except (KeyError, TypeError, ValueError, ZeroDivisionError, AttributeError):
            pass  # Older reports may lack the measurements needed to recreate the summary.
    return report['summary']


def diagnose(report):
    """Kurze Auswertung ohne Zugriffe auf Tk oder das Betriebssystem."""
    if not report['valid']:
        return tr('UNGÜLTIG · Verbindung geändert oder unterbrochen. Adapter neu erkennen und erneut messen.')
    if report['mode'] == 'quick' and not report['adapter']['ready']:
        return adapter_hint(report['adapter'])
    local = report['pings'].get('Router')
    wifi = report['adapter']['type'] == 'WLAN'
    values = report['values']
    mode = report['mode']
    external = mode in INTERNET_MODES
    compare = (tr('Näher am Router und dann per LAN gegenprüfen.') if wifi else
               tr('Mit kurzem Kabel direkt am Router wiederholen. Danach Kabel und Port einzeln tauschen.'))
    notes = []
    a = report['adapter']
    dest = report['router4']
    if not has_default4(a):
        notes.append(tr('IPv4 ohne Standardroute.') if a['source'] else tr('Keine IPv4-Adresse. DHCP prüfen.'))
    if not dest:
        notes.append(tr('Kein IPv4-Ziel für den Router-Ping.'))
    elif not local:
        notes.append(tr('Keine auswertbaren Pings zum IPv4-Ziel. Rohdaten prüfen.'))
    elif local['loss'] > 0:
        both_clean = all((report['pings'].get(k) or {}).get('loss') == 0 for k in ('Internet','Internet 2'))
        if external and both_clean:
            notes.append(tr('Nur beim Router fehlen Antworten über IPv4. Er kann Pings begrenzen.'))
        else:
            notes.append(tr('IPv4 · {} von {} Router-Pings beantwortet.', local['received'], local['sent']))
            if has_default4(a):
                notes.append(compare if external else tr('Der Router kann Pings begrenzen. Mit Internet-Ping gegenprüfen.'))
    elif local['avg'] is None:
        notes.append(tr('IPv4-Router antwortet, aber die Laufzeiten fehlen.'))
    elif any(values[k]['status'] == 'WARNUNG' for k in ('latency','jitter')):
        notes.append(tr('IPv4-Router antwortet mit auffälligen Verzögerungen. ') + compare)
    else:
        notes.append(tr('IPv4 · {} von {} Router-Pings ohne auffällige Verzögerung.', local['received'], local['sent']))
    p6 = report['pings'].get('Router IPv6')
    if p6:
        notes.append(tr('IPv6 · {} von {} Router-Pings beantwortet.', p6['received'], p6['sent']))
        if p6['loss'] or any(values[k]['status'] == 'WARNUNG' for k in ('latency6','jitter6')):
            notes.append(tr('IPv6-Ping auffällig. Verbindung mit einer zweiten Messung vergleichen.'))
        elif local and local['loss']:
            notes.append(tr('Der Router ist über IPv6 erreichbar. Der IPv4-Befund allein belegt keinen Kabelfehler.'))
    elif a.get('gateway6'):
        notes.append(tr('IPv6-Router-Ping nicht auswertbar.'))
    if external:
        if has_default4(a):
            notes.append('IPv4 · ' + external_summary(report['pings'], report.get('ping_preflight')))
        if internet6(a):
            ext6 = report['pings'].get('Internet IPv6')
            notes.append(tr('Internet IPv6 · {}/{} Antworten.', ext6['received'], ext6['sent']) if ext6
                         else 'IPv6 · '+ping_preflight_note(report.get('ping_preflight'), 'Internet IPv6')
                         if ping_preflight_note(report.get('ping_preflight'), 'Internet IPv6')
                         else tr('Kein auswertbarer IPv6-Internet-Ping.'))
        if not report['download_family']:
            notes.append(tr('Ohne nutzbare Standardroute bleiben Internettests aus.'))
    if wifi:
        signal = values['signal']['status']
        if signal in ('WARNUNG', 'KRITISCH'):
            notes.append(tr('Schwaches WLAN-Signal. ') + compare)
        elif signal == 'OFFEN':
            notes.append(tr('WLAN-Details nicht verfügbar. Prüfe bei Bedarf den Standortzugriff in Windows.')
                         if 'guid' in a else tr('WLAN-Signal unbekannt. Verfügbarkeit von iw prüfen.'))
    elif report['adapter']['type'] == 'LAN':
        changes = report.get('counter_changes', {})
        if changes.get('rx_errors') or changes.get('tx_errors') or report.get('duplex') == 'half':
            reason = tr('Neue Fehler am LAN-Adapter.') if changes.get('rx_errors') or changes.get('tx_errors') else tr('Halbduplex am LAN-Adapter.')
            notes.append(reason + ' ' + compare)
        if report.get('link_mbps') and report['link_mbps'] <= 10:
            notes.append(tr('Nur {} Mbit/s am LAN-Port. Kabel und Router-Port prüfen.', report['link_mbps']))
    if report.get('download_requested', mode == 'download') and report['download_family']:
        stats = report.get('server_stats', {})
        speed = stats.get('median')
        if speed is None:
            if stats.get('skipped') and stats['skipped'] == stats.get('total'):
                notes.append(tr('Keine Downloadreferenz bestand die Vorprüfung. Download nicht bewertet.'))
            else:
                notes.append(tr('Kein gültiger Download über IPv{}. Route und Server prüfen.', report['download_family']))
        else:
            target = report['target_mbps']
            notes.append(tr('Download IPv{} · {:.1f} von {:g} Mbit/s ({:.0%}).', report['download_family'], speed, target, speed/target))
            if stats['valid'] < 2:
                notes.append(tr('Nur eine gültige Referenz. Weitere Server testen.'))
            if speed < target * .8 and ('skipped' not in stats or stats['valid'] >= 2):
                notes.append(tr('Unter 80 % des Vergleichswerts. Direkt am Router per LAN wiederholen.'))
            elif values['download']['status'] == 'WARNUNG':
                notes.append(tr('Einzelne Server prüfen. Die Ergebnisse weichen ab oder fehlen.'))
            excluded = stats.get('skipped',0)+stats.get('failed',0)
            if excluded:
                notes.append(tr('{} Referenzserver ohne gültigen Messwert wurden ausgeschlossen.', excluded))
    if mode == 'fritz':
        row = values['tcp_up']
        notes.append(saved_note(row['note']) if row['status'] == 'OFFEN' else
                     tr('Notebook → FRITZ!Box · {}. Auch die Box selbst kann das Tempo begrenzen.', row['value']))
    elif mode == 'iperf':
        if any(values[k]['status'] == 'OFFEN' for k in ('tcp_down','tcp_up')):
            notes.append(tr('Lokaler Durchsatz unvollständig. iPerf3-Gegenstelle und Verbindung prüfen.'))
        else:
            notes.append(tr('Durchsatz bis zur iPerf3-Gegenstelle mit einer direkten LAN-Messung vergleichen.'))
    elif mode == 'local' and local and not local['loss'] and report['download_family']:
        notes.append(tr('Für die Geschwindigkeit den Download oder iPerf3 testen.'))
    return ' '.join(dict.fromkeys(notes))


def wifi_note(wi):
    if wi['ssid']:
        return f"{wi['ssid']} · {wi['freq']} MHz" if wi['freq'] else wi['ssid']
    if WINDOWS:
        return tr('WLAN-Details nicht verfügbar. Prüfe bei Bedarf den Standortzugriff in Windows.')
    return tr('Keine WLAN-Daten')


def measure(a,label,count,peer,servers,repeat,auto,notify, *, mode='local', target_mbps=20.0,
            quick_download=False):
    if mode not in MODES or not math.isfinite(target_mbps) or target_mbps <= 0:
        raise ValueError(tr('Ungültiger Messmodus oder Vergleichswert'))
    download_requested = mode == 'download' or (mode == 'quick' and quick_download)
    if not download_requested:
        servers = []
    if mode != 'iperf':
        peer = ''
    dev=a['dev']; src=a['source']; gw=a['gateway']; ips=a['ips']
    report={'version':2,'app_version':APP_VERSION,'label':label,'time':dt.datetime.now().astimezone().isoformat(timespec='seconds'),'adapter':a,'dev':dev,'gateway':gw,'source':src,'values':{},'pings':{},'raw':{},'valid':True}
    target, origin = router4(a)
    if mode == 'fritz':
        target = fritz_target(a)
    elif a.get('manual_gateway'):
        target = local_ipv4(a, target)
    family = 4 if has_default4(a) else 6 if internet6(a) else None
    report.update(language=LANGUAGE, mode=mode, target_mbps=target_mbps, count=count, router4=target,
                  download_requested=download_requested,
                  router4_origin=origin, gateway6=a.get('gateway6',''), download_family=family)
    report['raw'][tr('Router und Routen')] = '\n'.join([
        adapter_hint(a), tr('IPv4-Gateway der Standardroute: {}', gw or '—'),
        tr('Router laut DHCP: {}', a.get('dhcp_gateway') or '—'),
        tr('IPv4-Testziel: {} {}', target or '—', tr(origin)), tr('IPv6-Testziel: {}', a.get('gateway6') or '—')])
    if mode == 'quick' and not a['ready']:
        check_cancel()
        report['summary'] = diagnose(report)
        return report
    if not family:
        servers = []
    lan = a['type'] == 'LAN'
    start_counts = link_counters(dev) if lan else {}
    def put(key,value,status='INFO',note=''):
        row={'value':value,'status':status,'note':note}; report['values'][key]=row; notify(('value',(key,row)))
    if a['type']=='WLAN':
        wi=wifi_info(dev); report['raw'][tr('WLAN')]=wi['raw']; signal=wi['signal']
        put('signal',num(signal,' dBm'),'OFFEN' if signal is None else 'OK' if signal>=-67 else 'WARNUNG' if signal>=-75 else 'KRITISCH',wifi_note(wi))
        rates=' / '.join(k+' '+wi[k] for k in ('rx','tx') if wi[k])
        put('link',rates or '—','INFO' if rates else 'OFFEN',tr('WLAN-Linkrate, kein Nutzdatendurchsatz'))
    else:
        rate,raw=ethernet_rate(dev); report['raw']['Link']=raw
        link = int(rate.split()[0]) if rate.split()[0].isdigit() else None
        duplex = readfile(Path('/sys/class/net') / dev / 'duplex').lower() if lan and not WINDOWS else ''
        report.update(link_mbps=link, duplex=duplex)
        status = 'WARNUNG' if duplex == 'half' or (link and link <= 10) else 'INFO' if link else 'OFFEN'
        put('link',rate,status,duplex_note(duplex))
    targets = {}
    if target:
        targets['Router'] = target
    if a.get('gateway6'):
        targets['Router IPv6'] = a['gateway6']
    if mode in INTERNET_MODES:
        if has_default4(a):
            for key in ('Internet', 'Internet 2'):
                targets[key] = INTERNET_PING_TARGETS[key]
        if internet6(a):
            targets['Internet IPv6'] = INTERNET6
    if targets:
        internet_targets = {k:t for k,t in targets.items() if k in INTERNET_PING_TARGETS}
        if internet_targets:
            report['ping_preflight'] = {}
            notify(('status',tr('Internet-Ping-Ziele werden vorab geprüft …')))
            with cf.ThreadPoolExecutor(max_workers=len(internet_targets)) as ex:
                futures = {k: ex.submit(copy_context().run, ping, dev, t, PING_PROBE_COUNT, None if ':' in t else src)
                           for k,t in internet_targets.items()}
                for k,f in futures.items():
                    result, raw = f.result()
                    report['raw']['Ping preflight '+k] = raw
                    report['ping_preflight'][k] = {
                        'status': 'unavailable' if result is None else 'reachable' if result['received'] else 'unanswered',
                        'result': result}
            check_cancel()
        notify(('status',tr('Paketverlust und Latenz werden gemessen …')))
        with cf.ThreadPoolExecutor(max_workers=len(targets)) as ex:
            futures = {k: ex.submit(copy_context().run, ping, dev, t, count, None if ':' in t else src)
                       for k, t in targets.items() if k not in internet_targets or
                       report['ping_preflight'][k]['status'] == 'reachable'}
            for k, f in futures.items():
                result, raw = f.result()
                report['raw']['Ping '+k] = raw
                if result is not None:
                    report['pings'][k] = result
    elif lan and not peer:
        notify(('status',tr('Kein Routerziel. LAN-Fehlerzähler werden 5 Sekunden beobachtet …')))
        pause(5)
    check_cancel()
    for suffix, name, address, label in [('', 'Router', target, origin), ('6', 'Router IPv6', a.get('gateway6'), 'IPv6')]:
        result = report['pings'].get(name)
        note = router_note(address, label, result)
        put('local_loss'+suffix, num(result['loss'], ' %') if result else '—', loss_status(result), note)
        avg = result.get('avg') if result else None
        jitter = result.get('jitter') if result else None
        status = 'OFFEN' if avg is None else 'WARNUNG' if avg>20 or (result.get('max') or 0)>100 else 'OK'
        put('latency'+suffix, num(avg,' ms'), status, tr('Maximal {}', num(result['max'],' ms')) if result else '')
        put('jitter'+suffix, num(jitter,' ms'), 'OFFEN' if jitter is None else 'WARNUNG' if jitter>10 else 'OK',
            tr('Mittlere Änderung aufeinanderfolgender Ping-Zeiten'))
    for key,row in external_ping_values(report['pings'], report.get('ping_preflight')).items():
        put(key,**row)
    if 'Internet IPv6' in targets:
        ext = report['pings'].get('Internet IPv6')
        preflight_note = ping_preflight_note(report.get('ping_preflight'), 'Internet IPv6')
        put('internet_loss6',num(ext['loss'],' %') if ext else '—',loss_status(ext),
            internet_ping_note(ext, preflight_note or INTERNET6))
        avg = ext.get('avg') if ext else None
        put('internet_latency6',num(avg,' ms'),'INFO' if avg is not None else 'OFFEN',
            INTERNET6+(' · '+preflight_note if preflight_note else ''))
    if servers:
        download_ips, source = (ips, src) if family == 4 else (a['ips6'], None)
        rows,stats=measure_servers(dev,download_ips,servers,repeat,auto,notify,source)
        report['servers']=rows; report['server_stats']=stats
        for server_idx, r in enumerate(rows, 1):
            if 'preflight' in r:
                report['raw'][tr('{}. {} · Vorprüfung', server_idx, r['name'])] = r['preflight']['raw']
            for attempt_idx, t in enumerate(r['attempts'], 1):
                report['raw'][tr('{}. {} · Versuch {}', server_idx, r['name'], attempt_idx)] = t['raw']
        note = download_note(family, stats, target_mbps)
        status='OFFEN' if stats['median'] is None else 'WARNUNG' if any(r['status']=='WARNUNG' for r in rows) else 'INFO'
        put('download',num(stats['median'],' Mbit/s'),status,note)
    else:
        note = tr('Keine Standardroute') if download_requested and not family else tr('Keine Referenzserver gewählt') if download_requested else tr('Nicht gewählt')
        put('download', '—', 'OFFEN', note)
    if mode == 'fritz':
        notify(('status',tr('Das Notebook sendet 10 Sekunden lang Testdaten an die FRITZ!Box …')))
        speed, note, raw = fritz_throughput(a, target)
        report['raw']['FRITZ!Box · iPerf2'] = raw
        put('tcp_up', num(speed,' Mbit/s'), 'INFO' if speed is not None else 'OFFEN', note)
    elif mode == 'iperf':
        for key, reverse in [('tcp_down', True), ('tcp_up', False)]:
            if src and peer and route(dev,peer,src):
                notify(('status',tr('Lokaler Durchsatztest läuft …')))
                v,raw=iperf(dev,src,peer,reverse)
                report['raw'][key]=raw
                put(key,num(v,' Mbit/s'),'INFO' if v is not None else 'OFFEN',
                    tr('iPerf3 TCP · Gegenstelle ')+peer if v is not None else tr('iPerf3 / Gegenstelle / Adapterbindung prüfen'))
            else:
                put(key,'—','OFFEN',tr('Keine erreichbare iPerf3-Gegenstelle angegeben'))
    else:
        for key in ('tcp_down','tcp_up'):
            put(key,'—','OFFEN',tr('Nicht gewählt'))
    # Anschlusswechsel oder WLAN-Roaming sichtbar machen.
    try: final=next((x for x in adapters() if x['dev']==dev),None)
    except RuntimeError: final=None
    if not final or not final['ready'] or connection_key(a) != connection_key(final):
        report['valid']=False
    if lan:
        end_counts = link_counters(dev)
        changes = counter_changes(start_counts, end_counts)
        report['counter_changes'] = changes
        report['raw'][tr('LAN-Zähler')] = json.dumps({'Start':start_counts,tr('Ende'):end_counts}, indent=2)
        if changes.get('carrier_changes') or any(end_counts.get(k, v) < v for k,v in start_counts.items()):
            report['valid'] = False
        for key in ('rx_errors', 'tx_errors'):
            n = changes.get(key)
            put(key, str(n) if n is not None else '—',
                'OFFEN' if n is None else 'WARNUNG' if n else 'OK',
                tr('Gesamter Adapter während des Tests') if n is not None else tr('Zähler nicht verfügbar'))
    report['summary'] = diagnose(report)
    check_cancel()
    return report


def read_measurement(path):
    """UTF-8 reports, with a fallback for older Windows reports written in the system encoding."""
    try:
        text = path.read_text(encoding='utf-8')
    except UnicodeDecodeError:
        if sys.platform != 'win32':
            raise
        text = path.read_text(encoding='locale')
    return json.loads(text)


def save_measurement_label(path,label,expected_label):
    """Nur den Messort ändern; vorhandene Messdaten atomar erhalten."""
    if path.parent!=STORE or not path.name.endswith('-v2.json') or path.is_symlink() or not path.is_file():
        raise OSError(tr('Kein regulärer Messdateipfad'))
    r=read_measurement(path)
    if not isinstance(r,dict) or r.get('version')!=2 or r.get('label')!=expected_label or not isinstance(r.get('values'),dict):
        raise ValueError(tr('Messdatei wurde verändert oder ist ungültig. Bitte neu laden.'))
    r['label']=label
    temp=None
    try:
        with tempfile.NamedTemporaryFile(mode='w',encoding='utf-8',dir=path.parent,prefix='.messort-',suffix='.tmp',delete=False) as f:
            temp=Path(f.name)
            json.dump(r,f,ensure_ascii=False,indent=2)
            f.flush(); os.fsync(f.fileno())
        os.chmod(temp,path.stat().st_mode & 0o777)
        os.replace(temp,path)
    finally:
        if temp is not None: temp.unlink(missing_ok=True)
    return r


def read_server_config():
    try:
        cfg = json.loads(CONFIG.read_text(encoding='utf-8'))
        servers = [(name, url) for name, url in cfg['servers'] if isinstance(name, str) and valid_url(url)]
        if not servers or not isinstance(cfg['enabled'], list):
            raise ValueError(tr('Ungültige Serverliste'))
        enabled = set(cfg['enabled'])
        repeat = str(cfg.get('repeat', '1'))
        return {'servers': servers, 'enabled': [url for _, url in servers if url in enabled],
                'repeat': repeat if repeat in ('1','2','3') else '1', 'auto': bool(cfg.get('auto', True))}
    except (OSError, ValueError, KeyError, TypeError):
        return {'servers': list(SERVERS), 'enabled': [url for _, url in SERVERS], 'repeat': '1', 'auto': True}


def download_target(value):
    speed = float(str(value).strip().replace(',', '.'))
    if not 0.1 <= speed <= 1_000_000:
        raise ValueError(tr('Ungültige Downloadgeschwindigkeit'))
    return speed


def target_text(speed):
    return str(speed).removesuffix('.0').replace('.', ',' if LANGUAGE == 'de' else '.')


def read_download_target():
    try:
        cfg = json.loads(CONFIG.with_name('einstellungen.json').read_text(encoding='utf-8'))
        return download_target(cfg['target_mbps'])
    except (OSError, ValueError, KeyError, TypeError):
        return 20.0


def save_config(path, config):
    """Die bisherige Konfiguration erst nach vollständigem Schreiben ersetzen."""
    path.parent.mkdir(parents=True, exist_ok=True)
    temp = None
    try:
        with tempfile.NamedTemporaryFile(mode='w', encoding='utf-8', dir=path.parent,
                                         prefix='.einstellungen-', delete=False) as stream:
            temp = Path(stream.name)
            json.dump(config, stream, ensure_ascii=False, indent=2)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temp, path)
    finally:
        if temp is not None:
            temp.unlink(missing_ok=True)


# Netzplan – Darstellung und Auswertung sind von den Messbefehlen getrennt.
PAPER, WASH, EDGE = '#ffffff', '#f4f7f9', '#dce5eb'
INK, SOFT, TEAL = '#142b38', '#536a79', '#08776b'
MINT, AMBER, PEACH = '#e9f6f3', '#a94b0a', '#fff4e8'
NEUTRAL = '#8193a1'


def measurement_text(value):
    return f'{value:.1f}'.removesuffix('.0').replace('.', ',' if LANGUAGE == 'de' else '.')


def plan_state(a, report=None, running=False):
    """Zeigt Erreichbarkeit und beobachtete Aussetzer ohne Protokolldetails."""
    values = report['values'] if report else {}
    pings = report['pings'] if report else {}
    routes = [pings[key] for key in ('Router','Router IPv6') if pings.get(key)]
    router_answers = [probe for probe in routes if probe['received']]
    router_sample = max(router_answers, key=lambda probe: probe['loss'], default=None)
    if router_sample is None and routes:
        router_sample = routes[0]
    missing_router_test = any(
        target and not pings.get(key)
        for key, target in [('Router',router4(a)[0]),('Router IPv6',a.get('gateway6'))]
    )
    mixed_router_result = bool(router_answers and
                               (len(router_answers) < len(routes) or missing_router_test))
    external = [p for name,p in pings.items() if name.startswith('Internet')]
    external_answers = [probe for probe in external if probe['received']]
    wifi = a.get('type') == 'WLAN'
    local_issue = any(probe['loss'] for probe in router_answers)
    lag = any(values.get(k,{}).get('status') == 'WARNUNG' for k in ('latency','latency6','jitter','jitter6'))
    hardware = any(values.get(k,{}).get('status') in ('WARNUNG','KRITISCH')
                   for k in ('signal','link','rx_errors','tx_errors'))
    weak = hardware and wifi
    dl = values.get('download',{})
    stats = (report or {}).get('server_stats',{})
    speed = stats.get('median')
    preflight = (report or {}).get('ping_preflight',{})
    skipped_pings = sum(p['status'] != 'reachable' for p in preflight.values())
    excluded_servers = stats.get('skipped',0)+stats.get('failed',0)
    mode = report.get('mode') if report else None
    fritz = values.get('tcp_up', {}) if mode == 'fritz' else {}
    sent_to_box = mode == 'fritz' and fritz.get('status') == 'INFO'
    requested_download = bool(report and report.get('download_requested', mode == 'download'))
    has_internet_route = has_default4(a) or internet6(a)
    slow = (speed is not None and speed < .8 * report.get('target_mbps',20) and
            ('skipped' not in stats or stats.get('valid',0)>=2))
    contact = bool(external_answers or speed is not None)
    tested = bool(report and (external or speed is not None or
                  (a.get('ready') and has_internet_route and mode in INTERNET_MODES)))
    invalid = report and not report['valid']
    states = ['idle','idle','idle']
    info = tr('Starte den Test, um die Verbindung zum Router zu prüfen.')
    headline = tr('Bereit für den Heimnetztest')
    status = 'idle'
    if invalid:
        headline, info, status = tr('Verbindung hat sich geändert'), tr('Messung ungültig. Adapter neu erkennen und Test wiederholen.'), 'warn'
    elif running:
        headline, info = tr('Messung läuft …'), tr('Die Ergebnisse erscheinen nach Abschluss des Tests.')
    elif not a:
        headline, info = tr('Verbindung auswählen'), tr('Wähle oben WLAN oder LAN.')
    elif not a.get('ready'):
        headline = tr('WLAN nicht verbunden') if wifi else tr('Keine Kabelverbindung')
        info = (tr('Verbinde das Notebook mit deinem WLAN und starte erneut.') if wifi else
                tr('Prüfe, ob das Kabel am Notebook und am anderen Ende fest eingesteckt ist.'))
        status = states[0] = 'warn'
    elif not report:
        if not router4(a)[0] and not a.get('gateway6'):
            headline = tr('Router noch nicht gefunden')
            info = tr('Prüfe, ob du mit deinem Heimnetz verbunden bist, und starte den Test.')
    else:
        states[0] = 'warn' if hardware else 'ok'
        if sent_to_box:
            states[1] = 'warn' if local_issue or lag else 'ok'
        elif routes:
            states[1] = 'warn' if local_issue or lag or not router_answers else 'ok'
        if tested or mode in INTERNET_MODES:
            states[2] = ('warn' if slow or any(probe['loss'] for probe in (external if preflight else external_answers)) or
                         dl.get('status') == 'WARNUNG' or not contact or
                         (requested_download and speed is None) else 'ok')
            if not external and skipped_pings and speed is None:
                states[2] = 'idle'
        status = 'warn' if 'warn' in states else 'ok' if router_answers or sent_to_box else 'idle'
        if mode == 'fritz' and not sent_to_box:
            headline, status = tr('Geschwindigkeit noch offen'), 'warn'
            info = saved_note(fritz.get('note')) or tr('Prüfe, ob der Messpunkt in der FRITZ!Box aktiv ist.')
        elif weak:
            headline = tr('WLAN-Signal schwach')
            info = tr('Näher am Router wiederholen und am selben Messort mit LAN vergleichen.')
        elif hardware:
            headline = tr('LAN-Verbindung prüfen')
            info = tr('Kabel und Port einzeln wechseln. Linkrate und Fehlerzähler unter Details vergleichen.')
        elif sent_to_box and not (local_issue or lag):
            headline = tr('Geschwindigkeit zur FRITZ!Box gemessen')
            info = (tr('Vergleiche das Ergebnis mit einer Messung per LAN direkt an der Box.') if wifi else
                    tr('Auch die FRITZ!Box selbst kann das Tempo begrenzen. Vergleiche mit einem zweiten Kabel.'))
            if not router_answers:
                info = tr('Die Datenübertragung hat funktioniert. Die Box hat auf die separaten Anfragen nicht geantwortet.')
        elif routes and not router_answers:
            headline = tr('Keine Antwort vom Router')
            info = (tr('Das Internet war im Test erreichbar. Wenn du Aussetzer bemerkst, wiederhole den Test.')
                    if contact else tr('Prüfe Kabel oder WLAN und wiederhole den Test.'))
        elif local_issue:
            headline = tr('Einzelne Antworten vom Router fehlen')
            info = tr('Wiederhole den Test näher am Router oder mit einem LAN-Kabel.')
        elif lag:
            headline = tr('Antwortzeiten zum Router schwanken')
            info = tr('Mit einer direkten LAN-Messung am Router vergleichen.')
        elif not routes:
            headline = tr('Routertest ohne Ergebnis')
            info = (tr('Das Internet war im Test erreichbar. Die Einzelprüfungen stehen unter Details.')
                    if contact else tr('Prüfe, ob du mit deinem Heimnetz verbunden bist, und versuche es erneut.'))
        elif slow:
            headline = tr('Download unter dem Vergleichswert')
            info = tr('Mit denselben Servern direkt am Router per LAN wiederholen.')
        elif mode == 'quick' and not has_internet_route:
            headline = tr('Router erreichbar · Internettest nicht möglich')
            info = tr('Prüfe, ob der Router mit dem Internet verbunden ist, und wiederhole den Test.')
        elif requested_download and speed is None and contact:
            headline = tr('Internet erreichbar · Downloadmessung offen')
            info = tr('Wähle unter „Erweiterte Testoptionen“ einen anderen Server und wiederhole den Test.')
        elif skipped_pings and not external and not contact:
            headline = tr('Router erreichbar · Internettest offen')
            info = tr('Keine Internetreferenz lieferte eine Antwort bei der Vorprüfung. Mit einer Webseite gegenprüfen.')
        elif tested and states[2] != 'ok':
            headline = tr('Internettest auffällig') if contact else tr('Keine Antwort aus dem Internet')
            info = (tr('Wiederhole den Test. Unter Details stehen die einzelnen Ergebnisse.') if contact
                    else tr('Öffne eine Webseite zur Gegenprobe und wiederhole bei Bedarf den Test.'))
        elif mode == 'iperf':
            headline = tr('Lokaler Durchsatztest abgeschlossen')
            info = tr('Download und Upload zur Gegenstelle unter Details vergleichen.')
            if any(values.get(k,{}).get('status')=='OFFEN' for k in ('tcp_down','tcp_up')):
                headline, status = tr('Durchsatztest unvollständig'), 'warn'
        else:
            headline = tr('Router und Internet erreichbar') if contact else tr('Router erreichbar')
            info = (tr('Eine Routerprüfung war erfolgreich. Weitere Ergebnisse findest du unter Details.')
                    if mixed_router_result else tr('Der Router hat bei der Prüfung zuverlässig geantwortet.'))
            if skipped_pings or excluded_servers:
                info += ' '+tr('Nicht verfügbare Referenzen wurden getrennt ausgewiesen.')
    if invalid or running:
        router_sample, router_answers, tested = None, [], False
    if not tested:
        internet = tr('Nicht geprüft')
    elif speed is not None:
        target = report.get('target_mbps')
        internet = (tr('{} von {} Mbit/s', measurement_text(speed), measurement_text(target))
                    if mode == 'quick' and target else dl.get('value', '—'))
    else:
        internet = tr('Erreichbar') if contact else tr('Keine Antwort') if external else tr('Kein Ergebnis')
    if report and mode == 'quick' and a.get('ready') and not has_internet_route and not invalid and not running:
        internet = tr('Test nicht möglich')
    if router_sample:
        delay = router_sample.get('avg')
        metrics = [
            (measurement_text(delay) if delay is not None else '—', 'ms' if delay is not None else '', tr('Zum Router')),
            (measurement_text(router_sample['loss']), '%',
             tr('{} von {} Antworten in einem Test', router_sample['received'], router_sample['sent'])),
        ]
    else:
        metrics = [('—', '', tr('Noch kein Messwert'))] * 2
    row = values.get('signal' if wifi else 'link',{}) if not invalid else {}
    rate,_,unit = row.get('value','—').partition(' ')
    metrics.append((target_text(rate),unit,(tr('Schwaches Signal') if weak else tr('Signal am Notebook')) if wifi else tr('Bis zum nächsten Gerät')))
    if mode == 'fritz' and not running and not invalid:
        rate, _, unit = fritz.get('value','—').partition(' ')
        metrics[2] = (target_text(rate), unit, tr('Notebook → FRITZ!Box'))
    if not running and report and not invalid and mode=='download' and speed is None and not external:
        internet=tr('Ohne Messwert')
    router = tr('Erreichbar') if router_answers or (sent_to_box and not invalid and not running) else tr('Keine Antwort') if router_sample else tr('Nicht geprüft')
    return dict(title=headline, info=info, status=status, nodes=states, router=router,
                internet=internet, metrics=metrics)


def _icon(draw, name, cx, cy, size, color, scale):
    """Vektorsymbole in einem 24er-Raster, auf die Zielgröße skaliert."""
    def xy(x,y):
        return (round((cx+(x-12)*size/24)*scale),round((cy+(y-12)*size/24)*scale))
    stroke = round(scale*max(1.45,size/15))
    def path(*points):
        draw.line([xy(x,y) for x,y in points],fill=color,width=stroke,joint='curve')
    def box(x,y,x2,y2,r):
        draw.rounded_rectangle((xy(x,y),xy(x2,y2)),round(scale*r*size/24),outline=color,width=stroke)
    def oval(x,y,x2,y2):
        draw.ellipse((xy(x,y),xy(x2,y2)),outline=color,width=stroke)
    if name == 'laptop':
        box(3,4,21,17,2)
        path((3,16),(1,20),(23,20),(21,16))
    elif name == 'router':
        box(2,13,22,21,2)
        for x in (6,9,12):
            path((x,16.3),(x,17.8))
        path((17,13),(17,9))
        for r in (3,6):
            draw.arc((xy(17-r,9-r),xy(17+r,9+r)),221,319,fill=color,width=stroke)
    elif name=='globe':
        oval(1.5,1.5,22.5,22.5); oval(7,1.5,17,22.5)
        path((2,12),(22,12))
    elif name=='wifi':
        for r in (6,10,14):
            draw.arc((xy(12-r,20-r),xy(12+r,20+r)),221,319,fill=color,width=stroke)
        oval(11,19,13,21)
    elif name=='lan':
        box(2,4,22,20,2)
        path((6,11),(6,15),(9,15),(9,17),(15,17),(15,15),(18,15),(18,11))
        for x in (7,10,14,17):
            path((x,7),(x,10))
    elif name=='pulse':
        path((1,12),(7,12),(10,3),(14,21),(17,12),(23,12))
    elif name=='boxes':
        for x,y in ((8,3),(3,13),(13,13)):
            box(x,y,x+8,y+8,2)
    elif name=='check':
        path((3,12),(9,18),(21,5))
    elif name=='alert':
        path((2,21),(12,3),(22,21),(2,21))
        path((12,9),(12,14)); path((12,16),(12,18))
    elif name=='clock':
        oval(2,2,22,22); path((12,6),(12,12),(16,14))
    elif name=='grid':
        for x in (3,14):
            for y in (3,14):
                box(x,y,x+7,y+7,1)
    elif name=='settings':
        for y,x in ((6,8),(12,16),(18,10)):
            path((2,y),(x-2,y)); path((x+2,y),(22,y)); oval(x-2,y-2,x+2,y+2)
    elif name=='gear':
        points = []
        for i in range(8):
            for offset, radius in ((-0.35,8),(-0.2,10.5),(0.2,10.5),(0.35,8)):
                angle = (i+offset)*math.pi/4
                points.append((12+radius*math.cos(angle),12+radius*math.sin(angle)))
        path(*points,points[0])
        oval(8.5,8.5,15.5,15.5)
    elif name=='play':
        draw.polygon([xy(6,3),xy(21,12),xy(6,21)],fill=color)
    elif name=='stop':
        draw.rectangle((xy(5,5),xy(19,19)),fill=color)
    elif name=='refresh':
        draw.arc((xy(3,3),xy(21,21)),0,310,fill=color,width=stroke)
        path((12,6),(19,6),(19,0))
    elif name=='arrow':
        path((2,12),(22,12)); path((15,5),(22,12),(15,19))


def photo(image, master):
    # Tk kann PNG direkt lesen, auch ohne das separate Paket python3-pil.imagetk.
    data = BytesIO()
    image.save(data,format='PNG',compress_level=1)
    return tk.PhotoImage(master=master,data=data.getvalue())


def glyph(master, name, color=TEAL, size=17):
    image = Image.new('RGBA',(size*4,size*4))
    draw = ImageDraw.Draw(image)
    if name=='logo':
        draw.rounded_rectangle((0,0,size*4-1,size*4-1),radius=38,fill=TEAL)
        _icon(draw,'pulse',size/2,size/2,size*.68,PAPER,4)
    else:
        _icon(draw,name,size/2,size/2,size,color,4)
    return photo(image.resize((size,size),Image.Resampling.LANCZOS),master)


def plan_art(width,height,states,tone,wifi):
    """Der Netzplan bleibt bei Größenänderungen unabhängig von den Texten."""
    scale = 2
    im = Image.new('RGB',(width*scale,height*scale),WASH)
    draw = ImageDraw.Draw(im)
    def rect(x,y,x1,y1,r,fill,border=None):
        draw.rounded_rectangle(tuple(round(i*scale) for i in (x,y,x1,y1)),r*scale,fill,border,scale)
    def disk(x,y,r,fill):
        draw.ellipse(tuple(round(i*scale) for i in (x-r,y-r,x+r,y+r)),fill=fill)
    band = height-86
    rect(0,0,width-1,height-1,16,{'idle':'#eaf1f6','ok':MINT,'warn':PEACH}[tone],EDGE)
    rect(0,0,width-1,band-1,16,PAPER,EDGE)
    draw.rectangle((2,(band-20)*scale,width*scale-4,band*scale-2),fill=PAPER)
    for x in range(13,width-8,16):
        for y in range(12,band-6,16):
            disk(x,y,.6,'#dbe8ed')
    y = (band-50)//2
    coords = [round(width*k) for k in (.19,.5,.81)]
    for i in (0,1):
        a,b = coords[i:i+2]
        state = states[i+1]
        if i==0 and states[0]=='warn':
            state='warn'
        color = {'idle':'#bccdd6','warn':'#df842e','ok':'#60aaa0'}[state]
        for x in range(a,b,10):
            length=10 if state=='ok' else 6
            draw.line((x*scale,y*scale,(x+length)*scale,y*scale),color,scale*2)
        mid=(a+b)//2
        disk(mid,y,20,PAPER)
        disk(mid,y,16,PEACH if state=='warn' else MINT if state=='ok' else WASH)
        _icon(draw,('wifi' if wifi else 'lan') if i==0 else
              ('alert' if state=='warn' else 'check' if state=='ok' else 'arrow'),
              mid,y,17,AMBER if state=='warn' else TEAL if state=='ok' else SOFT,scale)
    for x,name,state in zip(coords,('laptop','router','globe'),states):
        rect(x-38,y-35,x+38,y+40,21,'#eaf0f3')
        rect(x-38,y-38,x+38,y+37,21,PAPER,EDGE)
        _icon(draw,name,x,y,39,NEUTRAL if name=='globe' and state=='idle' else TEAL,scale)
        if state!='idle':
            disk(x+31,y+31,12,PAPER)
            disk(x+31,y+31,9,'#d07219' if state=='warn' else TEAL)
            _icon(draw,'alert' if state=='warn' else 'check',x+31,y+31,13,PAPER,scale)
    _icon(draw,{'warn':'alert','idle':'pulse','ok':'check'}[tone],28,band+43,21,AMBER if tone=='warn' else TEAL,scale)
    return im.resize((width,height),Image.Resampling.LANCZOS)


def metric_art(width,height,wifi):
    im = Image.new('RGB',(width*2,height*2),WASH)
    draw=ImageDraw.Draw(im)
    for i,name in enumerate(('pulse','boxes','wifi' if wifi else 'lan')):
        left=round(i*(width+14)/3)
        right=round((i+1)*(width+14)/3)-15
        draw.rounded_rectangle((left*2,0,right*2,height*2-2),radius=30,fill=PAPER,outline=EDGE,width=2)
        _icon(draw,name,left+27,27,18,SOFT,2)
    return im.resize((width,height),Image.Resampling.LANCZOS)


class ToolDialog:
    """Systempakete außerhalb des Tk-Threads installieren und danach erneut prüfen."""
    def __init__(self, parent, packages, for_test=False):
        self.packages = tuple(packages)
        self.installed = False
        self.proceed = False
        self.busy = False
        self.for_test = for_test
        win = self.win = tk.Toplevel(parent)
        win.withdraw()
        win.title(tr('Werkzeuge für HomeNetLens'))
        win.transient(parent)
        win.resizable(False, False)
        panel = ttk.Frame(win, padding=20)
        panel.pack(fill='both', expand=True)
        panel.columnconfigure(0, weight=1)
        self.title = ttk.Label(panel, font=(UI_FONT,-19,'bold'))
        self.title.grid(row=0, columnspan=3, sticky='w', pady=(0,12))
        self.labels = {}
        for i, pkg in enumerate(self.packages, 1):
            ttk.Label(panel, text=tr(TOOLS[pkg][1])).grid(row=i,column=0,sticky='w',pady=4)
            ttk.Label(panel, text=pkg, foreground=SOFT).grid(row=i,column=1,sticky='w',padx=18)
            self.labels[pkg] = ttk.Label(panel)
            self.labels[pkg].grid(row=i,column=2,sticky='e')
        self.note = ttk.Label(panel, foreground=SOFT, wraplength=540, justify='left')
        self.note.grid(columnspan=3,sticky='w',pady=(14,6))
        self.progress = ttk.Progressbar(panel, mode='indeterminate')
        self.progress.grid(columnspan=3,sticky='ew',pady=5)
        actions = ttk.Frame(panel)
        actions.grid(columnspan=3,sticky='ew',pady=(6,0))
        self.install = ttk.Button(actions,text=tr('Fehlende installieren'),style='Main.TButton',command=self.start)
        if not WINDOWS:
            self.install.pack(side='right')
        self.dismiss = ttk.Button(actions,text=tr('Schließen'),command=self.close)
        self.dismiss.pack(side='right',padx=(0,8))
        self.skip = ttk.Button(actions,text=tr('Ohne Zusatzwerte messen'),command=self.skip_optional)
        win.protocol('WM_DELETE_WINDOW',self.close)
        win.bind('<Escape>',lambda e:self.close())
        self.refresh()
        win.update_idletasks()
        x = parent.winfo_rootx() + (parent.winfo_width()-win.winfo_reqwidth())//2
        y = parent.winfo_rooty() + (parent.winfo_height()-win.winfo_reqheight())//2
        win.geometry(f'+{max(0,x)}+{max(0,y)}')
        win.deiconify()
        win.grab_set()

    def refresh(self):
        self.missing = missing_tools(self.packages)
        for pkg, label in self.labels.items():
            missing = pkg in self.missing
            label.configure(text=tr('Fehlt') if missing else tr('Bereit'),foreground=AMBER if missing else TEAL)
        self.skip.pack_forget()
        self.dismiss.state(['!disabled'])
        if self.missing:
            self.title.configure(text=tr('Werkzeuge für diesen Test') if self.for_test else tr('Werkzeuge einrichten'))
            if WINDOWS:
                self.note.configure(text=tr('Mindestens ein iPerf-Client fehlt. Öffne eine vollständige HomeNetLens-Ausgabe.'))
                return
            self.note.configure(text=tr('Ubuntu installiert die fehlenden Pakete und ihre Abhängigkeiten. Dafür brauchst du meist Internet und eine Freigabe im Systemdialog.'))
            self.install.state(['!disabled'])
            if self.for_test and set(self.missing) <= {'ethtool','iw'}:
                self.skip.pack(side='left',padx=(0,10))
        else:
            self.title.configure(text=tr('Werkzeuge bereit'))
            self.note.configure(text=tr('Für diese Werkzeuge ist keine Installation nötig.'))
            self.install.state(['disabled'])

    def close(self):
        if not self.busy:
            self.win.destroy()

    def skip_optional(self):
        self.proceed = True
        self.close()

    def start(self):
        if self.busy:
            return
        self.refresh()
        if not self.missing:
            self.finish('')
            return
        self.busy = True
        for widget in (self.install, self.dismiss, self.skip):
            widget.state(['disabled'])
        self.note.configure(text=tr('Bestätige die Installation im Ubuntu-Dialog. Bitte warte, bis die Einrichtung fertig ist.'))
        self.progress.start(12)
        pool = cf.ThreadPoolExecutor(max_workers=1)
        task = pool.submit(install_packages, self.missing)
        pool.shutdown(wait=False)

        def poll():
            if not task.done():
                self.win.after(120, poll)
                return
            try:
                error = task.result()
            except Exception as exc:
                error = tr('Installation fehlgeschlagen. {}', exc)
            self.finish(error)
        self.win.after(120, poll)

    def finish(self, error):
        self.progress.stop()
        self.busy = False
        self.skip.state(['!disabled'])
        self.refresh()
        if error or self.missing:
            messagebox.showwarning(tr('Werkzeuge einrichten'),error or
                tr('Weiterhin nicht verfügbar: ') + ', '.join(self.missing) + tr('. Bitte prüfe die Ubuntu-Installation.'),
                parent=self.win)
            return
        self.installed = True
        self.proceed = True
        if self.for_test:
            self.close()
        else:
            self.note.configure(text=tr('Einrichtung abgeschlossen. Beim Schließen werden die Adapter neu erkannt.'))


class CanvasItems:
    """Keep the network map's Canvas items and update only changed properties."""

    def __init__(self, canvas):
        self.canvas = canvas
        self.items = {}

    def put(self, name, kind, x, y, **options):
        coords = (x, y)
        item = self.items.get(name)
        if item is None:
            number = getattr(self.canvas, 'create_' + kind)(x, y, **options)
        else:
            number, previous_coords, previous_options = item
            if coords != previous_coords:
                self.canvas.coords(number, x, y)
            changed = {key: value for key, value in options.items()
                       if value != previous_options.get(key)}
            if changed:
                self.canvas.itemconfigure(number, **changed)
        self.items[name] = (number, coords, options)
        return number


def adapter_snapshot_worker(results, cancel):
    token = CANCEL.set(cancel)
    try:
        check_cancel()
        items = adapters()
        check_cancel()
        result = (items, None, False)
    except MeasurementCancelled:
        result = (None, None, True)
    except Exception as exc:
        result = (None, str(exc), False)
    finally:
        CANCEL.reset(token)
    results.put(('adapter_snapshot', result))


class App:
    def __init__(self,root, *, scan_on_start=True):
        self.root = root
        self.restart_requested = False
        self.tools_dialog = None
        platform_label = 'Windows' if WINDOWS else 'Linux'
        root.title(f'HomeNetLens {APP_VERSION} – {platform_label}')
        root.geometry(f"{min(1050, root.winfo_screenwidth()-40)}x{min(715, root.winfo_screenheight()-90)}")
        root.minsize(850,620)
        self.q=queue.Queue(); self.cancel_event=None; self.closing=False; self.running=False; self.testdev=None; self.items={}; self.current=None; self.history={}; self.cards={}; self.current_path=None
        self.network_action = None
        self.network_cancel = None
        self.network_context = None
        style = ttk.Style(root)
        style.theme_use('clam')
        root.configure(bg=WASH)
        style.configure('.', background=WASH, foreground='#19344e')
        style.configure('Treeview', background='white', fieldbackground='white', rowheight=26)
        style.map('Treeview', background=[('selected','#185d75')], foreground=[('selected','white')])
        style.configure('TButton', padding=(9,6))
        style.configure('Go.TButton', background='#086854', foreground='white', font=('TkDefaultFont',10,'bold'))
        style.map('Go.TButton', background=[('disabled','#627b86'), ('active','#085547')])
        style.configure('TNotebook.Tab', padding=(10,6))
        style.map('TNotebook.Tab',background=[('selected','white')])
        self.design(style)
        self.mode = tk.StringVar(self.root,value='quick')
        self.quick_download = tk.BooleanVar(self.root,value=False)
        self.label = tk.StringVar(self.root,value=tr('Mein Messort'))
        self.peer = tk.StringVar(self.root)
        self.count = tk.StringVar(self.root,value='50')
        self.status = tk.StringVar(self.root)
        self.selected = tk.StringVar(self.root)
        self.manual = tk.StringVar(self.root)
        self.manual_key = None
        self.server_defaults = read_server_config()
        self.next_servers = None
        self.saved_target = read_download_target()
        self.build_settings()
        self.build_advanced()
        self.update_server_count()
        nb=ttk.Notebook(self.details)
        self.detail_tabs=nb
        nb.pack(fill='both',expand=True,padx=12,pady=(14,10))
        dash=ttk.Frame(nb,padding=8); nb.add(dash,text=tr('Messwerte'))
        self.result_title=tk.StringVar(self.root,value=tr('So prüfst du eine Verbindung'))
        ttk.Label(dash,textvariable=self.result_title,font=('TkDefaultFont',11,'bold')).pack(anchor='w',pady=(0,6))
        self.summary=tk.StringVar(self.root)
        self.build_plan()
        advice=tk.Label(dash,textvariable=self.summary,wraplength=780,justify='left',anchor='w',
                        bg='#dfedf4',fg='#163c54',padx=12,pady=9,font=('TkDefaultFont',10))
        advice.pack(fill='x',pady=(0,5))
        advice.bind('<Configure>',lambda e:advice.configure(wraplength=max(200,e.width-28)))
        card_area=ttk.Frame(dash); card_area.pack(fill='both',expand=True)
        self.card_canvas=card_canvas=tk.Canvas(card_area,highlightthickness=0,bg=WASH)
        card_canvas.pack(side='left',fill='both',expand=True)
        card_scroll=ttk.Scrollbar(card_area,orient='vertical',command=card_canvas.yview)
        card_scroll.pack(side='right',fill='y'); card_canvas.configure(yscrollcommand=card_scroll.set)
        grid=ttk.Frame(card_canvas); card_window=card_canvas.create_window((0,0),window=grid,anchor='nw')
        grid.bind('<Configure>',lambda e:card_canvas.configure(scrollregion=card_canvas.bbox('all')))
        card_canvas.bind('<Configure>',lambda e:card_canvas.itemconfigure(card_window,width=e.width))
        for col in range(3):
            grid.columnconfigure(col,weight=1,uniform='cards')
        self.help_buttons = {}
        for key,title in FIELDS:
            if WINDOWS and key.startswith('internet_loss'):
                title = tr('Fehlende Ping-Antworten · {}', title.removeprefix('Verlust · '))
            f=tk.Frame(grid,bg='white',highlightbackground='#d0dbe4',highlightthickness=1,padx=10,pady=8)
            if WINDOWS:
                heading = tk.Frame(f, bg=PAPER)
                heading.pack(fill='x')
                help_button = tk.Button(heading, text='ⓘ', font=(UI_FONT,-17,'bold'), fg=TEAL,
                                        bg=PAPER, activebackground=MINT, activeforeground=INK,
                                        command=lambda k=key, name=tr(title): self.explain_metric(k, name),
                                        cursor='hand2', relief='flat', bd=0, padx=4, pady=0, takefocus=True)
                help_button.pack(side='right')
                self.help_buttons[key] = help_button
                tk.Label(heading,text=tr(title),bg=PAPER,fg=SOFT,font=(UI_FONT,-13,'bold'),
                         anchor='w',justify='left',wraplength=210).pack(side='left',fill='x',expand=True)
            else:
                tk.Label(f,text=tr(title),bg='white',fg='#344054',anchor='w').pack(fill='x')
            v=tk.Label(f,text='—',bg='white',fg=COLORS['OFFEN'],font=('TkDefaultFont',19,'bold'),anchor='w',justify='left')
            v.pack(fill='x')
            n=tk.Label(f,text=tr('Noch offen'),bg='white',fg='#475467',anchor='w',justify='left',wraplength=240)
            n.pack(fill='x'); self.cards[key]=(v,n)
            def wrap_card(event, labels=(v, n)):
                width = max(80, event.width-26)
                for widget in labels:
                    if int(widget.cget('wraplength')) != width:
                        widget.configure(wraplength=width)
            f.bind('<Configure>', wrap_card)
        def wheel(e):
            if str(e.widget).startswith(str(card_area)):
                card_canvas.yview_scroll(-1 if e.num==4 or e.delta>0 else 1,'units')
                return 'break'
        for event in ('<Button-4>','<Button-5>','<MouseWheel>'):
            root.bind(event,wheel,add='+')
        st=ttk.Frame(nb,padding=8); nb.add(st,text=tr('Referenzserver')); self.server_tab=st
        self.server_summary=tk.StringVar(self.root,value=tr('Noch keine Servermessung')); ttk.Label(st,textvariable=self.server_summary,wraplength=1000).pack(anchor='w',pady=6)
        frame=ttk.Frame(st); frame.pack(fill='both',expand=True)
        cols=('server','try','ping','loss','tls','speed','size','note'); self.server_tree=ttk.Treeview(frame,columns=cols,show='headings',height=9)
        for k,t,w in zip(cols,[tr('Referenzserver'),tr('Versuch'),tr('Ping Ø'),tr('Verlust'),tr('HTTPS bis TLS'),'Download',tr('Daten'),tr('Hinweis')],[195,65,80,75,105,105,85,290]):self.server_tree.heading(k,text=t); self.server_tree.column(k,width=w,minwidth=60,stretch=False)
        sy=ttk.Scrollbar(frame,command=self.server_tree.yview); sx=ttk.Scrollbar(frame,orient='horizontal',command=self.server_tree.xview); self.server_tree.configure(yscrollcommand=sy.set,xscrollcommand=sx.set)
        frame.rowconfigure(0,weight=1); frame.columnconfigure(0,weight=1); self.server_tree.grid(row=0,column=0,sticky='nsew'); sy.grid(row=0,column=1,sticky='ns'); sx.grid(row=1,column=0,sticky='ew')
        for k,color in COLORS.items():self.server_tree.tag_configure(k,foreground=color)
        self.server_canvas=tk.Canvas(st,bg='white',height=170,highlightthickness=0); self.server_canvas.pack(fill='both',expand=True,pady=(8,0)); self.server_rows=[]; self.server_canvas.bind('<Configure>', self.request_plots)
        self.server_canvas.bind('<Map>', self.request_plots)
        plots = ttk.Frame(nb,padding=8)
        nb.add(plots,text=tr('Latenzverlauf'))
        self.canvas = tk.Canvas(plots,bg='white',highlightthickness=0)
        plot_scroll = ttk.Scrollbar(plots,command=self.canvas.yview)
        plot_scroll.pack(side='right',fill='y')
        self.canvas.configure(yscrollcommand=plot_scroll.set)
        self.canvas.pack(fill='both',expand=True)
        self.canvas.bind('<Configure>', self.request_plots)
        self.canvas.bind('<Map>', self.request_plots)
        self.detail_tabs.bind('<<NotebookTabChanged>>', self.request_plots)
        h=self.history_page
        ttk.Label(h,text=tr('Messverlauf'),font=(UI_FONT,-22,'bold')).pack(anchor='w',pady=(0,10))
        actions=ttk.Frame(h); actions.pack(fill='x',pady=(0,5))
        self.openbtn=ttk.Button(actions,text=tr('Öffnen'),command=self.open_history); self.openbtn.pack(side='left')
        self.renamebtn=ttk.Button(actions,text=tr('Messort ändern'),command=self.rename_history); self.renamebtn.pack(side='left',padx=(5,0))
        self.comparebtn=ttk.Button(actions,text=tr('Auswahl vergleichen'),command=self.compare_history); self.comparebtn.pack(side='left',padx=5)
        self.deletebtn=ttk.Button(actions,text=tr('Auswahl löschen'),command=self.delete_history); self.deletebtn.pack(side='left')
        ttk.Button(actions,text=tr('Alle auswählen'),command=lambda:self.hist.selection_set(self.hist.get_children())).pack(side='left',padx=5)
        ttk.Button(actions,text=tr('Auswahl aufheben'),command=lambda:self.hist.selection_remove(self.hist.selection())).pack(side='left')
        self.history_status=tk.StringVar(self.root); ttk.Label(h,textvariable=self.history_status).pack(anchor='w',pady=(0,5))
        hf=ttk.Frame(h); hf.pack(fill='both',expand=True)
        cols=('label','adapter','mode','tcp_up','loss','loss6','internet','loss2','inet6','routerping','routerping6','internetping','internetping2','link','signal','download','time'); self.hist=ttk.Treeview(hf,columns=cols,show='headings',selectmode='extended')
        for k,t,w in zip(cols,[tr('Messort'),'Adapter','Test',tr('Lokaler Upload'),tr('Verlust Router v4'),tr('Verlust Router v6'),tr('1.1.1.1 Verlust'),tr('8.8.8.8 Verlust'),tr('Verlust Internet v6'),tr('Router v4 Ø'),tr('Router v6 Ø'),tr('1.1.1.1 Ping Ø'),tr('8.8.8.8 Ping Ø'),tr('Linkrate'),tr('WLAN dBm'),tr('Internet ↓ (Median/Alt)'),tr('Zeit')],[180,100,210,135,145,145,120,120,150,115,115,105,105,200,90,160,165]): self.hist.heading(k,text=t); self.hist.column(k,width=w,minwidth=70)
        sx=ttk.Scrollbar(hf,orient='horizontal',command=self.hist.xview); sy=ttk.Scrollbar(hf,command=self.hist.yview); self.hist.configure(xscrollcommand=sx.set,yscrollcommand=sy.set)
        hf.rowconfigure(0,weight=1); hf.columnconfigure(0,weight=1); self.hist.grid(row=0,column=0,sticky='nsew'); sy.grid(row=0,column=1,sticky='ns'); sx.grid(row=1,column=0,sticky='ew')
        self.hist.bind('<<TreeviewSelect>>',self.history_selection); self.hist.bind('<Double-1>',self.history_double_click); self.hist.bind('<F2>',self.rename_history); self.hist.bind('<Delete>',self.delete_history)
        raw=ttk.Frame(nb,padding=8); nb.add(raw,text=tr('Rohdaten')); self.raw=tk.Text(raw,wrap='word',state='disabled'); sy=ttk.Scrollbar(raw,command=self.raw.yview); self.raw.configure(yscrollcommand=sy.set); sy.pack(side='right',fill='y'); self.raw.pack(fill='both',expand=True)
        bottom=ttk.Frame(self.details,padding=(12,0,12,8))
        if WINDOWS:
            bottom.pack(side='bottom', before=nb, fill='x')
        else:
            bottom.pack(fill='x')
        ttk.Button(bottom,text=tr('JSON exportieren'),command=self.export).pack(side='left')
        if WINDOWS:
            self.explain_button = ttk.Button(bottom, text=tr('Ergebnis erklären'), style='Action.TButton',
                                             command=self.open_advice)
            self.explain_button.pack(side='right')
            self.explain_button.state(['disabled'])
            ttk.Label(bottom, text=tr('ⓘ erklärt den jeweiligen Messwert.'), foreground=SOFT,
                      font=(UI_FONT,-13)).pack(side='left',padx=16)
            self.build_advice()
        else:
            ttk.Label(bottom,text=tr('Grün = unauffällig · Orange = prüfen · Rot = Verlust / schwach · Blau = Messwert · Grau = offen')).pack(side='right')
        self.mode_changed()
        if scan_on_start:
            self.scan()
        self.load_history(); self.request_map(); root.protocol('WM_DELETE_WINDOW',self.close); root.after(100,self.poll)

    def design(self, style):
        self.art = {}
        for name, normal, hover, text, border in [
                ('Nav',PAPER,WASH,SOFT,PAPER),('Active',MINT,'#d7f0eb',TEAL,MINT),
                ('Action',PAPER,'#eaf6f3',INK,EDGE),('Main',TEAL,'#056559',PAPER,TEAL),
                ('Halt','#b43c34','#982b26',PAPER,'#b43c34'),('Quiet',WASH,'#e3edf2',SOFT,WASH)]:
            button_style = name + '.TButton'
            if WINDOWS:
                # Tk's image elements with nine-slice borders are expensive to paint
                # on Windows. Keep glyphs, focus and state colors, not the PNG tiles.
                style.layout(button_style, style.layout('TButton'))
                style.configure(button_style, background=normal, bordercolor=border,
                                lightcolor=normal, darkcolor=normal, relief='flat', borderwidth=1,
                                width=0, padding=(11,9), font=(UI_FONT,-14,'bold'), foreground=text)
                style.map(button_style, background=[('disabled','#e3ebef'),('pressed',hover),('active',hover)],
                          bordercolor=[('disabled','#e3ebef'),('active',hover)],
                          lightcolor=[('disabled','#e3ebef'),('active',hover)],
                          darkcolor=[('disabled','#e3ebef'),('active',hover)],
                          foreground=[('disabled','#5d717e')])
            else:
                def tile(bg,outline):
                    im = Image.new('RGBA',(96,96))
                    ImageDraw.Draw(im).rounded_rectangle((0,0,95,95),radius=34,fill=bg,outline=outline,width=4)
                    return photo(im.resize((24,24),Image.Resampling.LANCZOS),self.root)
                images = tile(normal,border), tile(hover,hover), tile('#e3ebef','#e3ebef')
                self.art[name]=images
                element='Plan'+name+str(images[0])
                style.element_create(element,'image',images[0],('disabled',images[2]),('active',images[1]),
                                     border=10,padding=0,sticky='nsew')
                style.layout(name+'.TButton',[(element,{'sticky':'nsew','children':[
                    ('Button.focus',{'sticky':'nsew','children':[
                        ('Button.padding',{'sticky':'nsew','children':[('Button.label',{'sticky':'nsew'})]})]})]})])
                style.configure(name+'.TButton',background=PAPER if name in ('Nav','Active') else WASH,width=0,padding=(11,9),font=(UI_FONT,-14,'bold'),foreground=text)
                style.map(name+'.TButton',foreground=[('disabled','#5d717e')])
        style.layout('Pages.TNotebook.Tab',[])
        style.layout('Pages.TNotebook',[('Notebook.padding',{'sticky':'nsew'})])
        style.configure('Pages.TNotebook',borderwidth=0,tabmargins=0,padding=0,background=WASH)
        style.configure('TCombobox',padding=7,arrowsize=14,lightcolor=PAPER,darkcolor=PAPER,
                        bordercolor=EDGE,arrowcolor=SOFT,foreground=INK,background=PAPER)
        style.configure('TEntry',padding=6,bordercolor=EDGE,fieldbackground=PAPER)
        style.configure('Rename.TEntry',padding=(10,8),foreground=INK,
                        lightcolor=EDGE,darkcolor=EDGE,selectbackground=TEAL,selectforeground=PAPER)
        style.map('Rename.TEntry',bordercolor=[('focus',TEAL)])
        style.configure('Treeview.Heading',background='#e8f0f3',foreground=INK,lightcolor=EDGE,
                        darkcolor=EDGE,bordercolor=EDGE,font=(UI_FONT,-13,'bold'))
        style.configure('Treeview',background=PAPER,foreground=INK,rowheight=30,bordercolor=EDGE,
                        lightcolor=EDGE,darkcolor=EDGE,font=(UI_FONT,-14))
        style.map('Treeview',background=[('selected',TEAL)])
        style.configure('TNotebook.Tab',background=WASH,foreground=SOFT,font=(UI_FONT,-14,'bold'))
        style.map('TNotebook.Tab',background=[('selected',PAPER)],foreground=[('selected',TEAL)])
        style.map('TCombobox',fieldbackground=[('readonly',PAPER)],selectbackground=[('readonly',PAPER)],
                  selectforeground=[('readonly',INK)])
        style.configure('TProgressbar',background=TEAL,troughcolor=EDGE,borderwidth=0,thickness=3)
        style.configure('Treeview.Heading',padding=7)
        self.pages=ttk.Notebook(self.root,style='Pages.TNotebook',takefocus=False)
        self.nb=self.pages
        self.dash=ttk.Frame(self.pages)
        self.details=ttk.Frame(self.pages)
        self.history_page=ttk.Frame(self.pages,padding=16)
        self.settings_page = ttk.Frame(self.pages)
        self.advanced_page = ttk.Frame(self.pages)
        self.nav={}
        self.pending_redraw = None
        self.pending_plots = None
        self.active_page = None
        self.background_key = None
        self.metric_background_key = None
        self.map_art_cache = OrderedDict()
        self.metric_art_cache = OrderedDict()
        self.server_plot_key = None
        self.ping_plot_key = None
        self.plotted_pings = None
        self.map_note_key = None
        self.historical=False
        self.plan_adapter=None
        self.fit_fonts={}
        header=tk.Frame(self.root,bg=PAPER,padx=22,pady=12)
        header.pack(fill='x')
        self.art['logo']=glyph(self.root,'logo',size=34)
        self.root.iconphoto(True,self.art['logo'])
        tk.Label(header,image=self.art['logo'],bg=PAPER).pack(side='left')
        tk.Label(header,text='HomeNetLens',font=(UI_FONT,-19,'bold'),fg=INK,bg=PAPER).pack(side='left',padx=(6,2))
        tk.Label(header,text=APP_VERSION,font=(UI_FONT,-12,'bold'),fg=SOFT,bg=PAPER).pack(side='left')
        menu=tk.Frame(header,bg=PAPER)
        menu.pack(side='right')
        for page,title,icon in [(self.dash,tr('Diagnose'),'grid'),(self.history_page,tr('Verlauf'),'clock'),
                                (self.details,'Details','pulse'),(self.settings_page,tr('Einstellungen'),'gear')]:
            self.pages.add(page,text=title)
            b=self.icon_button(menu,title,icon,lambda p=page:self.pages.select(p),'Nav')
            b.pack(side='left',padx=2)
            self.nav[str(page)]=b
        self.pages.add(self.advanced_page, text=tr('Erweiterte Diagnose'))
        tk.Frame(self.root,height=1,bg=EDGE).pack(fill='x')
        self.pages.pack(fill='both',expand=True)
        self.pages.bind('<<NotebookTabChanged>>',self.page_changed)
        self.root.bind('<F5>',lambda e:self.scan())
        self.root.bind('<Escape>',lambda e:self.stop_measurement() if self.busy else self.pages.select(self.dash))

    def icon_button(self,parent,title,icon,command,style='Action'):
        color=PAPER if style in ('Main','Halt') else TEAL if style=='Nav' else SOFT
        img=glyph(self.root,icon,color)
        button=ttk.Button(parent,text='  '+title,image=img,compound='left',command=command,
                          style=style+'.TButton',cursor='hand2')
        button.icon=img
        return button

    def page_changed(self, event=None):
        page = self.pages.select()
        if page == self.active_page:
            return
        self.active_page = page
        active = str(self.dash) if page == str(self.advanced_page) or (WINDOWS and page == str(self.advice_page)) else page
        for key, button in self.nav.items():
            style = 'Active.TButton' if active == key else 'Nav.TButton'
            if button.cget('style') != style:
                button.configure(style=style)
        if page == str(self.settings_page):
            self.update_tool_count()
        elif page == str(self.dash):
            self.request_map()
        elif page == str(self.details):
            self.request_plots()

    def explain_metric(self, key, title):
        value = self.cards[key][0].cget('text')
        messagebox.showinfo(title, hn_advice.metric_help(key, LANGUAGE),
                            detail=tr('Aktueller Wert · {}', value), parent=self.root)

    def build_advice(self):
        page = self.advice_page = ttk.Frame(self.pages, padding=(22,14,22,12))
        self.pages.add(page, text=tr('Auswertung'))
        header = ttk.Frame(page)
        header.pack(fill='x', pady=(0,12))
        self.icon_button(header, tr('Netzplan'), 'grid', lambda: self.pages.select(self.dash)).pack(side='right')
        self.advice_caption = ttk.Label(header, font=(UI_FONT,-14,'bold'), foreground=SOFT, anchor='w')
        self.advice_caption.pack(fill='x', expand=True, side='left', padx=(0,12))
        footer = ttk.Frame(page)
        footer.pack(side='bottom', fill='x', pady=(10,0))
        self.advice_compare = ttk.Button(footer, style='Quiet.TButton', command=self.compare_plan)
        self.icon_button(footer, tr('Technische Details'), 'pulse', self.show_readings, 'Main').pack(side='right')
        self.advice_previous = ttk.Button(footer, style='Action.TButton', text=tr('Werte vergleichen'),
                                          command=self.compare_previous)
        body = ttk.Frame(page)
        body.pack(fill='both', expand=True)
        c = self.advice_canvas = tk.Canvas(body, highlightthickness=0, bg=WASH, width=1, height=1,
                                           yscrollincrement=18, takefocus=True)
        scrollbar = ttk.Scrollbar(body, orient='vertical', command=c.yview)
        scrollbar.pack(side='right', fill='y')
        c.configure(yscrollcommand=scrollbar.set)
        c.pack(side='left', fill='both', expand=True)
        self.advice_content = tk.Frame(c, bg=WASH)
        window = c.create_window(0,0,anchor='nw',window=self.advice_content)
        c.bind('<Configure>', lambda e: c.itemconfigure(window, width=e.width))
        self.advice_content.bind('<Configure>', lambda e: c.configure(scrollregion=c.bbox('all')))
        for event, units in [('<Prior>',-1),('<Next>',1)]:
            c.bind(event, lambda e, n=units: c.yview_scroll(n,'pages'))
        def scroll(event):
            if self.pages.select() == str(page) and event.delta:
                c.yview_scroll(-3 if event.delta > 0 else 3, 'units')
            elif (event.delta and self.pages.select() == str(self.details)
                  and self.detail_tabs.index('current') == 0):
                self.card_canvas.yview_scroll(-1 if event.delta > 0 else 1, 'units')
        self.root.bind('<MouseWheel>', scroll, add='+')
        self.previous_report = None

    def show_readings(self):
        self.detail_tabs.select(0)
        self.pages.select(self.details)

    def compare_previous(self):
        if self.previous_report and self.current:
            Comparison(self.root, [self.current, self.previous_report])

    def open_advice(self):
        r = self.current
        if not r or self.busy:
            return
        advice = hn_advice.explain(r, LANGUAGE)
        self.previous_report, differences = hn_advice.previous_test(r, self.history.values(), LANGUAGE)
        wired_hint = hn_advice.wifi_comparison(r, self.history.values(), LANGUAGE)
        self.advice_caption.configure(text='  ·  '.join((tr(MODES.get(r.get('mode'),'Messung')),
            r['label'], adapter_display(r['adapter']), r['time'][:16].replace('T','  '))))
        self.advice_compare.pack_forget()
        self.advice_previous.pack_forget()
        kind = r['adapter'].get('type')
        if r.get('valid') and kind in ('WLAN','LAN'):
            self.advice_compare.configure(text=tr('Mit LAN vergleichen') if kind=='WLAN' else tr('Mit WLAN vergleichen'))
            self.advice_compare.pack(side='left')
        if self.previous_report:
            self.advice_previous.pack(side='left', padx=8)
        parent = self.advice_content
        for widget in parent.winfo_children():
            widget.destroy()

        def label(frame, text, size, color, bold=False):
            item = tk.Label(frame, text=text, anchor='w', justify='left', bg=frame.cget('bg'), fg=color,
                            font=(UI_FONT,-size,'bold' if bold else 'normal'), wraplength=480, padx=0, pady=0)
            item.pack(fill='x')
            def resize(event):
                width = max(100, event.width-6)
                if int(item.cget('wraplength')) != width:
                    item.configure(wraplength=width)
            item.bind('<Configure>',resize)

        def icon(frame, name, color, size):
            key = ('advice',name,color,size)
            if key not in self.art:
                self.art[key] = glyph(self.root,name,color,size)
            tk.Label(frame, image=self.art[key], bg=frame.cget('bg')).pack(side='left',anchor='n',padx=(0,14))

        accent = TEAL if advice.tone=='ok' else AMBER
        hero = tk.Frame(parent, bg=accent)
        hero.pack(fill='x', pady=(0,12))
        panel = tk.Frame(hero, bg=MINT if advice.tone=='ok' else PEACH, padx=18, pady=15)
        panel.pack(fill='x', padx=(4,0))
        icon(panel, 'check' if advice.tone=='ok' else 'alert', accent, 25)
        intro = tk.Frame(panel, bg=panel.cget('bg'))
        intro.pack(fill='x',expand=True)
        label(intro, advice.headline, 21, INK, True)
        tk.Frame(intro, height=5, bg=intro.cget('bg')).pack()
        label(intro, advice.action, 15, INK)
        if not self.current_path and self.status.get().startswith(tr('Speichern fehlgeschlagen: ')):
            label(intro, self.status.get(), 14, AMBER, True)
        findings = tk.Frame(parent, bg=PAPER, highlightbackground=EDGE, highlightthickness=1)
        findings.pack(fill='x')
        rows = list(advice.findings)
        if wired_hint and not any(row.icon == 'wifi' for row in rows):
            rows.insert(1, wired_hint)
        for index, finding in enumerate(rows):
            if index:
                tk.Frame(findings,bg=EDGE,height=1).pack(fill='x',padx=18)
            row = tk.Frame(findings, bg=PAPER, padx=18, pady=12)
            row.pack(fill='x')
            fg, bg = {'ok':(TEAL,MINT),'warn':(AMBER,PEACH),'neutral':(SOFT,WASH)}[finding.tone]
            icon(row, finding.icon, fg, 21)
            certainty = {'confirmed':tr('Bestätigt'), 'likely':tr('Wahrscheinlich'), 'unclear':tr('Unklar')}
            tk.Label(row, text=certainty[finding.certainty], bg=bg, fg=fg, font=(UI_FONT,-13,'bold'),
                     padx=10, pady=4).pack(side='right',anchor='n',padx=(14,0))
            section = tk.Frame(row, bg=PAPER)
            section.pack(fill='x',expand=True)
            label(section, finding.title, 16, INK, True)
            label(section, finding.detail, 14, SOFT)
        if r.get('valid'):
            history = tk.Frame(parent, bg=PAPER, highlightbackground=EDGE, highlightthickness=1, padx=18, pady=12)
            history.pack(fill='x',pady=(12,0))
            icon(history, 'clock', TEAL, 21)
            text = tk.Frame(history,bg=PAPER)
            text.pack(fill='x',expand=True)
            if self.previous_report:
                stamp = self.previous_report['time'][:16].replace('T','  ')
                label(text,tr('Vergleich mit {} · damals → jetzt',stamp),15,INK,True)
                label(text,'     ·     '.join(differences),14,SOFT)
            else:
                label(text,tr('Noch kein passender Vergleich'),15,INK,True)
                label(text,tr('Wiederhole denselben Test mit gleichem Messort und Adapter. Die Werte werden hier automatisch verglichen.'),14,SOFT)
        self.pages.select(self.advice_page)
        self.advice_canvas.yview_moveto(0)
        self.advice_canvas.focus_set()

    def build_settings(self):
        panel = ttk.Frame(self.settings_page, padding=(24,20))
        panel.pack(fill='both', expand=True)
        ttk.Label(panel, text=tr('Einstellungen'), foreground=INK,
                  font=(UI_FONT,-22,'bold')).pack(anchor='w', pady=(0,16))
        card = tk.Frame(panel, bg=PAPER, highlightbackground=EDGE, highlightcolor=EDGE, highlightthickness=1)
        card.pack(fill='x')

        def row(title, description, icon):
            section = tk.Frame(card, bg=PAPER, padx=20, pady=14)
            section.pack(fill='x')
            section.columnconfigure(1, weight=1)
            image = glyph(self.root, icon, TEAL, 21)
            self.art['settings_'+icon] = image
            tk.Label(section, bg=PAPER, image=image).grid(row=0, column=0, padx=(0,12))
            tk.Label(section, text=title, bg=PAPER, fg=INK, font=(UI_FONT,-16,'bold')).grid(
                row=0, column=1, sticky='w')
            detail = tk.Label(section, bg=PAPER, fg=SOFT, justify='left', font=(UI_FONT,-14))
            if isinstance(description, tk.StringVar):
                detail.configure(textvariable=description)
            else:
                detail.configure(text=description)
            detail.grid(row=1, column=1, sticky='ew', pady=(4,0))
            detail.configure(anchor='w', wraplength=370)
            actions = tk.Frame(section, bg=PAPER)
            actions.grid(row=0, column=2, rowspan=2, sticky='e', padx=(14,0))
            return actions

        language = row(tr('Sprache'), tr('Gespeicherte Messungen bleiben erhalten.'), 'settings')
        self.language_picker = ttk.Combobox(language, values=list(LANGUAGES.values()),
                                             state='readonly', width=10, font=(UI_FONT,-14))
        self.language_picker.set(LANGUAGES[LANGUAGE])
        self.language_picker.pack(side='left', padx=(0,10))
        self.language_btn = ttk.Button(language, text=tr('Übernehmen und neu starten'),
                                       style='Action.TButton', command=self.apply_language)
        self.language_btn.pack(side='left')
        self.language_btn.state(['disabled'])
        self.language_picker.bind('<<ComboboxSelected>>', self.language_changed)
        tk.Frame(card, bg=EDGE, height=1).pack(fill='x', padx=20)

        speed = row(tr('Gebuchter Download'), tr('Vergleichswert für deine Downloadmessungen'), 'pulse')
        self.target = tk.StringVar(self.root,value=target_text(self.saved_target))
        self.target_entry = ttk.Entry(speed, width=9, textvariable=self.target, font=(UI_FONT,-15))
        self.target_entry.pack(side='left')
        tk.Label(speed, text='Mbit/s', fg=SOFT, bg=PAPER, font=(UI_FONT,-14)).pack(side='left', padx=(6,14))
        self.save_target_btn = ttk.Button(speed, text=tr('Speichern'), style='Main.TButton', command=self.save_target)
        self.save_target_btn.pack(side='left')
        self.target_entry.bind('<Return>', self.save_target)
        self.target_status = tk.Label(card, bg=PAPER, font=(UI_FONT,-13))
        self.settings_divider = tk.Frame(card, bg=EDGE, height=1)
        self.settings_divider.pack(fill='x', padx=20)
        self.target.trace_add('write', self.target_edited)
        self.default_count = tk.StringVar(self.root)
        servers = row(tr('Bevorzugte Referenzserver'), self.default_count, 'globe')
        self.default_servers_btn = ttk.Button(servers, text=tr('Server verwalten'), style='Action.TButton',
                                              command=lambda: self.server_settings(defaults=True))
        self.default_servers_btn.pack()
        tk.Frame(card, bg=EDGE, height=1).pack(fill='x', padx=20)
        tools = row(tr('Messwerkzeuge'), tr('Enthaltene iPerf-Clients prüfen' if WINDOWS else
                                                 'Fehlende Programme prüfen und installieren'), 'boxes')
        self.toolsbtn = ttk.Button(tools, text=tr('Werkzeuge'), style='Action.TButton', command=self.show_tools)
        self.toolsbtn.pack()

    @property
    def busy(self):
        return self.running or self.network_action is not None

    def language_changed(self, event=None):
        changed = self.language_picker.get() != LANGUAGES[LANGUAGE]
        self.language_btn.state(['!disabled'] if changed and not self.busy else ['disabled'])

    def apply_language(self):
        if self.busy or self.tools_dialog:
            return
        index = self.language_picker.current()
        if index < 0:
            return
        code = list(LANGUAGES)[index]
        if code == LANGUAGE:
            return
        try:
            save_config(CONFIG.with_name('einstellungen.json'),
                        {'language': code, 'target_mbps': self.saved_target})
        except OSError as exc:
            messagebox.showerror(tr('Einstellungen'), tr('Speichern fehlgeschlagen · {}', exc), parent=self.root)
            return
        self.restart_requested = True
        self.root.quit()

    def target_edited(self, *_):
        stored = target_text(self.saved_target)
        if self.target.get() == stored:
            self.target_status.pack_forget()
            return
        self.target_status.configure(text=tr('Aktuell gespeichert · {} Mbit/s', stored), fg=SOFT)
        self.target_status.pack(before=self.settings_divider, anchor='e', padx=20, pady=(0,12))

    def save_target(self, event=None):
        if self.busy:
            return
        try:
            speed = download_target(self.target.get())
            save_config(CONFIG.with_name('einstellungen.json'), {'language': LANGUAGE, 'target_mbps': speed})
        except ValueError:
            self.target_status.configure(text=tr('Gib einen Wert zwischen 0,1 und 1.000.000 Mbit/s ein.'), fg=AMBER)
            self.target_entry.focus_set()
        except OSError as exc:
            self.target_status.configure(text=tr('Speichern fehlgeschlagen · {}', exc), wraplength=680, fg=AMBER)
        else:
            self.saved_target = speed
            self.target.set(target_text(speed))
            self.target_status.configure(text=tr('Downloadgeschwindigkeit gespeichert'), fg=TEAL)
        self.target_status.pack(before=self.settings_divider, anchor='e', padx=20, pady=(0,12))

    def build_advanced(self):
        panel = ttk.Frame(self.advanced_page, padding=(22,14))
        panel.pack(fill='both', expand=True)
        head = ttk.Frame(panel)
        head.pack(fill='x', pady=(0,10))
        ttk.Label(head, text=tr('Erweiterte Diagnose'), foreground=INK, font=(UI_FONT,-22,'bold')).pack(side='left')
        self.back_to_plan = ttk.Button(head, text=tr('Zurück zum Netzplan'), style='Action.TButton',
                                       command=lambda: self.pages.select(self.dash))
        self.back_to_plan.pack(side='right')
        self.scanbtn = self.icon_button(head, tr('Adapter neu erkennen'), 'refresh', self.scan, 'Quiet')
        self.scanbtn.pack(side='right', padx=8)

        table = ttk.Frame(panel)
        table.pack(fill='x')
        columns = [('type',tr('Typ'),115), ('dev',tr('Schnittstelle'),112), ('ssid',tr('WLAN'),115),
                   ('ip','IPv4',125), ('gw',tr('IPv4-Testziel'),125), ('state','Status',185)]
        self.tree = ttk.Treeview(table, columns=[key for key,_,_ in columns],
                                 show='headings', selectmode='browse', height=3)
        for key, title, width in columns:
            self.tree.heading(key, text=title)
            self.tree.column(key, width=width, minwidth=60)
        scroll = ttk.Scrollbar(table, command=self.tree.yview)
        scroll.pack(side='right', fill='y')
        self.tree.configure(yscrollcommand=scroll.set)
        self.tree.tag_configure('ready', foreground=COLORS['OK'])
        self.tree.tag_configure('off', foreground=COLORS['OFFEN'])
        self.tree.pack(fill='x', expand=True)
        self.tree.bind('<<TreeviewSelect>>', self.selection)

        adapter_row = ttk.Frame(panel)
        adapter_row.pack(fill='x', pady=(8,4))
        self.show_virtual = tk.BooleanVar(self.root,value=False)
        self.virtual_toggle = ttk.Checkbutton(adapter_row, text=tr('Virtuelle Adapter'), variable=self.show_virtual,
                                              command=self.filter_adapters)
        self.virtual_toggle.pack(side='left')
        self.show_routes = tk.BooleanVar(self.root,value=False)
        self.routes_toggle = ttk.Checkbutton(adapter_row, text=tr('Routendetails'), variable=self.show_routes,
                                             command=self.selection)
        self.routes_toggle.pack(side='left', padx=16)
        self.manual_entry = ttk.Entry(adapter_row, textvariable=self.manual, width=16)
        self.manual_entry.pack(side='right', padx=(8,0))
        ttk.Label(adapter_row, text=tr('Router-IPv4 (optional)')).pack(side='right')
        self.manual_entry.bind('<KeyRelease>', self.selection)
        self.route_note = ttk.Label(panel, textvariable=self.selected, wraplength=770,
                                    foreground=SOFT, font=(UI_FONT,-13))
        self.mode_row = ttk.Frame(panel)
        self.mode_row.pack(fill='x', pady=(10,8))
        self.mode_buttons = []
        for i, key in enumerate(('quick','local','ping','download','fritz','iperf')):
            button = ttk.Radiobutton(self.mode_row, text=tr(MODES[key]), value=key,
                                     variable=self.mode, command=self.mode_changed)
            self.mode_row.columnconfigure(i%3, weight=1)
            button.grid(row=i//3, column=i%3, sticky='w', pady=4)
            self.mode_buttons.append(button)

        self.options = ttk.Frame(panel)
        self.options.pack(fill='x')
        self.quick_options = ttk.Checkbutton(self.options, text=tr('Download mitmessen'),
                                            variable=self.quick_download, command=self.mode_changed)
        self.download_options = ttk.Frame(self.options)
        self.serverbtn = ttk.Button(self.download_options, text=tr('Server für diesen Test'),
                                    style='Action.TButton', command=self.server_settings)
        self.serverbtn.pack(side='left', padx=(0,10))
        self.server_count = tk.StringVar(self.root)
        ttk.Label(self.download_options, textvariable=self.server_count, foreground=SOFT,
                  font=(UI_FONT,-13)).pack(side='left')
        self.peer_options = ttk.Frame(self.options)
        ttk.Label(self.peer_options, text=tr('IPv4 der iPerf3-Gegenstelle im Heimnetz')).pack(side='left')
        self.peer_entry = ttk.Entry(self.peer_options, textvariable=self.peer, width=18)
        self.peer_entry.pack(side='left', padx=8)

        controls = ttk.Frame(panel)
        controls.pack(fill='x', pady=(12,6))
        ttk.Label(controls, text=tr('Messort')).pack(side='left')
        self.location = ttk.Entry(controls, textvariable=self.label, width=18)
        self.location.pack(side='left', padx=(6,16), fill='x', expand=True)
        ttk.Label(controls, text=tr('Pings je Ziel')).pack(side='left')
        self.samples = ttk.Combobox(controls, textvariable=self.count, values=['25','50','100','300','600'],
                                    state='readonly', width=5)
        self.samples.pack(side='left', padx=(6,16))
        self.samples.bind('<<ComboboxSelected>>', lambda e: self.mode_changed())
        self.start = self.icon_button(controls, tr('Test starten'), 'play', self.launch, 'Main')
        self.start.pack(side='right')
        ttk.Label(panel, textvariable=self.status, wraplength=770, foreground=SOFT,
                  font=(UI_FONT,-13)).pack(anchor='w', pady=(2,0))

    def build_plan(self):
        area=ttk.Frame(self.dash,padding=(22,15,22,12))
        area.pack(fill='both',expand=True)
        tools=ttk.Frame(area)
        tools.pack(fill='x',pady=(0,6))
        self.view_place=tk.StringVar(self.root)
        self.place=ttk.Combobox(tools,textvariable=self.label,width=13,font=(UI_FONT,-14),
                                postcommand=self.place_choices)
        self.place.pack(side='left',padx=(0,10))
        self.place.bind('<<ComboboxSelected>>',lambda e:tools.focus_set())
        self.place.bind('<FocusIn>',lambda e:self.place.selection_range(0,'end'))
        self.kinds={}
        for kind,icon in [('WLAN','wifi'),('LAN','lan')]:
            button=self.icon_button(tools,tr(kind),icon,lambda t=kind:self.choose_adapter(t))
            button.pack(side='left',padx=2)
            self.kinds[kind]=button
        self.reload=self.icon_button(tools,'','refresh',self.scan,'Quiet')
        self.reload.configure(text='')
        self.reload.pack(side='left',padx=(4,0))
        self.mode_picker=ttk.Combobox(tools,values=[tr(title) for title in PLAN_MODES.values()],state='readonly',width=15,font=(UI_FONT,-14))
        self.mode_picker.set(tr(PLAN_MODES[self.mode.get()]))
        self.mode_picker.bind('<<ComboboxSelected>>',self.pick_mode)
        self.go=self.icon_button(tools,tr('Test starten'),'play',self.plan_launch,'Main')
        self.halt=self.icon_button(tools,tr('Stoppen'),'stop',self.stop_measurement,'Halt')
        self.go.pack(side='right')
        self.mode_picker.pack(side='left',padx=(8,8),expand=True,fill='x')
        self.plan_options = ttk.Frame(area)
        self.plan_options.pack(fill='x', pady=(0,6))
        self.advanced_btn = self.icon_button(self.plan_options, tr('Erweiterte Testoptionen'), 'settings',
                                             self.open_advanced, 'Quiet')
        self.advanced_btn.pack(side='right')
        self.plan_download = ttk.Checkbutton(self.plan_options, text=tr('Download mitmessen'),
                                             variable=self.quick_download, command=self.mode_changed)
        self.plan_progress=ttk.Progressbar(area,mode='indeterminate')
        self.map_canvas=tk.Canvas(area,bg=WASH,highlightthickness=0,height=250,width=1)
        self.map_canvas.pack(fill='both',expand=True)
        self.action=ttk.Button(self.map_canvas,style='Action.TButton',cursor='hand2')
        self.metrics=tk.Canvas(area,bg=WASH,highlightthickness=0,height=116,width=1)
        self.metrics.pack(fill='x',pady=(14,8))
        self.map_items = CanvasItems(self.map_canvas)
        self.metric_items = CanvasItems(self.metrics)
        footer=ttk.Frame(area)
        footer.pack(fill='x')
        self.more=self.icon_button(footer,tr('Technische Details'),'arrow',
                                   lambda:(self.detail_tabs.select(0),self.pages.select(self.details)),'Quiet')
        self.more.pack(side='right')
        self.info_line=tk.StringVar(self.root)
        self.art['clock']=glyph(self.root,'clock',SOFT)
        ttk.Label(footer,textvariable=self.info_line,image=self.art['clock'],compound='left',
                  foreground=SOFT,font=(UI_FONT,-13)).pack(side='left',fill='x',expand=True)
        self.map_canvas.bind('<Configure>', self.request_map)
        self.map_canvas.bind('<Map>',self.request_map)
        self.status.trace_add('write',self.request_map)


    def place_choices(self):
        labels=list(dict.fromkeys(r['label'] for r in self.history.values() if r.get('label')))
        self.place.configure(values=list(dict.fromkeys(labels+[tr('Büro'),tr('Wohnzimmer'),tr('Am Router'),tr('Schlafzimmer')])))

    def pick_mode(self,event):
        index = self.mode_picker.current()
        if index < 0:
            return
        self.mode.set(list(PLAN_MODES)[index])
        self.mode_changed()
        self.pages.focus_set()

    def open_advanced(self):
        if self.busy or self.historical:
            return
        self.pages.select(self.advanced_page)
        self.tree.focus_set()

    def plan_launch(self):
        if self.busy:
            return
        if self.historical:
            self.clear_plan()
            self.mode_changed()
            return
        if self.mode.get() == 'iperf' and not self.peer.get().strip():
            self.open_advanced()
            self.peer_entry.focus_set()
            return
        self.launch()

    def clear_plan(self):
        if WINDOWS:
            self.explain_button.state(['disabled'])
            if self.pages.select() == str(self.advice_page):
                self.pages.select(self.dash)
        self.historical=False
        self.current=None
        self.current_path=None
        self.result_title.set(tr('Noch keine Messung'))
        self.summary.set('')
        self.status.set('')
        self.show_servers([])
        self.raw.configure(state='normal')
        self.raw.delete('1.0','end')
        self.raw.configure(state='disabled')
        for k in self.cards:
            self.set_value(k,dict(value='—',status='OFFEN',note=tr('Noch nicht gemessen')))

    def choose_adapter(self,kind):
        if self.busy:
            return
        choices=[a for a in self.items.values() if a['type']==kind]
        if len(choices)!=1:
            self.open_advanced()
            return
        dev=choices[0]['dev']
        self.tree.selection_set(dev)
        self.tree.see(dev)
        self.selection()

    def compare_plan(self):
        r=self.current
        if not r or not r.get('valid'):
            self.pages.select(self.history_page)
            return
        other='LAN' if r['adapter']['type']=='WLAN' else 'WLAN'
        candidates=[(k,v) for k,v in self.history.items() if v.get('valid') and v['adapter']['type']==other
                    and v['label']==r['label'] and v.get('mode')==r.get('mode')
                    and (r.get('mode') != 'fritz' or (v.get('router4') == r.get('router4')
                         and comparison_number(v, 'tcp_up') is not None))
                    and (r.get('mode') != 'quick' or v.get('download_requested') == r.get('download_requested'))]
        if candidates and r['label'] not in ('Mein Messort', 'My location'):
            Comparison(self.root,[r,candidates[0][1]])
            return
        self.pages.select(self.history_page)
        if self.current_path in self.history:
            self.hist.selection_set(self.current_path)
            self.hist.see(self.current_path)
        self.root.after_idle(lambda:self.history_status.set(
            tr('Mit Strg eine {}-Messung auswählen. Für automatische Vergleiche beiden Messungen denselben Ortsnamen geben.', adapter_name(other))))

    def request_map(self, *_):
        if self.pending_redraw is None and self.pages.select() == str(self.dash):
            self.pending_redraw = self.root.after_idle(self.paint_map)

    def paint_map(self):
        self.pending_redraw = None
        if self.pages.select() != str(self.dash) or not self.map_canvas.winfo_ismapped():
            return
        dev=next(iter(self.tree.selection()),'')
        current=self.items.get(dev,{})
        r=self.current
        a=r['adapter'] if r else current
        if not r and self.manual.get().strip():
            a=dict(a, manual_gateway=self.manual.get().strip())
        mode = self.mode.get()
        showing_history = self.historical and r is not None
        picker_text = (tr(MODES.get(r.get('mode'), 'Messverlauf')) if showing_history else
                       tr(PLAN_MODES.get(mode, MODES[mode])))
        if self.mode_picker.get() != picker_text:
            self.mode_picker.set(picker_text)
        place_var = self.view_place if showing_history else self.label
        if showing_history and self.view_place.get() != r['label']:
            self.view_place.set(r['label'])
        if str(self.place.cget('textvariable')) != str(place_var):
            self.place.configure(textvariable=place_var)
        locked = self.historical or self.busy

        def set_disabled(widget, disabled):
            if widget.instate(['disabled']) != disabled:
                widget.state(['disabled'] if disabled else ['!disabled'])

        set_disabled(self.place, locked)
        set_disabled(self.mode_picker, locked)
        if locked and self.plan_options.winfo_manager():
            self.plan_options.pack_forget()
        elif not locked and not self.plan_options.winfo_manager():
            self.plan_options.pack(before=self.map_canvas, fill='x', pady=(0,6))
        if mode == 'quick' and not self.plan_download.winfo_manager():
            self.plan_download.pack(side='left')
        elif mode != 'quick' and self.plan_download.winfo_manager():
            self.plan_download.pack_forget()
        kinds = {item['type'] for item in self.items.values()}
        for name, button in self.kinds.items():
            style = 'Active.TButton' if a.get('type') == name else 'Action.TButton'
            if button.cget('style') != style:
                button.configure(style=style)
            set_disabled(button, locked or name not in kinds)
        if self.busy:
            if self.go.winfo_manager():
                self.go.pack_forget()
            if not self.halt.winfo_manager():
                self.halt.pack(side='right', before=self.mode_picker)
            cancel = self.network_cancel or self.cancel_event
            set_disabled(self.halt, bool(cancel and cancel.is_set()))
        else:
            if self.halt.winfo_manager():
                self.halt.pack_forget()
            if not self.go.winfo_manager():
                self.go.pack(side='right', before=self.mode_picker)
            title = (tr('Zurück zum Test') if self.historical else tr('Neu messen') if r else
                     tr('Schnelltest starten') if mode == 'quick' else tr('Test starten'))
            text = '  ' + title
            if self.go.cget('text') != text:
                self.go.configure(text=text)
            set_disabled(self.go, not self.historical and self.start.instate(['disabled']))
        c=self.map_canvas
        width,height=c.winfo_width(),c.winfo_height()
        if width < 100 or height < 180:
            return
        wifi=a.get('type')=='WLAN'
        fritz = (r.get('mode') if r else self.mode.get()) == 'fritz'
        view=plan_state(a,r,self.running)
        no_ip = not WINDOWS and not r and not self.running and not self.items and not shutil.which('ip')
        if self.network_action:
            view.update(title=tr('Netzwerkadapter werden geprüft …'), info=self.status.get(), status='idle')
        elif no_ip:
            view.update(title=tr('Netzwerkanschlüsse einrichten'),
                        info=tr('Installiere das fehlende Werkzeug, damit die App die Anschlüsse findet.'))
        elif not r and not self.running and a.get('ready'):
            if self.start.instate(['disabled']):
                view.update(title=tr('Test derzeit nicht verfügbar'),
                            info=self.selected.get() if fritz else tr('Wähle „Nur Heimnetz“, um die lokale Verbindung zu prüfen.'),
                            status='idle' if fritz else 'warn')
            elif self.mode.get()!='local':
                view.update(title=tr(PLAN_MODES.get(mode, MODES[mode])), info=self.status.get())
        if self.running:
            view['info']=self.status.get()
        elif not r and self.status.get().startswith((tr('Messfehler:'), tr('Messung gestoppt.'))):
            view.update(title=tr('Test gestoppt') if self.status.get().startswith(tr('Messung gestoppt.')) else tr('Test fehlgeschlagen'),
                        info=self.status.get(),status='warn')
        if self.historical and r:
            view['title']=tr('Verlauf · ')+r['label']+' · '+view['title']
        band=height-86
        key=(width,height,tuple(view['nodes']),view['status'],wifi)
        if key != self.background_key:
            self.map_image = self.cached_art(self.map_art_cache, key, lambda: plan_art(*key))
            self.background_key = key
        metric_key = (width, wifi)
        if metric_key != self.metric_background_key:
            self.metric_image = self.cached_art(self.metric_art_cache, metric_key, lambda: metric_art(width, 116, wifi))
            self.metric_background_key = metric_key
        self.map_items.put('background', 'image', 0, 0, anchor='nw', image=self.map_image)
        y=(band-50)//2
        device = adapter_name(a.get('type', '')) or tr('Keine Verbindung gewählt')
        for i,(name,subtitle) in enumerate([(tr('Notebook'),device),('Router',view['router']),('Internet',view['internet'].replace('.', ',' if LANGUAGE == 'de' else '.'))]):
            x=round(width*(.19+.31*i))
            self.map_items.put(('node', i), 'text', x, y+58, text=name, font=(UI_FONT,-16,'bold'), fill=INK)
            self.map_items.put(('subtitle', i), 'text', x, y+79, text=subtitle, font=(UI_FONT,-13),
                               fill=SOFT, width=int(width*.29), justify='center')
        if self.network_action:
            title, command = '', None
        elif self.running:
            title,command=tr('Messwerte ansehen'),lambda:self.pages.select(self.details)
        elif no_ip:
            title,command=tr('Werkzeuge'),self.show_tools
        elif WINDOWS and r:
            title,command=tr('Ergebnis erklären'),self.open_advice
        elif fritz and (not r or comparison_number(r, 'tcp_up') is None) and a.get('ready'):
            title,command=tr('Anleitung'),lambda:messagebox.showinfo(tr('FRITZ!Box vorbereiten'), tr(FRITZ_SETUP))
        elif r and r['valid'] and a.get('ready') and a.get('type') in ('LAN','WLAN'):
            title,command=(tr('Mit LAN vergleichen') if wifi else tr('Mit WLAN vergleichen')),self.compare_plan
        elif not a and not self.historical:
            title, command = tr('Adapter auswählen'), self.open_advanced
        else:
            title, command = '', None
        available = width - 80
        if title:
            text = title + '  →'
            if self.action.cget('text') != text:
                self.action.configure(text=text, command=command)
            available = max(80, width - self.action.winfo_reqwidth() - 108)
        self.map_items.put('action', 'window', width-18, band+43, window=self.action,
                           anchor='e', state='normal' if title else 'hidden')
        def fitted(text,font,limit):
            if font not in self.fit_fonts:
                self.fit_fonts[font]=tkfont.Font(root=self.root,font=font)
            measure=self.fit_fonts[font].measure
            if measure(text)<=limit:
                return text
            lo,hi=0,len(text)
            while lo<hi:
                pos=(lo+hi+1)//2
                if measure(text[:pos]+'…')<=limit:
                    lo=pos
                else:
                    hi=pos-1
            return text[:lo]+'…'
        font=(UI_FONT,-17,'bold')
        self.map_items.put('headline', 'text', 52, band+22, anchor='w',
                           text=fitted(view['title'], font, available), font=font, fill=INK)
        font = (UI_FONT, -14)
        note_key = (view['info'], available, height-band)
        if note_key != self.map_note_key:
            self.map_note_text = view['info']
        note = self.map_items.put('note', 'text', 52, band+38, anchor='nw', text=self.map_note_text,
                                  font=font, fill=SOFT, width=available)
        if note_key != self.map_note_key:
            if c.bbox(note)[3] > height-3:
                self.map_note_text = fitted(view['info'], font, available)
                self.map_items.put('note', 'text', 52, band+38, anchor='nw', text=self.map_note_text,
                                   font=font, fill=SOFT, width=available)
            self.map_note_key = note_key
        self.metric_items.put('background', 'image', 0, 0, image=self.metric_image, anchor='nw')
        third = tr('Zur FRITZ!Box') if fritz else tr('WLAN-Signal') if wifi else tr('Kabelverbindung')
        if fritz and (not r or not r['valid'] or self.running):
            view['metrics'][2] = ('—', '', tr('Notebook → FRITZ!Box'))
        for j,(k,(num,unit,desc)) in enumerate(zip((tr('Antwortzeit'),tr('Fehlende Antworten'),third),view['metrics'])):
            left=round(j*(width+14)/3)
            self.metric_items.put(('label', j), 'text', left+44, 27, anchor='w', text=k,
                                  fill=SOFT, font=(UI_FONT,-14))
            font = (UI_FONT, -26 if len(num) <= 10 else -21, 'bold')
            value = self.metric_items.put(('value', j), 'text', left+18, 59, anchor='w', text=num,
                                          fill=INK, font=font)
            self.metric_items.put(('unit', j), 'text', self.metrics.bbox(value)[2]+5, 63, anchor='w',
                                  text=unit, fill=SOFT, font=(UI_FONT,-14))
            color = AMBER if view['nodes'][1 if j < 2 else 0] == 'warn' else SOFT
            self.metric_items.put(('description', j), 'text', left+18, 91, anchor='w',
                                  text=fitted(desc, (UI_FONT,-13), width//3-48), fill=color,
                                  font=(UI_FONT,-13))
        line=self.status.get()
        if not self.network_action and r and not line.startswith(tr('Speichern fehlgeschlagen')):
            line=f"{r['label']}  ·  {r['time'][:16].replace('T','  ')}  ·  {tr(MODES.get(r.get('mode'),'Messung'))}"
        elif not self.busy and not r and a.get('ready') and self.start.instate(['!disabled']):
            seconds = ping_seconds(self.count.get())
            if mode == 'download' or (mode == 'quick' and self.quick_download.get()):
                source = tr('Einmalige Serverauswahl') if self.next_servers else tr('Standardserver')
                line = tr('{}  ·  Vergleich mit {} Mbit/s', source, target_text(self.saved_target))
            else:
                seconds += {'iperf': 20, 'fritz': FRITZ_SECONDS}.get(mode, 0)
                line = tr('Geschätzte Dauer · {} Sekunden', seconds)
        text = '  ' + fitted(line, (UI_FONT,-13), width-260)
        if self.info_line.get() != text:
            self.info_line.set(text)

    def cached_art(self, cache, key, factory):
        if not WINDOWS:
            return photo(factory(), self.root)
        if key in cache:
            cache.move_to_end(key)
            return cache[key]
        image = photo(factory(), self.root)
        cache[key] = image
        # Bounded per-window cache; images are never shared across Tcl interpreters.
        if len(cache) > 4:
            cache.popitem(last=False)
        return image

    def lock_options(self, locked):
        if locked:
            self.plan_progress.pack(before=self.map_canvas,fill='x',pady=(0,5))
            self.plan_progress.start(12)
        else:
            self.plan_progress.stop()
            self.plan_progress.pack_forget()
        self.request_map()
        controls = [*self.mode_buttons, self.plan_download, self.quick_options, self.toolsbtn,
                    self.language_picker, self.language_btn, self.target_entry, self.save_target_btn, self.default_servers_btn, self.advanced_btn,
                    self.scanbtn, self.virtual_toggle, self.routes_toggle,
                    self.place, self.mode_picker, self.reload, self.location, self.samples, self.manual_entry,
                    *self.peer_options.winfo_children(), *self.download_options.winfo_children()]
        for widget in controls:
            widget.state(['disabled'] if locked else ['!disabled'])
        if not locked:
            self.language_changed()

    def arrange_cards(self, mode, a, download_requested=False):
        hidden = set()
        kind = a.get('type')
        if not a.get('gateway6'):
            hidden.update(('local_loss6','latency6','jitter6'))
        if not internet6(a):
            hidden.update(('internet_loss6','internet_latency6'))
        if not has_default4(a) and mode != 'legacy':
            hidden.update(('internet_loss','internet_loss2','internet_latency','internet_latency2'))
        if not router4(a)[0] and mode != 'legacy':
            hidden.update(('local_loss','latency','jitter'))
        if kind != 'WLAN':
            hidden.add('signal')
        if kind != 'LAN' or mode == 'legacy':
            hidden.update(('rx_errors','tx_errors'))
        if mode not in (*INTERNET_MODES,'legacy'):
            hidden.update(k for k in self.cards if k.startswith('internet_'))
        if mode not in ('download','legacy') and not download_requested:
            hidden.add('download')
        if mode not in ('iperf','legacy'):
            hidden.add('tcp_down')
            if mode != 'fritz':
                hidden.add('tcp_up')
        i = 0
        for key,(v,n) in self.cards.items():
            if key in hidden:
                v.master.grid_remove()
            else:
                v.master.grid(row=i//3,column=i%3,sticky='nsew',padx=3,pady=3)
                i += 1
        self.card_canvas.yview_moveto(0)

    def mode_changed(self):
        mode = self.mode.get()
        self.quick_options.pack_forget()
        self.download_options.pack_forget()
        self.peer_options.pack_forget()
        if mode == 'quick':
            self.quick_options.pack(side='left', padx=(0,16))
        if mode == 'download' or (mode == 'quick' and self.quick_download.get()):
            self.download_options.pack(side='left')
        elif mode == 'iperf':
            self.peer_options.pack(side='left')
        if self.busy:
            return
        hints = {
            'quick': (tr('Prüft Router, Internet und Downloadgeschwindigkeit.') if self.quick_download.get()
                      else tr('Prüft, ob der Router und das Internet erreichbar sind.')),
            'local':tr('Prüft die Verbindung zum Router. Dauer ungefähr {} Sekunden.', ping_seconds(self.count.get())),
            'ping':tr('Prüft, ob der Router und mehrere Internetziele antworten.'),
            'download':tr('Prüft Router, Internet und Downloadgeschwindigkeit.'),
            'iperf':tr('Router-Ping und lokaler Datentransfer mit einem zweiten Gerät. Dort muss iPerf3 als Server laufen.'),
            'fritz':tr('Misst das Tempo vom Notebook zur FRITZ!Box. Aktiviere vorher den Messpunkt im Heimnetz.')
        }
        if self.current and not self.historical and (self.current.get('mode') != mode or
                (mode == 'quick' and self.current.get('download_requested') != self.quick_download.get())):
            self.clear_plan()
        self.status.set(hints[mode])
        self.selection()
        if self.current is None:
            self.summary.set(tr('Kabel einstecken oder mit dem WLAN verbinden. Adapter neu erkennen, auswählen und den Messort eintragen. Zum Vergleich denselben Test direkt am Router wiederholen.'))

    def update_server_count(self):
        def description(config):
            runs = config['repeat']
            suffix = tr('Durchlauf') if runs == '1' else tr('Durchläufe')
            retry = tr(' · bei Bedarf wiederholen') if config['auto'] else ''
            return tr('{} Server · {} {}{}', len(config['enabled']), runs, suffix, retry)

        self.default_count.set(description(self.server_defaults))
        prefix = tr('Einmalig') if self.next_servers else tr('Standard')
        self.server_count.set(f'{prefix} · {description(self.next_servers or self.server_defaults)}')

    def server_settings(self, defaults=False):
        if self.busy:
            return
        win = tk.Toplevel(self.root)
        win.withdraw()
        title = tr('Bevorzugte Referenzserver') if defaults else tr('Server für den nächsten Download')
        win.title(title)
        win.transient(self.root)
        background = self.root.cget('background')
        win.configure(background=background)
        win.columnconfigure(0, weight=1)
        win.rowconfigure(0, weight=1)
        panel = ttk.Frame(win, padding=14)
        panel.grid(sticky='nsew')
        panel.columnconfigure(0, weight=1)
        # Nur die Serverliste gibt bei kleineren Fenstern Platz ab.
        panel.rowconfigure(2, weight=1, minsize=80)
        ttk.Label(panel, text=title, font=(UI_FONT,-20,'bold'), foreground=INK).grid(row=0, sticky='ew')
        hint = (tr('Diese Auswahl wird als Standard gespeichert.') if defaults else
                tr('Die Auswahl gilt einmalig für den nächsten Download.'))
        ttk.Label(panel, text=hint + tr(' Verwende HTTPS-Links zu Testdateien.'),
                  wraplength=680, foreground=SOFT).grid(row=1, sticky='ew', pady=(4,10))

        frame = ttk.Frame(panel)
        frame.grid(row=2, sticky='nsew')
        canvas = tk.Canvas(frame, background=background, borderwidth=0, highlightthickness=0,
                           width=1, height=230)
        scroll = ttk.Scrollbar(frame, command=canvas.yview)
        scroll.pack(side='right', fill='y')
        canvas.configure(yscrollcommand=scroll.set)
        canvas.pack(side='left', fill='both', expand=True)
        inner = ttk.Frame(canvas)
        item = canvas.create_window((0,0), window=inner, anchor='nw')
        inner.bind('<Configure>', lambda e: canvas.configure(scrollregion=canvas.bbox('all')))
        url_labels = []

        def resize(event):
            canvas.itemconfigure(item, width=event.width)
            for label in url_labels:
                label.configure(wraplength=max(100, event.width-52))

        def wheel(event):
            if str(event.widget).startswith(str(frame)):
                canvas.yview_scroll(-1 if event.num == 4 or event.delta > 0 else 1, 'units')
                return 'break'

        canvas.bind('<Configure>', resize)
        for event in ('<Button-4>', '<Button-5>', '<MouseWheel>'):
            win.bind(event, wheel)

        config = self.server_defaults if defaults else self.next_servers or self.server_defaults
        defs = list(config['servers'])
        selected = {url: tk.BooleanVar(win, value=url in config['enabled']) for _,url in defs}
        rep = tk.StringVar(win, value=config['repeat'])
        auto = tk.BooleanVar(win, value=config['auto'])
        count = tk.StringVar(win)

        def update_count():
            count.set(tr('{} von {} ausgewählt', sum(v.get() for v in selected.values()), len(defs)))

        def select_all(value):
            for var in selected.values():
                var.set(value)
            update_count()

        def render():
            for child in inner.winfo_children():
                child.destroy()
            url_labels.clear()
            for name, url in defs:
                row = ttk.Frame(inner)
                row.pack(fill='x', pady=(5,2))
                if (name,url) not in SERVERS:
                    ttk.Button(row, text=tr('Entfernen'), command=lambda u=url: remove(u)).pack(side='right')
                ttk.Checkbutton(row, text=name, variable=selected[url],
                                command=update_count).pack(side='left')
                label = ttk.Label(inner, text=url, foreground='#475467',
                                  wraplength=max(100, canvas.winfo_width()-52))
                label.pack(anchor='w', padx=24, pady=(0,5))
                url_labels.append(label)
            update_count()

        def remove(url):
            defs[:] = [(n,u) for n,u in defs if u != url]
            selected.pop(url, None)
            render()

        def add():
            url = simpledialog.askstring(tr('Eigener Server'),tr('HTTPS-URL einer Testdatei (max. 100 MiB empfohlen):'),parent=win)
            if not url:
                return
            url = url.strip()
            if not valid_url(url) or url in selected:
                messagebox.showwarning('URL',tr('Ungültige oder bereits vorhandene HTTPS-URL.'),parent=win)
                return
            name = simpledialog.askstring('Name',tr('Bezeichnung:'),initialvalue=urlsplit(url).hostname,parent=win)
            if not name or not name.strip():
                return
            defs.append((name.strip(),url))
            selected[url] = tk.BooleanVar(win, value=True)
            render()
            inner.update_idletasks()
            canvas.yview_moveto(1)

        def save():
            enabled = [url for _,url in defs if selected[url].get()]
            if not enabled:
                messagebox.showwarning(tr('Referenzserver'), tr('Wähle mindestens einen Server aus.'), parent=win)
                return
            selection = {'servers':defs, 'enabled':enabled, 'repeat':rep.get(), 'auto':auto.get()}
            if defaults:
                try:
                    save_config(CONFIG, selection)
                except OSError as exc:
                    messagebox.showerror(tr('Speichern fehlgeschlagen'),str(exc),parent=win)
                    return
                self.server_defaults = selection
            else:
                self.next_servers = selection
            self.update_server_count()
            win.destroy()

        def use_defaults():
            self.next_servers = None
            self.update_server_count()
            win.destroy()

        actions = ttk.Frame(panel)
        actions.grid(row=3, sticky='ew', pady=(10,8))
        ttk.Button(actions,text=tr('Eigene URL hinzufügen'),style='Action.TButton',command=add).pack(side='left')
        ttk.Button(actions,text=tr('Alle auswählen'),style='Action.TButton',command=lambda: select_all(True)).pack(side='left',padx=5)
        ttk.Button(actions,text=tr('Auswahl aufheben'),style='Action.TButton',command=lambda: select_all(False)).pack(side='left')
        opts = ttk.Frame(panel)
        opts.grid(row=4, sticky='ew')
        ttk.Label(opts,text=tr('Durchläufe')).pack(side='left')
        ttk.Combobox(opts,textvariable=rep,values=['1','2','3'],width=4,state='readonly').pack(side='left',padx=(6,14))
        ttk.Checkbutton(opts,text=tr('Auffällige oder fehlgeschlagene Tests einmal wiederholen'),
                        variable=auto).pack(side='left')
        ttk.Separator(panel).grid(row=5, sticky='ew', pady=12)
        footer = ttk.Frame(panel)
        footer.grid(row=6, sticky='ew')
        ttk.Button(footer, text=tr('Standard speichern') if defaults else tr('Übernehmen'),
                   style='Main.TButton', command=save).pack(side='right')
        ttk.Button(footer, text=tr('Abbrechen'), style='Action.TButton', command=win.destroy).pack(side='right',padx=8)
        if not defaults and self.next_servers:
            ttk.Button(footer, text=tr('Standard verwenden'), style='Quiet.TButton', command=use_defaults).pack(side='right')
        ttk.Label(footer,textvariable=count).pack(side='left')
        win.bind('<Escape>', lambda e: win.destroy())
        win.bind('<Control-s>', lambda e: save())
        render()
        win.update_idletasks()
        min_width = panel.winfo_reqwidth()
        min_height = panel.winfo_reqheight() - canvas.winfo_reqheight() + 80
        win.minsize(min_width, min_height)
        win.geometry(f'{max(760,min_width)}x{max(510,min_height)}')
        win.deiconify()
        win.grab_set()

    def show_servers(self,rows,legacy=False):
        self.server_rows=rows; self.server_tree.delete(*self.server_tree.get_children())
        stats=summarize_servers(rows)
        self.server_summary.set(tr('Ältere Messung: nur Hetzner-Gesamtwert vorhanden.') if legacy else tr('Keine Servermessung') if not rows else tr('Gültig: {}/{} · Median: {} · Min.: {} · Beste Referenz: {} · Einzelspitze: {}', stats['valid'], stats['total'], num(stats['median'],' Mbit/s'), num(stats['min'],' Mbit/s'), num(stats['best'],' Mbit/s'), num(stats['peak'],' Mbit/s')))
        if stats.get('skipped',0) or stats.get('failed',0):
            self.server_summary.set(self.server_summary.get()+' · '+tr('{} übersprungen · {} ohne gültigen Download',stats.get('skipped',0),stats.get('failed',0)))
        for r in rows:
            p=reference_ping(r)
            self.server_tree.insert('','end',values=(r['name'],tr('Gesamt'),num(p['avg'],' ms'),num(p['loss'],' %'),num(p['https'],' ms'),num(r['median'],' Mbit/s'),'—',r['note']+(tr(' · IP-Wechsel: Ping einzeln prüfen') if p['mixed'] else '')),tags=(r['status'],))
            for i,a in enumerate(r['attempts'],1):
                p=a.get('ping') or {}
                note = saved_note(a['note'])
                if a.get('ping_preflight',{}).get('status') in ('unanswered','unavailable'):
                    note += tr(' · Ping nach Vorprüfung übersprungen')
                self.server_tree.insert('','end',values=('   ↳ '+a.get('remote_ip',''),i,num(p.get('avg'),' ms'),num(p.get('loss'),' %'),num(a.get('https_ms'),' ms'),num(a['mbps'],' Mbit/s'),num(a['bytes']/1e6,' MB'),note),tags=('OFFEN' if a['mbps'] is None else 'INFO',))
        self.request_plots()

    def request_plots(self, *_):
        if self.pending_plots is None and self.pages.select() == str(self.details):
            self.pending_plots = self.root.after_idle(self.paint_plots)

    def paint_plots(self):
        self.pending_plots = None
        if self.pages.select() != str(self.details):
            return
        if self.canvas.winfo_ismapped():
            self.draw()
        elif self.server_canvas.winfo_ismapped():
            self.draw_servers()

    def draw_servers(self):
        c = self.server_canvas
        rows = self.server_rows
        w = max(c.winfo_width(), 300)
        key = (w, tuple((r['name'], r['median'], r['status']) for r in rows))
        if key == self.server_plot_key:
            return
        self.server_plot_key = key
        c.delete('all')
        if not rows:
            return
        left=min(220,w*.35); right=max(left+20,w-100)
        vmax=max([1]+[r['median'] for r in rows if r['median'] is not None])
        height = max(100, 30*len(rows)+20)
        if int(c.cget('height')) != height:
            c.configure(height=height)
        for i,r in enumerate(rows):
            y=15+i*30; c.create_text(5,y,anchor='w',text=r['name'][:29]); v=r['median']; color=COLORS[r['status']]
            if v is None:c.create_text(left,y,anchor='w',text=tr('Nicht verfügbar'),fill=color);continue
            c.create_rectangle(left,y-8,right,y+8,fill='#edf0f4',outline=''); c.create_rectangle(left,y-8,left+(right-left)*v/vmax,y+8,fill=color,outline=''); c.create_text(right+5,y,anchor='w',text=num(v,' Mbit/s'),fill=color)

    def show_tools(self, packages=TOOLS, for_test=False):
        if self.busy or self.tools_dialog:
            return False
        if WINDOWS:
            packages = [pkg for pkg in packages if pkg in WINDOWS_TOOLS]
        dialog = self.tools_dialog = ToolDialog(self.root, packages, for_test)
        self.root.wait_window(dialog.win)
        self.tools_dialog = None
        self.update_tool_count()
        if dialog.installed and not for_test:
            self.scan()
        return dialog.proceed

    def update_tool_count(self):
        missing = missing_tools(WINDOWS_TOOLS if WINDOWS else TOOLS)
        self.toolsbtn.configure(text=tr('Werkzeuge ({})', len(missing)) if missing else tr('Werkzeuge'))
        return missing

    def check_startup_tools(self):
        if set(self.update_tool_count()).intersection(BASE_TOOLS):
            self.show_tools(BASE_TOOLS)

    def filter_adapters(self, refresh=True):
        visible = [dev for dev, item in self.items.items()
                   if self.show_virtual.get() or item['type'] in ('LAN','WLAN')]
        selected = self.tree.selection()
        if selected and selected[0] not in visible:
            self.tree.selection_remove(*selected)
        self.tree.set_children('', *visible)
        self.tree.configure(height=max(2, min(len(visible), 4)))
        if self.tree.selection():
            self.tree.see(self.tree.selection()[0])
        if refresh:
            self.selection()

    def begin_adapter_query(self, action, context=None):
        self.network_action = action
        self.network_context = context
        self.network_cancel = threading.Event()
        self.lock_options(True)
        self.start.state(['disabled'])
        self.go.state(['disabled'])
        self.history_selection()
        self.status.set(tr('Netzwerkadapter werden erkannt …' if action == 'scan' else
                           'Verbindung vor der Messung prüfen …'))
        threading.Thread(target=adapter_snapshot_worker, args=(self.q, self.network_cancel),
                         daemon=True).start()

    def finish_adapter_query(self, result):
        action, context, cancel = self.network_action, self.network_context, self.network_cancel
        self.network_action = self.network_context = self.network_cancel = None
        if self.closing:
            self.plan_progress.stop()
            self.root.destroy()
            return False
        self.lock_options(False)
        self.history_selection()
        items, error, cancelled = result
        if cancelled or (cancel and cancel.is_set()):
            self.mode_changed()
            self.status.set(tr('Adapterabfrage abgebrochen.'))
        elif action == 'scan':
            self.apply_adapter_snapshot(items or [], error)
        elif action == 'launch':
            dev, old, mode, quick_download, missing = context
            self.mode_changed()
            if error is not None:
                self.apply_adapter_snapshot([], error)
                messagebox.showwarning('Adapter', tr('Nicht mehr verbunden. Bitte erneut auswählen.'), parent=self.root)
            else:
                self.launch_with_snapshot(items, dev, old, mode, quick_download, missing)
        return True

    def scan(self):
        if self.busy or self.tools_dialog:
            return
        if self.current:
            self.clear_plan()
        if WINDOWS:
            self.begin_adapter_query('scan')
            return
        try:
            items = adapters()
        except RuntimeError as exc:
            self.apply_adapter_snapshot([], str(exc))
            return
        self.apply_adapter_snapshot(items)

    def apply_adapter_snapshot(self, items, error=None):
        previous = self.tree.selection()
        # Auch die eingeklappten Zeilen gehören zum bisherigen Adapterbestand.
        self.tree.delete(*self.items)
        self.items = {}
        if error is not None:
            self.selection()
            self.status.set(error)
            return
        for a in items:
            dev = a['dev']
            self.items[dev] = a
            values = (adapter_name(a['type']), adapter_display(a), a['ssid'] or '—', ', '.join(a['ips']) or '—',
                      router4(a)[0] or '—', tr(a.get('status','Bereit' if a['ready'] else 'Nicht verbunden')))
            self.tree.insert('', 'end', iid=dev, values=values, tags=('ready' if a['ready'] else 'off',))
        physical = [x for x in items if x['type'] in ('LAN','WLAN')]
        if items and not physical:
            self.show_virtual.set(True)
        self.filter_adapters(refresh=False)
        visible = self.tree.get_children()
        ready = [self.items[key] for key in visible if self.items[key]['ready']]
        if previous and previous[0] in visible:
            self.tree.selection_set(previous[0])
        elif ready:
            candidates = [a for a in ready if a['type'] in ('LAN','WLAN')] or ready
            preferred = next((a for a in candidates if has_default4(a) or internet6(a)), candidates[0])
            self.tree.selection_set(preferred['dev'])
        if self.tree.selection():
            self.tree.see(self.tree.selection()[0])
        self.mode_changed()
        if not items:
            self.status.set(tr('Keine Netzwerkadapter gefunden. Anschluss und Treiber prüfen.'))

    def selection(self,event=None):
        sel=self.tree.selection()
        locked_dev = self.testdev if self.running else (
            self.network_context[0] if self.network_action == 'launch' else None)
        if locked_dev and sel != (locked_dev,):
            self.tree.selection_set(locked_dev); return
        a=self.items.get(sel[0]) if sel else None
        if self.busy:
            return
        key = connection_key(a) if a else None
        if key != self.manual_key:
            if self.manual_key and self.manual_key[0] in self.items:
                previous = self.manual_key[0]
                self.tree.set(previous,'gw',router4(self.items[previous])[0] or '—')
            self.manual_key = key
            self.manual.set('')
        self.manual_entry.configure(state='normal' if a and a.get('network4') and a['ready'] else 'disabled')
        if a and self.manual.get().strip():
            a = dict(a, manual_gateway=self.manual.get().strip())
        if self.current and (key!=self.plan_adapter or (event is not None and getattr(event,'widget',None) is self.manual_entry)):
            self.clear_plan()
        self.plan_adapter=key
        self.request_map()
        self.selected.set(adapter_hint(a))
        if a:
            self.tree.set(a['dev'], 'gw', router4(a)[0] or '—')
        mode = self.mode.get()
        if self.current is None:
            self.arrange_cards(mode, a or {}, mode == 'quick' and self.quick_download.get())
        can_test = bool(a and (a['ready'] or mode == 'quick'))
        if can_test and mode in ('download','ping'):
            can_test = has_default4(a) or internet6(a)
            if not can_test:
                self.selected.set(tr('Keine nutzbare Standardroute für Internettests. „Nur Heimnetz“ bleibt verfügbar.'))
        if can_test and mode == 'iperf' and not a['source']:
            self.selected.set(tr('iPerf3 benötigt eine IPv4-Adresse. „Nur Heimnetz“ bleibt verfügbar.'))
            can_test = False
        if can_test and mode == 'fritz':
            try:
                target = fritz_target(a)
                self.status.set(tr('Ziel {} · Aktiviere vor dem Test den Messpunkt im Heimnetz der FRITZ!Box.', target))
            except ValueError as exc:
                self.selected.set(str(exc))
                can_test = False
        if can_test and mode == 'local':
            if not router4(a)[0] and not a.get('gateway6'):
                self.status.set(tr('Router noch nicht gefunden. Der Test prüft trotzdem die lokale Verbindung.'))
            else:
                self.status.set(tr('Nur zum Router · {} Pings je Ziel · etwa {} Sekunden. Kein Internettest.', self.count.get(), ping_seconds(self.count.get())))
        if self.show_routes.get() or not can_test:
            self.route_note.pack(before=self.mode_row, fill='x', pady=(3,0))
        else:
            self.route_note.pack_forget()
        self.start.configure(state='normal' if can_test else 'disabled')

    def launch(self):
        if self.busy or self.tools_dialog:return
        sel=self.tree.selection()
        if not sel:return
        dev=sel[0]; old=self.items[dev]
        mode = self.mode.get()
        quick_download = mode == 'quick' and self.quick_download.get()
        needed = test_tools(dict(old,manual_gateway=self.manual.get().strip()), mode, quick_download)
        missing = missing_tools(needed)
        if missing and not self.show_tools(needed, for_test=True):
            return
        if WINDOWS:
            self.begin_adapter_query('launch', (dev, old, mode, quick_download, missing))
            return
        try:
            items = adapters()
        except RuntimeError:
            self.scan(); messagebox.showwarning('Adapter',tr('Nicht mehr verbunden. Bitte erneut auswählen.')); return
        self.launch_with_snapshot(items, dev, old, mode, quick_download, missing)

    def launch_with_snapshot(self, items, dev, old, mode, quick_download, missing):
        a = next((x for x in items if x['dev'] == dev and (x['ready'] or mode == 'quick')), None)
        if a is None:
            if WINDOWS:
                if self.current:
                    self.clear_plan()
                self.apply_adapter_snapshot(items)
            else:
                self.scan()
            messagebox.showwarning('Adapter',tr('Nicht mehr verbunden. Bitte erneut auswählen.')); return
        if 'iw' in missing and not old.get('bssid') and not old.get('ssid'):
            # Erst mit iw werden die WLAN-Kennungen sichtbar.
            old=dict(old,ssid=a.get('ssid'),bssid=a.get('bssid'))
            self.items[dev]=old
            self.tree.set(dev,'ssid',a.get('ssid') or '—')
        if connection_key(a)!=connection_key(old):
            if WINDOWS:
                if self.current:
                    self.clear_plan()
                self.apply_adapter_snapshot(items)
            else:
                self.scan()
            messagebox.showwarning('Adapter',tr('Verbindung geändert. Bitte erneut auswählen.')); return
        if self.manual.get().strip():
            try:
                a = dict(a, manual_gateway=local_ipv4(a,self.manual.get().strip()))
            except (ValueError, KeyError):
                messagebox.showwarning(tr('Router-IPv4'), tr('Eine andere Geräteadresse im selben IPv4-Netz eintragen oder das Feld für die automatische Auswahl leeren.'))
                return
        wants_download = mode == 'download' or quick_download
        can_download = a['ready'] and (has_default4(a) or internet6(a))
        peer = self.peer.get().strip() if mode == 'iperf' else ''
        if mode == 'iperf' and not peer:
            messagebox.showwarning(tr('Gegenstelle'),tr('IPv4-Adresse der iPerf3-Gegenstelle eingeben.'))
            return
        target_mbps = self.saved_target
        if peer:
            try:
                ip=ipaddress.IPv4Address(peer)
                if ip.is_loopback or ip.is_multicast or ip.is_unspecified or str(ip) in a['ips'] or str(ip)=='255.255.255.255':raise ValueError()
            except ValueError:messagebox.showerror(tr('Gegenstelle'),tr('Gültige IPv4-Adresse eines anderen Geräts eingeben.')); return
        config = self.next_servers or self.server_defaults
        servers = []
        if wants_download and can_download:
            servers = [(name,url) for name,url in config['servers'] if url in config['enabled']]
        repeat = int(config['repeat'])
        auto = config['auto']
        count = int(self.count.get())
        label = self.label.get().strip() or a['ssid'] or adapter_display(a)
        if wants_download and can_download and not servers:
            self.server_settings()
            return
        budget=len(servers)*(repeat+int(auto))*100
        if servers and not messagebox.askokcancel(tr('Download messen'),
                tr('Download über IPv{}. Die Downloads können bis zu etwa {} MiB Nutzdaten übertragen, bei eigenen URLs oder älterem curl ggf. mehr. Fortfahren?', 4 if has_default4(a) else 6, budget)):
            return
        if peer and not messagebox.askokcancel(tr('Lokaler Durchsatz'),
                tr('iPerf3 überträgt für je 10 Sekunden Daten von und zu {}. Nur mit eigener Gegenstelle testen. Fortfahren?', peer)):
            return
        if mode == 'fritz':
            try:
                target = fritz_target(a)
            except ValueError as exc:
                messagebox.showinfo(tr('FRITZ!Box auswählen'), str(exc))
                return
            if not messagebox.askokcancel(tr('FRITZ!Box messen'),
                    tr('Ist {} deine FRITZ!Box? Nach der Verbindungsprüfung sendet das Notebook {} Sekunden lang Testdaten über {} an diese Adresse.\n\n', target, FRITZ_SECONDS, adapter_name(a["type"])) + tr(FRITZ_SETUP)):
                return
        self.historical=False
        self.lock_options(True)
        self.arrange_cards(mode, a, wants_download)
        self.running = True
        if WINDOWS:
            self.explain_button.state(['disabled'])
        self.cancel_event = threading.Event()
        self.testdev = dev
        self.current = None
        self.current_path = None
        self.history_selection()
        self.start.configure(state='disabled')
        self.result_title.set(tr('Messung: {} · {} · {}', label, adapter_display(a), a['source']))
        self.summary.set('')
        self.status.set(tr('Messung läuft …'))
        self.show_servers([])
        self.nb.select(self.dash)
        self.raw.configure(state='normal'); self.raw.delete('1.0','end'); self.raw.configure(state='disabled')
        for key in self.cards:self.set_value(key,{'value':'—','status':'OFFEN','note':tr('Messung läuft')})
        event=self.cancel_event
        def worker():
            token=CANCEL.set(event)
            try:
                report=measure(a,label,count,peer,servers,repeat,auto,self.q.put,mode=mode,
                               target_mbps=target_mbps,quick_download=quick_download)
                check_cancel()
                self.q.put(('done',report))
            except MeasurementCancelled:
                self.q.put(('cancelled',None))
            except Exception as e:
                self.q.put(('cancelled',None) if event.is_set() else ('error',str(e)))
            finally:
                CANCEL.reset(token)
        threading.Thread(target=worker,daemon=True).start()

    def stop_measurement(self):
        if self.network_cancel is not None:
            self.network_cancel.set()
            self.status.set(tr('Adapterabfrage wird gestoppt …'))
            return
        if not self.running or self.cancel_event is None: return
        self.cancel_event.set()
        self.status.set(tr('Messung wird gestoppt …'))

    def close(self):
        if self.tools_dialog:
            self.tools_dialog.win.lift()
            return
        if self.busy:
            self.closing=True
            self.stop_measurement()
        else:
            self.root.destroy()

    def set_value(self,k,r):
        v,n=self.cards[k]; value=r['value']; v.configure(text=value,fg=COLORS.get(r['status'],COLORS['OFFEN']),font=('TkDefaultFont',13 if len(value)>19 else 20,'bold')); n.configure(text=r.get('note',''))

    def show(self,r,path=None):
        if WINDOWS:
            self.explain_button.state(['!disabled'])
        self.request_map()
        self.arrange_cards(r.get('mode','legacy'), r['adapter'], r.get('download_requested',False))
        r=enrich_report(r); self.current=r; self.current_path=path; a=r['adapter']; self.result_title.set(f"{tr(MODES.get(r.get('mode'),'Messung'))} · {r['label']} · {adapter_display(a)} · {adapter_name(a['type'])} · {a['source'] or tr('ohne IPv4')} · {r['time'][:19]}"+(tr(' · UNGÜLTIG') if not r['valid'] else ''))
        values = display_values(r)
        for k in self.cards:
            self.set_value(k, values.get(k, {'value':'—','status':'OFFEN'}))
        raw = r.get('raw')
        if not isinstance(raw, dict) or not all(isinstance(v, str) for v in raw.values()):
            raw = {tr('Hinweis'): tr('Rohdaten fehlen oder sind ungültig.')}
        self.summary.set(display_summary(r)); self.raw.configure(state='normal'); self.raw.delete('1.0','end'); self.raw.insert('1.0','\n\n'.join(k+'\n'+v for k,v in raw.items())); self.raw.configure(state='disabled'); self.show_servers(r.get('servers',[]),legacy='servers' not in r and r.get('app_version') not in MULTI_SERVER_VERSIONS);
        if not r['valid']: self.server_summary.set(tr('UNGÜLTIGE MESSUNG – Adapterverbindung geändert. ')+self.server_summary.get())

    def poll(self):
        try:
            while True:
                kind,x=self.q.get_nowait()
                stopping=self.cancel_event is not None and self.cancel_event.is_set()
                if kind in ('status','value','servers') and stopping: continue
                if kind=='adapter_snapshot':
                    if not self.finish_adapter_query(x):
                        return
                elif kind=='status': self.status.set(x)
                elif kind=='value': self.set_value(*x)
                elif kind=='servers': self.show_servers(x)
                elif kind in ('done','error','cancelled'):
                    self.running=False; self.testdev=None; self.cancel_event=None
                    self.lock_options(False)
                    self.selection()
                    self.history_selection()
                    if self.closing:
                        self.root.destroy(); return
                    if stopping or kind=='cancelled':
                        self.current=None; self.current_path=None
                        self.result_title.set(tr('Messung abgebrochen – nicht gespeichert'))
                        self.summary.set(tr('Unvollständige Messung verworfen. Neue Messung kann gestartet werden.'))
                        self.status.set(tr('Messung gestoppt. Frühere Messungen bleiben erhalten.'))
                        for k in self.cards: self.set_value(k,{'value':'—','status':'OFFEN','note':tr('Abgebrochen')})
                        self.show_servers([])
                        self.raw.configure(state='normal'); self.raw.delete('1.0','end'); self.raw.configure(state='disabled')
                        continue
                    if kind=='error':
                        self.status.set(tr('Messfehler: ')+x); self.result_title.set(tr('Messung fehlgeschlagen – nicht gespeichert'))
                        for k in self.cards: self.set_value(k,{'value':'—','status':'OFFEN','note':tr('Messfehler')})
                        self.show_servers([])
                        messagebox.showerror(tr('Messfehler'),x);continue
                    if self.next_servers and 'servers' in x:
                        self.next_servers = None
                        self.update_server_count()
                    self.show(x)
                    try:
                        STORE.mkdir(parents=True,exist_ok=True); p=STORE/(dt.datetime.now().strftime('%Y%m%d-%H%M%S-%f')+'-v2.json'); p.write_text(json.dumps(x,ensure_ascii=False,indent=2),encoding='utf-8'); self.current_path=str(p); self.status.set(tr('Gespeichert · ')+tr(MODES.get(x.get('mode'),'Messung'))+' · '+x['time'][:19]); self.load_history()
                    except OSError as e:self.status.set(tr('Speichern fehlgeschlagen: ')+str(e))
                    if WINDOWS and self.pages.select() == str(self.dash):
                        self.open_advice()
        except queue.Empty:pass
        self.root.after(100,self.poll)

    def draw(self):
        c = self.canvas
        w, h = max(c.winfo_width(), 100), max(c.winfo_height(), 100)
        pings = self.current.get('pings') if self.current else None
        key = (w, h)
        if key == self.ping_plot_key and pings is self.plotted_pings:
            return
        self.ping_plot_key, self.plotted_pings = key, pings
        ps = pings or {}
        c.delete('all')
        if not ps:c.configure(scrollregion=(0,0,w,h));c.create_text(w/2,h/2,text=tr('Noch keine Ping-Messung'));return
        c.create_text(12,10,anchor='nw',text=tr('Ping-Zeit in ms · Rot = keine Antwort'),font=('TkDefaultFont',11,'bold'))
        height=max(82,(h-35)/len(ps))
        c.configure(scrollregion=(0,0,w,35+height*len(ps)))
        for i,(name,p) in enumerate(ps.items()):
            y=30+i*height; top=y+20; bottom=y+height-8; left=55; right=max(left+10,w-15); s=p['samples']; vmax=max([1]+[v for v in s if v is not None]); c.create_text(10,y,anchor='nw',text=tr('{} · Ø {} · {:.1f} % Verlust', {'Router':'Router IPv4','Internet':'1.1.1.1','Internet 2':'8.8.8.8','Internet IPv6':INTERNET6}.get(name,name), num(p.get('avg'),' ms'), p['loss'])); c.create_text(left-6,top,anchor='e',text=f'{vmax:.0f}'); c.create_line(left,top,left,bottom,right,bottom,fill='#98a2b3'); prev=None
            for j,v in enumerate(s):
                x=left+(right-left)*j/max(1,len(s)-1)
                if v is None:c.create_line(x,bottom-7,x,bottom,fill='#b42318',width=2);prev=None;continue
                yy=bottom-(bottom-top)*v/vmax
                if prev:c.create_line(*prev,x,yy,fill='#2459a6',width=2)
                else:c.create_oval(x-2,yy-2,x+2,yy+2,fill='#2459a6',outline='')
                prev=(x,yy)

    def load_history(self):
        previous=set(self.hist.selection())
        self.hist.delete(*self.hist.get_children()); self.history={}
        for p in sorted(STORE.glob('*-v2.json'),reverse=True):
            try:
                r=read_measurement(p); a=r['adapter']; vals=r['values']; key=str(p)
                if r.get('version')!=2 or not isinstance(vals,dict): continue
                enrich_report(r)
                self.hist.insert('','end',iid=key,values=(r['label']+(tr(' [ungültig]') if not r['valid'] else '')+(tr(' [Altwert]') if r.get('app_version') not in MULTI_SERVER_VERSIONS else ''),adapter_display(a),tr(MODES.get(r.get('mode'),'Frühere Version')),*(vals.get(k,{}).get('value','—') for k in ('tcp_up','local_loss','local_loss6','internet_loss','internet_loss2','internet_loss6','latency','latency6','internet_latency','internet_latency2','link','signal','download')),r['time'][:19]))
                self.history[key]=r
            except (OSError,ValueError,KeyError,TypeError,AttributeError):continue
        self.hist.selection_set([k for k in self.history if k in previous]); self.history_selection()

    def history_selection(self,event=None):
        n=len(self.hist.selection())
        self.history_status.set(tr('{} von {} ausgewählt · Strg + Klick: einzeln · Umschalt + Klick: Bereich · Messort doppelklicken / F2: ändern · Entf: löschen', n, len(self.history)))
        self.openbtn.configure(state='normal' if n==1 and not self.busy else 'disabled')
        self.renamebtn.configure(state='normal' if n==1 and not self.busy else 'disabled')
        self.comparebtn.configure(state='normal' if n>=2 else 'disabled')
        self.deletebtn.configure(state='normal' if n and not self.busy else 'disabled')

    def history_double_click(self,event):
        if self.hist.identify_region(event.x,event.y) != 'cell': return 'break'
        key=self.hist.identify_row(event.y)
        if key not in self.history: return 'break'
        self.hist.selection_set(key); self.hist.focus(key)
        if self.hist.identify_column(event.x)=='#1':
            self.rename_history()
        else:
            self.open_history()
        return 'break'

    def ask_measurement_label(self, old):
        previous_focus = self.root.focus_get()
        win = tk.Toplevel(self.root)
        win.withdraw()
        win.title(tr('Messort ändern'))
        win.transient(self.root)
        win.configure(background=WASH)
        win.resizable(False, False)

        header = tk.Frame(win, bg=PAPER, padx=20, pady=14)
        header.pack(fill='x')
        tk.Label(header, image=self.art['logo'], bg=PAPER).pack(side='left')
        tk.Label(header, text=tr('Messort ändern'), bg=PAPER, fg=INK,
                 font=(UI_FONT,-19,'bold')).pack(side='left', padx=(10,0))
        tk.Frame(win, height=1, bg=EDGE).pack(fill='x')

        body = ttk.Frame(win, padding=(22,16,22,18))
        body.pack(fill='both', expand=True)
        ttk.Label(body, text=tr('Name oder kurze Notiz'), foreground=SOFT,
                  font=(UI_FONT,-14)).pack(anchor='w', pady=(0,6))
        entry = ttk.Entry(body, style='Rename.TEntry', width=40, font=(UI_FONT,-16))
        entry.insert(0, old)
        entry.selection_range(0, 'end')
        entry.pack(fill='x')
        feedback = ttk.Label(body, foreground=AMBER, font=(UI_FONT,-13))

        result = None

        def accept(event=None):
            nonlocal result
            label = entry.get().strip()
            if not label or any(ord(char) < 32 for char in label):
                feedback.configure(text=tr('Gib einen Namen in einer Zeile ein.'))
                feedback.pack(before=actions, anchor='w', pady=(6,0))
                entry.focus_set()
            else:
                result = label
                win.destroy()
            return 'break'

        def cancel(event=None):
            win.destroy()
            return 'break'

        actions = ttk.Frame(body)
        actions.pack(fill='x', pady=(16,0))
        cancel_button = ttk.Button(actions, text=tr('Abbrechen'), style='Action.TButton', command=cancel)
        save_button = self.icon_button(actions, tr('Speichern'), 'check', accept, style='Main')
        save_button.pack(side='right')
        cancel_button.pack(side='right', padx=(0,8))
        for sequence in ('<Return>', '<KP_Enter>'):
            entry.bind(sequence, accept)
            save_button.bind(sequence, accept)
            cancel_button.bind(sequence, cancel)
        win.bind('<Escape>', cancel)
        win.protocol('WM_DELETE_WINDOW', cancel)

        win.update_idletasks()
        x = self.root.winfo_rootx() + (self.root.winfo_width() - win.winfo_reqwidth()) // 2
        y = self.root.winfo_rooty() + (self.root.winfo_height() - win.winfo_reqheight()) // 2
        win.geometry(f'+{max(0,x)}+{max(0,y)}')
        win.deiconify()
        win.wait_visibility()
        win.grab_set()
        entry.focus_set()
        win.wait_window()
        if previous_focus is not None and previous_focus.winfo_exists():
            previous_focus.focus_set()
        return result

    def rename_history(self,event=None):
        if self.busy: return 'break'
        selected=self.hist.selection()
        if len(selected)!=1 or selected[0] not in self.history: return 'break'
        key=selected[0]; old=self.history[key]['label']
        label=self.ask_measurement_label(old)
        if label is None or label==old: return 'break'
        try:
            r=save_measurement_label(Path(key),label,old)
        except (OSError,ValueError,TypeError) as e:
            messagebox.showerror(tr('Messort konnte nicht gespeichert werden'),str(e),parent=self.root)
            return 'break'
        self.history[key]=r
        self.hist.set(key,'label',label+(tr(' [ungültig]') if not r['valid'] else '')+(tr(' [Altwert]') if r.get('app_version') not in MULTI_SERVER_VERSIONS else ''))
        if self.current_path==key:
            self.show(r,key)
        self.status.set(tr('Messort gespeichert: ')+label)
        return 'break'

    def open_history(self,event=None):
        sel=self.hist.selection()
        if event is not None and not self.hist.identify_row(event.y): return
        if not self.busy and len(sel)==1 and sel[0] in self.history:
            self.historical=True
            self.show(self.history[sel[0]],sel[0])
            if WINDOWS:
                self.open_advice()
            else:
                self.nb.select(self.dash)

    def delete_history(self,event=None):
        if self.busy: return
        keys=[k for k in self.hist.selection() if k in self.history]
        if not keys: return
        if not messagebox.askyesno(tr('Messungen löschen'),tr('{} ausgewählte Messung(en) dauerhaft löschen?\n\nDie zugehörigen JSON-Dateien werden entfernt. Andere Messungen und exportierte Kopien bleiben unverändert.', len(keys)),icon='warning',parent=self.root):return
        deleted=[]; errors=[]
        for k in keys:
            p=Path(k)
            try:
                if p.parent!=STORE or not p.name.endswith('-v2.json') or p.is_symlink(): raise OSError(tr('Kein regulärer Messdateipfad'))
                p.unlink(missing_ok=True); deleted.append(k)
            except OSError as e: errors.append(f'{p.name}: {e}')
        if self.current_path in deleted:
            if WINDOWS:
                self.explain_button.state(['disabled'])
            self.historical=False
            self.current=None; self.current_path=None; self.result_title.set(tr('Keine Messung geöffnet')); self.summary.set('')
            for k in self.cards: self.set_value(k,{'value':'—','status':'OFFEN','note':tr('Nicht gemessen')})
            self.raw.configure(state='normal'); self.raw.delete('1.0','end'); self.raw.configure(state='disabled'); self.show_servers([])
        self.load_history(); self.status.set(tr('{} Messung(en) gelöscht.', len(deleted)))
        if errors: messagebox.showerror(tr('Löschen teilweise fehlgeschlagen'),'\n'.join(errors),parent=self.root)

    def compare_history(self):
        keys=set(self.hist.selection()); reports=[self.history[k] for k in self.hist.get_children() if k in keys and k in self.history]
        if len(reports)<2: return
        Comparison(self.root,reports)

    def export(self):
        if not self.current:messagebox.showinfo('Export',tr('Keine Messung vorhanden.'));return
        p=filedialog.asksaveasfilename(defaultextension='.json',filetypes=[('JSON','*.json')])
        if p:
            try:Path(p).write_text(json.dumps(self.current,ensure_ascii=False,indent=2),encoding='utf-8')
            except OSError as e:messagebox.showerror('Export',str(e))



# Zahlen für Diagramme aus dem unveränderten v2-Speicherformat lesen.
def comparison_number(report,key):
    if not report.get('valid'): return None
    if key in ('rx_link','tx_link'):
        text=report.get('values',{}).get('link',{}).get('value','')
        direction=key.split('_')[0]
        m=re.search(r'\b'+direction+r'\s+([\d.]+)\s*([MG])bit/s',text,re.I)
        if not m and report.get('adapter',{}).get('type')!='WLAN':
            m=re.fullmatch(r'\s*([\d.]+)\s*([MG])bit/s\s*',text,re.I)
        if not m:return None
        return float(m[1])*(1000 if m[2].upper()=='G' else 1)
    row=report.get('values',{}).get(key,{})
    if row.get('status')=='OFFEN': return None
    m=re.match(r'^\s*(-?\d+(?:[.,]\d+)?)\s',str(row.get('value','')))
    return float(m[1].replace(',','.')) if m else None


class Comparison:
    METRICS=[('local_loss','Router-Paketverlust IPv4','%', 'low'),('local_loss6','Router-Paketverlust IPv6','%', 'low'),
             ('latency6','Router-Latenz IPv6','ms','low'),('jitter6','Router-Schwankung IPv6','ms','low'),
             ('internet_loss6','Internet-Paketverlust IPv6','%','low'),('internet_latency6','Internet-Ping IPv6','ms','low'),
             ('internet_loss','1.1.1.1 Paketverlust','%', 'low'),('internet_loss2','8.8.8.8 Paketverlust','%', 'low'),('latency','Router-Latenz IPv4','ms','low'),('internet_latency','Internet-Ping 1.1.1.1','ms','low'),('internet_latency2','Internet-Ping 8.8.8.8','ms','low'),('jitter','Router-Latenzschwankung IPv4','ms','low'),('download','Internet-Download (Median / Altwert)','Mbit/s','high'),('tcp_down','Lokaler Download','Mbit/s','high'),('tcp_up','Lokaler Upload','Mbit/s','high'),('rx_link','Empfangs-Linkrate','Mbit/s','high'),('tx_link','Sende-Linkrate','Mbit/s','high'),('signal','WLAN-Signal','dBm','signal')]
    def __init__(self,parent,reports):
        reports=[enrich_report(r) for r in reports]; self.reports=reports; self.win=tk.Toplevel(parent); self.win.title(tr('HomeNetLens – Vergleich von {} Messungen', len(reports))); self.win.geometry('1050x720'); self.win.minsize(650,420)
        ttk.Label(self.win,text=tr('{} ausgewählte Messungen im Vergleich', len(reports)),font=('TkDefaultFont',16,'bold'),padding=12).pack(anchor='w')
        ttk.Label(self.win,text=tr('Ping = Hin- und Rückweg ab Notebook. Externe RTT enthält den lokalen Pfad. Fehlende Werte ≠ 0; Linkrate ≠ Durchsatz.'),wraplength=950,padding=(12,0,12,8)).pack(anchor='w')
        nb=ttk.Notebook(self.win); nb.pack(fill='both',expand=True,padx=12,pady=(0,8))
        tab=ttk.Frame(nb); nb.add(tab,text=tr('Messwerttabelle')); f=self.scrollframe(tab,True)
        headers=[tr('Messwert')]+[f'{i+1}. {r["label"]}\n{adapter_display(r["adapter"])} · {r["time"][:19]}'+(tr('\nUNGÜLTIG') if not r['valid'] else '') for i,r in enumerate(reports)]
        rows=[(tr('Adaptertyp'),[adapter_name(r['adapter'].get('type','—')) for r in reports]),('IPv4',[r.get('source','—') for r in reports]),(tr('IPv4-Gateway'),[r.get('gateway') or '—' for r in reports]),
              (tr('IPv4-Testziel'),[f"{r.get('router4', r.get('gateway')) or '—'} {tr(r.get('router4_origin',''))}" for r in reports]),
              (tr('IPv6-Gateway'),[r.get('gateway6') or '—' for r in reports])]
        metadata_count = len(rows)
        fields, metrics = FIELDS, self.METRICS
        fritz_only = all(r.get('mode') == 'fritz' for r in reports)
        if fritz_only:
            def available(key):
                return any(comparison_number(r,key) is not None for r in reports)
            fields = [('tcp_up',tr('Notebook → FRITZ!Box'))] + [
                (key,title) for key,title in FIELDS if key != 'tcp_up' and
                any(r['values'].get(key,{}).get('status','OFFEN') != 'OFFEN' for r in reports)]
            metrics = [('tcp_up',tr('Notebook → FRITZ!Box'),'Mbit/s','high')] + [
                metric for metric in self.METRICS if metric[0] != 'tcp_up' and available(metric[0])]
        rows.extend((title,[r.get('values',{}).get(key,{}).get('value','—') for r in reports]) for key,title in fields)
        for col,t in enumerate(headers):self.cell(f,0,col,t,'#eef2f6','#344054',True)
        for i,(title,values) in enumerate(rows,1):
            self.cell(f,i,0,tr(title),'#f8fafc','#344054',True)
            for j,(r,value) in enumerate(zip(reports,values),1):
                key=fields[i-metadata_count-1][0] if i>metadata_count else None
                status=r.get('values',{}).get(key,{}).get('status','INFO') if r['valid'] else 'OFFEN'
                self.cell(f,i,j,(value+tr('\n(Einzelserver, Altwert)') if key=='download' and r.get('app_version') not in MULTI_SERVER_VERSIONS and value!='—' else value),'white',COLORS.get(status,COLORS['OFFEN']))
        graph=ttk.Frame(nb); nb.add(graph,text=tr('Balkendiagramme')); gf=self.scrollframe(graph,False)
        for key,title,unit,direction in metrics:
            numbers=[comparison_number(r,key) for r in reports]
            panel=ttk.LabelFrame(gf,text=tr(title),padding=8); panel.pack(fill='x',padx=4,pady=5)
            if all(v is None for v in numbers):
                ttk.Label(panel,text=tr('Keine gültigen Messwerte')).pack(anchor='w'); continue
            subtitle=tr('Kleiner ist besser') if direction=='low' else tr('Höher ist besser (vergleichbare Testbedingungen vorausgesetzt)') if direction=='high' else tr('Näher an 0 dBm = stärkeres Signal; Skala −100 bis 0 dBm')
            ttk.Label(panel,text=subtitle).pack(anchor='w')
            chart=tk.Canvas(panel,bg='white',height=32*len(reports)+26,highlightthickness=0); chart.pack(fill='x',expand=True,pady=(4,0))
            chart.bind('<Configure>',lambda e,c=chart,k=key,n=numbers,u=unit,d=direction:self.bars(c,k,n,u,d))
        ttk.Button(self.win,text=tr('Schließen'),command=self.win.destroy).pack(anchor='e',padx=12,pady=(0,10))
        if fritz_only:
            return
        server_tab=ttk.Frame(nb); nb.add(server_tab,text=tr('Referenzen je Messung')); sf=self.scrollframe(server_tab,True)
        self.cell(sf,0,0,tr('Referenzserver / Messwerte'),'#eef2f6','#344054',True)
        for j,t in enumerate(headers[1:],1):self.cell(sf,0,j,t,'#eef2f6','#344054',True)
        urls=dict((r['url'],r['name']) for report in reports for r in report.get('servers',[]))
        for server_row,(url,name) in enumerate(urls.items(),1):
            self.cell(sf,server_row,0,name,'#f8fafc','#344054',True)
            for j,report in enumerate(reports,1):
                r=next((x for x in report.get('servers',[]) if x['url']==url),None)
                if r and report.get('valid'):
                    p=reference_ping(r)
                    value=(tr('Download-Median: {}\nPing Ø: {} · Max.: {}\nICMP-Verlust: {}\nHTTPS bis TLS: {}\n{} Versuch(e)', num(r['median'],' Mbit/s'), num(p['avg'],' ms'), num(p['max'],' ms'), num(p['loss'],' %'), num(p['https'],' ms'), len(r['attempts']))
                           + (tr('\nIP-Wechsel – siehe Einzelversuche') if p['mixed'] else ''))
                    for attempt_idx,a in enumerate(r['attempts'],1):
                        q=a.get('ping') or {}; value+=f"\n#{attempt_idx} {a.get('remote_ip') or '—'}: {num(q.get('avg'),' ms')} / {num(q.get('loss'),' %')}"
                    status=r['status']
                else:value='—'; status='OFFEN'
                self.cell(sf,server_row,j,value,'white',COLORS[status])
        if not urls:self.cell(sf,1,0,tr('Keine Server-Einzelwerte in der Auswahl.'),'white',COLORS['OFFEN'])
    def cell(self,frame,row,col,value,bg,fg,bold=False):
        tk.Label(frame,text=value,bg=bg,fg=fg,justify='left',anchor='w',wraplength=260,padx=9,pady=8,font=('TkDefaultFont',10,'bold' if bold else 'normal')).grid(row=row,column=col,sticky='nsew',padx=1,pady=1)

    def scrollframe(self,parent,horizontal):
        parent.rowconfigure(0,weight=1); parent.columnconfigure(0,weight=1)
        c=tk.Canvas(parent,highlightthickness=0); c.grid(row=0,column=0,sticky='nsew')
        sy=ttk.Scrollbar(parent,orient='vertical',command=c.yview); sy.grid(row=0,column=1,sticky='ns'); c.configure(yscrollcommand=sy.set)
        if horizontal:
            sx=ttk.Scrollbar(parent,orient='horizontal',command=c.xview); sx.grid(row=1,column=0,sticky='ew'); c.configure(xscrollcommand=sx.set)
        f=ttk.Frame(c); item=c.create_window((0,0),window=f,anchor='nw')
        f.bind('<Configure>',lambda e:c.configure(scrollregion=c.bbox('all')))
        if not horizontal:c.bind('<Configure>',lambda e:c.itemconfigure(item,width=e.width))
        # Mausrad auch über den eingebetteten Diagrammen (Linux und andere Tk-Plattformen).
        def wheel(e):
            if not str(e.widget).startswith(str(parent)):return
            c.yview_scroll(-1 if getattr(e,'num',0)==4 or getattr(e,'delta',0)>0 else 1,'units'); return 'break'
        for event in ('<Button-4>','<Button-5>','<MouseWheel>'): self.win.bind(event,wheel,add='+')
        return f

    def bars(self,c,key,numbers,unit,direction):
        c.delete('all'); w=max(c.winfo_width(),200); left=min(220,w*.37); right=max(left+20,w-100); width=right-left
        vmax=100 if direction=='signal' or unit=='%' else max([1]+[v for v in numbers if v is not None]); vmax=max(vmax,1)
        for i,(r,v) in enumerate(zip(self.reports,numbers)):
            y=16+i*32; name=f'{i+1}. {r["label"]}'
            font=tkfont.nametofont("TkDefaultFont", root=self.win)
            if font.measure(name)>left-12:
                while len(name)>1 and font.measure(name+"…")>left-12: name=name[:-1]
                name+="…"
            c.create_text(5,y,anchor='w',text=name,fill='#344054')
            if v is None:
                c.create_text(left,y,anchor='w',text=tr('Nicht verfügbar') if r['valid'] else tr('Ungültige Messung'),fill=COLORS['OFFEN']);continue
            ratio=max(0,min(1,(v+100)/100 if direction=='signal' else v/vmax))
            status=r['values'].get('link' if key in ('rx_link','tx_link') else key,{}).get('status','INFO'); color=COLORS.get(status,COLORS['INFO'])
            c.create_rectangle(left,y-8,right,y+8,fill='#edf0f4',outline=''); c.create_rectangle(left,y-8,left+max(2,width*ratio),y+8,fill=color,outline='')
            c.create_text(right+5,y,anchor='w',text=f'{v:.1f} {unit}',fill=color)
        y=32*len(numbers)+10; c.create_text(left,y,anchor='w',text='−100' if direction=='signal' else '0',fill='#667085'); c.create_text(right,y,anchor='e',text='0 dBm' if direction=='signal' else f'{vmax:g} {unit}',fill='#667085')


# German source messages are stable keys. Keep placeholders in the same order.
ENGLISH = {
    'ⓘ erklärt den jeweiligen Messwert.': 'Select ⓘ to explain a reading.',
    'Aktueller Wert · {}': 'Current reading · {}',
    'Ergebnis erklären': 'Explain results',
    'Auswertung': 'Results',
    'Netzplan': 'Network map',
    'Werte vergleichen': 'Compare readings',
    'Bestätigt': 'Confirmed',
    'Wahrscheinlich': 'Likely',
    'Unklar': 'Unclear',
    'Vergleich mit {} · damals → jetzt': 'Compared with {} · then → now',
    'Noch kein passender Vergleich': 'No matching earlier test yet',
    'Wiederhole denselben Test mit gleichem Messort und Adapter. Die Werte werden hier automatisch verglichen.': 'Repeat the same test at the same location with the same adapter. Results will be compared here automatically.',
    'Fehlende Ping-Antworten · {}': 'Missing ping replies · {}',
    '{} von {} ohne Antwort nach {} ms': '{} of {} unanswered after {} ms',
    '{} von {} ohne Echo · Zeitlimit: {} · ICMP-Fehler: {}': '{} of {} without echo · Timeouts: {} · ICMP errors: {}',
    '{} von {} Pings beantwortet': '{} of {} pings answered',
    'Windows konnte die Netzwerkadapter nicht lesen. {}': 'Windows could not read the network adapters. {}',
    'HTTPS-Messung über den gewählten Adapter fehlgeschlagen.': 'HTTPS test failed over the selected adapter.',
    'Keine auswertbare HTTPS-Antwort (HTTP {}, {} Bytes).': 'No usable HTTPS result (HTTP {}, {} bytes).',
    'iPerf2 fehlt in dieser HomeNetLens-Ausgabe.': 'This HomeNetLens package is missing iPerf2.',
    'WLAN-Details nicht verfügbar. Prüfe bei Bedarf den Standortzugriff in Windows.': 'Wi-Fi details unavailable. Check Windows location permissions if needed.',
    'Diese Windows-Ausgabe bringt die Messwerkzeuge für ihre Plattform mit.': 'This Windows package includes its own diagnostic tools.',
    'Mindestens ein iPerf-Client fehlt. Öffne eine vollständige HomeNetLens-Ausgabe.': 'At least one iPerf client is missing. Open a complete HomeNetLens build.',
    'Enthaltene iPerf-Clients prüfen': 'Check bundled iPerf clients',
    'Sprache': 'Language',
    'Gespeicherte Messungen bleiben erhalten.': 'Your saved tests will be kept.',
    'Übernehmen und neu starten': 'Apply and restart',
    'manuell': 'manual',
    'ohne IPv4': 'no IPv4',
    'Verlust · Router IPv4': 'Loss · Router IPv4',
    'Ping Ø · Router IPv4': 'Avg. ping · Router IPv4',
    'Schwankung · IPv4': 'Jitter · IPv4',
    'Verlust · Router IPv6': 'Loss · Router IPv6',
    'Ping Ø · Router IPv6': 'Avg. ping · Router IPv6',
    'Schwankung · IPv6': 'Jitter · IPv6',
    'Linkrate am Notebook': 'Laptop link speed',
    'WLAN-Signal': 'Wi-Fi signal',
    'Empfangsfehler': 'Receive errors',
    'Sendefehler': 'Transmit errors',
    'Internet-Download': 'Internet download',
    'Verlust · 1.1.1.1': 'Loss · 1.1.1.1',
    'Verlust · 8.8.8.8': 'Loss · 8.8.8.8',
    'Ping Ø · 1.1.1.1': 'Avg. ping · 1.1.1.1',
    'Ping Ø · 8.8.8.8': 'Avg. ping · 8.8.8.8',
    'Lokal · Download': 'Local · Download',
    'Lokal · Upload': 'Local · Upload',
    'Verlust · Internet IPv6': 'Loss · Internet IPv6',
    'Ping Ø · Internet IPv6': 'Avg. ping · Internet IPv6',
    'Nur Heimnetz': 'Home network only',
    'Heimnetz + Internet-Ping': 'Home network + internet ping',
    'Mit Internet-Download': 'Include internet download',
    'Lokaler Durchsatz (iPerf3)': 'Local throughput (iPerf3)',
    'Schnelldiagnose': 'Quick check',
    'FRITZ!Box messen (iPerf2)': 'Test FRITZ!Box (iPerf2)',
    'FRITZ!Box messen': 'Test FRITZ!Box',
    FRITZ_SETUP: '1. In your FRITZ!Box, open Help and Info → FRITZ!Box Support → Throughput measurements.\n\n2. Enable the measurement point for an iPerf client on the home network (port 4711) and apply the change. Keep internet access to the measurement point disabled.\n\n3. Run the test. You can turn the measurement point off afterwards.',
    IPERF2_MISSING: 'This test requires iPerf2. Open Settings → Tools or run “sudo apt install iperf”.',
    'Netzwerkanschlüsse und Router finden': 'Find network adapters and the router',
    'Antwortzeiten und Paketverlust messen': 'Measure response times and packet loss',
    'Geschwindigkeit des LAN-Anschlusses lesen': 'Read the Ethernet link speed',
    'WLAN-Signal und Funkverbindung prüfen': 'Check Wi-Fi signal and connection',
    'Internet-Download messen': 'Measure internet download speed',
    'Zweites Gerät im Heimnetz testen (iPerf3)': 'Test a second device on your network (iPerf3)',
    'Ungültige Paketauswahl': 'Invalid package selection',
    'Im Ubuntu-Terminal ausführen:\nsudo apt install ': 'Run this command in an Ubuntu terminal\nsudo apt install ',
    'Die automatische Installation ist hier nicht verfügbar.\n\n': 'Automatic installation is unavailable on this system.\n\n',
    'Installation konnte nicht gestartet werden. {}\n\n': 'Could not start installation. {}\n\n',
    'Installation abgebrochen. Du kannst sie später erneut starten.': 'Installation cancelled. You can try again later.',
    'Ubuntu hat die Installation nicht freigegeben.\n\n': 'Ubuntu did not authorize installation.\n\n',
    'Installation fehlgeschlagen. Prüfe die Internetverbindung und warte, bis andere Softwareupdates fertig sind.\n\n': 'Installation failed. Check your internet connection and wait for other software updates to finish.\n\n',
    'Für die Oberfläche fehlen folgende Ubuntu-Pakete\n\n': 'The interface requires the following Ubuntu packages\n\n',
    '\n\nJetzt installieren? Ubuntu fragt nach der Berechtigung.': '\n\nInstall now? Ubuntu will ask for permission.',
    'Bitte im Terminal installieren mit sudo apt install ': 'Install from a terminal with sudo apt install ',
    ' [j/N] ': ' [y/N] ',
    'Die Oberfläche fehlt weiterhin. Starte die App mit /usr/bin/python3.': 'The interface is still unavailable. Run the app with /usr/bin/python3.',
    '\nZeitlimit ({:g} s) überschritten': '\nTime limit exceeded ({:g} s)',
    'Keine lokale Routeradresse': 'Invalid local router address',
    'Standardroute': 'Default route',
    'Netzwerkadapter konnten nicht gelesen werden (iproute2 prüfen).': 'Could not read network adapters. Check iproute2.',
    'WLAN': 'Wi-Fi',
    'Virtuell (': 'Virtual (',
    'LAN': 'Ethernet',
    'Sonstiges': 'Other',
    'Deaktiviert': 'Disabled',
    'Kein Link / nicht verbunden': 'No link / disconnected',
    'Nur IPv6': 'IPv6 only',
    'Keine IPv4 (DHCP prüfen)': 'No IPv4 (check DHCP)',
    'IPv4-Route': 'IPv4 route',
    'Nur IPv6-Route': 'IPv6 route only',
    'Keine Standardroute': 'No default route',
    '\nKeine Route über den gewählten Adapter.': '\nNo route through the selected adapter.',
    '\nAbweichende Ping-Quelladresse.': '\nUnexpected ping source address.',
    '{} · Max. {} · Schwankung {}': '{} · Max. {} · Jitter {}',
    '{} · Keine auswertbare Ping-Messung': '{} · No usable ping result',
    '{} / {} ohne Antwort · ICMP kann gedrosselt werden': '{} / {} unanswered · ICMP may be rate-limited',
    'Keine auswertbare Ping-Messung · Rohdaten prüfen': 'No usable ping result · Check raw data',
    'Volltransfer': 'Complete transfer',
    'Teiltransfer (Zeit-/Größenlimit)': 'Partial transfer (time or size limit)',
    ' · sehr kurzer Test': ' · very short test',
    'Nicht auswertbar (HTTP {}, curl {}, {} Bytes)': 'Invalid result (HTTP {}, curl {}, {} bytes)',
    ' · Adapterbindung nicht bestätigt': ' · could not verify adapter binding',
    'Keine auswertbare HTTPS-Antwort (curl {})': 'No usable HTTPS response (curl {})',
    '\nPing nach GET: ': '\nPing after GET: ',
    'Kein gültiger Download': 'No valid download',
    'Vorprüfung fehlgeschlagen · übersprungen': 'Preflight failed · skipped',
    'HTTP {} · übersprungen': 'HTTP {} · skipped',
    'Vorprüfung: Zeitlimit · übersprungen': 'Preflight: timeout · skipped',
    'Vorprüfung: DNS-Auflösung fehlgeschlagen · übersprungen': 'Preflight: DNS resolution failed · skipped',
    'Keine geeignete HTTPS-Datei · übersprungen': 'No suitable HTTPS file · skipped',
    'Vorprüfung erfolgreich · Messung steht aus': 'Preflight passed · measurement pending',
    'Transfer unerwartet abgebrochen · nicht gewertet': 'Transfer interrupted unexpectedly · excluded',
    ' · Ping nach Vorprüfung übersprungen': ' · Ping skipped after preflight',
    'Nur gültige Versuche ausgewertet · weiterer Versuch ohne Messwert': 'Valid attempts only · another attempt returned no result',
    'Referenzserver werden auf Erreichbarkeit geprüft …': 'Checking reference server availability …',
    'Internet-Ping-Ziele werden vorab geprüft …': 'Checking internet ping targets …',
    'Vorprüfung ohne Ping-Antwort · nicht gemessen': 'No ping reply during preflight · not measured',
    'Vorprüfung nicht auswertbar · nicht gemessen': 'Preflight inconclusive · not measured',
    'Die gemessenen Internetziele antworteten vollständig.': 'The measured internet targets replied to every ping.',
    'Nicht gemessen nach Vorprüfung: {}.': 'Not measured after preflight: {}.',
    ' · {} ohne Messwert (ausgeschlossen)': ' · {} without a result (excluded)',
    'Keine Downloadreferenz bestand die Vorprüfung. Download nicht bewertet.': 'No download reference passed the preflight. Download speed not assessed.',
    '{} Referenzserver ohne gültigen Messwert wurden ausgeschlossen.': '{} reference servers without valid results were excluded.',
    '{}. {} · Vorprüfung': '{}. {} · Preflight',
    '{} übersprungen · {} ohne gültigen Download': '{} skipped · {} without a valid download',
    'Router erreichbar · Internettest offen': 'Router reachable · internet test inconclusive',
    'Keine Internetreferenz lieferte eine Antwort bei der Vorprüfung. Mit einer Webseite gegenprüfen.': 'No internet reference replied during preflight. Check by opening a website.',
    'Nicht verfügbare Referenzen wurden getrennt ausgewiesen.': 'Unavailable references are reported separately.',
    'Deutlich unter schnellster Referenz': 'Well below the fastest server',
    'Starke Schwankung / Ausfall zwischen Versuchen': 'Large variation or failures between attempts',
    'Messwert, keine Sollgeschwindigkeit bekannt': 'Measured speed, expected speed unknown',
    'Download: {} · Versuch {} …': 'Downloading from {} · Attempt {} …',
    'Verbinde das Notebook mit dem Heimnetz der FRITZ!Box oder wähle „Nur Heimnetz“.': 'Connect the laptop to your FRITZ!Box home network or select “Home network only”.',
    'Trage die Adresse der FRITZ!Box unter „Erweiterte Testoptionen“ bei „Router-IPv4“ ein.': 'Enter your FRITZ!Box address in “Router IPv4” under “Advanced test options”.',
    'Prüfe die Adresse der FRITZ!Box und die ausgewählte Verbindung.': 'Check your FRITZ!Box address and the selected connection.',
    'Die gewählte Verbindung konnte nicht verwendet werden. Adapter neu erkennen.': 'Could not use the selected connection. Refresh the adapter list.',
    'Prüfe die Routeradresse und aktiviere den Messpunkt im Heimnetz der FRITZ!Box.': 'Check the router address and enable the home network measurement point on your FRITZ!Box.',
    'Notebook → FRITZ!Box · iPerf2 TCP · {}:{}': 'Laptop → FRITZ!Box · iPerf2 TCP · {}:{}',
    'Bei {} fehlen Antworten. Ziel oder Route prüfen, ICMP kann gedrosselt werden.': 'Some replies from {} are missing. Check the target or route. ICMP may be rate-limited.',
    'Bei beiden Internetzielen fehlen Antworten. Mit einem Download gegenprüfen.': 'Both internet targets missed some replies. Run a download test to check.',
    'Keine Ping-Messung für ': 'No ping result for ',
    '. Route und Rohdaten prüfen.': '. Check the route and raw data.',
    'Beide Internetziele antworteten vollständig.': 'Both internet targets replied to every ping.',
    'Wähle die Verbindung aus, die du prüfen möchtest.': 'Select the connection you want to test.',
    'Standardroute aktiv': 'Default route active',
    'keine Standardroute': 'no default route',
    'keine Adresse': 'no address',
    ' · Ziel {} ({})': ' · Target {} ({})',
    'Adapter deaktiviert. In den Systemeinstellungen aktivieren und neu erkennen.': 'Adapter disabled. Enable it in system settings and refresh the adapter list.',
    'Verbindung vorhanden, aber keine IPv4-Adresse. DHCP am Router prüfen und neu verbinden.': 'Connected, but no IPv4 address. Check DHCP on your router and reconnect.',
    'Kein WLAN verbunden. Netzwerk auswählen und Adapter neu erkennen.': 'Select a Wi-Fi network and refresh the adapter list.',
    'Kein Link. Kabel an beiden Enden prüfen, anderen Router-Port testen und neu erkennen.': 'No link. Check both ends of the cable, try another router port and refresh the adapter list.',
    'UNGÜLTIG · Verbindung geändert oder unterbrochen. Adapter neu erkennen und erneut messen.': 'INVALID · The connection changed or was interrupted. Refresh the adapter list and try again.',
    'Näher am Router und dann per LAN gegenprüfen.': 'Try again closer to the router, then compare with Ethernet.',
    'Mit kurzem Kabel direkt am Router wiederholen. Danach Kabel und Port einzeln tauschen.': 'Try a short cable directly at the router. Then change the cable and port one at a time.',
    'IPv4 ohne Standardroute.': 'IPv4 has no default route.',
    'Keine IPv4-Adresse. DHCP prüfen.': 'No IPv4 address. Check DHCP.',
    'Kein IPv4-Ziel für den Router-Ping.': 'No IPv4 target for the router ping.',
    'Keine auswertbaren Pings zum IPv4-Ziel. Rohdaten prüfen.': 'No usable pings to the IPv4 target. Check raw data.',
    'Nur beim Router fehlen Antworten über IPv4. Er kann Pings begrenzen.': 'Only the router missed IPv4 replies. It may limit ping responses.',
    'IPv4 · {} von {} Router-Pings beantwortet.': 'IPv4 · {} of {} router pings answered.',
    'Der Router kann Pings begrenzen. Mit Internet-Ping gegenprüfen.': 'The router may limit ping responses. Check with an internet ping.',
    'IPv4-Router antwortet, aber die Laufzeiten fehlen.': 'The router replied over IPv4, but response times are missing.',
    'IPv4-Router antwortet mit auffälligen Verzögerungen. ': 'The router was slow to respond over IPv4. ',
    'IPv4 · {} von {} Router-Pings ohne auffällige Verzögerung.': 'IPv4 · {} of {} router pings answered without unusual delays.',
    'IPv6 · {} von {} Router-Pings beantwortet.': 'IPv6 · {} of {} router pings answered.',
    'IPv6-Ping auffällig. Verbindung mit einer zweiten Messung vergleichen.': 'Unusual IPv6 ping results. Repeat the test to compare.',
    'Der Router ist über IPv6 erreichbar. Der IPv4-Befund allein belegt keinen Kabelfehler.': 'The router responded over IPv6. The IPv4 result alone does not establish a cable fault.',
    'IPv6-Router-Ping nicht auswertbar.': 'No usable IPv6 router ping.',
    'Internet IPv6 · {}/{} Antworten.': 'Internet IPv6 · {}/{} replies.',
    'Kein auswertbarer IPv6-Internet-Ping.': 'No usable IPv6 internet ping.',
    'Ohne nutzbare Standardroute bleiben Internettests aus.': 'Internet tests require a usable default route.',
    'Schwaches WLAN-Signal. ': 'Weak Wi-Fi signal. ',
    'WLAN-Signal unbekannt. Verfügbarkeit von iw prüfen.': 'Wi-Fi signal unknown. Check whether iw is installed.',
    'Neue Fehler am LAN-Adapter.': 'New errors on the Ethernet adapter.',
    'Halbduplex am LAN-Adapter.': 'Ethernet adapter in half-duplex mode.',
    'Nur {} Mbit/s am LAN-Port. Kabel und Router-Port prüfen.': 'Only {} Mbit/s at the Ethernet port. Check the cable and router port.',
    'Kein gültiger Download über IPv{}. Route und Server prüfen.': 'No valid download over IPv{}. Check the route and server.',
    'Download IPv{} · {:.1f} von {:g} Mbit/s ({:.0%}).': 'Download IPv{} · {:.1f} of {:g} Mbit/s ({:.0%}).',
    'Nur eine gültige Referenz. Weitere Server testen.': 'Only one valid reference. Try more servers.',
    'Unter 80 % des Vergleichswerts. Direkt am Router per LAN wiederholen.': 'Below 80% of your plan speed. Test again over Ethernet directly at the router.',
    'Einzelne Server prüfen. Die Ergebnisse weichen ab oder fehlen.': 'Check individual servers. Results vary or are missing.',
    'Notebook → FRITZ!Box · {}. Auch die Box selbst kann das Tempo begrenzen.': 'Laptop → FRITZ!Box · {}. The router itself can limit throughput.',
    'Lokaler Durchsatz unvollständig. iPerf3-Gegenstelle und Verbindung prüfen.': 'Local throughput test incomplete. Check the iPerf3 server and connection.',
    'Durchsatz bis zur iPerf3-Gegenstelle mit einer direkten LAN-Messung vergleichen.': 'Compare throughput to the iPerf3 server with a direct Ethernet test.',
    'Für die Geschwindigkeit den Download oder iPerf3 testen.': 'To measure speed, try a download or iPerf3.',
    'Ungültiger Messmodus oder Vergleichswert': 'Invalid test mode or reference speed',
    'Router und Routen': 'Router and routes',
    'IPv4-Gateway der Standardroute: {}': 'IPv4 default gateway: {}',
    'Router laut DHCP: {}': 'Router from DHCP: {}',
    'IPv4-Testziel: {} {}': 'IPv4 test target: {} {}',
    'IPv6-Testziel: {}': 'IPv6 test target: {}',
    'Keine WLAN-Daten': 'No Wi-Fi data',
    'WLAN-Linkrate, kein Nutzdatendurchsatz': 'Wi-Fi link speed, not measured throughput',
    'Vollduplex': 'Full duplex',
    'Halbduplex': 'Half duplex',
    'Duplex unbekannt': 'Duplex unknown',
    ' · bis zum nächsten Gerät': ' · to the next device',
    'Paketverlust und Latenz werden gemessen …': 'Measuring packet loss and latency …',
    'Kein Routerziel. LAN-Fehlerzähler werden 5 Sekunden beobachtet …': 'No router target. Checking Ethernet error counters for 5 seconds …',
    'Kein Routerziel': 'No router target',
    ' · {} von {} ohne Antwort': ' · {} of {} unanswered',
    ' · keine auswertbare Messung': ' · no usable result',
    'Maximal {}': 'Maximum {}',
    'Mittlere Änderung aufeinanderfolgender Ping-Zeiten': 'Mean change between consecutive ping times',
    '{}. {} · Versuch {}': '{}. {} · Attempt {}',
    'IPv{} · Median aus {}/{} Servern · Beste Referenz: {}': 'IPv{} · Median across {}/{} servers · Best result: {}',
    '{:.0%} von {:g} Mbit/s · ': '{:.0%} of {:g} Mbit/s · ',
    'Keine Referenzserver gewählt': 'No test servers selected',
    'Nicht gewählt': 'Not selected',
    'Das Notebook sendet 10 Sekunden lang Testdaten an die FRITZ!Box …': 'Sending test data to your FRITZ!Box for 10 seconds …',
    'Lokaler Durchsatztest läuft …': 'Testing local throughput …',
    'iPerf3 TCP · Gegenstelle ': 'iPerf3 TCP · Server ',
    'iPerf3 / Gegenstelle / Adapterbindung prüfen': 'Check iPerf3, server and adapter binding',
    'Keine erreichbare iPerf3-Gegenstelle angegeben': 'No reachable iPerf3 server specified',
    'LAN-Zähler': 'Ethernet counters',
    'Ende': 'End',
    'Gesamter Adapter während des Tests': 'Entire adapter during the test',
    'Zähler nicht verfügbar': 'Counter unavailable',
    'Kein regulärer Messdateipfad': 'Invalid measurement file path',
    'Messdatei wurde verändert oder ist ungültig. Bitte neu laden.': 'The measurement file changed or is invalid. Reload it.',
    'Ungültige Serverliste': 'Invalid server list',
    'Ungültige Downloadgeschwindigkeit': 'Invalid download speed',
    'Starte den Test, um die Verbindung zum Router zu prüfen.': 'Start the test to check your connection to the router.',
    'Bereit für den Heimnetztest': 'Ready to test your home network',
    'Verbindung hat sich geändert': 'Connection changed',
    'Messung ungültig. Adapter neu erkennen und Test wiederholen.': 'Invalid test. Refresh the adapter list and try again.',
    'Messung läuft …': 'Testing …',
    'Die Ergebnisse erscheinen nach Abschluss des Tests.': 'Results will appear when the test finishes.',
    'Verbindung auswählen': 'Select a connection',
    'Wähle oben WLAN oder LAN.': 'Choose Wi-Fi or Ethernet above.',
    'WLAN nicht verbunden': 'Wi-Fi disconnected',
    'Keine Kabelverbindung': 'Ethernet disconnected',
    'Verbinde das Notebook mit deinem WLAN und starte erneut.': 'Connect the laptop to your Wi-Fi network and try again.',
    'Prüfe, ob das Kabel am Notebook und am anderen Ende fest eingesteckt ist.': 'Check that the cable is firmly connected at both ends.',
    'Router noch nicht gefunden': 'Looking for the router',
    'Prüfe, ob du mit deinem Heimnetz verbunden bist, und starte den Test.': 'Check your home network connection and start the test.',
    'Geschwindigkeit noch offen': 'Speed unavailable',
    'Prüfe, ob der Messpunkt in der FRITZ!Box aktiv ist.': 'Check that the measurement point is enabled on your FRITZ!Box.',
    'WLAN-Signal schwach': 'Weak Wi-Fi signal',
    'Näher am Router wiederholen und am selben Messort mit LAN vergleichen.': 'Try again closer to the router and compare with Ethernet at the same location.',
    'LAN-Verbindung prüfen': 'Check the Ethernet connection',
    'Kabel und Port einzeln wechseln. Linkrate und Fehlerzähler unter Details vergleichen.': 'Change the cable and port one at a time. Compare link speed and errors in Details.',
    'Geschwindigkeit zur FRITZ!Box gemessen': 'Speed to FRITZ!Box measured',
    'Vergleiche das Ergebnis mit einer Messung per LAN direkt an der Box.': 'Compare with a direct Ethernet test at the router.',
    'Auch die FRITZ!Box selbst kann das Tempo begrenzen. Vergleiche mit einem zweiten Kabel.': 'Your FRITZ!Box can also limit throughput. Try another cable to compare.',
    'Die Datenübertragung hat funktioniert. Die Box hat auf die separaten Anfragen nicht geantwortet.': 'Data transfer succeeded. The router did not respond to the separate pings.',
    'Keine Antwort vom Router': 'No reply from the router',
    'Das Internet war im Test erreichbar. Wenn du Aussetzer bemerkst, wiederhole den Test.': 'The internet was reachable during the test. Repeat if your connection drops.',
    'Prüfe Kabel oder WLAN und wiederhole den Test.': 'Check your cable or Wi-Fi and try again.',
    'Einzelne Antworten vom Router fehlen': 'Some router replies are missing',
    'Wiederhole den Test näher am Router oder mit einem LAN-Kabel.': 'Repeat the test closer to the router or use an Ethernet cable.',
    'Antwortzeiten zum Router schwanken': 'Router response times vary',
    'Mit einer direkten LAN-Messung am Router vergleichen.': 'Compare with a direct Ethernet test at the router.',
    'Routertest ohne Ergebnis': 'No router test result',
    'Das Internet war im Test erreichbar. Die Einzelprüfungen stehen unter Details.': 'The internet was reachable during the test. See Details for individual results.',
    'Prüfe, ob du mit deinem Heimnetz verbunden bist, und versuche es erneut.': 'Check your connection to the home network and try again.',
    'Download unter dem Vergleichswert': 'Download below plan speed',
    'Mit denselben Servern direkt am Router per LAN wiederholen.': 'Try the same servers over Ethernet directly at the router.',
    'Router erreichbar · Internettest nicht möglich': 'Router reachable · Internet test unavailable',
    'Prüfe, ob der Router mit dem Internet verbunden ist, und wiederhole den Test.': 'Check the router’s internet connection and try again.',
    'Internet erreichbar · Downloadmessung offen': 'Internet reachable · Download speed unavailable',
    'Wähle unter „Erweiterte Testoptionen“ einen anderen Server und wiederhole den Test.': 'Choose a different server in Advanced test options and try again.',
    'Internettest auffällig': 'Internet test needs attention',
    'Keine Antwort aus dem Internet': 'No reply from the internet',
    'Wiederhole den Test. Unter Details stehen die einzelnen Ergebnisse.': 'Repeat the test. See Details for individual results.',
    'Öffne eine Webseite zur Gegenprobe und wiederhole bei Bedarf den Test.': 'Try opening a website and repeat the test if needed.',
    'Lokaler Durchsatztest abgeschlossen': 'Local throughput test complete',
    'Download und Upload zur Gegenstelle unter Details vergleichen.': 'Compare download and upload speeds in Details.',
    'Durchsatztest unvollständig': 'Throughput test incomplete',
    'Router und Internet erreichbar': 'Router and internet reachable',
    'Router erreichbar': 'Router reachable',
    'Eine Routerprüfung war erfolgreich. Weitere Ergebnisse findest du unter Details.': 'One router check succeeded. See Details for all results.',
    'Der Router hat bei der Prüfung zuverlässig geantwortet.': 'The router responded consistently during the test.',
    'Nicht geprüft': 'Not tested',
    '{} von {} Mbit/s': '{} of {} Mbit/s',
    'Erreichbar': 'Reachable',
    'Keine Antwort': 'No reply',
    'Kein Ergebnis': 'No result',
    'Test nicht möglich': 'Test unavailable',
    'Zum Router': 'To the router',
    '{} von {} Antworten in einem Test': '{} of {} replies in one test',
    'Noch kein Messwert': 'No reading yet',
    'Schwaches Signal': 'Weak signal',
    'Signal am Notebook': 'Signal at the laptop',
    'Bis zum nächsten Gerät': 'To the next device',
    'Notebook → FRITZ!Box': 'Laptop → FRITZ!Box',
    'Ohne Messwert': 'No reading',
    'Werkzeuge für HomeNetLens': 'Network diagnostic tools',
    'Fehlende installieren': 'Install missing tools',
    'Schließen': 'Close',
    'Ohne Zusatzwerte messen': 'Skip extra readings',
    'Fehlt': 'Missing',
    'Bereit': 'Ready',
    'Werkzeuge für diesen Test': 'Tools for this test',
    'Werkzeuge einrichten': 'Set up tools',
    'Ubuntu installiert die fehlenden Pakete und ihre Abhängigkeiten. Dafür brauchst du meist Internet und eine Freigabe im Systemdialog.': 'Ubuntu will install missing packages and their dependencies. You usually need internet access and system approval.',
    'Werkzeuge bereit': 'Tools ready',
    'Für diese Werkzeuge ist keine Installation nötig.': 'All of these tools are installed.',
    'Bestätige die Installation im Ubuntu-Dialog. Bitte warte, bis die Einrichtung fertig ist.': 'Confirm the installation in Ubuntu and wait for setup to finish.',
    'Installation fehlgeschlagen. {}': 'Installation failed. {}',
    'Weiterhin nicht verfügbar: ': 'Still unavailable: ',
    '. Bitte prüfe die Ubuntu-Installation.': '. Check your Ubuntu installation.',
    'Einrichtung abgeschlossen. Beim Schließen werden die Adapter neu erkannt.': 'Setup complete. Close this window to refresh the adapter list.',
    'Mein Messort': 'My location',
    'Messwerte': 'Results',
    'So prüfst du eine Verbindung': 'How to test a connection',
    'Noch offen': 'Pending',
    'Referenzserver': 'Test servers',
    'Noch keine Servermessung': 'No server tests yet',
    'Versuch': 'Attempt',
    'Ping Ø': 'Avg. ping',
    'Verlust': 'Loss',
    'HTTPS bis TLS': 'HTTPS to TLS',
    'Daten': 'Data',
    'Hinweis': 'Note',
    'Latenzverlauf': 'Latency chart',
    'Messverlauf': 'Test history',
    'Öffnen': 'Open',
    'Messort ändern': 'Edit location',
    'Auswahl vergleichen': 'Compare selected',
    'Auswahl löschen': 'Delete selected',
    'Alle auswählen': 'Select all',
    'Auswahl aufheben': 'Clear selection',
    'Messort': 'Location',
    'Lokaler Upload': 'Local upload',
    'Verlust Router v4': 'Router loss v4',
    'Verlust Router v6': 'Router loss v6',
    '1.1.1.1 Verlust': '1.1.1.1 loss',
    '8.8.8.8 Verlust': '8.8.8.8 loss',
    'Verlust Internet v6': 'Internet loss v6',
    'Router v4 Ø': 'Avg. router v4',
    'Router v6 Ø': 'Avg. router v6',
    '1.1.1.1 Ping Ø': 'Avg. 1.1.1.1',
    '8.8.8.8 Ping Ø': 'Avg. 8.8.8.8',
    'Linkrate': 'Link speed',
    'WLAN dBm': 'Wi-Fi dBm',
    'Internet ↓ (Median/Alt)': 'Internet ↓ (median/old)',
    'Zeit': 'Time',
    'Rohdaten': 'Raw data',
    'JSON exportieren': 'Export JSON',
    'Grün = unauffällig · Orange = prüfen · Rot = Verlust / schwach · Blau = Messwert · Grau = offen': 'Green = normal · Orange = check · Red = loss or weak signal · Blue = reading · Gray = pending',
    'Diagnose': 'Diagnostics',
    'Verlauf': 'History',
    'Einstellungen': 'Settings',
    'Erweiterte Diagnose': 'Advanced diagnostics',
    'Gebuchter Download': 'Download speed in your plan',
    'Vergleichswert für deine Downloadmessungen': 'Compare your downloads with this speed',
    'Speichern': 'Save',
    'Bevorzugte Referenzserver': 'Preferred test servers',
    'Server verwalten': 'Manage servers',
    'Messwerkzeuge': 'Diagnostic tools',
    'Fehlende Programme prüfen und installieren': 'Check and install missing programs',
    'Werkzeuge': 'Tools',
    'Aktuell gespeichert · {} Mbit/s': 'Saved speed · {} Mbit/s',
    'Gib einen Wert zwischen 0,1 und 1.000.000 Mbit/s ein.': 'Enter a speed from 0.1 to 1,000,000 Mbit/s.',
    'Speichern fehlgeschlagen · {}': 'Could not save · {}',
    'Downloadgeschwindigkeit gespeichert': 'Download speed saved',
    'Zurück zum Netzplan': 'Back to network map',
    'Adapter neu erkennen': 'Refresh adapters',
    'Typ': 'Type',
    'Schnittstelle': 'Interface',
    'IPv4-Testziel': 'IPv4 target',
    'Virtuelle Adapter': 'Virtual adapters',
    'Routendetails': 'Route details',
    'Router-IPv4 (optional)': 'Router IPv4 (optional)',
    'Download mitmessen': 'Include download test',
    'Server für diesen Test': 'Servers for this test',
    'IPv4 der iPerf3-Gegenstelle im Heimnetz': 'Local iPerf3 server IPv4 address',
    'Pings je Ziel': 'Pings per target',
    'Test starten': 'Start test',
    'Stoppen': 'Stop',
    'Erweiterte Testoptionen': 'Advanced test options',
    'Technische Details': 'Technical details',
    'Büro': 'Office',
    'Wohnzimmer': 'Living room',
    'Am Router': 'At the router',
    'Schlafzimmer': 'Bedroom',
    'Noch keine Messung': 'No tests yet',
    'Noch nicht gemessen': 'Not measured yet',
    'Mit Strg eine {}-Messung auswählen. Für automatische Vergleiche beiden Messungen denselben Ortsnamen geben.': 'Ctrl-click a {} test. Use the same location name in both tests for automatic comparison.',
    'Zurück zum Test': 'Back to test',
    'Neu messen': 'Test again',
    'Schnelltest starten': 'Start quick check',
    'Netzwerkanschlüsse einrichten': 'Set up network adapters',
    'Installiere das fehlende Werkzeug, damit die App die Anschlüsse findet.': 'Install the missing tool so the app can find network adapters.',
    'Test derzeit nicht verfügbar': 'Test currently unavailable',
    'Wähle „Nur Heimnetz“, um die lokale Verbindung zu prüfen.': 'Choose “Home network only” to check the local connection.',
    'Messfehler:': 'Test error:',
    'Messung gestoppt.': 'Test stopped.',
    'Messung': 'Test',
    'Test gestoppt': 'Test stopped',
    'Test fehlgeschlagen': 'Test failed',
    'Verlauf · ': 'History · ',
    'Keine Verbindung gewählt': 'No connection selected',
    'Notebook': 'Laptop',
    'Messwerte ansehen': 'View results',
    'Anleitung': 'Instructions',
    'FRITZ!Box vorbereiten': 'Set up FRITZ!Box',
    'Mit LAN vergleichen': 'Compare with Ethernet',
    'Mit WLAN vergleichen': 'Compare with Wi-Fi',
    'Adapter auswählen': 'Select adapter',
    'Zur FRITZ!Box': 'To FRITZ!Box',
    'Kabelverbindung': 'Ethernet link',
    'Antwortzeit': 'Response time',
    'Fehlende Antworten': 'Missing replies',
    'Speichern fehlgeschlagen': 'Could not save',
    'Einmalige Serverauswahl': 'One-time server selection',
    'Standardserver': 'Default servers',
    '{}  ·  Vergleich mit {} Mbit/s': '{}  ·  Plan speed {} Mbit/s',
    'Geschätzte Dauer · {} Sekunden': 'Estimated time · {} seconds',
    'Prüft Router, Internet und Downloadgeschwindigkeit.': 'Checks your router, internet access and download speed.',
    'Prüft, ob der Router und das Internet erreichbar sind.': 'Checks whether your router and the internet are reachable.',
    'Prüft die Verbindung zum Router. Dauer ungefähr {} Sekunden.': 'Checks your connection to the router. Allow about {} seconds.',
    'Prüft, ob der Router und mehrere Internetziele antworten.': 'Checks whether the router and several internet hosts respond.',
    'Router-Ping und lokaler Datentransfer mit einem zweiten Gerät. Dort muss iPerf3 als Server laufen.': 'Tests router latency and local throughput. The second device must run an iPerf3 server.',
    'Misst das Tempo vom Notebook zur FRITZ!Box. Aktiviere vorher den Messpunkt im Heimnetz.': 'Measures speed from your laptop to the FRITZ!Box. Enable the home network measurement point first.',
    'Kabel einstecken oder mit dem WLAN verbinden. Adapter neu erkennen, auswählen und den Messort eintragen. Zum Vergleich denselben Test direkt am Router wiederholen.': 'Connect a cable or join Wi-Fi. Refresh the adapters, choose one and enter the location. Repeat the test at the router to compare.',
    'Durchlauf': 'run',
    'Durchläufe': 'runs',
    ' · bei Bedarf wiederholen': ' · retry if needed',
    '{} Server · {} {}{}': 'Servers: {} · {} {}{}',
    'Einmalig': 'One-time',
    'Standard': 'Default',
    'Server für den nächsten Download': 'Servers for the next download',
    'Diese Auswahl wird als Standard gespeichert.': 'Save this selection as your default.',
    'Die Auswahl gilt einmalig für den nächsten Download.': 'This selection applies to the next download only.',
    ' Verwende HTTPS-Links zu Testdateien.': ' Use HTTPS links to test files.',
    '{} von {} ausgewählt': '{} of {} selected',
    'Entfernen': 'Remove',
    'Eigener Server': 'Custom server',
    'HTTPS-URL einer Testdatei (max. 100 MiB empfohlen):': 'HTTPS URL of a test file (up to 100 MiB recommended)',
    'Ungültige oder bereits vorhandene HTTPS-URL.': 'Enter a valid HTTPS URL that is not already on the list.',
    'Bezeichnung:': 'Display name',
    'Wähle mindestens einen Server aus.': 'Select at least one server.',
    'Eigene URL hinzufügen': 'Add custom URL',
    'Auffällige oder fehlgeschlagene Tests einmal wiederholen': 'Retry unusual or failed tests once',
    'Standard speichern': 'Save defaults',
    'Übernehmen': 'Apply',
    'Abbrechen': 'Cancel',
    'Standard verwenden': 'Use defaults',
    'Ältere Messung: nur Hetzner-Gesamtwert vorhanden.': 'Older test with only a combined Hetzner result.',
    'Keine Servermessung': 'No server test',
    'Gültig: {}/{} · Median: {} · Min.: {} · Beste Referenz: {} · Einzelspitze: {}': 'Valid: {}/{} · Median: {} · Min: {} · Best server: {} · Peak: {}',
    'Gesamt': 'Overall',
    ' · IP-Wechsel: Ping einzeln prüfen': ' · IP changed, check individual pings',
    'Nicht verfügbar': 'Unavailable',
    'Werkzeuge ({})': 'Tools ({})',
    'Nicht verbunden': 'Disconnected',
    'Keine Netzwerkadapter gefunden. Anschluss und Treiber prüfen.': 'No network adapters found. Check the connection and drivers.',
    'Keine nutzbare Standardroute für Internettests. „Nur Heimnetz“ bleibt verfügbar.': 'Internet testing requires a default route. “Home network only” is available.',
    'iPerf3 benötigt eine IPv4-Adresse. „Nur Heimnetz“ bleibt verfügbar.': 'iPerf3 requires an IPv4 address. “Home network only” is available.',
    'Ziel {} · Aktiviere vor dem Test den Messpunkt im Heimnetz der FRITZ!Box.': 'Target {} · Enable the home network measurement point on your FRITZ!Box before testing.',
    'Router noch nicht gefunden. Der Test prüft trotzdem die lokale Verbindung.': 'Router not found yet. The local connection will still be checked.',
    'Nur zum Router · {} Pings je Ziel · etwa {} Sekunden. Kein Internettest.': 'Router only · {} pings per target · about {} seconds. No internet test.',
    'Nicht mehr verbunden. Bitte erneut auswählen.': 'Disconnected. Select the connection again.',
    'Verbindung geändert. Bitte erneut auswählen.': 'Connection changed. Select the connection again.',
    'Router-IPv4': 'Router IPv4',
    'Eine andere Geräteadresse im selben IPv4-Netz eintragen oder das Feld für die automatische Auswahl leeren.': 'Enter another device address on the same IPv4 network or clear the field for automatic selection.',
    'Gegenstelle': 'Test server',
    'IPv4-Adresse der iPerf3-Gegenstelle eingeben.': 'Enter the IPv4 address of the iPerf3 server.',
    'Gültige IPv4-Adresse eines anderen Geräts eingeben.': 'Enter a valid IPv4 address for another device.',
    'Download messen': 'Test download speed',
    'Download über IPv{}. Die Downloads können bis zu etwa {} MiB Nutzdaten übertragen, bei eigenen URLs oder älterem curl ggf. mehr. Fortfahren?': 'Download over IPv{}. These tests may transfer up to about {} MiB, or more with custom URLs or older versions of curl. Continue?',
    'Lokaler Durchsatz': 'Local throughput',
    'iPerf3 überträgt für je 10 Sekunden Daten von und zu {}. Nur mit eigener Gegenstelle testen. Fortfahren?': 'iPerf3 will transfer data to and from {} for 10 seconds each way. Use your own server. Continue?',
    'FRITZ!Box auswählen': 'Select FRITZ!Box',
    'Ist {} deine FRITZ!Box? Nach der Verbindungsprüfung sendet das Notebook {} Sekunden lang Testdaten über {} an diese Adresse.\n\n': 'Is {} your FRITZ!Box? After checking the connection, the laptop will send test data for {} seconds over {} to this address.\n\n',
    'Messung: {} · {} · {}': 'Testing {} · {} · {}',
    'Messung läuft': 'Testing',
    'Messung wird gestoppt …': 'Stopping test …',
    'Netzwerkadapter werden geprüft …': 'Checking network adapters …',
    'Netzwerkadapter werden erkannt …': 'Detecting network adapters …',
    'Verbindung vor der Messung prüfen …': 'Checking connection before the test …',
    'Adapterabfrage wird gestoppt …': 'Stopping adapter query …',
    'Adapterabfrage abgebrochen.': 'Adapter query cancelled.',
    ' · UNGÜLTIG': ' · INVALID',
    'Rohdaten fehlen oder sind ungültig.': 'Raw data is missing or invalid.',
    'UNGÜLTIGE MESSUNG – Adapterverbindung geändert. ': 'INVALID TEST – Adapter connection changed. ',
    'Messung abgebrochen – nicht gespeichert': 'Test cancelled without saving',
    'Unvollständige Messung verworfen. Neue Messung kann gestartet werden.': 'Incomplete results discarded. You can start a new test.',
    'Messung gestoppt. Frühere Messungen bleiben erhalten.': 'Test stopped. Previous results are still available.',
    'Abgebrochen': 'Cancelled',
    'Messfehler: ': 'Test error: ',
    'Messung fehlgeschlagen – nicht gespeichert': 'Test failed without saving',
    'Messfehler': 'Test error',
    'Gespeichert · ': 'Saved · ',
    'Speichern fehlgeschlagen: ': 'Could not save: ',
    'Noch keine Ping-Messung': 'No ping results yet',
    'Ping-Zeit in ms · Rot = keine Antwort': 'Ping time in ms · Red = no reply',
    '{} · Ø {} · {:.1f} % Verlust': '{} · Avg. {} · {:.1f}% loss',
    ' [ungültig]': ' [invalid]',
    ' [Altwert]': ' [legacy]',
    'Frühere Version': 'Earlier version',
    '{} von {} ausgewählt · Strg + Klick: einzeln · Umschalt + Klick: Bereich · Messort doppelklicken / F2: ändern · Entf: löschen': '{} of {} selected · Ctrl-click to select · Shift-click for a range · Double-click location or F2 to edit · Del to delete',
    'Name oder kurze Notiz': 'Name or short note',
    'Gib einen Namen in einer Zeile ein.': 'Enter a name on a single line.',
    'Messort konnte nicht gespeichert werden': 'Could not save location',
    'Messort gespeichert: ': 'Location saved: ',
    'Messungen löschen': 'Delete tests',
    '{} ausgewählte Messung(en) dauerhaft löschen?\n\nDie zugehörigen JSON-Dateien werden entfernt. Andere Messungen und exportierte Kopien bleiben unverändert.': 'Permanently delete the selected tests ({})?\n\nThis removes the associated JSON files. Other tests and exported copies are unaffected.',
    'Keine Messung geöffnet': 'No test open',
    'Nicht gemessen': 'Not measured',
    '{} Messung(en) gelöscht.': 'Tests deleted: {}.',
    'Löschen teilweise fehlgeschlagen': 'Some files could not be deleted',
    'Keine Messung vorhanden.': 'No results available.',
    'Router-Paketverlust IPv4': 'Router packet loss IPv4',
    'Router-Paketverlust IPv6': 'Router packet loss IPv6',
    'Router-Latenz IPv6': 'Router latency IPv6',
    'Router-Schwankung IPv6': 'Router jitter IPv6',
    'Internet-Paketverlust IPv6': 'Internet packet loss IPv6',
    'Internet-Ping IPv6': 'Internet ping IPv6',
    '1.1.1.1 Paketverlust': '1.1.1.1 packet loss',
    '8.8.8.8 Paketverlust': '8.8.8.8 packet loss',
    'Router-Latenz IPv4': 'Router latency IPv4',
    'Internet-Ping 1.1.1.1': 'Internet ping 1.1.1.1',
    'Internet-Ping 8.8.8.8': 'Internet ping 8.8.8.8',
    'Router-Latenzschwankung IPv4': 'Router jitter IPv4',
    'Internet-Download (Median / Altwert)': 'Internet download (median / legacy)',
    'Lokaler Download': 'Local download',
    'Empfangs-Linkrate': 'Receive link speed',
    'Sende-Linkrate': 'Transmit link speed',
    'HomeNetLens – Vergleich von {} Messungen': 'HomeNetLens – Compare {} tests',
    '{} ausgewählte Messungen im Vergleich': 'Comparing {} selected tests',
    'Ping = Hin- und Rückweg ab Notebook. Externe RTT enthält den lokalen Pfad. Fehlende Werte ≠ 0; Linkrate ≠ Durchsatz.': 'Ping measures round-trip time from your laptop. Internet pings include your local network. Link speed and actual throughput can differ.',
    'Messwerttabelle': 'Results table',
    'Messwert': 'Metric',
    '\nUNGÜLTIG': '\nINVALID',
    'Adaptertyp': 'Adapter type',
    'IPv4-Gateway': 'IPv4 gateway',
    'IPv6-Gateway': 'IPv6 gateway',
    '\n(Einzelserver, Altwert)': '\n(single server, legacy)',
    'Balkendiagramme': 'Bar charts',
    'Keine gültigen Messwerte': 'No valid readings',
    'Kleiner ist besser': 'Lower is better',
    'Höher ist besser (vergleichbare Testbedingungen vorausgesetzt)': 'Higher is better under comparable test conditions',
    'Näher an 0 dBm = stärkeres Signal; Skala −100 bis 0 dBm': 'Closer to 0 dBm means a stronger signal. Scale from −100 to 0 dBm',
    'Referenzen je Messung': 'Servers by test',
    'Referenzserver / Messwerte': 'Test server / results',
    'Download-Median: {}\nPing Ø: {} · Max.: {}\nICMP-Verlust: {}\nHTTPS bis TLS: {}\n{} Versuch(e)': 'Median download: {}\nAvg. ping: {} · Max: {}\nICMP loss: {}\nHTTPS to TLS: {}\nAttempts: {}',
    '\nIP-Wechsel – siehe Einzelversuche': '\nIP changed – see individual attempts',
    'Keine Server-Einzelwerte in der Auswahl.': 'No individual server readings in the selection.',
    'Ungültige Messung': 'Invalid test',
}


GERMAN_NOTES = {value: key for key, value in ENGLISH.items() if '{' not in key}


def main():
    global LANGUAGE
    LANGUAGE = read_language()
    if MISSING_GRAPHICS and (WINDOWS or getattr(sys, 'frozen', False) or not setup_graphics(MISSING_GRAPHICS)):
        raise SystemExit(1)
    # Manche Desktop-Starter lassen die Verzeichnisse für iw und ethtool aus.
    if not WINDOWS:
        os.environ['PATH'] = os.environ.get('PATH',os.defpath) + ':/usr/sbin:/sbin'
    while True:
        root = tk.Tk()
        # Tk's built-in dialog buttons use its own message catalogue.
        if root.tk.call('info', 'commands', '::msgcat::mclocale'):
            root.tk.call('::msgcat::mclocale', LANGUAGE)
        app = App(root)
        root.after(100, app.check_startup_tools)
        root.mainloop()
        if not app.restart_requested:
            break
        for timer in root.tk.splitlist(root.tk.call('after', 'info')):
            root.after_cancel(timer)
        root.destroy()
        # Tk objects must be collected here, before a new measurement worker can run GC.
        del app, root
        gc.collect()
        LANGUAGE = read_language()


def benchmark_ui(path):
    """Measure the visible UI with synthetic data, without reading user settings or the network."""
    global STORE, CONFIG, LANGUAGE
    saved = STORE, CONFIG, LANGUAGE
    samples = dict(history=[], details=[], settings=[], diagnostics=[], adapter=[])
    with tempfile.TemporaryDirectory(prefix='homenetlens-benchmark-') as directory:
        STORE = Path(directory) / 'history'
        CONFIG = STORE.parent / 'config.json'
        LANGUAGE = 'de'
        root = None
        try:
            started = monotonic()
            root = tk.Tk()
            ui = App(root, scan_on_start=False)
            lan = dict(dev='7', interface_name='Ethernet', type='LAN', ready=True, ssid='', bssid='',
                       source='192.0.2.2', ips=['192.0.2.2'], network4='192.0.2.0/24',
                       gateway='192.0.2.1', default4=True, gateway6='', default6=False, ips6=[])
            wifi = dict(lan, dev='21', interface_name='WLAN', type='WLAN', ssid='Example Wi-Fi',
                        source='198.51.100.2', ips=['198.51.100.2'], network4='198.51.100.0/24',
                        gateway='198.51.100.1')
            ui.apply_adapter_snapshot([lan, wifi])
            root.geometry('1050x715')
            root.update()
            startup_ms = (monotonic() - started) * 1000
            if not ui.map_canvas.winfo_ismapped():
                raise RuntimeError('UI benchmark requires a mapped window')
            for _ in range(10):
                for name, page in (('history', ui.history_page), ('details', ui.details),
                                   ('settings', ui.settings_page), ('diagnostics', ui.dash)):
                    started = monotonic()
                    ui.nav[str(page)].invoke()
                    root.update()
                    if ui.pages.select() != str(page):
                        raise RuntimeError('Navigation did not select the expected page')
                    samples[name].append((monotonic() - started) * 1000)
            for i in range(10):
                started = monotonic()
                ui.kinds['WLAN' if i % 2 == 0 else 'LAN'].invoke()
                root.update()
                samples['adapter'].append((monotonic() - started) * 1000)
            report = dict(version=APP_VERSION, platform=sys.platform,
                          tk_patchlevel=root.tk.call('info', 'patchlevel'),
                          window=[root.winfo_width(), root.winfo_height()],
                          startup_ui_ms=round(startup_ms, 2), samples_per_action=10,
                          measurements={name: dict(median_ms=round(statistics.median(values), 2),
                                                   max_ms=round(max(values), 2))
                                        for name, values in samples.items()})
        finally:
            if root is not None:
                for timer in root.tk.splitlist(root.tk.call('after', 'info')):
                    root.after_cancel(timer)
                root.destroy()
            STORE, CONFIG, LANGUAGE = saved
    Path(path).write_text(json.dumps(report, indent=2) + '\n', encoding='utf-8')


def check_package(path):
    """Smoke test the frozen GUI and bundled Windows command-line clients."""
    if MISSING_GRAPHICS:
        raise RuntimeError(f'Missing GUI runtime: {MISSING_GRAPHICS}')
    global STORE, CONFIG, LANGUAGE
    saved = STORE, CONFIG, LANGUAGE
    with tempfile.TemporaryDirectory(prefix='homenetlens-check-') as directory:
        STORE = Path(directory) / 'messungen'
        CONFIG = STORE.parent / 'referenzserver.json'
        root = tk.Tk()
        root.withdraw()
        try:
            LANGUAGE = 'en'
            window = App(root, scan_on_start=not WINDOWS)
            root.update_idletasks()
            if window.kinds['LAN'].cget('text').strip() != 'Ethernet':
                raise RuntimeError('Unexpected label in the packaged network map')
            report = {'version': APP_VERSION, 'title': root.title(), 'platform': sys.platform}
        finally:
            for timer in root.tk.splitlist(root.tk.call('after', 'info')):
                root.after_cancel(timer)
            root.destroy()
            STORE, CONFIG, LANGUAGE = saved
    if WINDOWS:
        report['clients'] = {}
        for name, flag, expected in (('iperf', '-v', IPERF2_VERSION),
                                     ('iperf3', '--version', r'iperf 3\.')):
            client = windows_tool(name)
            if not client:
                raise RuntimeError(f'Missing bundled client: {name}')
            rc, out, err = run([client, flag], 5)
            if rc or not re.search(expected, out+err, re.IGNORECASE):
                raise RuntimeError(f'Could not start bundled client {name}: {out}{err}')
            report['clients'][name] = (out+err).strip().splitlines()[0]
        report['adapter_count'] = len(adapters())
    destination = Path(path)
    destination.write_text(json.dumps(report, indent=2), encoding='utf-8')


if __name__ == '__main__':
    if len(sys.argv) == 3 and sys.argv[1] in ('--check-package', '--benchmark-ui'):
        try:
            action = check_package if sys.argv[1] == '--check-package' else benchmark_ui
            action(sys.argv[2])
        except Exception as exc:
            Path(sys.argv[2]).write_text(json.dumps({'error':str(exc)}), encoding='utf-8')
            raise SystemExit(1) from exc
    else:
        main()
