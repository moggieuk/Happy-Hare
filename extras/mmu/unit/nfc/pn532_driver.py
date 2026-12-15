# Happy Hare MMU Software
# PN532 NFC reader driver — I2C and SPI variants
#
# Copyright (C) 2026  WoodWorker
#
# Goal: Own only the PN532 hardware protocol, handing tag identity (UID, ATQA, SAK)
#       up to the reader pipeline
#
# Based on the EMU NFC Gate Reader PN532 I2C driver, v1.0.0 (2026-04-14).
#
# init(), is_alive(), and read_tag() are the public reader interface used by
# NFCGate.
#
# (\_/)
# ( *,*)
# (")_(") Happy Hare Ready
#
# This file may be distributed under the terms of the GNU GPLv3 license, or
# (at your option) any later version.
#
# Integration model
# ─────────────────
# This driver uses UID lookup: it reads only the tag's factory
# UID — the simplest possible NFC operation.  No data is ever written to the
# tag.  The UID is passed up to the gate manager, which queries the Spoolman
# API to resolve it to a spool ID.  Tags can be blank NTAG stickers straight
# from the packet.
#
# Driver responsibility boundary
# ──────────────────────────────
# PN532Driver / PN532SPIDriver own only the hardware protocol:
#
#   - wake and initialise the PN532
#   - build and validate PN532 frames
#   - send InListPassiveTarget and parse tag identity fields
#   - release/deselect targets after reads
#   - optionally expose raw NTAG page-read primitives in the future
#
# The driver returns hardware facts only, such as UID, target number, ATQA /
# SENS_RES, SAK, and raw bytes if page-read support is added.  It must not
# interpret tag payloads as spool IDs, know about lanes/gates, query or write
# Spoolman, or issue Happy Hare commands.
#
# NFCGate owns the application state.  It receives UID/tag identity from this
# driver, asks SpoolmanClient to resolve UID →
# spool record / spool_id, debounces changed/removed states, and dispatches
# all Happy Hare-facing commands (MMU_GATE_MAP and MMU_SPOOLMAN).  This keeps
# Happy Hare as the source of truth for gate maps and Spoolman sync.
#
# Why PN532 for I2C?
# ─────────────────
# The PN532 implements the full ISO14443A stack in hardware.  One
# InListPassiveTarget command hands back the tag UID — no manual REQA /
# ANTICOLL / SELECT sequence required.  One InRelease cleans up and keeps
# CAN bus traffic low.
#
# PN532 I2C protocol overview
# ───────────────────────────
# All communication uses length-framed packets with checksums:
#
#   Write frame:  [0x00, 0x00, 0xFF, LEN, LCS, TFI, CMD, params..., DCS, 0x00]
#   Read  frame:  [STATUS, 0x00, 0x00, 0xFF, LEN, LCS, TFI, CMD, data..., DCS, 0x00]
#
#   STATUS byte (first byte of every I2C read):
#     0x01 = ready     (response is in the buffer)
#     0x00 = busy      (PN532 still processing)
#
#   LEN  = number of bytes in the data field (TFI + CMD + payload)
#   LCS  = (-LEN) & 0xFF   (LEN + LCS = 0 mod 256)
#   TFI  = 0xD4 host→PN532 / 0xD5 PN532→host
#   DCS  = (-sum(data_field)) & 0xFF
#
# Since we cannot use the IRQ pin directly from a Klipper reactor callback
# (it would require a custom MCU command), we use fixed time.sleep() delays:
#
#   transceive_delay  maps to InListPassiveTarget wait (250 ms default).
#     The PN532 scans until a tag is found or its internal timer expires.
#     250 ms covers the no-tag timeout safely.
#   crc_delay         maps to InRelease wait (50 ms default).
#     Deselect is fast; 50 ms is very conservative.
#
# I2C address and wiring
# ──────────────────────
# The PN532 I2C address is fixed at 0x24 (decimal 36) by the chip — it cannot
# be changed.  The two pads/jumpers on the breakout board (SEL0/SEL1, sometimes
# labeled A0/A1) select the communication protocol, not the address:
#
#   SEL0=1, SEL1=0 → I2C  (address fixed at 0x24)
#   SEL0=0, SEL1=0 → SPI
#   SEL0=0, SEL1=1 → HSU/UART
#
# EBB42 v1.x I2C1 pins: SCL = PB6, SDA = PB7.
#
# Concurrency notes
# ─────────────────
# There is NO background thread.  Every method here runs on the Klipper reactor,
# driven by MmuNfcManager's timers, and cooperates by yielding: self._sleep is
# injected as reactor.pause (see mmu_nfc_reader._reactor_sleep), so a poll loop
# lets the reactor run but the CALLER stays blocked until the exchange finishes.
#
# That matters most for a transport that could block on its own: read as slowly
# as you like between yields, but never sit in a blocking read.  It is also why
# the presence probe below is a state machine rather than a short-timeout
# _transceive() — see "Non-blocking presence probe" in _PN532Base.

from contextlib import contextmanager
import time
import traceback

from .i2c_transport import (NO_STATUS_WARNING, I2CStatusError, status_supported,
                            transfer_checked)
from .log import logger
from .rx_gain import RX_GAIN_CODES

# ─────────────────────────────────────────────────────────────────────────────
# PN532 frame constants
# ─────────────────────────────────────────────────────────────────────────────

_TFI_HOST_TO_PN532 = 0xD4
_TFI_PN532_TO_HOST = 0xD5

# PN532 command codes, mirrored from HH_code/pn532.py.
PN532_COMMAND_GETFIRMWAREVERSION = 0x02
PN532_COMMAND_READREGISTER = 0x06
PN532_COMMAND_WRITEREGISTER = 0x08
PN532_COMMAND_SAMCONFIGURATION = 0x14
PN532_COMMAND_RFCONFIGURATION = 0x32
PN532_COMMAND_INLISTPASSIVETARGET = 0x4A
PN532_COMMAND_INDATAEXCHANGE = 0x40
PN532_COMMAND_INRELEASE = 0x52

# MIFARE/NTAG commands, mirrored from HH_code/pn532.py.
MIFARE_CMD_READ = 0x30
MIFARE_ULTRALIGHT_CMD_WRITE = 0xA2
MIFARE_CMD_AUTH_A = 0x60
MIFARE_CMD_AUTH_B = 0x61

PN532_ACK = [0x00, 0x00, 0xFF, 0x00, 0xFF, 0x00]

# Internal aliases retained for the existing driver implementation.
_CMD_GETFIRMWAREVERSION = PN532_COMMAND_GETFIRMWAREVERSION
_CMD_READREGISTER = PN532_COMMAND_READREGISTER
_CMD_WRITEREGISTER = PN532_COMMAND_WRITEREGISTER
_CMD_SAMCONFIGURATION = PN532_COMMAND_SAMCONFIGURATION
_CMD_RFCONFIGURATION = PN532_COMMAND_RFCONFIGURATION
_CMD_INLISTPASSIVETARGET = PN532_COMMAND_INLISTPASSIVETARGET
_CMD_INDATAEXCHANGE = PN532_COMMAND_INDATAEXCHANGE
_CMD_INRELEASE = PN532_COMMAND_INRELEASE

# InListPassiveTarget baud-rate/type codes
_BRTY_ISO14443A_106KBPS  = 0x00   # Standard NFC Type A — covers NTAG and Mifare

# UM0701-02, RFConfiguration item 0x0A, Table 19: Type A 106 kbps analog defaults.
_TYPE_A_106_ANALOG = (0x59, 0xF4, 0x3F, 0x11, 0x4D, 0x85,
                      0x61, 0x6F, 0x26, 0x62, 0x87)

# Byte offsets inside a parsed I2C read buffer
# [STATUS, 0x00, 0x00, 0xFF, LEN, LCS, TFI, CMD, payload...]
_OFF_STATUS  = 0
_OFF_LEN     = 4
_OFF_TFI     = 6
_OFF_CMD     = 7
_OFF_PAYLOAD = 8

# Maximum bytes to read for any PN532 response (covers all commands used here)
_MAX_RESPONSE_BYTES = 32


def _hex(data, sep=''):
    return sep.join('%02X' % b for b in data)


def _parse_inlist_payload(payload):
    """
    Parse the payload from an InListPassiveTarget response.

    Returns a dictionary containing hardware/protocol facts only, or None if
    no target is present or the frame is malformed.
    """
    if not payload or payload[0] == 0:
        return None
    if len(payload) < 7:
        return None

    tg = payload[1]
    sens_res_bytes = list(payload[2:4])
    sak = payload[4]
    uid_len = payload[5]
    if uid_len == 0 or uid_len > 10 or len(payload) < 6 + uid_len:
        return None

    uid_bytes = list(payload[6:6 + uid_len])
    sens_res = (sens_res_bytes[0] << 8) | sens_res_bytes[1]
    return {
        'target': tg,
        'tg': tg,
        'sens_res': sens_res,
        'atqa': sens_res,
        'sens_res_bytes': sens_res_bytes,
        'sak': sak,
        'uid_length': uid_len,
        'uid_bytes': uid_bytes,
        'uid': _hex(uid_bytes),
    }


# =============================================================================
# _PN532Base — shared PN532 protocol logic
# =============================================================================
#
# All PN532 command logic lives here.  Subclasses provide only the transport
# layer (_send, _read_ack, _recv, _check_frame) and transport-specific
# low-level debug helpers.
#
# Subclass contract
# ─────────────────
# Before calling super().__init__(), each subclass must set:
#   self._transport_name  — short label used in log messages ('pn532/i2c',
#                           'pn532/spi', 'pn532/uart')
#
# super().__init__() takes the reader's config section name as its first argument
# and stores it as self._name — the identity every log line in this family carries.
#
# After super().__init__(), the subclass transport handle is already stored
# (self._i2c or self._spi) so any transport method can use it immediately.

