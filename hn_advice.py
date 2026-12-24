"""Local, read-only interpretation of HomeNetLens v2 reports. No GUI or network IO."""
from dataclasses import dataclass
from datetime import datetime
from math import isfinite


@dataclass(frozen=True)
class Finding:
    icon: str
    title: str
    detail: str
    certainty: str
    tone: str


@dataclass(frozen=True)
class Advice:
    headline: str
    action: str
    findings: tuple
    tone: str


def _number(value):
    return type(value) in (float, int) and isfinite(value) and value >= 0


def _probe(report, name):
    sample = (report.get('pings') or {}).get(name)
    if not isinstance(sample, dict):
        return None
    sent, received = sample.get('sent'), sample.get('received')
    if type(sent) is int and type(received) is int and sent > 0 and 0 <= received <= sent:
        return sample
    return None


def _targets(r):
    a = r.get('adapter') or {}
    local, remote = [], []
    if r.get('router4') or a.get('gateway') or _probe(r, 'Router'):
        local.append('Router')
    if a.get('gateway6') or _probe(r, 'Router IPv6'):
        local.append('Router IPv6')
    if r.get('mode') in ('quick', 'ping', 'download'):
        if a.get('default4', bool(a.get('gateway'))) or any(_probe(r,k) for k in ('Internet','Internet 2')):
            remote.extend(('Internet', 'Internet 2'))
        if (a.get('default6') and a.get('ips6')) or _probe(r, 'Internet IPv6'):
            remote.append('Internet IPv6')
    return local, remote


def _totals(report, keys):
    samples = [p for k in keys if (p := _probe(report, k))]
    return sum(p['received'] for p in samples), sum(p['sent'] for p in samples), len(samples)


def _fmt(number, lang):
    value = f'{number:.1f}'.removesuffix('.0')
    return value.replace('.', ',') if lang == 'de' else value


