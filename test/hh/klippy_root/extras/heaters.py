# Fake Klipper extras/heaters.py. Needed by kinematics.extruder (setup_heater) and
# read by HH at extras/mmu/mmu_controller.py:1967,2390-2392 (target_temp,
# min_extrude_temp, can_extrude).


# Where a heater that is off comes to rest
AMBIENT_TEMP = 20.


class Heater:
    def __init__(self, name, config=None):
        self.name = name
        self.printer = config.get_printer() if config is not None else None
        self.target_temp = 0.
        self._temp = AMBIENT_TEMP
        self._updated = None
        self.min_temp = 0.
        self.max_temp = 300.
        self.min_extrude_temp = 170.
        if config is not None:
            self.min_temp = config.getfloat('min_temp', 0.)
            self.max_temp = config.getfloat('max_temp', 300.)
            self.min_extrude_temp = config.getfloat('min_extrude_temp', 170.)
        # Degrees a second, in the simulator: a hotend is quick, a chamber or dryer is not
        hotend = name.startswith('extruder')
        self.heat_rate = 12. if hotend else .5
        self.cool_rate = 4. if hotend else .1
        # Harness default: hot enough to extrude, so a bootup/load test is not
        # blocked on heating. A test wanting the cold path sets this False.
        self._can_extrude = True

    def _thermal(self):
        """The simulator's heaters take time; everywhere else a reading is what it was set to."""
        return self.printer is not None and getattr(self.printer, 'harness_thermal', False)

    def _settle(self):
        """Bring the reading up to the clock: towards the target, or to ambient when off."""
        if not self._thermal():
            return
        now = self.printer.get_reactor().monotonic()
        elapsed = now - (now if self._updated is None else self._updated)
        self._updated = now
        goal = max(self.target_temp, AMBIENT_TEMP)
        if self._temp < goal:
            self._temp = min(goal, self._temp + self.heat_rate * elapsed)
        else:
            self._temp = max(goal, self._temp - self.cool_rate * elapsed)

    @property
    def smoothed_temp(self):
        self._settle()
        return self._temp

    @smoothed_temp.setter
    def smoothed_temp(self, degrees):
        self._settle()
        self._temp = degrees

    @property
    def can_extrude(self):
        if self._thermal():
            return self.smoothed_temp >= self.min_extrude_temp
        return self._can_extrude

    @can_extrude.setter
    def can_extrude(self, value):
        self._can_extrude = value

    def time_to(self, degrees):
        """Seconds until the reading gets to `degrees`, were it heading there."""
        current = self.smoothed_temp
        rate = self.heat_rate if degrees > current else self.cool_rate
        return abs(degrees - current) / rate

    def set_temp(self, degrees):
        self._settle()
        self.target_temp = degrees

    def get_temp(self, eventtime=None):
        return self.smoothed_temp, self.target_temp

    def check_busy(self, eventtime=None):
        return False

    def get_max_power(self):
        return 1.

    def get_status(self, eventtime=None):
        temp = self.smoothed_temp
        return {'temperature': round(temp, 2), 'target': self.target_temp,
                'power': 1. if self._thermal() and temp < self.target_temp else 0.,
                'can_extrude': self.can_extrude}

    def get_name(self):
        return self.name


class PrinterHeaters:
    def __init__(self, config):
        self.printer = config.get_printer()
        self.heaters = {}
        self.gcode_id_to_sensor = {}
        self.available_heaters = []
        self.available_sensors = []
        self.available_monitors = []
        self.printer.lookup_object('gcode').register_command(
            'TEMPERATURE_WAIT', self._cmd_TEMPERATURE_WAIT,
            desc='Wait for a temperature sensor')

    def setup_heater(self, config, gcode_id=None):
        name = config.get_name().split()[-1]
        if name in self.heaters:
            raise config.error("Heater %s already registered" % (name,))
        heater = Heater(name, config)
        self.heaters[name] = heater
        self.available_heaters.append(config.get_name())
        if gcode_id:
            self.gcode_id_to_sensor[gcode_id] = heater
        # Registered per heater, keyed on HEATER=, exactly as real Klipper's
        # Heater.__init__ does. Without it MmuEnvironmentManager's
        # SET_HEATER_TEMPERATURE (mmu_environment_manager.py:800) would fall through to
        # gcode.py's ignore-unknown path and the target would silently never change - a
        # heater test that passes while testing nothing.
        self.printer.lookup_object('gcode').register_mux_command(
            'SET_HEATER_TEMPERATURE', 'HEATER', name,
            self._cmd_SET_HEATER_TEMPERATURE,
            desc='Sets a heater temperature')
        return heater

    def _cmd_SET_HEATER_TEMPERATURE(self, gcmd):
        heater = self.heaters[gcmd.get('HEATER')]
        self.set_temperature(heater, gcmd.get_float('TARGET', 0.))

    def set_temperature(self, heater, temp, wait=False):
        heater.set_temp(temp)
        if wait and temp:
            self._arrive(heater, temp)
            heater.can_extrude = temp >= heater.min_extrude_temp

    def _cmd_TEMPERATURE_WAIT(self, gcmd):
        """Wait for a heater, which takes time only in the simulator."""
        sensor = gcmd.get('SENSOR')
        heater = self.lookup_heater(sensor)
        minimum = gcmd.get_float('MINIMUM', None)
        maximum = gcmd.get_float('MAXIMUM', None)
        if minimum is None and maximum is None:
            raise gcmd.error("TEMPERATURE_WAIT requires MINIMUM and/or MAXIMUM")
        if minimum is not None and maximum is not None and minimum > maximum:
            raise gcmd.error("TEMPERATURE_WAIT MINIMUM exceeds MAXIMUM")

        # The reading goes to the first boundary this wait would meet, so a cooling ramp
        # still shows every intermediate temperature and not just its final target
        current = heater.smoothed_temp
        target = heater.target_temp
        if minimum is not None and current < minimum:
            current = min(target, maximum) if maximum is not None else max(minimum, target)
            current = max(current, minimum)
        if maximum is not None and current > maximum:
            current = max(target, minimum) if minimum is not None else min(maximum, target)
            current = min(current, maximum)
        self._arrive(heater, current)

    def _arrive(self, heater, temp):
        """Take the heater to `temp`, spending the time that takes where heaters take time."""
        mq = self.printer.lookup_object('motion_queuing', None)
        if heater._thermal() and mq is not None:
            for _ in mq.pace_move(heater.time_to(temp), 0.):
                pass
        heater.smoothed_temp = temp
        heater.can_extrude = temp >= heater.min_extrude_temp

    def lookup_heater(self, heater_name):
        if heater_name not in self.heaters:
            raise self.printer.config_error("Unknown heater '%s'" % (heater_name,))
        return self.heaters[heater_name]

    def get_all_heaters(self):
        return self.available_heaters

    def keys(self):
        return self.heaters.keys()

    def get_status(self, eventtime=None):
        return {'available_heaters': self.available_heaters,
                'available_sensors': self.available_sensors,
                'available_monitors': self.available_monitors}


def load_config(config):
    return PrinterHeaters(config)