class _PN532Base:

    def __init__(self, name, transceive_delay, crc_delay, debug, low_level_debug,
                 sleep_fn=None, time_fn=None):
        self._name           = name
        self._scan_delay     = transceive_delay   # InListPassiveTarget wait
        self._release_delay  = crc_delay          # InRelease wait
        self._debug          = debug
        self._low_level_debug = low_level_debug
        self._sleep          = sleep_fn if sleep_fn is not None else time.sleep
        # Deadline clock, injectable purely for testing. _transceive() clamps its ACK
        # timeout to at least 50ms, so a test cannot ask for a shorter wait - without
        # this, every negative-path test burns that 50ms of real time in a busy spin.
        # A fake clock whose sleep() advances the now() it reports makes those tests
        # free and their poll counts assertable.
        self._now            = time_fn if time_fn is not None else time.time
        self._exchange_active = False
        self._clear_current_card()
        self._probe_reset_state()   # Non-blocking presence probe (homing) state

    # ─────────────────────────────────────────────────────────────────────────
    # Non-blocking presence probe (homing)
    # ─────────────────────────────────────────────────────────────────────────
    #
    # _transceive() is one atomic blocking exchange: send, wait for the ACK, then
    # wait for the response, yielding the reactor every 5ms throughout. During a
    # drip-homing move we can't afford to sit in it - and worse, giving it a short
    # timeout used to ABANDON an InListPassiveTarget still running on the chip, so
    # its late response was then read as garbage by the next command's ACK wait.
    #
    # The probe is that same exchange as an explicit state machine, one bus
    # transaction per reactor tick:
    #
    #   probe_start()          send InListPassiveTarget          stage -> 'ack'
    #   probe_poll() ... None  status not ready yet              stage unchanged
    #   probe_poll() ... None  ACK collected                     stage -> 'response'
    #   probe_poll() ... True  target found  (or False: none)    stage -> None
    #
    # Nothing is ever abandoned mid-flight, which is what keeps the chip in sync
    # across a long run of misses. Note that on PN532 a scan legitimately stays in
    # flight indefinitely while no tag is present (MxRtyPassiveActivation defaults
    # to 0xFF, so InListPassiveTarget retries forever). That suits this model
    # perfectly - the in-flight scan IS the detector, so it answers as soon as a
    # tag arrives and detection latency is one tick, not one scan. The watchdog is
    # therefore deliberately generous: it exists to recover a wedged chip, not to
    # cut short a healthy scan.
    #
    # Subclasses supply the transport primitives: _probe_status_ready(),
    # _probe_fetch_ack(), _probe_fetch_response() and _probe_send_abort().

    _PROBE_WATCHDOG = 2.0   # Seconds before a wedged exchange is abandoned

    def _probe_reset_state(self):
        self._probe_stage = None     # None | 'ack' | 'response'
        self._probe_deadline = 0.0

    def probe_start(self):
        """Start one InListPassiveTarget scan. Returns True if the send went out."""
        if self._exchange_active or self._probe_stage is not None:
            return False
        # Claim the probe before sending: transport writes may yield too.
        self._probe_stage = 'ack'
        try:
            self._send([_CMD_INLISTPASSIVETARGET, 0x01, _BRTY_ISO14443A_106KBPS])
        except Exception as e:
            if self._debug >= 3:
                logger.info("[%s %s] probe_start: send failed: %s",
                            self._name, self._transport_name, e)
            self._probe_reset_state()
            return False
        self._probe_stage = 'ack'
        self._probe_deadline = self._now() + self._PROBE_WATCHDOG
        return True

    def probe_poll(self):
        """Advance the probe by one bus transaction.

        Returns True (target found), False (scan finished with nothing there, or
        it failed) or None (still in flight - call again on the next tick).
        """
        if self._probe_stage is None:
            return False
        try:
            if not self._probe_status_ready():
                if self._now() > self._probe_deadline:
                    if self._debug >= 3:
                        logger.info("[%s %s] probe_poll: watchdog fired in "
                                    "stage '%s'", self._name,
                                    self._transport_name, self._probe_stage)
                    self._probe_abort()
                    return False
                return None

            if self._probe_stage == 'ack':
                if not self._probe_fetch_ack():
                    if self._debug >= 3:
                        logger.info("[%s %s] probe_poll: bad ACK",
                                    self._name, self._transport_name)
                    self._probe_abort()
                    return False
                # ACK only confirms the command was accepted; the scan result
                # arrives in a separate frame, so keep waiting.
                self._probe_stage = 'response'
                return None

            payload = self._probe_fetch_response(0x4B, _MAX_RESPONSE_BYTES)
            self._probe_stage = None
            target_info = _parse_inlist_payload(payload)
            if target_info is None:
                self._clear_current_card()
                return False
            self._set_current_card(target_info)
            if self._debug >= 3:
                logger.info("[%s %s] probe_poll: tag present uid=%s",
                            self._name, self._transport_name,
                            target_info.get('uid'))
            return True
        except Exception as e:
            if self._debug >= 3:
                logger.info("[%s %s] probe_poll: failed: %s",
                            self._name, self._transport_name, e)
            self._probe_reset_state()
            return False

    def _probe_abort(self):
        # Draining yields too; keep other commands out until cleanup finishes.
        with self._command_exchange():
            self._abort_and_drain()

    def _abort_and_drain(self):
        """Cancel a command still in flight and discard any late response.

        Writing an ACK frame back to the PN532 aborts the running command - the
        documented way out of an InListPassiveTarget that would otherwise retry
        activation forever.
        """
        self._probe_stage = None
        try:
            self._probe_send_abort()
        except Exception as e:
            if self._debug >= 4:
                logger.info("[%s %s] _probe_abort: abort write failed: %s",
                            self._name, self._transport_name, e)
            return
        # Drain a response that may already have been queued before the abort
        # landed, so it can't be mistaken for the next command's ACK. Bounded and
        # best-effort - a few short yields, not a full blocking wait.
        for _ in range(4):
            try:
                if self._probe_status_ready():
                    self._probe_fetch_response(0x4B, _MAX_RESPONSE_BYTES)
                    break
            except Exception:
                break
            self._sleep(0.005)

    def probe_stop(self):
        """Abandon any scan in flight and leave the chip clean for read_target().

        InListPassiveTarget leaves a detected target selected, so release it here.
        This is the InRelease read_tag() paid on any poll that actually found a tag -
        bounded at 200ms by _release_current_target's own timeout, which ignores the
        caller's. Doing it once, at a stationary point, is the whole point of the split.
        """
        if self._probe_stage is not None:
            self._probe_abort()
        try:
            self._release_current_target(reason="probe_stop")
        except Exception as e:
            if self._debug >= 4:
                logger.info("[%s %s] probe_stop: release failed: %s",
                            self._name, self._transport_name, e)
            return False
        return True

    def get_rx_gain(self):
        """Read live CIU_RFCfg without initializing, scanning or changing RF setup."""
        if self._probe_stage is not None:
            raise RuntimeError('PN532 presence probe is active; wait until scanning stops')
        payload = self._transceive(
            [_CMD_READREGISTER, 0x63, 0x16], _CMD_READREGISTER + 1,
            read_len=12, timeout=0.200)
        if payload is None or len(payload) != 1:
            raise RuntimeError('ReadRegister(CIU_RFCfg): expected one response byte')
        value = payload[0]
        code = (value >> 4) & 0x07
        db = next((db for db, encoded in RX_GAIN_CODES['pn532'].items()
                   if encoded == code), None)
        return value, db

    def set_rx_gain(self, db):
        """Set and verify gain in the Type A profile and live CIU_RFCfg."""
        code = RX_GAIN_CODES['pn532'].get(db)
        if code is None:
            return False
        # InListPassiveTarget reloads this profile, overwriting a register-only
        # gain change. Keep the other analog fields at their Type A defaults.
        analog = list(_TYPE_A_106_ANALOG)
        analog[0] = (analog[0] & ~0x70) | (code << 4)
        payload = self._transceive(
            [_CMD_RFCONFIGURATION, 0x0A] + analog,
            _CMD_RFCONFIGURATION + 1, read_len=12, timeout=0.200)
        if payload is None:
            return False
        # Also update the current register so an immediate query agrees with
        # the next activation, without having to start a scan during init.
        payload = self._transceive(
            [_CMD_WRITEREGISTER, 0x63, 0x16, analog[0]],
            _CMD_WRITEREGISTER + 1, read_len=12, timeout=0.200)
        if payload is None:
            return False
        try:
            register, actual = self.get_rx_gain()
        except RuntimeError as e:
            logger.warning("[%s %s] rx_gain verification failed: %s",
                           self._name, self._transport_name, e)
            return False
        if actual != db:
            logger.warning("[%s %s] rx_gain verification failed: requested=%d dB, CIU_RFCfg=0x%02X",
                           self._name, self._transport_name, db, register)
            return False
        logger.info("[%s %s] rx_gain set to %d dB (CIU_RFCfg=0x%02X; Type A profile updated)",
                    self._name, self._transport_name, db, register)
        return True

    # ─────────────────────────────────────────────────────────────────────────
    # Transport hooks with a usable default
    # ─────────────────────────────────────────────────────────────────────────

    def _transport_wake_preamble(self):
        """Bring the chip's interface out of power-down. Override per transport.

        A no-op on I2C and SPI: the host supplies the clock and addresses/selects
        the chip, so it is listening whenever we talk to it. HSU/UART has no such
        signalling - after power-up or a low-VBAT idle the PN532's UART receiver
        needs a dummy 0x55 burst to resynchronise before it will see a command
        frame at all.

        Called from _wake_pn532() only, which is enough: is_alive() reaches
        get_firmware_version() without a wake, but its sole caller is
        MmuNfcReader.init(), immediately after reader.init() - and the manager
        reads the cached .alive attribute rather than re-probing. Don't move this
        call site without re-checking that.
        """
        return

    # ─────────────────────────────────────────────────────────────────────────
    # Frame construction (transport-agnostic)
    # ─────────────────────────────────────────────────────────────────────────

    @staticmethod
    def _build_frame(cmd_and_params):
        """
        Build a complete PN532 host-to-chip command frame.

        Parameters
        ----------
        cmd_and_params : list of int
            The command byte followed by any parameters.
            TFI (0xD4) is prepended automatically.

        Returns
        -------
        list of int
            The full frame: preamble + start + LEN + LCS + TFI + data + DCS + postamble.
        """
        data = [_TFI_HOST_TO_PN532] + list(cmd_and_params)
        length = len(data)
        lcs    = (-length) & 0xFF
        dcs    = (-sum(data)) & 0xFF
        return [0x00, 0x00, 0xFF, length, lcs] + data + [dcs, 0x00]

    @contextmanager
    def _command_exchange(self):
        # Reactor callbacks can re-enter the driver at any transport yield.
        # Reject instead of waiting: the suspended caller must be able to resume.
        if self._exchange_active:
            raise RuntimeError('PN532 transaction is active; retry when the reader is idle')
        self._exchange_active = True
        try:
            yield
        finally:
            self._exchange_active = False

    def _transceive(self, cmd_and_params, expected_cmd_resp,
                    read_len=_MAX_RESPONSE_BYTES, timeout=1.0):
        """Send a command frame and return the parsed response payload."""
        with self._command_exchange():
            try:
                self._send(cmd_and_params)
            except I2CStatusError as e:
                logger.info("[%s %s] _transceive: cmd=0x%02X write failed: %s",
                            self._name, self._transport_name, cmd_and_params[0], e)
                return None
            if not self._read_ack(timeout=min(max(timeout, 0.050), 1.000)):
                if self._debug >= 3:
                    logger.info("[%s %s] _transceive: no valid ACK for "
                                "cmd=0x%02X", self._name, self._transport_name,
                                cmd_and_params[0])
                return None
            return self._recv(expected_cmd_resp, read_len=read_len, timeout=timeout)

    # ─────────────────────────────────────────────────────────────────────────
    # Low-level debug helpers (transport-agnostic portion)
    # ─────────────────────────────────────────────────────────────────────────

    def _require_low_level_debug(self):
        if not self._low_level_debug:
            raise RuntimeError("PN532 low_level_debug is disabled")

    def low_level_command_frame(self, cmd_and_params):
        """Build a PN532 command frame for manual RAW_WRITE use."""
        self._require_low_level_debug()
        if not isinstance(cmd_and_params, list):
            cmd_and_params = [cmd_and_params]
        return self._build_frame(cmd_and_params)

    # ─────────────────────────────────────────────────────────────────────────
    # Target state helpers
    # ─────────────────────────────────────────────────────────────────────────

    def _clear_current_card(self):
        """Clear cached target/card information."""
        self.current_target = None
        self.current_uid = None
        self.current_uid_hex = ''
        self.current_target_info = None

    def _ensure_active_target(self, timeout=None, expect_uid_bytes=None):
        """Guarantee a selected target for the command sequence that follows.

        Mirrors PN7160Driver._ensure_active_target(): return the cached target if
        one is still selected, otherwise re-select it, raising if the tag has
        gone.  Needed because every structured read releases its target in a
        finally block, so a second read on the same tag starts with none - and
        the MIFARE primitives refuse to transmit without one
        (mifare_authenticate() returns False immediately when current_target is
        None).  The caller would then see every sector "auth failed" without a
        single command having reached the tag.  A failed MIFARE authentication
        also drops the tag out of its session, so re-selection is required by the
        protocol, not just by the release above.

        'expect_uid_bytes' rejects a re-selection that picked up a *different*
        tag, so blocks can never be attributed to the wrong spool.
        """
        if self.current_target is not None:
            return self.current_target_info
        target_info = self.read_target(timeout=timeout)
        if target_info is None:
            raise RuntimeError("no active PN532 target")
        if expect_uid_bytes and list(target_info.get('uid_bytes') or []) != list(expect_uid_bytes):
            actual = target_info.get('uid')
            self._release_current_target(reason="reselect_uid_changed")
            raise RuntimeError(
                "PN532 re-selected a different tag (%s), expected %s"
                % (actual, _hex(list(expect_uid_bytes))))
        return target_info

    def _set_current_card(self, target_info):
        """Cache the currently selected target information."""
        self.current_target_info = dict(target_info)
        self.current_target = target_info.get('target')
        self.current_uid = list(target_info.get('uid_bytes') or [])
        self.current_uid_hex = target_info.get('uid', _hex(self.current_uid))
        if self._debug >= 4:
            logger.info(
                "[%s %s] _set_current_card: Tg=%s UID=%s "
                "SENS_RES=0x%04X SAK=0x%02X",
                self._name, self._transport_name,
                self.current_target, self.current_uid_hex,
                target_info.get('sens_res', 0),
                target_info.get('sak', 0))

    def _release_current_target(self, reason="manual"):
        """
        Send InRelease to deselect the active target, then clear cached state.

        If no target is cached, release all targets (Tg=0x00).  That preserves
        the old driver behavior and gives the next scan a clean RF state.
        """
        target = self.current_target
        release_tg = target if target is not None else 0x00
        try:
            if self._debug >= 4:
                logger.info(
                    "[%s %s] _release_current_target: Tg=0x%02X "
                    "reason=%s", self._name, self._transport_name,
                    release_tg, reason)
            payload = self._transceive([_CMD_INRELEASE, release_tg], 0x53,
                                       read_len=12,
                                       timeout=max(self._release_delay, 0.200))
            if self._debug >= 4:
                if payload is None:
                    logger.info("[%s %s] _release_current_target: "
                                "no response (non-fatal)",
                                self._name, self._transport_name)
                else:
                    status = payload[0] if payload else 0xFF
                    logger.info("[%s %s] _release_current_target: "
                                "status=0x%02X",
                                self._name, self._transport_name, status)
            return payload is not None
        except Exception as e:
            if self._debug >= 4:
                logger.info("[%s %s] _release_current_target: "
                            "error: %s\n%s", self._name, self._transport_name,
                            e, traceback.format_exc())
            return False
        finally:
            self._clear_current_card()

    # ─────────────────────────────────────────────────────────────────────────
    # PN532 command helpers ported from HH_code/pn532.py
    # ─────────────────────────────────────────────────────────────────────────

    def get_firmware_version(self):
        """
        Return PN532 firmware metadata, or None if the chip does not respond.

        The returned dictionary is intentionally protocol-only; callers can
        format it however they want.
        """
        payload = self._transceive([_CMD_GETFIRMWAREVERSION], 0x03,
                                   read_len=15, timeout=0.500)
        if payload is None or len(payload) < 4:
            return None
        return {
            'ic': payload[0],
            'version': payload[1],
            'revision': payload[2],
            'support': payload[3],
            'text': 'v%d.%d (IC: 0x%02X, Support: 0x%02X)' %
                    (payload[1], payload[2], payload[0], payload[3]),
        }

    def sam_config(self, timeout=0x00, irq=0x00):
        """
        Configure the PN532 SAM in normal mode.

        HH_code uses timeout=0x14 and irq=0x01.  This driver defaults to the
        previous MMU NFC values because Klipper is polling readiness instead
        of consuming the IRQ pin directly.
        """
        payload = self._transceive([_CMD_SAMCONFIGURATION, 0x01,
                                    timeout & 0xFF, irq & 0xFF],
                                   0x15, read_len=12, timeout=0.200)
        return payload is not None

    def rf_config(self, enable=True):
        """Enable or disable the RF field using PN532 RFConfiguration."""
        payload = self._transceive([_CMD_RFCONFIGURATION, 0x01,
                                    0x01 if enable else 0x00],
                                   0x33, read_len=12, timeout=0.200)
        return payload is not None

    def read_target(self, timeout=None):
        """
        Scan for one ISO14443A target and return structured hardware details.

        Returns a dictionary with UID, target number, SENS_RES/ATQA, SAK, and
        UID bytes.  Returns None on no tag or communication error.
        """
        if timeout is None:
            timeout = self._scan_delay + 0.100
        if self._debug >= 4:
            logger.info("[%s %s] read_target: scanning (timeout=%.3fs)",
                        self._name, self._transport_name, timeout)

        payload = self._transceive([_CMD_INLISTPASSIVETARGET, 0x01,
                                    _BRTY_ISO14443A_106KBPS],
                                   0x4B, read_len=_MAX_RESPONSE_BYTES,
                                   timeout=timeout)
        target_info = _parse_inlist_payload(payload)
        if target_info is None:
            # No tag within the timeout. With MxRtyPassiveActivation at its 0xFF
            # default the InListPassiveTarget is still running on the chip; abandoning
            # it leaves the next command (often InRelease) to hit a busy chip, which
            # was seen to wedge the I2C bus (BUS_TIMEOUT on the write). Abort it the
            # same way the non-blocking probe does.
            try:
                self._probe_abort()
            except Exception as e:
                logger.info("[%s %s] read_target: abort after miss failed: %s",
                            self._name, self._transport_name, e)
            self._clear_current_card()
            if self._debug >= 4:
                logger.info("[%s %s] read_target: no tag (in-flight scan aborted)",
                            self._name, self._transport_name)
            return None

        self._set_current_card(target_info)
        if self._debug >= 4:
            logger.info(
                "[%s %s] read_target: Tg=%d SENS_RES=0x%04X "
                "SAK=0x%02X UIDLen=%d UID=%s",
                self._name, self._transport_name,
                target_info['target'], target_info['sens_res'],
                target_info['sak'], target_info['uid_length'],
                target_info['uid'])
        return target_info

    def read_passive_target_id(self, timeout=1.0):
        """
        HH-compatible target read helper.

        Returns (True, uid_bytes) on success or (False, None) otherwise.
        """
        target_info = self.read_target(timeout=timeout)
        if target_info is None:
            return False, None
        return True, list(target_info['uid_bytes'])

    def ntag_read_page(self, page):
        """
        Read four NTAG pages (16 bytes) starting at *page*.

        This is a raw hardware primitive only.  It does not parse NDEF,
        Spoolman IDs, JSON, or any other application payload.
        """
        if page < 0 or page > 255:
            raise ValueError("PN532 NTAG page out of range: %s" % page)
        if self.current_target is None:
            target_info = self.read_target(timeout=0.500)
            if target_info is None:
                return None

        cmd = [_CMD_INDATAEXCHANGE, self.current_target, MIFARE_CMD_READ,
               page & 0xFF]
        payload = self._transceive(cmd, 0x41, read_len=_MAX_RESPONSE_BYTES,
                                   timeout=1.000)
        if not payload or payload[0] != 0x00:
            if self._debug >= 4 and payload:
                logger.info("[%s %s] ntag_read_page: page=%d "
                            "status=0x%02X",
                            self._name, self._transport_name,
                            page, payload[0])
            return None
        data = list(payload[1:17])
        if len(data) != 16:
            return None
        return data

    def robust_page_read(self, page, attempts=3):
        """
        Read an NTAG page block with target re-verification between attempts.

        Ported from HH_code/pn532.py, but kept as raw bytes only.
        """
        if self.current_target is None:
            if self.read_target(timeout=0.500) is None:
                return None
        expected_uid = list(self.current_uid or [])

        for attempt in range(attempts):
            page_data = self.ntag_read_page(page)
            if page_data:
                return page_data
            if attempt >= attempts - 1:
                break

            self._release_current_target(
                reason="page_%d_retry_%d" % (page, attempt + 1))
            self._sleep(0.025)
            target_info = self.read_target(timeout=0.500)
            if target_info is None:
                self._sleep(0.050)
                target_info = self.read_target(timeout=0.500)
                if target_info is None:
                    return None
            if expected_uid and target_info['uid_bytes'] != expected_uid:
                logger.warning("[%s %s] robust_page_read: different "
                            "tag detected during page %d retry",
                            self._name, self._transport_name, page)
                self._release_current_target(reason="uid_changed")
                return None

        self._release_current_target(reason="page_%d_max_retries" % page)
        return None

    def ntag_read_user_memory(self, start_page=4, end_page=67):
        """
        Read raw NTAG user memory in 16-byte page blocks.

        Unlike HH_code/pn532.py, this method intentionally avoids NDEF or
        spool payload parsing.  It returns a bytearray of raw tag memory.
        """
        user_data = bytearray()
        try:
            current_page = start_page
            while current_page <= end_page:
                page_data = self.robust_page_read(current_page)
                if not page_data:
                    break
                remaining_pages = end_page - current_page + 1
                if remaining_pages >= 4:
                    user_data.extend(page_data)
                else:
                    user_data.extend(page_data[:remaining_pages * 4])
                current_page += 4
                self._sleep(0.005)
            return user_data
        finally:
            self._release_current_target(reason="user_memory_complete")

    @staticmethod
    def _ndef_tlv_extent(data):
        """Return (tlv_bytes, ndef_len) for the first complete/partial NDEF TLV."""
        i = 0
        data_len = len(data)
        while i < data_len:
            t = data[i]
            if t == 0x00:  # NULL TLV
                i += 1
                continue
            if t == 0xFE:  # Terminator TLV
                return None
            # Not a valid TLV type, so not NDEF (e.g. TigerTag): don't cut the read short
            if t not in (0x01, 0x02, 0x03, 0xFD):
                return None
            if i + 1 >= data_len:
                return None
            l = data[i + 1]
            if l == 0xFF:
                if i + 3 >= data_len:
                    return None
                l = (data[i + 2] << 8) | data[i + 3]
                value_start = i + 4
            else:
                value_start = i + 2
            value_end = value_start + l
            if t == 0x03:
                return value_end, l
            i = value_end
        return None

    def ntag_read_ndef_user_memory(self, start_page=4, max_pages=16,
                                   max_ndef_pages=135):
        """
        Read NTAG user memory, expanding to the NDEF TLV's advertised length.

        The first read grabs enough bytes to inspect the Type-2 TLV header.  If
        an NDEF TLV (0x03) is present, the advertised NDEF length determines how
        many user-memory pages are read.  max_pages is the fallback window for
        non-NDEF/binary formats; max_ndef_pages is a hard safety cap for NDEF.
        """
        max_pages = max(4, int(max_pages))
        max_ndef_pages = max(max_pages, int(max_ndef_pages))
        fallback_bytes = max_pages * 4
        max_ndef_bytes = max_ndef_pages * 4
        user_data = bytearray()
        target_bytes = min(16, fallback_bytes)
        ndef_len = None
        try:
            current_page = start_page
            while len(user_data) < target_bytes:
                page_data = self.robust_page_read(current_page)
                if not page_data:
                    break
                user_data.extend(page_data)

                extent = self._ndef_tlv_extent(user_data)
                if extent is not None:
                    target_bytes, ndef_len = extent
                    if target_bytes > max_ndef_bytes:
                        if self._debug >= 3:
                            logger.info(
                                "[%s %s] ntag_read_ndef_user_memory: "
                                "NDEF length=%d requires %d bytes; capped at "
                                "%d bytes by max_ndef_pages",
                                self._name, self._transport_name, ndef_len,
                                target_bytes, max_ndef_bytes)
                        target_bytes = max_ndef_bytes
                elif len(user_data) >= 16:
                    # No NDEF TLV in the initial chunk. Preserve the older
                    # fixed-window behavior for binary/non-NDEF tag formats.
                    target_bytes = fallback_bytes

                current_page += 4
                if current_page > 255:
                    break
                self._sleep(0.005)

            result = user_data[:min(len(user_data), target_bytes)]
            if self._debug >= 4 and ndef_len is not None:
                logger.info(
                    "[%s %s] ntag_read_ndef_user_memory: "
                    "NDEF length=%d read=%d bytes",
                    self._name, self._transport_name, ndef_len, len(result))
            return result
        finally:
            self._release_current_target(reason="ndef_user_memory_complete")

    def mifare_authenticate(self, block_addr, key, use_key_b=False):
        """Authenticate a MIFARE Classic sector using InDataExchange.

        block_addr is any block in the target sector (typically the sector trailer).
        key is a 6-byte sequence (list or bytes).  Returns True on success.
        """
        if self.current_target is None:
            return False
        auth_cmd = MIFARE_CMD_AUTH_B if use_key_b else MIFARE_CMD_AUTH_A
        uid = list(self.current_uid or [])[:4]
        cmd = ([_CMD_INDATAEXCHANGE, self.current_target, auth_cmd,
                block_addr & 0xFF]
               + list(key)[:6] + uid)
        payload = self._transceive(cmd, 0x41, read_len=12, timeout=1.0)
        if not payload or payload[0] != 0x00:
            if self._debug >= 3 and payload:
                logger.info(
                    "[%s %s] mifare_authenticate: block=%d key_%s "
                    "status=0x%02X",
                    self._name, self._transport_name, block_addr,
                    'B' if use_key_b else 'A', payload[0])
            return False
        return True

    def mifare_read_block(self, block_addr):
        """Read 16 bytes from a MIFARE Classic block (sector must be pre-authenticated).

        Returns bytes of length 16, or None on error.
        """
        if self.current_target is None:
            return None
        cmd = [_CMD_INDATAEXCHANGE, self.current_target,
               MIFARE_CMD_READ, block_addr & 0xFF]
        payload = self._transceive(cmd, 0x41,
                                   read_len=_MAX_RESPONSE_BYTES, timeout=1.0)
        if not payload or payload[0] != 0x00 or len(payload) < 17:
            return None
        return bytes(payload[1:17])

    def mifare_read_authenticated_blocks(self, sector_keys, sectors,
                                         uid_bytes=None, use_key_b=False):
        """Authenticate and read data blocks from the given sectors.

        sector_keys : list of 16 × 6-byte key values (index = sector number),
                      Key A by default or Key B when use_key_b is True.
        sectors     : list of sector numbers to read (e.g. [0, 1, 2, 3, 4]).
        uid_bytes   : tag UID bytes (4 bytes for MIFARE Classic 1K); stored in
                      the returned dict for parse_tag().
        use_key_b   : authenticate with Key B instead of Key A (e.g. Creality
                      CFS/K1/K2 sector 1, which uses a UID-derived Key B).

        Returns {"uid_bytes": bytes, "blocks": {abs_block_index: bytes}} where
        abs_block_index is the absolute block number (0-63 for MIFARE Classic 1K).
        Sector trailer blocks (4*s+3) are never included.  Failed sectors are
        reported as auth_failed_sectors/read_failed_blocks so callers can
        distinguish a clean partial decode from an incomplete rich read.

        The target must be active for the whole auth/read sequence because MIFARE
        Classic authentication state is tied to the current RF session, so this
        re-selects first if a previous read already released it.

        Releases the target in a finally block (same pattern as ntag_read_user_memory).
        """
        blocks = {}
        auth_failed_sectors = []
        read_failed_blocks = []
        try:
            self._ensure_active_target(expect_uid_bytes=uid_bytes)
            for sector in sectors:
                trailer = sector * 4 + 3
                key = sector_keys[sector] if sector < len(sector_keys) else None
                if key is None:
                    continue
                if not self.mifare_authenticate(trailer, key, use_key_b=use_key_b):
                    auth_failed_sectors.append(sector)
                    if self._debug >= 3:
                        logger.info(
                            "[%s %s] mifare_read_authenticated_blocks: "
                            "sector %d auth failed — skipping",
                            self._name, self._transport_name, sector)
                    continue
                for blk_offset in range(3):
                    block_addr = sector * 4 + blk_offset
                    data = self.mifare_read_block(block_addr)
                    if data is not None:
                        blocks[block_addr] = data
                    else:
                        read_failed_blocks.append(block_addr)
                        if self._debug >= 3:
                            logger.info(
                                "[%s %s] mifare_read_authenticated_blocks: "
                                "block %d read failed",
                                self._name, self._transport_name, block_addr)
            result = {"uid_bytes": bytes(uid_bytes or []), "blocks": blocks}
            if auth_failed_sectors:
                result["auth_failed_sectors"] = auth_failed_sectors
            if read_failed_blocks:
                result["read_failed_blocks"] = read_failed_blocks
            return result
        finally:
            self._release_current_target(reason="mifare_read_complete")

    # ─────────────────────────────────────────────────────────────────────────
    # Initialization and lifecycle
    # ─────────────────────────────────────────────────────────────────────────

    def _wake_pn532(self, attempts=3):
        """
        Wake the PN532 from power-save mode using GetFirmwareVersion.

        Each attempt is _transport_wake_preamble() then ONE GetFirmwareVersion
        exchange. Deliberately one exchange per attempt: on I2C two sequential
        i2c_read calls in a single attempt caused recursive send → _do_send loops
        in Klipper's mcu.py.

        First attempt waits 150 ms after TX (cold-start settling).
        Subsequent attempts wait 75 ms.  A 50 ms gap separates each attempt.

        Returns True if the chip responded, False if all attempts failed.
        """
        for attempt in range(attempts):
            if self._debug >= 4:
                logger.info(
                    "[%s %s] _wake_pn532: attempt %d/%d — "
                    "sending GetFirmwareVersion",
                    self._name, self._transport_name, attempt + 1, attempts)
            try:
                # Inside the loop, not once before it: a retry means the previous
                # burst did not take. Costs one no-op call per attempt on I2C/SPI.
                self._transport_wake_preamble()
                version = self.get_firmware_version()
                if version is not None:
                    logger.info(
                        "[%s %s] _wake_pn532: OK on attempt %d — "
                        "IC=0x%02X Ver=%d.%d",
                        self._name, self._transport_name, attempt + 1,
                        version['ic'], version['version'], version['revision'])
                    return True
                if self._debug >= 4:
                    logger.info(
                        "[%s %s] _wake_pn532: attempt %d — "
                        "no valid response",
                        self._name, self._transport_name, attempt + 1)
            except Exception as e:
                # A cold chip routinely misses the first attempt, so that one is
                # trace-only; a later failure is worth reporting.
                if attempt > 0 or self._debug >= 4:
                    logger.info(
                        "[%s %s] _wake_pn532: attempt %d failed: %s\n%s",
                        self._name, self._transport_name, attempt + 1,
                        e, traceback.format_exc())
            self._sleep(0.050)

        logger.warning("[%s %s] _wake_pn532: failed after %d attempts — "
                    "check wiring",
                    self._name, self._transport_name, attempts)
        return False

    def init(self):
        """
        Wake the PN532 then configure it for ISO14443A normal operation.

        Sends GetFirmwareVersion (with retries) to bring the chip out of
        power-save, then SAMConfiguration (Normal mode, no SAM timeout,
        no IRQ output).  Must be called once after klippy:connect.

        Raises RuntimeError if the chip does not respond after retries.

        When low_level_debug is enabled the init sequence is skipped entirely.
        The reader is left in its power-on state so all I2C/SPI transactions
        can be driven manually from the Klipper console (RAW_WRITE, RAW_CMD,
        etc.) without any driver-initiated traffic interfering.
        """
        if self._low_level_debug:
            logger.info("[%s %s] init: low_level_debug enabled — "
                     "skipping wake and SAMConfiguration",
                     self._name, self._transport_name)
            return

        if self._debug >= 4:
            logger.info("[%s %s] init: starting wake sequence",
                        self._name, self._transport_name)

        if not self._wake_pn532():
            raise RuntimeError(
                "[%s %s] did not respond — check wiring"
                % (self._name, self._transport_name))

        if self._debug >= 4:
            logger.info("[%s %s] init: sending SAMConfiguration "
                        "(Normal mode, timeout=0, no IRQ)",
                        self._name, self._transport_name)

        # SAMConfiguration: Normal mode(0x01), timeout=0x00, IRQ=0x00.
        # See sam_config() for why the defaults differ from HH_code.
        if not self.sam_config():
            logger.warning("[%s %s] init: SAMConfiguration "
                        "no response — reader may be unstable",
                        self._name, self._transport_name)
        elif self._debug >= 4:
            logger.info("[%s %s] init: SAMConfiguration OK",
                        self._name, self._transport_name)

    def is_alive(self):
        """
        Return True if the PN532 responds to GetFirmwareVersion.

        Kept for API compatibility with older reader drivers — callers should call
        init() first and check for RuntimeError rather than calling is_alive()
        standalone.
        """
        try:
            return self.get_firmware_version() is not None
        except Exception as e:
            if self._debug >= 4:
                logger.info("[%s %s] is_alive: error: %s\n%s",
                            self._name, self._transport_name,
                            e, traceback.format_exc())
            return False

    def read_tag(self, timeout=None):
        """
        Attempt to read the UID of any tag in the RF field.

        Uses InListPassiveTarget to let the PN532 handle REQA / ANTICOLL /
        SELECT internally, then InRelease to deselect so the next scan starts
        clean.  No data is read from tag memory.

        Parameters
        ----------
        timeout : float or None
            Override the scan timeout passed to read_target().  When None the
            driver default (transceive_delay + 0.100) is used.  Pass a shorter
            value for in-flight continuous probes to reduce blocking time.

        Returns
        -------
        str
            Tag UID as uppercase hex (8, 10, or 14 chars for 4-, 5-, 7-byte UIDs).
        None
            No tag in the RF field, or a communication error occurred.
        """
        try:
            target_info = self.read_target(timeout=timeout)
            if target_info is None:
                return None

            uid_hex = target_info['uid']
            self._release_current_target(reason="read_tag_complete")

            if self._debug >= 3:
                logger.info("[%s %s] read_tag: uid=%s",
                            self._name, self._transport_name, uid_hex)

            return uid_hex
        except Exception as e:
            if self._debug >= 3:
                logger.info("[%s %s] read_tag: error "
                            "(tag removed mid-scan?): %s\n%s",
                            self._name, self._transport_name,
                            e, traceback.format_exc())
            return None


