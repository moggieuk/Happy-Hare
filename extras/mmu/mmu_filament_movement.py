# Happy Hare MMU Software
# Main module
#
# Copyright (C) 2022-2026  moggieuk#6538 (discord)
#                          moggieuk@hotmail.com
#
# Goal: Mixin base class for MMU that handles all filament movement and control
#
# Basic load steps:
#   [preload_gate]
#   load_gate
#   load_bowden
#   [home_to_extruder]
#   load_extruder
#   purge
#
# Basic unload steps:
#   form_tip
#   unload_extruder
#   unload_bowden
#   unload_gate
#   [eject_from_gate
#
#
# (\_/)
# ( *,*)
# (")_(") Happy Hare Ready
#
# This file may be distributed under the terms of the GNU GPLv3 license.
#

import contextlib
import logging
import math
from collections          import namedtuple

# Klipper imports
import mcu
from ..homing             import HomingMove

# Happy Hare imports
from .mmu_constants       import *
from .telemetry.movement import movement_operation
from .mmu_utils           import MmuError, MmuGateHomingMiss
from .mmu_sensor_utils    import MmuVirtualEndstopSensor, MmuCompoundEndstop


# Parameter set for a "home filament to the gate" operation and the park that follows it.
# There are exactly two of these: the normal gate_* set (_gate_profile) and the preload
# gate_preload_* set (_preload_profile). Every gate homing/parking primitive is driven by
# one of them, so the endstop, homing budget, parking distance and NFC jog scan window
# always travel together.
GateHomeProfile = namedtuple('GateHomeProfile', ['endstop', 'homing_max', 'parking_distance', 'attempts', 'jog_scan_window', 'clear_distance'])


class MmuFilamentMovement:

# -----------------------------------------------------------------------------------------------------------
# GATE LOADING LOGIC
# -----------------------------------------------------------------------------------------------------------

    def _gate_profile(self, allow_retry=True):
        """
        The normal gate loading/unloading parameter set. Used by _load_gate, _unload_gate
        and the MMU_NFC_SCAN jog scan (which always returns the filament to the regular
        gate park, never the preload one).
        """
        u = self.mmu_unit()
        return GateHomeProfile(
            endstop=u.p.gate_homing_endstop,
            homing_max=u.p.gate_homing_max,
            parking_distance=u.p.gate_parking_distance,
            attempts=(u.p.gate_load_attempts if allow_retry else 1),
            jog_scan_window=u.p.nfc_gate_jog_scan_window,
            clear_distance=u.p.nfc_gate_clear_distance,
        )


    def _preload_profile(self):
        """
        The preload parameter set, used only by _preload_gate. gate_preload_endstop defaults
        to gate_homing_endstop (see MmuUnitParameters._post_load_fixups) but may be overridden,
        and the homing budget, parking distance and retry count are all independent.
        """
        u = self.mmu_unit()
        return GateHomeProfile(
            endstop=u.p.gate_preload_endstop,
            homing_max=u.p.gate_preload_homing_max,
            parking_distance=u.p.gate_preload_parking_distance,
            attempts=(1 if u.p.gate_preload_endstop == SENSOR_GATE_NONE
                      else u.p.gate_preload_attempts),
            jog_scan_window=u.p.nfc_preload_jog_scan_window,
            clear_distance=u.p.nfc_preload_clear_distance,
        )


    def _set_gate_homed_state(self, profile):
        """Publish the physical state represented by a gate homing datum."""
        self.set_filament_pos_state(
            FILAMENT_POS_HOMED_ENTRY
            if (
                profile.endstop == SENSOR_EXTRUDER_ENTRY
                and not self.mmu_unit().require_bowden_move
            )
            else FILAMENT_POS_HOMED_GATE
        )


    def _shared_gate_path_occupied(self, endstop, gate):
        """
        True if 'endstop' is a per-UNIT resource shared by every gate on that unit (not
        owned by any single gate - see SHARED_GATE_ENDSTOPS) and another gate on the same
        unit currently occupies it.

        mmu_shared_exit / extruder_entry are real switches downstream of every gate on the
        unit: read the live sensor directly, since it reflects any gate's filament, not just
        the one selected - this is correct no matter when it's called.

        The encoder has no presence sensor at all. The only equivalent signal is whether the
        unit's actively-loaded (fed-forward) filament belongs to a different gate - the same
        physical fact the switch reads, measured the only way available. That signal only
        exists BEFORE this operation's own gate selection moves 'gate_selected' onto 'gate' -
        callers must check this ahead of their own select_gate(gate) (see the command-level
        can_continue checks in mmu_nfc_scan.py / mmu_preload.py). Called again afterwards, as
        _preload_gate/_jog_scan do below for the switch-based endstops, gate_selected already
        equals 'gate' and this branch is inert by construction - there is nothing left to
        observe at that point, which is fine since the command layer already gated entry.
        """
        if endstop not in SHARED_GATE_ENDSTOPS:
            return False
        if endstop == SENSOR_ENCODER:
            # A gate with its own wheel is homed only if gate_post_encoder_clearance says the
            # merge downstream is out of reach
            unit = self.mmu_unit(gate)
            return (self.filament_pos != FILAMENT_POS_UNLOADED
                    and self.gate_selected != gate
                    and unit.owns_gate(self.gate_selected)
                    and not unit.encoder_path_is_private(gate, self.gate_selected))
        shared_name = self.sensor_manager.get_qualified_endstop_name(endstop, mmu_unit=self.mmu_unit(gate), gate=gate)
        return self.sensor_manager.check_event_sensor(shared_name, gate) is True


    def gate_occupancy(self, gate):
        """
        Sensor verdict on one gate, ignoring the recorded gate_status:

            OCCUPANCY_PRESENT  a sensor sees filament - only a pickup can say where it is
            OCCUPANCY_EMPTY    the entry switch says the lane is clear - no motion needed
            OCCUPANCY_UNKNOWN  no entry switch, so a clean homing miss is the only evidence
                               of an empty lane available

        PRESENT wins over an empty entry switch: a remnant that has left the entry switch
        still shows on the exit switch or downstream, and it must not be called empty.

        Only the entry/exit switches are per-gate. mmu_shared_exit, extruder and toolhead
        are shared by every gate on the unit, so PRESENT may be another gate's filament and
        is NOT attributable to 'gate'. Declining to act on PRESENT is therefore always safe,
        but a caller that acts on UNKNOWN must have ruled the shared path out first - both
        current callers sit behind MMU_CHECK_GATE's _check_path_unloaded().
        """
        sensors = self.sensor_manager
        unit = self.mmu_unit(gate)
        if (sensors.check_gate_sensor(SENSOR_EXIT_PREFIX, gate) is True
                or any(sensors.check_event_sensor(
                    sensors.get_qualified_endstop_name(name, mmu_unit=unit), gate) is True
                    for name in (SENSOR_SHARED_EXIT, SENSOR_EXTRUDER_ENTRY, SENSOR_TOOLHEAD))):
            return OCCUPANCY_PRESENT
        entry = sensors.check_gate_sensor(SENSOR_ENTRY_PREFIX, gate)
        if entry is None:
            return OCCUPANCY_UNKNOWN
        return OCCUPANCY_PRESENT if entry else OCCUPANCY_EMPTY


    def _preload_gate(self, pending=None):
        """
        Preload filament at the selected gate, working entirely from the preload parameter
        set (_preload_profile). Two paths, distinguished to the user by the opening banner:

          "Preloading gate N..."                - home forward to gate_preload_endstop, park.
          "Preloading gate N with NFC scan..."  - home forward to a first-wins compound of
              [gate_preload_endstop, NFC reader]. If the READER stops the move the tag is
              read and homing continues to the physical endstop, then parks. If the PHYSICAL
              endstop stops it first we hand over to the scan logic: sweep forward through
              the positive half of nfc_preload_jog_scan_window looking for the tag, then park
              from wherever that left us (reverse-home back to the gate, then park).

        'pending' is the (spool_id, tag) the MMU_PRELOAD command grabbed up front (before its
        selector move could cancel it); it is applied to the gate on success and discarded on
        failure. None when preload wasn't initiated with a pending shared-NFC result.

        Returns:
            None. Updates gate state in place or raises MmuError when preload fails.
        """
        gate = self.gate_selected

        def run_post_preload_macro():
            # Run POST_PRELOAD sequence macro
            with self._wrap_track_time('post_preload'):
                if self.p.post_preload_macro:
                    # Ensure expected sync/grip state before macro
                    self.reset_sync_gear_to_extruder(False, force_grip=True)
                    self.wrap_gcode_command(self.p.post_preload_macro, exception=True, wait=True)

        # Explicitly sensorless preload is an open-loop operation. Keep it separate from the
        # established homing/NFC path below: there is no datum to validate, retry, scan from,
        # or use for a verified AVAILABLE result. A completed fixed move is still a
        # completed preload command, but filament presence remains unknown by definition.
        if self.mmu_unit().p.gate_preload_endstop == SENSOR_GATE_NONE:
            profile = self._preload_profile()
            self.log_always("Preloading gate %d with fixed move..." % gate)
            self.gate_maps.set_gate_status(gate, GATE_UNKNOWN)
            with self.wrap_suspend_filament_monitoring(), self.wrap_suspend_insert_events():
                self.set_filament_direction(DIRECTION_LOAD)
                self.move_filament("Fixed preload move", profile.homing_max)
                self.set_filament_pos_state(FILAMENT_POS_UNLOADED)

            self.gate_maps.set_gate_status(gate, GATE_UNKNOWN)
            self.last_preloaded_gate = gate
            self._check_pending_filament(gate, pending=pending)
            self.log_always(
                "Fixed preload move complete for gate %d; filament presence was not verified"
                % gate)
            run_post_preload_macro()
            return

        # Already preloaded? (a per-gate mmu_exit sensor that already reads filament present)
        if self.sensor_manager.check_gate_sensor(SENSOR_EXIT_PREFIX, gate):
            self.log_always("Filament already preloaded in gate %d" % gate)
            self.gate_maps.set_gate_status(gate, GATE_AVAILABLE)
            self.last_preloaded_gate = gate
            # Still apply a grabbed spool_id: the caller scanned a tag and preloaded this
            # gate, so assign it even though filament was already seated (the grab already
            # cleared the global pending, so it would otherwise be lost here).
            self._check_pending_filament(gate, pending=pending)
            return

        profile = self._preload_profile()

        # MMU_PRELOAD only runs on a gate that is free to preload (unloaded, or a different
        # unit, or crossload-capable). A *shared* gate endstop already occupied by another
        # gate's filament means preloading would home backward (or, for the encoder, forward)
        # into it. Refuse rather than proceed. (A pre-triggered per-gate exit sensor is the
        # benign "already preloaded" case handled above - not a shared endstop.)
        if self._shared_gate_path_occupied(profile.endstop, gate):
            raise MmuError("Cannot preload gate %d: shared '%s' path is already occupied "
                           "(filament from another gate still loaded?)"
                           % (gate, profile.endstop))

        # A strong pending (resolved spool_id, or a tag with usable metadata) takes precedence
        # over this gate's own reader: consume it and do a normal preload (skip the per-gate
        # NFC read) rather than have both try to assign the gate. A weak pending (bare uid only)
        # is not trusted enough to skip the gate's own reader - it's applied below only as a
        # fallback if that reader finds nothing.
        spool_id, tag, _measured = pending if pending is not None else (-1, None, None)
        has_material = tag is not None and isinstance(tag[1], dict) and tag[1].get('material')
        # A staged measurement is not identity, so it never makes a pending "strong"
        have_strong_pending = spool_id > 0 or has_material

        # A neighboring gate's spool could satisfy the NFC leg below and get misattributed -
        # settle field ownership first. arb_mgr stays None (inert) if we wouldn't attempt an
        # NFC leg anyway (strong pending, encoder homing, or a selector held at another gate by
        # an in-place crossload, where eviction and the forward scan sweep would drive filament
        # toward it).
        nfc_allowed = (not have_strong_pending and profile.endstop != SENSOR_ENCODER
                       and not self.mmu_unit().selector_held)
        arb_mgr = None
        if nfc_allowed:
            arb_mgr = self._nfc_field_arm(gate, profile.endstop, profile.clear_distance)

        with self.nfc_arbiter.clear_field(
                gate, arb_mgr, endstop=profile.endstop,
                clear_distance=profile.clear_distance,
                parking_distance=profile.parking_distance,
                homing_max=profile.homing_max) as outcome:
            # Decide the NFC path HERE, above the banner, so the banner cannot promise a scan
            # that won't happen. _build_gate_nfc_compound() declines (returns None) when there is
            # no reader, the reader is disabled, or the gate endstop isn't a real MCU switch.
            # Encoder homing can't be compounded at all, so it never even asks. A FOREIGN
            # verdict means a tag known not to be this gate's could not be cleared - attempting
            # the NFC leg here would just risk misattributing it again, so fall back to a plain
            # preload instead (mechanically identical, nothing written to the gate map).
            nfc = None
            if outcome.verdict != NFC_FIELD_FOREIGN and nfc_allowed:
                gate_es_name = self.sensor_manager.get_qualified_endstop_name(profile.endstop)
                compound, nfc_es_name, nfc_mgr = self._build_gate_nfc_compound(
                    gate, gate_es_name, name="preload_compound")
                if compound is not None:
                    nfc = (compound, nfc_es_name, nfc_mgr)

            try:
                self.log_always("Preloading gate %d%s..." % (gate, " with NFC scan" if nfc else ""))
                try:
                    # Insert events as well as runout. The gear cannot cross the entry sensor -
                    # it sits upstream of it - so nothing here can trip it. What CAN is the user
                    # pushing filament in after issuing MMU_PRELOAD, and that insert must not
                    # start a second preload for the gate this one is already preloading.
                    # Suspending swallows the edge outright, which is what's needed: the event
                    # would otherwise queue behind this command on the gcode mutex and fire the
                    # moment we finish, when the ACTION guard no longer sees us as busy.
                    # Scoped to the selected gate (sensor_manager.active_sensors_map), so an
                    # insert on any OTHER gate still queues and preloads in turn.
                    with self.wrap_suspend_filament_monitoring(), self.wrap_suspend_insert_events():
                        # 'overshoot' is how far past the gate datum we ended up: the distance
                        # chased forward on the NFC scan path, or (encoder homing) the total fed
                        # before motion was detected. Either way it is what the park has to undo.
                        overshoot, tag_read = self._home_to_gate(profile, nfc=nfc, label="preload")
                        if overshoot > 0:
                            self._park_from_gate(profile, extra_homing=overshoot, label="preload")
                        else:
                            self._park_at_gate(profile, label="preload")

                except MmuError:
                    # Preload failed (after any retries): the grabbed 'pending' is simply discarded
                    # (the global pending was already cleared when it was grabbed).
                    # _home_to_gate marks the gate EMPTY on failure. If the entry sensor still
                    # sees filament it reached the MMU but not the gate - flag UNKNOWN, don't raise.
                    if self.sensor_manager.check_gate_sensor(SENSOR_ENTRY_PREFIX, gate):
                        self.gate_maps.set_gate_status(gate, GATE_UNKNOWN)
                        self.log_warning("Filament detected by entry sensor on gate %d but was not able to complete preload" % gate)
                        return
                    raise
            finally:
                if nfc is not None:
                    self.drive().mmu_gear_stepper.rail.remove_compound_endstop(nfc[0].name)

        if outcome.ratified is False:
            # A provisional read never cleared the field once this gate's own filament
            # settled, so it was discarded (never committed to the gate map at all) rather
            # than attributed - report it as no tag found, not as a successful read.
            tag_read = False

        self.gate_maps.set_gate_status(gate, GATE_AVAILABLE)
        self.last_preloaded_gate = gate
        self.log_always("Filament detected and loaded in gate %d" % gate)
        if nfc is not None:
            # The banner promised a scan, so say how it went either way - a silent
            # "loaded" left the user unable to tell a missing tag from a working one.
            # Same wording as MMU_NFC_SCAN so the two paths read alike.
            if tag_read:
                self.log_info("NFC: tag read for gate %d" % gate)
            elif outcome.ratified is False:
                # Distinguish this from a genuinely empty field: a tag WAS seen (see the
                # discard warning above), it just couldn't be confirmed as this gate's own.
                self.log_info("NFC: no tag found for gate %d - a tag was seen but could not "
                              "be confirmed as this gate's own, so it was discarded rather "
                              "than assigned (see the warning above)" % gate)
            else:
                self.log_info("NFC: no tag found for gate %d while preloading" % gate)
        if not tag_read:
            # A fresh per-gate read already applied directly above - don't let a weaker/stale
            # pending from a different physical location overwrite it.
            self._check_pending_filament(gate, pending=pending)
        run_post_preload_macro()


    def _load_gate(self, allow_retry=True, extra_homing=0.0, mark_empty_on_failure=True, home_to_edge=False):
        """
        Load filament into gate. This is considered the starting position for the rest of the filament loading
        process. Note that this may overshoot the home position for the "encoder" technique but subsequent
        bowden move will accommodate. Also for systems with gate sensor and encoder with gate sensor first,
        there will be a gap in encoder readings that must be taken into consideration.

        Thin wrapper over the _home_to_gate() primitive using the normal gate parameter set
        and with no NFC augmentation. Leaves filament homed at the gate (does not park).

        Args:
            allow_retry: Whether retry attempts are allowed when the first load attempt fails.
            extra_homing: Added to the gate_homing_max budget, for callers that start further
                back than a normal load - e.g. MMU_NFC_SCAN re-homing to the gate after
                jogging behind it. Mirrors _unload_gate's extra_homing.
            home_to_edge: Reverse-home off an already triggered sensor even with positive
                parking, so callers positioning from the endstop get a measured datum.

            mark_empty_on_failure: If True, a failed pickup marks the gate EMPTY and sets
                filament position to UNLOADED. If False, the gate's sensors decide: an
                untouched lane nothing can see raises MmuGateHomingMiss and is still EMPTY,
                anything else leaves position UNKNOWN. A gate concluded EMPTY keeps its
                attributes if True and has them cleared if False.

        Returns:
            float: Overshoot past the gate homing point that later stages should account for.
        """
        profile = self._gate_profile(allow_retry=allow_retry)
        if not mark_empty_on_failure:
            # Validate up front so a config error escapes as itself rather than as a
            # failed pickup. _home_to_gate() re-checks; that is deliberate.
            self._validate_gate_config("load", profile.endstop)
        try:
            overshoot, _tag_read = self._home_to_gate(
                profile, extra_homing=extra_homing, mark_empty_on_failure=mark_empty_on_failure,
                home_to_edge=home_to_edge)
            return overshoot
        except MmuGateHomingMiss:
            raise # Already recorded as empty by _home_to_gate()
        except (MmuError, self.printer.command_error) as ee:
            if not mark_empty_on_failure:
                self.set_filament_pos_state(FILAMENT_POS_UNKNOWN)
                self.gate_maps.set_gate_status(self.gate_selected, GATE_UNKNOWN)
                raise MmuError(str(ee), hint=getattr(ee, 'hint', None)) from ee
            raise


    def _home_to_gate(self, profile, extra_homing=0.0, nfc=None, label="load", mark_empty_on_failure=True,
                      home_to_edge=False):
        """
        Primitive: home filament FORWARD into the gate. Driven by 'profile', so the same
        code serves a normal load (gate_*) and a preload (gate_preload_*).

        Homes to profile.endstop (encoder motion-detection, or a real endstop) over
        profile.attempts, using profile.homing_max + extra_homing. profile.parking_distance
        is used only for the endstop homing-direction heuristic here (not for parking).

        Args:
            profile: GateHomeProfile to home with.
            extra_homing: Added to the homing budget for callers starting further back.
            nfc: (compound, nfc_es_name, nfc_mgr) to home against a first-wins
                [gate switch, NFC reader] compound so the spool tag is read as it loads,
                or None for plain homing. The CALLER builds and tears the compound down -
                see _preload_gate, which needs to know whether it exists before it logs.
            label: "load" / "preload" - used in configuration validation errors.
            mark_empty_on_failure: See _load_gate().
            home_to_edge: See _load_gate(); applies to plain switch homing.

        Returns:
            (overshoot, tag_read): overshoot past the gate home point - the measured
            distance for encoder homing, the distance chased forward on the NFC scan path,
            and 0.0 for a plain endstop home; tag_read True if an NFC tag was read.
        Raises:
            MmuError: filament not detected within the homing budget.
            MmuGateHomingMiss: that miss looks like an empty lane - see mark_empty_on_failure.

        Does NOT park and does NOT run finalize/macros - callers own that.
        """
        gate = self.gate_selected
        homing_max = profile.homing_max + extra_homing
        self.log_trace_entry("_home_to_gate(endstop=%s, attempts=%d, nfc=%s)"
                             % (profile.endstop, profile.attempts, nfc is not None))

        self._validate_gate_config(label, profile.endstop)
        self.set_filament_direction(DIRECTION_LOAD)

        if profile.endstop == SENSOR_ENCODER:
            with self.require_encoder():
                measured = 0.0
                for i in range(profile.attempts):
                    msg = (
                        "Initial load into encoder"
                        if i == 0
                        else f"Retry load into encoder (retry #{i})"
                    )
                    try:
                        _, _, m, _ = self.move_filament(msg, homing_max)
                    except self.printer.command_error as e:
                        # A driver fault reads as "nothing moved", same as a completed move
                        # that detected nothing. move_filament's own tolerance covers homing
                        # moves only, and this branch makes a plain move.
                        if mark_empty_on_failure:
                            raise
                        self.log_debug("Load into encoder did not complete: %s" % str(e))
                        m = 0.0
                    measured += m

                    if m > 6.0:
                        # Don't reset if filament is buffered
                        self.gate_maps.set_gate_status(
                            gate, max(self.gate_status[gate], GATE_AVAILABLE))
                        self.set_filament_pos_state(FILAMENT_POS_START_BOWDEN, homing_overshoot_mm=measured)
                        self.log_trace_exit(f"_home_to_gate() => (overshoot={measured})")
                        return measured, False

                    self.log_debug(
                        "Error loading filament - filament motion was not detected by "
                        f"the encoder. {'Retrying...' if i < profile.attempts - 1 else ''}")
                    if i < profile.attempts - 1:
                        self.selector().filament_release()

        else:
            # Gate sensor... SENSOR_SHARED_EXIT is shared, but SENSOR_EXIT_PREFIX
            # is gate specific (can also be SENSOR_EXTRUDER_ENTRY for no bowden designs)
            endstop_name = self.sensor_manager.get_qualified_endstop_name(profile.endstop)

            tag_read = False
            overshoot = 0.0
            measured = 0.0 # The NFC sub-branch below never assigns it
            for i in range(profile.attempts):
                if nfc is not None:
                    homed, tag_read, overshoot = self._home_to_gate_with_nfc(
                        gate, endstop_name, nfc, homing_max, profile.jog_scan_window)
                else:
                    msg = (
                        f"Initial homing to {endstop_name} sensor"
                        if i == 0
                        else f"Retry homing to gate sensor (retry #{i})"
                    )
                    h_dir = -1 if (
                        (profile.parking_distance < 0 or home_to_edge)
                        and self.sensor_manager.check_sensor(endstop_name)
                    ) else 1
                    actual, homed, measured, _ = self.move_filament(
                        msg,
                        h_dir * homing_max,
                        motor="gear",
                        homing_move=h_dir,
                        endstop_name=endstop_name,
                    )
                    if homed:
                        self.log_debug(
                            f"Endstop {endstop_name} reached after "
                            f"{actual:.1f}mm (measured {measured:.1f}mm)")

                if homed:
                    # Don't reset if filament is buffered
                    self.gate_maps.set_gate_status(
                        gate, max(self.gate_status[gate], GATE_AVAILABLE))
                    # On a no-Bowden design the gate datum is the extruder-entry
                    # sensor itself, so publish the physical location rather than
                    # pretending that a separate gate/Bowden boundary was reached.
                    self._set_gate_homed_state(profile)
                    self.log_trace_exit(f"_home_to_gate() => (overshoot={overshoot})")
                    return overshoot, tag_read

                self.log_debug(
                    "Error loading filament - filament did not reach gate homing "
                    f"sensor. {'Retrying...' if i < profile.attempts - 1 else ''}")
                if i < profile.attempts - 1:
                    self.selector().filament_release()

        # Did filament move at all? movement_min() is the encoder's noise floor, not the
        # 'm > 6.0' pickup threshold above. 'measured' is a signed delta (a reverse home
        # runs the encoder backwards) and is always 0.0 with no encoder fitted.
        motion_floor = self.encoder(gate).movement_min() if self.has_encoder(gate) else 0.0
        # With mark_empty_on_failure off, only an untouched lane no sensor can see counts as
        # empty. Motor displacement is not proof that filament moved, so this trusts the
        # homing sensor to work.
        empty = mark_empty_on_failure or (
            abs(measured) <= motion_floor
            and self.gate_occupancy(gate) == OCCUPANCY_UNKNOWN)
        if empty:
            # A missed load pickup doesn't prove the spool is gone, so its attributes are
            # kept. MMU_CHECK_GATE (mark_empty_on_failure=False) exists to verify the map
            # and clears them.
            self.gate_maps.set_gate_status(gate, GATE_EMPTY,
                                           clear_attributes=not mark_empty_on_failure)
            self.set_filament_pos_state(FILAMENT_POS_UNLOADED)

        msg = "Couldn't pick up filament at gate %d" % gate
        if profile.endstop == SENSOR_ENCODER:
            msg += " (encoder didn't report enough movement)"
        else:
            msg += " (gate endstop '%s' didn't trigger)" % profile.endstop
        if mark_empty_on_failure:
            msg += (f"\nGate marked as empty. Use "
                    f"'MMU_GATE_MAP GATE={gate} AVAILABLE=1' to reset")
            hint = f"Load filament in gate {gate} or remap the tool, " + HINT_RELOAD
        elif empty:
            raise MmuGateHomingMiss(msg, hint=f"Check gate {gate} has filament that reaches the gear")
        else:
            msg += "\nFilament position is uncertain. Check the path and recover before continuing."
            hint = f"Check the filament path at gate {gate}, " + HINT_RELOAD
        raise MmuError(msg, hint=hint)


    def _park_at_gate(self, profile, label="unload"):
        """
        Primitive: park the filament when it is already standing at a known gate datum.
        This may be the trigger point after homing forward or, for a no-bowden layout, the
        release point after homing backward from the same sensor. There is nothing to
        search for, so this is the parking move and nothing else.

        Encoder "homing" has no datum - it stops an unknown distance past the point motion
        was first detected - so there is nothing to park from and that case delegates to
        _park_from_gate(), which reverses out of the encoder to establish one.

        Returns:
            Homing distance required to reach the gate homing point (0.0 - we were on it)
        """
        if profile.endstop == SENSOR_ENCODER:
            return self._park_from_gate(profile, label=label)

        self.log_trace_entry("_park_at_gate(endstop=%s, parking_distance=%.1f)"
                             % (profile.endstop, profile.parking_distance))
        self._validate_gate_config(label, profile.endstop)
        self.set_filament_direction(DIRECTION_UNLOAD)
        self.move_filament("Final parking", profile.parking_distance)
        self.set_filament_pos_state(FILAMENT_POS_UNLOADED)
        self.log_trace_exit("_park_at_gate() => (homing_movement=0)")
        return 0.0


    def _park_from_gate(self, profile, extra_homing=0., label="unload"):
        """
        Primitive: find the gate datum from wherever the filament currently is, then park.

        Reverse-homes to profile.endstop (or reverse-steps out of the encoder) within
        profile.homing_max + extra_homing, then parks at profile.parking_distance. The park
        is therefore always measured from the switch RELEASE point, and for the encoder it
        is corrected for the step overshoot.

        Args:
            profile: GateHomeProfile to reverse-home and park with.
            extra_homing: Added to the homing budget - the distance the caller knows the
                filament has strayed past the gate (an NFC scan chase, a bowden move).
            label: "unload" / "preload" - used in messages and validation errors.

        Returns:
            Actual homing distance required to reach gate homing point (excludes parking movement)
        """
        homing_max = profile.homing_max + extra_homing
        self.log_trace_entry("_park_from_gate(endstop=%s, extra_homing=%s)"
                             % (profile.endstop, extra_homing))

        self._validate_gate_config(label, profile.endstop)
        self.set_filament_direction(DIRECTION_UNLOAD)

        if profile.endstop == SENSOR_ENCODER:

            with self.require_encoder():
                self.log_trace("Unloading gate using the encoder")
                success = self._reverse_home_to_encoder(homing_max)
                if success:
                    homing_movement, homing_overshoot = success
                    self.log_debug(f"Found encoder endstop after moving {homing_movement:.1f}mm with {homing_overshoot:.1f}mm overshoot")
                    final_parking = profile.parking_distance - homing_overshoot # homing_overshoot will always be -ve (retraction)
                    _,_,measured,_ = self.move_filament("Final parking", final_parking)

                    # We don't expect any movement of the encoder unless it is free-spinning
                    if measured > self.encoder().movement_min(): # We expect 0, but relax the test a little (allow one pulse)
                        self.log_warning("Warning: Possible encoder malfunction (free-spinning) during final filament parking")
                    self.set_filament_pos_state(FILAMENT_POS_UNLOADED)
                    homing_movement = -homing_movement # Match signed reverse displacement from switch endstops
                    self.log_trace_exit(f"_park_from_gate() => (homing_movement={homing_movement})")
                    return homing_movement

                msg = "filament did not clear the encoder after moving %.1fmm" % homing_max

        else:  # Using mmu_shared_exit or mmu_exit_N sensor

            endstop_name = self.sensor_manager.get_qualified_endstop_name(profile.endstop)
            homing_movement, homed,_,_ = self.move_filament(
                f"Reverse homing off {endstop_name} sensor",
                -homing_max,
                motor="gear",
                homing_move=-1,
                endstop_name=endstop_name,
            )
            if homed:
                self._set_gate_homed_state(profile)
                self.move_filament("Final parking", profile.parking_distance)
                self.set_filament_pos_state(FILAMENT_POS_UNLOADED)
                self.log_trace_exit(f"_park_from_gate() => (homing_movement={homing_movement})")
                return homing_movement

            msg = f"filament did not clear sensor '{profile.endstop}' after moving {homing_max:.1f}mm"

        raise MmuError(
            "Failed to %s %s: %s" % (label, self.gate_name(), msg),
            hint=f"Check for filament stuck or tangled at {self.gate_name()}, " + HINT_RELOAD
        )


    def _gate_nfc_reader(self, gate):
        """
        The unit's NFC manager when 'gate' has a present and enabled per-gate reader, else
        None. Single source of truth for "can this gate read a tag at all?" - both
        _build_gate_nfc_compound and _nfc_field_arm ask it, and they must agree or NFC
        neighbor-field arbitration could arm for a gate whose compound then quietly falls
        back to plain homing (or vice versa).
        """
        nfc_mgr = self.mmu_unit(gate).nfc_manager
        if nfc_mgr is None or not nfc_mgr.has_gate_nfc_reader(gate) or not nfc_mgr.is_enabled(gate=gate):
            return None
        return nfc_mgr


    def _nfc_field_arm(self, gate, profile_endstop=None, clear_distance=0.0):
        """
        Should NFC neighbor-field arbitration run for gate 'gate'? Returns the gate's NFC
        manager if so, else None (clear_field() is then an inert passthrough).

        Off by default: the shared neighbor options and this operation's clear distance
        are all zero/off out of the box. The other operation's clear distance is irrelevant.

        'profile_endstop': the endstop the caller will itself home to (preload's own
        endstop; MMU_NFC_SCAN passes nothing, it homes to the reader).
        """
        u = self.mmu_unit(gate)
        # Neighbor handling is shared; self-jog arming is specific to this operation.
        if (not u.p.nfc_neighbor_check and not u.p.nfc_neighbor_evict_distance
                and not clear_distance):
            return None
        if profile_endstop == SENSOR_ENCODER:
            return None # can't compound with the reader, nothing to protect
        return self._gate_nfc_reader(gate)


    def _build_gate_nfc_compound(self, gate, gate_es_name, name="preload_compound"):
        """
        Build and register a first-wins compound endstop [gate switch, NFC reader] on the
        gear rail for an NFC-augmented gate home.

        'name' is the rail registration name. Preload and MMU_NFC_SCAN each register their
        own so they can never collide on the rail.

        Returns (compound, nfc_es_name, nfc_mgr), or (None, None, None) if not viable:
        no reader, reader disabled, missing endstop object, or the gate endstop is not a
        real MCU switch (a virtual gate endstop can't be safely compounded with the
        host-polled NFC reader - that would host-poll two virtuals in one drip move,
        doubling the reactor-stall risk). Caller falls back to plain homing when None.
        """
        nfc_mgr = self._gate_nfc_reader(gate)
        if nfc_mgr is None:
            return None, None, None

        nfc_es_name = self.sensor_manager.get_gate_sensor_name(SENSOR_NFC_PREFIX, gate)
        rail = self.drive().mmu_gear_stepper.rail
        gate_obj = rail.get_extra_endstop(gate_es_name)  # (endstop, name) or None
        nfc_obj = rail.get_extra_endstop(nfc_es_name)
        if gate_obj is None or nfc_obj is None:
            self.log_debug("NFC: missing endstop (gate=%s, nfc=%s) - plain homing, "
                           "tag can't be read during the move" % (gate_es_name, nfc_es_name))
            return None, None, None
        if not isinstance(gate_obj[0], mcu.MCU_endstop):
            self.log_debug("NFC: gate endstop '%s' is not a real MCU switch - plain homing, "
                           "tag can't be read during the move" % gate_es_name)
            return None, None, None

        compound = MmuCompoundEndstop(self.printer, name=name, endstops=[gate_obj, nfc_obj])
        rail.add_compound_endstop(compound.name, compound)
        return compound, nfc_es_name, nfc_mgr


    def _home_to_gate_with_nfc(self, gate, gate_es_name, nfc, homing_max, jog_scan_window):
        """
        One NFC-augmented gate-home attempt against the compound [gate switch, NFC reader].
        Forward-only, and the two outcomes are deliberately different operations:

          READER stops us first - the tag reached the reader at or before the gate. Read it,
            then carry on homing to the gate switch. We finish ON the datum, so the caller
            parks in place (offset 0).
          GATE switch stops us first - the tag is somewhere ahead of the reader. Hand over to
            the scan logic and sweep forward through the positive half of the caller's
            jog_scan_window (the profile's nfc_gate_jog_scan_window or
            nfc_preload_jog_scan_window) looking for it. We finish AHEAD of the datum, so the
            caller has to reverse-home back to it before parking (offset > 0).

        Reads the tag (deep if enabled) when found and applies it to the gate map. Never
        parks - the caller owns that.

        Args:
            jog_scan_window: (neg, pos) from the caller's GateHomeProfile - only the
                positive half is used, to bound the forward scan leg.

        Returns:
            (homed, tag_read, offset) - offset is how far forward of the gate datum the
            filament was left, for the caller to budget its park with.
        """
        compound, nfc_es_name, nfc_mgr = nfc
        window = jog_scan_window
        pos = max(0.0, window[1]) if len(window) == 2 else 0.0

        # Phase 1: home to whichever of {gate switch, tag} arrives first
        _, homed, _, _ = self.move_filament(
            "Preload homing to gate/NFC", homing_max,
            motor="gear", homing_move=1, endstop_name=compound.name)
        if not homed:
            return False, False, 0.0

        if compound.get_triggered_endstop_name() == nfc_es_name:
            # NFC first: read once the move has fully stopped (deep if enabled); applies to
            # gate map. Then continue to the gate reference so parking behaves like a load.
            tag_read = bool(nfc_mgr.read_gate_after_home(gate))
            _, homed2, _, _ = self.move_filament(
                "Preload continue to gate", homing_max,
                motor="gear", homing_move=1, endstop_name=gate_es_name)
            if not homed2:
                self.log_warning("Preload gate %d: tag read but gate endstop not reached - "
                                 "parking from current position" % gate)
            return True, tag_read, 0.0

        # Gate first: scan forward for the tag, up to the far edge of the window. No compound
        # on this leg - we are standing on the gate switch, so its child would trip at once.
        if pos <= 0:
            return True, False, 0.0

        trigger, actual = self._scan_leg("NFC: preload scan", pos, None,
                                         nfc_es_name, nfc_es_name, 'nfc')
        if trigger == 'nfc':
            return True, bool(nfc_mgr.read_gate_after_home(gate)), abs(actual)

        # No trigger: the leg ran its full length, so we are exactly at the target. Do NOT
        # use 'actual' here - move_filament recomputes it in its command_error handler with
        # a silent 0.0 fallback, and a wrong offset would under-budget the park's re-home.
        self.log_debug("NFC: gate %d: no tag found within %.0fmm of the gate" % (gate, pos))
        return True, False, pos


    def _validate_gate_config(self, direction, endstop=None):
        """
        Validate that the configured gate homing mechanism is supported and available (user enabled)

        Args:
            direction: Operation direction label used in validation error messages.
            endstop: Gate endstop to validate. Defaults to gate_homing_endstop; preload
                passes gate_preload_endstop so validation matches the endstop actually used.

        Returns:
            None. Raises MmuError when the gate configuration is invalid.
        """
        u = self.mmu_unit()
        ge = u.p.gate_homing_endstop if endstop is None else endstop

        if ge == SENSOR_ENCODER:
            if not self.has_encoder():
                raise MmuError(
                    f"Attempting to {direction} using encoder but encoder is not "
                    f"configured or is disabled"
                )

        elif ge in GATE_ENDSTOPS:
            endstop_name = self.sensor_manager.get_qualified_endstop_name(ge)
            if not self.sensor_manager.has_sensor(endstop_name):
                raise MmuError(
                    f"Attempting to {direction} gate, but sensor "
                    f"'{endstop_name}' is not configured or is disabled"
                )

        else:
            raise MmuError(f"Unsupported gate homing endstop '{ge}'")


