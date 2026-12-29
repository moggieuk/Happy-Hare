# Happy Hare MMU Software
#
# Copyright (C) 2022-2026  moggieuk#6538 (discord)
#                          moggieuk@hotmail.com
#
# Goal: Ordered macro annotations; no motion, synchronization, or MMU state changes.
#
# (\_/)
# ( *,*)
# (")_(") Happy Hare Ready
#
# This file may be distributed under the terms of the GNU GPLv3 license.
#
from ..mmu_constants import TELEMETRY_MODES
from .mmu_base_command import BaseCommand, CATEGORY_GENERAL, CATEGORY_INTERNAL


class MmuSendTelemetryCommand(BaseCommand):
    CMD = '_MMU_SEND_TELEMETRY'

    def __init__(self, mmu):
        super().__init__(mmu)
        self.register(self.CMD, self._run,
                      help_brief='Record a macro animation event',
                      help_params='_MMU_SEND_TELEMETRY EVENT=cut|release [CUTTER=toolhead|mmu]',
                      category=CATEGORY_INTERNAL, log=False)

    def _run(self, gcmd):
        telemetry = self.mmu.movement_telemetry
        if not telemetry.listeners:
            return
        event = gcmd.get('EVENT').strip().strip('"').lower()
        if event not in ('cut', 'release'):
            raise gcmd.error('Unsupported telemetry EVENT: %s' % event)
        cutter = gcmd.get('CUTTER', 'toolhead').strip().strip('"').lower()
        if cutter not in ('toolhead', 'mmu'):
            raise gcmd.error('Unsupported telemetry CUTTER: %s' % cutter)
        # Only the toolhead blade has a configured position; the cutter at the MMU is placed from its feed length
        blade = (self.mmu.cut_tip_vars() or {}).get('blade_pos') if cutter == 'toolhead' else None
        telemetry.state(event, cutter=cutter,
                        blade_pos=float(blade) if blade is not None else None,
                        unit=self.mmu.mmu_unit().name, gate=self.mmu.gate_selected,
                        origin='macro', phase=event.upper())


class MmuTelemetryCommand(BaseCommand):
    CMD = 'MMU_TELEMETRY'

    HELP_BRIEF = 'Record motion telemetry to mmu-telemetry.jsonl for the Happy Hare Console'
    HELP_PARAMS = (
        f"{CMD}: {HELP_BRIEF}\n"
        + f"{CMD} [MODE=[off|on|toolchange]]\n"
        + "  MODE=on          ...record everything until switched off\n"
        + "  MODE=toolchange  ...record the next tool: its load, the printing with it and its unload, then stop\n"
        + "  MODE=off         ...stop recording\n"
        + "  (no parameters)  ...report the current mode and the default (default_telemetry_mode in mmu.cfg)\n"
    )
    HELP_SUPPLEMENT = (
        "Examples:\n"
        + f"{CMD} MODE=toolchange ...then run T1 to capture T1 from its load until it is unloaded or the print ends\n"
        + f"{CMD} MODE=off ...close the log\n"
    )

    def __init__(self, mmu):
        super().__init__(mmu)
        self.register(name=self.CMD, handler=self._run, help_brief=self.HELP_BRIEF, help_params=self.HELP_PARAMS,
                      help_supplement=self.HELP_SUPPLEMENT, category=CATEGORY_GENERAL)

    def _run(self, gcmd):
        mmu = self.mmu
        mode = gcmd.get('MODE', None)
        if mode is not None:
            mode = mode.strip().lower()
            if mode not in TELEMETRY_MODES:
                raise gcmd.error("MODE must be one of: %s" % ', '.join(TELEMETRY_MODES))
            mmu.telemetry_api.set_record_mode(mode)
        mmu.log_always("Telemetry mode: %s (default: %s)" % (mmu.telemetry_api.stream.record_mode, mmu.p.default_telemetry_mode))