# =============================================================================
# PN532Driver — I2C transport
# =============================================================================

class PN532Driver(_PN532Base):
    """
    Driver for one PN532 NFC reader module connected via I2C.

    Reads only the tag UID.
    No data is read from tag memory; tags never need to be written to.

    Provides the reader interface used by NFCGate.

    Parameters
    ----------
    i2c : MCU_I2C
        A Klipper MCU_I2C object configured for this reader's I2C address.
        Must be fully initialised (klippy:connect completed) before calling
        init() or read_tag().
    name : str
        The reader's config section name ([mmu_nfc_reader <name>]), used only
        as a logging label.
    transceive_delay : float
        Seconds to wait after InListPassiveTarget before reading the result.
        The PN532 scans until a tag is found or its internal timer expires.
        250 ms is a safe default.
    crc_delay : float
        Seconds to wait after InRelease.
        50 ms is conservative; 20 ms usually works.
    debug : int
        0 = silent, 1 = major events, 2 = full trace.
    """

    def __init__(self, i2c, name,
                 transceive_delay=0.250,
                 crc_delay=0.050,
                 debug=1,
                 low_level_debug=False,
                 sleep_fn=None,
                 time_fn=None):
        self._i2c = i2c
        self._transport_name = 'pn532/i2c'
        super().__init__(name, transceive_delay, crc_delay, debug, low_level_debug,
                         sleep_fn=sleep_fn, time_fn=time_fn)

    def init(self):
        # Checked here, not in __init__: i2c_transfer_cmd is bound in build_config()
        self.startup_warnings = []
        if not status_supported(self._i2c):
            logger.warning("[%s pn532/i2c] WARNING: %s", self._name, NO_STATUS_WARNING)
            self.startup_warnings.append(NO_STATUS_WARNING)
        super().init()

    # ─────────────────────────────────────────────────────────────────────────
    # Frame parsing — I2C frames include a leading STATUS byte
    # ─────────────────────────────────────────────────────────────────────────

    @staticmethod
    def _check_frame(raw, expected_cmd_resp):
        """
        Validate a raw I2C read buffer and return the payload bytes.

        Parameters
        ----------
        raw : list / bytearray
            The full byte sequence returned by i2c_read(), including the
            leading STATUS byte.
        expected_cmd_resp : int
            The command-response code we expect at raw[_OFF_CMD].

        Returns
        -------
        list of int or None
            Payload bytes (after TFI and CMD_RESP), or None on any error.
        """
        if len(raw) < _OFF_PAYLOAD:
            return None
        if raw[_OFF_STATUS] != 0x01:              # PN532 not ready
            return None
        if raw[1] != 0x00 or raw[2] != 0x00 or raw[3] != 0xFF:
            return None                            # Corrupted start code
        if raw[_OFF_TFI] != _TFI_PN532_TO_HOST:
            return None
        if raw[_OFF_CMD] != expected_cmd_resp:
            return None
        length  = raw[_OFF_LEN]
        payload = list(raw[_OFF_PAYLOAD: _OFF_PAYLOAD + length - 2])
        return payload                             # Bytes after TFI and CMD_RESP

    # ─────────────────────────────────────────────────────────────────────────
    # I2C transport
    # ─────────────────────────────────────────────────────────────────────────

    # Status-checked when the MCU firmware has i2c_transfer, so a NACK raises
    # I2CStatusError instead of shutting the MCU down. The fallback must not pass
    # retry=: bus.MCU_I2C on Klipper <= v0.13.0 does not accept it.

    def _i2c_read(self, length, label=None):
        if status_supported(self._i2c):
            return bytearray(transfer_checked(
                self._i2c, [], length, label=label)[1])
        return bytearray(self._i2c.i2c_read([], length)['response'])

    def _i2c_write(self, data, label=None):
        if status_supported(self._i2c):
            transfer_checked(self._i2c, data, 0, label=label)
            return
        self._i2c.i2c_write(data)

    def _send(self, cmd_and_params):
        """Write a command frame to the PN532."""
        frame = self._build_frame(cmd_and_params)
        if self._debug >= 4:
            logger.info("[%s pn532/i2c] _send: TX  cmd=0x%02X  frame=%s",
                        self._name, cmd_and_params[0],
                        ' '.join('%02X' % b for b in frame))
        self._i2c_write(frame, label='cmd')

    # -- Non-blocking probe primitives (see _PN532Base) ----------------------
    #
    # The single-transaction halves of _read_ack()/_recv(): those poll the status
    # byte in a loop with sleeps, these do exactly one bus operation each so the
    # probe state machine can be driven from a reactor timer.

    def _probe_status_ready(self):
        """True if the PN532 has a frame waiting (one 1-byte status read)."""
        raw = self._i2c_read(1, label='status')
        return (raw[0] if raw else 0xFF) == 0x01

    def _probe_fetch_ack(self):
        """Read and validate the ACK frame. Only call when status is ready."""
        raw = self._i2c_read(7, label='ack')
        # The I2C read includes the leading status byte, so a good ACK is
        # 0x01 followed by the 6 ACK bytes.
        return len(raw) >= 7 and raw[0] == 0x01 and list(raw[1:]) == PN532_ACK

    def _probe_fetch_response(self, expected_cmd_resp, read_len):
        """Read and parse a response frame. Only call when status is ready."""
        raw = self._i2c_read(read_len, label='response')
        return self._check_frame(raw, expected_cmd_resp)

    def _probe_send_abort(self):
        """Write a bare ACK frame to cancel the command in flight."""
        self._i2c_write(list(PN532_ACK), label='abort')

    def _read_ack(self, timeout=1.0, poll_interval=0.005):
        """
        Wait for and validate the PN532 ACK frame after a command write.

        I2C ACK reads include the leading PN532 status byte, so the complete
        successful read is:
          [0x01, 0x00, 0x00, 0xFF, 0x00, 0xFF, 0x00]
        """
        deadline = self._now() + timeout
        while self._now() < deadline:
            try:
                ready_raw = self._i2c_read(1, label='status')
                status = ready_raw[0] if ready_raw else 0xFF
            except I2CStatusError as e:
                logger.info("[%s pn532/i2c] _read_ack: ready read failed: %s", self._name, e)
                return False
            except Exception as e:
                logger.error("[%s pn532/i2c] _read_ack: ready read failed: %s\n%s",
                          self._name, e, traceback.format_exc())
                return False

            if self._debug >= 4:
                logger.info("[%s pn532/i2c] _read_ack: ready=%s",
                            self._name,
                            ' '.join('%02X' % b for b in ready_raw))

            if status == 0x01:
                try:
                    raw = self._i2c_read(7, label='ack')
                    ack = list(raw[1:])
                    ok = len(raw) >= 7 and raw[0] == 0x01 and ack == PN532_ACK
                    if self._debug >= 4:
                        logger.info("[%s pn532/i2c] _read_ack: raw=%s ok=%s",
                                    self._name,
                                    ' '.join('%02X' % b for b in raw),
                                    ok)
                    return ok
                except I2CStatusError as e:
                    logger.info("[%s pn532/i2c] _read_ack: ACK read failed: %s", self._name, e)
                    return False
                except Exception as e:
                    logger.error("[%s pn532/i2c] _read_ack: ACK read failed: %s\n%s",
                              self._name, e, traceback.format_exc())
                    return False

            self._sleep(poll_interval)

        if self._debug >= 4:
            logger.info("[%s pn532/i2c] _read_ack: timeout after %.3fs",
                        self._name, timeout)
        return False

    def _recv(self, expected_cmd_resp, read_len=_MAX_RESPONSE_BYTES,
              timeout=1.0, poll_interval=0.005):
        """
        Poll the PN532 with 1-byte reads until STATUS=0x01 (ready),
        then read the full response frame.

        Parameters
        ----------
        expected_cmd_resp : int
            The response command byte expected at raw[_OFF_CMD].
        read_len : int
            Number of bytes to read for the full response frame.
        timeout : float
            Maximum seconds to poll before giving up.
        poll_interval : float
            Seconds to wait between poll attempts.
        """
        deadline = self._now() + timeout
        while self._now() < deadline:
            try:
                raw1 = self._i2c_read(1, label='status')
                pn_status = raw1[0] if raw1 else 0xFF
            except I2CStatusError as e:
                logger.info("[%s pn532/i2c] _recv: poll failed: %s", self._name, e)
                return None
            except Exception as e:
                logger.error("[%s pn532/i2c] _recv: poll failed: %s\n%s",
                          self._name, e, traceback.format_exc())
                return None

            if self._debug >= 4:
                logger.info("[%s pn532/i2c] _recv: poll result=%s pn_status=0x%02X",
                            self._name,
                            ' '.join('%02X' % b for b in raw1),
                            pn_status)

            if pn_status == 0x01:
                try:
                    raw = self._i2c_read(read_len, label='response')
                    payload = self._check_frame(raw, expected_cmd_resp)
                    if self._debug >= 4:
                        status_byte = raw[0] if raw else 0xFF
                        if payload is not None:
                            logger.info(
                                "[%s pn532/i2c] _recv: DATA: expect=0x%02X "
                                "pn_status=0x%02X raw=%s",
                                self._name, expected_cmd_resp, status_byte,
                                ' '.join('%02X' % b for b in raw))
                            logger.info("[%s pn532/i2c] _recv: payload: %s",
                                        self._name,
                                        ' '.join('%02X' % b for b in payload))
                        else:
                            logger.info(
                                "[%s pn532/i2c] _recv: DATA ERROR: expect=0x%02X "
                                "pn_status=0x%02X raw=%s",
                                self._name, expected_cmd_resp, status_byte,
                                ' '.join('%02X' % b for b in raw) if raw else '(empty)')
                    return payload
                except I2CStatusError as e:
                    logger.info("[%s pn532/i2c] _recv: DATA read failed: %s", self._name, e)
                    return None
                except Exception as e:
                    logger.error("[%s pn532/i2c] _recv: DATA read failed: %s\n%s",
                              self._name, e, traceback.format_exc())
                    return None

            self._sleep(poll_interval)

        if self._debug >= 4:
            logger.info("[%s pn532/i2c] _recv: timeout after %.3fs waiting for ready",
                        self._name, timeout)
        return None

    # ─────────────────────────────────────────────────────────────────────────
    # Low-level I2C debug tools
    # ─────────────────────────────────────────────────────────────────────────

    def low_level_raw_write(self, data):
        """
        Write raw bytes to the PN532 I2C device.

        This intentionally bypasses frame construction and ACK handling.  It is
        only available when low_level_debug is enabled in config.
        """
        self._require_low_level_debug()
        payload = [b & 0xFF for b in data]
        self._i2c_write(payload, label='raw_write')
        return payload

    def low_level_raw_read(self, length):
        """
        Read raw bytes directly from the PN532 I2C device.

        The first byte returned by PN532 I2C reads is the PN532 status byte.
        """
        self._require_low_level_debug()
        return list(self._i2c_read(length, label='raw_read'))

    def low_level_command_write(self, cmd_and_params):
        """Build and write a PN532 command frame without reading ACK/response."""
        self._require_low_level_debug()
        frame = self.low_level_command_frame(cmd_and_params)
        self._i2c_write(frame, label='raw_cmd')
        return frame

    def low_level_ready_read(self):
        """Read the one-byte PN532 I2C ready/busy status."""
        return self.low_level_raw_read(1)

    def low_level_ack_read(self, length=7):
        """
        Run the console-style ACK probe: read READY, then read ACK bytes.

        Returns (ready_bytes, ack_bytes).  ack_bytes includes the leading I2C
        status byte because this is deliberately raw diagnostic output.
        """
        self._require_low_level_debug()
        ready = self.low_level_raw_read(1)
        if not ready or ready[0] != 0x01:
            return ready, []
        return ready, self.low_level_raw_read(length)