# -----------------------------------------------------------------------------------------------------------
# NFC READER UTILITY FROM GATE PARK, RETURN TO GATE PARK
# -----------------------------------------------------------------------------------------------------------

    def _jog_scan(self):
        """
        Read the CURRENTLY SELECTED gate's NFC/RFID tag by jogging the filament within the
        unit's configured window until the tag reaches the gate's NFC reader (a homing move
        against the reader-as-endstop), then re-parking the filament back in the gate. Works
        on gate_selected like _preload_gate; the caller (MMU_NFC_SCAN) owns gate selection
        and restoration.

        Shape of the operation:

            1. Pre-read at the parked position - no motion at all if the tag is already
               on the reader.
            2. Home to the gate to establish a DATUM, compounded with the reader so this
               defensive move can itself find the tag.
            3. Sweep the window: 'nfc_gate_jog_scan_window' (neg, pos) mm are targets
               measured from the GATE, and the larger-magnitude side goes first since a hit
               short-circuits the rest. The second sweep is compounded with the gate switch,
               which it has to cross anyway.
            4. ONE re-park, off a real gate datum.

        Step 4 being once, and off a datum, is what stops the scan walking the filament
        backward by gate_parking_distance on every invocation.

        This is independent of preload and always uses the NORMAL gate parameter set
        (_gate_profile): the regular gate endstop, homing budget and parking distance. The
        filament starts and ends at the regular gate park, so the preload parameters - which
        describe a different endstop and a different park - have no business here.

        Returns:
            bool: True if the tag was found (and read), else False.

        Every other NFC reader is set inactive for the duration; the prior active
        state is restored afterwards even on error.
        """
        u = self.mmu_unit()
        gate = self.gate_selected
        profile = self._gate_profile()
        pre_scan_status = self.gate_status[gate] # Restored if a re-park fails (filament is still present)

        window = profile.jog_scan_window
        if len(window) != 2 or window[0] > 0 or window[1] < 0:
            raise MmuError("nfc_gate_jog_scan_window must be (neg, pos) with neg <= 0 <= pos, got %s" % (window,))
        neg, pos = window[0], window[1]
        if neg == 0 and pos == 0:
            self.log_info("NFC: nfc_gate_jog_scan_window is not configured for this unit - nothing to scan")
            return False

        nfc_manager = u.nfc_manager
        if nfc_manager is None or not nfc_manager.has_gate_nfc_reader(gate):
            raise MmuError("Gate %d has no NFC reader to scan" % gate)
        if not nfc_manager.is_enabled(gate=gate):
            raise MmuError("Gate %d NFC reader is disabled (re-enable with MMU_NFC ... ENABLE=1)" % gate)

        # The forward sweep can reach past a SHARED gate datum into territory another gate's
        # filament may occupy (see _shared_gate_path_occupied). MMU_NFC_SCAN already selected
        # this gate before calling in here, so this only still catches mmu_shared_exit/
        # extruder_entry (a live switch, order-independent) - the command-level can_continue
        # check is what guards the encoder case, before selection moved.
        if self._shared_gate_path_occupied(profile.endstop, gate):
            raise MmuError("Cannot scan gate %d: shared '%s' path is already occupied "
                           "(filament from another gate still loaded?)" % (gate, profile.endstop))

        endstop_name = self.sensor_manager.get_gate_sensor_name(SENSOR_NFC_PREFIX, gate)

        # Save every unit's NFC active flags so only the target gate is active while scanning
        active_snaps = [
            (mgr, mgr.snapshot_active())
            for unit in self.mmu_machine.units
            for mgr in [unit.nfc_manager] if mgr is not None
        ]

        # Settle field ownership before trusting the fast path or sweep - unlike preload, an
        # unattributable verdict fails the command outright (there's nothing else to report).
        arb_mgr = self._nfc_field_arm(gate, clear_distance=profile.clear_distance)
        with self.nfc_arbiter.clear_field(
                gate, arb_mgr, endstop=profile.endstop,
                clear_distance=profile.clear_distance,
                parking_distance=profile.parking_distance,
                homing_max=profile.homing_max) as outcome:
            if outcome.verdict == NFC_FIELD_FOREIGN:
                raise MmuError("Cannot scan gate %d: %s" % (gate, outcome.reason))

            found = False
            try:
                for mgr, _ in active_snaps:
                    mgr.deactivate_all()
                nfc_manager.set_active(True, gate=gate)

                # Fast path: the spool's tag may already be sitting on the reader (the
                # filament happens to be parked such that its tag lands there). Clear
                # the sticky UID / release any held target for a fresh live read; if a
                # tag is present there's no need to jog the filament at all. Skipped for a
                # PROVISIONAL verdict (an unregistered tag tentatively assumed to be this
                # gate's own): taking the shortcut here would leave nothing moving for
                # clear_field()'s ratification re-probe to observe, so the sweep below is
                # forced to run instead - it's the only thing that can actually tell this
                # gate's own tag apart from an unregistered neighbor's.
                if outcome.verdict != NFC_FIELD_PROVISIONAL:
                    nfc_manager.clear_gate_reader(gate)
                    if nfc_manager.read_gate(gate):
                        found = True
                        self.log_debug("NFC: gate %d: tag already at reader - no jog needed" % gate)

                if not found:
                    gate_es_name = self.sensor_manager.get_qualified_endstop_name(profile.endstop)
                    # A compound needs a real MCU gate switch (see _build_gate_nfc_compound).
                    # Without one we fall back to plain single-endstop legs; coverage is the
                    # same, it just takes an extra move and can't catch the tag on a datum leg.
                    compound, _nfc_es, _mgr = self._build_gate_nfc_compound(
                        gate, gate_es_name, name="nfc_scan_compound")
                    try:
                        # Insert events too, not just runout. Not because the scan trips the
                        # entry sensor - it cannot, the gear is downstream of it - but because
                        # a user insertion arriving mid-scan would otherwise queue up and fire
                        # an MMU_PRELOAD the moment the scan releases the gcode mutex, on the
                        # gate whose filament this scan has just finished re-parking.
                        with self.wrap_suspend_filament_monitoring(), self.wrap_suspend_insert_events():
                            found, off = self._scan_sweeps(
                                gate, profile, neg, pos, endstop_name, gate_es_name, compound, nfc_manager)

                            # ONE re-park, now that all sweeping is done. Must end PARKED
                            # (gate_parking_distance) off a real gate datum - that is what stops
                            # the scan walking the filament backward every time. A re-park failure
                            # must not leak a load/unload error (this is a scan) nor mislabel the
                            # gate: _home_to_gate marks it EMPTY on failure though the filament is
                            # present, so restore the pre-scan status and report in scan terms.
                            try:
                                self._park_after_scan(off, profile, gate_es_name)
                            except MmuError as ee:
                                self.gate_maps.set_gate_status(gate, pre_scan_status)
                                self.log_debug("NFC: gate %d: re-park failed, underlying error: %s" % (gate, str(ee)))
                                raise MmuError("could not re-park filament in gate %d after scanning - check for a jam" % gate)
                    finally:
                        if compound is not None:
                            self.drive().mmu_gear_stepper.rail.remove_compound_endstop(compound.name)
            finally:
                for mgr, snap in active_snaps:
                    mgr.restore_active(snap)

        if outcome.ratified is False:
            # A provisional read never cleared the field once this gate's own filament
            # settled, so it was discarded (never committed to the gate map at all) rather
            # than attributed - report it as no tag found, not as a successful read.
            found = False

        if found:
            self.log_info("NFC: tag read for gate %d" % gate)
        elif outcome.ratified is False:
            # Distinguish this from a genuinely empty field: a tag WAS seen (see the
            # discard warning above), it just couldn't be confirmed as this gate's own.
            self.log_info("NFC: no tag found for gate %d - a tag was seen but could not be "
                          "confirmed as this gate's own, so it was discarded rather than "
                          "assigned (see the warning above)" % gate)
        else:
            self.log_info("NFC: no tag found for gate %d within window %s" % (gate, window))
        return found


    def _scan_leg(self, label, dist, compound, nfc_es_name, fallback_es_name, fallback_trigger):
        """
        One homing leg of a scan, against a first-wins [gate switch, NFC reader] compound
        when one is available, else against 'fallback_es_name' alone.

        The fallback differs by leg and must be passed explicitly: a datum leg without a
        compound has to home to the GATE, while a sweep without one homes to the READER.
        Defaulting either way silently homes to the wrong endstop.

        Home at gear_homing_speed: the reader is a virtual (host-polled) endstop, so it
        would otherwise fall back to the much slower virtual_sensor_homing_speed meant
        for ADC-backed sensors.

        Returns (trigger, actual) where trigger is:
            'nfc'  - the reader detected a tag
            'gate' - the gate switch reached its sought state
            None   - no trigger, the leg ran its full length

        MmuCompoundEndstop.home_wait resolves the winner from its children's return
        values before any caller can look, so a successful compound home always names a
        definite child.
        """
        endstop_name = compound.name if compound is not None else fallback_es_name
        actual, homed, _, _ = self.move_filament(
            label, dist, speed=self.mmu_unit().p.gear_homing_speed, motor="gear",
            homing_move=(1 if dist > 0 else -1), endstop_name=endstop_name)
        if not homed:
            return None, actual
        if compound is None:
            return fallback_trigger, actual
        return ('nfc' if compound.get_triggered_endstop_name() == nfc_es_name else 'gate'), actual


    def _scan_datum_leg(self, gate, profile, nfc_es_name, gate_es_name, compound, nfc_manager):
        """
        Home to the gate to establish a datum before sweeping, so the scan window is
        measured from the gate rather than from wherever the filament happened to be
        left. Returns (found, off) with off the offset from the gate datum.

        Compounded with the NFC reader on purpose: this leg MOVES the filament, and on a
        machine that parks behind the gate sensor the reader often sits between park and
        the gate - a plain gate home would carry the tag straight past the reader
        undetected. Compounding turns the defensive move into a detection opportunity.

        Direction comes from the gate sensor state, the same predicate _home_to_gate uses
        to choose its own: covered means a reverse home can find the release point,
        otherwise home forward until it closes.
        """
        u = self.mmu_unit()
        covered = self.sensor_manager.check_sensor(gate_es_name)
        if covered is None:
            # Encoder gate homing, or the sensor is disabled: no switch state to read and
            # no compound either. Use the proven primitives to reach the datum.
            self._home_to_gate(profile._replace(attempts=1))
            return False, 0.0

        budget = profile.homing_max
        dist = -budget if covered else budget
        self.log_debug("NFC: gate %d: homing %s to gate datum%s"
                       % (gate, "back" if covered else "forward",
                          " (compound with reader)" if compound is not None else ""))
        trigger, actual = self._scan_leg("NFC: datum", dist, compound,
                                         nfc_es_name, gate_es_name, 'gate')

        if trigger is None:
            raise MmuError("Could not home to the gate to start the NFC scan for gate %d "
                           "- is the filament loaded in the gate?" % gate)

        found = False
        if trigger == 'nfc':
            # The reader stopped us short of the gate. Read the tag here, then finish the
            # home - every path out of this leg must leave the filament ON the datum,
            # which is what the rest of the scan rests on.
            found = bool(nfc_manager.read_gate_after_home(gate))
            if found:
                self.log_debug("NFC: gate %d: tag read after %.1fmm on the datum leg" % (gate, actual))
            remaining = dist - actual
            if remaining:
                _, homed, _, _ = self.move_filament(
                    "NFC: datum continue", remaining, speed=u.p.gear_homing_speed,
                    motor="gear", homing_move=(1 if remaining > 0 else -1),
                    endstop_name=gate_es_name)
                if not homed:
                    raise MmuError("Could not reach the gate to establish a datum for the "
                                   "NFC scan of gate %d - check for a jam" % gate)
        return found, 0.0


    def _scan_sweeps(self, gate, profile, neg, pos, nfc_es_name, gate_es_name, compound, nfc_manager):
        """
        Establish the gate datum, then sweep the configured window looking for the tag.
        Returns (found, off) with off the final offset from the gate datum.

        Window values are gate-relative TARGETS, so once the datum is established they are
        the move distances directly - no parking-distance arithmetic. The larger-magnitude
        side is swept first, since a hit short-circuits the rest.
        """
        found, off = self._scan_datum_leg(gate, profile, nfc_es_name, gate_es_name, compound, nfc_manager)
        if found:
            return True, off

        order = [pos, neg] if pos >= abs(neg) else [neg, pos]
        for i, target in enumerate(order):
            # The FIRST sweep starts at the datum, so a compound would trip its gate child
            # immediately as the switch changes state. The SECOND sweep has to cross the
            # gate coming back, so compounding it is free: a gate trip re-establishes the
            # datum, and an NFC trip is the tag. When the other window side is 0 this
            # degenerates to a compound return-to-gate, which is a free extra look at the
            # reader on a leg that has to happen anyway.
            second = (i > 0)
            if not target and not second:
                continue
            leg_compound = compound if second else None
            move = target - off
            if not move:
                continue
            self.log_debug("NFC: gate %d: sweeping %.0fmm to gate%+.0f" % (gate, move, target))
            trigger, actual = self._scan_leg("NFC: scan", move, leg_compound,
                                            nfc_es_name, nfc_es_name, 'nfc')

            if trigger == 'nfc':
                # The probe detected the tag. Read it (deep if enabled) and apply to the
                # gate map BEFORE moving it away - once fully stopped, since the tag travels
                # on through the deceleration ramp and may be at the edge of antenna range.
                off += actual
                if nfc_manager.read_gate_after_home(gate):
                    self.log_debug("NFC: gate %d: tag read after %.1fmm of sweep" % (gate, actual))
                    return True, off
                # Reader stopped us but the tag is no longer readable. Carry on from here
                # rather than claiming a find.
                self.log_debug("NFC: gate %d: reader stopped the sweep but no tag was "
                               "readable" % gate)
                continue

            if trigger == 'gate':
                # Datum re-established - snap to it rather than trusting accumulated travel
                off = 0.0
                remaining = target
                if not remaining:
                    return False, off   # This leg's target WAS the gate - already parked-ready
                self.log_debug("NFC: gate %d: re-datumed on gate switch, %.0fmm of window left"
                               % (gate, remaining))
                trigger, actual = self._scan_leg("NFC: scan continue", remaining, None,
                                                 nfc_es_name, nfc_es_name, 'nfc')
                if trigger == 'nfc':
                    off += actual
                    if nfc_manager.read_gate_after_home(gate):
                        self.log_debug("NFC: gate %d: tag read after %.1fmm of continued sweep"
                                       % (gate, actual))
                        return True, off
                    continue
                off = target
                continue

            # No trigger: the leg ran its full length, so we are exactly at the target.
            # Do NOT use 'actual' here - move_filament recomputes it in its command_error
            # handler with a silent 0.0 fallback, and a wrong 'off' would both mis-target
            # the next sweep and under-budget the final re-home.
            off = target
        return False, off


    def _park_after_scan(self, off, profile, gate_es_name):
        """
        Return the filament to park after a scan. Park is 'gate datum + parking_distance'
        and 'off' is the offset from that datum, so both routes below produce the same
        displacement - they differ only in whether the datum is re-observed on the way.

        PRIVATE datum (per-gate mmu_exit, or the encoder): home to it, so the park is
        measured from the switch RELEASE point every time. Approaching from the other
        direction would land the park a switch-hysteresis off (no hysteresis in the test
        model, so hardware-only), and _park_from_gate carries the encoder-overshoot
        handling. extra_homing=abs(off) budgets homing_max + however far we strayed.

        SHARED datum (mmu_shared_exit, or the extruder entry sensor on a no-bowden design
        where it is registered as the shared exit): do NOT home. The scan never reached that
        sensor - it is downstream of the merge and park sits parking_distance behind it
        (-100mm on Box Turtle) - and a reverse home against an already-clear sensor
        completes instantly at zero distance (MmuVirtualEndstopSensor.home_start), giving
        a fake datum plus an unearned parking move that walks the filament backward on
        every scan. Move the known displacement instead: 'off' is accumulated from halt
        positions (mmu_drive.move takes halt_pos, not trig_pos) so the deceleration ramps
        are already in it, and this is the same open-loop trust the parking move itself
        relies on.

        The rewind is the same net displacement _park_from_gate would produce (-off back
        to the datum, then +parking_distance), without the trip to a sensor we cannot
        reach. It comes out positive only when the sweep ended further back than park, in
        which case we creep forward to it - still behind the datum, so never into shared
        territory.

        Finishes with a free slip check: a per-gate exit sensor may be fitted even when it
        is not the gate homing endstop (Box Turtle implies both), and reading it costs no
        motion.
        """
        if profile.endstop not in (SENSOR_SHARED_EXIT, SENSOR_EXTRUDER_ENTRY):
            covered = self.sensor_manager.check_sensor(gate_es_name)
            if covered is None:
                covered = off > 0   # Encoder gate homing: no switch to consult
            if covered:
                self._park_from_gate(profile, extra_homing=abs(off))
            else:
                self._home_to_gate(profile._replace(attempts=1), extra_homing=abs(off))
                self._park_from_gate(profile)
            return

        rewind = profile.parking_distance - off
        self.log_debug("NFC: gate %d: rewinding %.1fmm to park (off=%.1f from datum, "
                       "parking_distance=%.1f, shared datum '%s' not re-homed)"
                       % (self.gate_selected, rewind, off, profile.parking_distance,
                          profile.endstop))
        self.set_filament_direction(DIRECTION_UNLOAD)
        self.move_filament("NFC: rewind to park", rewind)
        self.set_filament_pos_state(FILAMENT_POS_UNLOADED)

        exit_name = self.sensor_manager.get_gate_sensor_name(SENSOR_EXIT_PREFIX, self.gate_selected)
        if self.sensor_manager.has_sensor(exit_name) and self.sensor_manager.check_sensor(exit_name):
            self.log_warning("NFC: gate %d: filament still detected at '%s' after re-park "
                             "- possible slip during the scan" % (self.gate_selected, exit_name))


