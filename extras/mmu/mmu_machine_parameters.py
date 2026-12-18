# Happy Hare MMU Software
#
# Copyright (C) 2022-2026  moggieuk#6538 (discord)
#                          moggieuk@hotmail.com
#
# Goal: Container for all parameters relating to logical mmu (i.e. all parameters shared across units)
#
# (\_/)
# ( *,*)
# (")_(") Happy Hare Ready
#
# This file may be distributed under the terms of the GNU GPLv3 license.
#
import logging, ast
from typing               import Sequence

# Happy Hare imports
from .mmu_constants       import *
from .mmu_base_parameters import TunableParametersBase, ParamSpec


class MmuMachineParameters(TunableParametersBase):

    # ---- Guards ----

    def _guard_has_sensor(sensor):
        return lambda self: self._mmu_machine.mmu.sensor_manager.has_sensor(sensor)


    # ---- On-change hooks ----

    def _on_spoolman_support(self, old, new):
        if new != old:
            self._mmu_machine.mmu._spoolman_sync()

    def _on_t_macro_color(self, old, new):
        if new != old:
            self._mmu_machine.mmu.gate_maps.update_t_macros()

    def _on_endless_spool_auto_groups(self, old, new):
        if new != old:
            self._mmu_machine.mmu.gate_maps.auto_group_endless_spool()

    def _on_macro_change(self, old, new):
        self._mmu_machine.mmu.init_macros()


    # ---- Specs ----

    _SPECS: Sequence[ParamSpec] = (
        # Printer interaction config
        ParamSpec('timeout_pause',                 'int',   72000, section="PRINTER", limits=dict(minval=120)),
        ParamSpec('default_idle_timeout',          'int',      -1, section="PRINTER", limits=dict(minval=120)),
        ParamSpec('disable_heater',                'int',     600, section="PRINTER", limits=dict(minval=60)),
        ParamSpec('default_extruder_temp',         'float', 200.0, section="PRINTER", limits=dict(minval=0.0)),
        ParamSpec('extruder_temp_variance',        'float',   2.0, section="PRINTER", limits=dict(minval=1.0)),
        ParamSpec('gcode_load_sequence',           'int',       0, section="PRINTER", hidden=True),
        ParamSpec('gcode_unload_sequence',         'int',       0, section="PRINTER", hidden=True),
        ParamSpec('force_form_tip_standalone',     'int',       0, section="PRINTER", limits=dict(minval=0, maxval=1)),
        ParamSpec('slicer_tip_park_pos',           'float',   0.0, section="PRINTER", limits=dict(minval=0.0), guard=lambda self: not self.force_form_tip_standalone),
        ParamSpec('toolhead_unload_test',          'int',       0, section="PRINTER", limits=dict(minval=0, maxval=2), fmt="%d"),
        ParamSpec('force_purge_standalone',        'int',       0, section="PRINTER", limits=dict(minval=0, maxval=1)),
        ParamSpec('purge_volume_multiplier',       'float',   1.0, section="PRINTER", limits=dict(minval=0.0)),
        ParamSpec('purge_material_change_volume',  'float',   0.0, section="PRINTER", limits=dict(minval=0.0)),
        ParamSpec('purge_change_min_volume',       'float',   0.0, section="PRINTER", limits=dict(minval=0.0)),
        ParamSpec('strict_filament_recovery',      'int',       0, section="PRINTER", limits=dict(minval=0, maxval=1)),
        ParamSpec('filament_recovery_on_pause',    'int',       1, section="PRINTER", limits=dict(minval=0, maxval=1)),
        ParamSpec('retry_tool_change_on_error',    'int',       0, section="PRINTER", limits=dict(minval=0, maxval=1)),
        ParamSpec('print_start_detection',         'int',       1, section="PRINTER", limits=dict(minval=0, maxval=1), hidden=True),
        ParamSpec('startup_reset_ttg_map',         'int',       0, section="PRINTER", limits=dict(minval=0, maxval=1), hidden=True),
        ParamSpec('show_error_dialog',             'int',       1, section="PRINTER", limits=dict(minval=0, maxval=1)),

        # Internal macro overrides
        ParamSpec('pause_macro',                   'str',   'PAUSE',                   section="MACROS"),
        ParamSpec('action_changed_macro',          'str',   '_MMU_ACTION_CHANGED',     section="MACROS", hidden=True),
        ParamSpec('print_state_changed_macro',     'str',   '_MMU_PRINT_STATE_CHANGED',section="MACROS", hidden=True),
        ParamSpec('mmu_event_macro',               'str',   '_MMU_EVENT',              section="MACROS", hidden=True),
        ParamSpec('form_tip_macro',                'str',   '_MMU_FORM_TIP',           section="MACROS"),
        ParamSpec('purge_macro',                   'str',   '_MMU_PURGE',              section="MACROS", on_change=_on_macro_change),
        ParamSpec('pre_unload_macro',              'str',   '_MMU_PRE_UNLOAD',         section="MACROS"),
        ParamSpec('post_form_tip_macro',           'str',   '_MMU_POST_FORM_TIP',      section="MACROS"),
        ParamSpec('post_unload_macro',             'str',   '_MMU_POST_UNLOAD',        section="MACROS"),
        ParamSpec('pre_load_macro',                'str',   '_MMU_PRE_LOAD',           section="MACROS"),
        ParamSpec('post_load_macro',               'str',   '_MMU_POST_LOAD',           section="MACROS"),
        ParamSpec('post_preload_macro',            'str',   '_MMU_POST_PRELOAD',        section="MACROS"),
        ParamSpec('unload_sequence_macro',         'str',   '_MMU_UNLOAD_SEQUENCE',    section="MACROS", hidden=True),
        ParamSpec('load_sequence_macro',           'str',   '_MMU_LOAD_SEQUENCE',      section="MACROS", hidden=True),

        # These macros are not currently exposed but provide future flexibility
        ParamSpec('error_macro',                   'str',   '_MMU_ERROR',              section="MACROS", hidden=True),
        ParamSpec('toolhead_homing_macro',         'str',   '_MMU_AUTO_HOME',          section="MACROS", hidden=True),
        ParamSpec('park_macro',                    'str',   '_MMU_PARK',               section="MACROS", hidden=True),
        ParamSpec('save_position_macro',           'str',   '_MMU_SAVE_POSITION',      section="MACROS", hidden=True),
        ParamSpec('restore_position_macro',        'str',   '_MMU_RESTORE_POSITION',   section="MACROS", hidden=True),
        ParamSpec('clear_position_macro',          'str',   '_MMU_CLEAR_POSITION',     section="MACROS", hidden=True),

        # User default (reset state) gate map and TTG map
        ParamSpec('default_ttg_map',               'intlist', [], section="DEFAULT MAPS", hidden=True),
        ParamSpec('default_gate_status',           'intlist', [], section="DEFAULT MAPS", hidden=True),
        ParamSpec('default_gate_filament_name',    'list',    [], section="DEFAULT MAPS", hidden=True),
        ParamSpec('default_gate_material',         'list',    [], section="DEFAULT MAPS", hidden=True),
        ParamSpec('default_gate_vendor',           'list',    [], section="DEFAULT MAPS", hidden=True),
        # Unset is None (never measured), which a floatlist can't express, so a
        # configured default has to cover every gate
        ParamSpec('default_gate_td',               'floatlist', [], section="DEFAULT MAPS", hidden=True),
        ParamSpec('default_gate_td1_color',        'list',    [], section="DEFAULT MAPS", hidden=True),
        ParamSpec('default_gate_color',            'list',    [], section="DEFAULT MAPS", hidden=True),
        ParamSpec('default_gate_temperature',      'intlist', [], section="DEFAULT MAPS", hidden=True),
        ParamSpec('default_gate_spool_id',         'intlist', [], section="DEFAULT MAPS", hidden=True),
        ParamSpec('default_gate_spool_rfid',       'list',    [], section="DEFAULT MAPS", hidden=True),
        ParamSpec('default_gate_speed_override',   'intlist', [], section="DEFAULT MAPS", hidden=True),
        ParamSpec('default_gate_remaining_weight', 'intlist', [], section="DEFAULT MAPS", hidden=True),
        ParamSpec('default_gate_initial_weight',   'intlist', [], section="DEFAULT MAPS", hidden=True),
        ParamSpec('default_endless_spool_groups',  'intlist', [], section="DEFAULT MAPS", hidden=True),

        # TMC current control
        ParamSpec('extruder_form_tip_current',     'int',   100,  section="TOOLHEAD/EXTRUDER", limits=dict(minval=100, maxval=150)),
        ParamSpec('extruder_purge_current',        'int',   100,  section="TOOLHEAD/EXTRUDER", limits=dict(minval=100, maxval=150)),

        # Filament move speeds and acceleration
        ParamSpec('extruder_load_speed',           'float', 15.0, section="TOOLHEAD/EXTRUDER", limits=dict(minval=1.0)),
        ParamSpec('extruder_unload_speed',         'float', 15.0, section="TOOLHEAD/EXTRUDER", limits=dict(minval=1.0)),
        ParamSpec('extruder_sync_load_speed',      'float', 15.0, section="TOOLHEAD/EXTRUDER", limits=dict(minval=1.0)),
        ParamSpec('extruder_sync_unload_speed',    'float', 15.0, section="TOOLHEAD/EXTRUDER", limits=dict(minval=1.0)),
        ParamSpec('extruder_sync_accel',           'float', 400.0,section="TOOLHEAD/EXTRUDER", limits=dict(above=10.0)),
        ParamSpec('extruder_accel',                'float', 400.0,section="TOOLHEAD/EXTRUDER", limits=dict(above=10.0)),
        ParamSpec('extruder_homing_speed',         'float', 15.0, section="TOOLHEAD/EXTRUDER", limits=dict(minval=1.0)),

        # Macro toolhead tuning (max accel default is derived if 0)
        ParamSpec('macro_toolhead_max_accel',      'float',  0.0, section="TOOLHEAD/EXTRUDER", limits=dict(minval=0.0)),
        ParamSpec('macro_toolhead_min_cruise_ratio','float', 0.0, section="TOOLHEAD/EXTRUDER", limits=dict(minval=0.0, below=1.0)),

        # Optional features
        ParamSpec('spoolman_support',              'choice', SPOOLMAN_OFF,  section="FEATURES", choices={o: o for o in SPOOLMAN_OPTIONS}, on_change=_on_spoolman_support),
        ParamSpec('spoolman_pending_id_timeout',   'int',    20,            section="FEATURES", limits=dict(minval=5, maxval=120)),
        ParamSpec('spoolman_nfc_auto_create',      'int',    0,             section="FEATURES", limits=dict(minval=0, maxval=1)),
        ParamSpec('spoolman_nfc_prefer_db_temps',  'int',    0,             section="FEATURES", limits=dict(minval=0, maxval=1)),
        ParamSpec('nfc_tigertag_registry',         'int',    0,             section="FEATURES", limits=dict(minval=0, maxval=1)),
        ParamSpec('spoolman_led_segment',          'choice', 'gate_status', section="FEATURES", choices={o: o for o in ('gate_status', 'status', 'both')}),

        ParamSpec('t_macro_color',                 'choice', T_MACRO_COLOR_SLICER, section="FEATURES", choices={o: o for o in T_MACRO_COLOR_OPTIONS}, on_change=_on_t_macro_color),
        ParamSpec('endless_spool_enabled',         'int',      0, section="FEATURES", limits=dict(minval=0, maxval=1)),
        ParamSpec('endless_spool_on_load',         'int',      0, section="FEATURES", limits=dict(minval=0, maxval=1)),
        ParamSpec('endless_spool_eject_gate',      'int',     -1, section="FEATURES", limits=dict(minval=-1)),
        ParamSpec('endless_spool_auto_groups',     'int',      0, section="FEATURES", limits=dict(minval=0, maxval=1), on_change=_on_endless_spool_auto_groups),
        ParamSpec('bypass_autoload',               'int',      1, section="FEATURES", guard=_guard_has_sensor(SENSOR_EXTRUDER_ENTRY), limits=dict(minval=0, maxval=1)),

        # Logging
        # Level 4 (developer) no longer exists, but a saved 4 is still accepted and logs as trace
        ParamSpec('log_level',                     'int',      1, section="LOGGING", limits=dict(minval=0, maxval=4)),
        ParamSpec('log_file_level',                'int',      2, section="LOGGING", limits=dict(minval=-1, maxval=4)),
        ParamSpec('log_statistics',                'int',      0, section="LOGGING", limits=dict(minval=0, maxval=1)),
        ParamSpec('log_visual',                    'int',      1, section="LOGGING", limits=dict(minval=0, maxval=1)),
        ParamSpec('log_startup_status',            'int',      1, section="LOGGING", limits=dict(minval=0, maxval=1)),
        ParamSpec('log_m117_messages',             'int',      1, section="LOGGING", limits=dict(minval=0, maxval=1)),
        ParamSpec('default_telemetry_mode',        'choice', 'off', section="LOGGING", choices={o: o for o in TELEMETRY_MODES}, hidden=True),

        # Cosmetic console stuff
        ParamSpec('console_stat_columns',          'list', ['unload', 'load', 'total'],     section="CONSOLE", hidden=True),
        ParamSpec('console_stat_rows',             'list', ['total', 'job', 'job_average'], section="CONSOLE", hidden=True),
        ParamSpec('console_gate_stat',             'choice', GATE_STATS_STRING,             section="CONSOLE", choices={o: o for o in GATE_STATS_TYPES}),
        ParamSpec('console_always_output_full',    'int',      1, section="CONSOLE", limits=dict(minval=0, maxval=1)),

        # Turn off splash bling for boring people
        ParamSpec('console_show_colored_text',     'int',      1, section="CONSOLE", limits=dict(minval=0, maxval=1)),
        ParamSpec('console_show_filament_color',   'int',      1, section="CONSOLE", limits=dict(minval=0, maxval=1)),
        ParamSpec('console_show_bold_filament',    'int',      1, section="CONSOLE", limits=dict(minval=0, maxval=1)),

        # Build tuples of drying temp / drying time indexed by filament type
        # Stored as a string in config and parsed into a dict in _post_load_fixups()
        ParamSpec('drying_data',                   'str',   "{}", section="DRYING", hidden=True),

        # Currently hidden and testing options
        ParamSpec('test_random_failures',          'int',      0, section="TESTING", limits=dict(minval=0, maxval=1),  hidden=True),
        ParamSpec('test_force_in_print',           'int',      0, section="TESTING", limits=dict(minval=0, maxval=1),  hidden=True),

        # Klipper tuning (aka hacks) -------
        ParamSpec('suppress_klipper_warnings',     'int',      0, section="KLIPPER TUNING", limits=dict(minval=0, maxval=1),  hidden=True),
        ParamSpec('update_trsync',                 'int',      0, section="KLIPPER TUNING", limits=dict(minval=0, maxval=1),  hidden=True),
        ParamSpec('canbus_comms_retries',          'int',      3, section="KLIPPER TUNING", limits=dict(minval=1, maxval=10), hidden=True),
        ParamSpec('update_bit_max_time',           'int',      0, section="KLIPPER TUNING", limits=dict(minval=0, maxval=1),  hidden=True),
        ParamSpec('update_aht10_commands',         'int',      0, section="KLIPPER TUNING", limits=dict(minval=0, maxval=1),  hidden=True),
        ParamSpec('sensor_min_debounce_delay',     'float',  0.0, section="KLIPPER TUNING", limits=dict(minval=0.0, maxval=1.0)),
    )


    def __init__(self, config, mmu_machine):
        self._mmu_machine = mmu_machine
        super().__init__(config)


    def _post_load_fixups(self):
        """
        Run once after initial loading to make final changes to instance variables
        """

        # Make sure we have no extra quoting
        self.form_tip_macro          = (self.form_tip_macro or '').replace("'", "")
        self.purge_macro             = (self.purge_macro or '').replace("'", "")
        self.pre_unload_macro        = (self.pre_unload_macro or '').replace("'", "")
        self.post_form_tip_macro     = (self.post_form_tip_macro or '').replace("'", "")
        self.post_unload_macro       = (self.post_unload_macro or '').replace("'", "")
        self.pre_load_macro          = (self.pre_load_macro or '').replace("'", "")
        self.post_load_macro         = (self.post_load_macro or '').replace("'", "")
        self.unload_sequence_macro   = (self.unload_sequence_macro or '').replace("'", "")
        self.load_sequence_macro     = (self.load_sequence_macro or '').replace("'", "")

        # Ensure list-ish fields are NEW lists
        self.default_ttg_map              = list(self.default_ttg_map)
        self.default_gate_status          = list(self.default_gate_status)
        self.default_gate_filament_name   = list(self.default_gate_filament_name)
        self.default_gate_material        = list(self.default_gate_material)
        self.default_gate_vendor          = list(self.default_gate_vendor)
        self.default_gate_td              = list(self.default_gate_td)
        self.default_gate_td1_color       = list(self.default_gate_td1_color)
        self.default_gate_color           = list(self.default_gate_color)
        self.default_gate_temperature     = list(self.default_gate_temperature)
        self.default_gate_spool_id        = list(self.default_gate_spool_id)
        self.default_gate_spool_rfid      = list(self.default_gate_spool_rfid)
        self.default_gate_speed_override  = list(self.default_gate_speed_override)
        self.default_gate_remaining_weight = list(self.default_gate_remaining_weight)
        self.default_gate_initial_weight  = list(self.default_gate_initial_weight)
        self.default_endless_spool_groups = list(self.default_endless_spool_groups)

        self.console_stat_columns         = list(self.console_stat_columns)
        self.console_stat_rows            = list(self.console_stat_rows)

        # endless_spool_eject_gate maxval depends on gate count
        max_gate = self._mmu_machine.num_gates - 1
        if self.endless_spool_eject_gate < -1:
            self.endless_spool_eject_gate = -1
        elif self.endless_spool_eject_gate > max_gate:
            self.endless_spool_eject_gate = max_gate

        # Parse drying_data (string) into dict with upper-case keys (exact behavior)
        drying_data_str = self.drying_data
        try:
            drying_data = ast.literal_eval(drying_data_str) if drying_data_str is not None else {}
            self.drying_data = dict((str(k).upper(), v) for k, v in drying_data.items())
        except Exception as e:
            raise self._config.error("Unparsable 'drying_data' parameter: %s" % str(e))