# =============================================================================
# PN532SPIDriver — SPI transport
# =============================================================================
#
# PN532 SPI protocol overview
# ───────────────────────────
# SPI mode 0 (CPOL=0, CPHA=0), LSB first.  Each transaction is framed by CS.
#
# Direction bytes (sent as first byte of every CS transaction):
#   0x01  Data Writing  — host sends a command frame to the PN532
#   0x02  Status Reading — host polls whether the PN532 has a response ready
#                          PN532 returns 0x01 when ready, 0x00 when busy
#   0x03  Data Reading  — host reads the response frame from the PN532
#
# All bytes (direction byte and frame bytes) are transmitted LSB first.
# Most SPI controllers (including the RP2040 default) send MSB first, so
# every byte is bit-reversed in software before sending and after receiving.
#
# The response frame in SPI mode does NOT include the STATUS prefix byte that
# appears in the I2C response.  The frame starts directly with the preamble:
#   [0x00, 0x00, 0xFF, LEN, LCS, TFI, CMD, payload..., DCS, 0x00]
#
# Public interface is identical to PN532Driver (I2C).

# Byte offsets for a frame that starts at the preamble, with no STATUS prefix.
# Shared by SPI and HSU/UART; only I2C prepends a status byte (see _OFF_* above).
_SPI_OFF_LEN     = 3
_SPI_OFF_TFI     = 5
_SPI_OFF_CMD     = 6
_SPI_OFF_PAYLOAD = 7


