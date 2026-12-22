"""Regression tests for the Windows adapter contract without changing the host network."""
import base64
import gc
import tempfile
import threading
import time
import ipaddress
import json
import struct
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

    def simulate_ping(self, target, responses):
        source = '2001:db8::14' if ':' in target else '192.0.2.3'
        route = {'prefsrc': source, 'gateway': ''}
        replies = iter(responses)
        timeouts, closed = [], []
        def send(*args):
            timeouts.append(args[-1])
            status, rtt = next(replies)
            if rtt is None:
                error.return_value = status
                return 0
            struct.pack_into('<II', args[-3], 28 if ':' in target else 4, status, rtt)
            return 1
        functions = (lambda: 7, lambda: 7, closed.append, send, send)
        with patch.object(hn_windows, 'lookup_route', return_value=(route, '')), \
                patch.object(hn_windows, 'icmp_functions', return_value=functions), \
                patch.object(hn_windows.ct, 'get_last_error', create=True) as error, \
                patch.object(hn_windows.ct, 'set_last_error', create=True), patch.object(app, 'pause'):
            result, raw = app.ping('7', target, len(responses))
        self.assertEqual(closed, [7])
        return result, raw, timeouts

    def test_internet_ping_records_timeouts_and_late_replies_without_retries(self):
        for target in ('1.1.1.1', '8.8.8.8', app.INTERNET6):
            with self.subTest(target=target):
                result, raw, timeouts = self.simulate_ping(target, [(0, 27), (11010, None), (0, 932), (0, 0)])
                self.assertEqual(timeouts, [2000] * 4)
                self.assertEqual(result['samples'], [27, None, 932, 0])
                self.assertEqual(result['loss'], 25)
                self.assertEqual([(e['sequence'], e['status']) for e in result['icmp_events']],
                                 [(2, 11010), (3, 0)])
                self.assertIn('11010', raw)
                with patch.object(app, 'LANGUAGE', 'de'):
                    self.assertIn('1 von 4 ohne Antwort nach 2000 ms', app.internet_ping_note(result, ''))

    def test_unreachable_and_timeout_are_distinguishable(self):
        result, raw, _ = self.simulate_ping('1.1.1.1', [(11003, 0), (11010, 0), (0, 28)])
        self.assertEqual(result['received'], 1)
        self.assertIn('11003', raw)
        self.assertIn('11010', raw)
        with patch.object(app, 'LANGUAGE', 'en'):
            self.assertIn('Timeouts: 1', app.internet_ping_note(result, ''))

    def test_bad_destination_and_api_errors_do_not_become_packet_loss(self):
        for status in (11018, 11008, 5):
            result, raw, timeouts = self.simulate_ping('8.8.8.8', [(0, 25), (status, None)])
            self.assertIsNone(result)
            self.assertIn(str(status), raw)
            self.assertEqual(timeouts, [2000, 2000])

    def test_router_keeps_local_timeout_and_legacy_reports_have_no_invented_reason(self):
        result, raw, timeouts = self.simulate_ping('192.0.2.1', [(0, 1), (11010, None)])
        self.assertEqual(timeouts, [800, 800])
        self.assertEqual(result['loss'], 50)
        self.assertEqual(app.internet_ping_note(app.ping_result([None, 1]), 'legacy'), 'legacy')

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


