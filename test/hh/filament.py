# Happy Hare test harness - a 1-D filament path model.
#
# Enough physics to make Happy Hare's LOADING/UNLOADING SEQUENCING run: gate homing,
# parking, preload, and the NFC jog scan. Deliberately NOT a motion simulator - there
# is no acceleration, no step generation and no trapq. Those belong to the optional
# real-Klipper tier; what is under test here is HH's choreography.
#
# COORDINATES. One scalar per gate: the position of the filament's leading edge (the
# "tip") along that gate's path, in mm, measured so that 0 is the gate's homing
# sensor. Negative is back toward the spool, positive is forward toward the extruder.
#
#   spool ... entry(-150) [GEAR] park(-100) ... exit(0) shared_exit(+10) ... extruder(+700)
#                   |                  |            |
#   tip ----------->                                    (moves right when loading)
#
#   Parked at -100 the entry switch is COVERED - the filament runs back through it to the
#   spool, which is the only way the gear can still grip it. Pushing filament past -150 is
#   an insert, and only a user can do that: the gear is downstream of the switch.
#
# SENSOR SEMANTICS. Filament occupies the span [tail, tip], so a switch at position P
# reads triggered exactly when tail <= P <= tip. Loading trips sensors in ascending order,
# unloading clears them in descending order.
#
# The TAIL is normally -infinity: filament runs back to an attached spool, so anything
# behind the tip is filament. exhaust() gives a gate a finite tail, which is what a
# RUNOUT physically is - the end of the filament passes the gate and the sensors behind
# the tip go clear while the tip is still downstream. Without a tail every runout looks
# like a clog to Happy Hare, because the gate sensor never releases.
#
# AXIS vs PATH. A homing move is expressed on the gear axis, and HH resets that axis
# to `forcepos` at the start of every homing move (extras/mmu_stepper.py:424), so axis
# positions are RELATIVE and cannot be used as a path coordinate. The model therefore
# only ever consumes displacements (target - start), which is direction-correct and
# immune to the axis being re-zeroed.
#
# This file may be distributed under the terms of the GNU GPLv3 license.

import logging

# Logical sensor name -> path position (mm). Chosen to be consistent with the shipped
# BoxTurtle defaults: gate_homing_endstop is mmu_exit, gate_parking_distance is -100 and
# gate_final_eject_distance is 100 (installer/mmu_types/Kconfig.box_turtle:97-104).
#
# THE ENTRY SWITCH IS UPSTREAM OF THE GEAR, and those two shipped distances pin where it
# has to go to within 100mm:
#
#   entry < -100  A parked filament must still be gripped, so it necessarily runs back
#                 through the switch to the spool - parked means entry COVERED. Happy
#                 Hare relies on this: mmu_gate_maps.validate_gate_status forces a
#                 non-EMPTY gate to GATE_EMPTY when entry reads clear, so a layout where
#                 parking uncovers it demotes every gate the moment that runs.
#   entry > -200  Eject retracts 100mm PAST park precisely to release the filament from
#                 the gear, and homes against the entry switch going clear
#                 (_eject_from_gate, mmu_filament_movement.py:920-929). Put the switch
#                 outside that reach and the homing move can never trigger.
#
# -150 sits in the middle. The consequence that matters for the rest of the suite: no
# MMU-commanded move ever crosses this switch. Loading, preloading and the NFC jog all
# live between -100 and the extruder. Only a user insertion (or a spool running out, via
# exhaust()) can change its state - which is exactly the real machine.
#
# Machines whose gear turns the spool (ViViD, QIDI Box) scan much further back than -100,
# so their profiles move the switch upstream to match - see Profile.filament_layout.
#
# This was previously inverted - entry at -50, i.e. between park and the gate - on the
# reasoning that HH's preload tail marks a gate GATE_UNKNOWN when entry is still covered
# afterwards. That tail is inside `except MmuError` (mmu_filament_movement.py:180-189)
# and cannot fire on a successful preload, so it never justified the geometry. What the
# inverted layout did produce was a stream of phantom insert events from the MMU's own
# moves, and the nested preloads that followed them.
DEFAULT_LAYOUT = {
    'mmu_pre_gate': -150.0,     # v3 alias: the SAME switch as mmu_entry, so same position
    'mmu_entry': -150.0,        # covered when parked at -100; upstream of the gear
    'mmu_gate': 0.0,            # alternative gate sensor name
    'mmu_exit': 0.0,            # BoxTurtle's gate_homing_endstop
    'mmu_nfc': -80.0,           # per-gate reader, reachable from park within the jog window
    'mmu_shared_exit': 10.0,
    # The encoder wheel, just past the gate - where ERCF-style machines put it. It is
    # NOT a switch: nothing in sensor_names() ever resolves to it (Happy Hare registers
    # the encoder's derived sensor as 'encoder', which position() deliberately does not
    # match), so the model never drives it. It is here purely as the point whose
    # COVERAGE decides whether a move turns the encoder wheel - see travel_over().
    'mmu_encoder': 20.0,
    'extruder_entry': 700.0,
    # Happy Hare registers the extruder-entry switch as plain 'extruder' (it arrives as
    # 'default:extruder'), so WITHOUT this alias position() returns None for it, bind() leaves
    # it out, and the sensor is never driven by the model - it just reads empty forever. That
    # reads to HH as a contradiction the moment the toolhead sensor trips:
    #
    #   "Toolhead or extruder sensor failure. Extruder sensor reports no filament but
    #    toolhead sensor is still triggered."
    #
    # extruder_entry is the gear datum. Bootstrap places the optional entry sensor
    # upstream using toolhead_entry_to_extruder; the default offset is zero.
    'extruder': 700.0,
    'toolhead': 740.0,
    # Fallback for machines without the dynamically modelled, tension-sprung switch
    # buffer. configure_buffers() moves this landmark to the centered compression switch
    # for the common two-switch design.
    'filament_compression': 700.0,
}