def check_preambled_frame(raw, expected_cmd_resp):
    """
    Validate a PN532 frame that begins at the preamble and return the payload.

    Shared by the SPI and HSU/UART transports, whose frames both start directly
    with [0x00, 0x00, 0xFF, LEN, LCS, TFI, CMD, payload..., DCS, 0x00] - unlike
    I2C, which prefixes a STATUS byte (see PN532Driver._check_frame).

    Returns the payload bytes after TFI and CMD_RESP, or None on any error.

    Note this deliberately checks neither LCS nor DCS. On SPI the host chooses the
    read length so a short/garbled frame simply fails the checks below. On UART
    that would NOT be safe on its own - _HSUFrameReader verifies both checksums
    before handing a frame over, and this function relies on it. Two-party
    invariant: don't call this with unverified UART bytes.
    """
    if len(raw) < _SPI_OFF_PAYLOAD:
        return None
    if raw[0] != 0x00 or raw[1] != 0x00 or raw[2] != 0xFF:
        return None
    if raw[_SPI_OFF_TFI] != _TFI_PN532_TO_HOST:
        return None
    if raw[_SPI_OFF_CMD] != expected_cmd_resp:
        return None
    length  = raw[_SPI_OFF_LEN]
    return list(raw[_SPI_OFF_PAYLOAD: _SPI_OFF_PAYLOAD + length - 2])

