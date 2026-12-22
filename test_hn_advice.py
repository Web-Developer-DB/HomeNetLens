"""Reproducible, offline cases for the Windows result page."""
from copy import deepcopy
from unittest import TestCase

import hn_advice as advice
import homenetlens as app


def report():
    return dict(valid=True, label='Büro', time='2026-12-22T20:00:00+01:00',
                mode='quick', count=50, router4='192.0.2.1', download_requested=True,
                adapter=dict(type='LAN',dev='7',ready=True,gateway='192.0.2.1',
                             gateway6='fe80::1',default6=True,ips6=['2001:db8::1']),
                counter_changes=dict(rx_errors=0,tx_errors=0),
                values={}, target_mbps=20, download_family=4,
                server_stats=dict(valid=1,total=4,median=20.1),
                servers=[dict(url='https://example.test/a',median=20.1)],
                pings={k:dict(sent=50, received=n) for k,n in [
                    ('Router',50),('Router IPv6',50),('Internet',47),('Internet 2',48),('Internet IPv6',48)]})


class AdviceTests(TestCase):
    def test_partial_external_loss_is_not_attributed_to_cable(self):
        r = report()
        original = deepcopy(r)
        summary = advice.explain(r)
        local, external, download = summary.findings
        self.assertIn('100 von 100',local.detail)
        self.assertEqual(local.certainty,'confirmed')
        self.assertIn('143 von 150',external.detail)
        self.assertEqual(external.certainty,'unclear')
        self.assertNotIn('Kabel',summary.action)
        self.assertIn('20,1 Mbit/s',download.detail)
        self.assertEqual(download.certainty,'unclear')
        self.assertIn('143 of 150',advice.explain(r,'en').findings[1].detail)
        self.assertEqual(r,original)

    def test_one_target_blocked_and_full_outage_are_distinct(self):
        r = report()
        for p in r['pings'].values():
            p['received'] = 50
        r['pings']['Internet']['received'] = 0
        result = advice.explain(r)
        self.assertIn('1.1.1.1',result.findings[1].detail)
        self.assertIn('einem Internetziel',result.headline)
        for name in ('Internet 2','Internet IPv6'):
            r['pings'][name]['received'] = 0
        self.assertIn('Kein Internetziel',advice.explain(r).headline)
        del r['pings']['Internet']
        r['pings']['Internet 2']['received'] = r['pings']['Internet IPv6']['received'] = 50
        self.assertEqual(advice.explain(r).tone,'warn')

    def test_local_test_never_certifies_internet(self):
        r = dict(report(), mode='local', download_requested=False)
        self.assertIn('nicht geprüft',advice.explain(r).action)
        self.assertEqual(len(advice.explain(r).findings),1)
        r['counter_changes']['tx_errors']=2
        self.assertIn('Kabel',advice.explain(r).action)
        r['valid']=False
        self.assertEqual(advice.explain(r).findings[0].certainty,'unclear')

    def test_matching_history_uses_time_not_directory_order(self):
        r = report()
        earlier = dict(r,time='2026-12-22T17:00:00+01:00')
        recent = dict(r,time='2026-12-22T19:00:00+01:00')
        other = dict(r,time='2026-12-22T19:30:00+01:00')
        candidates = [r,dict(other,valid=False),dict(other,label='Küche'),dict(other,count=25),
                      dict(other,mode='local'),dict(other,adapter=dict(r['adapter'],dev='8')),
                      dict(other,time='invalid'),dict(other,time='2026-12-22T22:00:00+01:00')]
        self.assertEqual(advice.previous_test(r,candidates),(None,[]))
        prev, changes = advice.previous_test(r,candidates+[recent,earlier])
        self.assertIs(prev,recent)
        self.assertEqual(len(changes),3)
        self.assertIn('143/150',changes[1])
        changed = deepcopy(recent)
        changed['pings']['Internet']['timeout_ms']=2000
        changed['servers'][0]['url']='https://example.test/other'
        self.assertEqual(advice.previous_test(r,[changed])[1],changes[:1])

    def test_wifi_comparison_needs_same_place_router_and_recent_success(self):
        lan = report()
        wifi = deepcopy(lan)
        wifi['time']='2026-12-22T20:15:00+01:00'
        wifi['adapter']['type']='WLAN'
        wifi['pings']['Router']['received']=45
        self.assertEqual(advice.wifi_comparison(wifi,[lan]).certainty,'likely')
        for candidate in (dict(lan,label='Küche'),dict(lan,valid=False),dict(lan,router4='192.0.2.2'),
                          dict(lan,time='2026-12-19T13:00:00+01:00')):
            self.assertIsNone(advice.wifi_comparison(wifi,[candidate]))
        wifi['values']['signal']={'status':'KRITISCH'}
        self.assertIn('WLAN',advice.explain(wifi).headline)

    def test_metric_help_in_both_languages(self):
        for key, _ in app.FIELDS:
            self.assertNotEqual(advice.metric_help(key,'de'),advice.metric_help(key,'en'))

    def test_incomplete_measurements_are_not_marked_healthy(self):
        r = report()
        for p in r['pings'].values():
            p['received']=50
        r['server_stats']={'valid':2,'median':10}
        self.assertIn('Download',advice.explain(r).headline)
        r['server_stats']['median']=20
        self.assertEqual(advice.explain(r).tone,'ok')
        r['pings']={}
        self.assertEqual(advice.explain(r).tone,'warn')
        self.assertIn('Durchsatztest',advice.explain(dict(r,mode='iperf',download_requested=False)).headline)
