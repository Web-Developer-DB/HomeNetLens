"""Netzplan mit Beispieldaten, ohne Änderungen am Netz oder an der Messhistorie."""
import gc
import json
import tempfile
import subprocess
import time
import unittest
from pathlib import Path
from unittest.mock import patch

import homenetlens as app

LAN = dict(dev="lan0", source="192.0.2.2", ips=["192.0.2.2"], gateway="192.0.2.1", network4="192.0.2.0/24",
           ready=True, ssid='', bssid='', type='LAN')
WIFI = dict(LAN, dev='wifi0', type='WLAN', ssid='Heimnetz')
SIGNAL = dict(signal=-78, ssid='Heimnetz', freq='5180', tx='', rx='54 MBit/s', raw='')
IPERF2_CSV = '20261214123254,192.0.2.2,39289,192.0.2.1,4711,1,0.0-10.0,375625000,300500000\n'


def sample(loss=0):
    return dict(loss=loss, sent=50, received=50-loss//2, avg=4.2 if loss<100 else None,
                max=18 if loss<100 else None, jitter=1, samples=[None]*(loss//2)+[4.2]*(50-loss//2))


class ToolTests(unittest.TestCase):
    def setUp(self):
        language = patch.multiple(app, LANGUAGE='de', WINDOWS=False)
        language.start()
        self.addCleanup(language.stop)

    def test_only_tools_needed_by_the_selected_test(self):
        self.assertEqual(app.test_tools(LAN,'quick'),['iproute2','iputils-ping','ethtool'])
        self.assertEqual(app.test_tools(WIFI,'quick',True),['iproute2','iputils-ping','iw','curl'])
        self.assertEqual(app.test_tools(LAN,'fritz'),['iproute2','iputils-ping','ethtool','iperf'])
        self.assertEqual(app.test_tools(LAN,'iperf')[-1],'iperf3')
        self.assertEqual(app.test_tools(dict(LAN,ready=False),'quick',True),['iproute2'])
        self.assertEqual(app.test_tools(dict(LAN,gateway=''),'quick',True),['iproute2','ethtool'])

    def test_alternate_iperf2_and_distinct_iperf3(self):
        with patch.object(app.shutil,'which',side_effect=lambda name: name if name=='iperf2' else None):
            self.assertEqual(app.missing_tools(['iperf','iperf3']),['iperf3'])
        with patch.object(app.shutil,'which',side_effect=lambda name: name if name=='iperf3' else None):
            self.assertEqual(app.missing_tools(['iperf','iperf3']),['iperf'])

    def test_installer_only_allows_known_packages(self):
        with patch.object(app.os,'access',return_value=True), patch.object(app.subprocess,'run') as run:
            for packages in ([], ['--allow-unauthenticated'], ['curl','other'], ['iperf; echo']):
                with self.assertRaises(ValueError):
                    app.install_packages(packages)
            run.assert_not_called()
            run.return_value = subprocess.CompletedProcess([],0,'')
            self.assertEqual(app.install_packages(['curl','iperf','curl']),'')
            args = run.call_args.args[0]
            self.assertEqual(args[:3],['/usr/bin/pkexec','--disable-internal-agent','/usr/bin/apt-get'])
            self.assertIn('--no-remove',args)
            self.assertEqual(args[args.index('install')+1:],['curl','iperf'])
            self.assertFalse(run.call_args.kwargs.get('shell',False))
            self.assertEqual(run.call_args.kwargs['stdin'],subprocess.DEVNULL)

    def test_cancel_no_auth_no_internet_and_no_installer(self):
        with patch.object(app.os,'access',return_value=False), patch.object(app.subprocess,'run') as run:
            self.assertIn('sudo apt install iw',app.install_packages(['iw']))
            run.assert_not_called()
        with patch.object(app.os,'access',return_value=True), patch.object(app.subprocess,'run') as run:
            for code, text in [(126,'abgebrochen'),(127,'nicht freigegeben'),(100,'Internetverbindung')]:
                run.return_value = subprocess.CompletedProcess([],code,'error')
                self.assertIn(text,app.install_packages(['iw']))

    def test_graphics_bootstrap_verifies_imports(self):
        with patch.dict(app.os.environ,DISPLAY=':1'), patch.object(app.os,'access',return_value=True), \
                patch.object(app.subprocess,'run') as dialog, patch.object(app,'install_packages',return_value='') as install, \
                patch.object(app,'load_graphics',side_effect=[['python3-tk'],[]]):
            dialog.return_value.returncode = 1
            self.assertFalse(app.setup_graphics(['python3-tk']))
            install.assert_not_called()
            dialog.return_value.returncode = 0
            self.assertFalse(app.setup_graphics(['python3-tk']))
            self.assertTrue(app.setup_graphics(['python3-tk']))
            install.assert_called_with(['python3-tk'])


class PlanTests(unittest.TestCase):
    def setUp(self):
        self.addCleanup(gc.collect)
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        mock = patch.multiple(app, LANGUAGE='de', WINDOWS=False, STORE=Path(tmp.name),CONFIG=Path(tmp.name)/'config.json',
                              adapters=lambda:[WIFI,LAN], ethernet_rate=lambda dev:('1000 Mbit/s',''),
                              wifi_info=lambda dev:SIGNAL, ping=lambda *a:(sample(), 'ok'),
                              link_counters=lambda dev:{'rx_errors':0,'tx_errors':0})
        mock.start()
        self.addCleanup(mock.stop)

    def home(self, adapter=LAN):
        return app.measure(adapter,'Büro',50,'',[],1,False,lambda msg:None)

    def test_language_default_and_legacy_settings(self):
        path = app.CONFIG.with_name('einstellungen.json')
        self.assertEqual(app.read_language(), 'en')
        for data in ('{', 'null', '{"language": []}', '{"language":"unknown"}', '{"target_mbps":50.5}'):
            path.write_text(data, encoding='utf-8')
            self.assertEqual(app.read_language(), 'en')
        self.assertEqual(app.read_download_target(), 50.5)

    def test_catalogue_placeholders(self):
        from string import Formatter
        def placeholders(text):
            return [(name, spec) for _, name, spec, _ in Formatter().parse(text) if name is not None]
        for source, english in app.ENGLISH.items():
            self.assertEqual(placeholders(source), placeholders(english), source)
        for label in [*app.MODES.values(), *app.PLAN_MODES.values(),
                      *(label for _, label in app.FIELDS), *(label for _, label in app.TOOLS.values())]:
            self.assertIn(label, app.ENGLISH)

    def test_english_diagnostics_and_history(self):
        report = self.home(WIFI)
        report.pop('language')  # Reports saved before the language setting.
        original = json.dumps(report)
        with patch.object(app, 'LANGUAGE', 'en'):
            self.assertIn('Weak Wi-Fi signal', app.display_summary(report))
            self.assertIn('unanswered', app.display_values(report)['local_loss']['note'])
            self.assertEqual(app.display_values(report)['signal']['note'], 'Heimnetz · 5180 MHz')
            self.assertEqual(app.plan_state(WIFI, report)['title'], 'Weak Wi-Fi signal')
            self.assertEqual(json.dumps(report), original)
            english = self.home(LAN)
            self.assertEqual(english['language'], 'en')
            self.assertEqual(english['adapter']['type'], 'LAN')
            self.assertEqual(english['label'], 'Büro')
            self.assertIn('router', english['summary'].lower())
            self.assertEqual(app.adapter_name('Virtuell (bridge)'), 'Virtual (bridge)')
            self.assertEqual(app.measurement_text(4.2), '4.2')
            self.assertIn('Settings', app.tr(app.IPERF2_MISSING))
        self.assertIn('Router-Pings', app.display_summary(english))
        self.assertIn('ohne Antwort', app.display_values(english)['local_loss']['note'])
        self.assertEqual(app.measurement_text(4.2), '4,2')

    def test_switch_language_and_restart(self):
        # Exercise main() with real Tk windows and a temporary settings directory.
        real_app = app.App
        seen = []
        errors = []
        def build(root):
            root.attributes('-alpha', 0)
            ui = real_app(root)
            root.report_callback_exception = lambda *error: (errors.append(error), root.destroy())
            def change():
                seen.append((app.LANGUAGE, ui.language_picker.get(), ui.mode_picker.get(),
                             ui.target.get(), ui.tree.set('wifi0', 'type')))
                if len(seen) == 3:
                    for timer in root.tk.splitlist(root.tk.call('after', 'info')):
                        root.after_cancel(timer)
                    root.destroy()
                    return
                ui.nav[str(ui.settings_page)].invoke()
                ui.target.set('50.5' if len(seen) == 1 else '75,5')
                ui.save_target_btn.invoke()
                if app.read_language() != app.LANGUAGE:
                    errors.append('Saving speed changed language')
                ui.language_picker.current(1 if len(seen) == 1 else 0)
                ui.language_picker.event_generate('<<ComboboxSelected>>')
                ui.language_btn.invoke()
            root.after(30, change)
            root.after(2500, root.destroy)
            return ui
        try:
            with patch.object(app, 'App', side_effect=build), patch.object(real_app, 'check_startup_tools'), \
                    patch.dict(app.os.environ):
                app.main()
        except app.tk.TclError as exc:
            if not seen and 'display' in str(exc):
                self.skipTest(str(exc))
            raise
        self.assertFalse(errors)
        self.assertEqual(seen, [('en', 'English', 'Quick check', '20', 'Wi-Fi'),
                                ('de', 'Deutsch', 'Schnelldiagnose', '50,5', 'WLAN'),
                                ('en', 'English', 'Quick check', '75.5', 'Wi-Fi')])
        self.assertEqual(app.read_download_target(), 75.5)
        self.assertEqual(app.read_language(), 'en')

    def test_rename_history_dialog_preserves_measurement(self):
        try:
            root = app.tk.Tk()
        except app.tk.TclError as exc:
            self.skipTest(str(exc))
        root.attributes('-alpha',0)
        try:
            measurement = self.home()
            path = app.STORE / 'probe-v2.json'
            path.write_text(json.dumps(measurement), encoding='utf-8')
            ui = app.App(root)
            ui.pages.select(ui.history_page)
            ui.hist.selection_set(str(path))
            root.update()

            def widgets(parent):
                for child in parent.winfo_children():
                    yield child
                    yield from widgets(child)

            def use_dialog(interact):
                failures = []

                def operate():
                    dialog = next(w for w in root.winfo_children() if isinstance(w,app.tk.Toplevel))
                    try:
                        self.assertEqual(root.grab_current(), dialog)
                        controls = list(widgets(dialog))
                        entry = next(w for w in controls if isinstance(w,app.ttk.Entry))
                        save = next(w for w in controls if isinstance(w,app.ttk.Button)
                                    and w.cget('style') == 'Main.TButton')
                        self.assertEqual(entry.get(), 'Büro')
                        self.assertTrue(entry.selection_present())
                        interact(entry, save, controls)
                        root.update()
                        self.assertFalse(dialog.winfo_exists())
                    except Exception as exc:
                        failures.append(exc)
                        if dialog.winfo_exists():
                            dialog.destroy()

                root.after(100, operate)
                ui.renamebtn.invoke()
                if failures:
                    raise failures[0]

            def cancel(entry, save, controls):
                entry.focus_force()
                entry.delete(0, 'end')
                entry.insert(0, 'Verworfen')
                entry.event_generate('<Escape>', when='tail')

            use_dialog(cancel)
            self.assertEqual(json.loads(path.read_text(encoding='utf-8')), measurement)

            def rename(entry, save, controls):
                entry.delete(0, 'end')
                save.invoke()
                self.assertTrue(any(isinstance(w,app.ttk.Label) and
                                    w.cget('text') == 'Gib einen Namen in einer Zeile ein.' for w in controls))
                entry.insert(0, ' Wohnzimmer ')
                entry.focus_force()
                entry.event_generate('<Return>', when='tail')

            use_dialog(rename)
            self.assertEqual(ui.hist.set(str(path), 'label'), 'Wohnzimmer')
            self.assertEqual(json.loads(path.read_text(encoding='utf-8')), dict(measurement,label='Wohnzimmer'))
        finally:
            for timer in root.tk.splitlist(root.tk.call('after','info')):
                root.after_cancel(timer)
            root.destroy()

    def test_idle_local_only_and_invalid(self):
        idle = app.plan_state(LAN)
        self.assertEqual(idle['nodes'],['idle']*3)
        r = self.home()
        state = app.plan_state(LAN,r)
        self.assertEqual(state['nodes'],['ok','ok','idle'])
        self.assertEqual(state['internet'],'Nicht geprüft')
        self.assertEqual(app.plan_state(LAN,dict(r,valid=False))['nodes'],['idle']*3)

    def test_weak_signal(self):
        s = app.plan_state(WIFI,self.home(WIFI))
        self.assertIn('WLAN-Signal schwach', s['title'])
        self.assertEqual(s['nodes'][0],'warn')

    def test_partial_dual_stack(self):
        a = dict(LAN,gateway6='fe80::1')
        r = self.home()
        r['pings']={'Router':sample(100),'Router IPv6':sample()}
        s = app.plan_state(a,r)
        self.assertEqual(s['title'],'Router erreichbar')
        self.assertEqual(s['nodes'][1],'ok')
        self.assertEqual(s['metrics'][1][:2],('0','%'))
        self.assertIn('in einem Test',s['metrics'][1][2])
        self.assertIn('Weitere Ergebnisse',s['info'])

    def test_real_router_loss_stays_visible(self):
        r = self.home()
        r['pings']['Router'] = sample(10)
        r['pings']['Router IPv6'] = sample()
        s = app.plan_state(LAN,r)
        self.assertEqual(s['title'],'Einzelne Antworten vom Router fehlen')
        self.assertEqual(s['nodes'][1],'warn')
        self.assertEqual(s['metrics'][1][:2],('10','%'))
        r['pings'] = {'Router': sample(100)}
        s = app.plan_state(LAN,r)
        self.assertEqual(s['title'],'Keine Antwort vom Router')
        self.assertEqual(s['nodes'][1],'warn')

    def test_quick_measure_with_optional_download(self):
        adapter = dict(LAN, gateway='', dhcp_gateway='192.0.2.1', default4=False,
                       gateway6='fe80::1', default6=True, ips6=['2001:db8::2'])
        servers = [('Test', 'https://example.test/download')]

        def ping(dev, target, count, source):
            return sample(100 if target == '192.0.2.1' else 0), 'ok'

        stats = {'median':19.5, 'valid':1, 'total':1, 'best':19.5}
        with patch.object(app,'adapters',return_value=[adapter]), patch.object(app,'ping',side_effect=ping) as probes, \
                patch.object(app,'measure_servers',return_value=([],stats)) as downloads:
            no_download = app.measure(adapter,'Büro',50,'',servers,1,False,lambda msg:None,mode='quick')
            self.assertEqual({call.args[1] for call in probes.call_args_list},
                             {'192.0.2.1', 'fe80::1', app.INTERNET6})
            downloads.assert_not_called()
            self.assertFalse(no_download['download_requested'])
            self.assertEqual(app.plan_state(adapter,no_download)['internet'],'Erreichbar')

            report = app.measure(adapter,'Büro',50,'',servers,1,False,lambda msg:None,
                                 mode='quick',quick_download=True)
            self.assertEqual(downloads.call_args.args[1:3], (adapter['ips6'], servers))
        state = app.plan_state(adapter,report)
        self.assertTrue(report['valid'])
        self.assertEqual(state['title'],'Router und Internet erreichbar')
        self.assertIn('IPv4 · 0 von 50',report['summary'])
        self.assertIn('IPv6 · 50 von 50',report['summary'])
        self.assertEqual(state['internet'],'19,5 von 20 Mbit/s')
        self.assertEqual(state['nodes'],['ok','ok','ok'])

    def test_ipv6_alone_is_enough_for_quick_test(self):
        adapter = dict(LAN, source='', ips=[], gateway='', default4=False, default6=True,
                       gateway6='fe80::1', ips6=['2001:db8::2'])
        with patch.object(app,'adapters',return_value=[adapter]):
            report = app.measure(adapter,'Büro',50,'',[],1,False,lambda msg:None,mode='quick')
        state = app.plan_state(adapter,report)
        self.assertEqual(state['title'],'Router und Internet erreichbar')
        self.assertEqual(state['status'],'ok')
        self.assertNotIn('IPv4',str(state))

    def test_quick_measure_without_internet_route_or_link(self):
        adapter = dict(LAN, gateway='', dhcp_gateway='192.0.2.1', default4=False)
        with patch.object(app,'adapters',return_value=[adapter]), patch.object(app,'ping',return_value=(sample(),'ok')) as probes, \
                patch.object(app,'measure_servers') as downloads:
            report = app.measure(adapter,'Büro',50,'',[('Test','https://example.test')],1,False,
                                 lambda msg:None,mode='quick',quick_download=True)
            probes.assert_called_once_with('lan0','192.0.2.1',50,'192.0.2.2')
            downloads.assert_not_called()
            self.assertEqual(report['values']['download']['status'],'OFFEN')
            self.assertEqual(app.plan_state(adapter,report)['internet'],'Test nicht möglich')
            probes.reset_mock()
            disconnected = dict(adapter, ready=False)
            report = app.measure(disconnected,'Büro',50,'',[],1,False,lambda msg:None,mode='quick')
            self.assertEqual(app.plan_state(disconnected,report)['nodes'], ['warn','idle','idle'])
            probes.assert_not_called()

    def test_fritz_local_only_with_dhcp_and_no_ping_replies(self):
        a = dict(LAN, gateway='', dhcp_gateway='192.0.2.1', default4=False)
        with patch.object(app,'adapters',return_value=[a]), patch.object(app,'iperf2_path',return_value='iperf'), \
                patch.object(app,'ping',return_value=(sample(100),'timeout')) as ping, \
                patch.object(app,'route_details',return_value=({'dev':'lan0'},'')), \
                patch.object(app,'run',side_effect=[(0,'','iperf version 2.2.1'),(0,IPERF2_CSV,'')]) as run, \
                patch.object(app,'iperf') as iperf3, patch.object(app,'measure_servers') as downloads:
            r = app.measure(a,'Büro',50,'192.0.2.5',app.SERVERS,1,False,lambda msg:None,mode='fritz')
            ping.assert_called_once_with('lan0','192.0.2.1',50,'192.0.2.2')
            downloads.assert_not_called()
            iperf3.assert_not_called()
            self.assertEqual(run.call_args.args[0],['iperf','-c','192.0.2.1%lan0','-B','192.0.2.2',
                                                    '-p','4711','-C','-t','10','-y','C'])
        self.assertNotIn('tcp_down',r['values'])
        self.assertEqual(app.comparison_number(r,'tcp_up'),300.5)
        self.assertIn(IPERF2_CSV,r['raw']['FRITZ!Box · iPerf2'])
        view = app.plan_state(a,r)
        self.assertEqual(view['router'],'Erreichbar')
        self.assertEqual(view['internet'],'Nicht geprüft')
        self.assertEqual(view['metrics'][2][:2],('300,5','Mbit/s'))
        self.assertIn('FRITZ!Box',view['title'])

    def test_fritz_rejects_wrong_targets_and_incomplete_data(self):
        self.assertEqual(app.fritz_target(dict(LAN,manual_gateway='192.0.2.9')),'192.0.2.9')
        for target in ('','192.0.2.2','192.0.2.255','8.8.8.8','fritz.box'):
            with self.assertRaises(ValueError):
                app.fritz_target(dict(LAN,gateway=target))
        with self.assertRaises(ValueError):
            app.fritz_target(dict(LAN,source=''))
        for text in ('', 'invalid',IPERF2_CSV.replace('10.0','1.0'),IPERF2_CSV.replace('4711','5001'),
                     IPERF2_CSV.replace('300500000','nan'), IPERF2_CSV.replace('192.0.2.2','192.0.2.5')):
            self.assertIsNone(app.parse_fritz_speed(text,LAN['source'],LAN['gateway']))

    def test_fritz_missing_tool_or_wrong_version_or_route(self):
        with patch.object(app,'iperf2_path',return_value=None):
            self.assertIn('sudo apt install iperf',app.fritz_throughput(LAN,LAN['gateway'])[1])
        with patch.object(app,'iperf2_path',return_value='iperf'), \
                patch.object(app,'run',return_value=(0,'iperf 3.18','')) as run, \
                patch.object(app,'route_details',return_value=({'gateway':'192.0.2.7'},'')):
            self.assertIsNone(app.fritz_throughput(LAN,LAN['gateway'])[0])
            run.return_value = (0,'iperf version 2.2.1','')
            self.assertIsNone(app.fritz_throughput(LAN,LAN['gateway'])[0])
            self.assertEqual(run.call_count,2)

    def test_fritz_refused_is_not_zero_speed(self):
        with patch.object(app,'iperf2_path',return_value='iperf'), \
                patch.object(app,'route_details',return_value=({'dev':'lan0'},'')), \
                patch.object(app,'run',side_effect=[(0,'iperf version 2.2.1',''),(0,'','Connection refused')]):
            r = app.measure(LAN,'Büro',50,'',[],1,False,lambda msg:None,mode='fritz')
        self.assertIsNone(app.comparison_number(r,'tcp_up'))
        view = app.plan_state(LAN,r)
        self.assertEqual(view['metrics'][2][0],'—')
        self.assertIn('Messpunkt',view['info'])
        self.assertEqual(view['router'],'Erreichbar')

    def test_iperf3_still_runs_both_directions(self):
        with patch.object(app,'route',return_value={'dev':'lan0'}), \
                patch.object(app,'iperf',side_effect=[(100,''),(80,'')]) as iperf3, \
                patch.object(app,'fritz_throughput') as fritz:
            r = app.measure(LAN,'Büro',50,'192.0.2.6',[],1,False,lambda msg:None,mode='iperf')
        fritz.assert_not_called()
        self.assertEqual([call.args[-1] for call in iperf3.call_args_list],[True,False])
        self.assertEqual(app.comparison_number(r,'tcp_down'),100)
        self.assertEqual(app.comparison_number(r,'tcp_up'),80)

    def test_slow_download(self):
        r = self.home()
        r.update(mode='download',server_stats={'median':11})
        r['values']['download']={'value':'11.0 Mbit/s','status':'INFO'}
        r['pings'].update({'Internet':sample(),'Internet 2':sample()})
        s=app.plan_state(LAN,r)
        self.assertEqual(s['nodes'],['ok','ok','warn'])
        self.assertIn('Download',s['title'])

    def test_tool_dialog_and_automatic_resume(self):
        try:
            root = app.tk.Tk()
        except app.tk.TclError as exc:
            self.skipTest(str(exc))
        root.attributes('-alpha',0)
        try:
            ui = app.App(root)
            root.geometry('850x620')
            root.update()
            ui.kinds['LAN'].invoke()
            root.update()
            unavailable = {'ping','iperf3'}
            def which(name):
                return None if name in unavailable else name
            def install(packages):
                if packages == ['iputils-ping']:
                    unavailable.remove('ping')
                return ''
            def operate():
                ui.tools_dialog.install.invoke()
            with patch.object(app.shutil,'which',side_effect=which), \
                    patch.object(app,'install_packages',side_effect=install) as installer:
                root.after(30,lambda:ui.tools_dialog.close())
                ui.check_startup_tools()
                installer.assert_not_called()
                root.after(30,lambda:ui.tools_dialog.close())
                ui.launch()
                self.assertFalse(ui.running)
                self.assertFalse(ui.current)
                root.after(30,operate)
                ui.launch()
                installer.assert_called_once_with(['iputils-ping'])
                end=time.monotonic()+5
                while ui.running and time.monotonic()<end:
                    root.update()
                    time.sleep(.025)
                self.assertEqual(ui.current['mode'],'quick')
                self.assertEqual(app.missing_tools(app.TOOLS),['iperf3'])
                with patch.object(app.messagebox,'showwarning') as warning:
                    dlg = app.ToolDialog(root,app.TOOLS)
                    dlg.install.invoke()
                    end=time.monotonic()+3
                    while dlg.busy and time.monotonic()<end:
                        root.update()
                        time.sleep(.025)
                    self.assertFalse(dlg.installed)
                    self.assertFalse(dlg.proceed)
                    self.assertFalse(dlg.install.instate(['disabled']))
                    warning.assert_called_once()
                    dlg.close()
                unavailable.clear()
                dlg = app.ToolDialog(root,app.TOOLS)
                self.assertTrue(dlg.install.instate(['disabled']))
                dlg.close()
        finally:
            for timer in root.tk.splitlist(root.tk.call('after','info')):
                root.after_cancel(timer)
            root.destroy()

    @patch.object(app,'missing_tools',return_value=[])
    def test_settings_and_one_time_server_choice(self, tools):
        try:
            root = app.tk.Tk()
        except app.tk.TclError as exc:
            self.skipTest(str(exc))
        root.attributes('-alpha',0)
        root.geometry('850x620')
        virtual = dict(LAN, type='Virtuell (bridge)', dev='virbr0', ready=False)
        old_config = {'servers': app.SERVERS, 'enabled': [app.SERVERS[0][1]], 'repeat':'2', 'auto':False}
        app.CONFIG.write_text(json.dumps(old_config), encoding='utf-8')

        def widget_named(parent, title):
            for child in parent.winfo_children():
                if 'text' in child.keys() and child.cget('text') == title:
                    return child
                match = widget_named(child, title)
                if match is not None:
                    return match

        def choose_only(button, server, confirm):
            button.invoke()
            root.update()
            dialog = root.grab_current()
            widget_named(dialog, 'Auswahl aufheben').invoke()
            widget_named(dialog, server[0]).invoke()
            widget_named(dialog, confirm).invoke()
            root.update()

        try:
            with patch.object(app,'adapters',return_value=[LAN, WIFI, virtual]):
                ui = app.App(root)
                root.geometry('850x620')
                root.update()
                ui.nav[str(ui.settings_page)].invoke()
                root.update()
                self.assertTrue(ui.toolsbtn.winfo_ismapped())
                self.assertFalse(ui.tree.winfo_ismapped())
                self.assertEqual(ui.server_defaults['enabled'], old_config['enabled'])
                ui.target.set('50,5')
                ui.save_target_btn.invoke()
                self.assertEqual(app.read_download_target(),50.5)
                ui.target.set('nan')
                ui.save_target_btn.invoke()
                self.assertEqual(ui.saved_target,50.5)
                self.assertEqual(app.read_download_target(),50.5)
                self.assertEqual(json.loads(app.CONFIG.read_text())['enabled'], old_config['enabled'])
                choose_only(ui.default_servers_btn, app.SERVERS[1], 'Standard speichern')
                self.assertEqual(app.read_server_config()['enabled'], [app.SERVERS[1][1]])
                ui.nav[str(ui.dash)].invoke()
                root.update()
                ui.plan_download.invoke()
                ui.advanced_btn.invoke()
                root.update()
                self.assertEqual(ui.tree.get_children(),('lan0','wifi0'))
                self.assertFalse(ui.route_note.winfo_ismapped())
                ui.virtual_toggle.invoke()
                ui.routes_toggle.invoke()
                root.update()
                self.assertIn('virbr0', ui.tree.get_children())
                self.assertTrue(ui.route_note.winfo_ismapped())
                self.assertTrue(ui.start.winfo_ismapped())
                ui.virtual_toggle.invoke()
                ui.scanbtn.invoke()
                self.assertNotIn('virbr0', ui.tree.get_children())
                choose_only(ui.serverbtn, app.SERVERS[2], 'Übernehmen')
                self.assertEqual(app.read_server_config()['enabled'], [app.SERVERS[1][1]])
                with patch.object(app.messagebox, 'askokcancel', return_value=False):
                    ui.start.invoke()
                self.assertIsNotNone(ui.next_servers)
                stats = dict(median=50.0, valid=1, total=1, best=50.0)
                with patch.object(app.messagebox, 'askokcancel', return_value=True), \
                        patch.object(app, 'measure_servers', return_value=([],stats)) as downloads:
                    for button, expected in ((ui.start, app.SERVERS[2]), (ui.go, app.SERVERS[1])):
                        button.invoke()
                        end = time.monotonic() + 5
                        while ui.running and time.monotonic() < end:
                            root.update()
                            time.sleep(.025)
                        root.update()
                        self.assertEqual(ui.pages.select(),str(ui.dash))
                        self.assertEqual(downloads.call_args.args[2:5],([expected],2,False))
                        self.assertEqual(ui.current['target_mbps'],50.5)
                        self.assertIsNone(ui.next_servers)
        finally:
            for timer in root.tk.splitlist(root.tk.call('after','info')):
                root.after_cancel(timer)
            root.destroy()

    def test_menu_switch_reuses_the_network_map_and_updates_on_return(self):
        try:
            root = app.tk.Tk()
        except app.tk.TclError as exc:
            self.skipTest(str(exc))
        root.attributes('-alpha', 0)
        try:
            ui = app.App(root)
            root.geometry('1000x690')
            root.update()
            map_items = ui.map_canvas.find_all()
            metric_items = ui.metrics.find_all()
            self.assertTrue(map_items and metric_items)

            with patch.object(app, 'plan_art', wraps=app.plan_art) as map_art, \
                    patch.object(app, 'metric_art', wraps=app.metric_art) as metrics_art:
                for page in (ui.history_page, ui.details, ui.settings_page, ui.dash) * 2:
                    ui.nav[str(page)].invoke()
                    root.update()
                    self.assertEqual(ui.pages.select(), str(page))
                self.assertEqual(ui.map_canvas.find_all(), map_items)
                self.assertEqual(ui.metrics.find_all(), metric_items)
                map_art.assert_not_called()
                metrics_art.assert_not_called()

            ui.nav[str(ui.settings_page)].invoke()
            root.update()
            ui.running = True
            ui.status.set('Laufende Messung aktualisiert')
            root.update()
            note = ui.map_items.items['note'][0]
            self.assertNotEqual(ui.map_canvas.itemcget(note, 'text'), ui.status.get())
            ui.nav[str(ui.dash)].invoke()
            root.update()
            self.assertEqual(ui.map_canvas.itemcget(note, 'text'), ui.status.get())
            self.assertTrue(ui.halt.winfo_ismapped())
            self.assertEqual(ui.map_canvas.find_all(), map_items)
        finally:
            for timer in root.tk.splitlist(root.tk.call('after', 'info')):
                root.after_cancel(timer)
            root.destroy()

    def test_detail_charts_reuse_canvas_items_until_data_changes(self):
        try:
            root = app.tk.Tk()
        except app.tk.TclError as exc:
            self.skipTest(str(exc))
        root.attributes('-alpha', 0)
        try:
            ui = app.App(root)
            root.geometry('1000x690')
            root.update()
            legacy = self.home()
            legacy['app_version'] = '3.0'
            ui.show(legacy)
            root.update()
            self.assertEqual(ui.server_summary.get(), app.tr('Keine Servermessung'))
            self.assertFalse(ui.canvas.find_all())
            ui.nav[str(ui.details)].invoke()
            ui.detail_tabs.select(2)
            root.update()
            first = ui.canvas.find_all()
            self.assertTrue(first)
            ui.nav[str(ui.history_page)].invoke()
            root.update()
            ui.nav[str(ui.details)].invoke()
            root.update()
            self.assertEqual(ui.canvas.find_all(), first)

            ui.nav[str(ui.settings_page)].invoke()
            ui.show(self.home())
            root.update()
            self.assertEqual(ui.canvas.find_all(), first)
            ui.nav[str(ui.details)].invoke()
            root.update()
            self.assertTrue(ui.canvas.find_all())
            self.assertNotEqual(ui.canvas.find_all(), first)
        finally:
            for timer in root.tk.splitlist(root.tk.call('after', 'info')):
                root.after_cancel(timer)
            root.destroy()

    def test_end_to_end(self):
        self.run_diagnostics()

    def test_end_to_end_english(self):
        with patch.object(app, 'LANGUAGE', 'en'):
            self.run_diagnostics()

    @patch.object(app,'missing_tools',return_value=[])
    def run_diagnostics(self, tools):
        english = app.LANGUAGE == 'en'
        try:
            root=app.tk.Tk()
        except app.tk.TclError as exc:
            self.skipTest(str(exc))
        root.withdraw()
        root.attributes('-alpha',0)
        errors=[]
        root.report_callback_exception=lambda *e: errors.append(e)
        try:
            ui=app.App(root)
            root.geometry('850x620')
            root.deiconify()
            root.update()
            self.assertEqual(ui.mode.get(),'quick')
            self.assertTrue(ui.plan_download.winfo_ismapped())
            self.assertFalse(ui.quick_download.get())
            ui.label.set('Büro')
            for kind in ('WLAN','LAN'):
                ui.kinds[kind].invoke()
                root.update()
                self.assertIsNone(ui.current)
                self.assertTrue(ui.go.winfo_ismapped())
                self.assertEqual(ui.go.winfo_reqwidth(),ui.go.winfo_width())
                ui.go.invoke()
                end=time.monotonic()+5
                while ui.running and time.monotonic()<end:
                    root.update()
                    time.sleep(.025)
                root.update()
                self.assertFalse(ui.running)
                self.assertEqual(ui.current['adapter']['type'],kind)
                self.assertEqual(ui.current['app_version'], app.APP_VERSION)
                self.assertEqual(ui.current['mode'],'quick')
                self.assertIn('Internet',ui.current['pings'])
                self.assertNotIn('servers',ui.current)
            self.assertEqual(len(ui.history),2)
            with patch.object(app,'Comparison') as compare:
                ui.action.invoke()
                self.assertEqual([r['adapter']['type'] for r in compare.call_args.args[1]],['LAN','WLAN'])
            ui.more.invoke()
            root.update()
            self.assertEqual(ui.pages.select(),str(ui.details))
            ui.pages.select(ui.history_page)
            ui.hist.selection_set(next(k for k,r in ui.history.items() if r['adapter']['type']=='WLAN'))
            ui.open_history()
            root.update()
            self.assertEqual(ui.pages.select(),str(ui.dash))
            self.assertTrue(ui.historical)
            self.assertEqual(ui.current['adapter']['type'],'WLAN')
            ui.go.invoke()
            root.update()
            self.assertFalse(ui.historical)
            self.assertIsNone(ui.current)
            self.assertEqual(ui.label.get(),'Büro')
            ui.plan_download.invoke()
            root.update()
            self.assertTrue(ui.quick_download.get())
            self.assertEqual(ui.download_options.winfo_manager(),'pack')
            ui.target.set('20,0')
            with patch.object(app.messagebox,'askokcancel',return_value=True) as confirm, \
                    patch.object(app,'measure_servers',return_value=(
                        [],{'median':19.5,'valid':1,'total':1,'best':19.5})) as download:
                ui.go.invoke()
                end = time.monotonic() + 5
                while ui.running and time.monotonic() < end:
                    root.update()
                    time.sleep(.025)
                root.update()
                confirm.assert_called_once()
                download.assert_called_once()
            self.assertFalse(ui.running)
            self.assertTrue(ui.current['download_requested'])
            self.assertEqual(ui.current['values']['download']['value'],'19.5 Mbit/s')
            displayed = [ui.map_canvas.itemcget(item,'text') for item in ui.map_canvas.find_all()
                         if ui.map_canvas.type(item)=='text']
            self.assertIn('19.5 of 20 Mbit/s' if english else '19,5 von 20 Mbit/s',displayed)
            self.assertIn('Router and internet reachable' if english else 'Router und Internet erreichbar',displayed)
            self.assertFalse(any('IPv4' in text or 'IPv6' in text for text in displayed))
            ui.advanced_btn.invoke()
            root.update()
            self.assertEqual(ui.pages.select(),str(ui.advanced_page))
            self.assertEqual(ui.nav[str(ui.dash)].cget('style'),'Active.TButton')
            self.assertEqual({button.cget('value') for button in ui.mode_buttons},set(app.MODES))
            next(button for button in ui.mode_buttons if button.cget('value')=='download').invoke()
            ui.back_to_plan.invoke()
            root.update()
            self.assertEqual(ui.mode.get(),'download')
            self.assertEqual(ui.mode_picker.get(),'Include internet download' if english else app.MODES['download'])
            self.assertTrue(ui.go.winfo_ismapped())
            ui.mode_picker.current(list(app.PLAN_MODES).index('fritz'))
            ui.pick_mode(None)
            root.update()
            self.assertIn('Instructions' if english else 'Anleitung',ui.action.cget('text'))
            with patch.object(app,'iperf2_path',return_value='iperf'), \
                    patch.object(app.messagebox,'askokcancel',side_effect=[False,True]) as confirm, \
                    patch.object(app,'fritz_throughput',return_value=(300.5,'FRITZ!Box','raw')) as fritz:
                ui.go.invoke()
                self.assertFalse(ui.running)
                self.assertIn('4711',confirm.call_args.args[1])
                ui.go.invoke()
                end = time.monotonic() + 5
                while ui.running and time.monotonic() < end:
                    root.update()
                    time.sleep(.025)
                root.update()
                fritz.assert_called_once_with(LAN,LAN['gateway'])
            self.assertEqual(ui.hist.set(ui.current_path,'tcp_up'),'300.5 Mbit/s')
            self.assertEqual(ui.cards['tcp_down'][0].master.winfo_manager(),'')
            self.assertIn('300.5' if english else '300,5',[ui.metrics.itemcget(i,'text') for i in ui.metrics.find_all()
                                   if ui.metrics.type(i)=='text'])
            other = dict(ui.current,adapter=WIFI)
            ui.history.update(wrong_box=dict(other,router4='192.0.2.9'),
                              failed=dict(other,values={}),match=other)
            with patch.object(app,'Comparison') as compare:
                ui.action.invoke()
                compare.assert_called_once_with(root,[ui.current,other])
            comparison = app.Comparison(root,[ui.current,other])
            comparison.win.withdraw()
            tabs = next(w for w in comparison.win.winfo_children() if isinstance(w,app.ttk.Notebook))
            self.assertEqual(len(tabs.tabs()),2)
            comparison.win.destroy()
            self.assertFalse(errors)
        finally:
            for timer in root.tk.splitlist(root.tk.call('after','info')):
                root.after_cancel(timer)
            root.destroy()


if __name__ == '__main__':
    unittest.main()