# PN532 SPI direction bytes (before bit reversal)
_SPI_DIR_WRITE        = 0x01
_SPI_DIR_READ_STATUS  = 0x02
_SPI_DIR_READ_DATA    = 0x03


def _rev8(b):
    """Reverse the bits in a single byte (PN532 SPI is LSB first)."""
    b = ((b & 0xF0) >> 4) | ((b & 0x0F) << 4)
    b = ((b & 0xCC) >> 2) | ((b & 0x33) << 2)
    b = ((b & 0xAA) >> 1) | ((b & 0x55) << 1)
    return b


def _rev_list(data):
    """Bit-reverse every byte in a list."""
    return [_rev8(b) for b in data]


class PN532SPIDriver(_PN532Base):
    """
    Driver for one PN532 NFC reader module connected via SPI.

    Reads only the tag UID.  No data is ever written to the tag.
    The public interface is identical to PN532Driver (I2C variant).

    Parameters
    ----------
    spi : MCU_SPI
        A Klipper MCU_SPI object configured for this reader's CS pin.
        Must be fully initialised (klippy:connect completed) before calling
        init() or read_tag().
    name : str
        The reader's config section name ([mmu_nfc_reader <name>]), used only
        as a logging label.
    transceive_delay : float
        Scan timeout passed to InListPassiveTarget poll loop.
    crc_delay : float
        Timeout for InRelease and SAMConfiguration responses.
    debug : int
        0 = silent, 1 = major events, 2 = full trace.
    """

    def __init__(self, spi, name,
                 transceive_delay=0.250,
                 crc_delay=0.050,
                 debug=1,
                 low_level_debug=False,
                 sleep_fn=None,
                 time_fn=None):
        self._spi = spi
        self._transport_name = 'pn532/spi'
        super().__init__(name, transceive_delay, crc_delay, debug, low_level_debug,
                         sleep_fn=sleep_fn, time_fn=time_fn)

    # ─────────────────────────────────────────────────────────────────────────
    # Frame parsing — SPI frames have no STATUS prefix
    # ─────────────────────────────────────────────────────────────────────────

    # SPI frames have no STATUS prefix byte — the frame starts with the preamble
    # [0x00, 0x00, 0xFF, ...] at offset 0, exactly like HSU/UART, so the parser is
    # shared. See check_preambled_frame() above.
    _check_frame = staticmethod(check_preambled_frame)

    # ─────────────────────────────────────────────────────────────────────────
    # SPI transport
    # ─────────────────────────────────────────────────────────────────────────
    #WORK IN PROGRESS — NOT IMPLEMENTED / NOT SUPPORTED -------------------------
    # ██╗    ██╗ ██████╗ ██████╗ ██╗  ██╗     ██╗███╗   ██╗
    # ██║    ██║██╔═══██╗██╔══██╗██║ ██╔╝     ██║████╗  ██║
    # ██║ █╗ ██║██║   ██║██████╔╝█████╔╝      ██║██╔██╗ ██║
    # ██║███╗██║██║   ██║██╔══██╗██╔═██╗      ██║██║╚██╗██║
    # ╚███╔███╔╝╚██████╔╝██║  ██║██║  ██╗     ██║██║ ╚████║
    #  ╚══╝╚══╝  ╚═════╝ ╚═╝  ╚═╝╚═╝  ╚═╝     ╚═╝╚═╝  ╚═══╝
    #
    # ██████╗ ██████╗  ██████╗  ██████╗ ██████╗ ███████╗███████╗███████╗
    # ██╔══██╗██╔══██╗██╔═══██╗██╔════╝ ██╔══██╗██╔════╝██╔════╝██╔════╝
    # ██████╔╝██████╔╝██║   ██║██║  ███╗██████╔╝█████╗  ███████╗███████╗
    # ██╔═══╝ ██╔══██╗██║   ██║██║   ██║██╔══██╗██╔══╝  ╚════██║╚════██║
    # ██║     ██║  ██║╚██████╔╝╚██████╔╝██║  ██║███████╗███████║███████║
    # ╚═╝     ╚═╝  ╚═╝ ╚═════╝  ╚═════╝ ╚═╝  ╚═╝╚══════╝╚══════╝╚══════╝

    def _send(self, cmd_and_params):
        """Write a command frame to the PN532 (direction byte 0x01)."""
        frame = self._build_frame(cmd_and_params)
        wire  = _rev_list([_SPI_DIR_WRITE] + frame)
        if self._debug >= 4:
            logger.info("[%s pn532/spi] _send: TX  cmd=0x%02X  frame=%s",
                        self._name, cmd_and_params[0],
                        ' '.join('%02X' % b for b in frame))
        self._spi.spi_send(wire)

    # -- Non-blocking probe primitives (see _PN532Base) ----------------------
    #
    # The single-transaction halves of _read_ack()/_recv(). Unlike the I2C
    # transport, an SPI data read carries no leading status byte - the status is a
    # separate 0x02 transaction - so the ACK compares against the 6 bytes directly.

    def _probe_status_ready(self):
        """True if the PN532 has a frame waiting (one status transaction)."""
        resp = self._spi.spi_transfer(_rev_list([_SPI_DIR_READ_STATUS, 0x00]))
        return _rev8(bytearray(resp['response'])[1]) == 0x01

    def _probe_fetch_ack(self):
        """Read and validate the ACK frame. Only call when status is ready."""
        params = self._spi.spi_transfer(_rev_list([_SPI_DIR_READ_DATA] + [0x00] * 6))
        raw = bytearray(_rev8(b) for b in bytearray(params['response'])[1:])
        return list(raw) == PN532_ACK

    def _probe_fetch_response(self, expected_cmd_resp, read_len):
        """Read and parse a response frame. Only call when status is ready."""
        params = self._spi.spi_transfer(
            _rev_list([_SPI_DIR_READ_DATA] + [0x00] * read_len))
        raw = bytearray(_rev8(b) for b in bytearray(params['response'])[1:])
        return self._check_frame(raw, expected_cmd_resp)

    def _probe_send_abort(self):
        """Write a bare ACK frame to cancel the command in flight."""
        self._spi.spi_send(_rev_list([_SPI_DIR_WRITE] + list(PN532_ACK)))

    def _read_ack(self, timeout=1.0, poll_interval=0.005):
        """Wait for and validate the PN532 ACK frame after a SPI command write."""
        deadline = self._now() + timeout
        while self._now() < deadline:
            try:
                resp = self._spi.spi_transfer(_rev_list([_SPI_DIR_READ_STATUS, 0x00]))
                status = _rev8(bytearray(resp['response'])[1])
            except Exception as e:
                logger.error("[%s pn532/spi] _read_ack: status read failed: %s\n%s",
                          self._name, e, traceback.format_exc())
                return False

            if self._debug >= 4:
                logger.info("[%s pn532/spi] _read_ack: status=0x%02X",
                            self._name, status)

            if status == 0x01:
                try:
                    out = _rev_list([_SPI_DIR_READ_DATA] + [0x00] * 6)
                    params = self._spi.spi_transfer(out)
                    raw = bytearray(_rev8(b) for b in bytearray(params['response'])[1:])
                    ack = list(raw)
                    ok = ack == PN532_ACK
                    if self._debug >= 4:
                        logger.info("[%s pn532/spi] _read_ack: raw=%s ok=%s",
                                    self._name,
                                    ' '.join('%02X' % b for b in raw),
                                    ok)
                    return ok
                except Exception as e:
                    logger.error("[%s pn532/spi] _read_ack: ACK read failed: %s\n%s",
                              self._name, e, traceback.format_exc())
                    return False

            self._sleep(poll_interval)

        if self._debug >= 4:
            logger.info("[%s pn532/spi] _read_ack: timeout after %.3fs",
                        self._name, timeout)
        return False

    def _recv(self, expected_cmd_resp, read_len=_MAX_RESPONSE_BYTES,
              timeout=1.0, poll_interval=0.005):
        """
        Poll the PN532 with status reads (direction byte 0x02) until ready
        (0x01), then read the full response frame (direction byte 0x03).

        Parameters
        ----------
        expected_cmd_resp : int
            The response command byte expected at raw[_SPI_OFF_CMD].
        read_len : int
            Number of frame bytes to read (not including the direction byte).
        timeout : float
            Maximum seconds to poll before giving up.
        poll_interval : float
            Seconds between poll attempts.
        """
        deadline = self._now() + timeout
        while self._now() < deadline:
            try:
                # Send direction byte 0x02, read 1 status byte back
                resp   = self._spi.spi_transfer(_rev_list([_SPI_DIR_READ_STATUS, 0x00]))
                status = _rev8(bytearray(resp['response'])[1])
            except Exception as e:
                logger.error("[%s pn532/spi] _recv: poll failed: %s\n%s",
                          self._name, e, traceback.format_exc())
                return None

            if self._debug >= 4:
                logger.info("[%s pn532/spi] _recv: poll status=0x%02X",
                            self._name, status)

            if status == 0x01:
                try:
                    # Send direction byte 0x03, read read_len data bytes
                    out    = _rev_list([_SPI_DIR_READ_DATA] + [0x00] * read_len)
                    params = self._spi.spi_transfer(out)
                    raw    = bytearray(_rev8(b) for b in bytearray(params['response'])[1:])
                    payload = self._check_frame(raw, expected_cmd_resp)
                    if self._debug >= 4:
                        if payload is not None:
                            logger.info(
                                "[%s pn532/spi] _recv: DATA: expect=0x%02X raw=%s",
                                self._name, expected_cmd_resp,
                                ' '.join('%02X' % b for b in raw))
                            logger.info("[%s pn532/spi] _recv: payload: %s",
                                        self._name,
                                        ' '.join('%02X' % b for b in payload))
                        else:
                            logger.info(
                                "[%s pn532/spi] _recv: DATA ERROR: expect=0x%02X raw=%s",
                                self._name, expected_cmd_resp,
                                ' '.join('%02X' % b for b in raw) if raw else '(empty)')
                    return payload
                except Exception as e:
                    logger.error("[%s pn532/spi] _recv: DATA read failed: %s\n%s",
                              self._name, e, traceback.format_exc())
                    return None

            self._sleep(poll_interval)

        if self._debug >= 4:
            logger.info("[%s pn532/spi] _recv: timeout after %.3fs",
                        self._name, timeout)
        return None

    # ─────────────────────────────────────────────────────────────────────────
    # Low-level SPI debug tools -- WIP, not implemented yet
    # ─────────────────────────────────────────────────────────────────────────

    def low_level_raw_write(self, data):
        """Send raw bytes over SPI without adding PN532 framing."""
        self._require_low_level_debug()
        payload = [b & 0xFF for b in data]
        self._spi.spi_send(_rev_list(payload))
        return payload

    def low_level_raw_read(self, length):
        """
        Read raw bytes using PN532 SPI data-read direction.

        Returned bytes are de-bit-reversed and do not include the direction byte.
        """
        self._require_low_level_debug()
        out = _rev_list([_SPI_DIR_READ_DATA] + [0x00] * length)
        result = self._spi.spi_transfer(out)
        return list(_rev8(b) for b in bytearray(result.get('response', []))[1:])

    def low_level_command_write(self, cmd_and_params):
        """Build and write a PN532 command frame using SPI write direction."""
        self._require_low_level_debug()
        frame = self.low_level_command_frame(cmd_and_params)
        self._spi.spi_send(_rev_list([_SPI_DIR_WRITE] + frame))
        return frame

    def low_level_ready_read(self):
        """Read the one-byte PN532 SPI ready/busy status."""
        self._require_low_level_debug()
        result = self._spi.spi_transfer(_rev_list([_SPI_DIR_READ_STATUS, 0x00]))
        return [_rev8(bytearray(result.get('response', []))[1])]

    def low_level_ack_read(self, length=6):
        """Read READY status, then read the ACK frame bytes."""
        self._require_low_level_debug()
        ready = self.low_level_ready_read()
        if not ready or ready[0] != 0x01:
            return ready, []
        return ready, self.low_level_raw_read(length)