# Where a filament tip sits in each notional state
TIP_ABSENT = -10000.0           # no filament anywhere near this gate
# How far inside its threshold a buffer's physical switch lets go. None unless /buffer HYSTERESIS gives one:
# a switch that lets go where it closed makes a test's outcome easy to predict
SWITCH_HYSTERESIS = 0.0
TIP_PARKED = -100.0             # gate_parking_distance for BoxTurtle
TIP_PRESENTED = -180.0          # offered to the MMU, not yet past the entry switch (-150)

# Where the MMU gear is when the layout has no 'mmu_gear' (see FilamentPath.gear_position): this far
# inside the entry switch, or on a unit with one gear and a selector this far behind a parked tip
GEAR_PAST_ENTRY = 10.0
GEAR_BEHIND_PARK = 5.0

# A tag travels with the filament this far behind the tip.
DEFAULT_TAG_OFFSET = 0.0
# Half-width of the NFC read zone: a tag is detectable within +/- this of the reader.
DEFAULT_TAG_WINDOW = 15.0



class Tag:
    """An RFID tag riding on a gate's filament."""

    def __init__(self, uid, metadata=None, offset=DEFAULT_TAG_OFFSET):
        self.uid = uid
        self.metadata = dict(metadata or {})
        self.offset = offset

    def __repr__(self):
        return 'Tag(%r)' % (self.uid,)


class Feed:
    """What a gate's gear and extruder really feed of a synced move - FilamentPath.set_feed()."""

    def __init__(self, true_rd):
        self.gear = 1.
        self.extruder = 1.
        self.true_rd = true_rd              # the gear rotation distance that feeds 1:1

    def __repr__(self):
        return 'Feed(gear=%g, extruder=%g)' % (self.gear, self.extruder)


