# Happy Hare MMU Software
#
# Copyright (C) 2022-2026  moggieuk#6538 (discord)
#                          moggieuk@hotmail.com
#
# Goal: Verify the simulator's Happy Hare Console controls and replay capture.
#
# (\_/)
# ( *,*)
# (")_(") Happy Hare Ready
#
# This file may be distributed under the terms of the GNU GPLv3 license.
#
import contextlib
import io
import json
import os
import pathlib
import tempfile
import unittest
import urllib.error
import urllib.request
from unittest import mock

from test.hh import session
from test.hh.console_support import ConsoleSupport
from test.hh.webui_bridge import WebUiBridge, RpcError
from test.console import Console, parse_args
from test.test_mmu_console import make_install_tree


class TestConsoleSupport(unittest.TestCase):
    def setUp(self):
        self.hh = session('boxturtle')
        self.hh.boot(calibrate=True, selected_gate=0)
        self.hh.heat_extruder(220)
        self.support = ConsoleSupport(self.hh)

    def tearDown(self):
        self.support.close()
        self.hh.close()

    def test_failed_bind_removes_the_upload_folder(self):
        bridge = WebUiBridge(self.hh, self.hh.run_gcode, port=0)
        with mock.patch('test.hh.webui_bridge._Server', side_effect=OSError('busy')):
            with self.assertRaises(OSError): bridge.start()
        self.assertFalse(pathlib.Path(bridge.uploads.name).exists())

    def test_parameter_groups_match_test_config_owners(self):
        parameters = {p['name']: p for p in self.support.parameters(0)}
        self.assertEqual(parameters['timeout_pause']['group'], 'Machine Wide')
        self.assertEqual(parameters['gate_homing_max']['group'], 'Unit 0')
        self.assertEqual(parameters['calibrated_bowden_length']['group'], 'Other · Calibration (Unit 0 / gate 0)')
        self.assertTrue(all(p['section'] and p['group'] for p in parameters.values()))

    def test_parameters_use_runtime_guards(self):
        names={p['name'] for p in self.support.parameters(0)}
        self.assertIn('toolhead_ooze_reduction',names)
        self.assertNotIn('extruder_switch_pin',names)