# =============================================================================
# NFC low-level debug command helpers
# =============================================================================

def get_low_level_debug(config, default=False):
    """Read the guarded raw PN532 debug flag."""
    return config.getboolean(
        'low_level_debug',
        config.getboolean('Low_Level_debug', default))


def _ll_parse_hex_bytes(value):
    value = value.replace(',', ' ').replace(':', ' ').replace('-', ' ')
    data = []
    for token in value.split():
        token = token.strip().strip('"\'')
        if not token:
            continue
        if token.lower().startswith('0x'):
            token = token[2:]
        data.append(int(token, 16) & 0xFF)
    return data


def _ll_hex(data):
    return ' '.join('%02X' % (b & 0xFF) for b in data)


def low_level_debug_requested(gcmd):
    return (
        gcmd.get_int("HELP", 0) or
        gcmd.get("STEP", None) is not None or
        gcmd.get_int("RAW_READ", 0) or
        gcmd.get("RAW_WRITE", None) is not None or
        gcmd.get("RAW_CMD", None) is not None or
        gcmd.get_int("READY_READ", 0) or
        gcmd.get_int("ACK_READ", 0))


def low_level_debug_help_lines(command_base):
    return [
        "PN532 is NOT initialized. Run Phase 1 + Phase 2 before anything else.",
        "--- Phase 1: Wake and firmware check (REQUIRED) ---",
        "1. %s STEP=WAKEUP" % command_base,
        "2. %s STEP=READY" % command_base,
        "3. %s STEP=FIRMWARE_WRITE" % command_base,
        "4. %s STEP=FIRMWARE_ACK" % command_base,
        "5. %s STEP=FIRMWARE_READY" % command_base,
        "6. %s STEP=FIRMWARE_RESPONSE" % command_base,
        "   Direct ACK timing probe (optional):",
        "   %s STEP=FIRMWARE_ACK_DIRECT DELAY=0.050" % command_base,
        "--- Phase 2: SAMConfiguration (REQUIRED) ---",
        "7. %s STEP=SAM_WRITE" % command_base,
        "8. %s STEP=SAM_ACK" % command_base,
        "9. %s STEP=SAM_READY" % command_base,
        "10. %s STEP=SAM_RESPONSE" % command_base,
        "--- Phase 3: Tag detect (optional, requires Phase 1 + 2) ---",
        "11. %s STEP=PASSIVE_WRITE" % command_base,
        "12. %s STEP=PASSIVE_ACK" % command_base,
        "13. %s STEP=PASSIVE_READY" % command_base,
        "14. %s STEP=PASSIVE_RESPONSE LEN=30" % command_base,
        "--- Raw tools ---",
        "%s RAW_READ=1 LEN=1" % command_base,
        "%s RAW_WRITE=00" % command_base,
        "%s RAW_CMD=02" % command_base,
        "%s READY_READ=1" % command_base,
        "%s ACK_READ=1 LEN=7" % command_base,
    ]


def _ll_response(gcmd, label, message):
    gcmd.respond_info("[%s]: %s" % (label, message))


def _ll_next(gcmd, label, command_base, next_args):
    _ll_response(gcmd, label, "NEXT: %s %s" % (command_base, next_args))


def _ll_write(gcmd, reader, label, op, data):
    _ll_response(gcmd, label, "%s WRITE before: %s" % (op, _ll_hex(data)))
    try:
        written = reader.low_level_raw_write(data)
    except I2CStatusError as e:
        # Anything but gcmd.error reaching the gcode dispatcher shuts Klipper down
        raise gcmd.error("[%s]: %s WRITE failed: %s" % (label, op, e))
    _ll_response(gcmd, label, "%s WRITE after: OK" % op)
    return written


