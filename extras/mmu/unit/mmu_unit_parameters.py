# Happy Hare MMU Software
#
# Copyright (C) 2022-2026  moggieuk#6538 (discord)
#                          moggieuk@hotmail.com
#
# Goal: Container for all mmu unit parameters (runtime editable)
#
# (\_/)
# ( *,*)
# (")_(") Happy Hare Ready
#
# This file may be distributed under the terms of the GNU GPLv3 license.
#

import logging
from typing                import Any, Dict, Sequence

# Happy Hare imports
from ..mmu_constants       import *
from ..mmu_base_parameters import TunableParametersBase, ParamSpec
from .mmu_fan_manager      import FAN_TEMPERATURE_SOURCES


class MmuUnitParameters(TunableParametersBase):
    """
    MMU-unit specific tunable parameters container.
    """

    # ---- Guards ----

    def _guard_has_encoder(self):
        return self._mmu_unit.has_encoder()

    def _guard_has_filament_buffer(self):
        return self._mmu_unit.has_filament_buffer()

    def _guard_has_buffer(self):
        return self._mmu_unit.has_buffer()

    def _guard_has_espooler(self):
        return self._mmu_unit.has_espooler()

    def _guard_has_heater(self):
        return self._mmu_unit.has_heater()

    def _guard_has_td1(self):
        return self._mmu_unit.has_td1()

    def _guard_has_fan(self):
        return self._mmu_unit.has_fan()

    def _guard_has_flowguard(self):
        return self._guard_has_encoder or self._guard_has_buffer

    def _validate_gate_homing_endstop(self, value):
        if value == SENSOR_EXTRUDER_ENTRY and self._mmu_unit.require_bowden_move:
            raise ValueError(
                "gate_homing_endstop '%s' requires require_bowden_move to be 0"
                % SENSOR_EXTRUDER_ENTRY)
        if value != SENSOR_EXTRUDER_ENTRY and not self._mmu_unit.require_bowden_move:
            raise ValueError(
                "gate_homing_endstop must be '%s' when require_bowden_move is 0 (got '%s')"
                % (SENSOR_EXTRUDER_ENTRY, value))
        # Refused before the endstop changes, so nothing is left half applied
        self._validate_gate_endstop_to_encoder(getattr(self, 'gate_endstop_to_encoder', -1.), endstop=value)

    def _validate_gate_preload_endstop(self, value):
        # On a no-bowden unit mmu_shared_exit is only an alias for the extruder sensor, and
        # only within the per-gate sensor map. _shared_gate_path_occupied() resolves against
        # the global registry and so cannot see it, leaving that guard silently dead. Same
        # switch either way, so require the name that resolves.
        if value == SENSOR_SHARED_EXIT and not self._mmu_unit.require_bowden_move:
            raise ValueError(
                "gate_preload_endstop must be '%s' rather than '%s' when require_bowden_move "
                "is 0 (they are the same sensor)" % (SENSOR_EXTRUDER_ENTRY, SENSOR_SHARED_EXIT))

    def _guard_sync_tunable(self):
        return not self._mmu_unit.filament_always_gripped

    def _guard_has_sensor(sensor):
        return lambda self: self._mmu_unit.mmu.sensor_manager.has_sensor(sensor)


    # ---- On-change hooks ----

    def _on_flowguard_enabled(self, old, new):
        if new != old:
            self._mmu_unit.sync_feedback.config_flowguard_feature(new)

    def _on_encoder_change(self, old, new):
        if new != old:
            u = self._mmu_unit
            if u.sync_feedback.flowguard_active and u.encoder.active_mmu_unit is u:
                # If we own the active encoder make sure config change gets to it immediately
                u.encoder.enable_flowguard(u)
                u.sync_feedback.telemetry_encoder_changed() # Off stops the recording of it too

    def _on_gate_homing_endstop(self, old, new):
        if new != old:
            self._mmu_unit.calibrator.adjust_bowden_lengths_on_homing_change()
            # re-check values whose legal sign/direction depends on this endstop
            self._validate_gate_parking_distance(self.gate_parking_distance)
            if not self.gate_preload_endstop:
                self._validate_gate_preload_parking_distance(self.gate_preload_parking_distance)
                self._validate_nfc_preload_clear_distance(self.nfc_preload_clear_distance)
            self._validate_nfc_neighbor_evict_distance(self.nfc_neighbor_evict_distance)
            self._validate_nfc_gate_clear_distance(self.nfc_gate_clear_distance)

    def _on_gate_preload_endstop(self, old, new):
        if new != old:
            self._validate_gate_preload_parking_distance(self.gate_preload_parking_distance)
            self._validate_nfc_preload_clear_distance(self.nfc_preload_clear_distance)
            self._validate_sensorless_preload_profile()

    def _on_gate_homing_max(self, old, new):
        if new != old:
            self._validate_nfc_gate_clear_distance(self.nfc_gate_clear_distance)

    def _on_gate_parking_distance(self, old, new):
        if new != old:
            self._validate_nfc_gate_clear_distance(self.nfc_gate_clear_distance)

    def _on_gate_preload_homing_max(self, old, new):
        if new != old:
            self._validate_nfc_preload_clear_distance(self.nfc_preload_clear_distance)
            self._validate_sensorless_preload_profile()

    def _on_gate_preload_parking_distance(self, old, new):
        if new != old:
            self._validate_nfc_preload_clear_distance(self.nfc_preload_clear_distance)
            self._validate_sensorless_preload_profile()

    def _on_flowguard_tuning_change(self, old, new):
        # Push live FlowGuard tuning (relief) to a running controller
        if new != old:
            self._mmu_unit.sync_feedback.apply_flowguard_tuning()

    def _on_twolevel_tuning_change(self, old, new):
        # Push live twolevel speed/boost multipliers to a running controller
        if new != old:
            self._mmu_unit.sync_feedback.apply_twolevel_tuning()

    def _on_sync_feedback_extrude_threshold_change(self, old, new):
        # Apply new extruder sampling threshold immediately if we're active
        if new != old:
            self._mmu_unit.sync_feedback.apply_extrude_threshold()

    def _on_fan_threshold_change(self, old, new):
        manager = getattr(self._mmu_unit, 'fan_manager', None)
        if new != old and manager is not None:
            manager.reset_thresholds()

    def _on_fan_polling_change(self, old, new):
        manager = getattr(self._mmu_unit, 'fan_manager', None)
        if new != old and manager is not None:
            manager.refresh()

    def _on_default_fan_temperature_source_change(self, old, new):
        manager = getattr(self._mmu_unit, 'fan_manager', None)
        if new != old and manager is not None:
            manager.reset_temperature_sources()

    def _on_fan_control_enabled(self, old, new):
        manager = getattr(self._mmu_unit, 'fan_manager', None)
        if new != old and manager is not None:
            manager.set_enabled(bool(new))

    def _on_fan_forced(self, old, new):
        manager = getattr(self._mmu_unit, 'fan_manager', None)
        if new != old and manager is not None:
            manager.set_mode(new)


    # ---- Validators ----

    def _validate_default_fan_on_temp(self, value):
        if hasattr(self, 'default_fan_off_temp') and value < self.default_fan_off_temp:
            raise ValueError("default_fan_on_temp must be greater than or equal to default_fan_off_temp")

    def _validate_default_fan_off_temp(self, value):
        if hasattr(self, 'default_fan_on_temp') and value > self.default_fan_on_temp:
            raise ValueError("default_fan_off_temp must be less than or equal to default_fan_on_temp")

    def _validate_nfc_gate_jog_scan_window(self, value):
        # empty disables MMU_NFC_SCAN; values are targets from the homing datum, not park
        if not value:
            return
        if len(value) != 2:
            raise ValueError("nfc_gate_jog_scan_window must be two values (neg, pos), e.g. 0,480")
        neg, pos = value[0], value[1]
        if neg > 0 or pos < 0:
            raise ValueError("nfc_gate_jog_scan_window must be (neg, pos) with neg <= 0 <= pos")
        if abs(neg) > self.gate_homing_max:
            raise ValueError(
                "nfc_gate_jog_scan_window backward reach (%.1fmm) cannot exceed gate_homing_max (%.1fmm)"
                % (abs(neg), self.gate_homing_max)
            )
        # forward reach past a shared datum is deliberately not rejected here (runtime-only property)

    def _validate_nfc_preload_jog_scan_window(self, value):
        # empty disables scan-on-miss during MMU_PRELOAD; datum-relative like the gate window
        endstop = self.gate_preload_endstop or self.gate_homing_endstop # '' inherits gate_homing_endstop
        if endstop == SENSOR_GATE_NONE or not value:
            return
        if len(value) != 2:
            raise ValueError("nfc_preload_jog_scan_window must be two values (neg, pos), e.g. 0,480")
        neg, pos = value[0], value[1]
        if neg > 0 or pos < 0:
            raise ValueError("nfc_preload_jog_scan_window must be (neg, pos) with neg <= 0 <= pos")
        if abs(neg) > self.gate_preload_homing_max:
            raise ValueError(
                "nfc_preload_jog_scan_window backward reach (%.1fmm) cannot exceed gate_preload_homing_max (%.1fmm)"
                % (abs(neg), self.gate_preload_homing_max)
            )

    def _validate_nfc_neighbor_evict_distance(self, value):
        # 0 disables eviction; datum-relative, must fit the gate jog scan window
        if not value:
            return
        window = self.nfc_gate_jog_scan_window
        if not window or len(window) != 2 or (window[0] == 0 and window[1] == 0):
            raise ValueError(
                "nfc_neighbor_evict_distance requires nfc_gate_jog_scan_window to be "
                "configured - the eviction jog travels within that same window regardless "
                "of which operation (preload or MMU_NFC_SCAN) it is protecting")
        neg, pos = window[0], window[1]
        if value > pos:
            raise ValueError(
                "nfc_neighbor_evict_distance forward jog (%.1fmm) cannot exceed the forward "
                "reach of nfc_gate_jog_scan_window (%.1fmm)" % (value, pos))
        if value < neg:
            raise ValueError(
                "nfc_neighbor_evict_distance backward jog (%.1fmm) cannot exceed the backward "
                "reach of nfc_gate_jog_scan_window (%.1fmm)" % (value, neg))
        if value > 0 and self.gate_homing_endstop in SHARED_GATE_ENDSTOPS:
            raise ValueError(
                "nfc_neighbor_evict_distance must be a backward jog (< 0) unless "
                "gate_homing_endstop is '%s' - every gate shares the forward path through "
                "'%s' (got %.1f)"
                % (SENSOR_EXIT_PREFIX, self.gate_homing_endstop, value))

    def _validate_nfc_gate_clear_distance(self, value):
        # 0 disables; park-relative jog-and-restore, bounded by the gate homing budget
        if not value:
            return
        self._validate_nfc_clear_reach(
            'nfc_gate_clear_distance', value, self.gate_parking_distance,
            self.gate_homing_max)
        if value > 0 and self.gate_homing_endstop in SHARED_GATE_ENDSTOPS:
            raise ValueError(
                "nfc_gate_clear_distance must be a backward jog (< 0) unless "
                "gate_homing_endstop is '%s' - every gate shares the forward path through "
                "'%s' (got %.1f)"
                % (SENSOR_EXIT_PREFIX, self.gate_homing_endstop, value))

    def _validate_nfc_preload_clear_distance(self, value):
        # 0 disables; independent of nfc_gate_clear_distance, can differ including in sign
        endstop = self.gate_preload_endstop or self.gate_homing_endstop # '' inherits gate_homing_endstop
        if endstop == SENSOR_GATE_NONE or not value:
            return
        self._validate_nfc_clear_reach(
            'nfc_preload_clear_distance', value, self.gate_preload_parking_distance,
            self.gate_preload_homing_max)
        if value > 0 and endstop in SHARED_GATE_ENDSTOPS:
            raise ValueError(
                "nfc_preload_clear_distance must be a backward jog (< 0) unless the preload "
                "endstop is '%s' - every gate shares the forward path through '%s' (got %.1f)"
                % (SENSOR_EXIT_PREFIX, endstop, value))

    def _validate_nfc_clear_reach(self, name, value, parking_distance, homing_max):
        # The move is relative to park, but both its magnitude and its furthest backward
        # target must stay inside the profile's configured recovery reach. Otherwise the
        # open-loop return can lose the filament after retracting it out of the drive.
        target = parking_distance + value
        if abs(value) > homing_max:
            raise ValueError(
                "%s jog magnitude (%.1fmm) cannot exceed its homing maximum (%.1fmm)"
                % (name, abs(value), homing_max))
        if target < -homing_max:
            raise ValueError(
                "%s reaches %.1fmm behind the homing datum after parking, beyond its "
                "homing maximum (%.1fmm)" % (name, target, homing_max))

    # Parking distance sign convention: -ve = retraction (toward the gate/gears), +ve =
    # extrusion (forward, past the sensor). Parking forward past the sensor is only safe
    # on the per-gate mmu_exit sensor; the shared mmu_shared_exit, encoder and
    # extruder_entry endstops must park with a retraction.

    def _validate_bowden_move_chunk(self, value):
        # 0 disables; a shorter chunk is mostly bowden slack to the encoder
        if value and value < 50.:
            raise ValueError("bowden_move_chunk must be 0 (off) or at least 50mm (got %.1f)" % value)

    def _validate_gate_parking_distance(self, value):
        if value > 0 and self.gate_homing_endstop != SENSOR_EXIT_PREFIX:
            raise ValueError(
                "gate_parking_distance must be a retraction (<= 0) unless gate_homing_endstop "
                "is '%s' (got %.1f with endstop '%s')"
                % (SENSOR_EXIT_PREFIX, value, self.gate_homing_endstop))

    # An encoder per gate sits on its gate's own path, so before the point where the gates merge

    def _validate_endless_spool_runout_sensors(self, value):
        for sensor in value:
            if sensor in (SENSOR_EXTRUDER_ENTRY, SENSOR_TOOLHEAD):
                raise ValueError(
                    "can't include '%s': a runout seen there has the filament end at the toolhead, "
                    "which EndlessSpool can't recover from" % sensor)
            if sensor not in ENDLESS_SPOOL_RUNOUT_SENSORS:
                raise ValueError("unknown sensor '%s'. Options are: %s" % (sensor, ", ".join(ENDLESS_SPOOL_RUNOUT_SENSORS)))

    def _validate_gate_endstop_to_encoder(self, value, endstop=None):
        if (value >= 0 and (endstop or self.gate_homing_endstop) == SENSOR_SHARED_EXIT
                and len(getattr(self._mmu_unit, 'encoders', ())) > 1):
            raise ValueError(
                "gate_endstop_to_encoder must be negative with an encoder per gate and "
                "gate_homing_endstop '%s': the encoders are before the shared exit (got %.1f)"
                % (SENSOR_SHARED_EXIT, value))

    def _validate_gate_preload_parking_distance(self, value):
        endstop = self.gate_preload_endstop or self.gate_homing_endstop # '' inherits gate_homing_endstop
        if value > 0 and endstop not in [SENSOR_EXIT_PREFIX, SENSOR_GATE_NONE]:
            raise ValueError(
                "gate_preload_parking_distance must be a retraction (<= 0) unless the preload "
                "endstop is '%s' (got %.1f with endstop '%s')"
                % (SENSOR_EXIT_PREFIX, value, endstop))

    def _validate_sensorless_preload_profile(self):
        endstop = self.gate_preload_endstop or self.gate_homing_endstop # '' inherits gate_homing_endstop
        if endstop != SENSOR_GATE_NONE:
            return
        if self.gate_preload_homing_max <= 0:
            raise ValueError(
                "gate_preload_homing_max must be greater than 0 when gate_preload_endstop "
                "is '%s' (got %.1f)" % (SENSOR_GATE_NONE, self.gate_preload_homing_max))


    # ---- Specs ----

    _SPECS: Sequence[ParamSpec] = (
        # Gate loading
        ParamSpec('gate_homing_endstop',              'choice', SENSOR_ENCODER, section="GATE HOMING", choices={o: o for o in GATE_ENDSTOPS}, validator=_validate_gate_homing_endstop, on_change=_on_gate_homing_endstop),
        ParamSpec('gate_homing_max',                  'float', 100.0, section="GATE HOMING", limits=dict(minval=10), on_change=_on_gate_homing_max),
        ParamSpec('gate_parking_distance',            'float', -10.0, section="GATE HOMING", validator=_validate_gate_parking_distance, on_change=_on_gate_parking_distance),
        ParamSpec('gate_load_attempts',               'int',       1, section="GATE HOMING", limits=dict(minval=1, maxval=20)),

        # Gate preloading
        ParamSpec('gate_preload_endstop',             'choice',   '', section="GATE HOMING", choices={o: o for o in (GATE_ENDSTOPS + [SENSOR_GATE_NONE, ''])}, validator=_validate_gate_preload_endstop, on_change=_on_gate_preload_endstop),
        ParamSpec('gate_preload_homing_max',          'float', lambda self: self.gate_homing_max, section="GATE HOMING", on_change=_on_gate_preload_homing_max),
        ParamSpec('gate_preload_parking_distance',    'float', -10.0, section="GATE HOMING", validator=_validate_gate_preload_parking_distance, on_change=_on_gate_preload_parking_distance),
        ParamSpec('gate_preload_attempts',            'int',       2, section="GATE HOMING", limits=dict(minval=1, maxval=20)),
        ParamSpec('gate_autoload',                    'int',       1, section="GATE HOMING", limits=dict(minval=0, maxval=1)),

        ParamSpec('gate_endstop_to_encoder',          'float',   0.0, section="GATE HOMING", validator=_validate_gate_endstop_to_encoder, guard=_guard_has_encoder),
        ParamSpec('gate_post_encoder_clearance',      'float',   0.0, section="GATE HOMING",                                    guard=_guard_has_encoder),
        ParamSpec('gate_final_eject_distance',        'float',   0.0, section="GATE HOMING"),

        # NFC / RFID reading
        ParamSpec('nfc_gate_jog_scan_window',         'floatlist', [0.0, 0.0], section="NFC",                                   validator=_validate_nfc_gate_jog_scan_window),
        ParamSpec('nfc_preload_jog_scan_window',      'floatlist', lambda self: self.nfc_gate_jog_scan_window, section="NFC",   validator=_validate_nfc_preload_jog_scan_window),
        ParamSpec('nfc_neighbor_check',               'int',       0, section="NFC", limits=dict(minval=0, maxval=1)),
        ParamSpec('nfc_neighbor_evict_distance',      'float',   0.0, section="NFC",                                           validator=_validate_nfc_neighbor_evict_distance),
        ParamSpec('nfc_gate_clear_distance',          'float',   0.0, section="NFC",                                           validator=_validate_nfc_gate_clear_distance),
        ParamSpec('nfc_preload_clear_distance',       'float', lambda self: self.nfc_gate_clear_distance, section="NFC",      validator=_validate_nfc_preload_clear_distance),
        ParamSpec('nfc_field_probe_reads',            'int',       3, section="NFC", limits=dict(minval=1, maxval=10)),
        ParamSpec('nfc_deep_read',                    'int',       0, section="NFC", limits=dict(minval=0, maxval=1)),
        ParamSpec('nfc_led_segment',                  'str',  'auto', section="NFC"),

        # TD-1 filament measurement
        ParamSpec('td1_capture_timeout',              'float',  5.0,  section="TD-1", limits=dict(above=0.0),                   guard=_guard_has_td1),
        ParamSpec('td1_auto_update',                  'int',    0,    section="TD-1", limits=dict(minval=0, maxval=1),          guard=_guard_has_td1),
        ParamSpec('td1_capture_on_load',              'int',    0,    section="TD-1", limits=dict(minval=0, maxval=1),          guard=_guard_has_td1),
        ParamSpec('td1_led_segment',                  'str',  'auto', section="TD-1",                                           guard=_guard_has_td1),

        # Bowden
        ParamSpec('bowden_homing_max',                'float',2000.0, section="BOWDEN MOVE", limits=dict(minval=100.0)),
        ParamSpec('bowden_load_homing_buffer',        'float',  20.0, section="BOWDEN MOVE", limits=dict(minval=0.0, maxval=500)),
        ParamSpec('bowden_unload_homing_buffer',      'float',  40.0, section="BOWDEN MOVE", limits=dict(minval=0.0, maxval=500)),
        ParamSpec('bowden_apply_correction',          'int',       0, section="BOWDEN MOVE", limits=dict(minval=0, maxval=1),   guard=_guard_has_encoder),
        ParamSpec('bowden_allowable_encoder_delta',   'float',  20.0, section="BOWDEN MOVE", limits=dict(minval=1.0),           guard=_guard_has_encoder),
        ParamSpec('bowden_pre_unload_test',           'int',       0, section="BOWDEN MOVE", limits=dict(minval=0, maxval=1),   guard=_guard_has_encoder),
        ParamSpec('bowden_pre_unload_error_tolerance','int',     100, section="BOWDEN MOVE", limits=dict(minval=0, maxval=100), guard=_guard_has_encoder),
        ParamSpec('bowden_move_error_tolerance',      'int',      60, section="BOWDEN_MOVE", limits=dict(minval=0, maxval=100), guard=_guard_has_encoder),
        ParamSpec('bowden_move_chunk',                'float',   0.0, section="BOWDEN MOVE", validator=_validate_bowden_move_chunk,  guard=_guard_has_encoder),

        # Extruder/Toolhead
        ParamSpec('extruder_force_homing',            'int',       0, section="EXTRUDER MOVE", limits=dict(minval=0, maxval=1)),
        ParamSpec('extruder_homing_endstop',          'choice', SENSOR_EXTRUDER_NONE, section="EXTRUDER MOVE", choices={o: o for o in EXTRUDER_ENDSTOPS}),
        ParamSpec('extruder_homing_max',              'float',  50.0, section="EXTRUDER MOVE", limits=dict(above=10.0)),
        ParamSpec('extruder_collision_homing_step',   'int',       3, section="EXTRUDER MOVE", limits=dict(minval=2, maxval=5), guard=_guard_has_encoder),
        ParamSpec('toolhead_homing_max',              'float',  20.0, section="EXTRUDER MOVE", limits=dict(minval=0.0),         guard=_guard_has_sensor(SENSOR_TOOLHEAD)),
        ParamSpec('toolhead_unload_safety_margin',    'float',  10.0, section="EXTRUDER MOVE", limits=dict(minval=0.0)),
        ParamSpec('toolhead_move_error_tolerance',    'int',      80, section="EXTRUDER MOVE", limits=dict(minval=0, maxval=100)),
        ParamSpec('toolhead_entry_tension_test',      'int',       1, section="EXTRUDER MOVE", limits=dict(minval=0, maxval=1)),
        ParamSpec('toolhead_post_load_tighten',       'int',      60, section="EXTRUDER MOVE", limits=dict(minval=0, maxval=100)),
        ParamSpec('toolhead_post_load_tension_adjust','int',       1, section="EXTRUDER MOVE", limits=dict(minval=0, maxval=1)),

        # Sync motor control and currents
        ParamSpec('sync_to_extruder',                 'int',       0, section="MOTOR CONTROL", limits=dict(minval=0, maxval=1), guard=_guard_sync_tunable),
        ParamSpec('sync_form_tip',                    'int',       0, section="MOTOR CONTROL", limits=dict(minval=0, maxval=1), guard=_guard_sync_tunable),
        ParamSpec('sync_purge',                       'int',       0, section="MOTOR CONTROL", limits=dict(minval=0, maxval=1), guard=_guard_sync_tunable),
        ParamSpec('extruder_collision_homing_current','int',      50, section="MOTOR CONTROL", limits=dict(minval=10, maxval=100)),
        ParamSpec('sync_gear_current',                'int',      50, section="MOTOR CONTROL", limits=dict(minval=10, maxval=100)),

        # Filament motion
        ParamSpec('gear_load_speed',                  'float', 100.0, section="FILAMENT MOVEMENT SPEEDS", limits=dict(minval=10.0)),
        ParamSpec('gear_load_accel',                  'float', 100.0, section="FILAMENT MOVEMENT SPEEDS", limits=dict(minval=10.0)),
        ParamSpec('gear_from_filament_buffer_speed',  'float', 150.0, section="FILAMENT MOVEMENT SPEEDS", limits=dict(minval=10.0),   guard=_guard_has_filament_buffer),
        ParamSpec('gear_from_filament_buffer_accel',  'float', 400.0, section="FILAMENT MOVEMENT SPEEDS", limits=dict(minval=10.0),   guard=_guard_has_filament_buffer),
        ParamSpec('gear_unload_speed',                'float', lambda self: self.gear_load_speed, section="FILAMENT MOVEMENT SPEEDS", limits=dict(minval=10.0)),
        ParamSpec('gear_unload_accel',                'float', lambda self: self.gear_load_accel, section="FILAMENT MOVEMENT SPEEDS", limits=dict(minval=10.0)),
        ParamSpec('gear_short_move_speed',            'float',  80.0, section="FILAMENT MOVEMENT SPEEDS", limits=dict(minval=1.0)),
        ParamSpec('gear_short_move_accel',            'float', 400.0, section="FILAMENT MOVEMENT SPEEDS", limits=dict(minval=10.0)),
        ParamSpec('gear_short_move_threshold',        'float', lambda self: self.gate_homing_max, section="FILAMENT MOVEMENT SPEEDS", limits=dict(minval=1.0)),
        ParamSpec('gear_homing_speed',                'float', 150.0, section="FILAMENT MOVEMENT SPEEDS", limits=dict(minval=1.0)),
        ParamSpec('gear_buzz_accel',                  'float',1000.0, section="FILAMENT MOVEMENT SPEEDS", limits=dict(minval=10.0), hidden=True),

        ParamSpec('virtual_sensor_homing_speed',      'float',  15.0, section="FILAMENT MOVEMENT SPEEDS", limits=dict(minval=1.0, maxval=40.0), guard=_guard_has_buffer),

        # Encoder
        ParamSpec('encoder_dwell',                    'float',   0.1, section="ENCODER",    limits=dict(minval=0.0, maxval=2.0),  hidden=True),
        ParamSpec('encoder_move_step_size',           'float',  15.0, section="ENCODER",    limits=dict(minval=5.0, maxval=25.0), guard=_guard_has_encoder),

        # eSpooler
        ParamSpec('espooler_min_distance',            'float',  50.0, section="ESPOOLER",   limits=dict(above=0.0),              guard=_guard_has_espooler),
        ParamSpec('espooler_max_stepper_speed',       'float', 300.0, section="ESPOOLER",   limits=dict(above=0.0),              guard=_guard_has_espooler),
        ParamSpec('espooler_min_stepper_speed',       'float',   0.0, section="ESPOOLER",   limits=dict(minval=0.0, below=lambda self: self.espooler_max_stepper_speed), guard=_guard_has_espooler),
        ParamSpec('espooler_speed_exponent',          'float',   0.5, section="ESPOOLER",   limits=dict(above=0.0),              guard=_guard_has_espooler),
        ParamSpec('espooler_assist_reduced_speed',    'int',      50, section="ESPOOLER",   limits=dict(minval=0, maxval=100),   guard=_guard_has_espooler),
        ParamSpec('espooler_full_spool_power',        'int',     100, section="ESPOOLER",   limits=dict(minval=10, maxval=100),   guard=_guard_has_espooler),
        ParamSpec('espooler_printing_power',          'int',       0, section="ESPOOLER",   limits=dict(minval=0, maxval=100),   guard=_guard_has_espooler),
        ParamSpec('espooler_assist_extruder_move_length','float',100.0, section="ESPOOLER", limits=dict(above=10.0),             guard=_guard_has_espooler),
        ParamSpec('espooler_assist_burst_power',      'int',      50, section="ESPOOLER",   limits=dict(minval=0, maxval=100),   guard=_guard_has_espooler),
        ParamSpec('espooler_assist_burst_duration' ,  'float',   0.4, section="ESPOOLER",   limits=dict(above=0.0, maxval=10.0), guard=_guard_has_espooler),
        ParamSpec('espooler_assist_burst_trigger',    'int',       0, section="ESPOOLER",   limits=dict(minval=0, maxval=1),     guard=_guard_has_espooler),
        ParamSpec('espooler_assist_burst_trigger_max','int',       3, section="ESPOOLER",   limits=dict(minval=1),               guard=_guard_has_espooler),
        ParamSpec('espooler_rewind_burst_power',      'int',      50, section="ESPOOLER",   limits=dict(minval=0, maxval=100),   guard=_guard_has_espooler),
        ParamSpec('espooler_rewind_burst_duration' ,  'float',   0.4, section="ESPOOLER",   limits=dict(above=0.0, maxval=10.0), guard=_guard_has_espooler),
        ParamSpec('espooler_operations',              'list', ESPOOLER_OPERATIONS, section="ESPOOLER",                           guard=_guard_has_espooler),

        # Sync-feedback
        ParamSpec('sync_feedback_enabled',            'int',       0, section="SYNC FEEDBACK BUFFER", limits=dict(minval=0, maxval=1),    guard=_guard_has_buffer, fmt="%d"),
        ParamSpec('sync_feedback_speed_multiplier',   'float',   5.0, section="SYNC FEEDBACK BUFFER", limits=dict(minval=1.0, maxval=50), guard=_guard_has_buffer, on_change=_on_twolevel_tuning_change, fmt="%.1f"),
        ParamSpec('sync_feedback_boost_multiplier',   'float',   5.0, section="SYNC FEEDBACK BUFFER", limits=dict(minval=1.0, maxval=50), guard=_guard_has_buffer, on_change=_on_twolevel_tuning_change, fmt="%.1f"),
        ParamSpec('sync_feedback_extrude_threshold',  'float',   5.0, section="SYNC FEEDBACK BUFFER", limits=dict(above=1.0),             guard=_guard_has_buffer, on_change=_on_sync_feedback_extrude_threshold_change, fmt="%.1f"),
        # Deprecated: does nothing, and is accepted only so that a cfg written before it went still loads. Remove in the next minor release
        ParamSpec('sync_feedback_debug_log',          'int',       0, section="SYNC FEEDBACK BUFFER", limits=dict(minval=0, maxval=1),    hidden=True),
        ParamSpec('sync_feedback_force_twolevel',     'int',       0, section="SYNC FEEDBACK BUFFER", limits=dict(minval=0, maxval=1),    guard=_guard_has_buffer, hidden=True),

        # Tangle prevention - gear current boost on high tension (spool resistance)
        ParamSpec('tangle_prevention_enabled',        'int',       1, section="SYNC FEEDBACK BUFFER", limits=dict(minval=0, maxval=1),       guard=_guard_has_buffer, fmt="%d"),
        ParamSpec('tangle_prevention_threshold',      'float',   0.3, section="SYNC FEEDBACK BUFFER", limits=dict(minval=0.2, maxval=0.9),   guard=_guard_has_buffer, fmt="%.2f"),
        ParamSpec('tangle_prevention_release',        'float',   0.2, section="SYNC FEEDBACK BUFFER", limits=dict(minval=0.15, maxval=0.8),  guard=_guard_has_buffer, fmt="%.2f"),

        # EndlessSpool - which of this unit's sensors may start a swap when they see a runout
        ParamSpec('endless_spool_runout_sensors',     'list',  ENDLESS_SPOOL_RUNOUT_SENSORS, section="ENDLESS SPOOL", validator=_validate_endless_spool_runout_sensors),

        # FlowGuard
        ParamSpec('flowguard_enabled',                'int',       1, section="FLOWGUARD", limits=dict(minval=0, maxval=1), on_change=_on_flowguard_enabled, fmt="%d"),
        ParamSpec('flowguard_max_relief',             'float',   8.0, section="FLOWGUARD", limits=dict(above=1.0),          guard=_guard_has_buffer, on_change=_on_flowguard_tuning_change, fmt="%.1f"),
        ParamSpec('flowguard_encoder_mode',           'int',       2, section="FLOWGUARD", limits=dict(minval=0, maxval=2), guard=_guard_has_encoder, on_change=_on_encoder_change, fmt="%d"),
        ParamSpec('flowguard_encoder_max_motion',     'float',  20.0, section="FLOWGUARD", limits=dict(above=0.0),          guard=_guard_has_encoder, on_change=_on_encoder_change, fmt="%.1f"),

        # Heater
        ParamSpec('heater_max_temp',                  'float',  65.0, section="HEATER",    limits=dict(above=0.0),  guard=_guard_has_heater, fmt="%.1f"),
        ParamSpec('heater_default_dry_temp',          'float',  45.0, section="HEATER",    limits=dict(above=0.0),  guard=_guard_has_heater, fmt="%.1f"),
        ParamSpec('heater_default_dry_time',          'float', 300.0, section="HEATER",    limits=dict(above=0.0),  guard=_guard_has_heater, fmt="%.1f"),
        ParamSpec('heater_default_dry_humidity',      'float',  25.0, section="HEATER",    limits=dict(above=0.0),  guard=_guard_has_heater, fmt="%.1f"),
        ParamSpec('heater_vent_macro',                'str',      '', section="HEATER",                             guard=_guard_has_heater),
        ParamSpec('heater_vent_interval',             'float',   0.0, section="HEATER",    limits=dict(minval=0.0), guard=_guard_has_heater, fmt="%.1f"),
        ParamSpec('heater_rotate_interval',           'float',   5.0, section="HEATER",    limits=dict(minval=1.0), guard=_guard_has_heater, fmt="%.1f"),
        ParamSpec('heater_rotate_distance',           'float', 100.0, section="HEATER",    limits=dict(above=0.0, maxval=500.0), guard=_guard_has_heater, fmt="%.1f"),
        ParamSpec('heater_rotate_speed',              'float',   0.0, section="HEATER",    limits=dict(minval=0.0), guard=_guard_has_heater, fmt="%.1f"),
        ParamSpec('heater_rotate_in_print',           'int',       0, section="HEATER",    limits=dict(minval=0, maxval=1), guard=_guard_has_heater),
        ParamSpec('heater_pause_temp',                'float',  -1.0, section="HEATER",    limits=dict(minval=-1.0), guard=_guard_has_heater, fmt="%.1f"),
        ParamSpec('heater_vent_duration',             'float',  10.0, section="HEATER",    limits=dict(above=0.0),  guard=_guard_has_heater, fmt="%.1f"),
        ParamSpec('heater_vent_run_fan',              'int',       1, section="HEATER",    limits=dict(minval=0, maxval=1), guard=_guard_has_heater),
        ParamSpec('heater_vent_open_angle',           'float',  90.0, section="HEATER",    limits=dict(minval=0.0, maxval=360.0), guard=_guard_has_heater, fmt="%.1f"),
        ParamSpec('heater_vent_close_angle',          'float',   0.0, section="HEATER",    limits=dict(minval=0.0, maxval=360.0), guard=_guard_has_heater, fmt="%.1f"),
        ParamSpec('heater_vent_servo_duration',       'float',   1.0, section="HEATER",    limits=dict(minval=0.0), guard=_guard_has_heater, fmt="%.1f"),

        # Fan
        ParamSpec('default_fan_temperature_source',   'choice', 'environment', section="FAN", choices={o: o for o in ('',) + FAN_TEMPERATURE_SOURCES}, guard=_guard_has_fan, on_change=_on_default_fan_temperature_source_change),
        ParamSpec('default_fan_on_temp',              'float',  49.0, section="FAN", limits=dict(minval=20.0, maxval=80.0), guard=_guard_has_fan, validator=_validate_default_fan_on_temp, on_change=_on_fan_threshold_change, fmt="%.1f"),
        ParamSpec('default_fan_off_temp',             'float',  47.0, section="FAN", limits=dict(minval=20.0, maxval=80.0), guard=_guard_has_fan, validator=_validate_default_fan_off_temp, on_change=_on_fan_threshold_change, fmt="%.1f"),
        ParamSpec('fan_polling_time',                 'float',   5.0, section="FAN", limits=dict(minval=1.0, maxval=30.0),  guard=_guard_has_fan, on_change=_on_fan_polling_change, fmt="%.1f"),
        ParamSpec('fan_control_enabled',              'int',       1, section="FAN", limits=dict(minval=0, maxval=1),       guard=_guard_has_fan, on_change=_on_fan_control_enabled, fmt="%d"),
        ParamSpec('fan_forced',                       'int',       2, section="FAN", limits=dict(minval=0, maxval=2),       guard=_guard_has_fan, on_change=_on_fan_forced, fmt="%d"),

        # Automatic calibration / tuning options
        ParamSpec('autocal_selector',                 'int',       0, section="AUTOTUNE", limits=dict(minval=0, maxval=1)),
        ParamSpec('skip_cal_rotation_distance',       'int',       0, section="AUTOTUNE", limits=dict(minval=0, maxval=1)),
        ParamSpec('autotune_rotation_distance',       'int',       0, section="AUTOTUNE", limits=dict(minval=0, maxval=1)),
        ParamSpec('autocal_bowden_length',            'int',       1, section="AUTOTUNE", limits=dict(minval=0, maxval=1)),
        ParamSpec('autotune_bowden_length',           'int',       0, section="AUTOTUNE", limits=dict(minval=0, maxval=1)),
        ParamSpec('skip_cal_encoder',                 'int',       0, section="AUTOTUNE", limits=dict(minval=0, maxval=1)),
        ParamSpec('autotune_encoder',                 'int',       0, section="AUTOTUNE", limits=dict(minval=0, maxval=1), hidden=True),

        # Optional
        ParamSpec('startup_home_selector',            'int',       0, section="OPTIONAL", limits=dict(minval=0, maxval=1)),
        ParamSpec('encoder_move_validation',          'int',       1, section="OPTIONAL", limits=dict(minval=0, maxval=1)),
    )


    def __init__(self, config, mmu_unit):
        self._mmu_unit = mmu_unit
        super().__init__(config)


    def _post_load_fixups(self):
        # gate_preload_endstop: if blank, inherit gate_homing_endstop
        self.gate_preload_endstop = self.gate_preload_endstop or self.gate_homing_endstop
        self._validate_sensorless_preload_profile()

        # filament_always_gripped: forces sync flags on
        if self._mmu_unit.filament_always_gripped:
            self.sync_to_extruder = 1
            self.sync_form_tip = 1
            self.sync_purge = 1