class TestConsoleHosting(unittest.TestCase):
    def setUp(self):
        self.out=io.StringIO()
        with contextlib.redirect_stdout(self.out):
            self.console=Console(parse_args(['--profile','boxturtle','--serve','0','--no-log','--no-live','--no-sim-time','--plain'])).boot()
        self.bridge=self.console.bridge

    def tearDown(self):
        self.console.close()

    def test_the_unit_footer_can_read_each_unit_from_the_bridge(self):
        self.assertIn('mmu_machine', self.bridge.rpc_printer_objects_list(None, {})['objects'])
        unit = self.bridge.rpc_printer_objects_query(None, {'objects': {'mmu_machine': None}})['status']['mmu_machine']['unit_0']
        self.assertEqual((unit['vendor'], unit['display_name']), ('BoxTurtle', 'BoxTurtle-0'))

    def test_the_spoolman_library_is_listed_through_the_bridge(self):
        db = self.console.hh.moonraker.db
        self.assertIn('spoolman', self.bridge.rpc_server_info(None, {})['components'])
        self.assertTrue(self.bridge.rpc_server_spoolman_status(None, {})['spoolman_connected'])
        reply = self.bridge.rpc_server_spoolman_proxy(None, {
            'request_method': 'GET', 'path': '/v1/spool', 'query': 'sort=id:desc', 'use_v2_response': True})
        self.assertIsNone(reply['error'])
        ids = [spool['id'] for spool in reply['response']]
        self.assertEqual(ids, sorted(ids, reverse=True))
        self.assertGreaterEqual(len(db.spools), 100)
        archived = {sid for sid, spool in db.spools.items() if spool.get('archived')}
        self.assertTrue(archived)
        self.assertEqual(set(ids), set(db.spools) - archived)
        missing = self.bridge.rpc_server_spoolman_proxy(None, {
            'request_method': 'GET', 'path': '/v1/spool/999999', 'use_v2_response': True})
        self.assertEqual((missing['response'], missing['error']['status_code']), (None, 404))

    def test_a_spool_is_served_with_what_a_page_reads_from_spoolman(self):
        # A page works the percentage out from initial_weight or the filament's weight, and the
        # progress of the active spool from used_weight. Unset values are left out, never null
        spools = self.bridge.rpc_server_spoolman_proxy(None, {
            'request_method': 'GET', 'path': '/v1/spool', 'use_v2_response': True})['response']
        weighed = [spool for spool in spools if 'remaining_weight' in spool]
        unweighed = [spool for spool in spools if 'remaining_weight' not in spool]
        self.assertTrue(weighed)
        self.assertTrue(unweighed)
        for spool in spools:
            self.assertNotIn(None, spool.values())
            self.assertFalse(spool['archived'])
            for record in (spool, spool['filament'], spool['filament']['vendor']):
                self.assertIn('registered', record)
            self.assertEqual(spool['filament']['diameter'], 1.75)
        for spool in weighed:
            self.assertEqual(spool['filament']['weight'], spool['initial_weight'])
            self.assertAlmostEqual(spool['used_weight'] + spool['remaining_weight'], spool['initial_weight'])
            self.assertGreaterEqual(spool['used_length'], 0)
            self.assertIn('remaining_length', spool)
        for spool in unweighed:
            self.assertNotIn('initial_weight', spool)
            self.assertNotIn('weight', spool['filament'])
            self.assertEqual((spool['used_weight'], spool['used_length']), (0, 0))
        full = next(spool for spool in weighed if spool['remaining_weight'] == spool['initial_weight'] == 1000
                    and spool['filament']['density'] == 1.24)
        self.assertAlmostEqual(full['remaining_length'], 335284, delta=1)    # 1kg of 1.75mm PLA is 335m

    def test_a_page_reads_and_sets_the_active_spool(self):
        sent = []
        self.bridge.notify = lambda method, params: sent.append((method, params))
        self.assertEqual(self.bridge.rpc_server_spoolman_get_spool_id(None, {}), {'spool_id': None})
        spool_id = next(iter(self.console.hh.moonraker.db.spools))
        self.assertEqual(self.bridge.rpc_server_spoolman_post_spool_id(None, {'spool_id': spool_id}),
                         {'spool_id': spool_id})
        self.assertEqual(self.bridge.rpc_server_spoolman_get_spool_id(None, {}), {'spool_id': spool_id})
        self.assertEqual(self.bridge.rpc_server_spoolman_status(None, {})['spool_id'], spool_id)
        self.assertEqual(sent, [('notify_active_spool_set', [{'spool_id': spool_id}])])
        with self.assertRaises(Exception):
            self.bridge.rpc_server_spoolman_post_spool_id(None, {'spool_id': 999999})
        self.bridge.rpc_server_spoolman_post_spool_id(None, {})
        self.assertEqual(self.bridge.rpc_server_spoolman_get_spool_id(None, {}), {'spool_id': None})

    def test_the_spool_happy_hare_activates_is_the_active_spool(self):
        sent = []
        self.bridge.notify = lambda method, params: sent.append((method, params))
        self.console.hh.moonraker_link._dispatch('spoolman_set_active_spool', {'spool_id': 7})
        self.assertEqual(self.bridge.rpc_server_spoolman_get_spool_id(None, {}), {'spool_id': 7})
        self.bridge._pump_active_spool()
        self.bridge._pump_active_spool()
        self.assertEqual(sent, [('notify_active_spool_set', [{'spool_id': 7}])])

    def test_spools_from_the_library_keep_the_primed_weights(self):
        mmu = self.console.hh.mmu
        held = [gate for gate, spool in enumerate(mmu.gate_spool_id) if spool > 0]
        self.assertTrue(held)
        self.assertTrue(any(mmu.gate_remaining_weight[gate] < mmu.gate_initial_weight[gate] for gate in held))

    def test_the_gates_hold_spools_from_the_spoolman_library(self):
        mmu, db = self.console.hh.mmu, self.console.hh.moonraker.db
        held = {gate: sid for gate, sid in enumerate(mmu.gate_spool_id) if sid > 0}
        self.assertTrue(held)
        for gate, sid in held.items():
            self.assertEqual(db.spools[sid]['filament']['material'], mmu.gate_material[gate])
        # Scattered through the library rather than its first few spools
        self.assertGreater(max(held.values()), mmu.num_gates)
        # and a filament that Spoolman has never heard of is in a gate too
        loose = [gate for gate in range(mmu.num_gates) if mmu.gate_status[gate] != 0 and gate not in held]
        self.assertTrue(loose)
        self.assertIsNone(db.find_spool_by_uid('BADCAFE%03X' % loose[0]))

    def test_about_a_fifth_of_the_filament_is_translucent(self):
        mmu, db = self.console.hh.mmu, self.console.hh.moonraker.db
        colours = [spool['filament']['color_hex'] for spool in db.spools.values() if spool['filament']['color_hex']]
        translucent = [colour for colour in colours if len(colour) == 8]
        self.assertTrue(0.1 < len(translucent) / len(colours) < 0.35, len(translucent))
        # In the MMU too, and Spoolman agrees with the gate about it
        gates = [gate for gate, colour in enumerate(mmu.gate_color) if len(colour) == 8]
        self.assertTrue(gates)
        held = [gate for gate in gates if mmu.gate_spool_id[gate] > 0]
        for gate in held:
            self.assertEqual(db.spools[mmu.gate_spool_id[gate]]['filament']['color_hex'].lower(), mmu.gate_color[gate])

    def test_the_library_always_has_the_white_and_black_spools(self):
        for profile in ('boxturtle', 'encoder'):
            with contextlib.redirect_stdout(self.out), mock.patch.object(self.console, 'clear_log'):
                self.bridge.rpc_sim_console_restart(None, {'profile': profile})
            db = self.console.hh.moonraker.db
            self.assertEqual([db.spools[sid]['filament']['color_hex'] for sid in range(1, 5)],
                             ['FFFFFF', 'FFFFFF20', '000000', '00000080'], profile)
            self.assertFalse(any(db.spools[sid].get('archived') for sid in range(1, 5)))

    def test_setup_survives_a_gate_losing_its_spool(self):
        with contextlib.redirect_stdout(self.out):
            self.bridge.rpc_sim_console_restart(None, {'profile': 'boxturtle2_ercf'})
        gate = next(g for g, sid in enumerate(self.console.hh.mmu.gate_spool_id) if sid > 0)
        self.run_script('MMU_GATE_MAP GATE=%d SPOOLID=-1 QUIET=1' % gate)
        setup = self.bridge.rpc_sim_console_setup(None, {'unit': 0})
        self.assertEqual(setup['connection_kind'], 'simulator')

    def test_about_half_of_the_other_library_spools_have_a_tag(self):
        mmu, db = self.console.hh.mmu, self.console.hh.moonraker.db
        others = [sid for sid in db.spools if sid not in mmu.gate_spool_id]
        tagged = [sid for sid in others if db.spool_uids(sid)]
        self.assertTrue(0.35 < len(tagged) / len(others) < 0.65, len(tagged))
        uids = [uid for sid in db.spools for uid in db.spool_uids(sid)]
        self.assertEqual(len(uids), len(set(uids)))

    def test_the_console_is_served_from_its_own_checkout(self):
        url = 'http://127.0.0.1:%d/sim/console/' % self.bridge.port
        with tempfile.TemporaryDirectory() as folder, mock.patch.dict(os.environ, {'HH_CONSOLE_DIR': folder}):
            with self.assertRaises(urllib.error.HTTPError) as missing:
                urllib.request.urlopen(url, timeout=2)
            self.assertIn('git clone', missing.exception.read().decode())
            for name in ('index.html', 'app.js'):
                with open(os.path.join(folder, name), 'w') as f:
                    f.write(name)
            for name in ('', 'app.js'):
                with urllib.request.urlopen(url + name, timeout=2) as response:
                    self.assertEqual(response.read().decode(), name or 'index.html')

    def test_a_checkout_beside_this_one_is_served_from_its_built_folder(self):
        from test.hh import webui_bridge
        with tempfile.TemporaryDirectory() as folder, mock.patch.dict(os.environ, {'HH_CONSOLE_DIR': ''}), \
                mock.patch.object(webui_bridge, 'CONSOLE_CHECKOUT', pathlib.Path(folder)):
            self.assertEqual(webui_bridge.console_dir(), pathlib.Path(folder) / 'dist')
            os.mkdir(os.path.join(folder, 'console'))
            with open(os.path.join(folder, 'console', 'index.html'), 'w') as f:
                f.write('the site before it had a build')
            self.assertEqual(webui_bridge.console_dir(), pathlib.Path(folder) / 'console')

    def run_script(self, script):
        with contextlib.redirect_stdout(self.out):
            return self.bridge.rpc_printer_gcode_script(None, {'script': script})

    def configure_macro(self, macro, name, value):
        self.run_script('SET_GCODE_VARIABLE MACRO=%s VARIABLE=%s VALUE="%s"' % (macro, name, value))

    def test_a_macro_edit_is_recorded_at_once_and_a_repeated_value_leaves_nothing(self):
        with contextlib.redirect_stdout(self.out):
            self.bridge.rpc_sim_console_restart(None, {'profile': 'ercf_vvd'})
        support = self.bridge.console_support
        initial = support.read_telemetry()['records'][0]
        macro = '_MMU_CUT_TIP_VARS'
        old = initial['state']['macros'][macro]['blade_pos']
        self.configure_macro(macro, 'blade_pos', str(old))
        self.assertEqual(support.read_telemetry()['records'], [initial])
        self.configure_macro(macro, 'blade_pos', str(old + 5))
        records = support.read_telemetry()['records']
        self.assertEqual([r['event'] for r in records], ['session', 'state_delta'])
        self.assertEqual(records[-1]['changes'], [dict(path=['macros', macro, 'blade_pos'], value=old+5)])

    def test_grouped_configuration_precedes_move_with_historical_geometry(self):
        with contextlib.redirect_stdout(self.out):
            self.bridge.rpc_sim_console_restart(None, {'profile': 'ercf_vvd'})
        support = self.bridge.console_support
        macro = '_MMU_CUT_TIP_VARS'
        old = next(p['value'] for p in support.macro_parameters() if p['macro'] == macro and p['name'] == 'blade_pos')
        self.configure_macro(macro, 'blade_pos', str(old + 3))
        self.run_script('MMU_TEST_CONFIG UNIT=0 TOOLHEAD_OOZE_REDUCTION=1.5')
        with contextlib.redirect_stdout(self.out):
            self.console.hh.mmu.move_filament('after settings', 1, motor='gear')
        records = support.read_telemetry()['records']
        start = next(r['sequence'] for r in records if r['event'] == 'movement_start')
        config = [c['path'][-1] for r in records if r['event'] == 'state_delta' and r['sequence'] < start for c in r['changes']]
        self.assertEqual(config, ['blade_pos'] + ['toolhead_ooze_reduction'] * 2)  # Both units share the toolhead
        self.assertEqual(records[0]['state']['macros'][macro]['blade_pos'], old)

    def test_a_sensor_toggle_is_recorded_at_once(self):
        support = self.bridge.console_support
        initial = support.read_telemetry()['records'][0]
        name = next(n for n, sensor in initial['state']['printer']['mmu']['sensors'].items() if sensor['enabled'])
        def toggle(enabled):
            with contextlib.redirect_stdout(self.out):
                self.bridge.rpc_sim_console_sensor(None, dict(name=name, enabled=enabled))
        path = ['printer', 'mmu', 'sensors', name, 'enabled']
        for enabled in (False, True):
            toggle(enabled)
            last = support.read_telemetry()['records'][-1]
            self.assertEqual(last['event'], 'state_delta')
            self.assertIn(dict(path=path, value=enabled), last['changes'])
        self.assertTrue(initial['state']['printer']['mmu']['sensors'][name]['enabled'])

    def test_the_web_ui_sets_a_sensor_s_state_and_the_realtime_factor(self):
        sensors = self.console.hh.mmu.sensor_manager.get_sensor_states(all_sensors=True)
        name = next(n for n in sensors if self.console.hh.sensor(n).kind == 'switch')
        for triggered in (True, False):
            with contextlib.redirect_stdout(self.out):
                reply = self.bridge.rpc_sim_console_sensor(None, dict(name=name, triggered=triggered))
            self.assertEqual(reply['triggered'], triggered)
            self.assertEqual(self.console.hh.sensor(name).present, triggered)
        self.assertEqual(self.bridge.rpc_sim_console_realtime(None, {'factor': 0.25}), {'realtime': 0.25})
        self.assertEqual(self.console.args.realtime, 0.25)
        self.assertEqual(self.bridge.rpc_sim_console_setup(None, {'unit': 0})['realtime'], 0.25)
        with self.assertRaises(RpcError):
            self.bridge.rpc_sim_console_realtime(None, {'factor': 2})

    def test_escaped_string_literals_reach_a_macro_variable_unchanged(self):
        # The Happy Hare Console escapes every character (editor.js); the printer must decode it back exactly.
        item = next(p for p in self.bridge.console_support.macro_parameters() if isinstance(p['value'], str))
        text = 'both " and \' quotes; M112\nnext line'
        literal = "'" + ''.join('\\U%08x' % ord(c) for c in text) + "'"
        self.configure_macro(item['macro'], item['name'], literal)
        obj = self.console.hh.printer.lookup_object('gcode_macro ' + item['macro'])
        self.assertEqual(obj.variables[item['name']], text)

    def test_apply_and_reject_hardware(self):
        self.run_script('MMU_TEST_CONFIG UNIT=0 TOOLHEAD_OOZE_REDUCTION=1.5')
        self.assertEqual(self.console.hh.mmu.mmu_unit().toolhead_wrapper.p.toolhead_ooze_reduction,1.5)
        with self.assertRaises(RpcError):
            self.run_script('MMU_TEST_CONFIG UNIT=0 EXTRUDER_SWITCH_PIN=PA1')

    def test_restart_preserves_server_and_replaces_session(self):
        old=self.console.hh.mmu.movement_telemetry.session_id
        port=self.bridge.port
        with contextlib.redirect_stdout(self.out), mock.patch.object(self.console, 'clear_log') as clear_log:
            self.bridge.rpc_sim_console_restart(None,{'profile':'encoder'})
        clear_log.assert_called_once_with()
        self.assertIs(self.console.bridge,self.bridge)
        self.assertEqual(self.bridge.port,port)
        self.assertNotEqual(self.console.hh.mmu.movement_telemetry.session_id,old)
        self.assertEqual(self.console.args.profile,'encoder')
        self.assertIn('Happy Hare console  profile=encoder', self.out.getvalue())
        self.assertIn('Happy Hare Console: http://127.0.0.1:%d/sim/console/' % port, self.out.getvalue())

    def test_a_profile_restarted_from_the_page_has_the_library_too(self):
        with contextlib.redirect_stdout(self.out), mock.patch.object(self.console, 'clear_log'):
            self.bridge.rpc_sim_console_restart(None, {'profile': 'encoder'})
        mmu, db = self.console.hh.mmu, self.console.hh.moonraker.db
        self.assertGreaterEqual(len(db.spools), 100)
        self.assertTrue(any(sid > 0 for sid in mmu.gate_spool_id))

    def test_a_printer_that_uses_spoolman_has_every_filament_from_the_library(self):
        for profile in ('ercf_vvd', 'tradrack'):                        # readonly, and pull
            with contextlib.redirect_stdout(self.out), mock.patch.object(self.console, 'clear_log'):
                self.bridge.rpc_sim_console_restart(None, {'profile': profile})
            mmu, db = self.console.hh.mmu, self.console.hh.moonraker.db
            for gate in range(mmu.num_gates):
                if mmu.gate_status[gate] != 0:
                    self.assertIn(mmu.gate_spool_id[gate], db.spools, '%s gate %d' % (profile, gate))

    def test_restart_tells_connected_pages_the_printer_is_ready_again(self):
        sent=[]
        self.bridge.clients.add(mock.Mock(send_text=sent.append))
        with contextlib.redirect_stdout(self.out):
            self.bridge.rpc_sim_console_restart(None,{'profile':'encoder'})
        self.assertTrue(any('notify_klippy_ready' in text for text in sent))

    def test_uploaded_config_and_failure_recovery(self):
        with tempfile.TemporaryDirectory() as root:
            make_install_tree(root)
            files=[dict(name=str(p.relative_to(root)),text=p.read_text()) for p in pathlib.Path(root).rglob('*.cfg')]
            with contextlib.redirect_stdout(self.out):
                self.bridge.rpc_sim_console_restart(None,{'files':files})
            self.assertEqual(self.console.hh.mmu.num_gates,4)
        previous=self.console.args.profile
        with contextlib.redirect_stdout(self.out), self.assertRaises(Exception):
            self.bridge.rpc_sim_console_restart(None,{'files':[{'name':'printer.cfg','text':'[include mmu/base/*.cfg]'}]})
        self.assertEqual(self.console.args.profile,previous)
        self.assertIsNotNone(self.console.hh.mmu)

    def test_uploaded_mmu_folder_boots_without_a_printer_cfg(self):
        with tempfile.TemporaryDirectory() as root:
            make_install_tree(root)
            files=[dict(name=str(p.relative_to(root)),text=p.read_text()) for p in (pathlib.Path(root)/'mmu').rglob('*.cfg')]
            with contextlib.redirect_stdout(self.out):
                self.assertEqual(self.bridge.rpc_sim_console_restart(None,{'files':files}),{'profile':'mmu'})
            self.assertEqual(self.console.hh.mmu.num_gates,4)

    def test_upload_boots_from_the_outermost_printer_cfg_and_ignores_includes_it_never_reads(self):
        root=pathlib.Path(self.bridge._store_upload([
            dict(name='config/printer.cfg',text='[include /home/pi/extra.cfg]\n[include mmu/base/*.cfg]'),
            dict(name='config/backup/printer.cfg',text=''),dict(name='config/mmu/base/mmu.cfg',text='')]))
        self.assertEqual(self.bridge._upload_config_dir(root),root/'config')
        for files in ([dict(name='base/mmu.cfg',text='')],[dict(name='printer.cfg',text=''),dict(name='mmu.cfg',text='')]):
            with self.assertRaises(RpcError):
                self.bridge._upload_config_dir(pathlib.Path(self.bridge._store_upload(files)))

    def test_an_uploaded_mmu_folder_kept_under_another_name_boots(self):
        with tempfile.TemporaryDirectory() as root:
            make_install_tree(root)
            files=[dict(name='mmu.old/'+str(p.relative_to(pathlib.Path(root)/'mmu')),text=p.read_text()) for p in (pathlib.Path(root)/'mmu').rglob('*.cfg')]
            with contextlib.redirect_stdout(self.out):
                self.assertEqual(self.bridge.rpc_sim_console_restart(None,{'files':files}),{'profile':'mmu.old'})
            self.assertEqual(self.console.hh.mmu.num_gates,4)

    def test_an_upload_from_the_previous_minor_version_is_refused(self):
        files=[dict(name='mmu/base/mmu.cfg',text='[mmu_machine]\nhappy_hare_version: 4.2.0\n')]
        with self.assertRaisesRegex(RpcError,'from Happy Hare 4.2.0'):
            self.bridge.rpc_sim_console_restart(None,{'files':files})

    def test_an_upload_from_an_older_happy_hare_is_refused_by_name(self):
        files=[dict(name='mmu/base/mmu.cfg',text='[mcu mmu]\n'),dict(name='mmu/base/mmu_parameters.cfg',text='[mmu]\nhappy_hare_version: 2.4\t# Stamp\n')]
        with self.assertRaisesRegex(RpcError,'from Happy Hare 2.4'):
            self.bridge.rpc_sim_console_restart(None,{'files':files})

    def test_upload_cannot_escape(self):
        for name,text in [('../bad.cfg',''),('printer.cfg','[include mmu/../../etc/*.cfg]'),('mmu/base/mmu.cfg','[include /etc/*.cfg]'),(3,'x'),('printer.cfg',None)]:
            with self.assertRaises(RpcError):
                self.bridge.rpc_sim_console_restart(None,{'files':[dict(name=name,text=text)]})