def explain(r, lang='de'):
    """Keep factual observations separate from possible causes and the next step."""
    def t(de, en):
        return de if lang == 'de' else en
    rows = []
    home = t('Heimnetz', 'Home network')
    def add(icon, title, detail, certainty='confirmed', tone='ok'):
        rows.append(Finding(icon, title, detail, certainty, tone))
    def result(title, action, tone='warn'):
        return Advice(title, action, tuple(rows), tone)
    if not r.get('valid'):
        add('alert', t('Messung ungültig', 'Invalid test'),
            t('Die Verbindung hat sich während des Tests geändert. Diese Werte werden nicht verglichen.',
              'The connection changed during the test. These results are excluded from comparisons.'), 'unclear', 'warn')
        return result(t('Verbindung erneut prüfen', 'Check the connection again'),
                      t('Aktualisiere die Adapter und wiederhole den Test, ohne die Verbindung zu wechseln.',
                        'Refresh the adapters and repeat the test without switching connections.'))
    a = r.get('adapter') or {}
    wifi = a.get('type') == 'WLAN'
    if a.get('ready') is False:
        add('wifi' if wifi else 'lan', home, t('Der gewählte Anschluss war nicht verbunden.',
            'The selected adapter was disconnected.'), tone='warn')
        return result(t('Keine Verbindung', 'No connection'),
                      t('Verbinde dich mit dem WLAN und starte erneut.', 'Connect to Wi-Fi and try again.') if wifi else
                      t('Prüfe beide Kabelenden und aktualisiere die Adapter.', 'Check both ends of the cable and refresh the adapters.'))
    mode, values = r.get('mode'), r.get('values') or {}
    local, remote = _targets(r)
    got, sent, tested = _totals(r, local)
    answers, requests, checked = _totals(r, remote)
    lag = any(values.get(k, {}).get('status') == 'WARNUNG' for k in ('latency','latency6','jitter','jitter6'))
    weak = wifi and values.get('signal', {}).get('status') in ('WARNUNG','KRITISCH')
    counters = r.get('counter_changes') or {}
    errors = any(counters.get(k, 0) for k in ('rx_errors', 'tx_errors'))
    limited = values.get('link', {}).get('status') in ('WARNUNG', 'KRITISCH')
    clean = bool(sent and got == sent and tested == len(local) and not lag)
    if sent:
        text = t(f'Der Router hat {got} von {sent} Pings beantwortet.', f'The router answered {got} of {sent} pings.')
        if tested != len(local):
            text += t(' Eine weitere Routerprüfung blieb offen.', ' Another router test was inconclusive.')
        if lag:
            text += t(' Die Antworten waren langsam oder unregelmäßig.', ' Replies were slow or uneven.')
        if all(counters.get(k) == 0 for k in ('rx_errors', 'tx_errors')):
            text += t(' Der LAN-Adapter meldete keine neuen Fehler.', ' The Ethernet adapter reported no new errors.')
        add('router', home, text, tone='ok' if clean else 'warn')
    else:
        add('router', home, t('Für den Router liegt kein verwertbarer Ping-Test vor.',
                              'No usable router ping result is available.'), 'unclear', 'neutral')
    if weak:
        add('wifi', t('WLAN-Signal', 'Wi-Fi signal'),
            t('Das schwache Signal kann die Verbindung beeinträchtigen.', 'The weak signal may affect the connection.'),
            'likely', 'warn')
    if errors or limited:
        add('lan', t('LAN-Anschluss', 'Ethernet link'),
            t('Der Adapter meldete neue Fehler. Die Ursache ist noch offen.', 'The adapter reported new errors. The cause is unknown.')
            if errors else t('Die Verbindung zum nächsten Gerät ist eingeschränkt.', 'The link to the next device is limited.'), tone='warn')
    affected = []
    preflight = r.get('ping_preflight') or {}
    skipped = [k for k in remote if preflight.get(k,{}).get('status') in ('unanswered','unavailable')]
    expected = len(remote)-len(skipped)
    if remote:
        if requests:
            text = t(f'{answers} von {requests} Pings wurden beantwortet.',
                     f'{answers} of {requests} pings received a reply.')
            if answers < requests:
                affected = [k for k in remote if (p := _probe(r,k)) and p['received'] < p['sent']]
                if len(affected) == 1 and checked > 1:
                    name = {'Internet':'1.1.1.1', 'Internet 2':'8.8.8.8', 'Internet IPv6':'2606:4700:4700::1111'}[affected[0]]
                    text += t(f' Nur bei {name} fehlten Antworten.', f' Only {name} missed replies.')
                if clean and len(affected) > 1:
                    text += t(' Der Router antwortete zuverlässig. Die Ursache kann auf dem weiteren Weg oder bei den Servern liegen.',
                              'The router replied consistently. The issue could be further along the path or at the servers.')
                else:
                    text += t(' Manche Server begrenzen Pings. Ob auch andere Daten verloren gingen, ist unklar.',
                              'Some servers limit pings. It is unclear whether other traffic was affected.')
            if skipped:
                text += t(f' {len(skipped)} weitere Ziele wurden nach der Vorprüfung übersprungen.',
                          f' {len(skipped)} other targets were skipped after preflight.')
            if checked < expected:
                text += t(' Weitere Ziele waren nicht auswertbar.', ' Other targets could not be evaluated.')
            good = answers == requests and checked == expected
            add('globe', 'Internet', text, 'confirmed' if good else 'unclear',
                ('neutral' if skipped else 'ok') if good else 'warn')
        else:
            text = (t('Kein Internetziel antwortete verwertbar in der Vorprüfung. Ein Paketverlust wurde nicht berechnet.',
                      'No internet target returned a usable preflight reply. Packet loss was not calculated.')
                    if skipped and not expected else
                    t('Kein Internet-Ping ließ sich auswerten.', 'No internet ping could be evaluated.'))
            add('globe', 'Internet', text, 'unclear', 'neutral')
    elif mode in ('quick', 'ping', 'download'):
        add('globe', 'Internet', t('Es gab keine nutzbare Internetroute.', 'No usable internet route was available.'), 'unclear', 'neutral')
    download = r.get('download_requested', mode == 'download')
    stats = r.get('server_stats') or {}
    speed, target = stats.get('median'), r.get('target_mbps')
    slow = _number(speed) and _number(target) and target > 0 and speed < .8 * target
    limited_data = not _number(speed) or (stats.get('valid') or 0) < 2
    excluded = stats.get('skipped',0)+stats.get('failed',0)
    if download:
        if _number(speed):
            rate = _fmt(speed,lang)
            if _number(target) and target > 0:
                goal = _fmt(target,lang)
                text = t(f'{rate} Mbit/s gemessen, dein Vergleichswert liegt bei {goal} Mbit/s.',
                         f'Measured {rate} Mbit/s against your target of {goal} Mbit/s.')
            else:
                text = t(f'Gemessen wurden {rate} Mbit/s.', f'Measured {rate} Mbit/s.')
            if limited_data:
                text += t(' Mit nur einem Server ist das Ergebnis eingeschränkt aussagekräftig.',
                          'A result from just one server is less conclusive.')
            elif values.get('download',{}).get('status') == 'WARNUNG':
                text += t(' Einzelne Ergebnisse fehlen oder weichen ab.', ' Some results are missing or inconsistent.')
        else:
            text = t('Kein Server lieferte einen verwertbaren Messwert.', 'No server returned a usable result.')
        if excluded:
            text += t(f' {excluded} Server ohne gültigen Messwert wurden ausgeschlossen.',
                      f' {excluded} servers without valid results were excluded.')
        add('pulse', 'Download', text, 'unclear' if limited_data else 'confirmed',
            'neutral' if limited_data and 'skipped' in stats else
            'warn' if slow or limited_data or values.get('download',{}).get('status') == 'WARNUNG' else 'ok')
    if mode in ('fritz', 'iperf'):
        keys = ['tcp_up'] if mode == 'fritz' else ['tcp_up', 'tcp_down']
        complete = all(values.get(k, {}).get('status') == 'INFO' for k in keys)
        text = ' · '.join(('Upload' if k == 'tcp_up' else 'Download') + ' ' + values.get(k,{}).get('value','—') for k in keys)
        add('pulse', t('Lokaler Durchsatz', 'Local throughput'), text, 'confirmed' if complete else 'unclear', 'ok' if complete else 'warn')
        if not complete:
            return result(t('Durchsatztest unvollständig', 'Incomplete throughput test'),
                          t('Prüfe, ob der Messpunkt an der FRITZ!Box aktiviert ist.', 'Check that testing is enabled on the FRITZ!Box.')
                          if mode == 'fritz' else t('Prüfe die Adresse und starte iPerf3 auf der Gegenstelle.', 'Check the address and start iPerf3 on the other device.'))
    if errors or limited:
        return result(t('LAN-Anschluss prüfen', 'Check the Ethernet connection'),
                      t('Teste zuerst ein anderes Kabel, dann einen anderen Routeranschluss. Ändere jeweils nur eine Sache.',
                        'Try another cable, then a different router port. Change one thing at a time.'))
    if weak:
        return result(t('WLAN-Empfang prüfen', 'Check Wi-Fi reception'),
                      t('Wiederhole den Test näher am Router. Vergleiche anschließend mit einem LAN-Kabel.',
                        'Repeat the test closer to the router. Then compare with an Ethernet cable.'))
    if not sent or not got or tested != len(local):
        return result(t('Routertest nicht eindeutig', 'Router test inconclusive'),
                      t('Prüfe die Routeradresse. Manche Router beantworten nicht alle Pings. Wiederhole den Test.',
                        'Check the router address. Some routers limit ping replies. Repeat the test.'))
    if not clean:
        return result(t('Antworten vom Router auffällig', 'Unusual router replies'),
                      t('Wiederhole den Test direkt am Router. Prüfe, ob die Aussetzer auch über LAN auftreten.',
                        'Repeat the test next to the router. Check if the issue also occurs over Ethernet.') if wifi else
                      t('Wiederhole „Nur Heimnetz“. Bleiben die Aussetzer, teste einen anderen LAN-Anschluss.',
                        'Repeat the home network test. If the issue persists, try a different Ethernet port.'))
    if mode in ('quick','ping','download') and not requests:
        if skipped and _number(speed):
            if limited_data or slow or values.get('download',{}).get('status') == 'WARNUNG':
                return result(t('Internet erreichbar, weitere Prüfungen offen', 'Internet reachable, further checks needed'),
                              t('Der Download war möglich. Prüfe die Geschwindigkeit bei Bedarf mit weiteren erreichbaren Servern.',
                                'The download was possible. Check its speed with more reachable servers if needed.'))
            return result(t('Internet per Download erreichbar, Pingtest offen', 'Internet reachable by download, ping test inconclusive'),
                          t('Die Downloadmessung liefert einen gültigen Messwert. Die Ping-Ziele waren nicht prüfbar.',
                            'The download produced a valid measurement. The ping targets could not be tested.'), 'ok')
        return result(t('Router erreichbar, Internettest offen', 'Router reachable, internet test inconclusive'),
                      t('Öffne eine Webseite und prüfe unter „Details“ die Rohdaten des Internettests.',
                        'Open a website and check the raw internet test results in Details.'))
    if requests and not answers:
        return result(t('Kein Internetziel antwortete auf Pings', 'No internet target answered pings'),
                      t('Öffne eine Webseite. Lädt sie normal, können Ping-Antworten blockiert sein. Prüfe sonst ein zweites Gerät.',
                        'Open a website. If it loads normally, ping replies may be blocked. Otherwise check a second device.'))
    if requests and (answers < requests or checked < expected):
        if checked == expected and checked > 1 and len(affected) == 1:
            return result(t('Auffälligkeit bei einem Internetziel', 'One internet target had missing replies'),
                          t('Die anderen Ziele haben geantwortet. Wiederhole den Test später, bevor du Einstellungen änderst.',
                            'Other targets answered. Repeat the test later before changing any settings.'))
        return result(t('Router erreichbar, einige Internetantworten fehlen', 'Router reachable, some internet replies missing'),
                      t('Wiederhole den Test später. Wenn auch Webseiten stocken, vergleiche mit einem zweiten Gerät am selben Router.',
                        'Repeat later. If websites also load slowly, compare with another device on the same router.'))
    if download and (limited_data or slow or values.get('download',{}).get('status') == 'WARNUNG'):
        if limited_data and 'skipped' in stats:
            return result(t('Internet erreichbar, Downloadmessung eingeschränkt', 'Internet reachable, download measurement limited'),
                          t('Teste bei Bedarf später mit weiteren erreichbaren Referenzservern. Die fehlenden Werte belegen keine Leitungsstörung.',
                            'Try more reachable reference servers later if needed. Missing results do not establish a connection fault.'))
        return result(t('Download erneut prüfen', 'Check download speed again'),
                      t('Wähle mehrere Referenzserver und pausiere andere Downloads während der Messung.',
                        'Choose several reference servers and pause other downloads during the test.'))
    if mode == 'local':
        return result(t('Heimnetz unauffällig', 'Home network looks good'),
                      t('Der Internetzugang wurde nicht geprüft. Wähle dafür die Schnelldiagnose.',
                        'Internet access was not tested. Use Quick check to include it.'), 'ok')
    if skipped or excluded:
        return result(t('Geprüfte Verbindungen unauffällig', 'Measured connections look good'),
                      t('Einige Referenzen wurden übersprungen. Die verfügbaren Messwerte zeigen keine Auffälligkeiten.',
                        'Some references were skipped. The available measurements show no issues.'), 'ok')
    return result(t('Keine Auffälligkeiten im Test', 'No issues detected during this test'),
                  t('Du musst aktuell nichts ändern. Wiederhole den Test, wenn die Störung wieder auftritt.',
                    'No changes are needed right now. Repeat the test when the problem occurs again.'), 'ok')