# -----------------------------------------------------------------------------------------------------------
# GATE UNLOADING LOGIC
# -----------------------------------------------------------------------------------------------------------

    def _eject_from_gate(self):
        """
        Fully eject filament from a gate so it can be removed safely. Note
        that this operates on the current gate but it should not change
        filament_pos state because the gate may switch back.

        Returns:
            None. Updates gate and filament state in place.
        """
        u = self.mmu_unit()
        gate = self.gate_selected

        self.log_always("Ejecting gate %d..." % gate)

        # First find reliable starting position if we have individual gate exit sensor
        gate_exit_sensor = self.sensor_manager.check_gate_sensor(SENSOR_EXIT_PREFIX, gate)
        if gate_exit_sensor is True:
            endstop_name = self.sensor_manager.get_gate_sensor_name(SENSOR_EXIT_PREFIX, gate)
            msg = f"Reverse homing off {endstop_name} sensor"
            actual, homed, measured, _ = self.move_filament(
                msg,
                -u.p.gate_homing_max,
                motor="gear",
                homing_move=-1,
                endstop_name=endstop_name,
            )

            if homed:
                self.log_debug(
                    f"Endstop {endstop_name} reached after "
                    f"{actual:.1f}mm (measured {measured:.1f}mm)"
                )
            else:
                raise MmuError(
                    f"Filament did not exit gate homing sensor: "
                    f"{endstop_name}"
                )

        final_move = abs(u.p.gate_final_eject_distance)
        if final_move > 0:
            msg = "Ejecting filament out of gate"

            if self.sensor_manager.check_gate_sensor(SENSOR_ENTRY_PREFIX, gate) is not None:
                # If we have entry sensor use homing move so we don't "over eject" if user pulls out filament
                self.move_filament(
                    msg,
                    -u.p.gate_final_eject_distance,
                    motor="gear",
                    homing_move=-1,
                    endstop_name=SENSOR_ENTRY_PREFIX,
                    wait=True,
                )
            else:
                # Blindly move the full distance. No rewind: once out of the gear's grip it
                # would keep pulling the filament off the gate and onto the spool
                self.move_filament(
                    msg,
                    -u.p.gate_final_eject_distance,
                    wait=True,
                    espooler=False,
                )
        else:
            self.log_trace("No final eject, gate_final_eject_distance is 0")

        # Spool is physically gone: clear the gate's full filament attributes (back to
        # configured defaults), not just availability. Also unassigns the gate in the
        # spoolman db ('push' mode)
        self.gate_maps.reset_gate(gate)
        self.log_always(f"The filament in gate {gate} can be removed")


    def _unload_gate(self, extra_homing=0.):
        """
        Unload filament through the gate to the final parked MMU position.

        Thin wrapper over the _park_from_gate() primitive using the normal gate parameter
        set, plus the recovery handling that only this entry point needs. Preload does not
        come through here - it drives the primitives directly off _preload_profile().

        Args:
            extra_homing: Additional homing distance budget. None indicates recovery mode.

        Returns:
            Actual homing distance required to reach gate homing point (excludes parking movement)
        """
        u = self.mmu_unit()
        profile = self._gate_profile()
        self.log_trace_entry(f"_unload_gate(extra_homing={extra_homing})")

        # Figure out homing buffer
        recovery = False
        if extra_homing is None: # Means recovery operation
            recovery = True
            expected_homing = u.calibrator.get_bowden_length()
        else:
            expected_homing = extra_homing

        if recovery:
            self._validate_gate_config("unload", profile.endstop)
            self.set_filament_direction(DIRECTION_UNLOAD)

            # Safety step because this method is used as a defensive way to unload the entire bowden from unknown position
            # It handles the cases of filament still in extruder with no toolhead sensor or, if toolhead sensor is available,
            # the small window where filament is between extruder entrance and toolhead sensor
            length = u.toolhead_wrapper.p.toolhead_extruder_to_nozzle
            if self.sensor_manager.has_sensor(SENSOR_TOOLHEAD):
                # Can safely reduce the base move distance because starting point in toolhead sensor
                length -= u.toolhead_wrapper.p.toolhead_sensor_to_nozzle
            length += u.p.toolhead_unload_safety_margin # Add safety margin

            self.log_debug("Performing synced pre-unload bowden move of %.1fmm to ensure filament is not trapped in extruder" % length)

            if profile.endstop == SENSOR_ENCODER:
                self.move_filament("Bowden safety pre-unload move", -length, motor="gear+extruder")
                self.log_info("Slowly unloading bowden because unsure of filament position...")

            else:
                endstop_name = self.sensor_manager.get_qualified_endstop_name(profile.endstop)
                homing_movement,homed,_,_ = self.move_filament(
                    "Bowden safety pre-unload move",
                    -length,
                    motor="gear+extruder",
                    homing_move=-1,
                    endstop_name=endstop_name,
                )

                # In case we ended up homing during the safety pre-unload, lets just do our parking and be done
                # This can easily happen when your parking distance is configured to park the filament past the
                # gate sensor instead of behind the gate sensor and the filament position is determined to be
                # "somewhere in the bowden tube"
                # Keep this recovery inline because it owns the early return and preserves
                # the measured homing movement. Direction and validation already ran at
                # the top of this block.
                if homed:
                    self._set_gate_homed_state(profile)
                    self.move_filament("Final parking", profile.parking_distance)
                    self.set_filament_pos_state(FILAMENT_POS_UNLOADED)
                    self.log_trace_exit(f"_unload_gate() => (homing_movement={homing_movement})")
                    return homing_movement

        homing_movement = self._park_from_gate(profile, extra_homing=expected_homing)
        self.log_trace_exit(f"_unload_gate() => (homing_movement={homing_movement})")
        return homing_movement


    def _reverse_home_to_encoder(self, homing_max):
        """
        Step filament backward until it clears the encoder or the move budget is exhausted.

        Args:
            homing_max: Maximum distance available for the homing operation.

        Returns:
            tuple[float, float] or None: Actual homing movement, final distance from home (overshoot) or None if the filament didn't clear the encoder
        """
        u = self.mmu_unit()

        step_size = u.p.encoder_move_step_size
        max_steps = int(math.ceil(homing_max / step_size))
        homing = 0.0

        for i in range(max_steps):
            sactual,_,_,sdelta = self.move_filament(f"Unloading step #{i + 1} from encoder", -step_size)
            homing -= sactual

            # Large enough step delta here means we are out of the encoder
            if sdelta >= step_size * 0.2:  # 20 %
                homing -= sdelta # Reduce homing movement by the overshoot
                return homing, -sdelta # -ve overshoot is a retraction

        self.log_debug(f"Filament did not clear encoder even after moving {step_size * max_steps:.1f}mm")
        return None


# -----------------------------------------------------------------------------------------------------------
# LOAD BOWDEN LOGIC
# -----------------------------------------------------------------------------------------------------------

    def _load_bowden(self, length=None, start_pos=0.):
        """
        Perform the fast bowden load portion between the gate and the extruder area.
        Usually the full length but if 'full' is False a specific length can be specified
        Note that filament position will be measured from the gate "parking position" and so
        will be the gate_parking_distance plus any overshoot.
        The start of the bowden move is from the parking homing point.

        Args:
            length: Requested bowden travel distance. When omitted, the calibrated bowden length is used.
            start_pos: Distance already consumed before the bowden move begins, such as gate overshoot with encoder

        Returns:
            tuple[float, float]:
              - Ratio of encoder measured load movement to commanded movement, used for calibration and telemetry (None for invalid or no encoder)
              - The distance not yet moved and reserved for homing buffer in later stages.
        """
        u = self.mmu_unit()
        self.log_trace_entry(f"_load_bowden(length={length}, start_pos={start_pos})")
       
        bowden_length = u.calibrator.get_bowden_length()
        if length is None:
            length = bowden_length

        if bowden_length > 0 and not self.calibrating:
            length = min(length, bowden_length) # Cannot exceed calibrated distance

        full = (length == bowden_length or length is None)

        # Compensate for distance already moved for gate homing endstop (e.g. overshoot after encoder based gate homing).
        # A homing overshoot can consume the entire requested move, but can never leave a negative physical move.
        length = max(length - start_pos, 0.)

        try:
            # Do we need to reduce bowden move by buffer amount to ensure we don't overshoot homing sensor
            extruder_homing_buffer = 0.
            if full:
                # We will need some buffer space if we are intending to home to extruder (or toolhead sensor)
                if self._must_home_to_extruder() or self.sensor_manager.has_sensor(SENSOR_TOOLHEAD):
                    extruder_homing_buffer = u.p.bowden_load_homing_buffer

                if self._must_home_to_extruder() and u.p.extruder_homing_endstop == SENSOR_EXTRUDER_ENTRY:
                    # If homing to extruder entry sensor, Further reduce to compensate for distance from sensor to extruder gear
                    # (because the bowden length is always recorded as distance to extruder gear)
                    extruder_homing_buffer += u.toolhead_wrapper.p.toolhead_entry_to_extruder

                # A reserved buffer must only subtract from the remaining fast move. In
                # particular, a large entry-to-extruder offset must not make the buffer
                # negative and turn its subtraction into an unintended forward move.
                extruder_homing_buffer = min(max(extruder_homing_buffer, 0.), length)
                length -= extruder_homing_buffer # Reduce fast move distance

            ratio = None
            if length > 0:
                self.log_debug("Loading bowden tube")
                self.set_filament_direction(DIRECTION_LOAD)
                self.selector().filament_drive() # Ensure encoder reading is not disturbed by initial filament gripping
                self.set_filament_pos_state(FILAMENT_POS_START_BOWDEN)

                self._start_bowden_progress(start_pos)

                if self.gate_selected > 0 and not u.calibrator.is_gear_rd_calibrated():
                    self.log_warning("Warning: gate %d not calibrated! Using default rotation distance" % self.gate_selected)

                # "Fast" load
                delta = self._fast_bowden_move("Fast loading move through bowden", length)
                delta -= self.get_encoder_dead_space()
                ratio = (length - delta) / length

                # Encoder-based validation test
                if (
                    self.can_use_encoder()
                    and delta >= length * (u.p.bowden_move_error_tolerance / 100.0)
                    and not self.calibrating
                ):
                    raise MmuError(
                        f"Failed to load bowden from {self.gate_name()}. Perhaps filament is stuck in the gate. "
                        f"Gear moved {length:.1f}mm, "
                        f"encoder measured {length - delta:.1f}mm.",
                        hint=f"Check the spool for {self.gate_name()} turns freely and the filament isn't snagged, " + HINT_RELOAD
                    )

                # Encoder based validation test
                if self.can_use_encoder() and delta >= u.p.bowden_allowable_encoder_delta and not self.calibrating:
                    ratio = None # Not considered valid for auto-calibration
                    # Correction attempts to load the filament according to encoder reporting
                    if u.p.bowden_apply_correction:
                        for i in range(2):
                            if delta >= u.p.bowden_allowable_encoder_delta:
                                msg = "Correction load move #%d into bowden" % (i+1)
                                _,_,_,d = self.move_filament(msg, delta, track=True)
                                delta = d
                                self.log_debug(
                                    f"Correction load move was necessary, encoder "
                                    f"now measures {self.get_encoder_distance():.1f}mm"
                                )
                            else:
                                self.log_debug(
                                    "Correction load complete, "
                                    f"delta {delta:.1f}mm is less than "
                                    f"'bowden_allowable_encoder_delta' ({u.p.bowden_allowable_encoder_delta:.1f}mm)"
                                )
                                break
                        self.set_filament_pos_state(FILAMENT_POS_IN_BOWDEN)
                        if delta >= u.p.bowden_allowable_encoder_delta:
                            self.log_warning(
                                "Warning: Excess slippage was detected in bowden tube load after correction moves. "
                                f"Gear moved {length:.1f}mm, Encoder measured {length - delta:.1f}mm. "
                                "See mmu.log for more details"
                            )
                    else:
                        self.log_warning(
                            "Warning: Excess slippage was detected in bowden tube load but "
                            "'bowden_apply_correction' is disabled. "
                            f"Gear moved {length:.1f}mm, Encoder measured {length - delta:.1f}mm. "
                            "See mmu.log for more details"
                        )

                    if delta >= u.p.bowden_allowable_encoder_delta:
                        self.log_debug(
                            "Possible causes of slippage:\n"
                            "Calibration ref length too long (hitting extruder gear before homing)\n"
                            "Calibration ratio for gate is not accurate\n"
                            "MMU gears are not properly gripping filament\n"
                            "Encoder reading is inaccurate\n"
                            "Faulty servo"
                        )

                self._random_failure() # Testing
                self.movequeue_wait()

            if full:
                self.set_filament_pos_state(FILAMENT_POS_END_BOWDEN)

            elif self.filament_pos != FILAMENT_POS_IN_BOWDEN:
                self.set_filament_pos_state(FILAMENT_POS_IN_BOWDEN)
                ratio = None

            self.log_trace_exit(f"_load_bowden() => (ratio={ratio}, extruder_homing_buffer={extruder_homing_buffer})")
            return ratio, extruder_homing_buffer

        finally:
            self.bowden_start_pos = None