@unittest.skipIf(bool(app.MISSING_GRAPHICS), 'requires Tk and Pillow')
class WindowsInterfaceTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        context = patch.multiple(app, WINDOWS=True, LANGUAGE='en', STORE=Path(temp.name) / 'history',
                                 CONFIG=Path(temp.name) / 'config.json', missing_tools=lambda _: [])
        context.start()
        self.addCleanup(context.stop)
        try:
            self.root = app.tk.Tk()
        except app.tk.TclError as exc:
            self.skipTest(str(exc))
        self.root.attributes('-alpha', 0)
        self.addCleanup(self.destroy_window)
        self.ui = app.App(self.root, scan_on_start=False)
        self.root.geometry('1050x715')
        self.items = list(hn_windows.decode_snapshot(windows_fixture(), lambda guid: {'ssid': 'Example Wi-Fi'}))
        self.ui.apply_adapter_snapshot(self.items)
        self.root.update()

    def destroy_window(self):
        try:
            for timer in self.root.tk.splitlist(self.root.tk.call('after', 'info')):
                self.root.after_cancel(timer)
            self.root.destroy()
        except app.tk.TclError:
            pass
        self.ui = None
        self.root = None
        gc.collect()

    def wait_for(self, condition, timeout=4):
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            self.root.update()
            if condition():
                return
            time.sleep(.01)
        self.fail('Timed out waiting for the UI to process its worker result')

    def test_windows_uses_standard_button_layout_with_state_colors(self):
        style = app.ttk.Style(self.root)
        for name in ('Nav', 'Active', 'Action', 'Main', 'Halt', 'Quiet'):
            self.assertEqual(style.layout(name + '.TButton'), style.layout('TButton'))
            self.assertNotIn(name, self.ui.art)
        self.assertEqual(style.lookup('Main.TButton', 'background'), app.TEAL)
        self.assertNotEqual(style.lookup('Main.TButton', 'background', ('disabled',)), app.TEAL)
        self.assertTrue(self.ui.kinds['LAN'].cget('image'))

    def test_windows_explanation_after_measurement_and_history(self):
        ui = self.ui
        self.root.geometry('850x620')
        self.root.update()
        a = self.items[0]
        result = dict(version=2, app_version='3.0.2', language='en', time='2026-12-22T17:00:00+01:00',
                      label='Office', mode='quick', count=50, valid=True, adapter=a, source=a['source'],
                      router4=a['gateway'], download_requested=False, summary='Test', values={},
                      pings={k:app.ping_result([2]*50) for k in ('Router','Internet','Internet 2')})
        previous = dict(result, time='2026-12-21T17:00:00+01:00')
        app.STORE.mkdir(exist_ok=True)
        (app.STORE / 'before-v2.json').write_text(json.dumps(previous), encoding='utf-8')
        ui.load_history()
        with patch.object(app,'adapters',return_value=self.items), patch.object(app,'measure',return_value=result):
            ui.go.invoke()
            self.wait_for(lambda: not ui.busy and ui.current is not None)
        self.assertEqual(ui.pages.select(),str(ui.advice_page))
        self.assertEqual(ui.previous_report['time'],previous['time'])
        with patch.object(app,'Comparison') as compare:
            ui.advice_previous.invoke()
            compare.assert_called_once()
        ui.show_readings()
        self.root.update()
        self.assertTrue(ui.explain_button.winfo_ismapped())
        self.assertEqual(ui.explain_button.winfo_height(),ui.explain_button.winfo_reqheight())
        with patch.object(app.messagebox,'showinfo') as dialog:
            ui.help_buttons['internet_loss'].invoke()
            self.assertIn('pings',dialog.call_args.args[1])
        ui.explain_button.invoke()
        self.root.update()
        self.assertEqual(ui.pages.select(),str(ui.advice_page))
        ui.hist.selection_set(str(app.STORE / 'before-v2.json'))
        ui.open_history()
        self.root.update()
        self.assertTrue(ui.historical)
        self.assertIsNone(ui.previous_report)
        self.assertFalse(ui.advice_previous.winfo_ismapped())
        ui.clear_plan()
        self.root.update()
        self.assertEqual(ui.pages.select(),str(ui.dash))
        self.assertTrue(ui.explain_button.instate(['disabled']))

    def test_windows_caches_the_two_adapter_backgrounds(self):
        self.ui.choose_adapter('WLAN')
        self.root.update()
        self.ui.choose_adapter('LAN')
        self.root.update()
        with patch.object(app, 'plan_art', wraps=app.plan_art) as draw_map, \
                patch.object(app, 'metric_art', wraps=app.metric_art) as draw_metrics:
            for kind in ('WLAN', 'LAN') * 2:
                self.ui.choose_adapter(kind)
                self.root.update()
                self.assertEqual(self.ui.items[self.ui.tree.selection()[0]]['type'], kind)
            draw_map.assert_not_called()
            draw_metrics.assert_not_called()
        self.assertLessEqual(len(self.ui.map_art_cache), 4)
        self.assertLessEqual(len(self.ui.metric_art_cache), 4)

    def test_scan_leaves_navigation_responsive_and_prevents_parallel_queries(self):
        entered, release = threading.Event(), threading.Event()
        thread_ids = []
        def snapshot():
            thread_ids.append(threading.get_ident())
            entered.set()
            if not release.wait(4):
                raise RuntimeError('Test gate was not released')
            return self.items
        with patch.object(app, 'adapters', side_effect=snapshot) as read:
            try:
                self.ui.scan()
                self.assertTrue(entered.wait(2))
                self.assertTrue(self.ui.busy)
                self.assertTrue(self.ui.start.instate(['disabled']))
                self.ui.nav[str(self.ui.settings_page)].invoke()
                self.root.update()
                self.assertEqual(self.ui.pages.select(), str(self.ui.settings_page))
                self.ui.scan()
                self.ui.launch()
                self.assertEqual(read.call_count, 1)
                self.assertNotEqual(thread_ids[0], threading.get_ident())
            finally:
                release.set()
                self.wait_for(lambda: not self.ui.busy)
        self.assertEqual(set(self.ui.items), {'7', '21'})
        self.assertTrue(self.ui.start.instate(['!disabled']))

    def test_cancelled_adapter_query_does_not_apply_partial_snapshot(self):
        entered, release = threading.Event(), threading.Event()
        def snapshot():
            entered.set()
            release.wait(4)
            app.check_cancel()
            return []
        with patch.object(app, 'adapters', side_effect=snapshot):
            try:
                self.ui.scan()
                self.assertTrue(entered.wait(2))
                self.ui.stop_measurement()
            finally:
                release.set()
                self.wait_for(lambda: not self.ui.busy)
        self.assertEqual(set(self.ui.items), {'7', '21'})
        self.assertEqual(self.ui.status.get(), 'Adapter query cancelled.')

    def test_measurement_preflight_rejects_changed_adapter(self):
        changed = [dict(self.items[0], source='192.0.2.4', ips=['192.0.2.4']), self.items[1]]
        with patch.object(app, 'adapters', return_value=changed), \
                patch.object(app.messagebox, 'showwarning') as warning, patch.object(app, 'measure') as measure:
            self.ui.launch()
            self.assertEqual(self.ui.network_action, 'launch')
            self.wait_for(lambda: not self.ui.busy)
            warning.assert_called_once()
            measure.assert_not_called()
        self.assertEqual(self.ui.items['7']['source'], '192.0.2.4')

    def test_measurement_preflight_starts_one_worker_after_fresh_snapshot(self):
        entered, release = threading.Event(), threading.Event()
        def snapshot():
            entered.set()
            if not release.wait(4):
                raise RuntimeError('Test gate was not released')
            return self.items
        with patch.object(app, 'adapters', side_effect=snapshot), \
                patch.object(app, 'measure', side_effect=app.MeasurementCancelled) as measure:
            try:
                self.ui.launch()
                self.assertTrue(entered.wait(2))
                self.assertEqual(self.ui.network_action, 'launch')
                measure.assert_not_called()
                self.ui.launch()
                self.ui.nav[str(self.ui.history_page)].invoke()
                self.root.update()
                self.assertEqual(self.ui.pages.select(), str(self.ui.history_page))
            finally:
                release.set()
                self.wait_for(lambda: not self.ui.busy)
            measure.assert_called_once()
            self.assertEqual(measure.call_args.args[0]['dev'], '7')

    def test_failed_adapter_query_disables_measurement_until_next_scan(self):
        with patch.object(app, 'adapters', side_effect=RuntimeError('Adapter unavailable')):
            self.ui.scan()
            self.wait_for(lambda: not self.ui.busy)
        self.assertFalse(self.ui.items)
        self.assertTrue(self.ui.start.instate(['disabled']))
        self.assertEqual(self.ui.status.get(), 'Adapter unavailable')
        with patch.object(app, 'adapters', return_value=self.items):
            self.ui.scan()
            self.wait_for(lambda: not self.ui.busy)
        self.assertEqual(set(self.ui.items), {'7', '21'})
        self.assertTrue(self.ui.start.instate(['!disabled']))

    def test_cancelled_preflight_never_starts_measurement(self):
        entered, release = threading.Event(), threading.Event()
        def snapshot():
            entered.set()
            release.wait(4)
            app.check_cancel()
            return self.items
        with patch.object(app, 'adapters', side_effect=snapshot), patch.object(app, 'measure') as measure:
            try:
                self.ui.launch()
                self.assertTrue(entered.wait(2))
                self.ui.stop_measurement()
            finally:
                release.set()
                self.wait_for(lambda: not self.ui.busy)
            measure.assert_not_called()
        self.assertEqual(self.ui.status.get(), 'Adapter query cancelled.')

    def test_close_cancels_pending_query_and_waits_for_worker(self):
        entered, release = threading.Event(), threading.Event()
        def snapshot():
            entered.set()
            release.wait(4)
            app.check_cancel()
            return self.items
        with patch.object(app, 'adapters', side_effect=snapshot):
            self.ui.scan()
            try:
                self.assertTrue(entered.wait(2))
                self.ui.close()
                self.assertTrue(self.ui.closing)
                self.assertTrue(self.ui.network_cancel.is_set())
                self.assertTrue(self.root.winfo_exists())
            finally:
                release.set()
            deadline = time.monotonic() + 4
            while time.monotonic() < deadline:
                self.root.update()
                if not self.ui.busy:
                    break
                time.sleep(.01)
            self.assertFalse(self.ui.busy)
            with self.assertRaises(app.tk.TclError):
                self.root.winfo_exists()