def _identity(r):
    a = r.get('adapter') or {}
    return (str(r.get('label', '')).strip().casefold(), r.get('mode'), r.get('count'),
            r.get('download_requested', r.get('mode') == 'download'),
            a.get('type'), a.get('guid') or a.get('dev'), a.get('ssid'), a.get('network4'),
            r.get('router4') or a.get('gateway'), a.get('gateway6'), _targets(r))


def _differences(old, new, lang):
    """Only compare complete series with the same targets, counts and timeouts."""
    changes = []
    for keys, label in zip(_targets(new), ('Router', 'Internet')):
        if not keys:
            continue
        before, after = _totals(old, keys), _totals(new, keys)
        if before[2] != len(keys) or before[1:] != after[1:]:
            continue
        if any((_probe(old,k)['sent'], _probe(old,k).get('timeout_ms',800)) !=
               (_probe(new,k)['sent'], _probe(new,k).get('timeout_ms',800)) for k in keys):
            continue
        unit = 'Antworten' if lang == 'de' else 'replies'
        changes.append(f'{label}  {before[0]}/{before[1]} → {after[0]}/{after[1]} {unit}')
    def sources(report):
        return sorted(row.get('url','') for row in report.get('servers',[]) if _number(row.get('median')))
    a, b = (r.get('server_stats') or {} for r in (old,new))
    if (_number(a.get('median')) and _number(b.get('median')) and
            old.get('download_family') == new.get('download_family') and
            sources(new) and sources(new) == sources(old)):
        changes.append(f"Download  {_fmt(a['median'],lang)} → {_fmt(b['median'],lang)} Mbit/s")
    return changes