# -----------------------------------------------------------------------------------------------------------
# UNLOAD BOWDEN LOGIC
# -----------------------------------------------------------------------------------------------------------

    def _fast_bowden_move(self, trace_str, dist):
        """
        The fast bowden move. With bowden_move_chunk set it goes in equal encoder-checked chunks,
        so a snagged filament stops the move instead of being ground for the rest of the bowden.

        Returns the difference between commanded and encoder-measured travel for the whole move.
        """
        u = self.mmu_unit()
        dwell = bool(u.p.autotune_encoder)

        chunks = 1
        if self.can_use_encoder() and not self.calibrating and u.p.bowden_move_chunk > 0:
            chunk = u.p.bowden_move_chunk
            if self.has_espooler():
                chunk = max(chunk, u.p.espooler_min_distance)
            chunks = max(1, int(abs(dist) // chunk))

        if chunks == 1:
            _, _, _, delta = self.move_filament(trace_str, dist, track=True, encoder_dwell=dwell)
            return delta

        step = dist / chunks
        limit = abs(step) * (u.p.bowden_move_error_tolerance / 100.0)
        # The chunks at the gate end may start or finish where the encoder can't see the filament
        unseen = max(1, math.ceil(self.get_encoder_dead_space() / abs(step)))
        checked = range(unseen, chunks) if dist > 0 else range(chunks - unseen)
        # Each chunk moves as the whole move would, however short it is
        speed, accel = self._resolve_filament_move_speed(dist, "gear", 0, None, None, speed_override=False)
        encoder_start = self.get_encoder_distance(dwell=dwell)
        for i in range(chunks):
            _, _, measured, delta = self.move_filament(
                "%s (%d/%d)" % (trace_str, i + 1, chunks), step, speed=speed, accel=accel, track=True)
            if i in checked and delta >= limit:
                self.set_filament_pos_state(FILAMENT_POS_IN_BOWDEN)
                raise MmuError(
                    f"Failed to {'load' if dist > 0 else 'unload'} bowden on {self.gate_name()}. "
                    "Filament appears to be stuck in the bowden. "
                    f"Gear moved {abs(step):.1f}mm, encoder measured {measured:.1f}mm.",
                    hint=f"Check the filament path for {self.gate_name()} is clear and the filament isn't snagged, " + HINT_RELOAD
                )
        return abs(dist) - (self.get_encoder_distance(dwell=dwell) - encoder_start)


    def _unload_bowden(self, length=None, start_pos=0.):
        """
        Perform the fast bowden unload portion from the extruder side back toward the MMU.

        Args:
            length: Requested bowden travel distance. When omitted, the calibrated bowden length is used.
            start_pos: Amount of movement into the bowden as a result of unloading the extruder

        Returns:
            tuple[float, float]:
              - Ratio of measured unload movement to commanded movement, used for calibration and telemetry (None for invalid)
              - The distance not yet moved and reserved for homing buffer in later stages.
        """
        u = self.mmu_unit()
        self.log_trace_entry(f"_unload_bowden(length={length}, start_pos={start_pos})")

        full = (length is None)
        bowden_length = u.calibrator.get_bowden_length()
        if length is None:
            length = bowden_length

        if bowden_length > 0 and not self.calibrating:
            length = min(length, bowden_length) # Cannot exceed calibrated distance

        # Compensate for distance already moved whilst unloading extruder. An extruder
        # overshoot can consume the entire requested move, but cannot leave a negative move.
        length = max(length - start_pos, 0.)

        # Shorten move to provide gate unload buffer used to ensure we don't overshoot homing point
        gate_homing_buffer = min(u.p.bowden_unload_homing_buffer, length)
        length -= gate_homing_buffer

        try:
            ratio = None
            if length > 0:
                self.log_debug("Unloading bowden tube")
                self.set_filament_direction(DIRECTION_UNLOAD)
                self.selector().filament_drive() # Ensure encoder reading is not disturbed by initial filament gripping
                # Reverse homing off the extruder entry sensor leaves the filament end that far from the extruder
                at_entry = self.filament_pos == FILAMENT_POS_HOMED_ENTRY
                self._start_bowden_progress(start_pos + (u.toolhead_wrapper.p.toolhead_entry_to_extruder if at_entry else 0.))

                # Optional pre-unload safety step
                if (full and self.has_encoder() and u.p.bowden_pre_unload_test and
                    self.sensor_manager.check_sensor(SENSOR_EXTRUDER_ENTRY) is not False and
                    self.sensor_manager.check_all_sensors_before(FILAMENT_POS_START_BOWDEN, self.gate_selected, loading=False) is not False
                ):
                    with self.require_encoder():
                        emss = u.p.encoder_move_step_size
                        self.log_debug("Performing bowden pre-unload test")
                        _,_,_,delta = self.move_filament("Bowden pre-unload test", -emss)
                        if delta > emss * (u.p.bowden_pre_unload_error_tolerance / 100.):
                            self.set_filament_pos_state(FILAMENT_POS_EXTRUDER_ENTRY)
                            raise MmuError(
                                "Bowden pre-unload test failed. Filament appears to be stuck in "
                                "the extruder or the filament was not loaded.\n"
                                "Optionally use MMU_RECOVER to recover filament position."
                            )
                        length -= emss
                        self.set_filament_pos_state(FILAMENT_POS_IN_BOWDEN)

                self.set_filament_pos_state(FILAMENT_POS_IN_BOWDEN)

                # Sensor validation
                if self.sensor_manager.check_all_sensors_before(FILAMENT_POS_START_BOWDEN, self.gate_selected, loading=False) is False:
                    sensors = self.sensor_manager.get_all_sensors_for_gate(self.gate_selected)
                    sensor_msg = ''
                    sname = []
                    for name, state in sensors.items():
                        sensor_msg += "%s (%s), " % (name.upper(), "Disabled" if state is None else ("Detected" if state is True else "Empty"))
                        if state is False:
                            sname.append(name)
                    self.log_warning(
                        f"Warning: Possible sensor malfunction - {', '.join(sname)} "
                        f"sensor indicated no filament present prior to unloading bowden.\n"
                        f"Will ignore and attempt to continue..."
                    )
                    self.log_debug("Sensor state: %s" % sensor_msg)

                # "Fast" unload
                delta = self._fast_bowden_move("Fast unloading move through bowden", -length)
                delta -= self.get_encoder_dead_space()
                ratio = (length - delta) / length

                # Encoder based validation test
                if self.can_use_encoder() and delta >= u.p.bowden_allowable_encoder_delta and not self.calibrating:
                    ratio = None
                    # Only a warning because _unload_gate() will deal with it
                    self.log_warning(
                        f"Warning: Excess slippage was detected during bowden tube unload. "
                        f"Gear moved {length:.1f}mm, "
                        f"encoder measured {length - delta:.1f}mm."
                    )

                self._random_failure() # Testing
                self.movequeue_wait()

            if full:
                self.set_filament_pos_state(FILAMENT_POS_START_BOWDEN)

            elif self.filament_pos != FILAMENT_POS_IN_BOWDEN:
                self.set_filament_pos_state(FILAMENT_POS_IN_BOWDEN)
                ratio = None

            self.log_trace_exit(f"_unload_bowden() => (ratio={ratio}, gate_homing_buffer={gate_homing_buffer})")
            return ratio, gate_homing_buffer

        finally:
            self.bowden_start_pos = None


# -----------------------------------------------------------------------------------------------------------
# EXTRUDER HOMING LOGIC
# -----------------------------------------------------------------------------------------------------------

    def _must_home_to_extruder(self):
        """
        Determine whether a dedicated extruder homing step should occur before loading.
        The consequence of returning False is that the full bowden move will occur rather
        than a shorter move to allow room for homing.

        Returns:
            bool: True when a dedicated extruder homing move is required
        """
        u = self.mmu_unit()

        # Can't home if no endstop set
        if u.p.extruder_homing_endstop == SENSOR_EXTRUDER_NONE:
            return False

        # Homing to extruder is not really necessary with toolhead sensor because we
        # always home to that, however it can be forced.
        if self.sensor_manager.has_sensor(SENSOR_TOOLHEAD):
            return bool(u.p.extruder_force_homing)

        # Without a toolhead sensor, the configured extruder endstop is the only
        # precise reference point for the final extruder load.
        return True


    def _home_to_extruder(self, extra_homing=0.):
        """
        Home filament to the extruder gear. This is the reference point for extruder loading.

        Args:
            extra_homing: Additional homing distance budget.

        Returns:
            [float or None]
              - Actual homing movement, if applicable required to reach the extruder gear else None
        """
        u = self.mmu_unit()
        self.log_trace_entry(f"_home_to_extruder(extra_homing={extra_homing})")

        self.set_filament_direction(DIRECTION_LOAD)
        measured = 0.
        homing_movement = None
        homing_max = extra_homing + u.p.extruder_homing_max

        if u.p.extruder_homing_endstop == SENSOR_EXTRUDER_NONE:
            # Shouldn't get here
            homed = True

        elif u.p.extruder_homing_endstop == SENSOR_EXTRUDER_ENCODER:
            if self.has_encoder():
                homing_movement, homed, measured, _ = self._home_to_extruder_collision_detection(homing_max)
            else:
                raise MmuError(
                    "Cannot home to extruder using 'collision' method because "
                    "encoder is not configured or disabled!"
                )

        else:
            self.log_debug(
                f"Homing to extruder '{u.p.extruder_homing_endstop}' endstop "
                f"up to {homing_max:.1f}mm"
            )

            homing_movement, homed, measured, _ = self.move_filament(
                "Homing filament to extruder endstop",
                homing_max,
                motor="gear",
                homing_move=1,
                endstop_name=u.p.extruder_homing_endstop,
            )

            if homed:
                self.log_debug(
                    f"Extruder endstop '{u.p.extruder_homing_endstop}' "
                    f"reached after {homing_movement:.1f}mm "
                    f"(measured {measured:.1f}mm)"
                )

                if u.p.extruder_homing_endstop == SENSOR_EXTRUDER_ENTRY:
                    self.set_filament_pos_state(FILAMENT_POS_HOMED_ENTRY)

                    # Close the fixed gap from the entry sensor to the extruder gear.
                    actual, _, measured, _ = self.move_filament(
                        "Aligning filament to extruder gear",
                        u.toolhead_wrapper.p.toolhead_entry_to_extruder,
                        motor="gear",
                    )
                    homing_movement += actual

                elif (
                    u.has_buffer()
                    and u.p.extruder_homing_endstop == SENSOR_COMPRESSION
                ):
                    # Estimate the midpoint of buffer for accurate bowden length determination.
                    homing_movement -= (u.buffer.buffer_range / 2.0)

        if not homed:
            self.set_filament_pos_state(FILAMENT_POS_END_BOWDEN)
            distance = f"{homing_movement:.1f}mm" if homing_movement is not None else "unknown distance"
            raise MmuError(
                f"Filament from {self.gate_name()} did not reach extruder '{u.p.extruder_homing_endstop}' "
                f"endstop after moving {distance}",
                hint=f"Check for a jam in the {self.gate_name()} bowden or at the extruder entrance "
                     "(or increase 'extruder_homing_max' if the bowden is longer), " + HINT_RELOAD
            )

        if measured > (homing_max * 0.8):
            self.log_warning("Warning: 80%% of 'extruder_homing_max' was used homing. You may want to increase 'extruder_homing_max'")

        self.set_filament_pos_state(FILAMENT_POS_HOMED_EXTRUDER)

        self.log_trace_exit(f"_home_to_extruder() => (homing_movement={homing_movement})")
        return homing_movement


    def _home_to_extruder_collision_detection(self, homing_max):
        """
        Home to the extruder gear using encoder-based collision detection based on lack of encoder movement

        Args:
            homing_max: Maximum distance available for the homing operation.

        Returns:
            tuple[float, bool, float, float]: Actual move, homing success flag, measured movement, and cumulative encoder delta.
            Note that return Matches move_filament() calls
        """
        u = self.mmu_unit()

        # Lock the extruder stepper
        stepper_enable = self.printer.lookup_object('stepper_enable')
        extruder_stepper = self.toolhead.get_extruder().extruder_stepper.stepper
        ge = stepper_enable.lookup_enable(extruder_stepper.get_name())
        ge.motor_enable(self.toolhead.get_last_move_time())

        step = u.p.extruder_collision_homing_step * math.ceil(self.encoder().get_resolution() * 10) / 10
        self.log_debug("Homing to extruder gear, up to %.1fmm in %.1fmm steps" % (homing_max, step))

        with self.wrap_gear_current(u.p.extruder_collision_homing_current, "for collision detection"):
            homed = False
            measured = delta = 0.
            i = 0
            for i in range(int(homing_max / step)):
                msg = "Homing step #%d" % (i+1)
                _,_,smeasured,sdelta = self.move_filament(msg, step, speed=u.p.gear_homing_speed)
                measured += smeasured
                delta += sdelta
                if sdelta >= self.encoder().movement_min() or abs(delta) > step: # Not enough or strange measured movement means we've hit the extruder
                    homed = True
                    measured -= step # Subtract the last step to improve accuracy
                    break
            self.log_debug("Extruder entrance%s found after %.1fmm move (%d steps), encoder measured %.1fmm (delta %.1fmm)"
                    % (" not" if not homed else "", step*(i+1), i+1, measured, delta))

        # The colliding step is expected to slip. More than encoder noise before it is not
        slip = delta - sdelta if homed else delta
        if slip > self.encoder().movement_min():
            self.log_warning(
                "Warning: Significant slippage was detected whilst homing to "
                "the extruder. Consider reducing "
                "'extruder_collision_homing_current' and/or ensuring a good "
                "grip on the filament by the gear drive."
            )

        self.drive().set_filament_position(self.drive().get_filament_position() - step) # Ignore last step movement
        return step*i, homed, measured, delta


# -----------------------------------------------------------------------------------------------------------
# LOAD EXTRUDER LOGIC
# -----------------------------------------------------------------------------------------------------------

    def _fragment_covers_toolhead_sensor(self):
        u = self.mmu_unit()
        position = u.extruder_wrapper.cut_fragment_position
        fragment = u.extruder_wrapper.filament_cut_fragment
        sensor_pos = u.toolhead_wrapper.p.toolhead_sensor_to_nozzle
        # Only a position worked out from the macro's blade_pos is good enough to overrule the sensor
        return (position is not None and fragment > 0 and self.cut_tip_vars() is not None and
                position - fragment <= sensor_pos <= position < u.toolhead_wrapper.p.toolhead_extruder_to_nozzle)


    def _toolhead_sensor_reads_fragment(self):
        return bool(self.sensor_manager.check_sensor(SENSOR_TOOLHEAD)) and self._fragment_covers_toolhead_sensor()


    def _load_extruder(self, extruder_only=False, extra_homing=0.):
        """
        Advance filament from the extruder entrance region to the nozzle.

        Args:
            extruder_only: Whether only the extruder path should be moved without normal MMU synchronization.
            extra_homing: Additional homing distance budget.

        Returns:
            float or None: Additional bowden movement inferred from toolhead-sensor homing, or None when not applicable.
        """
        u = self.mmu_unit()
        self.log_trace_entry(f"_load_extruder(extruder_only={extruder_only}, extra_homing={extra_homing})")

        with self.wrap_action(ACTION_LOADING_EXTRUDER), self.wrap_extruder_progress(-extra_homing):
            self.log_debug("Loading filament into extruder")
            self.set_filament_direction(DIRECTION_LOAD)

            # Important to wait for filaments with wildly different print temps. In practice, the time taken
            # to perform a swap should be adequate to reach the target temp but better safe than sorry
            self._ensure_safe_extruder_temperature(wait=True)
            bowden_extra = None

            has_toolhead = self.sensor_manager.has_sensor(SENSOR_TOOLHEAD)

            synced = not extruder_only
            if synced:
                speed = self.p.extruder_sync_load_speed
                motor = "gear+extruder"
            else:
                speed = self.p.extruder_load_speed
                motor = "extruder"

            fhomed = False

            if has_toolhead and self.sensor_manager.check_sensor(SENSOR_TOOLHEAD):
                # A verified cut can leave the fragment across the switch. There
                # is no rising edge to home to until the fragment is displaced.
                if not self._fragment_covers_toolhead_sensor():
                    raise MmuError(
                        "Possible toolhead sensor malfunction - filament detected "
                        "before it entered the extruder."
                    )
                self.log_debug("Cut fragment covers toolhead sensor, loading from extruder gears")
                has_toolhead = False
                if extra_homing > 0:
                    self.move_filament("Completing bowden move to extruder gears", extra_homing,
                                       motor="gear", speed=u.p.gear_short_move_speed, accel=u.p.gear_short_move_accel)
                    bowden_extra = extra_homing

            if has_toolhead:
                homing_max = extra_homing + u.p.toolhead_homing_max

                self.log_debug(
                    f"Homing up to {homing_max:.1f}mm to toolhead sensor"
                    f"{' (synced)' if synced else ''}"
                )

                actual, fhomed, measured, _ = self.move_filament(
                    "Homing to toolhead sensor",
                    homing_max,
                    motor=motor,
                    homing_move=1,
                    endstop_name=SENSOR_TOOLHEAD,
                )

                if fhomed:
                    self.set_filament_pos_state(FILAMENT_POS_HOMED_TS)
                    self._set_extruder_progress(
                        u.toolhead_wrapper.p.toolhead_extruder_to_nozzle - u.toolhead_wrapper.p.toolhead_sensor_to_nozzle
                    )
                    # Bowden part of move is homing distance minus the distance between entrance and toolhead sensor
                    bowden_extra = max(
                        actual
                        - (
                            u.toolhead_wrapper.p.toolhead_extruder_to_nozzle
                            - u.toolhead_wrapper.p.toolhead_sensor_to_nozzle
                        ),
                        0,
                    )
                else:
                    if self.gate_selected != TOOL_GATE_BYPASS:
                        self.set_filament_pos_state(FILAMENT_POS_EXTRUDER_ENTRY) # But could also still be POS_IN_BOWDEN!
                    else:
                        # For bypass its best to assume we didn't enter the extruder at all
                        self.set_filament_pos_state(FILAMENT_POS_UNLOADED)
                    raise MmuError(
                        "Filament from %s did not reach the toolhead sensor after moving %.1fmm" % (self.gate_name(), actual),
                        hint=f"Check the extruder gears gripped the filament from {self.gate_name()} and the toolhead path isn't blocked, " + HINT_RELOAD
                    )

            # Length may be reduced by previous unload in filament cutting use
            # case. Ensure reduction is used only one time. In a print, stops short by
            # the park retraction that restoring the toolhead position will undo, else
            # fills the nozzle and takes it up
            unretract_on_restore = self.saved_toolhead_operation and self._in_print()
            retracted = self.park_retracted_length() if unretract_on_restore else 0.
            d = (
                u.toolhead_wrapper.p.toolhead_sensor_to_nozzle
                if has_toolhead
                else u.toolhead_wrapper.p.toolhead_extruder_to_nozzle
            )

            length = max(
                d
                - u.extruder_wrapper.filament_cut_fragment
                - u.toolhead_wrapper.p.toolhead_residual_filament
                - u.toolhead_wrapper.p.toolhead_ooze_reduction
                - retracted,
                0,
            )

            # -------------------------------------------------------------------------------
            # If possible validate we are actually in the extruder
            # -------------------------------------------------------------------------------
            grip_validated = False
            if (
                self.gate_selected != TOOL_GATE_BYPASS
                and u.p.toolhead_entry_tension_test
                and synced
                and not has_toolhead
            ):
                if self.sensor_manager.has_sensor(SENSOR_PROPORTIONAL):
                    # Sensorless + proportional sensor: distinct grip-establish + extruder pull validation
                    overshoot = self._validate_extruder_load_proportional(length)
                    length -= overshoot
                    grip_validated = overshoot > 0

                elif self.sensor_manager.check_sensor(SENSOR_COMPRESSION): # None if no mmu_buffer
                    # If we have a compression sensor indicating compression we can
                    # detect failure in the critical extruder entrance transition by
                    # performing the initial load with just the extruder motor and checking
                    # that the sensor un-triggers before continuing
                    max_range = u.buffer.buffer_maxrange * 2 # Arbitrary but buffer_maxrange is not enough to overcome bowden slack
                    if length > max_range:
                        self.log_debug("Monitoring extruder entrance transition for up to %.1fmm..." % max_range)
                        actual, success = u.sync_feedback.adjust_filament_tension(use_gear_motor=False, max_move=max_range)
                        if success:
                            length -= actual
                            grip_validated = True
                        else:
                            self.set_filament_pos_state(FILAMENT_POS_EXTRUDER_ENTRY) # But could also still be POS_IN_BOWDEN!
                            raise MmuError("Failed to load filament passed the extruder entrance (sync-feedback buffer didn't detect neutral tension)")

            self.log_debug("Loading last %.1fmm to the nozzle..." % length)
            _,_,measured,delta = self.move_filament("Loading filament to nozzle", length, speed=speed, motor=motor, wait=True)

            # The fragment has joined the melt. Its color stays until the purge
            u.extruder_wrapper.set_filament_cut_fragment(0., u.extruder_wrapper.filament_remaining_color)
            if not unretract_on_restore:
                self._set_park_retracted_length(0.)
                self._persist_park_retraction()

            # Encoder based validation test to validate the filament was picked up by extruder.
            # This runs if we are short of deterministic sensors and test makes sense. If the buffer
            # already confirmed grip only the no-movement test applies because buffer play can mask
            # a shortfall
            if (
                self.gate_selected != TOOL_GATE_BYPASS
                and self.can_use_encoder()
                and not fhomed
                and not extruder_only
            ):
                self.log_debug(
                    f"Total measured movement: {measured:.1f}mm, "
                    f"total delta: {delta:.1f}mm"
                )

                if measured < self.encoder().movement_min() and (
                    not grip_validated or length > u.p.encoder_move_step_size
                ):
                    raise MmuError(
                        "Move to nozzle failed (encoder didn't sense any "
                        "movement). Extruder may not have picked up "
                        "filament or filament did not find homing sensor.",
                        hint=f"Check the extruder gears gripped the filament from {self.gate_name()}, " + HINT_RELOAD
                    )

                elif grip_validated:
                    self.log_debug("Skipping encoder shortfall check: extruder grip confirmed by sync-feedback buffer")

                elif delta > length * (
                    u.p.toolhead_move_error_tolerance / 100.0
                ):
                    self.set_filament_pos_state(
                        FILAMENT_POS_IN_EXTRUDER
                    )

                    raise MmuError(
                        "Move to nozzle failed (encoder didn't sense "
                        "sufficient movement). Extruder may not have "
                        "picked up filament or filament did not find "
                        "homing sensor.",
                        hint=f"Check the extruder gears gripped the filament from {self.gate_name()}, " + HINT_RELOAD
                    )

            # Adjust filament tension
            if (
                self.gate_selected != TOOL_GATE_BYPASS
                and not extruder_only
            ):
                self._adjust_filament_tension()

            self._random_failure() # Testing
            self.movequeue_wait()
            self.set_filament_pos_state(FILAMENT_POS_LOADED)
            self.log_debug("Filament should be loaded to nozzle")

            self.log_trace_exit(f"_load_extruder() => (bowden_extra={bowden_extra})")
            return bowden_extra # Will only have value if we have toolhead sensor


    def _validate_extruder_load_proportional(self, length):
        """
        Post-load extruder grip check using only the proportional sensor: feed synced to establish grip then
        drive the extruder alone until the compression sensor releases.
        Returns:
          distance consumed (0 if skipped)
        """
        u = self.mmu_unit()
        buffer_range  = u.buffer.buffer_maxrange
        grip_distance = buffer_range * 0.5   # synced feed to establish grip
        step_size     = buffer_range / 2.    # extruder-only probe step
        min_range     = grip_distance + step_size
        max_cap       = 4                    # max probe steps

        if length < min_range:
            self.log_info(
                f"Proportional post-load validation skipped: remaining "
                f"load distance ({length:.1f}mm) less than minimum "
                f"validation move ({min_range:.1f}mm)"
            )
            return 0.0

        max_steps = min(max_cap, int((length - grip_distance) // step_size))

        self.log_debug(
            f"Proportional post-load validation: "
            f"{grip_distance:.1f}mm synced grip feed + "
            f"up to {max_steps} x {step_size:.1f}mm "
            f"extruder-only probe(s)"
        )

        # Phase 1: synced feed to establish extruder grip
        self.move_filament(
            "Synced feed to establish extruder grip",
            grip_distance,
            motor="gear+extruder",
            wait=True,
        )

        moved = grip_distance

        # Phase 2: extruder-only probes until compression releases
        for i in range(max_steps):
            self.move_filament(
                f"Proportional extruder entry validation step {i + 1}",
                step_size,
                motor="extruder",
                wait=True,
            )

            moved += step_size

            self.movequeue_dwell(0.2) # Let ADC sensor catch up
            self.movequeue_wait()

# IGIANNAKAS
# PAUL: seems like this should simply be a test of tension relax and not rely on compression sensor
# PAUL: because what if compression is not triggered at the start of the operation?
# PAUL: seems like it would be more reliable this way
            if not self.sensor_manager.check_sensor(SENSOR_COMPRESSION):
                self.log_info(
                    f"Proportional post-load validation: compression "
                    f"released after {moved:.1f}mm (step {i + 1}) - "
                    f"extruder grip confirmed"
                )
                return moved

        self.set_filament_pos_state(FILAMENT_POS_EXTRUDER_ENTRY) # But could also still be POS_IN_BOWDEN!

        raise MmuError(
            f"Failed to load filament past the extruder entrance "
            f"(proportional sensor still compressed after "
            f"{moved:.1f}mm)"
        )




    def _adjust_filament_tension(self):
        """
        Helper to make post load filament tension adjustments for reliability.
        If encoder is fitted, the "post_load_tighten" will aid reliability in subsequent
        clog detection (and takes precedence), else "post_load_tension_adjust" will try
        to neutralize the filament tension. Doesn't run on bypass gate.
        Notes: movement is removed from the encoder position
               caller is responsible for sanity checking if filament is in extruder, etc
        """
        u = self.mmu_unit()
        has_tension, has_compression, has_proportional = u.sync_feedback.get_active_sensors() # All None if no mmu_buffer

        if (
            u.p.toolhead_post_load_tighten
            and not u.p.sync_to_extruder
            and self.can_use_encoder()
            and u.sync_feedback.p.flowguard_encoder_mode
        ):
            # Tightening move to prevent erroneous encoder clog detection/runout if gear stepper is not synced with extruder
            with self.wrap_gear_current(percent=50, reason="to tighten filament in bowden"):
                # Filament will already be gripped so perform fixed MMU only retract
                cdl = self.encoder().get_effective_clog_detection_length(u) # Flowguard is suspended here so the live length can lag
                pullback = min(cdl * u.p.toolhead_post_load_tighten / 100, 15) # % of current clog detection length or 15mm min
                self.move_filament("Tightening filament in bowden", -pullback, motor="gear", wait=True)
                self.log_info("Filament tightened by %.1fmm to prevent false encoder clog detection" % pullback)
                self.adjust_encoder_distance(-pullback)

        elif (
            u.p.toolhead_post_load_tension_adjust
            and (u.p.sync_to_extruder or u.p.sync_purge)
            and (has_tension or has_compression or has_proportional)
            and u.sync_feedback.is_enabled()
        ):
            actual, success = u.sync_feedback.adjust_filament_tension()
            if success:
                self.log_info("Filament tension in bowden successfully relaxed")
            else:
                self.log_warning("Unsuccessful in relaxing filament tension after adjusting %.1fmm" % actual)
            self.adjust_encoder_distance(actual)


# -----------------------------------------------------------------------------------------------------------
# UNLOAD EXTRUDER LOGIC
# -----------------------------------------------------------------------------------------------------------

    def _unload_extruder(self, extruder_only=False, validate=True, cut_fragment=0.):
        """
        Extract filament past extruder gear (to end of bowden). Assume that tip has already been formed
        and we are parked somewhere in the extruder either by slicer or by stand alone tip creation
        But be careful because a poor tip forming routine or the slicer could have popped the filament
        out of the extruder already.
        Ending point is either the exit of the extruder or at the extruder (entry) endstop if fitted

        Args:
            extruder_only: Whether only the extruder path should be moved without normal MMU synchronization.
            validate: Whether encoder-based validation should be performed during unload.
            cut_fragment: Length cut off by this unload's tip cutting (0 if not cut). Sizes the missed cut check.

        Returns:
            tuple[bool, float, bool]: Sync state, Overshoot, entry datum established
              Sync state: True when the unload finished in a synced state; otherwise False.
              Overshoot past the extruder reference point later stages should account for (positive value)
              Entry datum established: True only when reverse homing physically cleared the
              extruder-entry sensor; False when its position was assumed or not used.
        """
        u = self.mmu_unit()
        self.log_trace_entry(
            f"_unload_extruder(extruder_only={extruder_only}, validate={validate}, cut_fragment={cut_fragment})"
        )

        overshoot = 0.
        entry_datum_established = False

        # Distance of the filament end from the nozzle as set by tip forming/cutting (0 if no tip formed)
        park_pos = min(
            max(0., -self.drive().get_filament_position()),
            u.toolhead_wrapper.p.toolhead_extruder_to_nozzle
        )

        with self.wrap_action(ACTION_UNLOADING_EXTRUDER), self.wrap_extruder_progress():
            self.log_debug("Extracting filament from extruder")
            self.set_filament_direction(DIRECTION_UNLOAD)

            self._ensure_safe_extruder_temperature(wait=False)

            # Starting assumption that reduces selector movement for type-a MMUs
            synced = self.selector().get_filament_grip_state() == FILAMENT_DRIVE_STATE and not extruder_only
            if synced:
                speed = self.p.extruder_sync_unload_speed
                motor = "gear+extruder"
            else:
                speed = self.p.extruder_unload_speed
                motor = "extruder"

            fhomed = False

            # A toolhead sensor resting on the cut fragment says nothing about the filament
            reads_fragment = self._toolhead_sensor_reads_fragment()

            if self.sensor_manager.has_sensor(SENSOR_EXTRUDER_ENTRY) and not extruder_only:
                # -------------------------------------------------------------------------------
                # BEST Strategy: Extruder exit movement leveraging extruder entry sensor.
                # Forces syncing
                # -------------------------------------------------------------------------------
                synced = True
                speed = self.p.extruder_sync_unload_speed
                motor = "gear+extruder"
                actual = 0.0

                if self.sensor_manager.check_sensor(SENSOR_EXTRUDER_ENTRY) is False:
                    if self.sensor_manager.check_sensor(SENSOR_TOOLHEAD) and not reads_fragment:
                        raise MmuError(
                            "Toolhead or extruder sensor failure. Extruder sensor "
                            "reports no filament but toolhead sensor is still triggered."
                        )

                    self.log_warning(
                        "Warning: Filament was not detected by the extruder (entry) "
                        "sensor at the start of extruder unload.\n"
                        "Will attempt to continue..."
                    )
                    fhomed = True  # Assumption

                else:
                    hlength = (
                        u.toolhead_wrapper.p.toolhead_extruder_to_nozzle
                        + u.toolhead_wrapper.p.toolhead_entry_to_extruder
                        + u.p.toolhead_unload_safety_margin
                        - u.toolhead_wrapper.p.toolhead_residual_filament
                        - u.toolhead_wrapper.p.toolhead_ooze_reduction
                        - self.park_retracted_length()
                    )
                    self.log_debug("Reverse homing up to %.1fmm off extruder sensor (synced) to exit extruder" % hlength)
                    actual, fhomed, _, _ = self.move_filament(
                        "Reverse homing off extruder sensor",
                        -hlength,
                        motor=motor,
                        homing_move=-1,
                        endstop_name=SENSOR_EXTRUDER_ENTRY,
                    )
                    entry_datum_established = fhomed

                if not fhomed:
                    raise MmuError(
                        "Filament did not clear the extruder entry sensor after moving %.1fmm" % actual,
                        hint=f"Free filament from {self.gate_name()} stuck in the extruder (check the tip or cut), " + HINT_RELOAD
                    )

                # We don't need to validate and know exactly where end of filament is so true up
                validate = False
                self.set_filament_pos_state(FILAMENT_POS_HOMED_ENTRY)
                self.drive().set_filament_position(
                    -(u.toolhead_wrapper.p.toolhead_extruder_to_nozzle + u.toolhead_wrapper.p.toolhead_entry_to_extruder)
                )

                # Sanity check
                if self.sensor_manager.check_sensor(SENSOR_TOOLHEAD) and not reads_fragment:
                    raise MmuError(
                        "Warning: Toolhead sensor reports filament is still present in the "
                        "toolhead, but the extruder sensor does not detect filament. "
                        "Possible sensor malfunction."
                    )

                if entry_datum_established:
                    self._check_unload_homing_distance(
                        "extruder entry",
                        abs(actual),
                        u.toolhead_wrapper.p.toolhead_extruder_to_nozzle + u.toolhead_wrapper.p.toolhead_entry_to_extruder - park_pos,
                        cut_fragment,
                        buffer_slack=u.buffer.buffer_maxrange if u.has_buffer() else 0.,
                    )
            else:
                # -------------------------------------------------------------------------------
                # NEXT BEST: With toolhead sensor we first home to toolhead sensor.
                # Optionally synced
                # -------------------------------------------------------------------------------
                covered = False # Toolhead sensor found to be under the cut fragment
                probed = probe_measured = probe_delta = 0. # Travel that checked it
                if self.sensor_manager.has_sensor(SENSOR_TOOLHEAD):
                    actual = None
                    if not self.sensor_manager.check_sensor(SENSOR_TOOLHEAD):
                        self.log_warning(
                            "Warning: Filament was not detected in the extruder by the "
                            "toolhead sensor at the start of extruder unload.\n"
                            "Will attempt to continue..."
                        )
                        fhomed = True # Assumption
                    else:
                        hlength = (
                            u.toolhead_wrapper.p.toolhead_sensor_to_nozzle
                            + u.p.toolhead_unload_safety_margin
                            - u.toolhead_wrapper.p.toolhead_residual_filament
                            - u.toolhead_wrapper.p.toolhead_ooze_reduction
                            - self.park_retracted_length()
                        )
                        self.log_debug(f"Reverse homing up to {hlength:.1f}mm off toolhead sensor{' (synced)' if synced else ''}")
                        actual, fhomed, probe_measured, probe_delta = self.move_filament(
                            "Reverse homing off toolhead sensor",
                            -hlength,
                            motor=motor,
                            homing_move=-1,
                            endstop_name=SENSOR_TOOLHEAD,
                        )

                    if not fhomed and reads_fragment:
                        # Uncut filament would have cleared the sensor in that distance, however far it slipped
                        self.log_debug("Cut fragment covers toolhead sensor, unloading without homing off it")
                        covered = True
                        probed = abs(actual or 0.)
                    elif not fhomed:
                        raise MmuError(
                            "Filament did not clear the toolhead sensor after moving %.1fmm" % actual,
                            hint=f"Free filament from {self.gate_name()} stuck in the extruder (check the tip or cut), " + HINT_RELOAD
                        )
                    else:
                        validate = False
                        # We know exactly where end of filament is so true up
                        self.set_filament_pos_state(FILAMENT_POS_HOMED_TS)
                        self.drive().set_filament_position(-u.toolhead_wrapper.p.toolhead_sensor_to_nozzle)

                        if actual is not None:
                            self._check_unload_homing_distance(
                                "toolhead",
                                abs(actual),
                                u.toolhead_wrapper.p.toolhead_sensor_to_nozzle - park_pos,
                                cut_fragment,
                            )

                # -------------------------------------------------------------------------------
                # Finish up with regular extruder exit movement. Optionally synced
                # If synced this may move toolhead_unload_safety_margin into the bowden
                # If unsynced filament should be exactly at extruder gear (reference point)
                # -------------------------------------------------------------------------------
                gripped_distance = max(0., u.toolhead_wrapper.p.toolhead_extruder_to_nozzle + self.drive().get_filament_position())
                length = gripped_distance + u.p.toolhead_unload_safety_margin
                self.log_debug(
                    f"Unloading last {length:.1f}mm to exit the extruder"
                    f"{' (synced)' if synced else ''}"
                )
                # Checking a covered toolhead sensor can already have taken the filament end past the gears
                beyond_gears = max(0., -self.drive().get_filament_position() - u.toolhead_wrapper.p.toolhead_extruder_to_nozzle) if covered else 0.
                _, _, measured, delta = self.move_filament(
                    "Unloading extruder",
                    -length,
                    speed=speed,
                    motor=motor,
                    wait=True,
                )
                if covered:
                    # The validation below looks at that travel too. Unsynced, only the extruder's grip moves filament
                    length = length + probed if synced else u.toolhead_wrapper.p.toolhead_extruder_to_nozzle - park_pos
                    measured += probe_measured
                    delta += probe_delta

                # Best guess of filament position is right at extruder entrance or just beyond if synced
                if not synced:
                    self.set_filament_pos_state(FILAMENT_POS_HOMED_EXTRUDER)
                    self.drive().set_filament_position(-(u.toolhead_wrapper.p.toolhead_extruder_to_nozzle))
                else:
                    overshoot += u.p.toolhead_unload_safety_margin + beyond_gears

                # -------------------------------------------------------------------------------
                # If possible validate we are free of the extruder
                # -------------------------------------------------------------------------------
                if validate and not extruder_only and self.gate_selected != TOOL_GATE_BYPASS:

                    if self.sensor_manager.has_sensor(SENSOR_PROPORTIONAL):
                        # Use proportional sync-feedback buffer movement to validate success
                        if not self._validate_extruder_unload_proportional():
                            self._unload_test_failed(
                                "Proportional unload validation suggests the extruder is still gripping the filament",
                                hint=f"Free filament from {self.gate_name()} stuck in the extruder (check the tip or cut), " + HINT_RELOAD,
                                warned=True
                            )

                    elif (
                        self.can_use_encoder() and length > u.p.encoder_move_step_size
                        # Unsynced, the margin moves no filament. A covered sensor already accounts for grip above.
                        and (synced or covered or gripped_distance > self.encoder().movement_min())
                    ):
                        self.log_debug("Total measured movement: %.1fmm, total delta: %.1fmm" % (measured, delta))
                        msg = None
                        if measured < self.encoder().movement_min():
                            msg = "any"
                        elif synced and delta > length * (u.p.toolhead_move_error_tolerance / 100.):
                            msg = "sufficient"
                        if msg:
                            self._unload_test_failed(
                                f"Encoder not sensing {msg} movement during final extruder retraction move\n"
                                "Concluding filament either stuck in the extruder, tip forming erroneously completely "
                                "ejected filament or filament was not fully loaded",
                                hint=f"Check filament from {self.gate_name()} isn't stuck in the extruder, " + HINT_RELOAD
                            )

                # Finalize position and adjust for overshoot
                if overshoot > 0:
                    self.set_filament_pos_state(FILAMENT_POS_END_BOWDEN)
                self.drive().set_filament_position(-(u.toolhead_wrapper.p.toolhead_extruder_to_nozzle + overshoot))

            self._random_failure() # Testing
            self.movequeue_wait()
            self.log_debug("Filament should be out of extruder")

            self.log_trace_exit(
                f"_unload_extruder() => (synced={synced}, overshoot={overshoot}, "
                f"entry_datum_established={entry_datum_established})"
            )
            return synced, overshoot, entry_datum_established


    def _unload_test_failed(self, msg, hint=None, warned=False):
        """
        Act on a failed extruder unload test according to 'toolhead_unload_test'

        Args:
            msg: Description of the failure.
            hint: Recovery hint attached to the error when pausing.
            warned: Whether the validation already logged its own warning.
        """
        if self.p.toolhead_unload_test == TOOLHEAD_UNLOAD_TEST_PAUSE:
            raise MmuError(msg, hint=hint)
        if not warned:
            self.log_warning(f"Warning: {msg}\nWill attempt to continue...")


    def _check_unload_homing_distance(self, sensor, actual, expected, cut_fragment, buffer_slack=0.):
        """
        Compare the distance reverse homing took to clear a toolhead sensor with the distance expected
        from the tip forming/cutting park position. Moving much further suggests the tip was not cut
        (filament longer by the cut fragment) or the extruder slipped during tip forming

        Args:
            sensor: Name of the sensor homed off, for messages.
            actual: Distance moved before the sensor cleared (mm).
            expected: Distance from the filament end to the sensor based on park position (mm).
            cut_fragment: Length cut off by tip cutting, 0 if the tip was formed rather than cut (mm).
            buffer_slack: Sync-feedback buffer travel that can absorb part of the move (mm).
        """
        u = self.mmu_unit()
        overrun = actual - expected

        if cut_fragment > 0:
            # Uncut filament is longer by the fragment, so split the difference
            threshold = cut_fragment / 2.
            if cut_fragment < UNLOAD_MIN_CUT_FRAGMENT or threshold <= buffer_slack:
                self.log_debug(
                    f"Unload homing took {actual:.1f}mm to clear {sensor} sensor (expected {expected:.1f}mm). "
                    f"Not checked because cut fragment of {cut_fragment:.1f}mm is too small to detect"
                    f"{' with sync-feedback buffer travel of %.1fmm' % buffer_slack if buffer_slack else ''}"
                )
                return
        else:
            threshold = u.p.toolhead_unload_safety_margin + buffer_slack

        self.log_debug(
            f"Unload homing took {actual:.1f}mm to clear {sensor} sensor (expected {expected:.1f}mm, "
            f"overrun {overrun:.1f}mm, threshold {threshold:.1f}mm)"
        )
        if self.p.toolhead_unload_test == TOOLHEAD_UNLOAD_TEST_DEFAULT or overrun <= threshold:
            return

        cause = (
            f"The tip may not have been cut (cut fragment is {cut_fragment:.1f}mm)"
            if cut_fragment > 0 else
            "The extruder may have slipped during tip forming"
        )
        self._unload_test_failed(
            f"Filament took {actual:.1f}mm to clear the {sensor} sensor, expected about {expected:.1f}mm. {cause}",
            hint=("Check the cutter and for lost toolhead steps, " if cut_fragment > 0 else
                  "Check the toolhead dimensions and tip forming, ") + HINT_RELOAD
        )


# PAUL
# IGIANNAKAS: this seems to be problematic ... the extruder could pick up the filament again!
# IGIANNAKAS: if probe distance > unload safety then it probably will and springiness in the filament
# IGIANNAKAS: could cause it to catch.
# IGIANNAKAS: why not just move extruder in retract direction, if proportional indicates further compression,
# IGIANNAKAS: then the filament is still trapped. If no change (or more tension) filament is confirmed out
# IGIANNAKAS: That said, why not change unload_extruder() so that the 'toolhead_unload_safety_margin'
# IGIANNAKAS: move is done JUST with extruder stepper... that guarantee's removal and doesn't complicate with
# IGIANNAKAS: overshoot into bowden?!
    def _validate_extruder_unload_proportional(self):
        """
        Use proportional sync-feedback buffer to validate filament is out of the extruder
        Verify the extruder released filament: spin it forward and confirm the proportional sensor doesn't
        shift toward compression (a shift means the extruder is still gripping).

        Return:
          bool Validation success
        """
        return True # Temp until logic confirmed
        u = self.mmu_unit()

        prop = self.sensor_manager.get_sensor_obj(SENSOR_PROPORTIONAL)
        probe_distance = u.buffer.buffer_maxrange

        pre_spin = prop.get_status(0).get('value', 0.)
        self.log_info(
            f"Proportional unload validation: sensor={pre_spin:.3f}, "
            f"spinning extruder forward {probe_distance:.1f}mm "
            f"to verify filament released..."
        )

        self.move_filament(
            "Proportional unload validation: extruder forward spin",
            probe_distance,
            speed=self.p.extruder_load_speed,
            motor="extruder",
            wait=True,
        )
        self.movequeue_dwell(0.2) # Let ADC sensor catch up
        self.movequeue_wait()
        post_spin = prop.get_status(0).get('value', 0.)

        shift = post_spin - pre_spin # Positive => toward compression
        self.log_info(
            f"Proportional unload validation: "
            f"pre={pre_spin:.3f}, post={post_spin:.3f}, shift={shift:.3f}"
        )

        if shift > 0.1:
            self.log_warning(
                f"Warning: Proportional unload validation - extruder may still "
                f"be gripping filament (sensor shifted {shift:.3f} toward "
                f"compression)\n"
                f"Will attempt to continue..."
            )
            return False

        self.log_info("Proportional unload validation: confirmed - extruder released filament")
        return True


# -----------------------------------------------------------------------------------------------------------
# LOAD SEQUENCE
# -----------------------------------------------------------------------------------------------------------

    def load_sequence(self, bowden_move=None, skip_extruder=False, purge=None, extruder_only=False):
        """
        Execute the complete filament load sequence for the current gate and tool.

        Args:
            bowden_move: Requested bowden travel for the sequence. When omitted, the full calibrated length is used.
            skip_extruder: Whether to stop after the bowden stage and skip the final extruder load.
            purge: Purge mode selection used after loading completes.
            extruder_only: Whether only the extruder path should be moved without normal MMU synchronization.

        Returns:
            None. Performs the load workflow, updates state and telemetry, or raises MmuError on failure.
        """
        with self.wrap_suspend_toolhead_events():
            with self._wrap_residual_heating(purge if not skip_extruder else PURGE_NONE):
                self._load_sequence(bowden_move, skip_extruder, purge, extruder_only)


    def _load_sequence(self, bowden_move, skip_extruder, purge, extruder_only):
        u = self.mmu_unit()
        self.movequeue_wait()
        u.calibrator.restore_gear_rd()

        self.log_trace_entry(
            f"load_sequence(bowden_move={bowden_move}, "
            f"skip_extruder={skip_extruder}, "
            f"purge={purge}, "
            f"extruder_only={extruder_only})"
        )

        bowden_length = u.calibrator.get_bowden_length() # -1 if not calibrated yet
        calibrated = (bowden_length >= 0)
        initial_calibration = not calibrated and not extruder_only

        # Default bowden move if not specified is full length
        if bowden_move is None:
            bowden_move = bowden_length

        if calibrated and bowden_move > bowden_length:
            bowden_move = bowden_length
            self.log_warning(
                f"Warning: Restricting bowden load length to calibrated value of {bowden_length:.1f}mm"
            )

        # Convenience flags
        full = (bowden_move == bowden_length)
        macros_and_track = not extruder_only and full

        if not skip_extruder:
            u.extruder_wrapper.load_purged = False
        self.set_filament_direction(DIRECTION_LOAD)
        self.initialize_filament_position(dwell=None) # Reset measurement to 0
        self._reset_step_unload_handoff()
        td1_token = None
        td1_mgr = self.mmu_unit().td1_manager if self.gate_selected >= 0 else None
        if td1_mgr is not None and not extruder_only and full and not skip_extruder:
            td1_token = td1_mgr.begin_load(self.gate_selected)
        td1_success = False

        try:
            must_home = False
            if not extruder_only:
                current_action = self._set_action(ACTION_LOADING)
                if full:
                    must_home = self._must_home_to_extruder() or initial_calibration
                else:
                    skip_extruder = True

            if macros_and_track:
                self._track_time_start('load')

                # Run PRE_LOAD sequence macro
                with self._wrap_track_time('pre_load'):
                    if self.p.pre_load_macro:
                        # Ensure expected sync/grip state before macro
                        self.reset_sync_gear_to_extruder(False if extruder_only else None, force_grip=True)
                    self.wrap_gcode_command(self.p.pre_load_macro, exception=True, wait=True)

            # Name the gate, like preload, unload and eject do. Not for an extruder-only
            # load (no gate involved) nor for bypass/unknown, where there is no gate to name.
            self.log_info("Loading %s..." % (
                "extruder" if extruder_only
                else "gate %d" % self.gate_selected if self.gate_selected >= 0
                else "filament"))
            if not extruder_only:
                self._display_visual_state()

            start_overshoot = 0.     # How far we overshoot the gate homing point (encoder based homing)
            start_filament_pos = self.filament_pos

            # Note: Conditionals deliberately coded this way to match macro alternative
            if self.p.gcode_load_sequence and not initial_calibration:
                self.log_debug("Calling external user defined loading sequence macro")
                self.wrap_gcode_command(
                    f"{self.p.load_sequence_macro} "
                    f"FILAMENT_POS={start_filament_pos} "
                    f"LENGTH={bowden_move:.1f} "
                    f"FULL={int(full)} "
                    f"HOME_EXTRUDER={int(must_home)} "
                    f"SKIP_EXTRUDER={int(skip_extruder)} "
                    f"EXTRUDER_ONLY={int(extruder_only)}",
                    exception=True,
                )

            elif extruder_only:
                if start_filament_pos < FILAMENT_POS_EXTRUDER_ENTRY:
                    self._load_extruder(extruder_only=True)
                else:
                    raise MmuError(
                        f"Cannot load extruder because filament already in extruder "
                        f"(state: {start_filament_pos}). Unload first"
                    )

            elif start_filament_pos >= FILAMENT_POS_EXTRUDER_ENTRY:
                raise MmuError(
                    f"Cannot load extruder because filament already in extruder "
                    f"(state: {start_filament_pos}). Unload first"
                )

            else:
                if start_filament_pos <= FILAMENT_POS_UNLOADED:
                    start_overshoot = self._load_gate()

                if initial_calibration:
                    if u.p.extruder_homing_endstop == SENSOR_EXTRUDER_NONE:
                        raise MmuError(
                            f"Auto calibration is not possible with "
                            f"'extruder_homing_endstop: {SENSOR_EXTRUDER_NONE}'"
                        )

                    self.log_warning(
                        f"Auto calibrating bowden length on gate {self.gate_selected} "
                        f"using {self._gate_homing_string()} as gate reference point"
                    )

                    if self.sensor_manager.check_sensor(u.p.extruder_homing_endstop):
                        raise MmuError(
                            f"The {u.p.extruder_homing_endstop} sensor triggered before homing. "
                            "Check filament and sensor operation"
                        )

                    # Slow homing move for the max permissible distance
                    homing_max = u.p.bowden_homing_max
                    homing_movement = self._home_to_extruder(homing_max)
                    if homing_movement is None:
                        raise MmuError(
                            "Failed to auto calibrate bowden because unable to home to extruder "
                            f"after moving {homing_max:.1f}mm\n"
                            "If you have a very long bowden you may need to increase "
                            "'bowden_homing_max'"
                        )

                    calibrated_bowden_length = start_overshoot + homing_movement

                    if not skip_extruder:
                        self._load_extruder()

                    # Notify calibration manager
                    u.calibrator.update_bowden_length(calibrated_bowden_length)

                else:

                    # Normal load (not initial_calibration) ---------------------
                    bowden_travel = 0.
                    extruder_homing_buffer = 0.
                    bowden_move_ratio = None

                    if u.require_bowden_move and start_filament_pos < FILAMENT_POS_END_BOWDEN:
                        # Homing buffer is the shortfall in desired bowden move
                        bowden_move_ratio, extruder_homing_buffer = self._load_bowden(bowden_move, start_pos=start_overshoot)
                        bowden_travel = bowden_move - extruder_homing_buffer

                    if start_filament_pos < FILAMENT_POS_HOMED_EXTRUDER:
                        if must_home:
                            homing_movement = self._home_to_extruder(extruder_homing_buffer)
                            bowden_travel += homing_movement
                            extruder_homing_buffer = 0. # Don't reuse

                        elif self.sensor_manager.has_sensor(SENSOR_TOOLHEAD):
                            pass # _load_extruder() will consume the homing buffer in next step

                        else:
                            # We are not homing so will just complete the bowden move with a slower (after movement)
                            speed = u.p.gear_short_move_speed
                            accel = u.p.gear_short_move_accel
                            self.move_filament("Slow move to extruder entrance", extruder_homing_buffer, motor="gear", speed=speed, accel=accel)
                            bowden_travel += extruder_homing_buffer
                            extruder_homing_buffer = 0. # Don't reuse

                    if not skip_extruder:
                        bowden_extra = self._load_extruder(extra_homing=extruder_homing_buffer)
                        if bowden_extra is not None:
                            # This means we employed homing to the toolhead sensor so adjust effective bowden move
                            bowden_travel += bowden_extra

                    # Notify calibration manager
                    if full and not skip_extruder:
                        u.calibrator.note_load_telemetry(self.gate_selected, bowden_move, bowden_travel, bowden_move_ratio)

            self.movequeue_wait()

            # The filament that ran out has been replaced: what was recorded of it must not steer this one's unload,
            # including when the purge or post-load macro that follows fails
            if not skip_extruder and self.filament_pos == FILAMENT_POS_LOADED:
                self.runout_filament_replaced()

            msg = "Load of %.1fmm filament successful" % self.drive().get_filament_position()
            if self.can_use_encoder():
                final_encoder_pos = self.get_encoder_distance(dwell=None)
                not_seen = self.get_encoder_dead_space(park=u.p.gate_parking_distance)
                msg += " {1}(adjusted encoder: %.1fmm){0}" % (final_encoder_pos + not_seen)
            self.log_info(msg, color=True)

            # Activate loaded spool in Spoolman. The bypass has no gate-map row (and would
            # negative-index gate_spool_id) - it consumes any pending shared-NFC result instead
            if self.gate_selected == TOOL_GATE_BYPASS:
                self._check_pending_bypass()
            elif self.gate_selected >= 0:
                self._spoolman_activate_spool(self.gate_spool_id[self.gate_selected])
                self._refresh_spool_weight(self.gate_selected)

            # Deal with purging
            if purge == PURGE_SLICER and not skip_extruder:
                self.log_debug("Purging expected to be performed by slicer")

            elif purge == PURGE_STANDALONE and not skip_extruder:
                with self._wrap_track_time('purge'):
                    self.purge_standalone()

            if macros_and_track:
                # Run POST_LOAD sequence macro
                with self._wrap_track_time('post_load'):
                    if self.p.post_load_macro:
                        # Ensure expected sync/grip state before macro
                        self.reset_sync_gear_to_extruder(False if extruder_only else None, force_grip=True)

                        if self.has_blobifier: # Legacy blobifer integration. purge_macro now preferred
                            with self.wrap_action(ACTION_PURGING):
                                self.wrap_gcode_command(self.p.post_load_macro, exception=True, wait=True)
                        else:
                            self.wrap_gcode_command(self.p.post_load_macro, exception=True, wait=True)

            # Outside a print the load ends retracted to reduce ooze
            if not skip_extruder and not self._in_print():
                self._retract_after_standalone_load()

            # After purging, including any purge in the post-load macro
            if not skip_extruder:
                filament = self.active_filament
                u.extruder_wrapper.set_filament_material(filament.get('material', ''))
                u.extruder_wrapper.set_filament_color(filament.get('color', ''))
                u.extruder_wrapper.load_purged = True
                self._end_residual_heating()

            td1_success = True

        except MmuError as ee:
            self._track_gate_statistics('load_failures', self.gate_selected)
            raise ee.with_message("Load sequence failed because:\n%s" % (str(ee))) from ee

        finally:
            if td1_mgr is not None:
                td1_mgr.end_load(td1_token, td1_success)
            self._track_gate_statistics('loads', self.gate_selected)

            if not extruder_only:
                self._set_action(current_action)

            if macros_and_track:
                self._track_time_end('load')

        self.log_trace_exit("load_sequence() => None")


# -----------------------------------------------------------------------------------------------------------
# UNLOAD SEQUENCE
# -----------------------------------------------------------------------------------------------------------

    def _reset_step_unload_handoff(self):
        """
        Forget the offsets the unload step commands hand to each other, so a later step never
        applies one left over from an earlier or aborted unload.
        """
        self.step_unload_overshoot = 0.
        self.step_unload_homing_buffer = 0.


    def _refresh_spool_weight(self, gate):
        """
        Re-fetch the loaded spool from Spoolman so its remaining weight reflects filament used
        since it was last loaded, ready for its next unload. Only needed when espooler power is
        scaled by spool weight. The update arrives asynchronously, after the current toolchange.
        """
        if (
            self.p.spoolman_support != SPOOLMAN_OFF
            and gate >= 0 and self.gate_spool_id[gate] > 0
            and self.has_espooler(gate)
            and self.mmu_unit(gate).p.espooler_full_spool_power < 100
        ):
            self._spoolman_update_filaments([(gate, self.gate_spool_id[gate])])


    def unload_sequence(self, bowden_move=None, check_state=False, form_tip=None, extruder_only=False):
        """
        Execute the complete filament unload sequence for the current gate and tool.

        Args:
            bowden_move: Requested bowden travel for the sequence. When omitted, the full calibrated length is used.
            check_state: Whether to recover and normalize filament state before unloading.
            form_tip: Tip-forming mode override. When omitted, standalone tip forming is used.
            extruder_only: Whether only the extruder path should be moved without normal MMU synchronization.

        Returns:
            None. Performs the unload workflow, updates state and telemetry, or raises MmuError on failure.
        """
        with self.wrap_suspend_toolhead_events():
            self._unload_sequence(bowden_move, check_state, form_tip, extruder_only)


    def _unload_sequence(self, bowden_move, check_state, form_tip, extruder_only):
        u = self.mmu_unit()
        self.movequeue_wait()
        u.calibrator.restore_gear_rd()

        self.log_trace_entry(
            f"unload_sequence(bowden_move={bowden_move}, "
            f"check_state={check_state}, "
            f"form_tip={form_tip}, "
            f"extruder_only={extruder_only})"
        )

        bowden_length = u.calibrator.get_bowden_length() # -1 if not calibrated yet
        calibrated = (bowden_length >= 0)
        if not calibrated:
            bowden_length = u.p.bowden_homing_max # Special case - if not calibrated then apply the max possible bowden length

        # Default bowden move if not specified is full length
        if bowden_move is None:
            bowden_move = bowden_length

        if calibrated and bowden_move > bowden_length:
            bowden_move = bowden_length
            self.log_warning(
                f"Warning: Restricting bowden unload length to calibrated value of {bowden_length:.1f}mm"
            )

        # Convenience flags
        full = (bowden_move == bowden_length)
        macros_and_track = not extruder_only and full
        runout = self.is_handling_runout

        self.set_filament_direction(DIRECTION_UNLOAD)

        if check_state or self.filament_pos == FILAMENT_POS_UNKNOWN:
            # Let's determine where filament is and reset state before continuing
            self.recover_filament_pos(message=True)

        self.initialize_filament_position(dwell=None)

        if self.filament_pos == FILAMENT_POS_UNLOADED:
            self.log_debug("Filament already ejected")
            return

        try:
            if not extruder_only:
                current_action = self._set_action(ACTION_UNLOADING)

            # Deactivate spool immediately before tip forming/cutting
            # Tip forming/cutting macros use the extruder to execute, hence
            # any retraction / de retraction moves are accounted in Spoolman.
            # By de-activating early, the retraction performed from the macro
            # is deliberately not accounted in spoolman
            self._spoolman_activate_spool(0)

            if macros_and_track:
                self._track_time_start('unload')

                # Run PRE_UNLOAD sequence macro
                with self._wrap_track_time('pre_unload'):
                    if self.p.pre_unload_macro:
                        # Ensure expected sync/grip state before macro
                        self.reset_sync_gear_to_extruder(False if extruder_only else None, force_grip=True)
                        self.wrap_gcode_command(self.p.pre_unload_macro, exception=True, wait=True)

            # Name the gate, like preload and eject do. Not for an extruder-only unload
            # (no gate involved) nor for bypass/unknown, where selected_gate_string() has
            # nothing useful to say.
            self.log_info("Unloading %s..." % (
                "extruder" if extruder_only
                else "gate %d" % self.gate_selected if self.gate_selected >= 0
                else "filament"))
            if not extruder_only:
                self._display_visual_state()

            # Tip forming ---------------------------------
            synced_extruder_unload = False
            park_pos = 0.
            cut_fragment = 0.
            do_form_tip = form_tip if form_tip is not None else FORM_TIP_STANDALONE # Default to standalone

            # The built-in tip stands in for any macro, or for none, when a runout has left the filament end
            # past the MMU gear: the extruder must then push it back, so it must not be shortened
            gear_lost = self.is_handling_runout and self.runout_note_filament_end()
            if self.runout_swapping and self.runout_at_toolhead:
                # Only the automatic swap is stopped: an unload asked for by hand goes ahead
                raise MmuError(
                    "The filament end has passed: %s\nIt is too far from the MMU to be recovered, so the EndlessSpool swap "
                    "was stopped. Manual intervention is required" % ", ".join(self.runout_at_toolhead),
                    hint="Find where the filament ended or broke before the extruder, clear it, " + HINT_RELOAD
                )
            if do_form_tip == FORM_TIP_STANDALONE and not gear_lost and not self._macro_name(self.p.form_tip_macro):
                self.log_debug("Tip forming skipped because no 'form_tip_macro' is configured")
                do_form_tip = FORM_TIP_NONE

            if do_form_tip == FORM_TIP_SLICER:
                # Slicer was responsible for the tip, but the user must set the slicer_tip_park_pos
                park_pos = self.p.slicer_tip_park_pos
                self.drive().set_filament_position(-park_pos)
                if park_pos == 0.:
                    self.log_error("Tip forming performed by slicer but 'slicer_tip_park_pos' not set")
                else:
                    self.log_debug("Tip forming performed by slicer, park_pos set to %.1fmm" % park_pos)
                self._record_residual_filament()

            elif do_form_tip == FORM_TIP_STANDALONE and (self.filament_pos >= FILAMENT_POS_IN_EXTRUDER or runout):

                with self._wrap_track_time('form_tip'):
                    if gear_lost and self._macro_name(self.p.form_tip_macro):
                        self.log_warning(
                            "Warning: Runout left the filament end past the MMU gear. Using the built-in tip forming "
                            "in place of '%s' because the extruder must push the filament back to the MMU"
                            % self._macro_name(self.p.form_tip_macro))
                    if gear_lost:
                        # Extruder only, to give the filament the best chance to reach the gear
                        detected, cut_fragment = self.form_tip_standalone(extruder_only=True, builtin=True)
                    else:
                        detected, cut_fragment = self.form_tip_standalone(extruder_only=extruder_only)
                    park_pos = -self.drive().get_filament_position()

                    # If handling runout warn if we don't see any filament near the gate
                    if runout and (
                        self.sensor_manager.check_any_sensors_before(FILAMENT_POS_HOMED_GATE, self.gate_selected) is False or
                        (self.has_encoder() and self.get_encoder_distance() == 0)
                    ):
                        self.log_warning("Warning: Filament not seen near gate after tip forming move. Unload may not be possible")

                    # Run POST_FORM_TIP sequence macro
                    if self.p.post_form_tip_macro:
                        # Restore the expected sync state now before running this macro
                        self.reset_sync_gear_to_extruder(False if extruder_only else None, force_grip=True)
                        self.wrap_gcode_command(self.p.post_form_tip_macro, exception=True, wait=True)

            # Note: Conditionals deliberately coded this way to match macro alternative
            start_filament_pos = self.filament_pos
            unload_to_buffer = (
                u.require_bowden_move
                and start_filament_pos >= FILAMENT_POS_END_BOWDEN
                and not extruder_only
            )

            # A cut before the extruder leaves the filament end already past the extruder gears
            tetn = u.toolhead_wrapper.p.toolhead_extruder_to_nozzle
            cut_overshoot = park_pos - tetn if start_filament_pos == FILAMENT_POS_END_BOWDEN and park_pos > tetn else 0.

            if self.p.gcode_unload_sequence and calibrated:
                self.log_debug("Calling external user defined unloading sequence macro")
                self.unload_cut_fragment = cut_fragment
                self._reset_step_unload_handoff()
                self.step_unload_overshoot = cut_overshoot
                try:
                    self.wrap_gcode_command(
                        "%s FILAMENT_POS=%d LENGTH=%.1f EXTRUDER_ONLY=%d PARK_POS=%.1f CUT_FRAGMENT=%.2f" % (
                            self.p.unload_sequence_macro,
                            start_filament_pos,
                            bowden_move,
                            extruder_only,
                            park_pos,
                            cut_fragment
                        ),
                        exception=True
                    )
                finally:
                    self.unload_cut_fragment = 0.
                    self._reset_step_unload_handoff()

            elif extruder_only:
                if start_filament_pos >= FILAMENT_POS_EXTRUDER_ENTRY:
                    synced_extruder_unload,_,_ = self._unload_extruder(
                        extruder_only=True, validate=do_form_tip == FORM_TIP_STANDALONE, cut_fragment=cut_fragment
                    )
                elif cut_overshoot > 0:
                    self.log_info("Filament was cut before the extruder. Remove the free filament end by hand")
                else:
                    raise MmuError("Cannot unload extruder because filament not detected in extruder! (state: %s)" % start_filament_pos)

            elif start_filament_pos == FILAMENT_POS_UNLOADED:
                raise MmuError("Cannot unload because already unloaded!")

            else:
                ext_unload_overshoot = cut_overshoot
                extruder_entry_datum_established = False
                if start_filament_pos >= FILAMENT_POS_EXTRUDER_ENTRY:
                    # Exit extruder, fast unload of bowden, then slow unload to gate
                    (
                        synced_extruder_unload,
                        ext_unload_overshoot,
                        extruder_entry_datum_established,
                    ) = self._unload_extruder(
                        validate=do_form_tip == FORM_TIP_STANDALONE,
                        cut_fragment=cut_fragment
                    )

                if (
                    (start_filament_pos >= FILAMENT_POS_END_BOWDEN and calibrated) or
                    (start_filament_pos >= FILAMENT_POS_HOMED_GATE and not full)
                ):
                    if u.require_bowden_move:
                        # Fast unload of bowden, then unload gate
                        bowden_move_ratio, gate_homing_buffer = self._unload_bowden(bowden_move, ext_unload_overshoot)
                        homing_movement = self._unload_gate(gate_homing_buffer)
                        bowden_travel = bowden_move - gate_homing_buffer - homing_movement
                    else:
                        # No Bowden stage exists. If unloading the extruder just
                        # reverse-homed off the same sensor used as the gate datum,
                        # that release point is already the parking reference and a
                        # second zero-distance home would only publish a false state.
                        bowden_move_ratio = None
                        gate_homing_buffer = 0.
                        if (
                            extruder_entry_datum_established
                            and self.filament_pos == FILAMENT_POS_HOMED_ENTRY
                            and u.p.gate_homing_endstop == SENSOR_EXTRUDER_ENTRY
                        ):
                            homing_movement = self._park_at_gate(self._gate_profile())
                        else:
                            homing_movement = self._unload_gate()
                        bowden_travel = 0.

                    # Notify autotune manager
                    if full:
                        u.calibrator.note_unload_telemetry(self.gate_selected, bowden_move, bowden_travel, bowden_move_ratio)

                elif start_filament_pos >= FILAMENT_POS_HOMED_GATE:
                    # We have to do slow unload because we don't know exactly where we are
                    self._unload_gate(bowden_move)

            # Set future "from buffer" flag (also used for faster loading speed)
            if unload_to_buffer and self.gate_status[self.gate_selected] != GATE_EMPTY:
                self.gate_maps.set_gate_status(self.gate_selected, GATE_AVAILABLE_FROM_BUFFER)

            # If runout then over unload to prevent accidental reload
            if runout:
                self._eject_from_gate()

             # Encoder based validation test
             # Currently disabled because it results in servo "flutter" that users don't like
             #if self.can_use_encoder():
             #    movement = self.selector().filament_release(measure=True)
             #    if movement > self.encoder().movement_min():
             #        self.set_filament_pos_state(self.FILAMENT_POS_UNKNOWN)
             #        self.log_trace("Encoder moved %.1fmm when filament was released!" % movement)
             #        raise MmuError("Encoder sensed movement when the servo was released\nConcluding filament is stuck somewhere")

            self.movequeue_wait()
            msg = "Unload of %.1fmm filament successful" % self.drive().get_filament_position()
            if self.can_use_encoder():
                final_encoder_pos = self.get_encoder_distance(dwell=None)
                not_seen = self.get_encoder_dead_space(park=u.p.gate_parking_distance) + (u.p.toolhead_unload_safety_margin if not synced_extruder_unload else 0.)
                msg += " {1}(adjusted encoder: %.1fmm){0}" % (final_encoder_pos + not_seen)
            self.log_info(msg, color=True)

            # The bypass filament has gone (real gates keep theirs in the gate map)
            if self.gate_selected == TOOL_GATE_BYPASS and self.bypass_filament:
                self.set_bypass_filament({})

            if macros_and_track:
                # Run POST_UNLOAD sequence macro
                with self._wrap_track_time('post_unload'):
                    if self.p.post_unload_macro:
                        # Ensure expected sync/grip state before macro
                        self.reset_sync_gear_to_extruder(False, force_grip=True)

                        if self.has_mmu_cutter:
                            with self.wrap_action(ACTION_CUTTING_FILAMENT):
                                self.wrap_gcode_command(self.p.post_unload_macro, exception=True, wait=True)
                        else:
                            self.wrap_gcode_command(self.p.post_unload_macro, exception=True, wait=True)

        except MmuError as ee:
            self._track_gate_statistics('unload_failures', self.gate_selected)
            raise ee.with_message("Unload sequence failed because:\n%s" % (str(ee))) from ee

        finally:
            self._track_gate_statistics('unloads', self.gate_selected)

            if not extruder_only:
                self._set_action(current_action)

            if macros_and_track:
                self._track_time_end('unload')

        self.log_trace_exit("unload_sequence() => None")


# -----------------------------------------------------------------------------------------------------------
# TIP FORMING AND PURGING
# -----------------------------------------------------------------------------------------------------------

    def form_tip_standalone(self, extruder_only=False, builtin=False):
        """
        Form tip prior to extraction from the extruder. This can take the form of shaping the filament or could simply
        activate a filament cutting mechanism. Sets filament position based on park pos

        Args:
            extruder_only: Whether only the extruder path should be moved without normal MMU synchronization.
            builtin: Form the built-in tip in place of running 'form_tip_macro'. It never cuts.

        Returns:
            tuple[bool, float]: Detected, Cut fragment
              Detected: True when filament is believed to remain detected after tip forming; otherwise False.
              Cut fragment: Length cut off and left in the toolhead when the macro reported a cut; otherwise 0.
        """
        u = self.mmu_unit()
        self.log_trace_entry(f"form_tip_standalone(extruder_only={extruder_only})")

        self.movequeue_wait()

        # Pre check to validate the presence of filament in the extruder and case where we don't need to form tip
        filament_initially_present = self.sensor_manager.check_sensor(SENSOR_TOOLHEAD)
        if filament_initially_present is False:
            self.log_debug("Tip forming skipped because no filament was detected")

            if self.filament_pos == FILAMENT_POS_LOADED:
                self.set_filament_pos_state(FILAMENT_POS_EXTRUDER_ENTRY)
            else:
                self.set_filament_pos_state(FILAMENT_POS_IN_BOWDEN)

            self.drive().set_filament_position(-u.toolhead_wrapper.p.toolhead_extruder_to_nozzle)
            return False, 0.

        if not builtin:
            macro_name = self._macro_name(self.p.form_tip_macro)
            gcode_macro = self.printer.lookup_object("gcode_macro %s" % macro_name, None)
            if gcode_macro is None:
                raise MmuError("Filament tip forming macro '%s' not found" % self.p.form_tip_macro)

        cutting = self.has_toolhead_cutter and not builtin
        with self.wrap_action(ACTION_CUTTING_TIP if cutting else ACTION_FORMING_TIP):
            self._ensure_safe_extruder_temperature(wait=True)
            # A cut before the extruder relies on the gear following the extruder's retract and pushback
            before_extruder = cutting and self.cutter_before_extruder()
            sync_intention = False if extruder_only else (True if before_extruder else u.p.sync_form_tip)
            sync = self.reset_sync_gear_to_extruder(sync_intention, force_grip=True)

            # Perform the tip forming move and establish park_pos
            initial_encoder_position = self.get_encoder_distance()
            pushback = self.cut_pushback_length(live=True) if cutting and self.cut_tip_vars() is not None else None
            with self.wrap_extruder_progress(self.formed_tip_from_gears()):
                park_pos, remaining, reported = self._do_form_tip(builtin=builtin)
            measured = self.get_encoder_distance(dwell=None) - initial_encoder_position

            # Encoder based validation test
            detected = True # Start with assumption that filament was present
            # Not after a runout that left the end past the gear: it may be past the encoder too, which then can't move
            if self.can_use_encoder() and not reported and not self.runout_gear_lost_filament():
                # Logic to try to validate success and update presence of filament based on movement
                if filament_initially_present is True:
                    # With encoder we might be able to check for clog now
                    if not measured > self.encoder().movement_min():
                        raise MmuError(
                            "No encoder movement: Concluding filament is stuck in extruder",
                            hint=f"Check for a clogged nozzle or filament from {self.gate_name()} stuck in the extruder, " + HINT_RELOAD
                        )
                else:
                    # Couldn't determine if we initially had filament at start (lack of sensors)
                    if not measured > self.encoder().movement_min():
                        # No movement. We can be confident we are/were empty
                        detected = False
                    elif sync:
                        # A further test is needed to see if the filament is actually in the extruder
                        probe_detected, moved = self.test_filament_still_in_extruder_by_retracting()
                        # None means the probe was unavailable, not that filament was absent
                        if probe_detected is not None:
                            detected = probe_detected
                        park_pos += moved

            self.drive().set_filament_position(-park_pos)
            self.set_encoder_distance(initial_encoder_position + park_pos)

            if before_extruder and reported:
                # The pushback returned the filament end to the blade, before the extruder
                self._verify_cut_before_extruder(park_pos, extruder_only=extruder_only)
            elif detected or extruder_only:
                # Definitely in extruder
                self.set_filament_pos_state(FILAMENT_POS_IN_EXTRUDER)
                self.hold_extruder_progress(u.toolhead_wrapper.p.toolhead_extruder_to_nozzle - park_pos)
            else:
                # No detection. Best to assume we are somewhere in bowden for defensive unload
                self.set_filament_pos_state(FILAMENT_POS_IN_BOWDEN)

            # Update filament model in extruder, only once a cut before the extruder is verified
            color = self.active_filament.get('color', '')
            position = self.cut_fragment_position(park_pos, pushback, extruder_only) if reported else None
            u.extruder_wrapper.set_filament_cut_fragment(remaining, color, position=position)
            self._record_residual_filament()

            cut_fragment = remaining if reported else 0.
            self.log_trace_exit(f"form_tip_standalone() => (detected={detected}, cut_fragment={cut_fragment})")
            return detected, cut_fragment


    def _verify_cut_before_extruder(self, park_pos, extruder_only=False):
        """
        Check that a cut before the extruder severed the filament. A missed cut leaves it continuous and gripped by
        the extruder, so the extruder entry sensor stays covered or a gear-only pull can't move it. On success the
        filament end is left out of the extruder, else MmuError is raised with it still in the extruder

        Args:
            park_pos: Distance of the upstream filament end from the nozzle reported by the cut.
            extruder_only: The gear may not move, so only a check that needs no move is possible.
        """
        u = self.mmu_unit()
        tw = u.toolhead_wrapper.p
        entry_pos = tw.toolhead_extruder_to_nozzle + tw.toolhead_entry_to_extruder
        sm = self.sensor_manager
        method = None
        cut = True
        homed_entry = False

        def lock_extruder():
            stepper_enable = self.printer.lookup_object('stepper_enable')
            extruder_stepper = self.toolhead.get_extruder().extruder_stepper.stepper
            stepper_enable.lookup_enable(extruder_stepper.get_name()).motor_enable(self.toolhead.get_last_move_time())

        if sm.has_sensor(SENSOR_EXTRUDER_ENTRY) and park_pos >= entry_pos:
            # Blade before the entry sensor so the sensor must already be clear
            method = "extruder sensor"
            cut = not sm.check_sensor(SENSOR_EXTRUDER_ENTRY)

        elif extruder_only:
            pass # The gear may not move, so no other check is possible

        elif sm.check_sensor(SENSOR_EXTRUDER_ENTRY):
            # Blade between the entry sensor and the gears so the filament end must pull clear of the sensor
            method = "extruder sensor"
            lock_extruder()
            hlength = entry_pos - park_pos + u.p.toolhead_unload_safety_margin
            _, homed_entry, _, _ = self.move_filament(
                "Verifying cut off extruder sensor",
                -hlength,
                motor="gear",
                homing_move=-1,
                endstop_name=SENSOR_EXTRUDER_ENTRY,
            )
            cut = homed_entry

        elif self.can_use_encoder():
            method = "encoder"
            lock_extruder()
            _, _, measured, _ = self.move_filament("Verifying cut with encoder", -u.p.encoder_move_step_size, motor="gear")
            cut = measured >= self.encoder().movement_min()

        elif sm.has_sensor(SENSOR_TENSION):
            # The gear can't pull a gripped filament so the buffer goes into tension
            method = "sync-feedback buffer"
            if sm.check_sensor(SENSOR_TENSION):
                cut = False
            else:
                lock_extruder()
                _, tensioned, _, _ = self.move_filament(
                    "Verifying cut with sync-feedback buffer",
                    -u.buffer.buffer_maxrange,
                    motor="gear",
                    homing_move=1,
                    endstop_name=SENSOR_TENSION,
                )
                cut = not tensioned

        if not cut:
            self.set_filament_pos_state(FILAMENT_POS_IN_EXTRUDER)
            raise MmuError(
                f"Tip may not have been cut. The {method} shows the filament from {self.gate_name()} is still held by the extruder",
                hint="Check the cutter blade and that 'blade_pos' is correct, " + HINT_RELOAD
            )

        if homed_entry:
            self.set_filament_pos_state(FILAMENT_POS_HOMED_ENTRY)
            self.drive().set_filament_position(-entry_pos)
        else:
            self.set_filament_pos_state(FILAMENT_POS_END_BOWDEN)

        if method:
            self.log_debug(f"Cut before the extruder verified with the {method}")
        else:
            self.log_debug("Cut before the extruder can't be verified (no extruder sensor, encoder or sync-feedback buffer)")

        # However the cut was verified, without the gear behind it the pushback can't clear the gears
        if extruder_only:
            msg = "The MMU gear couldn't follow the pushback, so the cut fragment may be left in the extruder gears"
            if self.is_handling_runout:
                # The replacement filament would otherwise be loaded straight into the fragment
                raise MmuError(msg, hint="Clear the cut fragment from the extruder gears, " + HINT_RELOAD)
            self.log_warning(f"Warning: {msg}. Clear it before the next load")


    # Built-in tip: retract out of the melt zone, cool, dip back to melt off any string, cool, retract again
    BUILTIN_TIP_MIN_RETRACT = 10.   # mm
    BUILTIN_TIP_MAX_RETRACT = 30.   # mm
    BUILTIN_TIP_COOLING_DWELL = 2.  # seconds, after the retract and again after the dip

    def builtin_tip_retract(self):
        """
        How far the built-in tip retracts the filament end from where it rests, sized from the toolhead so
        that the end stays gripped by the extruder gears
        """
        u = self.mmu_unit()
        tetn = u.toolhead_wrapper.p.toolhead_extruder_to_nozzle
        retract = min(
            self.BUILTIN_TIP_MAX_RETRACT,
            max(self.BUILTIN_TIP_MIN_RETRACT, tetn - u.p.toolhead_unload_safety_margin),
            tetn / 2.
        )
        return max(0., retract - self.park_retracted_length())


    def _form_builtin_tip(self):
        """
        Form a simple tip with extruder movement alone, for a runout that has left the filament end past the
        MMU gear. Speeds and distances come from the toolhead geometry and the extruder speeds
        """
        retract = self.builtin_tip_retract()
        slow = self.p.extruder_unload_speed
        fast = 2. * slow
        self.log_info("Forming tip (built-in, retracting %.1fmm)..." % retract)
        if retract <= 0.:
            return
        self.move_filament("Built-in tip: retract", -retract, speed=fast, motor="extruder", wait=True)
        self.movequeue_dwell(self.BUILTIN_TIP_COOLING_DWELL)
        self.move_filament("Built-in tip: dip", retract / 2., speed=slow, motor="extruder", wait=True)
        self.movequeue_dwell(self.BUILTIN_TIP_COOLING_DWELL)
        self.move_filament("Built-in tip: final retract", -retract / 2., speed=fast, motor="extruder", wait=True)


    def _do_form_tip(self, test=False, builtin=False):
        """
        Run the configured tip-forming macro and derive park position information from it.

        Args:
            test: Whether the result is logged to the console for tuning.
            builtin: Form the built-in tip in place of running the macro.

        Returns:
            tuple[float, float, bool]: Park position, remaining filament estimate,
                                       and whether the park position was explicitly
                                       reported by the macro.
        """
        u = self.mmu_unit()

        with self.wrap_extruder_current(
            self.p.extruder_form_tip_current,
            "for tip forming move",
        ):
            extruder_stepper = self.toolhead.get_extruder().extruder_stepper.stepper
            initial_mcu_pos = extruder_stepper.get_mcu_position()
            initial_encoder_position = self.get_encoder_distance()
            retracted = self.park_retracted_length() # How far back from a full nozzle the macro starts

            with self._wrap_pressure_advance(0.0, "for tip forming"):
                before_extruder = False
                cut_vars = None
                gcode_macro = None
                if builtin:
                    self._form_builtin_tip()
                else:
                    macro_name = self._macro_name(self.p.form_tip_macro)
                    gcode_macro = self.printer.lookup_object(f"gcode_macro {macro_name}", None)
                    if gcode_macro is None:
                        raise MmuError("Filament tip forming macro '%s' not found" % self.p.form_tip_macro)

                    before_extruder = self.cutter_before_extruder()
                    cut_vars = self.cut_tip_vars()
                    tetn = u.toolhead_wrapper.p.toolhead_extruder_to_nozzle
                    if cut_vars is None:
                        self.log_info("Forming tip...")
                    elif before_extruder:
                        blade_pos = float(cut_vars['blade_pos'])
                        self.log_info(
                            f"Cutting tip: blade before extruder at {blade_pos:.1f}mm from nozzle "
                            f"({blade_pos - tetn:.1f}mm before extruder gears)..."
                        )
                        # Refuse before any blade motion, else the fragment stub would block homing of the next filament
                        error = self.cut_pushback_error(live=True)
                        if error:
                            raise MmuError(error)
                    else:
                        self.log_info(f"Cutting tip: blade after extruder gears at {float(cut_vars['blade_pos']):.1f}mm from nozzle...")

                    gcode_vars = self.printer.lookup_object(f"gcode_macro {macro_name}_VARS", gcode_macro).variables
                    cut_steppers = [s.strip() for s in str(gcode_vars.get('cut_axis_steppers', '')).split(',') if s.strip()]
                    with self.wrap_cut_axis_current(cut_steppers, gcode_vars.get('cut_stepper_current', 100)):
                        self.wrap_gcode_command(
                            self.p.form_tip_macro,
                            exception=True,
                            wait=True,
                        )

            final_mcu_pos = extruder_stepper.get_mcu_position()

            stepper_movement = (
                (initial_mcu_pos - final_mcu_pos)
                * extruder_stepper.get_step_dist()
            )

            measured = (
                self.get_encoder_distance(dwell=None)
                - initial_encoder_position
            )

            park_pos = gcode_macro.variables.get("output_park_pos", -1) if gcode_macro else -1

            try:
                park_pos = float(park_pos)
            except ValueError as e:
                self.log_error(
                    f"Reported 'output_park_pos: {park_pos}' "
                    f"could not be parsed: {e}"
                )
                park_pos = -1

            reported = False

            if park_pos < 0:
                # Use stepper movement (tip forming)
                filament_remaining = 0.0

                park_pos = (
                    stepper_movement
                    + u.toolhead_wrapper.p.toolhead_residual_filament
                    + retracted
                )

                msg = (
                    f"After tip forming, extruder moved: "
                    f"{stepper_movement:.1f}mm thus park_pos calculated as "
                    f"{park_pos:.1f}mm (encoder measured "
                    f"{measured:.1f}mm total movement)"
                )

                if test:
                    self.log_always(msg)
                else:
                    self.log_trace(msg)

            else:
                # Means the macro reported it (filament cutting)
                if park_pos == 0:
                    self.log_warning(
                        "Warning: output_park_pos was reported as 0mm and "
                        "may not be set correctly\n"
                        "Will attempt to continue..."
                    )

                reported = True

                filament_remaining = (
                    park_pos
                    - stepper_movement
                    - u.toolhead_wrapper.p.toolhead_residual_filament
                    - retracted
                )

                # Before the extruder the rip extrudes the fragment, not the filament park_pos describes
                if before_extruder:
                    filament_remaining -= float(cut_vars.get('rip_length', 0))

                msg = (
                    f"After tip cutting {'before' if before_extruder else 'after'} the extruder gears, park_pos reported as "
                    f"{park_pos:.1f}mm with calculated "
                    f"{filament_remaining:.1f}mm filament remaining in "
                    f"extruder (extruder moved: {stepper_movement:.1f}mm, "
                    f"encoder measured {measured:.1f}mm total movement)"
                )

                if test:
                    self.log_always(msg)
                else:
                    self.log_trace(msg)

            if before_extruder and reported:
                # The upstream end is meant to be left before the extruder
                if park_pos <= tetn:
                    self.log_warning(
                        f"Warning: park_pos ({park_pos:.1f}mm) after cutting before the extruder should be "
                        f"greater than 'toolhead_extruder_to_nozzle' distance of {tetn:.1f}mm! "
                        f"Check 'blade_pos'"
                    )
                self.log_info(f"Cut fragment of {filament_remaining:.1f}mm left in toolhead (purged on next load)")

            else:
                # Important sanity checks to spot misconfiguration
                if park_pos > u.toolhead_wrapper.p.toolhead_extruder_to_nozzle:
                    self.log_warning(
                        f"Warning: park_pos ({park_pos:.1f}mm) cannot be "
                        f"greater than 'toolhead_extruder_to_nozzle' "
                        f"distance of "
                        f"{u.toolhead_wrapper.p.toolhead_extruder_to_nozzle:.1f}mm! "
                        f"Assuming fully unloaded from extruder\n"
                        f"Will attempt to continue..."
                    )

                    park_pos = (
                        u.toolhead_wrapper.p.toolhead_extruder_to_nozzle
                    )
                    filament_remaining = 0.0

                if filament_remaining < 0:
                    self.log_warning(
                        f"Warning: Calculated filament remaining after cut "
                        f"is negative ({filament_remaining:.1f}mm)! "
                        f"Suspect misconfiguration of output_park_pos "
                        f"({park_pos:.1f}mm).\n"
                        f"Will attempt to continue assuming no cut "
                        f"filament remaining..."
                    )

                    park_pos = 0.0
                    filament_remaining = 0.0

        return park_pos, filament_remaining, reported


    def purge_standalone(self, extruder_only=False):
        """
        Run the configured standalone purge macro, if one is available.
        """
        u = self.mmu_unit()
        self.log_trace_entry(f"purge_standalone(extruder_only={extruder_only})")

        if not self.p.purge_macro:
            return

        macro_name = self._macro_name(self.p.purge_macro)
        gcode_macro = self.printer.lookup_object(f"gcode_macro {macro_name}", None)
        if gcode_macro is None:
            self.log_warning(f"Purge macro '{self.p.purge_macro}' not found")
            return

        with self.wrap_action(ACTION_PURGING):
            self._ensure_safe_extruder_temperature(wait=True)
            self.reset_sync_gear_to_extruder(False if extruder_only else u.p.sync_purge, force_grip=True)

            self.log_info("Purging...")

            with self.wrap_extruder_current(self.p.extruder_purge_current, "for filament purge"):
                # The macro to decide on the purge volume, but expect to be based on this.
                msg = (
                    f"Suggested purge volume of {self.toolchange_purge_volume:.1f}mm{UI_CUBE} calculated from:\n"
                    f"- toolhead_residual_filament: {self._purge_residual_length:.1f}mm\n"
                    f"- filament_cut_fragment (previous cut): {self._purge_fragment_length:.1f}mm\n"
                )
                toolchange_volume_str = f"{self._slicer_purge_volume:.1f}mm{UI_CUBE}"
                if self.p.purge_volume_multiplier != 1.:
                    toolchange_volume_str += f" (after purge_volume_multiplier of {self.p.purge_volume_multiplier:.2f})"
                msg += (
                    f"- slicer purge volume for toolchange "
                    f"{self.selected_tool_string(self._last_tool)} > "
                    f"{self.selected_tool_string(self._next_tool)}: "
                    f"{toolchange_volume_str}"
                )
                if self._material_purge_volume:
                    msg += f"\n- material change: {self._material_purge_volume:.1f}mm{UI_CUBE}"
                if self.p.purge_change_min_volume and self.toolchange_purge_volume <= self.p.purge_change_min_volume:
                    msg += f"\n- raised to minimum purge: {self.p.purge_change_min_volume:.1f}mm{UI_CUBE}"
                self.log_debug(msg)
                macro = self.p.purge_macro
                if extruder_only:
                    macro += " EXTRUDER_ONLY=1"
                with self._wrap_pressure_advance(0.0, "for purging"):
                    self.wrap_gcode_command(macro, exception=True, wait=True)

        self.log_trace_exit("purge_standalone() => None")


# -----------------------------------------------------------------------------------------------------------
# FILAMENT MOVEMENT AND CONTROL
# -----------------------------------------------------------------------------------------------------------

    def _resolve_filament_move_speed(self, dist, motor, homing_move, speed, accel, virtual_endstop=False, speed_override=True):
        """
        Determine best speed and acceleration for move type
        """
        u = self.mmu_unit()

        # Virtual endstops (e.g. proportional-backed compression) trigger via ADC polling
        # so use special slow speed for any homing move (homing is never a fast move)
        if homing_move != 0 and virtual_endstop:
            speed = speed or u.p.virtual_sensor_homing_speed

        if motor in ["gear"]:
            if homing_move != 0:
                speed = speed or u.p.gear_homing_speed
                accel = accel or min(u.p.gear_load_accel, u.p.gear_unload_accel)
            else:
                if abs(dist) > u.p.gear_short_move_threshold:
                    if dist < 0:
                        speed = speed or u.p.gear_unload_speed
                        accel = accel or u.p.gear_unload_accel
                    elif (
                        u.has_filament_buffer()
                        and self.gate_selected >= 0
                        and self.gate_status[self.gate_selected] == GATE_AVAILABLE_FROM_BUFFER
                    ):
                        speed = speed or u.p.gear_from_filament_buffer_speed
                        accel = accel or u.p.gear_from_filament_buffer_accel
                    else:
                        speed = speed or u.p.gear_load_speed
                        accel = accel or u.p.gear_load_accel
                else:
                    speed = speed or u.p.gear_short_move_speed
                    accel = accel or u.p.gear_short_move_accel

        elif motor in ["gear+extruder", "synced"]:
            if homing_move != 0:
                speed = speed or min(u.p.gear_homing_speed, self.p.extruder_homing_speed)
                accel = accel or min(self.p.extruder_sync_accel, self.p.extruder_accel)
            else:
                speed = speed or (self.p.extruder_sync_load_speed if dist > 0 else self.p.extruder_sync_unload_speed)
                accel = accel or min(self.p.extruder_sync_accel, self.p.extruder_accel)

        elif motor in ["extruder"]:
            if homing_move != 0:
                speed = speed or self.p.extruder_homing_speed
                accel = accel or self.p.extruder_accel
            else:
                speed = speed or (self.p.extruder_load_speed if dist > 0 else self.p.extruder_unload_speed)
                accel = accel or self.p.extruder_accel

        else:
            raise self.printer.command_error("Invalid motor specification '%s'" % (motor))

        if self.gate_selected >= 0 and speed_override:
            adjust = self.gate_speed_override[self.gate_selected] / 100.
            speed *= adjust
            accel *= adjust

        return speed, accel


    # Used to wrap certain unload moves and activate eSpooler. Ensures eSpooler is always stopped
    @contextlib.contextmanager
    def _wrap_espooler(self, motor, dist, speed, accel, homing_move, enabled=True):
        """
        Activate eSpooler assist or rewind around eligible moves and always stop it afterward.

        Args:
            motor: Motor mode to use for the move, such as gear, extruder, or synced movement.
            dist: Relative move distance in millimeters.
            speed: Requested move speed. When omitted, a context-appropriate default is chosen.
            accel: Requested acceleration. When omitted, a context-appropriate default is chosen.
            homing_move: Non-zero to perform a homing move; the sign indicates the expected trigger direction.
            enabled: False to keep the eSpooler off for this move, stopping any operation in progress.

        Yields:
            self while eSpooler assist or rewind is active for the wrapped move.
        """
        u = self.mmu_unit()

        self._wait_for_espooler = False
        espooler_operation = ESPOOLER_OFF

        if not enabled:
            # Don't leave a manually started operation running through the move
            if self.has_espooler():
                self.espooler().set_operation(self.gate_selected, 0, ESPOOLER_OFF)

        elif self.has_espooler():
            pwm_value = 0
            if abs(dist) >= u.p.espooler_min_distance and speed > u.p.espooler_min_stepper_speed:
                if dist > 0 and ESPOOLER_ASSIST in u.p.espooler_operations:
                    espooler_operation = ESPOOLER_ASSIST
                elif dist < 0 and ESPOOLER_REWIND in u.p.espooler_operations:
                    espooler_operation = ESPOOLER_REWIND

                if espooler_operation == ESPOOLER_OFF:
                    pwm_value = 0
                elif speed >= u.p.espooler_max_stepper_speed:
                    pwm_value = 1
                else:
                    pwm_value = (speed / u.p.espooler_max_stepper_speed) ** u.p.espooler_speed_exponent

            # A fuller spool has a larger winding radius so needs less power for the same filament speed
            if espooler_operation != ESPOOLER_OFF and u.p.espooler_full_spool_power < 100:
                fraction = self.gate_maps.spool_fill_fraction(self.gate_selected)
                if fraction is not None:
                    full_power = u.p.espooler_full_spool_power / 100.
                    scale = full_power + (1. - full_power) * (1. - fraction)
                    pwm_value *= scale
                    self.log_trace("ESPOOLER: Spool %.0f%% full, scaling power by %.2f" % (fraction * 100, scale))

            # Reduce assist speed compared to rewind but also apply the "print" minimum
            # We want rewind to be faster than assist but never non-functional
            if espooler_operation == ESPOOLER_ASSIST:
                pwm_value = max(pwm_value * (u.p.espooler_assist_reduced_speed / 100), u.p.espooler_printing_power / 100)

            if espooler_operation != ESPOOLER_OFF:
                self._wait_for_espooler = not homing_move
                self.espooler().set_operation(self.gate_selected, pwm_value, espooler_operation)
        try:
            # Note gate_selected doesn't change in this use case, it's just filament movement
            yield self

        finally:
            self._wait_for_espooler = False
            if espooler_operation != ESPOOLER_OFF:
                self.espooler().set_operation(self.gate_selected, 0, ESPOOLER_OFF)


    def _sensor_readings(self):
        """Every sensor's triggered state, for movement telemetry"""
        return {name: value[0] for name, value in self.sensor_manager.get_sensor_states(all_sensors=True).items()}


    @movement_operation
    def move_filament(self, trace_str, dist, speed=None, accel=None, motor="gear", homing_move=0,
                      endstop_name="default", track=False, wait=False, encoder_dwell=False,
                      speed_override=True, suppress_grip_change=False, espooler=True):
        """
        Execute a traced filament move and report actual motion, homing result, and encoder data.

        Convenience wrapper around all gear and extruder motor movement that retains sync state, tracks movement and creates trace log
        motor = "gear"             - gear motor(s) only in manual mode
                "gear+extruder"    - gear and extruder in manual mode
                "extruder"         - extruder only in manual mode
                "synced"           - gear synced with extruder in extruder mode (as in print, homing move not possible)

        If homing move then endstop name can be specified.
                "mmu_shared_exit"  - at the gate on MMU (when motor includes "gear")
                "mmu_exit_N"       - post past the filament drive gear
                "extruder"         - just before extruder entrance (motor includes "gear" or "extruder")
                "toolhead"         - after extruder entrance (motor includes "gear" or "extruder")
                "mmu_gear_touch"   - stallguard on gear (when motor includes "gear", only useful for motor="gear")
                "mmu_ext_touch"    - stallguard on nozzle (when motor includes "extruder", only useful for motor="extruder")

        All move distances are interpreted as relative

        Args:
            trace_str: Human-readable trace prefix to log after the move completes.
            dist: Relative move distance in millimeters.
            speed: Requested move speed. When omitted, a context-appropriate default is chosen.
            accel: Requested acceleration. When omitted, a context-appropriate default is chosen.
            motor: Motor mode to use for the move, such as gear, extruder, or synced movement.
            homing_move: Non-zero to perform a homing move; the sign indicates the expected trigger direction.
            endstop_name: Endstop to use for homing moves
            track: Whether the move should update per-gate tracking statistics.
            wait: Whether to wait for motion queues to drain after the move.
            encoder_dwell: Whether to add dwell time when sampling encoder position.
            speed_override: Whether per-gate speed overrides should be applied.
            suppress_grip_change: Prevents explicit calling to correct grip (buzz gear on down case)
            espooler: False to leave the eSpooler off even if the move would otherwise activate it

        Returns:
            tuple[float, bool, float, float]: Actual movement, homing success flag, encoder-measured movement, and the difference between commanded and measured travel.
        """
        u = self.mmu_unit()
        drive = self.drive()
        extruder_name = self.mmu_unit().extruder_name()
        ext_pos = self.toolhead.get_position()

        encoder_start = self.get_encoder_distance(dwell=encoder_dwell)
        homed = False
        actual = dist
        delta = 0.
        null_rtn = (0., False, 0., 0.)

        if motor not in ["gear", "gear+extruder", "extruder", "synced"]:
            self.log_assertion("Invalid motor specification '%s'" % motor)
            return null_rtn

        try:
            # --- Configure motors (no filament motion yet, so espooler not needed) ---
            if motor == "gear":
                # normal gear-only movement
                if not suppress_grip_change:
                    self.selector().filament_drive()
                drive.sync_mode(DRIVE_UNSYNCED)
                self._restore_gear_current()

            elif motor == "gear+extruder":
                # gear leads, extruder follows manually
                if not suppress_grip_change:
                    self.selector().filament_drive()
                drive.sync_mode(DRIVE_EXTRUDER_SYNCED_TO_GEAR)
                self._restore_gear_current()

            elif motor == "extruder":
                # extruder-only-on-gear semantics
                if not suppress_grip_change:
                    self.selector().filament_release()
                drive.sync_mode(DRIVE_EXTRUDER_ONLY)
                self._restore_gear_current()

            elif motor == "synced":
                # extruder leads, gear follows extruder
                if not suppress_grip_change:
                    self.selector().filament_drive()
                drive.sync_mode(DRIVE_GEAR_SYNCED_TO_EXTRUDER)
                self._adjust_gear_current(percent=u.p.sync_gear_current, reason="for extruder synced move")

            else:
                raise self.printer.command_error("Invalid motor specification '%s'" % (motor))

            # Resolve endstop (needed by speed resolution logic)
            qual_endstop_name = ""
            is_v_endstop = False

            if homing_move != 0:
                qual_endstop_name = self.sensor_manager.get_qualified_endstop_name(endstop_name)
                # Check that endstop is valid
                if not drive.has_endstop(qual_endstop_name):
                    self.log_error(f"Endstop '{endstop_name}' not found")
                    return null_rtn

                endstop = drive.get_endstop(qual_endstop_name)
                is_v_endstop = isinstance(endstop, MmuVirtualEndstopSensor)

            # Resolve speed/accel
            speed, accel = self._resolve_filament_move_speed(dist, motor, homing_move, speed, accel, virtual_endstop=is_v_endstop, speed_override=speed_override)

            # Espooler only needs to be live for the actual filament move ---
            with self._wrap_espooler(motor, dist, speed, accel, homing_move, enabled=espooler):
                wait = wait or self._wait_for_espooler

                start_pos = drive.get_filament_position()

                # Record resolved movement values independently of text logging.
                # Reject unsupported synced homing without a motion start.
                motion = self.movement_telemetry.current
                if self.movement_telemetry.listeners and not (motor == "synced" and homing_move):
                    owners = ([drive.mmu_gear_stepper] if motor == 'gear' else
                              [drive.mmu_extruder_stepper] if motor == 'extruder' else
                              [drive.mmu_gear_stepper, drive.mmu_extruder_stepper])
                    motors = sorted({stepper.get_name() for owner in owners
                                     for stepper in owner.get_steppers()})
                    motion.start(source='move_filament', label=trace_str,
                        filament_pos=self.filament_pos,
                        filament_pos_name=FILAMENT_POS_NAME_MAP.get(self.filament_pos, 'UNKNOWN'),
                        unit=u.name, gate=self.gate_selected, motor_mode=motor,
                        motors=motors, requested_mm=dist, speed_mm_s=speed,
                        acceleration_mm_s2=accel if motor != 'synced' else None,
                        position_mm=start_pos, position_reference='filament_drive',
                        homing=bool(homing_move),
                        trigger_state=(homing_move > 0) if homing_move else None,
                        endstop=qual_endstop_name if homing_move else None,
                        wait=bool(wait),
                        sensors=self._sensor_readings())

                # Manual stepper move authority
                if motor in ["gear", "gear+extruder", "extruder"]:

                    actual, homed = drive.move(dist, speed, accel, homing_move=homing_move, endstop_name=qual_endstop_name)

                # Normal extruder-side move authority
                elif motor == "synced":
                    if homing_move != 0:
                        self.log_error("Not possible to perform homing move while synced")
                        return null_rtn

                    ext_pos[3] += dist
                    self.toolhead.move(ext_pos, speed)
                    actual = dist

                self.toolhead.flush_step_generation() # TTC mitigation
                if wait:
                    self.movequeue_wait()

        except self.printer.command_error as e:
            if homing_move != 0:
                self.movement_telemetry.current.error = str(e)
                try:
                    actual = drive.get_filament_position() - start_pos
                except Exception:
                    actual = 0.
                homed = False
            else:
                raise

        encoder_end = self.get_encoder_distance(dwell=encoder_dwell)
        measured = encoder_end - encoder_start
        delta = abs(actual) - measured # +ve means measured less than moved, -ve means measured more than moved

        if self.movement_telemetry.listeners:
            self.movement_telemetry.current.finish(
                status='not_homed' if homing_move and not homed else 'completed' if wait or homing_move else 'submitted',
                actual_mm=actual, position_mm=drive.get_filament_position(),
                filament_pos=self.filament_pos,
                filament_pos_name=FILAMENT_POS_NAME_MAP.get(self.filament_pos, 'UNKNOWN'),
                homed=bool(homed) if homing_move else None,
                encoder_mm=measured, encoder_delta_mm=delta,
                sensors=self._sensor_readings())

        if trace_str:
            if homing_move != 0:
                trace_str += ". Stepper: '%s' %s after moving %.1fmm (of max %.1fmm), encoder measured %.1fmm (delta %.1fmm)"
                trace_str = trace_str % (motor, ("homed" if homed else "did not home"), actual, dist, measured, delta)
            else:
                trace_str += ". Stepper: '%s' moved %.1fmm, encoder measured %.1fmm (delta %.1fmm)"
                trace_str = trace_str % (motor, dist, measured, delta)

            trace_str += " --> Pos: @%.1f, (e: %.1fmm)" % (drive.get_filament_position(), encoder_end)
            self.log_trace(trace_str)

        if motor == "gear" and track:
            if dist > 0:
                self._track_gate_statistics('load_distance', self.gate_selected, dist)
                if self.can_use_encoder():
                    self._track_gate_statistics('load_delta', self.gate_selected, delta)
            elif dist < 0:
                self._track_gate_statistics('unload_distance', self.gate_selected, -dist)
                if self.can_use_encoder():
                    self._track_gate_statistics('unload_delta', self.gate_selected, delta)

            if self.can_use_encoder() and dist != 0:
                quality = abs(1. - delta / dist)
                cur_quality = self.gate_statistics[self.gate_selected]['quality']
                if cur_quality < 0:
                    self.gate_statistics[self.gate_selected]['quality'] = quality
                else:
                    # Exponential moving average (alpha=0.1)
                    self.gate_statistics[self.gate_selected]["quality"] += (
                        quality - cur_quality
                    ) * 0.1

        return actual, homed, measured, delta


# -----------------------------------------------------------------------------------------------------------
# GENERAL FILAMENT RECOVERY AND MOVE HELPERS
# -----------------------------------------------------------------------------------------------------------

    def get_encoder_dead_space(self, park=None):
        """
        If loading filament from the gate, return the "unseen" portion of the move. That is
        from the gate endstop, or from the parked position if 'park' (<=0) is given. A negative
        gate_endstop_to_encoder means the encoder is before the endstop
        """
        if self.has_encoder() and self.mmu_unit().p.gate_homing_endstop in [SENSOR_SHARED_EXIT, SENSOR_EXIT_PREFIX]:
            offset = self.mmu_unit().p.gate_endstop_to_encoder
        else:
            offset = 0.
        return max(0., offset - (park or 0.))


    def report_necessary_recovery(self, use_autotune=True):
        """
        Report whether recovery or calibration is required or manual recovery is necessary

        Args:
            use_autotune: Whether autotune-aware calibration status should be considered.

        Returns:
            None. Logs recovery guidance based on current calibration and filament state.
        """
        # Iterate over mmu_units with separate calibration message for each
        for u in self.mmu_machine.units:
            u.calibrator.check_if_not_calibrated(CALIBRATED_ALL, silent=None, use_autotune=use_autotune)

        # Report of filament position state
        if self.filament_pos != FILAMENT_POS_UNLOADED and TOOL_GATE_UNKNOWN in [self.gate_selected, self.tool_selected]:
            self.log_error("Filament detected but tool/gate is unknown. Please use MMU_RECOVER GATE=xx to correct state")

        elif self.filament_pos not in [FILAMENT_POS_LOADED, FILAMENT_POS_UNLOADED]:
           self.log_error(
               "Filament not detected as either unloaded or fully loaded.\n"
               "Please check and use MMU_RECOVER to correct state or fix before continuing"
           )


    def recover_filament_pos(self, strict=False, can_heat=True, message=False, silent=False):
        """
        Infer the most conservative filament position from sensors and available checks (for unload purposes)
        Also, ensures that the filament availability is updated if filament is found

        Args:
            strict: Whether recovery should use stricter assumptions when inferring filament position.
            can_heat: Whether checks that may require a heated extruder are allowed.
            message: Whether to emit a user-facing recovery status message.
            silent: Whether state updates should suppress normal status messaging.

        Returns:
            None. Updates the inferred filament position and gate availability in place.
        """
        u = self.mmu_unit()

        if message:
            self.log_info("Attempting to recover filament position...")

        ts = self.sensor_manager.check_sensor(SENSOR_TOOLHEAD)
        es = self.sensor_manager.check_sensor(SENSOR_EXTRUDER_ENTRY)
        # A toolhead sensor resting on the cut fragment says nothing about the filament
        reads_fragment = self._toolhead_sensor_reads_fragment()
        if reads_fragment:
            ts = None

        if self.gate_selected == TOOL_GATE_BYPASS:
            # Entry coverage alone does not prove that a manually fed filament has
            # reached the gears/nozzle. Keep a confirmed load on entry-only machines,
            # but otherwise leave bypass ready for MMU_LOAD. A clear toolhead sensor
            # overrides an old loaded state. Never probe the MMU gear/encoder here.
            loaded = ts is True or (
                ts is None and es is True and self.filament_pos == FILAMENT_POS_LOADED
            )
            if message and ts is None and es is None and not reads_fragment:
                self.log_warning("Warning: Making assumption that bypass is unloaded because no toolhead sensors are present")
            self.set_filament_pos_state(FILAMENT_POS_LOADED if loaded else FILAMENT_POS_UNLOADED, silent=silent)
            return

        gs = self.sensor_manager.check_sensor(self.sensor_manager.get_qualified_endstop_name(u.p.gate_homing_endstop))

        filament_detected = self.sensor_manager.check_any_sensors_in_path(exclude=SENSOR_TOOLHEAD if reads_fragment else None)
        looks_loaded = self.sensor_manager.check_all_sensors_in_path()
        if not filament_detected:
            filament_detected = self.check_filament_in_mmu() # Checks sensors including buffer and encoder tests

        # Definitely loaded
        if ts:
            self.set_filament_pos_state(FILAMENT_POS_LOADED, silent=silent)

        # Probably loaded: Unless strict we will continue to assume loaded in the absence of sensors to say otherwise
        elif not strict and self.filament_pos == FILAMENT_POS_LOADED and looks_loaded:
            # Gate sensor alone can't tell "in bowden" from "loaded"; use proportional grip check
            if can_heat and ts is None and es is None and self.sensor_manager.has_sensor(SENSOR_PROPORTIONAL):
                prop_result = self._check_filament_in_extruder_proportional()
                if prop_result is True:
                    self.log_info("Proportional sensor confirms extruder grip - filament loaded")
                elif prop_result is False:
                    self.log_info("Proportional sensor indicates no extruder grip - filament may not be fully loaded")
                    self.set_filament_pos_state(FILAMENT_POS_IN_BOWDEN, silent=silent)

        # On a no-Bowden unit the extruder-entry sensor is also the gate datum. A
        # triggered level proves filament reached the entrance but cannot distinguish
        # that point from filament extending through the extruder to the nozzle. Recover
        # conservatively for a safe unload, even when heated checks are not allowed now.
        elif es and not u.require_bowden_move:
            self.set_filament_pos_state(FILAMENT_POS_IN_EXTRUDER, silent=silent)

        # Somewhere in extruder
        elif filament_detected and can_heat and self.check_filament_in_extruder():
            self.set_filament_pos_state(FILAMENT_POS_IN_EXTRUDER, silent=silent) # Will start from tip forming on unload

        elif ts is False and filament_detected and (self.p.strict_filament_recovery or strict) and can_heat and self.check_filament_in_extruder():
            # This case adds an additional encoder based test to see if filament is still being gripped by extruder
            # even though TS doesn't see it. It's a pedantic option so on turned on by strict flag
            self.set_filament_pos_state(FILAMENT_POS_IN_EXTRUDER, silent=silent) # Will start from tip forming

        # At extruder entry
        elif es:
            self.set_filament_pos_state(FILAMENT_POS_HOMED_ENTRY, silent=silent) # Allows for fast bowden unload move

        # Parked at gate (when parking distance is not a retract i.e. gs sensor expected to be triggered).
        # Note: filament_detected is deliberately not required here - for a forward parking distance,
        # get_all_sensors_for_gate() excludes this exact sensor from its position ordering (see
        # mmu_sensor_manager.py _get_sensors), so filament_detected can never be true from gs alone
        elif gs and u.p.gate_parking_distance >= 0:
            self.set_filament_pos_state(FILAMENT_POS_UNLOADED, silent=silent)

        # Left by a preload that parks forward of the gate sensor. The sensor alone can't tell that from
        # filament further along, so this needs the last known state and every other sensor to agree
        elif (
            gs and not strict and self.filament_pos == FILAMENT_POS_UNLOADED
            and (u.p.gate_preload_endstop or u.p.gate_homing_endstop) == u.p.gate_homing_endstop
            and u.p.gate_preload_parking_distance >= 0
            and not any(
                state for name, state in self.sensor_manager.get_all_sensors_for_gate(self.gate_selected).items()
                if name != u.p.gate_homing_endstop
            )
        ):
            self.set_filament_pos_state(FILAMENT_POS_UNLOADED, silent=silent)

        # Somewhere in bowden
        elif gs or filament_detected:
            self.set_filament_pos_state(FILAMENT_POS_IN_BOWDEN, silent=silent) # Prevents fast bowden unload move

            # Sensor sanity check
            if self.sensor_manager.check_all_sensors_before(FILAMENT_POS_HOMED_GATE, self.gate_selected, loading=False) is False:
                sensors = self.sensor_manager.get_sensors_before(FILAMENT_POS_HOMED_GATE, self.gate_selected, loading=False)
                malfunction = ", ".join(sorted(k for k, v in sensors.items() if v is False))
                self.log_warning(
                    (
                        f"Filament appears to be in the bowden, but these sensors are not triggered: {malfunction}\n"
                        "Check sensors using MMU_SENSORS.\n"
                        "Verify the correct gate is selected.\n"
                        "Re-run MMU_RECOVER when ready."
                    )
                )

        # Unloaded
        else:
            self.set_filament_pos_state(FILAMENT_POS_UNLOADED, silent=silent)

        # If filament is detected then ensure gate status is correct
        if self.gate_selected != TOOL_GATE_UNKNOWN and filament_detected:
            gate_status = self.gate_status[self.gate_selected]
            if self.filament_pos >= FILAMENT_POS_START_BOWDEN and gate_status < GATE_AVAILABLE:
                self.gate_maps.set_gate_status(self.gate_selected, GATE_AVAILABLE)
            elif gate_status == GATE_EMPTY:
                self.gate_maps.set_gate_status(self.gate_selected, GATE_UNKNOWN)


    def check_filament_in_mmu(self):
        """
        Check whether filament is present anywhere in the MMU path.

        Returns:
            bool or None: True when filament is detected in the MMU path, False when not detected, or None when no test is possible.
        """
        u = self.mmu_unit()
        self.log_debug("Checking for filament in MMU...")

        # First check sensors in filament path
        detected = self.sensor_manager.check_any_sensors_in_path(
            exclude=SENSOR_TOOLHEAD if self._toolhead_sensor_reads_fragment() else None)

        # Check resting position of sprung sync-feedback buffer for positive identification of filament
        if not detected and u.has_buffer():
            resting_state = u.buffer.buffer_spring_state_num
            state = u.sync_feedback._get_sensor_state(use_virtual_threshold=True) # Get discrete state
            if resting_state is not None and state != resting_state:
                detected = True
                self.log_debug("Buffer is not in resting position thus filament must be present")

        # Run encoder buzz test
        if not detected and self.has_encoder():
            self.selector().filament_drive() # Prevent accidental encoder movement by griping early
            detected = self.buzz_gear_motor()
            self.log_debug(
                f"Filament {'detected' if detected else 'not detected'} "
                f"in encoder after buzzing gear motor"
            )

        if detected is None:
            self.log_debug("Unable to check filament in MMU because no sensors available!")

        return detected


    def check_filament_in_gate(self):
        """
        Check whether filament is present at the currently selected gate.

        Returns:
            bool or None: True when filament is detected at the selected gate, False when not detected, or None when no test is possible.
        """
        self.log_debug("Checking for filament at gate...")
        detected = self.sensor_manager.check_any_sensors_before(FILAMENT_POS_HOMED_GATE, self.gate_selected)
        if not detected and self.has_encoder():
            self.selector().filament_drive() # Prevent accidental encoder movement by griping early
            detected = self.buzz_gear_motor()
            self.log_debug("Filament %s in encoder after buzzing gear motor" % ("detected" if detected else "not detected"))
        if detected is None:
            self.log_debug("No sensors configured!")
        return detected


    def check_filament_runout(self):
        """
        Check whether filament runout has been detected.

        The sensors are asked first. Where they cannot say and there is an encoder, the gear is
        buzzed: an encoder that moves has filament in it, which is not a runout, and one that
        stays still is taken to be one, the end of the filament having passed it. That is what
        it nearly always is, though the same is seen where the gear cannot move filament that is
        there (stripped filament, a gear that does not grip) or the encoder does not read.

        Returns:
            bool or None: True when runout is detected, False when filament is present, or None when no test is possible.
        """
        self.log_debug("Checking for runout...")
        runout = self.sensor_manager.check_for_runout()
        if runout is None and self.has_encoder():
            self.selector().filament_drive() # Prevent accidental encoder movement by griping early
            detected = self.buzz_gear_motor()
            self.log_debug("Filament %s in encoder after buzzing gear motor" % ("detected" if detected else "not detected"))
            runout = not detected
        if runout is None:
            self.log_debug("No sensors that can say!")
        return runout


    def check_filament_in_extruder(self):
        """
        Check whether filament is still present in the extruder path.

        Returns:
            bool or None: True when filament is believed to be in the extruder path, False when not present, or None when no test is possible.
        """
        es = self.sensor_manager.check_sensor(SENSOR_EXTRUDER_ENTRY)
        if es is not None:
            return es

        # Now toolhead if fitted
        ts = self.sensor_manager.check_sensor(SENSOR_TOOLHEAD)
        if ts is True and not self._fragment_covers_toolhead_sensor():
            return True

        if self.sensor_manager.has_sensor(SENSOR_PROPORTIONAL):
            return self._check_filament_in_extruder_proportional()

        # Finally resort to movement test with encoder
        detected, _ = self.test_filament_still_in_extruder_by_retracting()
        return detected


    def _check_filament_in_extruder_proportional(self):
        """
        Detect extruder grip using only the proportional sensor: centre the buffer with the gear (still deep
        tension => free in bowden), then extruder-retract (shift toward compression => gripped).
        Returns True/False, or None if not possible.
        """
        u = self.mmu_unit()

        prop = self.sensor_manager.get_sensor_obj(SENSOR_PROPORTIONAL)
        buffer_range = u.buffer.buffer_maxrange

        baseline = prop.get_status(0).get('value', 0.)
        self.log_info(f"Checking for filament in extruder using proportional sensor (baseline={baseline:.3f})...")

        # Phase 1: gear-only centering. Still deep tension => nothing to compress against => free in bowden
        _, success = u.sync_feedback.adjust_filament_tension()
        post_adjust = prop.get_status(0).get('value', 0.)
        if not success and post_adjust <= -0.9:
            self.log_info(
                f"Proportional recovery: sensor still in deep tension ({post_adjust:.3f}) "
                "- filament free in bowden"
            )
            return False

        # Phase 2: extruder-only retract; a shift toward compression confirms grip
        self._ensure_safe_extruder_temperature(wait=True)
        pre_retract = prop.get_status(0).get('value', 0.)
        self.log_info(
            f"Proportional recovery: extruder-only retract test of {buffer_range:.1f}mm "
            f"(sensor={pre_retract:.3f})..."
        )
        self.move_filament(
            "Proportional recovery: extruder retract test",
            -buffer_range,
            speed=self.p.extruder_unload_speed,
            motor="extruder",
            wait=True,
        )
        self.movequeue_dwell(0.2) # Let ADC sensor catch up
        self.movequeue_wait()
        post_retract = prop.get_status(0).get('value', 0.)

        shift = post_retract - pre_retract  # Positive => toward compression
        detected = shift > 0.1
        self.log_info(
            f"Proportional recovery: pre={pre_retract:.3f}, "
            f"post={post_retract:.3f}, shift={shift:.3f} - "
            f"filament {'confirmed' if detected else 'not'} loaded"
        )

        # Restore filament position if gripped
        if detected:
            self.move_filament(
                "Proportional recovery: re-feed after retract test",
                buffer_range,
                speed=self.p.extruder_load_speed,
                motor="extruder",
                wait=True,
            )

        return detected


    def test_filament_still_in_extruder_by_retracting(self):
        """
        Probe for filament in the extruder by retracting and observing encoder motion.
        Even with toolhead sensor this can happen if the filament is in the short
        distance from sensor to gears. Requires encoder
        Return None if test not possible

        Returns:
            tuple[bool or None, float]: Detection result and encoder-measured movement from the probe retract.
        """
        u = self.mmu_unit()

        detected = None
        measured = 0
        if self.has_encoder() and not u.filament_always_gripped:
            with self.require_encoder(): # Force quality measurement
                self.log_info("Checking for possibility of filament still in extruder gears...")
                self._ensure_safe_extruder_temperature(wait=False)
                self.selector().filament_release() # Prevent accidental encoder movement by releasing early
                move = u.p.encoder_move_step_size
                _,_,measured,_ = self.move_filament("Checking extruder", -move, speed=self.p.extruder_unload_speed, motor="extruder")
                detected = measured > self.encoder().movement_min()
                self.log_debug("Filament %s in extruder" % ("detected" if detected else "not detected"))
        return detected, measured


    def buzz_gear_motor(self):
        """
        Buzz the gear motor briefly to infer filament presence from encoder movement.

        Returns:
            bool or None: Encoder-based filament detection result, or None when the test is unavailable.
        """
        u = self.mmu_unit()

        if self.has_encoder():
            with self.require_encoder(): # Force quality measurement
                initial_encoder_position = self.get_encoder_distance()
                self.move_filament(None, 2.5 * self.encoder().get_resolution(), accel=u.p.gear_buzz_accel, encoder_dwell=None)
                self.move_filament(None, -2.5 * self.encoder().get_resolution(), accel=u.p.gear_buzz_accel, encoder_dwell=None)
                measured = self.get_encoder_distance() - initial_encoder_position
                self.log_trace("After buzzing gear motor, encoder measured %.2f" % measured)
                self.set_encoder_distance(initial_encoder_position, dwell=None)
                return measured > self.encoder().movement_min()
        else:
            self.move_filament(None, 5, accel=u.p.gear_buzz_accel)
            self.move_filament(None, -5, accel=u.p.gear_buzz_accel)
        return None


# -----------------------------------------------------------------------------------------------------------
# MMU/Extruder Synchronization
# -----------------------------------------------------------------------------------------------------------

    def _sync_gear_to_extruder(self, sync):
        """
        Apply or remove direct synchronization between the gear motor and
        extruder and adjust stepper currents.

        Args:
            sync: Whether to sync the gear motor to the extruder.
        """

        u = self.mmu_unit()

        # Protect cases where we should not sync (note type-B always has a homed selector).
        bypass_or_unknown_gate = self.gate_selected < 0
        selector_ready = self.selector().is_homed
        if bypass_or_unknown_gate or not selector_ready:
            sync = False
            self._standalone_sync = False

        # Sync to / unsync from extruder
        if sync:
            self.drive().sync_mode(DRIVE_GEAR_SYNCED_TO_EXTRUDER)
        else:
            self.drive().sync_mode(DRIVE_UNSYNCED)

        # Current control:
        # - While synced, optionally reduce current for the active gear stepper.
        # - When unsynced, restore current to 100%.
        if sync:
            self._adjust_gear_current(percent=u.p.sync_gear_current, reason="for extruder syncing")
        else:
            self._restore_gear_current()  # 100%


    def reset_sync_gear_to_extruder(self, sync_intention=None, force_grip=False, skip_extruder_check=False, force_in_print=False):
        """
        Reconcile the desired gear-to-extruder sync state with current context and safety rules.

        Args:
            sync_intention:      Requested sync intent from the caller for the current operation.
                                 None=figure out based on context.
            force_grip:          Whether filament grip or release should be forced to change even when suppression is active.
            skip_extruder_check: Whether to bypass the normal check that filament is past the extruder entry point.
                                 This is currently only used to support the MMU_SYNC_GEAR_MOTOR command

        Returns:
            bool: Final sync state that was applied.
        """
        u = self.mmu_unit()

        bypass_selected = self.gate_selected == TOOL_GATE_BYPASS
        extruder_check_enabled = not skip_extruder_check
        filament_in_extruder = self.filament_pos >= FILAMENT_POS_EXTRUDER_ENTRY

        must_sync = (
            extruder_check_enabled
            and filament_in_extruder
            and u.filament_always_gripped
        )

        out_of_print_sync = (
            bool(sync_intention)
            or must_sync
            or self._standalone_sync
        )

        sync = sync_intention

        # Override caller intent for states where sync is impossible or required.
        if bypass_selected:
            sync = False
        elif extruder_check_enabled and not filament_in_extruder:
            sync = False
        elif must_sync:
            sync = True

        # Caller doesn't know so let's figure it out
        if sync is None:
           if self.is_in_print(force_in_print):
               if self.is_printing(force_in_print):
                   # Actively printing
                   if not filament_in_extruder:
                       sync = False
                   else:
                       # Respect the mmu design or print-time sync setting.
                       sync = bool(u.p.sync_to_extruder or u.filament_always_gripped)
               else:
                   # In print context but not actively printing (e.g., paused)
                   sync = out_of_print_sync
           else:
               # Not in a print
               sync = out_of_print_sync

        self.log_trace(
            f"reset_sync_gear_to_extruder("
            f"sync_intention={sync_intention}, "
            f"force_grip={force_grip}, "
            f"skip_extruder_check={skip_extruder_check}, "
            f"force_in_print={force_in_print}), "
            f"must_sync={must_sync}, "
            f"out_of_print_sync={out_of_print_sync} "
            f"--> sync={sync}"
        )

        # Filament grip handling. This is always lazy to spare unnecessary movement.
        # Do this before resetting sync state because servo down can undo (buzz movement)!
        if force_grip:
            if sync:
                self.selector().filament_drive()
            else:
                self.selector().filament_release()
        elif (sync and self.gate_selected >= 0 and self.selector().is_homed
              and self.selector().get_filament_grip_state() != FILAMENT_DRIVE_STATE):
            self.selector().filament_drive() # Never sync without gripping the selected gate

        # A failed grip (e.g. uncalibrated gate) can leave the selector on another gate's grip position
        if sync and self.selector().get_filament_grip_state() != FILAMENT_DRIVE_STATE:
            sync = False

        # Adjust current drive sync state and stepper current
        self._sync_gear_to_extruder(sync)
        return sync


    @contextlib.contextmanager
    def wrap_sync_gear_to_extruder(self, retain_grip=False, restore_sync=False):
        """
        Preserve sync state across a block. Grip restoration is only performed by
        the outermost wrapper, because it is often noisy / expensive on type-A MMUs.

        Args:
            retain_grip:  Grip the filament on exit regardless of the restored sync state.
            restore_sync: Re-sync on exit if synced on entry, rather than deciding from context.
                          Only for blocks that leave the filament where it was.

        Yields:
            self while nested operations may temporarily alter sync and grip state.
        """
        sync_intention = True if restore_sync and self.drive().is_synced_to_extruder() else None

        if not hasattr(self, "_sync_gear_wrap_depth"):
            self._sync_gear_wrap_depth = 0
        self._sync_gear_wrap_depth += 1

        try:
            yield self

        finally:
            self._sync_gear_wrap_depth -= 1
            outermost = self._sync_gear_wrap_depth == 0
            if outermost and retain_grip:
                # Grip before restoring sync because servo down can undo it (buzz movement)
                self.selector().filament_drive()
            self.reset_sync_gear_to_extruder(sync_intention, force_grip=outermost and not retain_grip)


# -----------------------------------------------------------------------------------------------------------
# TMC Stepper Current Control
# -----------------------------------------------------------------------------------------------------------

    @contextlib.contextmanager
    def wrap_gear_current(self, percent=100, reason=""):
        """
        Temporarily adjust gear-stepper run current for the duration of a block.

        Args:
            percent: Target current percentage relative to the configured default current.
            reason: Reason text included in diagnostic logging.

        Yields:
            self while the temporary gear-current override is active.
        """
        # Bind the stepper at entry so a block that changes selection still restores the one it
        # changed. Only the outermost wrap applies and restores; inner ones are locked out
        gate = self.gate_selected
        outermost = self._gear_run_current_depth == 0
        prev_percent = self._adjust_gear_current(gate=gate, percent=percent, reason=reason) if outermost else None
        self._gear_run_current_depth += 1
        try:
            yield self
        finally:
            self._gear_run_current_depth -= 1
            if self._gear_run_current_depth == 0:
                self._restore_gear_current(gate=gate, percent=prev_percent)


    def gear_run_current(self, gate=None):
        """
        Run current percentage believed to be applied to a gate's gear stepper.
        """
        return self.drive(gate).run_current_percent()


    def extruder_run_current(self):
        """
        Run current percentage believed to be applied to the selected unit's extruder.
        """
        return self.mmu_unit().extruder_wrapper.run_current_percent()


    def _adjust_gear_current(self, gate=None, percent=100, reason="", restore=False):
        """
        Apply a gear-stepper run-current percentage change when allowed.

        Args:
            gate:    Gate index to operate on. When omitted, the current selection is used.
            percent: Target current percentage relative to the configured default current.
            reason:  Reason text included in diagnostic logging.
            restore: Whether the current-change log message should be phrased as a restore operation.

        Returns:
            int or float: Previously active or currently retained gear-current percentage.
        """
        # Resolve the gate before the drive - the accessors cannot take None
        if gate is None:
            gate = self.gate_selected
        if gate < 0:
            return 100

        drive = self.drive(gate)
        sname = drive.get_name()
        current_percent = drive.run_current_percent()

        if self._gear_run_current_depth:
            return current_percent
        if not (0 < percent < 200):
            return current_percent
        if drive.tmc_obj() is None:
            return current_percent
        if percent == current_percent:
            return current_percent

        if restore:
            msg = "Restoring MMU %s run current to %d%% ({}A)" % (sname, percent)
        else:
            msg = "Modifying MMU %s run current to %d%% ({}A) %s" % (sname, percent, reason)
        target_current = (drive.default_current() * percent) / 100.0
        self._set_tmc_current(sname, target_current, msg)
        drive.set_run_current_percent(percent)
        return current_percent


    def _restore_gear_current(self, gate=None, percent=100):
        """
        Restore gear-stepper run current to a specified percentage.

        Args:
            gate:    Gate index to operate on. When omitted, the current selection is used.
            percent: Target current percentage relative to the configured default current.

        Returns:
            None. Delegates to _adjust_gear_current in restore mode.
        """
        self._adjust_gear_current(gate=gate, percent=percent, restore=True)


    @contextlib.contextmanager
    def wrap_extruder_current(self, percent=100, reason=""):
        """
        Temporarily adjust extruder run current for the duration of a block.

        Args:
            percent: Target current percentage relative to the configured default current.
            reason:  Reason text included in diagnostic logging.

        Yields:
            self while the temporary extruder-current override is active.
        """
        prev_percent = self._adjust_extruder_current(percent, reason)
        try:
            yield self
        finally:
            self._restore_extruder_current(percent=prev_percent)


    def _adjust_extruder_current(self, percent=100, reason="", restore=False):
        """
        Apply an extruder run-current percentage change when allowed.

        Args:
            percent: Target current percentage relative to the configured default current.
            reason:  Reason text included in diagnostic logging.
            restore: Whether the current-change log message should be phrased as a restore operation.

        Returns:
            int or float: Previously active or currently retained extruder-current percentage.
        """
        wrapper = self.mmu_unit().extruder_wrapper
        current_percent = wrapper.run_current_percent()

        if not (0 < percent < 200):
            return current_percent
        if wrapper.extruder_tmc_obj() is None:
            return current_percent
        if percent == current_percent:
            return current_percent

        sname = wrapper.extruder_name()
        if restore:
            msg = "Restoring extruder stepper %s run current to %d%% ({}A)" % (sname, percent)
        else:
            msg = "Modifying extruder stepper %s run current to %d%% ({}A) %s" % (sname, percent, reason)
        target_current = (wrapper.extruder_default_current() * percent) / 100.0
        self._set_tmc_current(sname, target_current, msg)
        wrapper.set_run_current_percent(percent)
        return current_percent


    def _restore_extruder_current(self, percent=100):
        """
        Restore extruder run current to a specified percentage.

        Args:
            percent: Target current percentage relative to the configured default current.

        Returns:
            None. Delegates to _adjust_extruder_current in restore mode.
        """
        self._adjust_extruder_current(percent=percent, restore=True)


    @contextlib.contextmanager
    def wrap_cut_axis_current(self, steppers, percent=100):
        """
        Temporarily scale the run current of toolhead axis steppers for a cutting block,
        restoring the original currents even if the block raises.

        Args:
            steppers: Stepper names (e.g. "stepper_x"). Ones without a TMC section are skipped.
            percent:  Percentage of each stepper's current run current to apply (100 to disable).

        Yields:
            self while the temporary current override is active.
        """
        saved = {}
        try:
            percent = float(percent)
            if percent > 0 and percent != 100:
                eventtime = self.reactor.monotonic()
                for stepper in dict.fromkeys(steppers): # A repeated name must not compound the boost
                    for chip in TMC_CHIPS:
                        tmc = self.printer.lookup_object("%s %s" % (chip, stepper), None)
                        if tmc is not None:
                            run_current = tmc.get_status(eventtime)['run_current']
                            saved[stepper] = run_current
                            self._set_tmc_current(stepper, run_current * percent / 100.,
                                                  "Modifying %s run current to %d%% ({}A) for cutting" % (stepper, percent))
                            break
            yield self
        finally:
            for stepper, run_current in saved.items():
                self._set_tmc_current(stepper, run_current, "Restoring %s run current to {}A" % stepper)


    def _set_tmc_current(self, stepper, run_current, msg):
        """
        Send the low-level command that updates a stepper driver current.

        Args:
            stepper:     Stepper name to pass to the low-level current command.
            run_current: Absolute current value to apply to the driver.
            msg: Format  string used when logging the current change.

        Returns:
            None. Logs and dispatches the low-level current command.
        """
        self.log_info(msg.format("%.2f" % run_current))
        self.run_gcode_script("SET_TMC_CURRENT STEPPER=%s CURRENT=%.2f" % (stepper, run_current))


# -----------------------------------------------------------------------------------------------------------
# Pressure Advance Control
# -----------------------------------------------------------------------------------------------------------

    @contextlib.contextmanager
    def _wrap_pressure_advance(self, pa=0, reason=""):
        """
        Temporarily override pressure advance for a block and restore it afterward.

        Args:
            pa: Pressure advance value to apply temporarily or permanently.
            reason: Reason text included in diagnostic logging.

        Yields:
            self while the temporary pressure-advance override is active.
        """
        extruder = self.toolhead.get_extruder()
        initial_pa = extruder.get_status(0).get('pressure_advance')

        if initial_pa is None:
            yield self
            return

        changed = reason and initial_pa != pa

        if not initial_pa:
            self.log_debug(
                "Pressure advance was already 0 when setting it %s. If this is unexpected, look for a "
                "SET_PRESSURE_ADVANCE in slicer gcode or macros (e.g. wipe tower) that isn't restored"
                % (reason or "temporarily")
            )

        try:
            if changed:
                self.log_info("Setting pressure advance %s: %.4f" % (reason, pa))
            self._set_pressure_advance(pa)

            yield self

        finally:
            if changed:
                self.log_info("Restoring pressure advance: %.4f" % initial_pa)
            self._set_pressure_advance(initial_pa)


    def _set_pressure_advance(self, pa):
        """
        Send the low-level command that updates pressure advance.

        Args:
            pa: Pressure advance value to apply temporarily or permanently.

        Returns:
            None. Dispatches the low-level pressure-advance command.
        """
        self.run_gcode_script("SET_PRESSURE_ADVANCE ADVANCE=%.4f QUIET=1" % pa)
