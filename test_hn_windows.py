"""Regression tests for the Windows adapter contract without changing the host network."""
import base64
import ipaddress
import json
from pathlib import Path
import sys
import unittest
from unittest.mock import patch

import homenetlens as app
import hn_windows


def windows_fixture():
    return {
        'interfaces': [
            dict(index=7, name='Ethernet', medium=6, physicalMedium=14, hardware=True,
                 operational=1, admin=1, guid='{00000000-0000-0000-0000-000000000001}'),
            dict(index=21, name='WLAN', medium=71, physicalMedium=9, hardware=True,
                 operational=1, admin=1, guid='{00000000-0000-0000-0000-000000000002}'),
        ],
        'addresses': [dict(InterfaceIndex=7, IPAddress='192.0.2.3', PrefixLength=24),
                      dict(InterfaceIndex=21, IPAddress='2001:db8::14', PrefixLength=64),
                      dict(InterfaceIndex=21, IPAddress='fe80::5%21', PrefixLength=64)],
        'defaults': [dict(InterfaceIndex=7, DestinationPrefix='0.0.0.0/0', NextHop='192.0.2.1'),
                     dict(InterfaceIndex=21, DestinationPrefix='::/0', NextHop='fe80::1%21')],
    }


class WindowsDiagnostics(unittest.TestCase):
    def setUp(self):
        platform = patch.object(app, 'WINDOWS', True)
        platform.start()
        self.addCleanup(platform.stop)

    def test_adapter_snapshot_preserves_ipv6_only_and_wifi(self):
        lan, wifi = hn_windows.decode_snapshot(windows_fixture(), lambda guid: {'ssid': 'Example Wi-Fi'})
        self.assertEqual((lan['dev'], app.adapter_display(lan), lan['network4']), ('7', 'Ethernet', '192.0.2.0/24'))
        self.assertEqual((wifi['type'], wifi['source'], wifi['ips6'], wifi['gateway6']),
                         ('WLAN', '', ['2001:db8::14'], 'fe80::1'))
        self.assertTrue(app.internet6(wifi))
        self.assertEqual(wifi['ssid'], 'Example Wi-Fi')
        self.assertEqual(wifi['status'], 'Nur IPv6')

    def test_route_requires_both_rows_on_the_requested_interface(self):
        commands = []
        rows = [dict(InterfaceIndex=7, IPAddress='192.0.2.3'), dict(InterfaceIndex=7, NextHop='0.0.0.0')]
        def runner(args, timeout):
            commands.append(base64.b64decode(args[-1]).decode('utf-16-le'))
            return 0, json.dumps(rows), ''
        valid, _ = hn_windows.lookup_route(runner, '7', '192.0.2.5', '192.0.2.3')
        self.assertEqual(valid['gateway'], '')
        self.assertIn('-InterfaceIndex 7', commands[-1])
        rows[1]['InterfaceIndex'] = 21
        invalid, _ = hn_windows.lookup_route(runner, '7', '192.0.2.5', '192.0.2.3', constrain=False)
        self.assertEqual(invalid, {})
        self.assertNotIn('-InterfaceIndex 7', commands[-1])
        with self.assertRaises(ValueError):
            hn_windows.lookup_route(runner, '7', "192.0.2.5'; Get-Host", None)

    def test_ping_refuses_an_unconfirmed_effective_route(self):
        with patch.object(app, 'route_details', return_value=({'prefsrc': '192.0.2.3'}, '')), \
                patch.object(hn_windows, 'lookup_route', return_value=({}, 'Other adapter')), \
                patch.object(hn_windows, 'echo_samples') as echo:
            self.assertIsNone(app.ping('7', '192.0.2.5', 3)[0])
            echo.assert_not_called()

    def test_ping_and_download_keep_their_source(self):
        good = {'prefsrc': '192.0.2.3', 'gateway': ''}
        with patch.object(hn_windows, 'lookup_route', return_value=(good, '')), \
                patch.object(hn_windows, 'echo_samples', return_value=[2.0, None, 4.0]) as echo:
            samples, _ = app.ping('7', '192.0.2.5', 3)
            self.assertAlmostEqual(samples['loss'], 100/3)
            self.assertEqual(samples['avg'], 3)
            self.assertEqual(echo.call_args.args[:4], ('7', '192.0.2.5', '192.0.2.3', 3))
        transfer = dict(bytes=4_000_000, elapsed=2, partial=False, status=200, acceptable=True,
                        remote_ip='192.0.2.9', https_ms=10)
        with patch.object(hn_windows, 'transfer', return_value=transfer) as read, \
                patch.object(app, 'ping', return_value=(samples, '')):
            result = app.download('7', ['192.0.2.3'], 'https://example.test/a', '192.0.2.3')
        self.assertEqual(result['mbps'], 16)
        self.assertEqual(read.call_args.args[:2], ('7', ['192.0.2.3']))

    def test_iperf3_validates_route_and_reported_socket_endpoints(self):
        result = {'start': {'connected': [{'local_host': '192.0.2.3', 'remote_host': '192.0.2.5'}]},
                  'end': {'sum_received': {'bits_per_second': 8_000_000}}}
        with patch.object(hn_windows, 'lookup_route', return_value=({'gateway': ''}, '')), \
                patch.object(app, 'windows_tool', return_value='iperf3.exe'), patch.object(app, 'run') as run:
            run.side_effect = lambda *a: (0, json.dumps(result), '')
            self.assertEqual(app.iperf('7', '192.0.2.3', '192.0.2.5', True)[0], 8)
            self.assertEqual(run.call_args.args[0][-1], '-R')
            result['start']['connected'][0]['local_host'] = '192.0.2.8'
            self.assertIsNone(app.iperf('7', '192.0.2.3', '192.0.2.5', False)[0])

    def test_fritz_client_uses_the_matching_ipv4_address(self):
        lan, _ = hn_windows.decode_snapshot(windows_fixture(), lambda guid: {})
        csv = '20261214123254,192.0.2.3,39289,192.0.2.1,4711,1,0.0-10.0,10000000,8000000'
        with patch.object(hn_windows, 'lookup_route', return_value=({'gateway': ''}, '')), \
                patch.object(app, 'iperf2_path', return_value='iperf.exe'), \
                patch.object(app, 'run', side_effect=[(0, 'iperf 2.2.2 (11 November 2026) pthreads (community)', ''), (0, csv, '')]) as run:
            self.assertEqual(app.fritz_throughput(lan, '192.0.2.1')[0], 8)
            args = run.call_args.args[0]
            self.assertEqual(args[:5], ['iperf.exe', '-c', '192.0.2.1', '-B', '192.0.2.3'])
            self.assertIn('4711', args)

    def test_settings_location_is_independent_of_exe_location(self):
        with patch.dict(app.os.environ, LOCALAPPDATA=str(Path.home() / 'profile')):
            self.assertEqual(app.data_directory(), Path.home() / 'profile' / 'HomeNetLens')

    @unittest.skipUnless(sys.platform == 'win32', 'requires Windows IP Helper')
    def test_windows_icmp_native_loopback(self):
        samples = hn_windows.echo_samples('1', '127.0.0.1', '127.0.0.1', 1, lambda delay: None, lambda: None)
        self.assertEqual(len(samples), 1)
        self.assertIsNotNone(samples[0])
        samples6 = hn_windows.echo_samples('1', '::1', '::1', 1, lambda delay: None, lambda: None)
        self.assertIsNotNone(samples6[0])
        self.assertEqual(ipaddress.ip_address(bytes(hn_windows.address6('fe80::1', 21).address)),
                         ipaddress.ip_address('fe80::1'))