def wifi_comparison(current, history, lang='de'):
    """Look for a clean wired reference, without inferring a fault from different sites."""
    a = current.get('adapter') or {}
    if (not current.get('valid') or a.get('type') != 'WLAN' or not current.get('label')
            or current['label'] in ('Mein Messort','My location') or not current.get('router4')):
        return None
    wifi = _probe(current, 'Router')
    if not wifi or wifi['sent'] == wifi['received']:
        return None
    try:
        now = datetime.fromisoformat(current['time'])
    except (KeyError, ValueError, TypeError):
        return None
    for r in history:
        try:
            lan = _probe(r,'Router')
            age = (now - datetime.fromisoformat(r['time'])).total_seconds()
            if (r.get('valid') and 0 < age <= 86400 and r['adapter']['type']=='LAN'
                    and r['label']==current['label'] and r['mode']==current['mode']
                    and r.get('router4')==current['router4'] and r.get('download_requested')==current.get('download_requested')
                    and lan and lan['sent']==lan['received']==wifi['sent']
                    and lan.get('timeout_ms',800)==wifi.get('timeout_ms',800)):
                return Finding('wifi', 'WLAN' if lang=='de' else 'Wi-Fi',
                               ('Über LAN kamen am selben Messort alle IPv4-Antworten vom Router an. Prüfe zuerst den WLAN-Empfang.'
                                if lang=='de' else 'The router answered every IPv4 ping over Ethernet at this location. Check Wi-Fi reception first.'),
                               'likely','warn')
        except (KeyError, TypeError, ValueError, AttributeError):
            continue
    return None