class FilamentPath:
    """
    Per-gate filament positions plus the sensor geometry, with a hook to push sensor
    state changes back into Happy Hare through its real callbacks.
    """

    # Compression an unbuffered bowden takes when the gear pushes into stationary extruder
    # gears; beyond it the gear slips, so the filament (and an encoder on it) stops
    BOWDEN_SLACK = 5.0

    def __init__(self, num_gates, layout=None, set_sensor=None,
                 tag_window=DEFAULT_TAG_WINDOW):
        self.num_gates = num_gates
        # The bypass has the slot after the last gate: filament fed to the extruder by hand
        self.bypass = num_gates
        self.layout = dict(DEFAULT_LAYOUT)
        if layout:
            self.layout.update(layout)
        self.tip = [TIP_ABSENT] * (num_gates + 1)
        # -inf: filament runs back to an attached spool. exhaust() makes it finite.
        self.tail = [float('-inf')] * (num_gates + 1)
        # {unit name: (first_gate, num_gates)}, filled in by the Session. Empty means
        # single-unit, in which case gates_visible_to() falls back to every gate as before.
        self.units = {}
        # {unit name: {landmark: position}} for units whose geometry differs from `layout`
        self.unit_layout = {}
        # gate -> (endstop landmark, distance) placing the encoder from a gate's configuration, or None
        self.encoder_offset = None
        self.tags = {}                  # gate -> Tag
        self.forced = {}                # sensor name -> state it is held in, whatever the filament does
        self.tag_window = tag_window
        self._set_sensor = set_sensor
        self.history = []               # [(gate, delta, reason)] for debugging
        # Called as obs(gate, delta, start_tip, start_tail) after every move. Used by
        # the Session to turn filament travel into encoder pulses; a switch cannot
        # express that, because an encoder reports MOTION rather than presence.
        self.observers = []
        # Unit-qualified physical buffer geometry from the real MmuBuffer objects.
        # Switch and proportional buffers share travel and spring-rest positions.
        self.buffers = {}
        self.switch_hysteresis = {}     # buffer name -> mm, where /buffer HYSTERESIS has set one
        self._selected_gate = None
        self._drive_mode = None
        self._set_buffer_value = None
        self._gripped = lambda gate: False
        # gate -> (lo, hi): a jam the tip can't move past. The gear slips against it, so the
        # filament (and an encoder on it) stops while the motor keeps turning
        self.jams = {}
        self._extruder_position = lambda gate: self.layout['extruder_entry']
        self._nozzle_position = lambda gate: float('inf')
        self._residual_filament = lambda gate: 0.
        self.unabsorbed = [0.] * (num_gates + 1)
        self.pulled = [0.] * (num_gates + 1)    # How far the gear has pulled a filament the extruder holds
        # gate -> Feed: how much of a synced move the gear and the extruder really feed. A gate
        # without one feeds exactly what is commanded at both ends, whatever the gear's
        # rotation distance - see set_feed()
        self.feed = {}
        self._gear_rd = lambda gate: (1., 1.)   # (calibrated, set on the stepper now)
        self.taut = [0.] * (num_gates + 1)      # Tension left in a filament cut while the gear held it taut
        # A motor moves only filament it holds - see enforce_grip() to turn that off or move the gear
        self.grip = True
        self.gear = None                        # A test's own place for the MMU gear - see gear_position()
        self._default_gear = None               # gate -> where its unit's gear is, when a session knows

    def slot(self, gate):
        """The model's index for one of Happy Hare's gates: the bypass (-2) has its own, no gate has none."""
        if gate == -2:
            return self.bypass
        return gate if gate is not None and gate >= 0 else None

    def hh_gate(self, slot):
        """Happy Hare's gate for one of the model's."""
        return -2 if slot == self.bypass else slot

    def _feed_bypass(self, gate, delta):
        """Nothing at the MMU feeds the bypass: a hand holds its filament up to the gears for a feed."""
        if gate != self.bypass:
            self.take_out_bypass()
        elif delta > 0 and self.tip[gate] < self._extruder_position(gate):
            self.tip[gate] = self._extruder_position(gate)

    def take_out_bypass(self):
        """A hand takes the unloaded bypass filament out before another gate is used."""
        if self.tip[self.bypass] <= self._extruder_position(self.bypass):
            self.tip[self.bypass] = TIP_ABSENT

    def configure_buffers(self, units, selected_gate=None, drive_mode=None, gripped=None):
        """Import the physical buffer travel configured for each MMU unit."""
        self._selected_gate = selected_gate
        self._drive_mode = drive_mode
        self._gripped = gripped or (lambda gate: False)
        for unit in units:
            buffer = getattr(unit, 'buffer', None)
            if buffer is None:
                continue
            maxrange = float(getattr(buffer, 'buffer_maxrange', 0.))
            if maxrange <= 0.:
                continue
            prefix = getattr(buffer, 'name', unit.name)
            if prefix in self.buffers:
                continue
            gates = tuple(
                gate
                for connected in getattr(buffer, 'connected_units', (unit,))
                for gate in range(connected.first_gate,
                                  connected.first_gate + connected.num_gates)
            )
            # Compression starts at the gears; the entry sensor may be upstream.
            entry = self._extruder_position(unit.first_gate)
            sensor_range = min(maxrange, max(0., float(getattr(buffer, 'buffer_range', maxrange))))
            spring = getattr(buffer, 'buffer_spring_state', 'none')
            from extras.mmu.unit.mmu_buffer import SPRING_STATES
            spring_value = SPRING_STATES.get(spring, spring)
            spring_value = spring_value if isinstance(spring_value, (int, float)) else 0
            rest = maxrange * (spring_value + 1) / 2
            proportional = getattr(buffer, 'proportional_sensor', None) is not None
            self.buffers[prefix] = {
                'gates': gates,
                'entry': entry,
                'compression': entry + (maxrange + sensor_range) / 2 - rest,
                'compression_travel': (maxrange + sensor_range) / 2,
                'tension_travel': (maxrange - sensor_range) / 2,
                'range': sensor_range,
                'rest': rest,
                'proportional': proportional,
                # A proportional buffer's switches are virtual: their release is the sensor's own
                'hysteresis': 0. if proportional else self.switch_hysteresis.get(prefix, SWITCH_HYSTERESIS),
                'virtual_switches': {
                    '%s:filament_%s' % (prefix, kind)
                    for kind in ('tension', 'compression')
                    if getattr(getattr(buffer, 'proportional_sensor', None),
                               '%s_vsensor' % kind, None) is not None
                },
                'maxrange': maxrange,
                'travel': {gate: rest for gate in gates},
                'contact': {gate: False for gate in gates},
                'switch_state': {gate: {} for gate in gates},
                'excess': {gate: 0. for gate in gates},
            }

        # The console's path legend reads the unqualified layout. A shared path can
        # only draw one landmark, so use the first configured buffer as its representative.
        configured_buffers = list(self.buffers.values())
        if configured_buffers:
            first = configured_buffers[0]
            self.layout['filament_compression'] = first['compression']
        return self

    # -- setup -------------------------------------------------------------
    def jam(self, gate, ahead=None, behind=None):
        """
        Jam a gate's filament: it can't advance past `ahead` or retract past `behind`
        (positions, as for the tip). The gear keeps turning but slips, as on a notched or
        snagged filament. Clear with unjam().
        """
        self.jams[gate] = (float('-inf') if behind is None else behind,
                           float('inf') if ahead is None else ahead)

    def unjam(self, gate):
        self.jams.pop(gate, None)

    def enforce_grip(self, gear=None, enable=True):
        """
        Make a motor move only filament it holds: the MMU gear while the filament spans it
        (tail <= gear <= tip), the extruder while it spans the extruder gears, a synced move
        while it spans either. A move stops where the last grip is lost and picks up a grip it
        reaches, so an extruder can push a runout's end back to the gear only as far as its own
        grip lasts.

        This is how every model starts. `enable=False` turns it off, and the gear then turns any
        filament of the selected gate, even one whose end a runout has carried past it. `gear`
        puts the gear somewhere of the test's choosing, as a path position; None leaves it where
        gear_position() finds it.
        """
        self.grip = bool(enable)
        self.gear = gear
        return self

    def gear_position(self, gate):
        """
        Where the MMU gear grips this gate's filament. In order: what a test gave enforce_grip(),
        the layout's 'mmu_gear', then what the session works out from the unit (see
        Session._default_gear). A bare model has it GEAR_PAST_ENTRY inside the entry switch.
        """
        if self.gear is not None:
            return float(self.gear)
        if gate is not None and gate != self.bypass:
            for unit, (first, count) in self.units.items():
                if first <= gate < first + count and 'mmu_gear' in self.unit_layout.get(unit, {}):
                    return self.unit_layout[unit]['mmu_gear']
        if 'mmu_gear' in self.layout:
            return self.layout['mmu_gear']
        if self._default_gear is not None:
            return self._default_gear(gate)
        return self.landmark('mmu_entry', gate) + GEAR_PAST_ENTRY

    def gripped_travel(self, gate, delta, mode):
        """
        How far of a `delta` move the motors of `mode` carry this gate's filament: all of it
        unless enforce_grip() is on. Nothing at the MMU holds the bypass, so it is left alone.
        """
        if not self.grip or gate == self.bypass or not delta:
            return delta
        grips = []
        tip, tail = self.tip[gate], self.tail[gate]
        if mode != 'extruder':
            gear = self.gear_position(gate)
            # A filament offered at the gate is fed to the gear by whoever is loading it: a tip
            # past the entry switch but short of the gear is carried onto it by a forward move
            if delta > 0 and tail < tip < gear and tip >= self.landmark('mmu_entry', gate):
                gear = tip
            grips.append(gear)
        if mode != 'gear':
            grips.append(self._extruder_position(gate))
        forward = delta > 0
        remaining, moved = abs(delta), 0.
        for _ in range(2 * len(grips) + 1):     # Each grip can be reached once and lost once
            if remaining <= 1e-9:
                break
            held, events = False, []
            for at in grips:
                # A grip at the very end of the filament holds it only for a move further onto it
                ahead = (tip >= at) if forward else (tip > at)
                behind = (tail < at) if forward else (tail <= at)
                if ahead and behind:
                    held = True
                    events.append(at - tail if forward else tip - at)       # until it lets go
                elif behind if forward else ahead:
                    events.append(at - tip if forward else tail - at)       # until it is reached
            if not held:
                break
            step = min([remaining] + [e for e in events if e > 1e-9])
            moved += step
            remaining -= step
            tip += step if forward else -step
            tail += step if forward else -step
        return moved if forward else -moved

    def set_feed(self, gate, gear=None, extruder=None):
        """
        Make a gate's synced moves feed `gear` x and `extruder` x what is commanded: a spool
        that drags (gear < 1), a gear that over-feeds (> 1), a tangle (gear 0), a clogged
        nozzle (extruder 0). The difference goes into the buffer, or into the slack of an
        unbuffered bowden, and what passes an encoder is what the gear really fed.

        From then on the gear's rotation distance counts too: the gate's calibrated one is
        taken as the true one, and a stepper set to a longer one turns, and feeds, less. That
        is what closes the loop with sync feedback. Not the one in force now, which sync
        feedback has usually stepped away already (a two-level buffer always has), and which
        would leave no correction to make. Clear with clear_feed().
        """
        feed = self.feed.get(gate)
        if feed is None:
            feed = self.feed[gate] = Feed(self._gear_rd(gate)[0])
        if gear is not None:
            feed.gear = float(gear)
        if extruder is not None:
            feed.extruder = float(extruder)
        return feed

    def clear_feed(self, gate=None):
        for held in list(self.feed):
            if gate is None or held == gate:
                del self.feed[held]

    def _pulled_by_extruder(self, gate, delta):
        """With the gear free only the extruder pulls: what it can take and the spool gives."""
        feed = self.feed[gate]
        return delta * feed.extruder * min(1., feed.gear)

    @staticmethod
    def _fed_by_gear(delta, error, stored):
        """
        What passes an encoder in a synced move that left `stored` more in the buffer. A gear
        feeding too little is all there is, however hard the extruder pulls; one feeding too
        much slips once nothing more can be stored.
        """
        if error[0] < 0. < delta:
            return delta * (error[0] + error[1])
        return delta*error[1] + stored

    def _feed_error(self, gate):
        """(share of a synced move left in the buffer, share the extruder takes), or None."""
        feed = self.feed.get(gate)
        if feed is None:
            return None
        rd = self._gear_rd(gate)[1]
        gear = feed.gear * (feed.true_rd / rd if rd > 0. else 1.)
        return gear - feed.extruder, feed.extruder

    def place(self, gate, position, sync=True):
        """Put a gate's filament tip at an absolute path position."""
        self.tip[gate] = float(position)
        self.unabsorbed[gate] = 0.
        for geometry in self.buffers.values():
            if gate in geometry['travel']:
                # Absolute placement says where the filament is along the path, not
                # whether it is pushing against the extruder. A compression-home or confirmed extruder grip
                # establishes that contact and stores subsequent relative motion.
                geometry['travel'][gate] = geometry['rest']
                geometry['excess'][gate] = 0.
                geometry['contact'][gate] = False
                geometry['switch_state'][gate].clear()
        if sync:
            self.sync(gate)
        return self

    def exhaust(self, gate, at=None, sync=True):
        """
        The spool has run out: give this gate's filament a finite tail so the sensors
        behind the tip go clear.

        Defaults to just past the gate sensor, which is the moment Happy Hare can tell a
        runout from a clog - the gate sensor releases while filament is still gripped
        downstream. Without this, _runout() sees filament still present and reports
        "a clog/tangle has been detected and requires manual intervention".
        """
        if at is None:
            at = self.layout.get('mmu_exit', 0.0) + 1.0
        self.tail[gate] = float(at)
        if sync:
            self.sync(gate)
        return self

    def exhaust_at_entry(self, gate, sync=True):
        """
        The spool has run out and its end has just passed the entry switch, short of the gear:
        the runout an entry sensor sees, with the gear still holding the filament so that it
        can be unloaded. exhaust() alone puts the end past the gate sensor, which is past the
        gear and no further than an extruder can push back on only some machines.
        """
        return self.exhaust(gate, at=(self.landmark('mmu_entry', gate) + self.gear_position(gate)) / 2., sync=sync)

    def refill(self, gate, sync=True):
        """Undo exhaust(): filament runs back to a spool again."""
        self.tail[gate] = float('-inf')
        if sync:
            self.sync(gate)
        return self

    def present(self, gate, sync=True):
        """Offer filament to a gate (not yet past the entry switch)."""
        return self.place(gate, TIP_PRESENTED, sync=sync)

    def park(self, gate, sync=True):
        """Filament parked at the gate, as after a successful preload."""
        return self.place(gate, TIP_PARKED, sync=sync)

    def remove(self, gate, sync=True):
        return self.place(gate, TIP_ABSENT, sync=sync)

    def attach_tag(self, gate, uid, metadata=None, offset=DEFAULT_TAG_OFFSET):
        self.tags[gate] = Tag(uid, metadata, offset)
        return self

    # -- queries -----------------------------------------------------------
    def position(self, name):
        """Path position of a logical sensor name, accepting qualified names."""
        geometry = self._buffer_geometry(name)
        if geometry is not None:
            bare = name.split(':')[-1]
            if bare == 'filament_tension':
                return geometry['entry']
            if bare == 'filament_compression':
                return geometry['compression']
        bare = name.split(':')[-1]
        # Strip a trailing per-gate index: mmu_exit_2 -> mmu_exit
        if bare in self.layout:
            return self.landmark(bare, self.gate_of(name))
        head = bare.rsplit('_', 1)[0]
        if head in self.layout:
            return self.landmark(head, self.gate_of(name))
        return None

    def landmark(self, key, gate=None):
        """Position of a layout landmark as the unit owning `gate` has it."""
        placed = self.encoder_offset(gate) if key == 'mmu_encoder' and self.encoder_offset else None
        if placed:
            return self.landmark(placed[0], gate) + placed[1]
        if gate is not None:
            for unit, (first, count) in self.units.items():
                if first <= gate < first + count:
                    return self.unit_layout.get(unit, {}).get(key, self.layout[key])
        return self.layout[key]

    def models_sensor(self, name):
        """Whether a registered sensor is owned by the dynamic buffer model."""
        return (name.split(':')[-1] in ('filament_tension', 'filament_compression')
                and self._buffer_geometry(name) is not None)

    def _buffer_geometry(self, name):
        bare = name.split(':')[-1]
        if bare not in ('filament_tension', 'filament_compression'):
            return None
        if ':' in name:
            return self.buffers.get(name.split(':')[0])
        if len(self.buffers) == 1:
            return next(iter(self.buffers.values()))
        return None

    def _buffer_gate(self, geometry, gate=None):
        gates = geometry['gates']
        if gate is not None and gate in gates:
            return gate
        if self._selected_gate is not None:
            selected = self._selected_gate()
            if selected in gates:
                return selected
        # At startup no gate need be selected. Prefer a non-empty lane if one exists;
        # otherwise the resting spring state is the same whichever lane represents it.
        return max(gates, key=lambda g: self.tip[g])

    def _buffer_triggered(self, name, gate=None):
        geometry = self._buffer_geometry(name)
        if geometry is None:
            return None
        gate = self._buffer_gate(geometry, gate)
        travel = geometry['travel'][gate]
        tension = name.split(':')[-1] == 'filament_tension'
        threshold = geometry['tension_travel' if tension else 'compression_travel']
        states = geometry['switch_state'][gate]
        latched = states.get(name, False)
        # Physical buffer switches release inside their activation threshold.
        # Proportional buffers use their configured ADC/virtual-switch behavior.
        hysteresis = geometry['hysteresis']
        if tension:
            triggered = travel < threshold+hysteresis-1e-9 if latched and hysteresis else travel <= threshold+1e-9
        else:
            triggered = travel > threshold-hysteresis+1e-9 if latched and hysteresis else travel+1e-9 >= threshold
        states[name] = triggered
        return triggered

    def gate_of(self, name):
        """Gate index encoded in a per-gate sensor name, or None."""
        tail = name.split(':')[-1].rsplit('_', 1)
        if len(tail) == 2 and tail[1].isdigit():
            return int(tail[1])
        return None

    def gates_visible_to(self, name):
        """
        Which gates a sensor can possibly see.

        Three cases, narrowest first:

        1. A per-gate name (mmu_exit_7) sees that gate alone.
        2. A UNIT-QUALIFIED name (unit0:mmu_shared_exit) sees only that unit's gates. Without
           this a unit-scoped sensor fell through to "every gate on the machine", so on a
           multi-unit printer unit0's shared-exit switch read TRIGGERED whenever unit1 had
           filament loaded - while every one of unit0's own gates was empty. Harmless on a
           one-unit machine, which is why it went unnoticed; `units` is populated by the
           Session and empty for a single-unit session, so behavior there is unchanged.
        3. Anything else (default:toolhead, and the extruder/compression sensors) is genuinely
           printer-wide and sees every gate. The toolhead's own sensors see the bypass as well.
        """
        gate = self.gate_of(name)
        if gate is not None:
            return (gate,)
        unit = name.split(':')[0] if ':' in name else None
        span = self.units.get(unit)
        if span is not None:
            first, count = span
            return range(first, first + count)
        toolhead = name.split(':')[-1] in ('extruder', 'toolhead')
        return range(self.num_gates + 1 if toolhead else self.num_gates)

    def triggered(self, name, gate=None):
        """Would this sensor read triggered right now?"""
        if name in self.forced:
            return self.forced[name]
        if self.models_sensor(name):
            return self._buffer_triggered(name, gate)
        position = self.position(name)
        if position is None:
            return None
        target_gate = self.gate_of(name)
        if target_gate is None:
            target_gate = gate
        if target_gate is None:
            # A shared sensor sees any gate IT CAN SEE whose filament spans it
            return any(self.tail[g] <= position <= self.tip[g]
                       for g in self.gates_visible_to(name))
        return self.tail[target_gate] <= position <= self.tip[target_gate]

    def force(self, name, state):
        """
        Hold a sensor in a state the filament does not give it, as a stuck switch would be, until
        release(). Forcing it to what the filament gives it anyway holds nothing.
        """
        self.forced.pop(name, None)
        if self.triggered(name) != bool(state):
            self.forced[name] = bool(state)

    def release(self, name=None, gate=None, sync=True):
        """Let a sensor follow the filament again: the one named, a gate's own, or all of them."""
        for held in list(self.forced):
            if (name is None or held == name) and (gate is None or self.gate_of(held) == gate):
                del self.forced[held]
        if sync:
            self.sync()

    def tag_detected(self, gate):
        reader_pos = self.layout.get('mmu_nfc')
        tag = self.tags.get(gate)
        if tag is None or reader_pos is None:
            return None
        tag_pos = self.tip[gate] - tag.offset
        if abs(tag_pos - reader_pos) <= self.tag_window:
            return tag
        return None

    # -- motion ------------------------------------------------------------
    def trip_distance(self, gate, delta, names, sought=True):
        """
        How far this gate's filament can travel through `delta` before one of `names`
        reaches its SOUGHT state (`sought` mirrors Klipper's `triggered` argument to
        home_start: True = home until the switch closes, False = until it opens).

        Returns (name, distance) with distance >= 0, or None if nothing would trip
        within the move.

        A sensor ALREADY in the sought state trips at distance 0. That is not a
        shortcut - it is what real hardware does, and what the fake MCU_endstop models
        by completing home_start immediately. Skipping such sensors instead made a
        re-home against an already-triggered switch run its full length, which in the
        model looked like shoving 200mm of filament into the bowden.
        """
        if not delta:
            return None
        self._feed_bypass(gate, delta)
        delta = self.gripped_travel(gate, delta, self._motion_mode(gate, ''))
        if not delta:
            return None         # Nothing holds the filament, so no switch can change
        direction = 1.0 if delta > 0 else -1.0
        if gate in self.jams:
            # A jammed filament only reaches what lies before the jam
            lo, hi = self.jams[gate]
            reach = (hi - self.tip[gate]) if direction > 0 else (self.tip[gate] - lo)
            delta = direction * max(0., min(abs(delta), reach))
        best = None
        for name in names:
            if self.models_sensor(name):
                travel = self._buffer_trip_distance(gate, delta, name, sought)
                if travel is not None and (best is None or travel < best[1]):
                    best = (name, travel)
                continue
            position = self.position(name)
            if position is None:
                continue
            owner = self.gate_of(name)
            if owner is not None and owner != gate:
                continue    # another gate's sensor cannot see this filament
            start = self.tip[gate]
            currently = self.tail[gate] <= position <= start
            if currently == bool(sought):
                travel = 0.0                    # already there: completes at once
            elif sought:
                if direction < 0:
                    continue                    # retracting cannot close a switch ahead
                travel = position - start
            else:
                if direction > 0:
                    continue                    # advancing cannot open a switch behind
                # The switch opens as the tip passes back below it; a hair beyond so
                # the `tip >= position` comparison genuinely flips.
                travel = start - position + 1e-6
            if travel <= abs(delta) and (best is None or travel < best[1]):
                best = (name, travel)
        return best

    def _buffer_trip_distance(self, gate, delta, name, sought):
        """Distance to a switch transition in a buffer."""
        current = self._buffer_triggered(name, gate)
        if current == bool(sought):
            return 0.
        geometry = self._buffer_geometry(name)
        start = self.tip[gate]
        release_travel = geometry['hysteresis'] or 1e-6
        if self._gripped(gate) or geometry['contact'][gate]:
            mode = self._drive_mode(gate) if self._drive_mode else 'gear'
            relative = delta if mode == 'gear' else -delta if mode == 'extruder' else 0.
            if not relative:
                return None
            tension = name.endswith('filament_tension')
            target = geometry['tension_travel' if tension else 'compression_travel']
            if not sought:
                target += release_travel if tension else -release_travel
            total = geometry['travel'][gate]+geometry['excess'][gate]
            distance = (target-total)*(1 if relative > 0 else -1)
            return distance if 0 <= distance <= abs(delta) else None
        forward = delta > 0.
        bare = name.split(':')[-1]
        epsilon = 1e-6
        if bare == 'filament_tension':
            if forward and not sought:
                travel = geometry['entry'] - start
            elif not forward and sought:
                travel = start - geometry['entry'] + epsilon
            else:
                return None
        else:
            buffer_travel = geometry['travel'][gate]
            mode = self._drive_mode(gate) if self._drive_mode is not None else 'gear'
            if mode == 'gear':
                if forward and sought:
                    travel = max(0., geometry['entry'] - start) + (
                        geometry['compression_travel'] - buffer_travel)
                elif not forward and not sought:
                    travel = buffer_travel - geometry['compression_travel'] + release_travel
                else:
                    return None
            elif mode == 'extruder':
                if forward and not sought:
                    travel = buffer_travel - geometry['compression_travel'] + release_travel
                elif not forward and sought:
                    travel = geometry['compression_travel'] - buffer_travel
                else:
                    return None
            else:
                return None
        return travel if 0. <= travel <= abs(delta) else None

    def nfc_trip_distance(self, gate, delta):
        """Distance until this gate's tag enters the reader window, or None."""
        reader_pos = self.layout.get('mmu_nfc')
        tag = self.tags.get(gate)
        if not delta or tag is None or reader_pos is None:
            return None
        if self.tag_detected(gate) is not None:
            return 0.0                          # already under the reader
        direction = 1.0 if delta > 0 else -1.0
        tag_pos = self.tip[gate] - tag.offset
        # The near edge of the window, approached from whichever side we are on
        edge = reader_pos - self.tag_window if direction > 0 else reader_pos + self.tag_window
        travel = (edge - tag_pos) * direction
        if 0.0 <= travel <= abs(delta):
            return travel
        return None

    def travel_over(self, position, start_tip, start_tail, delta):
        """
        How much of a `delta` move happens while filament COVERS `position`.

        This is what an encoder measures: the wheel only turns while filament is
        under it, so a move that starts short of the encoder contributes only the
        part after the filament arrives. Modelling it as "moved at all" instead
        would make Happy Hare's `measured > 6.0mm` motion test pass for a gate with
        no filament in it, which is exactly the check under test.

        Direction-blind, like the real hardware: a pulse counter has no quadrature,
        so a retraction produces positive counts too and get_distance() only ever
        grows. Returns a non-negative distance.
        """
        # Filament covers `position` at travel u (signed, along the move) whenever
        # start_tail + u <= position <= start_tip + u, i.e. u in [lo, hi].
        lo = position - start_tip
        hi = position - start_tail          # +inf while a spool is attached
        overlap = min(hi, max(0.0, delta)) - max(lo, min(0.0, delta))
        return max(0.0, overlap)

    def advance(self, gate, delta, reason='', motor_mode=None):
        """Move a gate's filament and push any resulting sensor changes into HH."""
        if not delta:
            return self.tip[gate]
        self._feed_bypass(gate, delta)
        start_tip, start_tail = self.tip[gate], self.tail[gate]
        mode = motor_mode or self._motion_mode(gate, reason)
        delta = self.gripped_travel(gate, delta, mode)
        if not delta:
            return self.tip[gate]           # The motor turned on nothing
        buffered = any(gate in geometry['travel'] for geometry in self.buffers.values())
        held = self._gripped(gate) and mode == 'gear'
        if gate in self.jams:
            # A jammed filament only reaches what lies before the jam. Whatever drives it slips,
            # so nothing past that moves: not the tail, and not a buffer
            lo, hi = self.jams[gate]
            delta = max(0., min(delta, hi - start_tip)) if delta > 0 else min(0., max(delta, lo - start_tip))
        self.pulled[gate] = max(0., self.pulled[gate]-delta) if held else 0.
        moved = delta
        if not buffered:
            movement, moved = self._advance_unbuffered(gate, delta, mode)
            self.tip[gate] += movement
            if self.tip[gate] < self._extruder_position(gate):
                self.unabsorbed[gate] = 0.
        else:
            geometry = next(g for g in self.buffers.values() if gate in g['travel'])
            takeup = 0.
            if mode == 'gear' and delta < 0 and not held and start_tip <= self._extruder_position(gate)+1e-6:
                takeup = min(-delta, max(0., geometry['travel'][gate]+geometry['excess'][gate]-geometry['rest']))
            returned = 0.
            if mode == 'gear' and not held:
                # Feeding returns the tension a cut left before the end moves; pulling starts afresh
                returned = min(delta, self.taut[gate]) if delta > 0 else 0.
                self.taut[gate] = self.taut[gate] - returned if delta > 0 else 0.
                # The buffer takes up what is returned
                self._set_buffer_travel(geometry, gate, geometry['travel'][gate]+geometry['excess'][gate]+returned)
            error = self._feed_error(gate) if mode == 'synced' and self._gripped(gate) else None
            stored = geometry['travel'][gate]+geometry['excess'][gate]
            self._advance_buffer(gate, delta-returned, start_tip, mode, error)
            if error:
                moved = self._fed_by_gear(delta, error, geometry['travel'][gate]+geometry['excess'][gate]-stored)
            elif mode == 'extruder' and gate in self.feed and self._gripped(gate):
                moved = self._pulled_by_extruder(gate, delta)
            movement = 0. if held else delta+takeup-returned
            if mode == 'gear' and delta > 0 and not held:
                movement = min(movement,max(0.,self._extruder_position(gate)-start_tip))
            self.tip[gate] += movement
        # Extruded material leaves the nozzle; observers still receive the full feed. The
        # residual filament an unload leaves in the hotend stops the solid filament short of it.
        if delta > 0 and mode in ('extruder','synced','gear+extruder'):
            self.tip[gate] = min(self.tip[gate],
                                 self._nozzle_position(gate) - self._residual_filament(gate))
        self.tail[gate] += delta        # filament moves as one piece
        self.history.append((gate, delta, reason))
        logging.debug('filament: gate %d %+.2f -> %.2f (%s)',
                      gate, delta, self.tip[gate], reason)
        self.sync(gate)
        for observe in self.observers:
            observe(gate, moved, start_tip, start_tail)
        return self.tip[gate]

    def sever(self, gate, position):
        """Cut the filament at a position. An end the extruder no longer holds keeps the tension the gear pulled."""
        self.tip[gate] = position
        if position < self._extruder_position(gate):
            self.taut[gate] = self.pulled[gate]
            if not any(gate in g['travel'] for g in self.buffers.values()):
                self.unabsorbed[gate] = 0.
        self.pulled[gate] = 0.
        self.sync(gate)

    def spring_back(self, gate, distance):
        """Release some of a cut end's tension: the end, and any buffer, move back by it."""
        self.taut[gate] -= distance
        self.tip[gate] -= distance
        geometry = next((g for g in self.buffers.values() if gate in g['travel']), None)
        if geometry:
            self._set_buffer_travel(geometry, gate, geometry['travel'][gate]+geometry['excess'][gate]+distance)
        self.sync(gate)

    def _motion_mode(self, gate, reason):
        mode = self._drive_mode(gate) if self._drive_mode else 'gear'
        # Unsynced G1 extrusion still drives the extruder, not the MMU gear.
        return 'extruder' if reason == 'toolhead extrusion' and mode == 'gear' else mode

    def _set_buffer_travel(self, geometry, gate, displacement):
        """Clamp physical travel without losing displacement beyond either stop."""
        travel = min(geometry['maxrange'], max(0., displacement))
        geometry['travel'][gate] = travel
        geometry['excess'][gate] = displacement-travel
        self.unabsorbed[gate] = displacement-travel

    def _advance_unbuffered(self, gate, delta, mode):
        """
        Only filament constrained by the extruder can store relative feed. Returns how far the
        tip moves and how far the filament upstream of any compression does.
        """
        if self._gripped(gate):
            error = self._feed_error(gate) if mode == 'synced' else None
            if error:
                # Beyond the slack the gear slips (or the filament is dragged through it)
                stored = self.unabsorbed[gate]
                self.unabsorbed[gate] = max(-self.BOWDEN_SLACK, min(
                    self.BOWDEN_SLACK, stored + delta*error[0]))
                return delta, self._fed_by_gear(delta, error, self.unabsorbed[gate]-stored)
            relative = delta if mode == 'gear' else -delta if mode == 'extruder' else 0.
            self.unabsorbed[gate] += relative
            if mode == 'extruder' and gate in self.feed:
                return delta, self._pulled_by_extruder(gate, delta)
            return (0. if mode == 'gear' else delta), delta
        entry = self._extruder_position(gate)
        returned = 0.
        if mode == 'gear':
            # Feeding returns the tension before the end moves; pulling starts afresh
            returned = min(delta, self.taut[gate]) if delta > 0 else 0.
            self.taut[gate] = self.taut[gate] - returned if delta > 0 else 0.
            delta -= returned
            if not delta:
                return 0., returned
        if mode == 'gear' and self.tail[gate] <= entry and self.tip[gate] <= entry:
            # Compression against stationary gears is released before withdrawing.
            stored = max(0., self.unabsorbed[gate]) if self.tip[gate] >= entry else 0.
            available = delta + stored
            if self.tip[gate] + available >= entry:
                self.unabsorbed[gate] = min(self.tip[gate] + available - entry, self.BOWDEN_SLACK)
                movement = entry - self.tip[gate]
            else:
                self.unabsorbed[gate] = 0.
                movement = available
            return movement, returned + movement + self.unabsorbed[gate] - stored
        self.unabsorbed[gate] = 0.
        if mode == 'extruder' and delta > 0 and self.tip[gate] < entry:
            return 0., 0.       # The extruder feeds nothing it does not hold
        return delta, returned + delta

    def _advance_buffer(self, gate, delta, start_tip, mode, error=None):
        """Store relative gear/extruder travel in a buffer."""
        if self._gripped(gate):
            geometry = next(g for g in self.buffers.values() if gate in g['travel'])
            # Gear-only motion cannot pull a tip out of the extruder grip.
            released = max(0., self._extruder_position(gate)-(start_tip+delta)) if delta < 0 and mode != 'gear' else 0.
            held_delta = delta+released
            relative = held_delta if mode == 'gear' else -held_delta if mode == 'extruder' else 0.
            total = geometry['travel'][gate]+geometry['excess'][gate]+relative
            if error:
                # Against either stop the gear slips (or the filament is dragged through it)
                total = max(-self.BOWDEN_SLACK, min(geometry['maxrange']+self.BOWDEN_SLACK,
                                                    total + held_delta*error[0]))
            if released:
                rest = geometry['rest']
                total += max(-released, min(released, rest-total))
            self._set_buffer_travel(geometry, gate, total)
            geometry['contact'][gate] = not released
            return
        geometry = next(g for g in self.buffers.values() if gate in g['travel'])
        if delta < 0 and start_tip <= self._extruder_position(gate)+1e-6 and (mode == 'gear' or not geometry['contact'][gate]):
            total = geometry['travel'][gate]+geometry['excess'][gate]
            total += max(delta, min(-delta, geometry['rest']-total))
            geometry['contact'][gate] = False
            self._set_buffer_travel(geometry, gate, total)
            return
        if self.tip[gate] < self.layout['extruder_entry']:
            self.unabsorbed[gate] = 0.
        for geometry in self.buffers.values():
            if gate not in geometry['travel']:
                continue
            travel = geometry['travel'][gate] + geometry['excess'][gate]
            contact = geometry['contact'][gate]
            if mode == 'gear':
                if delta > 0.:
                    travel += max(0.,start_tip+delta-max(start_tip,geometry['entry']))
                    contact = start_tip+delta >= geometry['entry']
                elif contact:
                    travel += delta
            elif mode == 'extruder' and contact:
                travel -= delta
            if not contact and not self.taut[gate]:
                travel = geometry['rest']
            # Equal gear/extruder motion transports filament without changing the buffer.
            self._set_buffer_travel(geometry, gate, travel)
            if start_tip + delta < geometry['entry']:
                contact = False
                if not self.taut[gate]:
                    self._set_buffer_travel(geometry, gate, geometry['rest'])
            geometry['contact'][gate] = contact

    # -- pushing state into Happy Hare -------------------------------------
    def sync(self, gate=None):
        """
        Drive every sensor whose modelled state differs from what HH believes, through
        HH's real button callbacks (never by poking filament_present).
        """
        if self._set_buffer_value is not None:
            for name, geometry in self.buffers.items():
                if not geometry['proportional'] or (gate is not None and gate not in geometry['gates']):
                    continue
                active = self._buffer_gate(geometry, gate)
                value = (2*geometry['travel'][active]-geometry['maxrange']) / max(geometry['range'], 1e-9)
                self._set_buffer_value(name, max(-1., min(1., value)))
        if self._set_sensor is None:
            return
        gates = range(self.num_gates) if gate is None else [gate]
        for name in self.sensor_names():
            geometry = self._buffer_geometry(name)
            if geometry is not None and name in geometry['virtual_switches']:
                continue  # ADC callback owns its virtual switches.
            owner = self.gate_of(name)
            if owner is not None and owner not in gates:
                continue
            state = self.triggered(name)
            if state is not None:
                self._set_sensor(name, bool(state))

    def sensor_names(self):
        """Overridden by the Session to the sensors HH actually registered."""
        return list(self._registered or ())

    _registered = ()

    def bind(self, sensor_names, set_sensor):
        self._registered = list(sensor_names)
        self._set_sensor = set_sensor
        return self

    def describe(self, gate):
        parts = ['gate %d tip=%.1f' % (gate, self.tip[gate])]
        for name in sorted(self._registered or (), key=lambda n: self.position(n) or 0):
            if self.gate_of(name) in (None, gate):
                parts.append('%s=%d' % (name.split(':')[-1],
                                        1 if self.triggered(name) else 0))
        tag = self.tag_detected(gate)
        if tag is not None:
            parts.append('tag=%s' % tag.uid)
        return ' '.join(parts)
