"""Availability and measurement coverage without contacting external servers."""
import json
import http.client
import threading
import unittest
from unittest.mock import patch, call, MagicMock

import homenetlens as app
import hn_advice


SERVERS = [(n, f'https://{n.lower()}.example.test/file') for n in ('A','B','C')]
LAN = dict(dev='7', source='192.0.2.2', ips=['192.0.2.2'], gateway='192.0.2.1',
           network4='192.0.2.0/24', ready=True, ssid='', bssid='', type='LAN')


def attempt(speed):
    return dict(mbps=speed, ping=None, https_ms=None, remote_ip='', bytes=0, note='', raw='')


class ReferenceTests(unittest.TestCase):
    def setUp(self):
        language = patch.object(app,'LANGUAGE','de')
        language.start()
        self.addCleanup(language.stop)

    def test_https_prechecks_complete_before_downloads_and_exclude_failed_reference(self):
        seen = []
        def preflight(dev, ips, url, src):
            seen.append(url)
            return dict(reachable=url!=SERVERS[1][1],raw='HTTP 404' if url==SERVERS[1][1] else 'HTTP 206')
        def download(dev, ips, url, src):
            self.assertCountEqual(seen,[url for _,url in SERVERS])
            self.assertEqual((dev,ips,src),('7',LAN['ips'],LAN['source']))
            self.assertNotEqual(url,SERVERS[1][1])
            return attempt(20 if url==SERVERS[0][1] else 22)
        with patch.object(app,'probe_server',side_effect=preflight), patch.object(app,'download',side_effect=download) as read, patch.object(app,'pause'):
            rows,stats=app.measure_servers('7',LAN['ips'],SERVERS,2,True,lambda m:None,LAN['source'])
        self.assertEqual(read.call_count,4)
        self.assertEqual((stats['valid'],stats['total'],stats['skipped'],stats['failed'],stats['median']),(2,3,1,0,21))
        self.assertEqual(rows[1]['attempts'],[])
        self.assertEqual(rows[1]['status'],'OFFEN')
        self.assertIn('übersprungen',rows[1]['note'])
        self.assertTrue(all(rows[i]['status']=='INFO' for i in (0,2)))
        self.assertEqual(app.summarize_servers(json.loads(json.dumps(rows))),stats)

    def test_all_reference_servers_unavailable_do_not_start_downloads_or_retry(self):
        with patch.object(app,'probe_server',return_value=dict(reachable=False,raw='DNS error')), patch.object(app,'download') as read:
            rows,stats=app.measure_servers('7',LAN['ips'],SERVERS,3,True,lambda m:None,LAN['source'])
        read.assert_not_called()
        self.assertEqual(stats['skipped'],3)
        self.assertEqual(stats['valid'],0)
        self.assertIsNone(stats['median'])
        self.assertTrue(all(r['status']=='OFFEN' for r in rows))

    def test_reference_disappears_during_download_no_zero_or_repeated_timeouts(self):
        with patch.object(app,'probe_server',return_value=dict(reachable=True,raw='HTTP 206')), \
                patch.object(app,'download',side_effect=[attempt(18),attempt(None),attempt(22),attempt(None),attempt(24),attempt(26)]) as read, \
                patch.object(app,'pause'):
            rows,stats=app.measure_servers('7',LAN['ips'],SERVERS,3,True,lambda m:None,LAN['source'])
        self.assertEqual(read.call_count,6)
        self.assertEqual([len(r['attempts']) for r in rows],[2,1,3])
        self.assertEqual((stats['valid'],stats['failed'],stats['median']),(2,1,21))
        self.assertEqual(rows[0]['status'],'INFO')
        self.assertEqual(rows[1]['status'],'OFFEN')
        self.assertIn('Nur gültige',rows[0]['note'])

    def test_cancellation_prevents_download(self):
        event=threading.Event()
        token=app.CANCEL.set(event)
        self.addCleanup(app.CANCEL.reset,token)
        def probe(*args):
            self.assertIs(app.CANCEL.get(),event)
            event.set()
            return dict(reachable=True,raw='')
        with patch.object(app,'probe_server',side_effect=probe), patch.object(app,'download') as read:
            with self.assertRaises(app.MeasurementCancelled):
                app.measure_servers('7',LAN['ips'],SERVERS,1,False,lambda m:None)
        read.assert_not_called()

    def test_windows_probe_checks_https_file_and_binds_source(self):
        response=dict(acceptable=True,bytes=app.REFERENCE_PROBE_LIMIT,status=206)
        with patch.object(app,'WINDOWS',True), patch.object(app.hn_windows,'transfer',return_value=response) as transfer:
            self.assertTrue(app.probe_server('7',LAN['ips'],SERVERS[0][1],LAN['source'])['reachable'])
            self.assertEqual(transfer.call_args.args[:4],('7',[LAN['source']],SERVERS[0][1],app.REFERENCE_PROBE_LIMIT))
            self.assertEqual(transfer.call_args.kwargs['timeout'],app.REFERENCE_PROBE_TIMEOUT)
            for result in (dict(response,acceptable=False,status=404),dict(response,bytes=0)):
                transfer.return_value=result
                self.assertFalse(app.probe_server('7',LAN['ips'],SERVERS[0][1],LAN['source'])['reachable'])
            transfer.side_effect=TimeoutError('unreachable')
            self.assertFalse(app.probe_server('7',LAN['ips'],SERVERS[0][1],LAN['source'])['reachable'])

    def test_linux_probe_checks_https_http_status_content_family_and_adapter(self):
        with patch.object(app,'WINDOWS',False), patch.object(app,'run') as run:
            for rc,out,expected in [
                (0,'206 65536 192.0.2.2 192.0.2.9 application/octet-stream',True),
                (63,'200 0 192.0.2.2 192.0.2.9 application/octet-stream',True),
                (0,'404 1024 192.0.2.2 192.0.2.9 application/octet-stream',False),
                (0,'200 65536 192.0.2.2 192.0.2.9 text/html',False),
                (0,'206 65536 192.0.2.3 192.0.2.9 application/octet-stream',False),
                (0,'206 65536 192.0.2.2 2001:db8::9 application/octet-stream',False),
                (28,'000 0',False), (6,'',False),
            ]:
                run.return_value=(rc,out,'')
                self.assertEqual(app.probe_server('lan0',LAN['ips'],SERVERS[0][1],LAN['source'])['reachable'],bool(expected))
            args=run.call_args.args[0]
            self.assertIn('if!lan0',args)
            self.assertIn('--range',args)
            self.assertIn('--max-filesize',args)
            self.assertNotIn('--head',args)
            run.return_value=(0,'206 65536 2001:db8::2 2001:db8::9 application/octet-stream','')
            self.assertTrue(app.probe_server('lan0',['2001:db8::2'],SERVERS[0][1])['reachable'])
            self.assertIn('--ipv6',run.call_args.args[0])

    def test_linux_valid_download_uses_actual_remote_ip_for_preflight_and_ping(self):
        with patch.object(app,'WINDOWS',False), patch.object(app,'run',return_value=(
            0,'206 2500000 5000000 192.0.2.2 192.0.2.9 2 0.1 0.08 application/octet-stream','')), \
                patch.object(app,'ping',return_value=(app.ping_result([2]*10),'ok')) as ping:
            reading=app.download('lan0',LAN['ips'],SERVERS[0][1],LAN['source'])
            self.assertEqual(reading['mbps'],20)
            self.assertEqual(reading['https_ms'],80)
            self.assertEqual(ping.call_args_list,[
                call('lan0','192.0.2.9',app.PING_PROBE_COUNT,LAN['source']),
                call('lan0','192.0.2.9',10,LAN['source'])])

    def test_https_works_even_when_reference_does_not_answer_icmp(self):
        response=dict(bytes=4_000_000,elapsed=2,partial=False,status=200,acceptable=True,
                      remote_ip='192.0.2.9',https_ms=10)
        with patch.object(app,'WINDOWS',True), patch.object(app.hn_windows,'transfer',return_value=response), \
                patch.object(app,'ping',return_value=(app.ping_result([None]*3),'blocked')) as ping:
            reading=app.download('7',LAN['ips'],SERVERS[0][1],LAN['source'])
        self.assertEqual(reading['mbps'],16)
        self.assertEqual(reading['ping_preflight']['status'],'unanswered')
        self.assertIsNone(reading['ping'])
        self.assertIsNone(app.reference_ping(dict(preflight={'reachable':True},attempts=[reading]))['loss'])
        ping.assert_called_once_with('7','192.0.2.9',app.PING_PROBE_COUNT,LAN['source'])

    def test_windows_premature_eof_or_timeout_during_download_is_not_a_valid_speed(self):
        response=MagicMock()
        response.__enter__.return_value=response
        response.status=206
        response.getheader.side_effect=lambda name, default='': default if name=='Content-Encoding' else 'application/octet-stream'
        response.length=3_000_000
        connection=MagicMock()
        connection.getresponse.return_value=response
        connection.remote_ip='192.0.2.9'
        connection.tls_ms=10
        connection.transport=None
        for end in (b'', http.client.IncompleteRead(b''), TimeoutError('stalled'), ConnectionResetError('reset')):
            response.read1.side_effect=[b'x'*65536]*20+[end]
            with patch.object(app,'WINDOWS',True), patch.object(app.hn_windows,'BoundHTTPSConnection',return_value=connection), \
                    patch.object(app,'ping') as ping:
                reading=app.download('7',LAN['ips'],SERVERS[0][1],LAN['source'])
            self.assertIsNone(reading['mbps'])
            self.assertIn('abgebrochen',reading['note'])
            self.assertTrue(json.loads(reading['raw'])['interrupted'])
            ping.assert_not_called()

    def test_windows_intentional_range_limit_remains_a_valid_preflight(self):
        response=MagicMock()
        response.__enter__.return_value=response
        response.status=200
        response.getheader.side_effect=lambda name, default='': default if name=='Content-Encoding' else 'application/octet-stream'
        response.length=3_000_000
        response.read1.return_value=b'x'*app.REFERENCE_PROBE_LIMIT
        connection=MagicMock()
        connection.getresponse.return_value=response
        connection.remote_ip='192.0.2.9'
        connection.tls_ms=10
        with patch.object(app,'WINDOWS',True), patch.object(app.hn_windows,'BoundHTTPSConnection',return_value=connection):
            probe=app.probe_server('7',LAN['ips'],SERVERS[0][1],LAN['source'])
        self.assertTrue(probe['reachable'])
        self.assertTrue(json.loads(probe['raw'])['partial'])
        self.assertFalse(json.loads(probe['raw'])['interrupted'])
        response.read1.assert_called_once_with(app.REFERENCE_PROBE_LIMIT)

    def measure(self, ping, probes, downloads, adapter=LAN, mode='quick'):
        with patch.multiple(app,WINDOWS=True,adapters=lambda:[adapter],
                            ethernet_rate=lambda dev:('1000 Mbit/s',''),link_counters=lambda dev:{},
                            ping=ping,probe_server=probes,download=downloads,pause=lambda seconds:None):
            return app.measure(adapter,'Testort',50,'',SERVERS,1,True,lambda m:None,
                               mode=mode,quick_download=(mode=='quick'))

    def test_skipped_ping_target_and_server_no_false_warning(self):
        calls=[]
        def ping(dev,target,count,src):
            calls.append((target,count))
            return app.ping_result([None]*count if target=='8.8.8.8' else [2]*count),'raw'
        report=self.measure(ping,lambda dev,ips,url,src:dict(reachable=url!=SERVERS[1][1],raw='probe'),
                            lambda *a:attempt(20))
        self.assertIn(('8.8.8.8',app.PING_PROBE_COUNT),calls)
        self.assertNotIn(('8.8.8.8',50),calls)
        self.assertIn(('192.0.2.1',50),calls)
        self.assertNotIn('Internet 2',report['pings'])
        self.assertEqual(report['values']['internet_loss2']['status'],'OFFEN')
        self.assertEqual(report['values']['internet_loss2']['value'],'—')
        self.assertEqual(report['values']['download']['status'],'INFO')
        self.assertEqual(app.plan_state(LAN,report)['nodes'],['ok','ok','ok'])
        self.assertEqual(hn_advice.explain(report).tone,'ok')
        self.assertIn('übersprungen',hn_advice.explain(report).findings[1].detail)
        self.assertIn('ausgeschlossen',report['summary'])
        with patch.object(app,'LANGUAGE','en'):
            self.assertIn('preflight',app.display_values(report)['internet_loss2']['note'])
            self.assertIn('excluded',app.display_summary(report))

    def test_all_ipv4_and_ipv6_ping_targets_unavailable_not_100_percent_loss(self):
        adapter=dict(LAN,gateway6='fe80::1',default6=True,ips6=['2001:db8::2'])
        def ping(dev,target,count,src):
            return app.ping_result([None]*count if target in app.INTERNET_PING_TARGETS.values() else [2]*count),'raw'
        report=self.measure(ping,lambda *a:dict(reachable=False,raw='timeout'),lambda *a: self.fail('unexpected download'),adapter)
        self.assertEqual(set(report['pings']),{'Router','Router IPv6'})
        self.assertEqual(len(report['ping_preflight']),3)
        self.assertEqual(report['values']['internet_loss6']['status'],'OFFEN')
        self.assertIsNone(report['server_stats']['median'])
        self.assertIn('offen',app.plan_state(adapter,report)['title'])
        self.assertIn('nicht berechnet',hn_advice.explain(report).findings[1].detail)

    def test_loss_after_successful_preflight_still_measured_even_if_no_final_reply(self):
        def ping(dev,target,count,src):
            return app.ping_result([None]*count if target=='8.8.8.8' and count==50 else [2]*count),'raw'
        report=self.measure(ping,lambda *a:dict(reachable=True,raw='ok'),lambda *a:attempt(20))
        self.assertEqual(report['pings']['Internet 2']['loss'],100)
        self.assertEqual(report['values']['internet_loss2']['status'],'KRITISCH')
        self.assertEqual(app.plan_state(LAN,report)['nodes'][2],'warn')
        self.assertEqual(hn_advice.explain(report).tone,'warn')

    def test_one_slow_reference_does_not_establish_a_line_fault(self):
        report=self.measure(lambda dev,target,count,src:(app.ping_result([2]*count),'raw'),
                            lambda dev,ips,url,src:dict(reachable=url==SERVERS[0][1],raw='probe'),lambda *a:attempt(5))
        self.assertEqual(report['server_stats']['valid'],1)
        self.assertNotIn('Unter 80 %',report['summary'])
        self.assertEqual(app.plan_state(LAN,report)['nodes'][2],'ok')
        self.assertIn('eingeschränkt',hn_advice.explain(report).headline)