def previous_test(current, history, lang='de'):
    """Return the latest usable earlier test and plain-language before/after values."""
    if not current.get('valid') or not current.get('mode'):
        return None, []
    try:
        when = datetime.fromisoformat(current['time'])
    except (ValueError, KeyError, TypeError):
        return None, []
    identity = _identity(current)
    if not identity[0] or not identity[5]:
        return None, []
    best, previous, changes = None, None, []
    for candidate in history:
        try:
            if not candidate.get('valid') or candidate is current:
                continue
            stamp = datetime.fromisoformat(candidate['time'])
            if stamp >= when or (best and stamp <= best) or _identity(candidate) != identity:
                continue
            diff = _differences(candidate, current, lang)
            if diff:
                best, previous, changes = stamp, candidate, diff
        except (ValueError, KeyError, TypeError, AttributeError):
            continue  # Older or incomplete history files are not comparison baselines.
    return previous, changes


def metric_help(key, lang='de'):
    de = lang == 'de'
    if key.startswith(('local_loss', 'internet_loss')):
        return ('Der Prozentwert zeigt, wie viele Ping-Anfragen ohne Echo blieben. Bei 50 Anfragen entspricht eine fehlende Antwort 2 %. Manche Geräte begrenzen Pings. Der Wert allein beweist keinen Fehler am Kabel oder beim Anbieter.' if de else
                'This is the percentage of pings with no echo. One missed reply out of 50 equals 2%. Some devices limit replies. This result alone cannot identify a cable or provider fault.')
    if key.startswith(('latency', 'internet_latency')):
        return ('Ein Ping misst die Zeit für den Hin- und Rückweg einer Anfrage in Millisekunden. Der Durchschnitt enthält nur beantwortete Anfragen. Große Verzögerungen können Gespräche und Spiele stören.' if de else
                'A ping measures the round trip in milliseconds. The average includes only successful replies. Long delays can disrupt calls and games.')
    if key.startswith('jitter'):
        return ('Die Schwankung zeigt, wie stark sich aufeinanderfolgende Ping-Zeiten unterscheiden. Gleichmäßige Antwortzeiten sind besonders für Videoanrufe wichtig.' if de else
                'Jitter measures changes between consecutive ping times. Steady response times are especially important for video calls.')
    if key == 'signal':
        return ('Die Signalstärke zeigt, wie gut dein Notebook das WLAN empfängt. Bei negativen dBm-Werten ist −50 stärker als −75. Teste zum Vergleich näher am Router.' if de else
                'Signal strength shows how well the laptop receives Wi-Fi. In dBm, −50 is stronger than −75. Compare with a test closer to the router.')
    if key == 'link':
        return ('Die Linkrate ist die ausgehandelte Geschwindigkeit bis zum nächsten Gerät. Auch bei 1.000 Mbit/s am LAN-Anschluss kann dein Internettarif langsamer sein.' if de else
                'Link speed is the negotiated rate to the next device. A 1,000 Mbit/s Ethernet connection can still have a slower internet plan.')
    if key in ('rx_errors', 'tx_errors'):
        return ('Der Adapter zählt Fehler beim Empfangen und Senden während des Tests. Auch andere Programme nutzen diesen Anschluss. Wiederholen sich Fehler, prüfe Kabel und Anschluss einzeln.' if de else
                'The adapter counts receive and transmit errors during the test, including other applications’ traffic. If errors repeat, check the cable and port separately.')
    if key == 'download':
        return ('HomeNetLens lädt Testdaten von Referenzservern. Der mittlere Wert der gültigen Serverergebnisse wird mit deinem eingestellten Tarif verglichen. Ein einzelner Server kann selbst ausgelastet sein.' if de else
                'HomeNetLens downloads sample data and compares the median of valid server results with your target. A single server can be busy.')
    if key in ('tcp_up','tcp_down'):
        return ('Der lokale Durchsatz zeigt, wie viele Daten pro Sekunde zum zweiten Gerät oder zurück übertragen wurden. Er sagt nichts über die Geschwindigkeit deines Internetanschlusses aus.' if de else
                'Local throughput measures transfers to or from another device on your network. It does not measure internet speed.')
    raise KeyError(key)
