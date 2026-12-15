# Happy Hare MMU Software
#
# Copyright (C) 2022-2026  moggieuk#6538 (discord)
#                          moggieuk@hotmail.com
#
# Goal: Observe G1 extrusion outside active printing, plus scoped MMU extrusion
#       and the toolhead moves an MMU command makes. Prompt a state read when a
#       macro variable is set.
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
import sys
import greenlet


class GcodeExtrusionTelemetry:
    def __init__(self, mmu):
        self.mmu = mmu
        self.owners = {}
        self.failures = set()
        self.original = None
        self.original_g0 = None
        self.original_set_variable = None
        mmu.printer.register_event_handler('klippy:ready', self.install)

    def install(self):
        """Chain once after command registration; scopes never replace handlers."""
        if self.original is not None:
            return
        gcode = self.mmu.gcode
        original = gcode.register_command('G1', None)
        if original is None:
            return
        try:
            gcode.register_command('G1', self._handle_g1)
        except BaseException:
            gcode.register_command('G1', original)
            raise
        self.original = original
        # Klipper moves on G0 as it does on G1
        original_g0 = gcode.register_command('G0', None)
        if original_g0 is not None:
            gcode.register_command('G0', self._handle_g0)
            self.original_g0 = original_g0
        # One handler serves every macro's SET_GCODE_VARIABLE
        original_set_variable = gcode.register_command('SET_GCODE_VARIABLE', None)
        if original_set_variable is not None:
            gcode.register_command('SET_GCODE_VARIABLE', self._handle_set_variable)
            self.original_set_variable = original_set_variable

    @contextlib.contextmanager
    def scope(self, name, label=None):
        """Observe this command owner; nested labels describe known G1 purposes."""
        telemetry = self.mmu.movement_telemetry
        if not telemetry.listeners:
            yield
            return
        owner = greenlet.getcurrent()
        stack = self.owners.setdefault(owner, [])
        stack.append((name, label))
        try:
            yield
        finally:
            stack.pop()
            if not stack:
                del self.owners[owner]

    def _unobserved(self, command):
        """Observation never stops a command: a failure is logged once and the command runs."""
        key = (command, repr(sys.exc_info()[1]))
        if key not in self.failures:
            self.failures.add(key)
            logging.exception('MMU telemetry: %s ran unobserved' % command)

    def _handle_g1(self, gcmd):
        # Disconnected clients avoid all other work
        if not self.mmu.movement_telemetry.listeners:
            return self.original(gcmd)
        try:
            plan = self._plan_g1(gcmd)
        except Exception:
            self._unobserved('G1')
            plan = None
        if plan is None:
            return self.original(gcmd)
        stack, extrusion = plan
        if extrusion is None:
            return self._travel(self.original, gcmd, stack, 'G1')
        move, before, e_index, fields = extrusion
        with self.mmu.movement_telemetry.operation() as operation:
            try:
                operation.start(**fields)
            except Exception:
                self._unobserved('G1')
            result = self.original(gcmd)
            try:
                self._finish_g1(operation, move, before, e_index, stack)
            except Exception:
                self._unobserved('G1')
        return result

    def _plan_g1(self, gcmd):
        """None to pass straight through, else the owner stack and what an extrusion starts with."""
        mmu = self.mmu
        telemetry = mmu.movement_telemetry
        # Printing avoids coordinate and ownership work.
        if not self.owners and mmu.is_printing():
            return None
        owner = greenlet.getcurrent()
        stack = self.owners.get(owner, ())
        if not stack and mmu.is_printing():
            return None
        if 'E' not in gcmd.get_command_parameters() or telemetry.operations:
            return stack, None
        move = mmu.printer.lookup_object('gcode_move')
        before = list(move.last_position)
        e_index = getattr(move, 'axis_map', {}).get('E', 3)
        # Klipper's coordinate rules resolve the requested physical E delta.
        # The accepted endpoint is read again after the original handler returns.
        try:
            requested_e = float(gcmd.get_command_parameters()['E']) * move.extrude_factor
        except (ValueError, TypeError):
            return None
        # Kalico and Klipper before August 2026 name it absolute_extrude
        absolute_extrude = getattr(move, 'allow_absolute_extrude', getattr(move, 'absolute_extrude', True))
        if move.absolute_coord and absolute_extrude:
            requested_e += move.base_position[e_index] - before[e_index]
        if not math.isfinite(requested_e) or requested_e == 0:
            return stack, None
        extruder = mmu.printer.lookup_object('toolhead').get_extruder()
        extruder_name = extruder.get_name()
        speed = move.speed
        try:
            if 'F' in gcmd.get_command_parameters():
                speed = float(gcmd.get_command_parameters()['F']) * move.speed_factor
        except (ValueError, TypeError):
            pass  # Let the original handler report malformed commands.
        return stack, (move, before, e_index, dict(source='mmu_gcode',
            label=next((label for _, label in reversed(stack) if label), gcmd.get_commandline()),
            command='G1', commandline=gcmd.get_commandline(),
            context=[name for name, _ in stack],
            unit=mmu.mmu_unit().name, gate=mmu.gate_selected,
            motor_mode='extruder', extruder=extruder_name, motors=[extruder_name],
            requested_mm=requested_e, speed_mm_s=speed if math.isfinite(speed) else None,
            acceleration_mm_s2=None, position_mm=before[e_index],
            position_reference='gcode_extruder', homing=False, endstop=None))

    def _finish_g1(self, operation, move, before, e_index, stack):
        after = list(move.last_position)
        delta = after[e_index] - before[e_index]
        # Mixed XYZ/E feed rate belongs to the coordinated path: XYZ paces
        # the extrusion here, and inside an MMU command its path is carried too.
        xyz = math.sqrt(sum((after[i]-before[i])**2 for i in range(3)))
        travel = xyz if xyz else abs(delta)
        seconds = travel / move.speed if move.speed > 0 else None
        operation.finish(status='submitted', actual_mm=delta,
            position_mm=after[e_index], speed_mm_s=move.speed,
            extrusion_speed_mm_s=abs(delta)/seconds if seconds else 0.,
            estimated_duration_s=seconds,
            **(dict(toolhead=self._path(move, before, after)) if stack and xyz else {}))

    def _handle_set_variable(self, gcmd):
        telemetry = self.mmu.movement_telemetry
        result = self.original_set_variable(gcmd)
        if telemetry.listeners:
            try:
                telemetry.state_changed()
            except Exception:
                self._unobserved('SET_GCODE_VARIABLE')
        return result

    def _handle_g0(self, gcmd):
        # Outside an MMU command nothing is looked at
        if not self.owners:
            return self.original_g0(gcmd)
        return self._travel(self.original_g0, gcmd, self.owners.get(greenlet.getcurrent(), ()), 'G0')

    def _travel(self, original, gcmd, stack, command):
        """Run a move that is not recorded as extrusion; inside an MMU command its path is."""
        if not stack:
            return original(gcmd)
        try:
            move = self.mmu.printer.lookup_object('gcode_move')
            before = list(move.last_position)
        except Exception:
            self._unobserved(command)
            return original(gcmd)
        result = original(gcmd)
        try:
            after = move.last_position
            if before[:3] != list(after[:3]):
                self.mmu.movement_telemetry.state('toolhead_move',
                    command=command, commandline=gcmd.get_commandline(),
                    context=[name for name, _ in stack], **self._path(move, before, after))
        except Exception:
            self._unobserved(command)
        return result

    def _path(self, move, before, after):
        """Where a move took the toolhead, and the speed and acceleration Klipper allows it."""
        # Gcode coordinates, as the macros give them; origin places them in the machine's
        origin = list(move.base_position[:3])
        delta = [after[i]-before[i] for i in range(3)]
        distance = math.sqrt(sum(d*d for d in delta))
        toolhead = self.mmu.printer.lookup_object('toolhead')
        speed, accel = min(move.speed, toolhead.max_velocity), toolhead.max_accel
        if delta[2]:
            # Klipper holds the Z component of a move to the Z limits
            kinematics, ratio = toolhead.get_kinematics(), distance/abs(delta[2])
            speed = min(speed, getattr(kinematics, 'max_z_velocity', speed)*ratio)
            accel = min(accel, getattr(kinematics, 'max_z_accel', accel)*ratio)
        seconds = None
        if math.isfinite(speed) and speed > 0 and accel > 0:
            # From rest to rest: lookahead carries speed between moves, so this is the longest it takes
            seconds = distance/speed+speed/accel if distance*accel >= speed*speed else 2*math.sqrt(distance/accel)
        else:
            speed = None
        return {'origin': origin,
                'from': [round(before[i]-origin[i], 4) for i in range(3)],
                'to': [round(after[i]-origin[i], 4) for i in range(3)],
                'speed_mm_s': speed, 'acceleration_mm_s2': accel, 'estimated_duration_s': seconds}