def _ll_command_write(gcmd, reader, label, op, cmd_and_params):
    frame = reader.low_level_command_frame(cmd_and_params)
    _ll_write(gcmd, reader, label, op, frame)
    return frame


def _ll_read(gcmd, reader, label, op, length):
    _ll_response(gcmd, label, "%s READ before: %d byte(s)" % (op, length))
    try:
        data = reader.low_level_raw_read(length)
    except I2CStatusError as e:
        raise gcmd.error("[%s]: %s READ failed: %s" % (label, op, e))
    _ll_response(gcmd, label, "%s READ after: %s" % (op, _ll_hex(data)))
    return data


def _ll_ready(gcmd, reader, label):
    data = _ll_read(gcmd, reader, label, "READY", 1)
    if not data:
        _ll_response(gcmd, label, "READY result: no bytes returned")
        return False
    if data[0] == 0x01:
        _ll_response(gcmd, label, "READY result: ready (0x01)")
        return True
    if data[0] == 0x00:
        _ll_response(gcmd, label, "READY result: busy (0x00)")
    else:
        _ll_response(gcmd, label, "READY result: unknown status 0x%02X" % data[0])
    return False


def _ll_ack(gcmd, reader, label, command_base, length):
    ready_data = _ll_read(gcmd, reader, label, "ACK_READY", 1)
    if not ready_data:
        _ll_response(gcmd, label, "ACK_READY result: no bytes returned")
        return False
    if ready_data[0] != 0x01:
        _ll_response(
            gcmd, label,
            "ACK_READY result: busy/unknown 0x%02X; not reading ACK yet" %
            ready_data[0])
        _ll_next(gcmd, label, command_base, "STEP=%s" %
                 gcmd.get("STEP", "FIRMWARE_ACK").upper())
        return False
    ack_data = _ll_read(gcmd, reader, label, "ACK", length)
    return _ll_report_ack(gcmd, label, "ACK", ack_data, length)


def _ll_report_ack(gcmd, label, op, ack_data, length):
    if not ack_data:
        _ll_response(gcmd, label, "%s result: no bytes returned" % op)
        return False
    if length < 7:
        _ll_response(gcmd, label, "%s probe only: read %d byte(s), raw=%s" %
                     (op, length, _ll_hex(ack_data)))
        _ll_response(gcmd, label, "Try the same ACK step with LEN=%d next" %
                     min(length + 1, 7))
        return False
    if len(ack_data) >= 7 and ack_data[1:] == [0x00, 0x00, 0xFF, 0x00, 0xFF, 0x00]:
        _ll_response(gcmd, label, "%s status byte: 0x%02X" %
                     (op, ack_data[0]))
        _ll_response(gcmd, label, "%s frame: %s" %
                     (op, _ll_hex(ack_data[1:])))
        _ll_response(gcmd, label, "%s result: valid PN532 ACK" % op)
        return True
    if ack_data == [0x00, 0x00, 0xFF, 0x00, 0xFF, 0x00]:
        _ll_response(gcmd, label, "%s frame: %s" % (op, _ll_hex(ack_data)))
        _ll_response(gcmd, label, "%s result: valid PN532 ACK" % op)
        return True
    _ll_response(gcmd, label,
                 "%s result: invalid, expected 00 00 FF 00 FF 00" % op)
    return False


def _ll_parse_response(gcmd, label, name, data, expected_cmd):
    if not data:
        _ll_response(gcmd, label, "%s response: no bytes returned" % name)
        return False
    status = None
    if len(data) >= 4 and data[0] == 0x00 and data[1] == 0x00 and data[2] == 0xFF:
        frame = data
    else:
        status = data[0]
        frame = data[1:]
    if status is not None:
        _ll_response(gcmd, label, "%s status byte: 0x%02X" % (name, status))
    if len(frame) >= 7 and frame[0] == 0x00 and frame[1] == 0x00 and \
            frame[2] == 0xFF and frame[5] == 0xD5 and frame[6] == expected_cmd:
        if expected_cmd == 0x03 and len(frame) >= 11:
            _ll_response(gcmd, label,
                         "Firmware parsed: v%d.%d IC=0x%02X support=0x%02X" %
                         (frame[8], frame[9], frame[7], frame[10]))
        elif expected_cmd == 0x15:
            _ll_response(gcmd, label, "SAM response parsed: OK")
        elif expected_cmd == 0x4B:
            _ll_response(gcmd, label, "Passive response parsed header: OK")
        return True
    _ll_response(gcmd, label, "%s response did not match expected PN532 frame" % name)
    return False


def run_low_level_debug(gcmd, reader, label, command_base, enabled):
    if not low_level_debug_requested(gcmd):
        return False
    if not enabled:
        _ll_response(gcmd, label, "low_level_debug is disabled in config")
        return True
    if not hasattr(reader, 'low_level_raw_read'):
        _ll_response(gcmd, label, "reader does not support low-level debug")
        return True

    raw_write = gcmd.get("RAW_WRITE", None)
    if raw_write is not None:
        data = _ll_parse_hex_bytes(raw_write)
        _ll_write(gcmd, reader, label, "RAW", data)
        _ll_next(gcmd, label, command_base, "RAW_READ=1 LEN=1")
        return True
    raw_cmd = gcmd.get("RAW_CMD", None)
    if raw_cmd is not None:
        cmd = _ll_parse_hex_bytes(raw_cmd)
        _ll_command_write(gcmd, reader, label, "RAW_CMD", cmd)
        _ll_next(gcmd, label, command_base, "ACK_READ=1 LEN=7")
        return True
    if gcmd.get_int("RAW_READ", 0):
        length = gcmd.get_int("LEN", 1, minval=1, maxval=64)
        _ll_read(gcmd, reader, label, "RAW", length)
        return True
    if gcmd.get_int("READY_READ", 0):
        _ll_ready(gcmd, reader, label)
        return True
    if gcmd.get_int("ACK_READ", 0):
        length = gcmd.get_int("LEN", 7, minval=1, maxval=64)
        _ll_ack(gcmd, reader, label, command_base, length)
        return True

    step = gcmd.get("STEP", "HELP").upper()
    if step == "HELP":
        gcmd.respond_info('\n'.join(low_level_debug_help_lines(command_base)))
    elif step == "WAKEUP":
        _ll_write(gcmd, reader, label, "WAKEUP", [0x00])
        time.sleep(0.05)
        _ll_next(gcmd, label, command_base, "STEP=READY")
    elif step == "READY":
        if _ll_ready(gcmd, reader, label):
            _ll_next(gcmd, label, command_base, "STEP=FIRMWARE_WRITE")
    elif step == "FIRMWARE_WRITE":
        _ll_command_write(gcmd, reader, label, "FIRMWARE",
                          [PN532_COMMAND_GETFIRMWAREVERSION])
        _ll_next(gcmd, label, command_base, "STEP=FIRMWARE_ACK")
    elif step == "FIRMWARE_ACK":
        if _ll_ack(gcmd, reader, label, command_base,
                   gcmd.get_int("LEN", 7, minval=1, maxval=64)):
            _ll_next(gcmd, label, command_base, "STEP=FIRMWARE_READY")
    elif step == "FIRMWARE_READY":
        if _ll_ready(gcmd, reader, label):
            _ll_next(gcmd, label, command_base, "STEP=FIRMWARE_RESPONSE")
    elif step == "FIRMWARE_RESPONSE":
        data = _ll_read(gcmd, reader, label, "FIRMWARE_RESPONSE",
                        gcmd.get_int("LEN", 14, minval=1, maxval=64))
        if _ll_parse_response(gcmd, label, "Firmware", data, 0x03):
            _ll_next(gcmd, label, command_base, "STEP=SAM_WRITE")
    elif step == "FIRMWARE_ACK_DIRECT":
        delay = gcmd.get_float("DELAY", 0.050, minval=0.0, maxval=2.0)
        _ll_command_write(gcmd, reader, label, "FIRMWARE_DIRECT",
                          [PN532_COMMAND_GETFIRMWAREVERSION])
        _ll_response(gcmd, label,
                     "FIRMWARE_DIRECT waiting %.3f seconds before ACK read" % delay)
        time.sleep(delay)
        length = gcmd.get_int("LEN", 7, minval=1, maxval=64)
        data = _ll_read(gcmd, reader, label, "FIRMWARE_DIRECT_ACK", length)
        if _ll_report_ack(gcmd, label, "FIRMWARE_DIRECT_ACK", data, length):
            _ll_next(gcmd, label, command_base, "STEP=FIRMWARE_READY")
    elif step == "SAM_WRITE":
        _ll_command_write(gcmd, reader, label, "SAM",
                          [PN532_COMMAND_SAMCONFIGURATION, 0x01, 0x14, 0x01])
        _ll_next(gcmd, label, command_base, "STEP=SAM_ACK")
    elif step == "SAM_ACK":
        if _ll_ack(gcmd, reader, label, command_base,
                   gcmd.get_int("LEN", 7, minval=1, maxval=64)):
            _ll_next(gcmd, label, command_base, "STEP=SAM_READY")
    elif step == "SAM_READY":
        if _ll_ready(gcmd, reader, label):
            _ll_next(gcmd, label, command_base, "STEP=SAM_RESPONSE")
    elif step == "SAM_RESPONSE":
        data = _ll_read(gcmd, reader, label, "SAM_RESPONSE",
                        gcmd.get_int("LEN", 9, minval=1, maxval=64))
        if _ll_parse_response(gcmd, label, "SAM", data, 0x15):
            _ll_next(gcmd, label, command_base, "STEP=PASSIVE_WRITE")
    elif step == "PASSIVE_WRITE":
        _ll_command_write(gcmd, reader, label, "PASSIVE",
                          [PN532_COMMAND_INLISTPASSIVETARGET, 0x01, 0x00])
        _ll_next(gcmd, label, command_base, "STEP=PASSIVE_ACK")
    elif step == "PASSIVE_ACK":
        if _ll_ack(gcmd, reader, label, command_base,
                   gcmd.get_int("LEN", 7, minval=1, maxval=64)):
            _ll_next(gcmd, label, command_base, "STEP=PASSIVE_READY")
    elif step == "PASSIVE_READY":
        if _ll_ready(gcmd, reader, label):
            _ll_next(gcmd, label, command_base, "STEP=PASSIVE_RESPONSE LEN=30")
    elif step == "PASSIVE_RESPONSE":
        data = _ll_read(gcmd, reader, label, "PASSIVE_RESPONSE",
                        gcmd.get_int("LEN", 30, minval=1, maxval=64))
        if data:
            _ll_response(gcmd, label,
                         "Passive response raw includes leading transport/status byte")
        _ll_parse_response(gcmd, label, "Passive", data, 0x4B)
    else:
        _ll_response(gcmd, label, "Unknown STEP=%s" % step)
        gcmd.respond_info('\n'.join(low_level_debug_help_lines(command_base)))
    return True
