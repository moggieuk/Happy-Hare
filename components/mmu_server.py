# Happy Hare MMU Software
#
# Copyright (C) 2022-2026  moggieuk#6538 (discord)
#                          moggieuk@hotmail.com
#
# Original slicer parsing
# Copyright (C) 2023  Kieran Eglin <@kierantheman (discord)>, <kieran.eglin@gmail.com>
#
# RFID support
# Copyright (C) 2026  WoodWorker
#
# RFID Spool auto-create
# Copyright (C) 2026 lameandboard
#
# Orcaslicer Color Mixing Support
# Copyright (C) 2026 lanpartyceo <@kaemar (discord)>
#
# Happy Hare's Moonraker component. It runs inside Moonraker (not Klipper) and
# performs two largely independent jobs:
# 
# 1. Spoolman bridge (the MmuServer class)
#    -------------------------------------
#    Provides the asynchronous glue between Happy Hare (running in Klipper) and a
#    Spoolman filament database. Happy Hare invokes the methods here as Moonraker
#    remote methods (via webhooks.call_remote_method), they talk to Spoolman over
#    its REST API using Moonraker's async HttpClient, and results are handed back
#    to Klipper by running MMU_* gcode commands. Nothing here blocks Klipper's
#    reactor; every network call is awaited on Moonraker's event loop.
# 
#    Spool metadata that Happy Hare owns is stored in Spoolman "extra" fields,
#    which this module auto-creates on the Spoolman server if missing:
#      - printer_name : which printer a spool is assigned to
#      - mmu_gate_map : which gate on that printer the spool sits in
#      - rfid         : the NFC/RFID tag UID(s) registered against the spool
#                        (a comma-separated list - a spool can have more than
#                        one physical tag, e.g. one on each side)
#    A cache of spool -> (printer, gate, attributes) is maintained locally for
#    efficiency, along with a reverse UID -> spool_id map for fast tag lookups.
# 
#    Capabilities include: pushing/pulling the gate<->spool map, setting/clearing
#    spool-gate assignments, reporting filament attributes and spool info,
#    pushing lane data for slicer integration, and resolving a scanned NFC/RFID
#    tag UID to a spool (get_spool_by_uid) or registering one (set_spool_uid).
# 
# 2. GCode metadata pre-processor (the code below the MmuServer class)
#    ----------------------------------------------------------------
#    When invoked as a standalone script it replaces/extends Moonraker's
#    file_manager metadata processor, scanning sliced gcode to substitute Happy
#    Hare placeholders (referenced tools, colors, temperatures, materials, purge
#    volumes, filament names) and optionally injecting MMU_CHANGE_TOOL commands
#    with next-position hints for supported slicers.
#
#
# (\_/)
# ( *,*)
# (")_(") MMU Ready
#
# This file may be distributed under the terms of the GNU GPLv3 license.
# See <https://www.gnu.org/licenses/>.
#
from __future__ import annotations
import json
import logging, os, sys, re, time, asyncio, signal
import runpy, argparse, traceback, filecmp
import urllib.parse
from typing import (
    TYPE_CHECKING,
    List,
    Dict,
    Any,
    Optional,
    Union,
    cast
)

if TYPE_CHECKING:
    from .spoolman import SpoolManager, DB_NAMESPACE, ACTIVE_SPOOL_KEY
    from ..common import WebRequest
    from ..common import RequestType
    from ..confighelper import ConfigHelper
    from .http_client import HttpResponse
    from .database import MoonrakerDatabase
    from .announcements import Announcements
    from .klippy_apis import KlippyAPI as APIComp
    from .history import History
    from tornado.websocket import WebSocketClientConnection

MMU_NAME_FIELD   = 'printer_name'
MMU_GATE_FIELD   = 'mmu_gate_map'
MMU_RFID_FIELD   = 'rfid_tag'      # NFC/RFID tag UID registered against a spool
MIN_SM_VER       = (0, 18, 1)

PRINTER_NAME_HEADER = 'X-Printer-Name'  # sent with every request to the configured Spoolman server

LIVE_DETAIL_KEYS = ('material', 'color', 'name', 'temp', 'bed_temp', 'vendor', 'filament_id', 'slicer_filament_id', 'rfids') # Forwarded to Klipper; weight isn't
LIVE_OWN_WRITE_WINDOW = 5.0        # Seconds to ignore Spoolman events for a spool Happy Hare just wrote (its own echo)
LIVE_RETRY_MAX = 60.0              # Longest wait between live-update reconnect attempts
LIVE_PING_INTERVAL = 30.0          # Seconds between websocket pings (and to wait for a pong) to detect a dead connection
NFC_UID_MISS_TTL = 10.0            # Seconds to remember a UID that isn't in Spoolman (avoids re-querying on every scan)

# ─── RFID spool auto-create: SpoolmanDB reference data + offline fallbacks ─────
# Reference filament data fetched (once per process) from SpoolmanDB, the
# community database maintained by Spoolman's author. Used only to enrich
# auto-created records (density, temps, canonical vendor/colour names); every
# field degrades gracefully to the fallbacks below when the host is offline.
SPOOLMANDB_MATERIALS_URL = "https://donkie.github.io/SpoolmanDB/materials.json"
SPOOLMANDB_BAMBU_URL     = "https://donkie.github.io/SpoolmanDB/filaments/bambulab.json"

# TigerTag's registry (CC0). With nfc_tigertag_registry on (one printer-wide setting), copies of its ID
# tables are kept in mmu/optional/tigertag beside Klipper's config file, which Klipper adds to its
# built-in tables at startup (tag_parser.load_tigertag_registry). Which tables, from where, and what a row must
# satisfy is defined once in the schema module shared with the parser and the table generator.
# It lives in the Klipper tree, so it is loaded by path from this file's real (linked) location
TIGERTAG_SCHEMA = os.path.join("extras", "mmu", "unit", "nfc", "tigertag_registry.py")
TIGERTAG_DB_NAMESPACE = "mmu_server"
TIGERTAG_DB_KEY = "tigertag_registry" # Last nfc_tigertag_registry seen from Klipper, so a restart needn't wait for it
TIGERTAG_REFRESH = 24 * 3600       # Seconds between registry checks
TIGERTAG_RETRY = 3600              # Seconds before retrying a check that failed

DENSITY_FALLBACK = {               # g/cm³, used when SpoolmanDB is unreachable
    "pla": 1.24, "pla+": 1.24, "abs": 1.04, "petg": 1.27, "nylon": 1.52,
    "pa": 1.52, "tpu": 1.21, "flexible": 1.21, "asa": 1.05, "pc": 1.30,
    "hips": 1.03, "pva": 1.23, "tpe": 1.21, "peek": 1.32, "pei": 1.27, "pom": 1.41,
}
DENSITY_DEFAULT        = 1.24      # PLA - safe default for unknown materials
SPOOLMANDB_COLOR_DISTANCE = 60     # Max RGB distance for a SpoolmanDB colour to match a tag colour
DEFAULT_SPOOL_WEIGHT_G = 1000      # Net filament weight when the tag doesn't supply one

TAG_FORMAT_BRANDS = {              # Brand deduced from parser tag_format when the tag has none
    "elegoo": "ELEGOO", "anycubic_ace": "Anycubic", "creality_cfs": "Creality",
    "qidi": "QIDI", "opentag3d": "Generic", "openspool": "Generic",
    "openprinttag": "Generic", "simplyprint_url": "Generic", "generic_ndef_json": "Generic",
}

DB_NAMESPACE     = "moonraker"
ACTIVE_SPOOL_KEY = "spoolman.spool_id"


class _SpoolmanHeaderHttpClient:
    '''
    Wraps Moonraker's shared HttpClient to add X-Printer-Name: <hostname> on
    any request targeting the configured Spoolman server, leaving all other
    traffic (notably the two donkie.github.io SpoolmanDB fetches, which share
    this same http_client) untouched.
    '''
    def __init__(self, http_client, owner):
        self._http_client = http_client
        self._owner = owner

    def _inject(self, url, headers):
        spoolman = self._owner.spoolman
        spoolman_url = getattr(spoolman, "spoolman_url", None) if spoolman else None
        printer_name = getattr(self._owner, "printer_hostname", None)
        if spoolman_url and printer_name and url.startswith(spoolman_url):
            merged = dict(headers) if headers else {}
            merged.setdefault(PRINTER_NAME_HEADER, printer_name)
            return merged
        return headers

    async def get(self, url, headers=None, **kwargs):
        return await self._http_client.get(url, headers=self._inject(url, headers), **kwargs)

    async def post(self, url, body=None, headers=None, **kwargs):
        resp = await self._http_client.post(url, body=body, headers=self._inject(url, headers), **kwargs)
        self._note_write(url, resp)
        return resp

    async def request(self, method, url, body=None, headers=None, **kwargs):
        resp = await self._http_client.request(method, url, body=body, headers=self._inject(url, headers), **kwargs)
        if str(method).upper() != "GET":
            self._note_write(url, resp)
        return resp

    def _note_write(self, url, resp):
        '''Remember spools Happy Hare writes, so their live-update echoes are ignored'''
        m = re.search(r'/v1/spool(?:/(\d+))?(?:/|$|\?)', url)
        if not m:
            return
        spool_id = m.group(1)
        if spool_id is None: # POST /v1/spool: the new id is in the response
            try:
                spool_id = (resp.json() or {}).get('id')
            except Exception:
                spool_id = None
        if spool_id is not None:
            self._owner.own_writes[int(spool_id)] = time.monotonic()

    def __getattr__(self, name):
        return getattr(self._http_client, name) # Passthrough for anything else (get_file, etc.)


class MmuServer:

    def __init__(self, config: ConfigHelper):
        self.config = config
        self.server = config.get_server()
        self.printer_info = self.server.get_host_info()
        self.spoolman = None
        if config.has_section("spoolman"): # Avoid exception if spoolman not configured
            self.spoolman: SpoolManager = self.server.load_component(config, "spoolman", None)
        self.spoolman: SpoolManager = self.server.lookup_component("spoolman", None)
        self.klippy_apis: APIComp = self.server.lookup_component("klippy_apis")
        self.http_client = _SpoolmanHeaderHttpClient(self.server.lookup_component("http_client"), self)
        self.database: MoonrakerDatabase = self.server.lookup_component("database")

        # Full cache of spool_ids and location + key attributes (printer, gate, attr_dict))
        # Example: {2: ('BigRed', 0, {"material": "pla", "color": "ff56e0"}), 3: ('BigRed', 3, {"material": "abs"}), ...
        self.spool_location = {}

        # Reverse map of normalized NFC/RFID tag UID -> spool_id, built alongside
        # spool_location so a tag scan can be resolved without a per-lookup fetch
        self.uid_to_spool_id = {}

        # Negative cache of normalized UID -> expiry (monotonic) for tags recently
        # confirmed absent from Spoolman, so frequent scans of an unknown tag
        # don't trigger a full spool fetch every time
        self.uid_miss_cache = {}

        # Spoolman live updates (see SPOOLMAN LIVE UPDATES)
        self.spool_records = {}  # Last full Spoolman record per cached spool (for filament events)
        self.own_writes = {}     # spool_id -> monotonic time Happy Hare last wrote it
        self._live_task = None

        # Process-lifetime caches of SpoolmanDB reference data, fetched lazily on
        # the first tag auto-create. None = not yet fetched; {}/[] = fetch failed
        # (kept so a failed fetch isn't retried on every scan; the filaments list is
        # the exception, cached only once non-empty).
        self._spoolmandb_materials = None   # {material_lower: density}
        self._spoolmandb_filaments = None   # Spoolman's copy of SpoolmanDB (/v1/external/filament), once non-empty
        self._spoolmandb_bambu     = None   # [filament dict, ...] from bambulab.json
        self._spoolmandb_bambu_mfr = None   # top-level manufacturer name (e.g. "Bambu Lab")

        self.nb_gates = None             # Set during initialization to the size of the MMU or 1 if standalone
        self.cache_lock = asyncio.Lock() # Lock to serialize a async calls for Happy Hare

        # Spoolman filament info retrieval functionality and update reporting
        if self.spoolman:
            self.server.register_remote_method("spoolman_refresh", self.refresh_cache)
            self.server.register_remote_method("spoolman_get_filaments", self.get_filaments) # "get" mode
            self.server.register_remote_method("spoolman_push_gate_map", self.push_gate_map) # "push" mode
            self.server.register_remote_method("spoolman_pull_gate_map", self.pull_gate_map) # "pull" mode
            self.server.register_remote_method("spoolman_clear_spools_for_printer", self.clear_spools_for_printer)
            self.server.register_remote_method("spoolman_set_spool_gate", self.set_spool_gate)
            self.server.register_remote_method("spoolman_unset_spool_gate", self.unset_spool_gate)
            self.server.register_remote_method("spoolman_get_spool_info", self.display_spool_info)
            self.server.register_remote_method("spoolman_display_spool_location", self.display_spool_location)

            # NFC/RFID tag support (see mmu_nfc_manager on the Klipper side)
            self.server.register_remote_method("spoolman_get_spool_by_uid", self.get_spool_by_uid)     # tag scan -> pending spool_id
            self.server.register_remote_method("spoolman_set_spool_uid", self.set_spool_uid)           # register a tag UID onto a spool
            self.server.register_remote_method("spoolman_migrate_tags", self.migrate_tags)             # move UIDs between extra field and native tags

        # TD-1 bridge and lane data push for slicer integration
        self.server.register_remote_method("mmu_td1_request", self.td1_request)
        self.server.register_remote_method("moonraker_push_lane_data", self.push_lane_data)
        self.server.register_remote_method("moonraker_cleanup_lane_data", self.cleanup_lane_data)

        # Replace file_manager/metadata with this file
        self.setup_placeholder_processor(config)

        # Options
        self.update_location = self.config.getboolean("update_spoolman_location", True)
        self.live_updates = self.config.getboolean("spoolman_live_updates", True)
        # Spoolman filament extra field holding the slicer's preset id for lane data (empty to disable)
        self.lane_data_filament_id_field = self.config.get("lane_data_filament_id_field", "orca_filament_id").strip()
        self._tigertag_task = None # Runs while nfc_tigertag_registry is on
        self._tigertag_schema = None
        self._tigertag_wanted = False
        self._tigertag_dir = None
        self.server.register_event_handler("server:klippy_identified", self._update_tigertag_dir)
        self.server.register_event_handler("server:klippy_ready", self._handle_klippy_ready)


    # TigerTag registry ----------------------------------------------------------------------

    async def _handle_klippy_ready(self):
        '''Klipper owns the switch (nfc_tigertag_registry in [mmu_parameters], one per printer):
        follow it on every Klipper start. Turned off, the downloaded copies are deleted too'''
        try:
            result = await self.klippy_apis.query_objects({"configfile": ["config"]})
        except Exception as e:
            logging.debug(f"TigerTag registry: couldn't read Klipper's config: {str(e)}")
            return
        config = ((result or {}).get('configfile') or {}).get('config') or {}
        options = config.get('mmu_parameters')
        wanted = isinstance(options, dict) and \
            str(options.get('nfc_tigertag_registry', '0')).strip().lower() in ('1', 'true', 'yes')
        self._tigertag_wanted = wanted
        self._set_tigertag_registry(wanted)
        if not wanted and isinstance(options, dict):
            # Only on Klipper's word that it is off: an unreadable config, or no Happy Hare
            # section at all, never deletes anything
            self._remove_tigertag_cache()
        try:
            await self.database.insert_item(TIGERTAG_DB_NAMESPACE, TIGERTAG_DB_KEY, wanted)
        except Exception as e:
            logging.debug(f"TigerTag registry: couldn't save the setting: {str(e)}")


    async def _update_tigertag_dir(self):
        '''The cache follows Klipper's active config file, as file_manager._update_fixed_paths does.
        Nothing is downloaded until Klipper has reported it. On a change, the old copies are
        deleted and the download restarts'''
        schema = self._load_tigertag_schema()
        new_dir = schema.cache_dir((self.server.get_klippy_info() or {}).get('config_file')) if schema else None
        old_dir = self._tigertag_dir
        if new_dir is None or new_dir == old_dir:
            return
        self._set_tigertag_registry(False) # Stop writing to the old folder
        if old_dir is not None:
            self._remove_tigertag_cache(old_dir, why="Klipper's config moved")
        self._tigertag_dir = new_dir
        if new_dir is not None:
            logging.info(f"TigerTag registry: using {new_dir}")
        self._set_tigertag_registry(self._tigertag_wanted) # A fresh loop downloads straight away


    def _set_tigertag_registry(self, wanted):
        if wanted and self._tigertag_task is None and self._tigertag_dir is not None:
            self._tigertag_task = asyncio.create_task(self._tigertag_registry_loop())
        elif not wanted and self._tigertag_task is not None:
            self._tigertag_task.cancel()
            self._tigertag_task = None


    def _remove_tigertag_cache(self, cache_dir=None, why="turned off"):
        '''
        Delete the downloaded copies when the option is turned off, so nothing is left for
        Klipper to load and the folder doesn't sit there stale. Only the files the download
        writes are removed (tables, stamps, README and any interrupted .tmp), then the folder
        if that empties it: anything else someone put there is left alone
        '''
        cache_dir = cache_dir or self._tigertag_cache_dir()
        if not cache_dir or not os.path.isdir(cache_dir):
            return
        schema = self._load_tigertag_schema()
        stamps = schema.STAMPS_FILE if schema is not None else "last_update"
        ours = {f"{stamps}.json", "README.txt"}
        removed = 0
        for name in os.listdir(cache_dir):
            base = name[:-len(".tmp")] if name.endswith(".tmp") else name
            if base in ours or (base.startswith("id_") and base.endswith(".json")):
                try:
                    os.remove(os.path.join(cache_dir, name))
                    removed += 1
                except OSError as e:
                    logging.warning(f"TigerTag registry: couldn't delete {name}: {str(e)}")
        try:
            os.rmdir(cache_dir)
            logging.info(f"TigerTag registry: {why}, deleted {cache_dir}")
        except OSError:
            if removed:
                logging.info(f"TigerTag registry: {why}, deleted the downloaded files in {cache_dir}"
                             " (other files there were kept)")


    def _tigertag_cache_dir(self) -> str | None:
        '''The cache folder for Klipper's active config file; None until Klipper has reported it'''
        return self._tigertag_dir


    def _load_tigertag_schema(self):
        '''
        The shared registry schema (tigertag_registry.py), loaded once by path. The installer
        links this component to the Happy Hare checkout, so the module sits beside it there.
        None if it can't be found: then nothing is downloaded and Klipper keeps its built-in tables
        '''
        if self._tigertag_schema is None:
            repo = os.path.dirname(os.path.dirname(os.path.realpath(__file__)))
            path = os.path.join(repo, TIGERTAG_SCHEMA)
            try:
                import importlib.util
                spec = importlib.util.spec_from_file_location("hh_tigertag_registry", path)
                module = importlib.util.module_from_spec(spec)
                spec.loader.exec_module(module)
                self._tigertag_schema = module
            except Exception as e:
                logging.warning(f"TigerTag registry: can't load {path} ({str(e)}), not downloading")
                return None
        return self._tigertag_schema


    async def _tigertag_registry_loop(self):
        schema = self._load_tigertag_schema()
        if schema is None:
            return
        while True:
            try:
                ok = await self._refresh_tigertag_registry(schema)
            except asyncio.CancelledError:
                raise
            except Exception as e:
                logging.warning(f"TigerTag registry: refresh failed: {str(e)}")
                ok = False
            await asyncio.sleep(TIGERTAG_REFRESH if ok else TIGERTAG_RETRY)


    async def _refresh_tigertag_registry(self, schema=None) -> bool:
        '''
        Download the schema's tables that changed since the last check into the cache directory,
        keeping only rows that pass the schema's rules. Returns True when the cache is current,
        False to retry sooner. Never replaces a good copy with a download that has no valid rows
        '''
        schema = schema or self._load_tigertag_schema()
        if schema is None:
            return True
        cache_dir = self._tigertag_cache_dir()
        if not cache_dir:
            logging.warning("TigerTag registry: printer config directory unknown, not downloading")
            return True
        stamps_file = f"{schema.STAMPS_FILE}.json"
        remote = await self._fetch_json(f"{schema.REGISTRY_URL}/{stamps_file}")
        if not isinstance(remote, dict):
            return False
        local = self._read_json(os.path.join(cache_dir, stamps_file))
        local = local if isinstance(local, dict) else {}

        os.makedirs(cache_dir, exist_ok=True)
        readme = os.path.join(cache_dir, 'README.txt')
        if not os.path.exists(readme):
            with open(readme, 'w', encoding='utf-8') as f:
                f.write("Downloaded by Happy Hare (mmu_server) from TigerTag's registry:\n"
                        f"  {schema.REGISTRY_URL}\n"
                        "Refreshed automatically; don't edit. Turned on by nfc_tigertag_registry in\n"
                        "[mmu_parameters] (mmu/base/mmu.cfg). Safe to delete: it is downloaded again.\n")

        stamps, updated, ok = dict(local), [], True
        for table in schema.TABLES:
            key, path = table.stamp_key, os.path.join(cache_dir, f"{table.file}.json")
            if remote.get(key) is not None and remote.get(key) == local.get(key) and os.path.exists(path):
                continue
            good, rejected = schema.clean_rows(table, await self._fetch_json(f"{schema.REGISTRY_URL}/{table.file}.json"))
            if not good:
                logging.warning(f"TigerTag registry: {table.file}.json missing or has no valid entries, keeping the previous copy")
                ok = False
                continue
            if rejected:
                logging.warning(f"TigerTag registry: {table.file}.json: dropped {rejected} entr{'y' if rejected == 1 else 'ies'} that fail the schema rules")
            self._write_json_atomic(path, good)
            stamps[key] = remote.get(key)
            updated.append(table.file)
        if stamps != local:
            self._write_json_atomic(os.path.join(cache_dir, stamps_file), stamps)
        if updated:
            logging.info(f"TigerTag registry: updated {', '.join(updated)} in {cache_dir}")
        return ok


    async def _fetch_json(self, url):
        try:
            resp = await self.http_client.get(url=url)
            if resp.has_error():
                logging.info(f"Couldn't fetch {url}: HTTP {resp.status_code}")
                return None
            return resp.json()
        except Exception as e:
            logging.info(f"Couldn't fetch {url}: {str(e)}")
            return None


    @staticmethod
    def _read_json(path):
        try:
            with open(path, encoding='utf-8') as f:
                return json.load(f)
        except (OSError, ValueError):
            return None


    @staticmethod
    def _write_json_atomic(path, data):
        '''Write then rename, so the Klipper-side parser never reads a half-written file'''
        tmp = f"{path}.tmp"
        with open(tmp, 'w', encoding='utf-8') as f:
            json.dump(data, f, ensure_ascii=False)
        os.replace(tmp, path)


    async def _get_spoolman_version(self) -> tuple[int, int, int] | None:
        response = await self.http_client.get(url=f'{self.spoolman.spoolman_url}/v1/info')
        if response.status_code == 404:
            logging.info(f"'{self.spoolman.spoolman_url}/v1/info' not found")
            return None
        elif response.has_error():
            err_msg = self.spoolman._get_response_error(response)
            logging.error(f"Attempt to get info from spoolman failed: {err_msg}")
            return None
        else:
            logging.info("info field in spoolman retrieved")
            return tuple([int(n) for n in response.json()['version'].split('.')])


    async def component_init(self) -> None:
        # The switch is Klipper's, but remember the last value seen: the download can then start
        # when Klipper identifies (its folder known), without waiting for ready. Ready corrects it
        try:
            self._tigertag_wanted = bool(await self.database.get_item(TIGERTAG_DB_NAMESPACE, TIGERTAG_DB_KEY, False))
        except Exception as e:
            logging.debug(f"TigerTag registry: couldn't read the last setting: {str(e)}")

        if self.spoolman is None:
            logging.warning("Spoolman not available. Happy Hare remote methods not available")
            return

        # Get current printer hostname
        self.printer_hostname = self.printer_info["hostname"]
        self.spoolman_has_extras = False
        self.spoolman_has_tags = False       # Native tag API found by _probe_tag_api (Spoolman 0.27+)
        self.spoolman_has_rfid_field = False # MMU_RFID_FIELD exists
        self.legacy_only_uid_count = 0       # UIDs not yet migrated to native tags
        self.native_uids = set()             # Cached UIDs that are natively linked
        asyncio.create_task(self._init_spoolman(retry=3)) # Spoolman may start up after us so retry a few times


    # ══════════════════════════════════════════════════════════════════════════
    # SPOOLMAN LIVE UPDATES
    #
    # Spoolman pushes every change over a websocket. The cache is updated from each
    # event in every mode; Klipper only hears what it doesn't own: filament details
    # in any mode, gate assignments only in pull mode. Weight-only changes (Moonraker
    # reports usage every few seconds while printing) never reach Klipper.
    # ══════════════════════════════════════════════════════════════════════════

    def _start_live_updates(self):
        if self.live_updates and self.spoolman and (self._live_task is None or self._live_task.done()):
            self._live_task = asyncio.create_task(self._live_updates_loop())


    async def close(self):
        '''Moonraker shutdown'''
        if self._tigertag_task is not None:
            self._tigertag_task.cancel()
            self._tigertag_task = None
        if self._live_task is not None:
            self._live_task.cancel()


    def _live_updates_url(self):
        return re.sub(r'^http', 'ws', self.spoolman.spoolman_url.rstrip('/')) + '/v1/'


    async def _ws_connect(self, url):
        '''Moonraker ships tornado; imported here so tests can replace this method'''
        from tornado.websocket import websocket_connect
        from tornado.httpclient import HTTPRequest
        # Pings notice a half-open connection (e.g. Spoolman host lost power), which never sends a close
        return await websocket_connect(HTTPRequest(url, headers={PRINTER_NAME_HEADER: str(self.printer_hostname or "")}),
                                       ping_interval=LIVE_PING_INTERVAL, ping_timeout=LIVE_PING_INTERVAL)


    async def _live_updates_loop(self):
        delay, connected_before = 2.0, False
        while True:
            ws = None
            try:
                ws = await self._ws_connect(self._live_updates_url())
                logging.info("Spoolman live updates connected")
                delay = 2.0
                if connected_before: # Events sent while disconnected are lost
                    async with self.cache_lock:
                        before = dict(self.spool_location)
                        await self._build_spool_location_cache(silent=True)
                        try:
                            await self._reconcile_klipper(before)
                        except Exception as e: # Klipper not up: it syncs for itself when it starts
                            logging.warning(f"Spoolman live updates: couldn't reconcile after reconnect: {str(e)}")
                connected_before = True
                while True:
                    msg = await ws.read_message()
                    if msg is None:
                        break
                    try:
                        event = json.loads(msg)
                    except ValueError:
                        continue
                    if isinstance(event, dict):
                        try:
                            await self._on_spoolman_event(event)
                        except Exception as e: # One bad event (e.g. Klipper not up yet) mustn't drop the connection
                            logging.warning(f"Spoolman live update: couldn't apply {event.get('resource')} event: {str(e)}")
                logging.info("Spoolman live updates disconnected")
            except asyncio.CancelledError:
                raise
            except Exception as e:
                logging.info(f"Spoolman live updates unavailable ({str(e)}), retrying in {delay:.0f}s")
            finally:
                if ws is not None:
                    ws.close()
            await asyncio.sleep(delay)
            delay = min(delay * 2, LIVE_RETRY_MAX)


    async def _on_spoolman_event(self, event):
        resource, kind, payload = event.get('resource'), event.get('type'), event.get('payload')
        if not isinstance(payload, dict) or payload.get('id') is None:
            return
        async with self.cache_lock:
            await self._initialize_mmu()
            if resource == 'spool' and kind in ('added', 'updated', 'deleted'):
                await self._apply_spool_change(kind, payload)
            elif resource == 'filament' and kind == 'updated':
                # Spools embed their filament: re-read each cached spool of it (cached records lag our own writes)
                for sid in [s for s, r in self.spool_records.items() if (r.get('filament') or {}).get('id') == payload['id']]:
                    spool_info = await self._fetch_spool_info(sid)
                    if spool_info is not None:
                        await self._apply_spool_change('updated', spool_info)


    async def _mmu_status(self, *fields) -> dict:
        try:
            result = await self.klippy_apis.query_objects({"mmu": list(fields)})
            return (result or {}).get('mmu', {}) or {}
        except Exception as e:
            logging.debug(f"Spoolman live updates: couldn't query mmu status: {str(e)}")
            return {}


    async def _reconcile_klipper(self, before):
        '''Tell Klipper what changed in the cache while events were being missed (caller holds cache_lock)'''
        await self._initialize_mmu()
        if not self._mmu_backend_enabled():
            return
        after = self.spool_location
        ours = lambda loc: loc is not None and loc[0] == self.printer_hostname and loc[1] >= 0
        moved = any((before.get(sid) or ())[:2] != (after.get(sid) or ())[:2] and (ours(before.get(sid)) or ours(after.get(sid)))
                    for sid in set(before) | set(after))
        changed = {sid for sid, new in after.items()
                   if sid in before and any(before[sid][2].get(k) != new[2].get(k) for k in LIVE_DETAIL_KEYS)}
        if not moved and not changed:
            return

        status = await self._mmu_status('spoolman_support', 'gate_spool_id')
        mode = status.get('spoolman_support')
        if mode in (None, 'off'):
            return
        if moved and mode == 'pull':
            gate_ids = [(gate, self._find_first_spool_id(self.printer_hostname, gate)) for gate in range(self.nb_gates)]
            logging.info("Spoolman live update: assignments changed while disconnected, updating gate map")
            await self._send_gate_map_update(gate_ids, replace=True, silent=True)
        else:
            gate_ids = [(gate, sid) for gate, sid in enumerate(status.get('gate_spool_id') or []) if sid in changed]
            if gate_ids:
                logging.info(f"Spoolman live update: spool details changed while disconnected, updating gate(s) {[g for g, _ in gate_ids]}")
                await self._send_gate_map_update(gate_ids, silent=True)


    async def _apply_spool_change(self, kind, spool_info):
        '''Update the cache from one changed spool, then tell Klipper only what it doesn't own'''
        spool_id = int(spool_info['id'])
        written = self.own_writes.get(spool_id)
        if kind != 'deleted' and written is not None and time.monotonic() - written < LIVE_OWN_WRITE_WINDOW:
            # Possibly our own echo, possibly stale: apply Spoolman's current state, which is a no-op for a pure echo
            spool_info = await self._fetch_spool_info(spool_id)
            if spool_info is None:
                return

        old = self.spool_location.get(spool_id)
        if old:
            for u in self._parse_uid_list(old[2].get('rfids')):
                if self.uid_to_spool_id.get(u) == spool_id:
                    self.uid_to_spool_id.pop(u, None)
        if kind == 'deleted':
            self.spool_location.pop(spool_id, None)
            self.spool_records.pop(spool_id, None)
            new = None
        else:
            self._cache_insert_spool(spool_info)
            native = self._get_native_uid_list(spool_info)
            for u in self._parse_uid_list(old[2].get('rfids')) if old else []:
                if u in self.native_uids and u not in native and self.uid_to_spool_id.get(u) == spool_id:
                    await self._forget_unlinked_tag(u) # Unlinked in Spoolman, extra-field mirror left behind
            new = self.spool_location[spool_id]
            for u in self._parse_uid_list(new[2].get('rfids')):
                self.uid_miss_cache.pop(u, None)

        if not self._mmu_backend_enabled():
            return
        ours = lambda loc: loc is not None and loc[0] == self.printer_hostname and loc[1] >= 0
        moved = (old[:2] if old else None) != (new[:2] if new else None) and (ours(old) or ours(new))
        details = old is not None and new is not None and any(old[2].get(k) != new[2].get(k) for k in LIVE_DETAIL_KEYS)
        if not moved and not details:
            return

        status = await self._mmu_status('spoolman_support', 'gate_spool_id')
        mode = status.get('spoolman_support')
        if mode in (None, 'off'):
            return
        if moved and mode == 'pull':
            gate_ids = [(gate, self._find_first_spool_id(self.printer_hostname, gate)) for gate in range(self.nb_gates)]
            logging.info(f"Spoolman live update: spool {spool_id} reassigned in Spoolman, updating gate map")
            await self._send_gate_map_update(gate_ids, replace=True, silent=True)
        elif details:
            gates = [gate for gate, sid in enumerate(status.get('gate_spool_id') or []) if sid == spool_id]
            if gates:
                logging.info(f"Spoolman live update: spool {spool_id} details changed, updating gate(s) {gates}")
                await self._send_gate_map_update([(gate, spool_id) for gate in gates], silent=True)


    async def _probe_tag_api(self) -> bool | None:
        '''
        Native tag API present? Probed rather than version-checked so dev builds and
        forks are detected. None if it couldn't be determined: _init_spoolman retries it
        with the version check, then falls back to legacy until Spoolman is re-initialised
        (Moonraker restart, or MMU_SPOOLMAN REFRESH after a failed init)
        '''
        resp = await self.http_client.get(url=f"{self.spoolman.spoolman_url}/v1/tag/reader")
        if resp.status_code in (404, 405):
            return False
        if resp.has_error():
            logging.warning(f"Spoolman tag API probe failed, using extra-field tags for now: {self.spoolman._get_response_error(resp)}")
            return None
        return True


    async def _init_spoolman(self, retry=1) -> bool:
        '''
        Return True if connected, False if not. Set's self.spoolman_has_extras is
        '''
        async with self.cache_lock:
            # The capability probe is part of contacting Spoolman: an error from it mid-startup is
            # the same "not ready yet" as a failed version check, so it shares the retries
            tag_api = None
            for _ in range(retry):
                self.spoolman_version = await self._get_spoolman_version()
                if self.spoolman_version:
                    tag_api = await self._probe_tag_api() if self.spoolman_version >= MIN_SM_VER else False
                    if tag_api is not None:
                        logging.info("Contacted Spoolman")
                        break
                    logging.warning(f"Spoolman tag API not determined. {'Retrying in 2 seconds...' if retry > 1 else ''}")
                else:
                    logging.warning(f"Spoolman not available. {'Retrying in 2 seconds...' if retry > 1 else ''}")
                await asyncio.sleep(2)

            extras = False
            self.spoolman_has_tags = False
            if self.spoolman_version and self.spoolman_version >= MIN_SM_VER:
                # Make sure db has required extra fields
                extras = True
                fields = await self._get_extra_fields("spool")
                if MMU_NAME_FIELD not in fields:
                    extras = extras and await self._add_extra_field("spool", field_name="Printer Name", field_key=MMU_NAME_FIELD, field_type="text", default_value="")
                if MMU_GATE_FIELD not in fields:
                    extras = extras and await self._add_extra_field("spool", field_name="MMU Gate", field_key=MMU_GATE_FIELD, field_type="integer", default_value=-1)
                native_tags = tag_api is True # Still None after the retries: legacy for this session

                # RFID field is required before native tags; afterwards only kept if it already exists
                self.spoolman_has_rfid_field = MMU_RFID_FIELD in fields
                if not self.spoolman_has_rfid_field and not native_tags:
                    extras = extras and await self._add_extra_field("spool", field_name="RFID", field_key=MMU_RFID_FIELD, field_type="text", default_value="")
                    self.spoolman_has_rfid_field = extras

                self.spoolman_has_tags = extras and native_tags
                logging.info(
                    f"Spoolman {'.'.join(map(str, self.spoolman_version))}: "
                    f"{'native tag API' if self.spoolman_has_tags else 'legacy extra-field'} NFC/RFID tag storage")

                # Create cache of spool location from Spoolman db for efficiency
                if extras:
                    await self._build_spool_location_cache(silent=True)
                    self._start_live_updates()
                self.spoolman_has_extras = extras

                # Legacy extra-field UIDs are migrated in the background once Klipper is up
                if self.spoolman_has_tags and self.legacy_only_uid_count:
                    logging.info(f"NFC: {self.legacy_only_uid_count} tag UID(s) are only in the legacy '{MMU_RFID_FIELD}' extra field - migrating")
                    asyncio.create_task(self._auto_migrate_tags())

            elif self.spoolman_version:
                logging.error(f"Could not initialize Spoolman db for Happy Hare. Spoolman db version too old (found {self.spoolman_version} < {MIN_SM_VER})")
            else:
                logging.error("Could not connect to Spoolman db. Perhaps it is not initialized yet? Will try again on next request")
                return False
        return True


    async def _check_init_spoolman(self, silent=False) -> bool:
        if not self.spoolman_has_extras:
            db_awake = await self._init_spoolman()
            if not silent:
                if not db_awake:
                    await self._log_n_send("Couldn't connect to Spoolman. Maybe not configured/running yet (check moonraker.log).\nUse MMU_SPOOLMAN REFRESH=1 to force retry")
                elif not self.spoolman_has_extras:
                    await self._log_n_send("Incompatible Spoolman version for this feature. Check moonraker.log")
        return self.spoolman_has_extras


    # !TODO: implement mainsail/fluidd gui prompts?
    async def _log_n_send(self, msg, error=False, prompt=False, silent=False):
        '''
        logs and sends msg to the klipper console
        '''
        if error:
            logging.error(msg)
        else:
            logging.info(msg)
        if not silent:
            if self._mmu_backend_enabled():
                error_flag = "ERROR=1" if error else ""
                msg = msg.replace("\n", "\\n") # Get through klipper filtering
                await self.klippy_apis.run_gcode(f"MMU_LOG MSG='{msg}' {error_flag}")
            else:
                for msg in msg.split("\n"):
                    await self.klippy_apis.run_gcode(f"M118 {msg}")
                if error :
                    await self.klippy_apis.pause_print()


    async def _init_mmu_backend(self):
        '''
        Initialize MMU backend and check if enabled

        returns:
            @return: True if initialized, False otherwise
        '''
        self.mmu_backend_present = 'mmu' in await self.klippy_apis.get_object_list()
        if self.mmu_backend_present:
            self.mmu_backend_config = await self.klippy_apis.query_objects({"mmu": None})
            self.mmu_enabled = self.mmu_backend_config.get('mmu', {}).get('enabled', False)
        else:
            self.mmu_enabled = False
        logging.info(f"MMU backend present: {self.mmu_backend_present}")
        logging.info(f"MMU backend enabled: {self.mmu_enabled}")
        return True


    def _mmu_backend_enabled(self):
        if not hasattr(self, 'mmu_backend_present'):
            return False
        return self.mmu_backend_present and self.mmu_enabled


    async def _initialize_mmu(self):
        '''
        Initialize mmu gate map if not already done

        returns:
            @return: True once initialized
        '''
        if not hasattr(self, 'mmu_backend_present'):
            await self._init_mmu_backend()
            if self._mmu_backend_enabled():
                if self.config.has_option("num_gates"):
                    logging.warning("The 'num_gates' option in the moonraker [mmu_server] section is ignored when an MMU backend is present and enabled.")
                self.nb_gates = self.mmu_backend_config.get('mmu', {}).get('num_gates', 0)
            else:
                self.nb_gates = self.config.getint("num_gates", 1) # for standalone usage (no mmu backend considering standard or (custom defined) printer setup)
            logging.info(f"MMU num_gates: {self.nb_gates}")
        return True


    async def _get_extra_fields(self, entity_type) -> bool:
        '''
        Helper to gets all extra fields for the entity type
        '''
        response = await self.http_client.get(url=f'{self.spoolman.spoolman_url}/v1/field/{entity_type}')
        if response.status_code == 404:
            logging.info(f"'{self.spoolman.spoolman_url}/v1/field/{entity_type}' not found")
            return False
        elif response.has_error():
            err_msg = self.spoolman._get_response_error(response)
            logging.error(f"Attempt to get extra fields failed: {err_msg}")
            return False
        else:
            logging.info(f"Extra fields for {entity_type} found")
            return [r['key'] for r in response.json()]


    async def _add_extra_field(self, entity_type, field_key, field_name, field_type, default_value) -> bool:
        '''
        Helper to add a new field to the extra field of the Spoolman db
        '''
        #default_value = json.dumps(default_value) if field_type == 'text' else default_value
        response = await self.http_client.post(
            url=f'{self.spoolman.spoolman_url}/v1/field/{entity_type}/{field_key}',
            body={"name" : field_name, "field_type" : field_type, "default_value" : json.dumps(default_value)}
        )
        if response.status_code == 404:
            logging.info(f"'{self.spoolman.spoolman_url}/v1/field/spool/{field_key}' not found")
            return False
        elif response.has_error():
            err_msg = self.spoolman._get_response_error(response)
            logging.error(f"Attempt add field {field_name} failed: {err_msg}")
            return False
        logging.info(f"Field {field_name} added to Spoolman db for entity type {entity_type}")
        logging.info("  -fields: %s", response.json())
        return True


    async def _fetch_spool_info(self, spool_id) -> dict | None:
        '''
        Retrieve an individual spool_info record
        '''
        response = await self.http_client.request(
            method="GET",
            url=f'{self.spoolman.spoolman_url}/v1/spool/{spool_id}',
            body=None)
        if response.status_code == 404:
            logging.error(f"'{self.spoolman.spoolman_url}/v1/spool/{spool_id}' not found")
            return None
        elif response.has_error():
            err_msg = self.spoolman._get_response_error(response)
            logging.info(f"Attempt to fetch spool info failed: {err_msg}")
            return None
        spool_info = response.json()
        return spool_info


    @staticmethod
    def _normalise_uid(uid_str) -> str:
        '''Return a canonical UID, or blank if invalid.'''
        uid = (str(uid_str).strip('"\'')
                           .upper()
                           .replace(':', '')
                           .replace('-', '')
                           .replace(' ', ''))
        return uid if len(uid) % 2 == 0 and re.fullmatch(r'[0-9A-F]+', uid) else ''


    @staticmethod
    def _parse_uid_list(raw) -> list[str]:
        '''
        Split a (possibly comma-separated) UID value into normalized UIDs.
        Blank entries are dropped and duplicates removed, order preserved.
        None/'' -> [].
        '''
        if not raw:
            return []
        seen: list[str] = []
        for part in str(raw).split(','):
            part = part.strip()
            if not part:
                continue
            norm = MmuServer._normalise_uid(part)
            if norm and norm not in seen:
                seen.append(norm)
            elif not norm:
                logging.warning("Ignoring invalid NFC/RFID UID: %r", part)
        return seen


    def _get_uid_list_from_extra(self, extra) -> list[str]:
        '''
        Read the list of tag UIDs stored in a spool's extra fields. Values are
        JSON-encoded on the wire (like the other extra fields) but tolerate a
        bare string in case it was set manually. A spool may have more than
        one UID registered (e.g. a tag on each side), stored comma-separated.
        Returns [] if unset.
        '''
        raw = (extra or {}).get(MMU_RFID_FIELD)
        if not raw:
            return []
        try:
            raw = json.loads(raw)
        except (ValueError, TypeError):
            pass # Fall back to the raw value if it isn't valid JSON
        return self._parse_uid_list(raw)


    @property
    def _use_extra_uids(self) -> bool:
        '''Write UIDs to the extra field too?'''
        return not self.spoolman_has_tags or self.spoolman_has_rfid_field


    def _get_native_uid_list(self, spool_info) -> list[str]:
        '''UIDs in spool 'tags' ([] without the native tag API)'''
        uids = []
        for tag in (spool_info or {}).get('tags') or []:
            uid = self._normalise_uid((tag or {}).get('uid', ''))
            if uid and uid not in uids:
                uids.append(uid)
        return uids


    def _get_spool_uid_list(self, spool_info) -> list[str]:
        '''Native tags plus any extra-field-only UIDs'''
        uids = self._get_native_uid_list(spool_info)
        uids += [u for u in self._get_uid_list_from_extra((spool_info or {}).get('extra')) if u not in uids]
        return uids


    async def _link_native_tag(self, spool_id, uid, tag_format=None, kind='spool'):
        '''Returns (ok, conflict); conflict is the 409 body naming the current holder'''
        body = {'uid': uid}
        if tag_format:
            body['format'] = str(tag_format)[:32]
        resp = await self.http_client.post(url=f"{self.spoolman.spoolman_url}/v1/{kind}/{spool_id}/tag", body=body)
        if resp.status_code == 409:
            try:
                conflict = resp.json() or {}
            except Exception:
                conflict = {}
            # Only a 409 naming the current holder is "already linked"; anything else is a plain failure
            if isinstance(conflict, dict) and (conflict.get('spool_id') is not None or conflict.get('filament_id') is not None):
                return False, conflict
            logging.error(f"NFC: unexpected conflict linking tag {uid} to {kind} {spool_id}: {conflict or 'no details'}")
            return False, None
        if resp.has_error():
            logging.error(f"NFC: failed to link tag {uid} to {kind} {spool_id}: {self.spoolman._get_response_error(resp)}")
            return False, None
        return True, None


    async def _unlink_native_tag(self, spool_id, uid, kind='spool') -> bool:
        '''Already unlinked (404) counts as success'''
        resp = await self.http_client.request(
            method="DELETE",
            url=f"{self.spoolman.spoolman_url}/v1/{kind}/{spool_id}/tag/{uid}",
            body=None)
        if resp.status_code == 404 or not resp.has_error():
            return True
        logging.error(f"NFC: failed to unlink tag {uid} from {kind} {spool_id}: {self.spoolman._get_response_error(resp)}")
        return False


    async def _write_extra_uids(self, spool_id, uids) -> bool:
        '''Replace the spool's extra-field UID list'''
        resp = await self.http_client.request(
            method="PATCH",
            url=f"{self.spoolman.spoolman_url}/v1/spool/{spool_id}",
            body={'extra': {MMU_RFID_FIELD: json.dumps(','.join(uids))}})
        if resp.has_error():
            logging.error(f"NFC: failed to write tag field on spool {spool_id}: {self.spoolman._get_response_error(resp)}")
            return False
        return True


    async def _migrate_tags(self, to_native=True, dry_run=False, silent=False) -> dict | None:
        '''
        to_native: link extra-field UIDs natively (extra field kept)
        else (testing): move native UIDs back to the extra field
        Caller holds cache_lock. Returns a summary, or None if spools can't be fetched
        '''
        resp = await self.http_client.get(url=f'{self.spoolman.spoolman_url}/v1/spool')
        if resp.has_error():
            await self._log_n_send(f"NFC: tag migration couldn't fetch spools: {self.spoolman._get_response_error(resp)}", error=True, silent=silent)
            return None

        if not to_native and not dry_run and not self.spoolman_has_rfid_field:
            # Field may never have existed on a native-only install
            if not await self._add_extra_field("spool", field_name="RFID", field_key=MMU_RFID_FIELD, field_type="text", default_value=""):
                await self._log_n_send("NFC: couldn't create the RFID extra field in Spoolman - see moonraker.log", error=True, silent=silent)
                return None
            self.spoolman_has_rfid_field = True

        # Plan first, so progress can be reported against a known total
        spools = resp.json()
        native_holder, extra_holders = self._uid_holders(spools)
        plan = []    # (spool_id, native, extra, uids to move)
        skipped = [] # Legacy duplicates: which spool should win is the user's call
        for spool_info in spools:
            spool_id = spool_info['id']
            native = self._get_native_uid_list(spool_info)
            extra = self._get_uid_list_from_extra(spool_info.get('extra'))
            if to_native:
                moving = []
                for u in extra:
                    if u in native:
                        continue
                    if u not in native_holder and len(extra_holders[u]) > 1:
                        skipped.append(f"tag {u} is in the extra field of spools {', '.join(map(str, extra_holders[u]))} - "
                                       "remove it from all but one in Spoolman")
                    else:
                        moving.append(u)
            else:
                moving = native
            if moving:
                plan.append((spool_id, native, extra, moving))
        total = sum(len(m) for *_, m in plan)
        summary = {'moved': 0, 'moved_spools': set(), 'migrated': [], 'removed': [], 'skipped': skipped, 'errors': 0}
        if total:
            logging.info(f"NFC: {'checking' if dry_run else 'migrating'} {total} tag(s) on {len(plan)} spool(s) to "
                         f"{'native Spoolman tags' if to_native else 'the extra field'}")

        def holder_name(conflict):
            return (f"spool {conflict['spool_id']}" if conflict.get('spool_id') is not None else
                    f"filament {conflict['filament_id']}" if conflict.get('filament_id') is not None else
                    conflict.get('message', 'another record'))

        def moved(spool_id, uid):
            summary['moved'] += 1
            summary['moved_spools'].add(spool_id)
            summary['migrated'].append(f"tag {uid} on spool {spool_id}")

        # Per-tag progress goes to moonraker.log; the console gets one summary at the end
        # The spool listing only shows spool tags. The real run learns about filament holders from
        # the 409; the dry run sends no links, so it reads them from the filament listing instead
        filament_holder = {}
        if dry_run and to_native and plan:
            resp_f = await self.http_client.get(url=f'{self.spoolman.spoolman_url}/v1/filament')
            if not resp_f.has_error() and isinstance(resp_f.json(), list):
                for filament_info in resp_f.json():
                    for u in self._get_native_uid_list(filament_info):
                        filament_holder[u] = filament_info['id']

        done = 0
        for spool_id, native, extra, moving in plan:
            if dry_run:
                for uid in moving:
                    done += 1
                    if uid in native_holder:
                        summary['removed'].append(f"tag {uid} on spool {spool_id} (linked to spool {native_holder[uid]})")
                    elif uid in filament_holder:
                        summary['removed'].append(f"tag {uid} on spool {spool_id} (linked to filament {filament_holder[uid]})")
                    else:
                        moved(spool_id, uid)
                continue

            if not to_native: # Extra field first, so the UID is never in neither store
                if not await self._write_extra_uids(spool_id, extra + [u for u in native if u not in extra]):
                    done += len(moving)
                    summary['errors'] += len(moving)
                    logging.error(f"NFC: couldn't write the extra field on spool {spool_id} - its {len(moving)} tag(s) were not moved")
                    continue

            stale = [] # (uid, holder): natively linked elsewhere, so this extra-field copy is a leftover
            for uid in moving:
                done += 1
                if to_native and uid in native_holder:
                    ok, conflict = False, {'spool_id': native_holder[uid]}
                elif to_native:
                    ok, conflict = await self._link_native_tag(spool_id, uid)
                else:
                    ok, conflict = await self._unlink_native_tag(spool_id, uid), None
                if ok:
                    moved(spool_id, uid)
                    if not to_native:
                        self.native_uids.discard(uid)
                    logging.info(f"NFC: [{done}/{total}] tag {uid} on spool {spool_id} migrated to {'a native Spoolman tag' if to_native else 'the extra field'}")
                elif conflict is not None:
                    stale.append((uid, holder_name(conflict)))
                else:
                    summary['errors'] += 1
                    logging.error(f"NFC: [{done}/{total}] tag {uid} on spool {spool_id} failed")

            # Native links win: drop the leftovers in one write so the next startup has nothing to do
            if stale:
                stale_uids = [u for u, _ in stale]
                removed = await self._write_extra_uids(spool_id, [u for u in extra if u not in stale_uids])
                for uid, holder in stale:
                    if removed:
                        summary['removed'].append(f"tag {uid} on spool {spool_id} (linked to {holder})")
                    else:
                        summary['errors'] += 1
                        logging.error(f"NFC: tag {uid} on spool {spool_id} is linked to {holder} - couldn't remove its old copy from the extra field")

        direction = "extra field -> native tags" if to_native else "native tags -> extra field"
        would = 'would be ' if dry_run else ''
        n_removed = len(summary['removed'])
        parts = []
        if summary['moved'] or not n_removed:
            parts.append(f"{summary['moved']} tag(s) {would}moved on {len(summary['moved_spools'])} spool(s)")
        if n_removed:
            parts.append(f"{n_removed} old extra-field {'copy' if n_removed == 1 else 'copies'} {would}removed")
        msg = f"NFC: tag migration ({direction}){' [dry run]' if dry_run else ''}: {', '.join(parts)}"
        if summary['errors']:
            msg += f", {summary['errors']} error(s) - see moonraker.log"
        for m in summary['migrated']: # Each spool's tags, in the one console message
            msg += f"\n  - {'Would migrate' if dry_run else 'Migrated'}: {m}"
        for r in summary['removed']:
            msg += f"\n  - {'Would remove' if dry_run else 'Removed'} old copy: {r}"
        for sk in summary['skipped']:
            msg += f"\n  - Skipped: {sk}"
        if not silent or summary['removed'] or summary['errors']:
            await self._log_n_send(msg, error=bool(summary['errors']), silent=silent)
        else:
            logging.info(msg)
        return summary


    def _uid_holders(self, spools):
        '''
        From one /spool listing: native UID -> spool id, and extra-field UID -> spool ids
        holding it there (for UIDs not natively linked on that same spool)
        '''
        native_holder, extra_holders = {}, {}
        for spool_info in spools:
            native = self._get_native_uid_list(spool_info)
            for u in native:
                native_holder[u] = spool_info['id']
            for u in self._get_uid_list_from_extra(spool_info.get('extra')):
                if u not in native:
                    extra_holders.setdefault(u, []).append(spool_info['id'])
        return native_holder, extra_holders


    async def _klippy_ready(self) -> bool:
        '''Klipper accepts gcode only once ready, not merely connected'''
        try:
            result = await self.klippy_apis.query_objects({"webhooks": ["state"]})
            return (result or {}).get('webhooks', {}).get('state') == 'ready'
        except Exception:
            return False


    async def _auto_migrate_tags(self, wait=5.0, attempts=24):
        '''
        Startup migration of legacy extra-field UIDs to native tags. Waits for Klipper
        to be ready (up to ~2 min) so the summary reaches the console; otherwise logs only -
        never through the M118 fallback, which pauses the print on an error
        '''
        ready = False
        for _ in range(attempts):
            if await self._klippy_ready():
                try:
                    await self._initialize_mmu()
                    ready = True
                    break
                except Exception:
                    pass
            await asyncio.sleep(wait)
        async with self.cache_lock:
            if not self.spoolman_has_tags or not self.legacy_only_uid_count:
                return
            quiet = not (ready and self._mmu_backend_enabled())
            failed = False
            try:
                summary = await self._migrate_tags(to_native=True, silent=quiet)
            except Exception as e:
                # Usually a console message failing (Klipper restarting); migrating again is safe
                logging.warning(f"NFC: startup tag migration couldn't report to the console ({str(e)}), continuing in moonraker.log only")
                failed = True
                summary = await self._migrate_tags(to_native=True, silent=True)
            # After a failure the first attempt may already have changed Spoolman, so the re-run can find nothing to do
            if failed or (summary and (summary['moved'] or summary['removed'])):
                await self._build_spool_location_cache(silent=True)


    async def migrate_tags(self, direction='native', dry_run=False, silent=False) -> bool:
        '''MMU_SPOOLMAN_TAG MIGRATE=native|extra (extra is for testing and isn't in the command help)'''
        if not await self._check_init_spoolman(): return False
        if not self.spoolman_has_tags:
            ver = '.'.join(map(str, self.spoolman_version or ()))
            await self._log_n_send(f"NFC: tag migration needs a Spoolman with native tag support, 0.27 or later (found {ver or 'unknown'})", error=True, silent=silent)
            return False
        direction = str(direction).strip().lower()
        if direction not in ('native', 'extra'):
            await self._log_n_send(f"NFC: unknown tag migration direction '{direction}' (use native or extra)", error=True, silent=silent)
            return False
        async with self.cache_lock:
            await self._initialize_mmu() # Console messages go via MMU_LOG, which needs the backend known
            summary = await self._migrate_tags(to_native=(direction == 'native'), dry_run=dry_run, silent=silent)
            if summary is None:
                return False
            if not dry_run:
                await self._build_spool_location_cache(silent=True)
                self.uid_miss_cache = {}
            return not summary['errors']


    def _get_slicer_filament_id(self, filament) -> str:
        if not self.lane_data_filament_id_field:
            return ''
        raw = (filament.get('extra') or {}).get(self.lane_data_filament_id_field)
        try:
            value = json.loads(raw) if isinstance(raw, str) else None # Extra fields are JSON encoded
        except ValueError:
            value = raw
        return value.strip() if isinstance(value, str) else ''


    def _get_filament_attr(self, spool_info) -> dict:
        spool_id = spool_info["id"]
        filament = spool_info["filament"]
        name = filament.get('name', '')
        material = filament.get('material', '')
        # A multi-colour filament has no color_hex of its own: it is shown in its first colour
        color_hex = filament.get('color_hex') or (filament.get('multi_color_hexes') or '').split(',')[0]
        color_hex = color_hex.strip('#')[:8].lower() # Remove problematic First # character if present
        temp = filament.get('settings_extruder_temp', '')
        bed_temp = filament.get('settings_bed_temp', '')
        vendor = filament.get('vendor', {}).get('name', '')
        filament_id = filament.get('id', '')
        slicer_filament_id = self._get_slicer_filament_id(filament)
        rfid_uids = self._get_spool_uid_list(spool_info)
        rfids = ','.join(rfid_uids)
        # Net filament weights in grams (-1 if unknown). A spool without its own initial weight is
        # assumed to have started with the filament's nominal net weight
        remaining_weight = round(self._to_float(spool_info.get('remaining_weight'), -1))
        initial_weight = round(self._to_float(spool_info.get('initial_weight'), self._to_float(filament.get('weight'), -1)))
        return {'spool_id': spool_id, 'material': material, 'color': color_hex, 'name': name, 'temp': temp, 'bed_temp': bed_temp, 'vendor': vendor, 'filament_id': filament_id, 'slicer_filament_id': slicer_filament_id, 'rfids': rfids,
                'remaining_weight': remaining_weight, 'initial_weight': initial_weight}


    async def _build_spool_location_cache(self, fix=False, silent=False) -> bool:
        '''
        Helper to get all spools and gates assigned to printers from Spoolman db and cache them
        '''
        logging.info("Building spool location cache from Spoolman db")
        try:
            # Build into local dicts and only commit on success so a failed or
            # timed-out fetch leaves the existing cache intact
            new_spool_location = {}
            new_uid_to_spool_id = {}
            new_native_uids = set()
            new_spool_records = {}
            legacy_only = 0
            # Fetch all spools
            errors = ""
            assignments = {}
            sids_to_fix = []
            response = await self.http_client.get(url=f'{self.spoolman.spoolman_url}/v1/spool')
            if response.has_error():
                raise RuntimeError(self.spoolman._get_response_error(response))
            for spool_info in response.json():
                spool_id = spool_info['id']
                printer_name = json.loads(spool_info['extra'].get(MMU_NAME_FIELD, "\"\"")).strip('"')
                mmu_gate = int(spool_info['extra'].get(MMU_GATE_FIELD, -1))
                filament_attr = self._get_filament_attr(spool_info)
                new_spool_location[spool_id] = (printer_name, mmu_gate, filament_attr)
                new_spool_records[spool_id] = spool_info

                # Maintain reverse UID -> spool_id map for fast tag resolution. A spool
                # may register more than one UID (e.g. a tag on each side). There's no
                # automatic fix for a UID claimed by two spools, so just report it -
                # the later spool_id wins the cache entry.
                for uid in self._parse_uid_list(filament_attr['rfids']):
                    other_spool_id = new_uid_to_spool_id.get(uid)
                    if other_spool_id is not None and other_spool_id != spool_id:
                        errors += f"\n  - Tag {uid} is registered against both spool {other_spool_id} and spool {spool_id}"
                    new_uid_to_spool_id[uid] = spool_id

                if self.spoolman_has_tags:
                    new_native_uids.update(self._get_native_uid_list(spool_info))

                if printer_name and mmu_gate >= 0:
                    if printer_name not in assignments:
                        assignments[printer_name] = {}
                    if mmu_gate not in assignments[printer_name]:
                        assignments[printer_name][mmu_gate] = []
                    assignments[printer_name][mmu_gate].append(spool_id)

                # Highlight errors
                if printer_name and mmu_gate < 0:
                    errors += f"\n  - Spool {spool_id} has printer {printer_name} but no mmu_gate assigned"
                    sids_to_fix.append(spool_id)
                if mmu_gate >= 0 and not printer_name:
                    errors += f"\n  - Spool {spool_id} has mmu_gate {mmu_gate} but no printer assigned"
                    sids_to_fix.append(spool_id)

            if self.spoolman_has_tags:
                # Pending for the startup migration; a UID in several extra fields waits for the user
                native_holder, extra_holders = self._uid_holders(new_spool_records.values())
                legacy_only = sum(len(sids) for u, sids in extra_holders.items() if u in native_holder or len(sids) == 1)

            for p, gates in assignments.items():
                for g, spool_list in gates.items():
                    if len(spool_list) > 1:
                        errors += f"\n  - Printer {p} @ gate {g} has multiple spool ids: {spool_list}"
                        sids_to_fix.extend(spool_list[1:])
        except Exception as e:
            await self._log_n_send(f"Failed to retrieve spools from spoolman: {str(e)}", error=True, silent=silent)
            return False

        # Native tags unlinked in Spoolman since the last build; only their extra-field mirror remains
        unlinked = [u for u in self.native_uids if u not in new_native_uids and u in new_uid_to_spool_id] if self.spoolman_has_tags else []

        # Fetch and parse succeeded - commit the freshly built cache atomically
        self.spool_location = new_spool_location
        self.uid_to_spool_id = new_uid_to_spool_id
        self.native_uids = new_native_uids
        self.spool_records = new_spool_records
        self.legacy_only_uid_count = max(0, legacy_only - len(unlinked))
        for uid in unlinked:
            await self._forget_unlinked_tag(uid)

        if errors:
            if fix:
                errors += "\nWill attempt to fix..."
            await self._log_n_send(f"Warning - Inconsistencies found in Spoolman db:{errors}", silent=silent)

        if fix:
            tasks = {sid: self._unset_spool_gate(sid, silent=silent) for sid in sids_to_fix}
            results = await asyncio.gather(*tasks.values())

            # Log results and update cache
            for sid, result in zip(tasks.keys(), results):
                if result:
                    old_printer, old_gate, filament_attr = self.spool_location.get(sid, ('', -1, {}))
                    self.spool_location[sid] = ('', -1, filament_attr)
                    await self._log_n_send(f"Spool {sid} unassigned from printer {old_printer} and gate {old_gate}", silent=silent)
        return True


    # Function to find the first spool_id with a matching 'printer/gate', just 'gate' or just 'printer'
    def _find_first_spool_id(self, target_printer, target_gate):
        return next((spoolid
                for spoolid, (printer, gate, _) in self.spool_location.items()
                if (target_printer is None or printer == target_printer) and gate == target_gate
            ), -1)


    # Function to find all the spool_ids with a matching 'printer/gate', just 'gate' or just 'printer'
    def _find_all_spool_ids(self, target_printer, target_gate):
        return [
            spoolid
            for spoolid, (printer, gate, _) in self.spool_location.items()
            if (target_printer is None or printer == target_printer) and (target_gate is None or gate == target_gate)
        ]


    async def _set_spool_gate(self, spool_id, printer, gate, silent=False) -> bool:
        if not await self._check_init_spoolman(): return False

        # Use the PATCH method on the spoolman api
        if not silent:
            logging.info(f"Setting spool {spool_id} for printer {printer} @ gate {gate}")
        data = {'extra': {MMU_NAME_FIELD: json.dumps(f"{printer}"), MMU_GATE_FIELD: json.dumps(gate)}}
        if self.update_location:
            data['location'] = f"{printer} @ MMU Gate:{gate}"
        response = await self.http_client.request(
            method="PATCH",
            url=f"{self.spoolman.spoolman_url}/v1/spool/{spool_id}",
            body=data
        )
        if response.status_code == 404:
            logging.error(f"'{self.spoolman.spoolman_url}/v1/spool/{spool_id}' not found")
            await self._log_n_send(f"SpoolId {spool_id} not found", error=True, silent=False)
            return False
        elif response.has_error():
            err_msg = self.spoolman._get_response_error(response)
            logging.error(f"Attempt to set spool failed: {err_msg}")
            await self._log_n_send(f"Failed to set spool {spool_id} for printer {printer}. Look at moonraker.log for more details.", error=True, silent=False)
            return False
        return True


    async def _cache_missing_spools(self, spool_ids):
        '''
        Fetch and cache spools created in Spoolman since the cache was built
        '''
        missing = [sid for sid in spool_ids if not self.spool_location.get(sid, (None, None, None))[2]]
        for spool_info in await asyncio.gather(*[self._fetch_spool_info(sid) for sid in missing]):
            if spool_info:
                self._cache_insert_spool(spool_info)


    async def _unset_spool_gate(self, spool_id, silent=False) -> bool:
        if not await self._check_init_spoolman(): return False

        # Use the PATCH method on the spoolman api
        if not silent:
            logging.info(f"Unsetting gate map on spool id {spool_id}")
        data = {'extra': {MMU_NAME_FIELD: json.dumps(""), MMU_GATE_FIELD: json.dumps(-1)}}
        if self.update_location:
            data['location'] = ""
        response = await self.http_client.request(
            method="PATCH",
            url=f"{self.spoolman.spoolman_url}/v1/spool/{spool_id}",
            body=data
        )
        if response.status_code == 404:
            logging.error(f"'{self.spoolman.spoolman_url}/v1/spool/{spool_id}' not found")
            await self._log_n_send(f"SpoolId {spool_id} not found", error=True, silent=False)
            return False
        elif response.has_error():
            err_msg = self.spoolman._get_response_error(response)
            logging.error(f"Attempt to unset spool failed: {err_msg}")
            await self._log_n_send(f"Failed to unset spool {spool_id}. Look at moonraker.log for more details", error=True, silent=False)
            return False
        return True


    async def _send_gate_map_update(self, gate_ids, replace=False, silent=False, refresh=False) -> bool:
        '''
        Retrieve filament attributes for list of (gate, spool_id) tuples
        Pass back to Happy Hare.

        With refresh=True each assigned spool is re-fetched live from Spoolman and its
        cache entry refreshed first (via _cache_insert_spool, so other lookups see the
        fresh values too), letting an assignment reflect out-of-band Spoolman edits.
        The bulk pull/push/full-sync paths leave it False and use the cache to avoid a
        per-spool fan-out. Must be called holding cache_lock.

        If no mmu backend has been detected, ignore the request
        '''
        if self._mmu_backend_enabled():
            if refresh:
                for _gate, spool_id in gate_ids:
                    if spool_id is not None and spool_id >= 0:
                        spool_info = await self._fetch_spool_info(spool_id)
                        if spool_info:
                            self._cache_insert_spool(spool_info) # A failed/404 fetch keeps the existing cached value

            # A negative gate addresses the bypass: it has no gate-map row on the Klipper side
            # so its attributes are delivered via the singular 'BYPASS=1' form (-> bypass_filament)
            bypass_ids = [(g, sid) for g, sid in gate_ids if g is not None and g < 0]
            gate_ids = [(g, sid) for g, sid in gate_ids if g is None or g >= 0]
            for _g, spool_id in bypass_ids:
                loc = self.spool_location.get(spool_id)
                if not loc:
                    logging.error(f"Spool id {spool_id} requested for bypass but not found in spoolman")
                    continue
                fa = loc[2]
                q = lambda s: str(s).replace('"', '')
                cmd = (f"MMU_GATE_MAP BYPASS=1 SPOOLID={spool_id} NAME=\"{q(fa['name'])}\" "
                       f"MATERIAL=\"{q(fa['material'])}\" VENDOR=\"{q(fa['vendor'])}\" COLOR=\"{q(fa['color'])}\"")
                if fa['temp']:
                    cmd += f" TEMP={fa['temp']}"
                cmd += " QUIET=1"
                try:
                    await self.klippy_apis.run_gcode(cmd)
                except Exception as e:
                    await self._log_n_send(f"Exception running MMU_GATE_MAP BYPASS gcode: {str(e)}", error=True, silent=silent)
                    return False
            if not gate_ids:
                return True

            gate_dict = {}
            for gate, spool_id in gate_ids:
                if spool_id < 0:
                    gate_dict[gate] = {'spool_id': -1}
                elif self.spool_location.get(spool_id):
                    gate_dict[gate] = {k: v for k, v in self.spool_location.get(spool_id)[2].items() if k != 'slicer_filament_id'} # Lane data only
                else:
                    await self._log_n_send(f"SpoolId {spool_id} not found in Spoolman", error=True, silent=False)
            if not gate_dict:
                return True
            try:
                await self.klippy_apis.run_gcode(f"MMU_GATE_MAP MAP=\"{gate_dict}\" {'REPLACE=1' if replace else ''} FROM_SPOOLMAN=1 QUIET=1")
            except Exception as e:
                await self._log_n_send(f"Exception running MMU_GATE_MAP gcode: {str(e)}", error=True, silent=silent)
                return False
        return True


    async def refresh_cache(self, fix=False, silent=False) -> bool:
        '''
        Rebuilds the local cache of essential spool information
        '''
        if not await self._check_init_spoolman(): return False
        async with self.cache_lock:
            await self._initialize_mmu()
            return await self._build_spool_location_cache(fix=fix, silent=silent)


    async def get_filaments(self, gate_ids, silent=False, refresh=False) -> bool:
        '''
        Retrieve filament attributes for list of (gate, spool_id) tuples
        Pass back to Happy Hare. Does not require extended Spoolman db.

        refresh=True (a targeted assignment) re-fetches each spool live so out-of-band
        Spoolman edits are reflected; the full readonly sync leaves it False (cache).
        '''
        async with self.cache_lock:
            await self._initialize_mmu()
            return await self._send_gate_map_update(gate_ids, silent=silent, refresh=refresh)


    async def push_gate_map(self, gate_ids=None, silent=False) -> bool:
        '''
        Store the gate map for the printer for a list of (gate, spool_id) tuples.
        This attempts to reduce the number of necessary tasks and then run them in parallel
        Then updates Happy Hare with filament attributes
        '''
        if not await self._check_init_spoolman(): return False
        async with self.cache_lock:
            await self._initialize_mmu()

            if not gate_ids:
                logging.error("Gate spool id mapping not provided or empty")
                return False

            # Make sure we cleanup all the gate's old spool_id association
            updates = {}
            for gate, spool_id in gate_ids:
                old_sids = self._find_all_spool_ids(self.printer_hostname, gate)
                for old_sid in old_sids:
                    updates[old_sid] = -1

            # Now layer in the supplied gate map
            for gate, spool_id in gate_ids:
                if spool_id > 0:
                    updates[spool_id] = gate

            # If setting a full gate map, include updates for "dirty" spool id's
            # that are not otherwise going to be overwritten
            if len(gate_ids) == self.nb_gates:
                for spool_id, (p_name, gate, _) in self.spool_location.items():
                    if p_name == self.printer_hostname and not any(s == spool_id for _, s in gate_ids):
                        updates[spool_id] = -1

            # Create minimal set of async tasks to update Spoolman db and run them in parallel
            tasks = {
                sid: (
                    self._unset_spool_gate(sid, silent=silent),
                    None
                ) if updates[sid] < 0 else (
                    self._set_spool_gate(sid, self.printer_hostname, updates[sid], silent=silent),
                    updates[sid]
                )
                for sid in updates.keys()
            }
            results = await asyncio.gather(*[task for task,_ in tasks.values()])
            await self._cache_missing_spools([sid for sid, result in zip(tasks.keys(), results) if result and updates[sid] >= 0])

            # Log results and update cache
            for sid, result in zip(tasks.keys(), results):
                if result:
                    old_printer, old_gate, filament_attr = self.spool_location.get(sid, ('', -1, {}))
                    gate = tasks[sid][1]
                    if updates[sid] < 0: # 'unset' case
                        self.spool_location[sid] = ('', -1, filament_attr)
                        self.server.send_event("spoolman:unset_spool_gate", {"spool_id": sid, "printer": old_printer, "gate": old_gate})
                        await self._log_n_send(f"Spool {sid} unassigned from printer {old_printer} and gate {old_gate} in Spoolman db", silent=silent)
                    else: # 'set' case
                        self.spool_location[sid] = (self.printer_hostname, gate, filament_attr)
                        self.server.send_event("spoolman:set_spool_gate", {"spool_id": sid, "printer": self.printer_hostname, "gate": gate})
                        await self._log_n_send(f"Spool {sid} assigned to printer {self.printer_hostname} @ gate {gate} in Spoolman db", silent=silent)

            # Send update of filament attributes back to Happy Hare
            return await self._send_gate_map_update(gate_ids, silent=silent)


    async def pull_gate_map(self, silent=False) -> bool:
        '''
        Get all spools assigned to the current printer from Spoolman db and map them to gates
        Pass back to Happy Hare
        '''
        if not await self._check_init_spoolman(): return False
        async with self.cache_lock:
            await self._initialize_mmu()

            gate_ids = [(gate, self._find_first_spool_id(self.printer_hostname, gate)) for gate in range(self.nb_gates)]
            return await self._send_gate_map_update(gate_ids, replace=True, silent=silent)


    async def clear_spools_for_printer(self, printer=None, sync=False, silent=False) -> bool:
        '''
        Clears all gates for the printer
        '''
        if not await self._check_init_spoolman(): return False
        async with self.cache_lock:
            await self._initialize_mmu()

            printer_name = printer or self.printer_hostname
            if not silent:
                logging.info(f"Clearing gate map for printer: {printer_name}")

            # Create minimal set of async tasks to update Spoolman db and run them in parallel
            old_sids = self._find_all_spool_ids(printer_name, None)
            tasks = {sid: self._unset_spool_gate(sid, silent=silent) for sid in old_sids}
            results = await asyncio.gather(*tasks.values())

            # Log results and update cache
            updated_gate_ids = {}
            for sid, result in zip(tasks.keys(), results):
                if result:
                    old_printer, old_gate, filament_attr = self.spool_location.get(sid, ('', -1, {}))
                    if old_printer == self.printer_hostname and 0 <= old_gate < self.nb_gates and not updated_gate_ids.get(old_gate):
                        updated_gate_ids[old_gate] = -1
                    self.spool_location[sid] = ('', -1, filament_attr)
                    self.server.send_event("spoolman:unset_spool_gate", {"spool_id": sid, "printer": old_printer, "gate": old_gate})
                    await self._log_n_send(f"Spool {sid} unassigned from printer {old_printer} and gate {old_gate}", silent=silent)

            self.server.send_event("spoolman:clear_spool_gates", {"printer": printer_name})
            if sync and updated_gate_ids:
                gate_ids = [(gate, spool_id) for gate, spool_id in updated_gate_ids.items()]
                return await self._send_gate_map_update(gate_ids, replace=True, silent=silent)
            return True


    async def set_spool_gate(self, spool_id=None, gate=None, sync=False, silent=False) -> bool:
        '''
        Associate spool_id with the printer and gate and clear up any old associations

        parameters:
            @param spool_id: id of the spool to set
            @param gate: optional gate number to set the spool into. If not provided (and not an mmu), the spool will be set into gate 0.
        returns:
            @return: True if successful, False otherwise
        Removes the printer + gate allocation in Spoolman db for gate (if supplied)
        '''
        if not await self._check_init_spoolman(): return False
        async with self.cache_lock:
            await self._initialize_mmu()

            # Sanity checking...
            if gate is not None and gate < 0:
                await self._log_n_send("Trying to set spool {spool_id} for printer {self.printer_hostname} but gate {gate} is invalid.", error=True, silent=silent)
                return False
            if gate is not None and gate > self.nb_gates - 1:
                await self._log_n_send(f"Trying to set spool {spool_id} for printer {self.printer_hostname} @ gate {gate} but only {self.nb_gates} gates are available. Please check the spoolman or moonraker [spoolman] setup.", error=True, silent=silent)
                return False
            if gate is None:
                if self.nb_gates:
                    await self._log_n_send(f"Trying to set spool {spool_id} for printer {self.printer_hostname} but printer has an MMU with {self.nb_gates} gates. Please check the spoolman or moonraker [spoolman] setup.", error=True, silent=silent)
                    return False
                gate = 0

            if not silent:
                logging.info(f"Attempting to set gate {gate} for printer {self.printer_hostname}")

            # Create minimal set of async tasks to update Spoolman db and run them in parallel
            old_sids = self._find_all_spool_ids(self.printer_hostname, gate)
            tasks = {
                sid: (self._unset_spool_gate(sid, silent=silent), None)
                for sid in old_sids if sid != spool_id
            }
            tasks[spool_id] = (self._set_spool_gate(spool_id, self.printer_hostname, gate, silent=silent), gate)
            results = await asyncio.gather(*[task for task,_ in tasks.values()])
            if dict(zip(tasks.keys(), results)).get(spool_id):
                await self._cache_missing_spools([spool_id])

            # Log results and update cache
            updated_gate_ids = {}
            for sid, result in zip(tasks.keys(), results):
                if result:
                    old_printer, old_gate, filament_attr = self.spool_location.get(sid, ('', -1, {}))
                    gate = tasks[sid][1]
                    if sid in old_sids and sid != spool_id:
                        # 'unset' case
                        if old_printer == self.printer_hostname and 0 <= old_gate < self.nb_gates and not updated_gate_ids.get(old_gate):
                            updated_gate_ids[old_gate] = -1
                        self.spool_location[sid] = ('', -1, filament_attr)
                        self.server.send_event("spoolman:unset_spool_gate", {"spool_id": sid, "printer": old_printer, "gate": old_gate})
                        await self._log_n_send(f"Spool {sid} unassigned from printer {old_printer} and gate {old_gate} in Spoolman db", silent=silent)
                    else:
                        # 'set' case
                        if 0 <= gate < self.nb_gates:
                            if old_printer == self.printer_hostname and 0 <= old_gate < self.nb_gates and not updated_gate_ids.get(old_gate):
                                updated_gate_ids[old_gate] = -1
                            updated_gate_ids[gate] = sid
                        self.spool_location[sid] = (self.printer_hostname, gate, filament_attr)
                        self.server.send_event("spoolman:set_spool_gate", {"spool_id": sid, "printer": self.printer_hostname, "gate": gate})
                        await self._log_n_send(f"Spool {sid} assigned to printer {self.printer_hostname} @ gate {gate} in Spoolman db", silent=silent)

            # Sync with Happy Hare if required
            if sync and updated_gate_ids:
                gate_ids = [(gate, spool_id) for gate, spool_id in updated_gate_ids.items()]
                return await self._send_gate_map_update(gate_ids, replace=True, silent=silent)
            return True


    async def unset_spool_gate(self, spool_id=None, gate=None, sync=False, silent=False) -> bool:
        '''
        Removes the printer + gate allocation in Spoolman db for gate or spool_id (if supplied)
        '''
        if not await self._check_init_spoolman(): return False
        async with self.cache_lock:
            await self._initialize_mmu()

            # Sanity checking...
            if spool_id is None and gate is None:
                await self._log_n_send("Trying to unset spool but no spool_id or gate provided", error=True, silent=silent)
                return False
            if spool_id is not None and gate is not None:
                await self._log_n_send(f"Trying to unset spool but both spool_id {spool_id} and gate {gate} provided. Only one or the other expected", error=True, silent=silent)
                return False
            if spool_id is not None:
                if not self.spool_location.get(spool_id, ('', -1, {})):
                    await self._log_n_send(f"Trying to unset spool {spool_id} but not found in cache. Perhaps try refreshing cache", error=True, silent=silent)
                    return False

            # Create minimal set of async tasks to update Spoolman db and run them in parallel
            sids = self._find_all_spool_ids(self.printer_hostname, gate) if gate is not None else [spool_id]
            tasks = {sid: self._unset_spool_gate(sid, silent=silent) for sid in sids}
            results = await asyncio.gather(*tasks.values())

            # Log results and update cache
            updated_gate_ids = {}
            for sid, result in zip(tasks.keys(), results):
                if result:
                    old_printer, old_gate, filament_attr = self.spool_location.get(sid, ('', -1, {}))
                    if old_printer == self.printer_hostname and 0 <= old_gate < self.nb_gates and not updated_gate_ids.get(old_gate):
                        updated_gate_ids[old_gate] = -1
                    self.spool_location[sid] = ('', -1, filament_attr)
                    self.server.send_event("spoolman:unset_spool_gate", {"spool_id": sid, "old_printer": self.printer_hostname, "old_gate": gate})
                    await self._log_n_send(f"Spool {sid} unassigned from printer {old_printer} and gate {old_gate} in Spoolman db", silent=silent)

            # Sync with Happy Hare if required
            if sync and updated_gate_ids:
                gate_ids = [(gate, spool_id) for gate, spool_id in updated_gate_ids.items()]
                return await self._send_gate_map_update(gate_ids, replace=True, silent=silent)
            return True


    async def _send_next_spoolid(self, value):
        '''
        Send a bare 'MMU_GATE_MAP NEXT_SPOOLID=<value>' back to Happy Hare. Used to
        report the terminal outcome of a shared-reader lookup so the Klipper side
        can release its in-flight guard:
          >0  resolved spool_id     -1  recoverable failure (re-read allowed)
          -2  definitive unknown tag (release guard, do not re-read)
        '''
        if not self._mmu_backend_enabled():
            return
        try:
            await self.klippy_apis.run_gcode(f"MMU_GATE_MAP NEXT_SPOOLID={value} QUIET=1")
        except Exception as e:
            logging.error(f"NFC: failed to send NEXT_SPOOLID={value}: {str(e)}")


    async def _send_gate_lookup_result(self, gate, value):
        '''
        Report the terminal outcome of a failed PER-GATE lookup back to Happy Hare
        (LED failure feedback + console error; the gate map is never touched):
          -1  recoverable failure (e.g. Spoolman comms)
          -2  definitive unknown tag
        Success needs no counterpart - it is delivered as 'GATE=<g> SPOOLID=<id>'.
        '''
        if not self._mmu_backend_enabled():
            return
        try:
            await self.klippy_apis.run_gcode(f"MMU_GATE_MAP GATE={gate} LOOKUP={value} QUIET=1")
        except Exception as e:
            logging.error(f"NFC: failed to send GATE={gate} LOOKUP={value}: {str(e)}")


    def _gate_rfids_arg(self, spool_id):
        """Return the complete cached Spoolman UID set as a hidden G-code argument."""
        cached = self.spool_location.get(spool_id)
        if cached is None:
            return ''
        rfids = cached[2].get('rfids', '')
        return f" RFIDS={rfids}" if rfids else " RFIDS=''"


    async def _send_gate_spoolid(self, gate, spool_id):
        '''
        Confirm a gate<->spool association back to Happy Hare - the same success shape as
        a per-gate NFC lookup resolving (GATE=<g> SPOOLID=<id>). Used by set_spool_uid so
        the local gate map only updates once Spoolman has actually accepted the uid write.
        '''
        if not self._mmu_backend_enabled():
            return
        try:
            rfids = self._gate_rfids_arg(spool_id)
            await self.klippy_apis.run_gcode(f"MMU_GATE_MAP GATE={gate} SPOOLID={spool_id}{rfids} QUIET=1")
        except Exception as e:
            logging.error(f"NFC: failed to send GATE={gate} SPOOLID={spool_id}: {str(e)}")


    def _reader_id(self, gate):
        '''Spoolman reader id: <host>-gate<N>, or <host>-mmu for a shared reader'''
        suffix = f"-gate{gate}" if gate is not None else "-mmu"
        host = re.sub(r'[^A-Za-z0-9._:-]', '-', str(self.printer_hostname or 'printer'))
        return host[:64 - len(suffix)] + suffix


    def _reader_name(self, gate):
        where = f"gate {gate}" if gate is not None else "MMU"
        return f"Happy Hare {self.printer_hostname} {where}"[:64]


    async def _scan_tag(self, uid_norm, gate, tag_format=None) -> dict | None:
        '''
        POST /v1/tag/scan (also shows the scan live in Spoolman). None on any error.
        Doesn't read a tag (Klipper does that); it asks Spoolman which spool or
        filament an already-read UID belongs to
        '''
        body = {'uid': uid_norm, 'reader_id': self._reader_id(gate), 'name': self._reader_name(gate)}
        if tag_format:
            body['format'] = str(tag_format)[:32]
        try:
            resp = await self.http_client.post(url=f"{self.spoolman.spoolman_url}/v1/tag/scan", body=body)
            if resp.has_error():
                logging.warning(f"NFC: tag scan failed, using cached lookup: {self.spoolman._get_response_error(resp)}")
                return None
            result = resp.json()
            return result if isinstance(result, dict) else None
        except Exception as e:
            logging.warning(f"NFC: tag scan failed, using cached lookup: {str(e)}")
            return None


    async def _forget_unlinked_tag(self, uid_norm):
        '''
        A cached native tag that Spoolman no longer links was unlinked by the user.
        Drop it, including its extra-field mirror, so it isn't linked straight back
        '''
        spool_id = self.uid_to_spool_id.pop(uid_norm, None)
        self.native_uids.discard(uid_norm)
        if spool_id is None:
            return
        logging.info(f"NFC: tag {uid_norm} was unlinked from spool {spool_id} in Spoolman")
        if not self._use_extra_uids:
            return
        spool_info = await self._fetch_spool_info(spool_id)
        if spool_info is None:
            return
        extra = self._get_uid_list_from_extra(spool_info.get('extra'))
        if uid_norm in extra:
            await self._write_extra_uids(spool_id, [u for u in extra if u != uid_norm])
        spool_info = await self._fetch_spool_info(spool_id)
        if spool_info:
            self._cache_insert_spool(spool_info)


    async def _link_resolved_tag(self, spool_id, uid_norm, tag_format=None):
        '''Resolved from the extra field with native tags: link natively. Failure is not fatal'''
        if any(sid != spool_id and uid_norm in self._parse_uid_list(loc[2].get('rfids'))
               for sid, loc in self.spool_location.items()):
            return # On several spools: which one keeps it is the user's call, as in the startup migration
        ok, conflict = await self._link_native_tag(spool_id, uid_norm, tag_format)
        if ok:
            self.native_uids.add(uid_norm)
            self.legacy_only_uid_count = max(0, self.legacy_only_uid_count - 1)
            # Always shown (lookups are usually quiet): a one-off change to the user's Spoolman data
            await self._log_n_send(f"NFC: tag {uid_norm} migrated to a native Spoolman tag on spool {spool_id}")
        else:
            logging.warning(f"NFC: couldn't link tag {uid_norm} natively to spool {spool_id}: {conflict}")


    async def get_spool_by_uid(self, uid=None, gate=None, metadata=None, save=False, silent=False, report_only=False,
                                prefer_db_temps=False) -> bool:
        '''
        Resolve a scanned NFC/RFID tag UID to a spool_id and hand it back to
        Happy Hare.

        When the UID is unknown to Spoolman, 'save' is True and 'metadata' (the
        parsed tag payload from the Klipper-side reader) carries a usable
        'material', a new vendor/filament/spool is auto-created from the tag data
        and the UID registered against it (see the RFID SPOOL AUTO-CREATE section
        below). This turns what would be a NEXT_SPOOLID=-2 "unknown" into a
        positive resolution. Otherwise the unknown-tag path is unchanged.

        This is the async counterpart to the NFC reader on the Klipper side
        (see mmu_nfc_manager): the reader reads only the tag UID and calls this
        remote method, which looks the UID up in Spoolman and, on success, runs
        an MMU_GATE_MAP command back on Klipper.

        With report_only=True (manual MMU_NFC REGISTER on a shared reader) the
        lookup/auto-create runs as normal (updating the caches) but NO gcode
        callback is sent - no pending spool_id, no gate map change, no guard
        interplay - the outcome is only reported to the console. The negative
        (miss) cache is also bypassed so an explicit request gets a live answer.

        The callback flavour depends on 'gate':
          - gate is None -> 'MMU_GATE_MAP NEXT_SPOOLID=<spool_id>' (a shared
            reader with no known gate; Klipper decides via set_pending_spool_id
            according to its configured spoolman_support mode)
          - gate is a number -> 'MMU_GATE_MAP GATE=<gate> SPOOLID=<spool_id>'
            (a per-gate reader that knows exactly which gate the tag is on)
        '''
        if not await self._check_init_spoolman(): return False
        async with self.cache_lock:
            await self._initialize_mmu()

            if not uid:
                await self._log_n_send("NFC: tag scan with no UID supplied", error=True, silent=silent)
                return False

            uid_norm = self._normalise_uid(uid)
            if not uid_norm:
                await self._log_n_send(f"NFC: invalid tag UID {uid}", error=True, silent=silent)
                return False
            tag_format = metadata.get("tag_format") if isinstance(metadata, dict) else None

            # Native tag API: ask Spoolman first. Anything but a match falls through
            # to the cached lookup below
            spool_id = None
            native_hit = False
            scan_ok = False # Spoolman answered, so a non-match proves the tag isn't native
            filament = None # Tag linked to a filament: only auto-create can resolve it
            if self.spoolman_has_tags:
                scan = await self._scan_tag(uid_norm, gate, tag_format)
                scan_ok = scan is not None
                if scan is not None:
                    if scan.get('matched_spool_id') is not None:
                        spool_id = int(scan['matched_spool_id'])
                        native_hit = True
                        if isinstance(scan.get('spool'), dict):
                            self._cache_insert_spool(scan['spool'])
                        self.uid_to_spool_id[uid_norm] = spool_id
                        self.native_uids.add(uid_norm)
                    elif scan.get('matched_filament_id') is not None:
                        filament = scan.get('filament') if isinstance(scan.get('filament'), dict) else {}
                        filament['id'] = int(scan['matched_filament_id'])
                    elif uid_norm in self.native_uids:
                        await self._forget_unlinked_tag(uid_norm)

            if not native_hit and filament is None:
                spool_id = self.uid_to_spool_id.get(uid_norm)
            logging.debug(
                "NFC lookup: received uid_raw=%r uid=%s gate=%s save=%s report_only=%s "
                "cache=%s metadata_keys=%s" % (
                    uid, uid_norm, gate, save, report_only,
                    "hit" if spool_id is not None else "miss",
                    sorted(metadata.keys()) if isinstance(metadata, dict) else []))

            if spool_id is None and filament is None:
                # Skip the fetch if we recently confirmed this tag is unknown, so
                # rapid re-scans of an unregistered tag don't hammer Spoolman
                now = time.monotonic()
                miss_expiry = self.uid_miss_cache.get(uid_norm)
                if miss_expiry is not None and now < miss_expiry and not report_only:
                    logging.debug(f"NFC: tag {uid_norm} still in miss cache, skipping Spoolman lookup")
                    # The cache only spares the Spoolman fetch - a shared-reader lookup must
                    # still get its terminal NEXT_SPOOLID=-2, else Klipper's in-flight guard
                    # orphans until the 30s timeout (a re-scan of the same unknown tag stalls).
                    if gate is None:
                        await self._send_next_spoolid(-2)
                    else:
                        await self._send_gate_lookup_result(gate, -2)
                    return False

                # A freshly-registered tag may not be in the cache yet - refresh once
                # and retry. Distinguish a genuine miss from a Spoolman outage: a
                # failed rebuild preserves the existing cache, so don't cache a miss.
                logging.debug("NFC lookup: uid=%s cache miss; refreshing Spoolman UID cache" % uid_norm)
                if not await self._build_spool_location_cache(silent=True):
                    await self._log_n_send(f"NFC: couldn't reach Spoolman to resolve tag {uid_norm} (check moonraker.log)", error=True, silent=silent)
                    # Recoverable failure. For a shared-reader lookup signal
                    # NEXT_SPOOLID=-1 so Klipper releases the in-flight guard and
                    # allows the tag to be re-read (a retry may succeed).
                    if gate is None and not report_only:
                        await self._send_next_spoolid(-1)
                    elif gate is not None:
                        await self._send_gate_lookup_result(gate, -1)
                    return False
                spool_id = self.uid_to_spool_id.get(uid_norm)
                logging.debug(
                    "NFC lookup: uid=%s cache refresh result=%s" %
                    (uid_norm, spool_id if spool_id is not None else "not found"))

            # Resolved from the extra field with native tags: migrate this UID. Only once Spoolman
            # confirmed it isn't native - after a failed scan the cache may hold an already-native tag
            if spool_id is not None and not native_hit and scan_ok and uid_norm not in self.native_uids:
                await self._link_resolved_tag(spool_id, uid_norm, tag_format)

            created = False
            if spool_id is None and save and (filament is not None or (metadata and metadata.get("material"))):
                # Tag isn't registered but carried usable filament metadata and
                # auto-create is enabled: build the vendor/filament/spool now and
                # register this UID against the new spool.
                new_id = await self._create_spool_from_metadata(metadata, uid_norm, prefer_db_temps, filament)
                if new_id is not None:
                    # Targeted cache insert - no full rebuild (see _cache_insert_spool)
                    spool_info = await self._fetch_spool_info(new_id)
                    if spool_info:
                        self._cache_insert_spool(spool_info)
                    else:
                        self.uid_to_spool_id[uid_norm] = new_id
                    self.uid_miss_cache.pop(uid_norm, None)
                    await self._log_n_send(f"NFC: created Spoolman spool {new_id} for new tag {uid_norm}", silent=silent)
                    spool_id = new_id
                    created = True

            if spool_id is None:
                # Remember the miss for a while and prune any expired entries
                now = time.monotonic()
                self.uid_miss_cache = {u: exp for u, exp in self.uid_miss_cache.items() if exp > now}
                self.uid_miss_cache[uid_norm] = now + NFC_UID_MISS_TTL
                if filament is not None:
                    # Always shown: the tag is known, just not to a spool
                    name = str(filament.get('name') or filament['id']).replace("'", "") # MMU_LOG MSG='...' quoting
                    await self._log_n_send(
                        f'Warning: tag {uid_norm} is assigned to filament "{name}" (id {filament["id"]}) in Spoolman. '
                        + ("Couldn't create a spool for it - see moonraker.log" if save else
                           "Link it to a spool, or enable spoolman_nfc_auto_create to create one"))
                else:
                    await self._log_n_send(f"NFC: unknown tag {uid_norm} - not registered against any spool in Spoolman", silent=silent)
                # Definitive miss. For a shared-reader lookup signal NEXT_SPOOLID=-2
                # so Klipper releases the guard WITHOUT re-reading (a re-scan of the
                # same unregistered tag won't help and would just loop).
                if gate is None and not report_only:
                    await self._send_next_spoolid(-2)
                elif gate is not None:
                    await self._send_gate_lookup_result(gate, -2)
                return False

            # Positive result - drop any stale negative-cache entry for this tag
            self.uid_miss_cache.pop(uid_norm, None)

            logging.info(f"NFC: tag {uid_norm} resolved to spool_id {spool_id}" + (f" for gate {gate}" if gate is not None else ""))

            if report_only:
                # Manual registration: report the outcome, send no callback (the
                # 'created spool' message above already covered the create case)
                if not created:
                    await self._log_n_send(f"NFC: tag {uid_norm} is registered to Spoolman spool {spool_id}", silent=silent)
                return True

            # Hand the resolved spool back to Happy Hare (which releases the guard).
            if self._mmu_backend_enabled():
                # CREATED=1 lets Happy Hare log that this tag minted a new spool record
                created_flag = ' CREATED=1' if created else ''
                if gate is None:
                    cmd = f"MMU_GATE_MAP NEXT_SPOOLID={spool_id}{created_flag} QUIET=1"
                else:
                    rfids = self._gate_rfids_arg(spool_id)
                    cmd = f"MMU_GATE_MAP GATE={gate} SPOOLID={spool_id}{rfids}{created_flag} QUIET=1"
                try:
                    logging.debug(f"NFC lookup: callback to Klipper: {cmd}")
                    await self.klippy_apis.run_gcode(cmd)
                except Exception as e:
                    await self._log_n_send(f"NFC: exception running '{cmd}': {str(e)}", error=True, silent=silent)
                    return False
            return True



    # ══════════════════════════════════════════════════════════════════════════
    # RFID SPOOL AUTO-CREATE
    #
    # Build a Spoolman vendor -> filament -> spool from parsed NFC/RFID tag
    # metadata when a scanned UID isn't yet registered, and register the UID
    # against the new spool. Entry point: _create_spool_from_metadata(), called
    # from the unknown-tag branch of get_spool_by_uid() above.
    #
    # Ported from the standalone lameandboard Spoolman client so that it runs
    # Moonraker-side (async, self.http_client) - all Spoolman *and* SpoolmanDB
    # socket traffic originates here rather than from Klipper. Reference
    # enrichment (density, temps, canonical vendor name) comes from SpoolmanDB
    # (donkie.github.io) and degrades gracefully to the module-level fallbacks.
    # ══════════════════════════════════════════════════════════════════════════

    async def _create_spool_from_metadata(self, metadata, uid_norm, prefer_db_temps=False, filament=None) -> int | None:
        '''
        Create a spool for an unregistered tag and link the tag to it. With 'filament'
        (the tag is linked to that filament in Spoolman) the spool is of that filament
        and the tag moves to it; otherwise vendor -> filament -> spool come from parsed
        tag metadata. Returns the new spool_id, or None if the metadata is insufficient
        or any Spoolman call fails.

        'metadata' is the flat dict produced by the Klipper-side tag parser
        (keys: material, material_detail, color_hex, brand, weight_g,
        spool_weight_g, diameter_mm, material_id, tray_uid, min/max/bed_temp,
        tag_format, is_bambu, ...). The UID is written into the spool's
        '{MMU_RFID_FIELD}' extra field at creation time.
        '''
        metadata = metadata if isinstance(metadata, dict) else {}
        if filament is not None:
            # Filament already known: move the tag off it before the new spool links it
            filament_id = filament['id']
            weight = self._to_float(metadata.get("weight_g"), None) or self._to_float(filament.get("weight"), DEFAULT_SPOOL_WEIGHT_G)
            if not await self._unlink_native_tag(filament_id, uid_norm, kind='filament'):
                return None
            spool_id = await self._create_spool(filament_id, metadata, uid_norm, weight, None, require_link=True)
            if spool_id is None:
                ok, _ = await self._link_native_tag(filament_id, uid_norm, metadata.get("tag_format"), kind='filament') # Put it back
                if not ok:
                    logging.error(f"NFC: tag {uid_norm} could not be put back on filament {filament_id}")
            else:
                logging.info(f"NFC: tag {uid_norm} moved from filament {filament_id} to new spool {spool_id}")
            return spool_id

        material = str(metadata.get("material") or "").strip()
        if not material:
            logging.info("NFC: auto-create skipped - tag metadata has no material")
            return None

        color_hex = str(metadata.get("color_hex") or "").strip().lstrip("#").upper() or None
        diameter  = self._to_float(metadata.get("diameter_mm"), 1.75)
        weight    = self._to_float(metadata.get("weight_g"), DEFAULT_SPOOL_WEIGHT_G)
        brand     = str(metadata.get("brand") or "").strip()
        if not brand:
            brand = TAG_FORMAT_BRANDS.get(str(metadata.get("tag_format") or ""), "Generic")
        is_bambu    = bool(metadata.get("is_bambu")) or "bambu" in brand.lower()
        material_id = str(metadata.get("material_id") or "").strip() or None

        logging.info(f"NFC: auto-creating spool material={material!r} brand={brand!r} "
                     f"color={color_hex} material_id={material_id} weight={weight}g")

        # 1. Density + Bambu enrichment (may adopt the DB's canonical colour hex)
        density, bambu_match, canonical_color_hex = await self._resolve_density(
            material, color_hex, material_id, is_bambu)
        if canonical_color_hex:
            color_hex = canonical_color_hex

        # 1b. Any other brand: the manufacturer's entry in SpoolmanDB, by brand, material
        # and colour. Its temperatures replace the tag's only with prefer_db_temps.
        db_entry = bambu_match
        if db_entry is None:
            db_entry = await self._match_spoolmandb_filament(brand, material, color_hex, metadata)
            if db_entry is not None:
                density = self._to_float(db_entry.get("density"), density)
                brand = str(db_entry.get("manufacturer") or brand)

        # 2. Vendor (find or create, with Generic fallback)
        vendor_id, vendor_name = await self._resolve_vendor(brand, is_bambu)

        # 3+4. Filament (find existing or create from tag + SpoolmanDB data)
        filament_id = await self._find_or_create_filament(
            metadata, color_hex, density, diameter, weight, vendor_id, vendor_name,
            db_entry, db_temps_win=prefer_db_temps and bambu_match is None and db_entry is not None)
        if filament_id is None:
            return None

        # 5. Spool, with the UID written inline into the extra field
        return await self._create_spool(filament_id, metadata, uid_norm, weight, db_entry)


    async def _resolve_density(self, material, color_hex, material_id, is_bambu):
        '''
        Determine filament density (g/cm³) and, for Bambu tags, locate the
        matching SpoolmanDB entry (which carries temps/name/spool_weight).
        Order: SpoolmanDB Bambu (by SKU then material+colour) -> SpoolmanDB
        materials.json -> DENSITY_FALLBACK table -> DENSITY_DEFAULT.
        Returns (density, bambu_match, canonical_color_hex): bambu_match is None
        unless a usable Bambu entry (with density) was found; canonical_color_hex
        is the DB's hex for a matched SKU (else None).
        '''
        material_lower = material.lower().strip()
        bambu_match = None
        canonical_color_hex = None

        if is_bambu:
            bambu_filaments = await self._fetch_spoolmandb_bambu()
            # By Bambu SKU (material_id) via colors[].id - most precise match
            if material_id:
                for entry in bambu_filaments:
                    for c in (entry.get("colors") or []):
                        if str(c.get("id") or "").upper() == material_id.upper():
                            bambu_match = entry
                            if c.get("hex"):
                                canonical_color_hex = str(c["hex"]).upper().lstrip("#")
                            break
                    if bambu_match is not None:
                        break
            # Fall back to material type + colour hex
            if bambu_match is None:
                for entry in bambu_filaments:
                    if str(entry.get("material") or "").lower().strip() == material_lower:
                        bambu_match = entry
                        if color_hex:
                            for c in (entry.get("colors") or []):
                                if str(c.get("hex") or "").upper().lstrip("#") == color_hex:
                                    canonical_color_hex = color_hex
                                    break
                        break
            if bambu_match is not None:
                try:
                    return float(bambu_match["density"]), bambu_match, canonical_color_hex
                except (KeyError, TypeError, ValueError):
                    bambu_match = None  # no usable density - fall through to materials

        mat_db = await self._fetch_spoolmandb_materials()
        density = mat_db.get(material_lower)
        if density is None:
            density = DENSITY_FALLBACK.get(material_lower, DENSITY_DEFAULT)
        return density, bambu_match, canonical_color_hex


    async def _resolve_vendor(self, brand, is_bambu):
        '''
        Resolve a Spoolman vendor_id, creating the vendor if needed. Candidate
        order: SpoolmanDB manufacturer (Bambu) -> tag brand -> "Generic".
        Returns (vendor_id, vendor_name), or (None, None) if all candidates fail.
        '''
        candidates = []
        mfr = self._spoolmandb_bambu_mfr
        if is_bambu and mfr and mfr.lower() != "generic":
            candidates.append(mfr)
            if brand and brand.lower() != "generic" and brand != mfr:
                candidates.append(brand)
        elif brand and brand.lower() != "generic":
            candidates.append(brand)
        candidates.append("Generic")

        for name in candidates:
            vendor_id = await self._vendor_id_for_name(name)
            if vendor_id is not None:
                return vendor_id, name
        return None, None


    async def _vendor_id_for_name(self, name):
        '''Find (case-insensitive) or create a Spoolman vendor by name. Returns id or None.'''
        base = self.spoolman.spoolman_url
        resp = await self.http_client.get(url=f"{base}/v1/vendor?{urllib.parse.urlencode({'name': name})}")
        if not resp.has_error():
            items = resp.json()
            if not isinstance(items, list):
                items = items.get("items", []) if isinstance(items, dict) else []
            for v in items:
                if str(v.get("name", "")).lower() == name.lower():
                    return int(v["id"])
        resp = await self.http_client.post(url=f"{base}/v1/vendor", body={"name": name})
        if resp.has_error():
            logging.warning(f"NFC: vendor create failed for {name!r}: {self.spoolman._get_response_error(resp)}")
            return None
        created = resp.json()
        if isinstance(created, dict) and created.get("id") is not None:
            return int(created["id"])
        return None


    async def _find_or_create_filament(self, metadata, color_hex, density,
                                       diameter, weight, vendor_id, vendor_name, db_entry,
                                       db_temps_win=False) -> int | None:
        '''
        Find an existing filament (by SpoolmanDB external_id, then material + vendor
        with colour preference) or create one from tag + SpoolmanDB metadata.
        'db_entry' is the matching SpoolmanDB entry (Bambu or any brand), or None;
        db_temps_win makes its temperatures replace the tag's instead of filling gaps.
        Returns filament_id, or None on failure.
        '''
        base = self.spoolman.spoolman_url
        material = str(metadata.get("material") or "").strip()
        material_id = str(metadata.get("material_id") or "").strip() or None
        if material_id is None and db_entry is not None:
            # The SpoolmanDB id, as Spoolman stores it when a filament is imported from it
            material_id = str(db_entry.get("id") or "").strip() or None

        # --- Search by Bambu SKU (external_id) first ---
        if material_id:
            resp = await self.http_client.get(
                url=f"{base}/v1/filament?{urllib.parse.urlencode({'external_id': material_id})}")
            if not resp.has_error():
                items = resp.json()
                if isinstance(items, list) and items:
                    return int(items[0]["id"])

        # --- Search by material (+ vendor), preferring a colour match ---
        params = {"material": material}
        if vendor_id is not None and vendor_name:
            params["vendor_name"] = vendor_name
        resp = await self.http_client.get(url=f"{base}/v1/filament?{urllib.parse.urlencode(params)}")
        if resp.has_error():
            logging.warning(f"NFC: filament search failed: {self.spoolman._get_response_error(resp)}")
            return None
        items = resp.json()
        if isinstance(items, list) and items:
            if not color_hex:
                return int(items[0]["id"])
            for f in items:
                if str(f.get("color_hex") or "").upper() == color_hex:
                    return int(f["id"])
            # The tag carries a color that none of the existing filaments of this
            # material (+ vendor) has. Fall through and create a filament for it
            # instead of attaching the spool to an unrelated color.

        # --- Create: tag data first, filling gaps from SpoolmanDB (Bambu) ---
        # Vendor is stored separately (vendor_id), so keep it OUT of the filament
        # name - this keeps a spool-resolved gate's name consistent with the
        # metadata-only gate-map path (which also stores vendor separately).
        db_name = str(db_entry.get("name") or "").strip() if db_entry else ""
        name = db_name or str(metadata.get("material_detail") or material).strip().replace("_", " ")

        body = {
            "name": name,
            "material": material,
            "density": float(density),
            "diameter": float(diameter),
            "weight": float(weight),
        }
        if color_hex:
            body["color_hex"] = color_hex
        if vendor_id is not None:
            body["vendor_id"] = vendor_id
        if material_id:
            body["external_id"] = material_id

        # Temperatures: tag data first, then SpoolmanDB (Bambu). Spoolman treats
        # settings_extruder_temp as a recommended default, so use the median of
        # the min/max range when both are known (safer than running at the
        # ceiling), falling back to whichever bound is available. The max is kept
        # separately in settings_extruder_temp_max.
        min_temp = metadata.get("min_temp")
        max_temp = metadata.get("max_temp")
        bed_temp = metadata.get("bed_temp")
        if db_temps_win:
            # One manufacturer's value: it replaces the tag's range
            db_temp = self._to_int_safe(db_entry.get("extruder_temp"))
            if db_temp is not None:
                min_temp = max_temp = db_temp
            db_bed = self._to_int_safe(db_entry.get("bed_temp"))
            if db_bed is not None:
                bed_temp = db_bed
        elif db_entry is not None:
            if min_temp is None:
                min_temp = db_entry.get("extruder_temp")
            if max_temp is None:
                max_temp = db_entry.get("extruder_temp_max")
            if bed_temp is None:
                bed_temp = db_entry.get("bed_temp")
        ext_min = self._to_int_safe(min_temp)
        ext_max = self._to_int_safe(max_temp)
        bed     = self._to_int_safe(bed_temp)
        if ext_min is not None and ext_max is not None:
            body["settings_extruder_temp"] = round((ext_min + ext_max) / 2)
        elif ext_max is not None:
            body["settings_extruder_temp"] = ext_max
        elif ext_min is not None:
            body["settings_extruder_temp"] = ext_min
        if ext_max is not None:
            body["settings_extruder_temp_max"] = ext_max
        if bed is not None:
            body["settings_bed_temp"] = bed

        logging.info(f"NFC: creating Spoolman filament: {json.dumps(body, default=str)}")
        resp = await self.http_client.post(url=f"{base}/v1/filament", body=body)
        if resp.has_error():
            logging.warning(f"NFC: filament create failed: {self.spoolman._get_response_error(resp)}")
            return None
        created = resp.json()
        if not isinstance(created, dict) or created.get("id") is None:
            logging.warning(f"NFC: filament create returned unexpected response: {created!r}")
            return None
        return int(created["id"])


    async def _create_spool(self, filament_id, metadata, uid_norm, weight, db_entry, require_link=False) -> int | None:
        '''
        Create a Spoolman spool for filament_id, writing the RFID UID into the
        '{MMU_RFID_FIELD}' extra field inline (so no follow-up PATCH is needed -
        the field already exists, created during _init_spoolman). Returns the new
        spool_id, or None on failure. With require_link a failed native tag link
        deletes the new spool and fails, so the caller can restore the tag.
        '''
        base = self.spoolman.spoolman_url

        spool_weight = metadata.get("spool_weight_g")
        if spool_weight is None and db_entry is not None:
            spool_weight = db_entry.get("spool_weight")
        tray_uid = self._valid_tray_uid(metadata.get("tray_uid"))

        # A freshly registered tag is assumed to be a full spool: remaining_weight
        # equals the filament's net weight (initial_weight is left for Spoolman to infer).
        body = {
            "filament_id": int(filament_id),
            "remaining_weight": float(weight),
        }
        if self._use_extra_uids:
            body["extra"] = {MMU_RFID_FIELD: json.dumps(uid_norm)}
        sw = self._to_float(spool_weight, None)
        if sw is not None:
            body["spool_weight"] = sw
        if tray_uid:
            body["lot_nr"] = tray_uid

        logging.info(f"NFC: creating Spoolman spool: {json.dumps(body, default=str)}")
        resp = await self.http_client.post(url=f"{base}/v1/spool", body=body)
        if resp.has_error():
            logging.warning(f"NFC: spool create failed: {self.spoolman._get_response_error(resp)}")
            return None
        created = resp.json()
        if not isinstance(created, dict) or created.get("id") is None:
            logging.warning(f"NFC: spool create returned unexpected response: {created!r}")
            return None
        spool_id = int(created["id"])
        if self.spoolman_has_tags:
            # Not fatal - the tag can be linked again later
            ok, conflict = await self._link_native_tag(spool_id, uid_norm, metadata.get("tag_format"))
            if not ok and require_link:
                logging.error(f"NFC: native tag link for {uid_norm} failed - removing new spool {spool_id}")
                await self.http_client.request(method="DELETE", url=f"{base}/v1/spool/{spool_id}", body=None)
                return None
            if not ok:
                logging.warning(f"NFC: spool {spool_id} created but native tag link for {uid_norm} failed: {conflict}")
        return spool_id


    def _cache_insert_spool(self, spool_info) -> int:
        '''
        Insert/refresh a single spool in the location + UID caches without a full
        rebuild. Mirrors the per-spool logic in _build_spool_location_cache so a
        freshly auto-created spool resolves on the very next scan.
        '''
        spool_id = spool_info['id']
        extra = spool_info.get('extra') or {}
        printer_name = json.loads(extra.get(MMU_NAME_FIELD, "\"\"")).strip('"')
        mmu_gate = int(extra.get(MMU_GATE_FIELD, -1))
        filament_attr = self._get_filament_attr(spool_info)
        self.spool_location[spool_id] = (printer_name, mmu_gate, filament_attr)
        self.spool_records[spool_id] = spool_info
        for uid in self._parse_uid_list(filament_attr['rfids']):
            self.uid_to_spool_id[uid] = spool_id
        self.native_uids.update(self._get_native_uid_list(spool_info))
        return spool_id


    async def _fetch_spoolmandb_materials(self) -> dict:
        '''
        Fetch + cache the SpoolmanDB materials.json density table
        ({material_lower: density}). Returns {} on failure (cached so it isn't
        retried on every scan); callers then fall back to DENSITY_FALLBACK.
        '''
        if self._spoolmandb_materials is not None:
            return self._spoolmandb_materials
        result = {}
        try:
            resp = await self.http_client.get(url=SPOOLMANDB_MATERIALS_URL)
            if resp.has_error():
                raise RuntimeError(f"HTTP {resp.status_code}")
            raw = resp.json()
            if isinstance(raw, list):
                for entry in raw:
                    name = str(entry.get("name") or "").strip().lower()
                    density = entry.get("density")
                    if name and density is not None:
                        try:
                            result[name] = float(density)
                        except (TypeError, ValueError):
                            pass
            elif isinstance(raw, dict):
                for name, entry in raw.items():
                    density = entry.get("density") if isinstance(entry, dict) else entry
                    if density is not None:
                        try:
                            result[str(name).lower()] = float(density)
                        except (TypeError, ValueError):
                            pass
            logging.info(f"NFC: SpoolmanDB materials loaded ({len(result)} entries)")
        except Exception as e:
            logging.info(f"NFC: SpoolmanDB materials fetch failed ({e}); using fallback densities")
        self._spoolmandb_materials = result
        return result


    async def _fetch_spoolmandb_filaments(self) -> list:
        '''
        Fetch + cache Spoolman's copy of SpoolmanDB (every manufacturer's filaments),
        from the Spoolman server rather than the internet. Returns [] on failure or an
        empty list; only a non-empty list is cached, so a later scan retries.
        '''
        if self._spoolmandb_filaments:
            return self._spoolmandb_filaments
        filaments = []
        try:
            resp = await self.http_client.get(url=f"{self.spoolman.spoolman_url}/v1/external/filament")
            if resp.has_error():
                raise RuntimeError(f"HTTP {resp.status_code}")
            raw = resp.json()
            if isinstance(raw, list):
                filaments = [f for f in raw if isinstance(f, dict)]
            logging.info(f"NFC: SpoolmanDB filaments loaded from Spoolman ({len(filaments)} entries)")
        except Exception as e:
            logging.info(f"NFC: SpoolmanDB filaments fetch failed ({e}); tag data only")
        self._spoolmandb_filaments = filaments or None
        return filaments


    @staticmethod
    def _brand_key(name):
        '''Brand as compared with SpoolmanDB manufacturers: case and punctuation ignored.'''
        return re.sub(r'[^0-9a-z]', '', str(name or '').lower())


    @staticmethod
    def _color_distance(hex_a, hex_b):
        '''RGB distance between two 6-digit hex colours, None if either is unusable.'''
        try:
            a = [int(hex_a[i:i + 2], 16) for i in (0, 2, 4)]
            b = [int(hex_b[i:i + 2], 16) for i in (0, 2, 4)]
        except (TypeError, ValueError, IndexError):
            return None
        return sum((x - y) ** 2 for x, y in zip(a, b)) ** 0.5


    async def _match_spoolmandb_filament(self, brand, material, color_hex, metadata):
        '''
        The SpoolmanDB entry for a tag of any brand: same manufacturer and material, and
        the closest colour within SPOOLMANDB_COLOR_DISTANCE (an app's colour picker rarely
        gives the exact hex). Among equally close entries, the one whose name shares the
        most words with the tag's material detail wins. Returns the entry or None.
        '''
        brand_key = self._brand_key(brand)
        if not brand_key or brand_key == "generic" or not color_hex:
            return None
        material_lower = material.lower().strip()
        detail_words = set(re.findall(r'[0-9a-z]+', str(metadata.get("material_detail") or "").lower()))
        best = None
        for entry in await self._fetch_spoolmandb_filaments():
            if self._brand_key(entry.get("manufacturer")) != brand_key:
                continue
            if str(entry.get("material") or "").lower().strip() != material_lower:
                continue
            hexes = [entry.get("color_hex")] + list(entry.get("color_hexes") or [])
            distances = [d for d in (self._color_distance(color_hex, str(h or "").lstrip("#").upper())
                                     for h in hexes) if d is not None]
            if not distances or min(distances) > SPOOLMANDB_COLOR_DISTANCE:
                continue
            words = set(re.findall(r'[0-9a-z]+', str(entry.get("name") or "").lower()))
            rank = (min(distances), -len(detail_words & words))
            if best is None or rank < best[0]:
                best = (rank, entry)
        if best is None:
            logging.info(f"NFC: no SpoolmanDB filament for {brand!r} {material!r} #{color_hex}")
            return None
        logging.info(f"NFC: SpoolmanDB match {best[1].get('id')!r} for {brand!r} {material!r} "
                     f"#{color_hex} (colour distance {best[0][0]:.0f})")
        return best[1]


    async def _fetch_spoolmandb_bambu(self) -> list:
        '''
        Fetch + cache the SpoolmanDB Bambu Lab filament list (bambulab.json) and
        the top-level manufacturer name (used for vendor normalization). Returns
        [] on failure (cached so it isn't retried on every scan).
        '''
        if self._spoolmandb_bambu is not None:
            return self._spoolmandb_bambu
        filaments = []
        self._spoolmandb_bambu_mfr = None
        try:
            resp = await self.http_client.get(url=SPOOLMANDB_BAMBU_URL)
            if resp.has_error():
                raise RuntimeError(f"HTTP {resp.status_code}")
            raw = resp.json()
            if isinstance(raw, dict):
                filaments = raw.get("filaments") or []
                mfr = str(raw.get("manufacturer") or "").strip()
                if mfr:
                    self._spoolmandb_bambu_mfr = mfr
            elif isinstance(raw, list):
                filaments = raw
            if not isinstance(filaments, list):
                filaments = []
            logging.info(f"NFC: SpoolmanDB Bambu filaments loaded ({len(filaments)} entries, "
                         f"manufacturer={self._spoolmandb_bambu_mfr!r})")
        except Exception as e:
            logging.info(f"NFC: SpoolmanDB Bambu fetch failed ({e}); falling back to materials lookup")
            filaments = []
            self._spoolmandb_bambu_mfr = None
        self._spoolmandb_bambu = filaments
        return filaments


    @staticmethod
    def _to_int_safe(val):
        '''Coerce to int, or None on failure/None.'''
        if val is None:
            return None
        try:
            return int(val)
        except (TypeError, ValueError):
            return None


    @staticmethod
    def _to_float(val, default):
        '''Coerce to float, or return default on failure/None.'''
        if val is None:
            return default
        try:
            return float(val)
        except (TypeError, ValueError):
            return default


    @staticmethod
    def _valid_tray_uid(raw):
        '''
        Return an uppercase even-length hex string (a spool lot_nr), or None.
        Guards against sending a malformed value Spoolman would reject with 422.
        '''
        if not raw:
            return None
        if isinstance(raw, (bytes, bytearray)):
            return raw.hex().upper()
        s = str(raw).strip()
        if re.fullmatch(r"[0-9A-Fa-f]+", s) and len(s) % 2 == 0:
            return s.upper()
        return None


    async def _set_native_uids(self, spool_id, native_uids, final_uids, silent=False) -> bool:
        '''
        Make the spool's native tags exactly final_uids. A tag on another spool is
        moved here; one on a filament is refused
        '''
        for uid in [u for u in native_uids if u not in final_uids]:
            if not await self._unlink_native_tag(spool_id, uid):
                await self._log_n_send(f"NFC: failed to unlink tag {uid} from spool {spool_id}. See moonraker.log for details.", error=True, silent=silent)
                return False
        for uid in [u for u in final_uids if u not in native_uids]:
            ok, conflict = await self._link_native_tag(spool_id, uid)
            if not ok and conflict is not None and conflict.get('spool_id') is not None:
                other_spool_id = conflict['spool_id']
                await self._log_n_send(f"NFC: tag {uid} was linked to spool {other_spool_id} - moving it to spool {spool_id}", silent=silent)
                if await self._unlink_native_tag(other_spool_id, uid):
                    ok, conflict = await self._link_native_tag(spool_id, uid)
            if not ok:
                if conflict is not None and conflict.get('filament_id') is not None:
                    reason = (f"it identifies filament {conflict['filament_id']} in Spoolman - "
                              f"unlink it from the filament first if it belongs to this spool")
                elif conflict is not None:
                    reason = conflict.get('message', 'it is linked elsewhere')
                else:
                    reason = "see moonraker.log for details"
                await self._log_n_send(f"NFC: can't link tag {uid} to spool {spool_id}: {reason}", error=True, silent=silent)
                return False
        return True


    async def set_spool_uid(self, spool_id=None, uid=None, append=False, silent=False, gate=None) -> bool:
        '''
        Write NFC/RFID tag UID(s) onto a spool record in Spoolman, so future
        scans of those tags resolve to this spool_id. 'uid' may be blank, a
        single UID or a comma-separated list.

        append=False (default): replace whatever UID(s) are currently
        registered with the ones supplied. A blank 'uid' clears the field
        entirely - this is the supported way to unregister all tags from a
        spool.

        append=True: add the supplied UID(s) to whatever is already
        registered (deduped), rather than replacing it - e.g. registering a
        second physical tag stuck on the other side of the same spool. The
        current value is re-fetched from Spoolman rather than trusted from
        the local cache, to avoid acting on a stale read.

        gate: if given, confirms the write back to Happy Hare on success via
        '_send_gate_spoolid' so the local gate map is only updated once this
        write has actually succeeded - never optimistically.
        '''
        if not await self._check_init_spoolman(): return False
        async with self.cache_lock:
            if spool_id is None:
                await self._log_n_send(f"NFC: cannot register tag - spool_id={spool_id} uid={uid}", error=True, silent=silent)
                return False

            new_uids = self._parse_uid_list(uid)
            if str(uid or '').strip() and not new_uids:
                await self._log_n_send(f"NFC: invalid tag UID(s) {uid}", error=True, silent=silent)
                return False
            if append and not new_uids:
                await self._log_n_send("NFC: APPEND=1 needs a tag UID to add", error=True, silent=silent)
                return False

            # Native mode needs the live record to know what to unlink
            native_uids = []
            if append or self.spoolman_has_tags:
                spool_info = await self._fetch_spool_info(spool_id)
                if spool_info is None:
                    await self._log_n_send(f"NFC: SpoolId {spool_id} not found", error=True, silent=silent)
                    return False
                native_uids = self._get_native_uid_list(spool_info)
                existing_uids = self._get_spool_uid_list(spool_info)
            if append:
                final_uids = existing_uids + [u for u in new_uids if u not in existing_uids]
            else:
                final_uids = new_uids

            if self.spoolman_has_tags:
                if not await self._set_native_uids(spool_id, native_uids, final_uids, silent=silent):
                    return False
                self.native_uids.difference_update(native_uids)
                self.native_uids.update(final_uids)

            # A UID that's already claimed by a different spool is silently moved
            # over - make that visible, and strip it from the OTHER spool's own
            # record too, so it doesn't reappear there on the next full cache
            # rebuild (best-effort: a failure here doesn't abort this write).
            for u in new_uids:
                other_spool_id = self.uid_to_spool_id.get(u)
                if other_spool_id is None or other_spool_id == spool_id:
                    continue
                if not self.spoolman_has_tags: # Native path already logged it
                    await self._log_n_send(f"NFC: tag {u} was registered to spool {other_spool_id} - moving it to spool {spool_id}", silent=silent)
                other_info = await self._fetch_spool_info(other_spool_id)
                if other_info is None:
                    continue
                if self._use_extra_uids:
                    other_uids = [x for x in self._get_uid_list_from_extra(other_info.get('extra')) if x != u]
                    if not await self._write_extra_uids(other_spool_id, other_uids):
                        logging.warning(f"NFC: failed to strip moved tag {u} from its previous spool {other_spool_id}")
                        continue
                if other_spool_id in self.spool_location:
                    printer, other_gate, filament_attr = self.spool_location[other_spool_id]
                    filament_attr['rfids'] = ','.join([x for x in self._get_spool_uid_list(other_info) if x != u])
                    self.spool_location[other_spool_id] = (printer, other_gate, filament_attr)

            if self._use_extra_uids:
                data = {'extra': {MMU_RFID_FIELD: json.dumps(','.join(final_uids))}}
                response = await self.http_client.request(
                    method="PATCH",
                    url=f"{self.spoolman.spoolman_url}/v1/spool/{spool_id}",
                    body=data
                )
                if self.spoolman_has_tags:
                    # Native links succeeded; the extra field is only a mirror
                    if response.has_error():
                        logging.warning(f"NFC: tags linked natively on spool {spool_id} but mirroring to the "
                                        f"'{MMU_RFID_FIELD}' extra field failed: {self.spoolman._get_response_error(response)}")
                elif response.status_code == 404:
                    logging.error(f"'{self.spoolman.spoolman_url}/v1/spool/{spool_id}' not found")
                    await self._log_n_send(f"NFC: SpoolId {spool_id} not found", error=True, silent=silent)
                    return False
                elif response.has_error():
                    err_msg = self.spoolman._get_response_error(response)
                    logging.error(f"Attempt to register tag failed: {err_msg}")
                    await self._log_n_send(f"NFC: Failed to register tag(s) {','.join(new_uids)} on spool {spool_id}. See moonraker.log for details.", error=True, silent=silent)
                    return False

            # Update caches to reflect the new UID association
            self.uid_to_spool_id = {u: sid for u, sid in self.uid_to_spool_id.items() if sid != spool_id}
            for u in final_uids:
                self.uid_to_spool_id[u] = spool_id
            for u in new_uids:
                self.uid_miss_cache.pop(u, None) # This tag is now known
            if spool_id in self.spool_location:
                printer, cached_gate, filament_attr = self.spool_location[spool_id]
                filament_attr['rfids'] = ','.join(final_uids)
                self.spool_location[spool_id] = (printer, cached_gate, filament_attr)

            if not final_uids:
                await self._log_n_send(f"NFC: cleared all registered tags for spool {spool_id} in Spoolman db", silent=silent)
            else:
                verb = "appended to" if append else "registered against"
                await self._log_n_send(f"NFC: tag(s) {','.join(new_uids)} {verb} spool {spool_id} in Spoolman db", silent=silent)

            if gate is not None:
                await self._send_gate_spoolid(gate, spool_id)
            return True


    async def display_spool_info(self, spool_id: int | None = None):
        '''
        Gets info for active spool id and sends it to the klipper console. Does not require Spoolman db extension
        '''
        async with self.cache_lock:
            active = "Spool"

            if not spool_id:
                logging.info("Fetching active spool")
                spool_id = await self.spoolman.database.get_item(DB_NAMESPACE, ACTIVE_SPOOL_KEY, None)
                active = "Active spool"

            if not spool_id:
                msg = "No active spool set and no spool id supplied"
                await self._log_n_send(msg, error=True)
                return False

            spool_info = await self._fetch_spool_info(spool_id)
            if not spool_info:
                msg = f"Spool id {spool_id} not found"
                await self._log_n_send(msg, error=True)
                return False

            material = spool_info.get('material', "n/a")
            used_weight = int(spool_info.get('used_weight', -1))
            f_used_weight = f"{used_weight} g" if used_weight >= 0 else "n/a"
            remaining_weight = int(spool_info.get('remaining_weight', -1))
            f_remaining_weight = f"{remaining_weight} g" if remaining_weight >= 0 else "n/a"
            msg = f"{active} is: {spool_info['filament']['name']} (id: {spool_info['id']})\n"
            msg += f"  - Material: {material}\n"
            msg += f"  - Used: {f_used_weight}\n"
            msg += f"  - Remaining: {f_remaining_weight}\n"

            # Check if spool_id is assigned
            spool = next((gate for sid, (printer, gate, _) in self.spool_location.items() if spool_id == sid and self.printer_hostname == printer), None)
            if spool is not None:
                msg += f"  - Gate: {spool}"
            else:
                msg += f"Spool id {spool_id} is not assigned to this printer!\n"
                msg += f"Run: MMU_SPOOLMAN SPOOLID={spool_id} GATE=.. to add"
            await self._log_n_send(msg)
            return True


    async def display_spool_location(self, printer=None):
        '''
        Builds a sorted table of gate to spool association for the specified printer and sends to klipper console
        '''
        if not await self._check_init_spoolman(): return
        async with self.cache_lock:
            await self._initialize_mmu()
            printer_name = printer or self.printer_hostname
            filtered = sorted(((spool_id, gate) for spool_id, (printer, gate, _) in self.spool_location.items() if printer == printer_name), key=lambda x: x[1])
            if filtered:
                msg = f"Spoolman gate assignment for printer: {printer_name}\n"
                msg += "Gate | SpoolId\n"
                msg += "-----+--------\n"
                if self.nb_gates:
                    for mmu_gate in range(self.nb_gates):
                        sids = [spool_id for (spool_id, gate) in filtered if gate == mmu_gate]
                        sids_str = ",".join(map(str, sids))
                        warning = " Error: Can only have a single spool assigned" if len(sids) > 1 else ""
                        msg += f"{mmu_gate:<5}| {sids_str}{warning}\n"
                else:
                    # If not initialize_mmu() we will get here
                    for spool_id, gate in filtered:
                        msg += f"{gate:<5}| {spool_id}\n"
                    msg += "Run: MMU_SPOOLMAN REFRESH=1 to reset number of MMU gates"
            else:
                msg = f"No gates assigned for printer: {printer_name}"
            await self._log_n_send(msg)


    async def td1_request(self, request_id: int, serial: str = "",
                          reset: bool = False) -> None:
        '''
        Replies to the mmu/td1 webhook endpoint, never the G-code queue: Happy Hare needs
        the result during a command already running, so a queued reply would deadlock
        behind it. klippy_apis._send_klippy_request() is private because Moonraker offers
        no public equivalent for a custom endpoint; switch if one appears.

        Needs machine.td1.data / machine.td1.reboot and the internal API transport. Any
        of that missing comes back as an error string rather than raising, so Happy Hare
        sees "bridge unavailable" instead of the component failing to load.
        request_id: Klipper transaction id; serial/reset: reboot one device and await it
        '''
        devices = {}
        error = None
        try:
            transport = self.server.lookup_component("internal_transport")
            if reset:
                response = await asyncio.wait_for(
                    transport.call_method("machine.td1.reboot", {"serial": serial}), 5.)
                if response.get("status") != "ok":
                    raise ValueError("TD-1 reboot rejected")
                deadline = time.monotonic() + 25.
                while True:
                    await asyncio.sleep(.5)
                    response = await asyncio.wait_for(
                        transport.call_method("machine.td1.data"), 5.)
                    devices = response.get("devices", {})
                    if serial in devices and not devices[serial].get("error"):
                        break
                    if time.monotonic() >= deadline:
                        raise ValueError("TD-1 reboot recovery timed out")
            else:
                response = await asyncio.wait_for(
                    transport.call_method("machine.td1.data"), 5.)
                devices = response.get("devices", {})
        except asyncio.TimeoutError:
            error = "TD-1 request timed out"
        except (ValueError, KeyError, AttributeError, TypeError) as exc:
            # Missing component or endpoint, or a malformed response - "no usable bridge"
            error = str(exc) or type(exc).__name__
        except Exception as exc:
            logging.exception("MMU: unexpected TD-1 bridge failure")
            error = str(exc) or type(exc).__name__
        try:
            await self.klippy_apis._send_klippy_request(
                "mmu/td1", {"request_id": request_id, "devices": devices, "error": error})
        except Exception:
            # Klipper went away. Happy Hare's own deadline covers the silence
            logging.exception("MMU: could not deliver TD-1 response %s" % request_id)

    async def push_lane_data(self, gate_ids):
        '''
        Pushes lane data to Moonraker database for slicer integration (OrcaSlicer)
        gate_ids: list of tuples [(gate, spool_id), ...]
        '''
        try:
            from datetime import datetime, timezone

            # Get MMU state from Klipper
            mmu_state = await self.klippy_apis.query_objects({"mmu": None})
            mmu = mmu_state.get('mmu', {})

            gate_material = mmu.get('gate_material', [])
            gate_vendor = mmu.get('gate_vendor', [])
            gate_color = mmu.get('gate_color', [])
            gate_td = mmu.get('gate_td', [])
            gate_temperature = mmu.get('gate_temperature', [])
            gate_status = mmu.get('gate_status', [])
            gate_filament_name = mmu.get('gate_filament_name', [])

            # Build batch of lane data
            batch_data = {}

            for gate, spool_id in gate_ids:
                if gate < 0:
                    continue

                # Lane uses same 0-based numbering as gate
                lane = gate
                lane_key = f"lane{lane}"

                # A gate can have valid local filament metadata without a Spoolman spool
                gate_status_val = gate_status[gate] if gate < len(gate_status) else -1
                gate_material_val = gate_material[gate] if gate < len(gate_material) else ''
                # An unknown gate still holds the filament the gate map records for it
                is_empty = gate_status_val == 0 or (gate_status_val == -1 and spool_id <= 0 and not gate_material_val)

                if is_empty:
                    # Empty gate format
                    lane_data = {
                        "vendor_name": None,
                        "name": None,
                        "color": None,
                        "material": None,
                        "bed_temp": None,
                        "nozzle_temp": None,
                        "scan_time": None,
                        "td": None,
                        "lane": str(lane),
                        "spool_id": None,
                        "filament_id": None
                    }
                else:
                    spool_attrs = self.spool_location.get(spool_id, ('', -1, {}))[2] if spool_id in self.spool_location else {}
                    # Populated gate format
                    lane_data = {
                        "vendor_name": (gate_vendor[gate] if gate < len(gate_vendor) else None) or spool_attrs.get('vendor', None) or None,
                        "name": (gate_filament_name[gate] if gate < len(gate_filament_name) else None) or spool_attrs.get('name', None) or None,
                        "color": gate_color[gate] if gate < len(gate_color) else None,
                        "td": gate_td[gate] if gate < len(gate_td) else None,
                        "material": gate_material[gate] if gate < len(gate_material) else None,
                        "bed_temp": spool_attrs.get('bed_temp', None) or None,
                        "nozzle_temp": gate_temperature[gate] if gate < len(gate_temperature) else 200,
                        "scan_time": None, # Happy Hare does not record when a gate was measured
                        "lane": str(lane), # currently orca reads this as a string, but it is actually an int representing the gate number
                        "spool_id": spool_id if spool_id > 0 else None,
                        "filament_id": spool_attrs.get('slicer_filament_id') or spool_attrs.get('filament_id', None) or None
                    }

                batch_data[lane_key] = lane_data

            # Push all lane data in a single batch
            if batch_data:
                await self.database.insert_batch("lane_data", batch_data)

        except Exception as e:
            logging.error(f"Error pushing lane data: {e}")


    async def cleanup_lane_data(self, num_gates):
        '''
        Removes lane data for gates that no longer exist (e.g., if MMU size was reduced)
        num_gates: current number of gates in the MMU
        '''
        try:
            # Get all items in the lane_data namespace
            lane_items = await self.database.get_item("lane_data", None, {})

            # Delete lanes beyond the current num_gates (0-based: valid lanes are 0 to num_gates-1)
            keys_to_delete = []
            for lane_key, lane_value in lane_items.items():
                # Extract lane number from the data object's lane field
                if isinstance(lane_value, dict):
                    lane_str = lane_value.get('lane', '')
                    try:
                        lane_num = int(lane_str)
                        # If lane number >= num_gates, it's out of bounds, mark for deletion
                        if lane_num >= num_gates:
                            keys_to_delete.append(lane_key)
                    except (ValueError, TypeError):
                        continue

            # Delete the old lanes
            await self.database.delete_batch("lane_data", keys_to_delete)
            logging.info(f"Removed old lane data: {keys_to_delete}")

        except Exception as e:
            logging.error(f"Error cleaning up lane data: {e}")



    # Switch out the metadata processor with this module which handles placeholders
    def setup_placeholder_processor(self, config):
        args = " -m" if config.getboolean("enable_file_preprocessor", True) else ""
        args += " -n" if config.getboolean("enable_toolchange_next_pos", True) else ""

        average_toolchange_time = config.getfloat("average_toolchange_time", 0.0)

        if average_toolchange_time > 0:
            args += f" -a {average_toolchange_time}"

        from .file_manager import file_manager
        file_manager.METADATA_SCRIPT = os.path.abspath(__file__) + args


def load_component(config):
    return MmuServer(config)





# ══════════════════════════════════════════════════════════════════════════
# Gcode file Metadata parsing extension
#
# Beyond this point this module acts like an extended file_manager/metadata module
#
# ══════════════════════════════════════════════════════════════════════════

AUTHORZIED_SLICERS = ['PrusaSlicer', 'SuperSlicer', 'OrcaSlicer', 'BambuStudio']
SLICER_ALIASES = {'Creality_Print': 'OrcaSlicer'} # Orca forks that share Orca's comment keys

HAPPY_HARE_FINGERPRINT = "; processed by HappyHare"
MMU_REGEX = r"^" + HAPPY_HARE_FINGERPRINT
SLICER_REGEX = r"^;.*generated by ([a-z_]*) .*$|^; (BambuStudio) .*$"
ORCASLICER_VERSION_REGEX = r"^;\s*generated by OrcaSlicer\s+(\d+(?:\.\d+){0,3})"

TOOL_DISCOVERY_REGEX = r"((^MMU_CHANGE_TOOL(_STANDALONE)? .*?TOOL=)|(^T))(?P<tool>\d{1,2})"

METADATA_TOOL_DISCOVERY = "!referenced_tools!"
METADATA_TOTAL_TOOLCHANGES = "!total_toolchanges!"

METADATA_BEGIN_PURGING = "CP TOOLCHANGE WIPE"
METADATA_END_PURGING = "CP TOOLCHANGE END"

# PS/SS uses "extruder_colour", Orca uses "filament_colour" but extruder_colour can exist with empty or single color
COLORS_REGEX = {
    'PrusaSlicer' : r"^;\s*(?:extruder|filament)_colour\s*=\s*(#.*;*.*)$", #if extruder colour is not set, check filament colour
    'SuperSlicer' : r"^;\s*(?:extruder|filament)_colour\s*=\s*(#.*;*.*)$", #if extruder colour is not set, check filament colour
    'OrcaSlicer'  : r"^;\s*filament_colour\s*=\s*(#.*;*.*)$",
    'BambuStudio' : r"^;\s*filament_colour\s*=\s*(#.*;*.*)$",
}
METADATA_COLORS = "!colors!"

TEMPS_REGEX = r"^;\s*(nozzle_)?temperature\s*=\s*(.*)$" # Orca Slicer/Bambu Studio has the 'nozzle_' prefix, others might not
METADATA_TEMPS = "!temperatures!"

MATERIALS_REGEX = r"^;\s*filament_type\s*=\s*(.*)$"
METADATA_MATERIALS = "!materials!"

PURGE_VOLUMES_REGEX = r"^;\s*(flush_volumes_matrix|wiping_volumes_matrix)\s*=\s*(.*)$" # flush.. in Orca/Bambu, wiping... in PS
METADATA_PURGE_VOLUMES = "!purge_volumes!"

FLUSH_MULTIPLIER_REGEX = r"^;\s*flush_multiplier\s*=\s*(.*)$" #flush multiplier in Orca/Bambu. Used to multiply the values in the purge volumes to match the slicer UI settings

FILAMENT_NAMES_REGEX = r"^;\s*(filament_settings_id)\s*=\s*(.*)$"
METADATA_FILAMENT_NAMES = "!filament_names!"

# OrcaSlicer marks virtual (mixed) filament slots in the gcode header via a per-slot
# boolean mask. Mixed slots never appear as T-numbers in the body (they resolve to their
# physical components), but they DO inflate the per-slot metadata lists below, causing a
# false "too many extruders" error when the count exceeds the MMU's gate count.
FILAMENT_IS_MIXED_REGEX = r"^;\s*filament_is_mixed\s*=\s*(.*)$"

# Detection for next pos processing and slicer parameters
T_PATTERN  = r'^T(\d+)((?:\s+(?:SLICER_PURGE|SLICER_RETRACTION|SLICER_FW_RETRACTION)=[^\s;]+)*)\s*(?:;.*)?$'
G1_PATTERN = r'^G[01](?=.*\sX(-?[\d.]+))(?=.*\sY(-?[\d.]+)).*$'


def _parse_version_tuple(version_str: str, parts: int = 3):
    """Parse a version like '2.3.2-dev'/'2.3.2' into a comparable tuple (2, 3, 2).

    Only the numeric dot-separated prefix is considered; missing parts are padded with zeros.
    """
    if not version_str:
        return None
    m = re.match(r"^\s*(\d+(?:\.\d+)*)", version_str)
    if not m:
        return None
    nums = m.group(1).split(".")
    out = []
    for s in nums[:parts]:
        try:
            out.append(int(s))
        except ValueError:
            out.append(0)
    while len(out) < parts:
        out.append(0)
    return tuple(out)


def _format_volume(v: float) -> str:
    """Format a purge volume number without trailing .0, keeping up to 1 decimal place."""
    v = round(float(v), 1)
    s = f"{v:.1f}"
    return s.rstrip("0").rstrip(".")


def gcode_processed_already(file_path):
    """Expects first line of gcode to be the HAPPY_HARE_FINGERPRINT '; processed by HappyHare'"""

    mmu_regex = re.compile(MMU_REGEX, re.IGNORECASE)

    with open(file_path, 'r') as in_file:
        line = in_file.readline()
        return mmu_regex.match(line)


def parse_gcode_file(file_path):
    slicer_regex = re.compile(SLICER_REGEX, re.IGNORECASE)
    orca_version_regex = re.compile(ORCASLICER_VERSION_REGEX, re.IGNORECASE)
    has_tools_placeholder = has_total_toolchanges = has_colors_placeholder = has_temps_placeholder = has_materials_placeholder = has_purge_volumes_placeholder = filament_names_placeholder = False
    found_colors = found_temps = found_materials = found_purge_volumes = found_filament_names = found_flush_multiplier = False
    slicer = None
    orca_version = None

    tools_used = set()
    total_toolchanges = 0
    colors = []
    temps = []
    materials = []
    purge_volumes = []
    filament_names = []
    flush_multiplier = 1.0 # Initialize flush_multiplier to 1.0

    is_mixed_mask = []
    found_is_mixed = False
    is_mixed_regex = re.compile(FILAMENT_IS_MIXED_REGEX)

    with open(file_path, 'r') as in_file:
        for line in in_file:
            if not line.startswith(";"):
                continue

            # Discover slicer
            if not slicer:
                match = slicer_regex.match(line)
                if match:
                    slicer = match.group(1) or match.group(2)
                    slicer = SLICER_ALIASES.get(slicer, slicer)

            # Capture OrcaSlicer version (numeric prefix only, e.g. 2.3.2 from 2.3.2-dev)
            if orca_version is None:
                mver = orca_version_regex.match(line)
                if mver:
                    orca_version = _parse_version_tuple(mver.group(1))

    if slicer in AUTHORZIED_SLICERS:
        if isinstance(TOOL_DISCOVERY_REGEX, dict):
            tools_regex = re.compile(TOOL_DISCOVERY_REGEX[slicer], re.IGNORECASE)
        else:
            tools_regex = re.compile(TOOL_DISCOVERY_REGEX, re.IGNORECASE)
        if isinstance(COLORS_REGEX, dict):
            colors_regex = re.compile(COLORS_REGEX[slicer], re.IGNORECASE)
        else:
            colors_regex = re.compile(COLORS_REGEX, re.IGNORECASE)
        if isinstance(TEMPS_REGEX, dict):
            temps_regex = re.compile(TEMPS_REGEX[slicer], re.IGNORECASE)
        else:
            temps_regex = re.compile(TEMPS_REGEX, re.IGNORECASE)
        if isinstance(MATERIALS_REGEX, dict):
            materials_regex = re.compile(MATERIALS_REGEX[slicer], re.IGNORECASE)
        else:
            materials_regex = re.compile(MATERIALS_REGEX, re.IGNORECASE)
        if isinstance(PURGE_VOLUMES_REGEX, dict):
            purge_volumes_regex = re.compile(PURGE_VOLUMES_REGEX[slicer], re.IGNORECASE)
        else:
            purge_volumes_regex = re.compile(PURGE_VOLUMES_REGEX, re.IGNORECASE)
        if isinstance(FILAMENT_NAMES_REGEX, dict):
            filament_names_regex = re.compile(FILAMENT_NAMES_REGEX[slicer], re.IGNORECASE)
        else:
            filament_names_regex = re.compile(FILAMENT_NAMES_REGEX, re.IGNORECASE)

        if isinstance(FLUSH_MULTIPLIER_REGEX, dict):
            flush_multiplier_regex = re.compile(FLUSH_MULTIPLIER_REGEX[slicer], re.IGNORECASE)
        else:
            flush_multiplier_regex = re.compile(FLUSH_MULTIPLIER_REGEX, re.IGNORECASE)

        with open(file_path, 'r') as in_file:
            for line in in_file:
                # !referenced_tools! and !total_toolchanges! processing
                if not has_tools_placeholder and METADATA_TOOL_DISCOVERY in line:
                    has_tools_placeholder = True

                if not has_total_toolchanges and METADATA_TOTAL_TOOLCHANGES in line:
                    has_total_toolchanges = True

                match = tools_regex.match(line)
                if match:
                    tool = match.group("tool")
                    tools_used.add(int(tool))
                    total_toolchanges += 1

                # !colors! processing
                if not has_colors_placeholder and METADATA_COLORS in line:
                    has_colors_placeholder = True

                if not found_colors:
                    match = colors_regex.match(line)
                    if match:
                        colors_csv = [color.strip().lstrip('#') for color in match.group(1).split(';')]
                        if not colors:
                            colors.extend(colors_csv)
                        else:
                            colors = [n if o == '' else o for o,n in zip(colors,colors_csv)]
                        found_colors = all(len(c) > 0 for c in colors)

                # !temperatures! processing
                if not has_temps_placeholder and METADATA_TEMPS in line:
                    has_temps_placeholder = True

                if not found_temps:
                    match = temps_regex.match(line)
                    if match:
                        temps_csv = re.split(';|,', match.group(2).strip())
                        temps.extend(temps_csv)
                        found_temps = True

                # !materials! processing
                if not has_materials_placeholder and METADATA_MATERIALS in line:
                    has_materials_placeholder = True

                if not found_materials:
                    match = materials_regex.match(line)
                    if match:
                        materials_csv = match.group(1).strip().split(';')
                        materials.extend(materials_csv)
                        found_materials = True

                # flush_multiplier processing
                if not found_flush_multiplier:
                    match = flush_multiplier_regex.match(line)
                    if match:
                        try:
                            flush_multiplier = float(match.group(1).strip())
                        except ValueError:
                            flush_multiplier = 1.0  # Default to 1.0 if conversion fails
                        found_flush_multiplier = True

                # !purge_volumes! processing
                if not has_purge_volumes_placeholder and METADATA_PURGE_VOLUMES in line:
                    has_purge_volumes_placeholder = True

                if not found_purge_volumes:
                    match = purge_volumes_regex.match(line)
                    if match:
                        purge_volumes_csv = [v.strip() for v in match.group(2).strip().split(',')]
                        
                        # OrcaSlicer 2.3.2+ already bakes flush_multiplier into the flush_volumes_matrix.
                        # OrcaSlicer <=2.3.1 requires applying flush_multiplier here to match the UI.
                        apply_flush_multiplier = True
                        if slicer == "OrcaSlicer" and orca_version is not None and orca_version >= (2, 3, 2):
                            apply_flush_multiplier = False
                        
                        for volume_str in purge_volumes_csv:
                            # If we shouldn't apply multiplier, keep the raw value as-is (preserves integer formatting).
                            if not apply_flush_multiplier or flush_multiplier == 1.0:
                                purge_volumes.append(volume_str)
                                continue
                            try:
                                volume = float(volume_str)
                                multiplied_volume = volume * flush_multiplier
                                purge_volumes.append(_format_volume(multiplied_volume))
                            except ValueError:
                                # If conversion fails, keep the original value
                                purge_volumes.append(volume_str)
                        found_purge_volumes = True

                # !filament_names! processing
                if not filament_names_placeholder and METADATA_FILAMENT_NAMES in line:
                    filament_names_placeholder = True

                if not found_filament_names:
                    match = filament_names_regex.match(line)
                    if match:
                        filament_names_csv = [e.strip() for e in re.split(',|;', match.group(2).strip())]
                        filament_names.extend(filament_names_csv)
                        found_filament_names = True

                # !filament_is_mixed! processing (OrcaSlicer virtual-slot mask)
                if not found_is_mixed:
                    match = is_mixed_regex.match(line)
                    if match:
                        is_mixed_mask = [int(t.strip()) for t in match.group(1).split(",")]
                        found_is_mixed = True

    # Drop virtual (mixed) filament slots so per-tool metadata reflects only physical
    # tools. Mixed slots never appear as T-numbers in the body (they resolve to their
    # physical components), but they DO inflate the per-slot lists, making len(colors)
    # exceed the MMU gate count and trip MMU_START_SETUP's "too many extruders" check.
    if found_is_mixed and is_mixed_mask:
        n = len(is_mixed_mask)
        if n == len(colors):
            keep = [i for i, m in enumerate(is_mixed_mask) if not m]
            colors = [colors[i] for i in keep]
            if len(temps) == n:
                temps = [temps[i] for i in keep]
            if len(materials) == n:
                materials = [materials[i] for i in keep]
            if len(filament_names) == n:
                filament_names = [filament_names[i] for i in keep]

            # Rebuild the purge volumes list to drop the virtual slots, keeping its
            # shape consistent with the reduced tool count so MMU_SLICER_TOOL_MAP can
            # parse it (it accepts 1, N, 2N or N*N values).
            pv = purge_volumes
            if pv:
                n_pv = len(pv)
                if n_pv == 1:
                    pass  # single value; unchanged
                elif n_pv == n:
                    purge_volumes = [pv[i] for i in keep]
                elif n_pv == n * 2:
                    purge_volumes = [pv[i] for i in keep] + [pv[n + i] for i in keep]
                elif n_pv == n * n:
                    M = len(keep)
                    purge_volumes = [
                        pv[keep[y] + keep[x] * n]
                        for x in range(M) for y in range(M)
                    ]
                # Unknown shape: leave unchanged; MMU will report its own error.

    return (has_tools_placeholder or has_total_toolchanges or has_colors_placeholder or has_temps_placeholder or has_materials_placeholder or has_purge_volumes_placeholder or filament_names_placeholder,
            sorted(tools_used), total_toolchanges, colors, temps, materials, purge_volumes, filament_names, slicer)


def process_file(input_filename, output_filename, insert_nextpos, tools_used, total_toolchanges, colors, temps, materials, purge_volumes, filament_names):

    t_pattern = re.compile(T_PATTERN)
    g1_pattern = re.compile(G1_PATTERN)

    with open(input_filename, 'r') as infile, open(output_filename, 'w') as outfile:
        buffer = [] # Buffer lines between a "T" line and the next matching "G1" line
        tool = None # Store the tool number from a "T" line
        slicer_params = '' # Store slicer parameters from the "T" line
        outfile.write(f'{HAPPY_HARE_FINGERPRINT}\n')

        for line in infile:
            line = add_placeholder(line, tools_used, total_toolchanges, colors, temps, materials, purge_volumes, filament_names)
            if tool is not None:
                # Buffer subsequent lines after a "T" line until next "G1" x,y move line is found
                buffer.append(line)
                g1_match = g1_pattern.match(line)
                if g1_match:
                    # Now replace "T" line and write buffered lines, including the current "G1" line
                    if insert_nextpos:
                        x, y = g1_match.groups()
                        outfile.write(f'MMU_CHANGE_TOOL TOOL={tool}{slicer_params} NEXT_POS="{x},{y}" ; T{tool}\n')
                    else:
                        outfile.write(f'MMU_CHANGE_TOOL TOOL={tool}{slicer_params} ; T{tool}\n')

                    maybe_inject_average_toolchange_time(args, outfile)

                    for buffered_line in buffer:
                        outfile.write(buffered_line)
                    buffer.clear()
                    tool = None
                    slicer_params = ''
                continue

            t_match = t_pattern.match(line)
            if t_match:
                tool = t_match.group(1)
                slicer_params = t_match.group(2) if t_match.lastindex >= 2 else ''
            else:
                outfile.write(line)

        # If there is anything left in buffer it means there wasn't a final "G1" line
        if buffer:
            outfile.write(f"T{tool}\n")
            outfile.write(f'MMU_CHANGE_TOOL TOOL={tool}{slicer_params} ; T{tool}\n')

            maybe_inject_average_toolchange_time(args, outfile)

            for line in buffer:
                outfile.write(line)

        # Finally append "; referenced_tools =" as new metadata (why won't Prusa pick up my PR?)
        outfile.write("; referenced_tools = %s\n" % ",".join(map(str, tools_used)))

def maybe_inject_average_toolchange_time(args, outfile):
    """Injects average_toolchange_time into the G-Code if configured so klipper_estimator can account for the time it takes to change tools."""
    average_toolchange_time = getattr(args, 'average_toolchange_time', 0.0)

    if average_toolchange_time > 0:
        outfile.write(f"; ESTIMATOR_ADD_TIME {average_toolchange_time} Tool Change\n")

def add_placeholder(line, tools_used, total_toolchanges, colors, temps, materials, purge_volumes, filament_names):
    # Ignore comment lines to preserve slicer metadata comments
    if not line.startswith(";"):
        if METADATA_TOOL_DISCOVERY in line:
            if tools_used:
                line = line.replace(METADATA_TOOL_DISCOVERY, ",".join(map(str, tools_used)))
            else:
                line = line.replace(METADATA_TOOL_DISCOVERY, "0")
        if METADATA_TOTAL_TOOLCHANGES in line:
            line = line.replace(METADATA_TOTAL_TOOLCHANGES, str(total_toolchanges))
        if METADATA_COLORS in line:
            line = line.replace(METADATA_COLORS, ",".join(map(str, colors)))
        if METADATA_TEMPS in line:
            line = line.replace(METADATA_TEMPS, ",".join(map(str, temps)))
        if METADATA_MATERIALS in line:
            line = line.replace(METADATA_MATERIALS, ",".join(map(str, materials)))
        if METADATA_PURGE_VOLUMES in line:
            line = line.replace(METADATA_PURGE_VOLUMES, ",".join(map(str, purge_volumes)))
        if METADATA_FILAMENT_NAMES in line:
            line = line.replace(METADATA_FILAMENT_NAMES, ",".join(map(str, filament_names)))
    else:
        if METADATA_BEGIN_PURGING in line:
            line = line + "_MMU_STEP_SET_ACTION STATE=12\n"
        elif METADATA_END_PURGING in line:
            line = line + "_MMU_STEP_SET_ACTION RESTORE=1\n"
    return line


def main(path, filename, insert_placeholders=False, insert_nextpos=False):
    file_path = os.path.join(path, filename)
    if not os.path.isfile(file_path):
        metadata.logger.info(f"File Not Found: {file_path}")
        return
    try:
        metadata.logger.info(f"mmu_server: Pre-processing file: {file_path}")
        fname = os.path.basename(file_path)
        if fname.endswith(".gcode") and not gcode_processed_already(file_path):
            # Write next to the gcode and os.replace() it so an interrupted run (e.g. Moonraker's
            # metadata timeout) can't leave a truncated file. /tmp is often a different filesystem
            real_path = os.path.realpath(file_path)
            tmp_file = os.path.join(os.path.dirname(real_path), ".%s.mmu_tmp" % os.path.basename(real_path))
            try:
                if insert_placeholders:
                    start = time.time()
                    has_placeholder, tools_used, total_toolchanges, colors, temps, materials, purge_volumes, filament_names, slicer = parse_gcode_file(file_path)
                    metadata.logger.info("Reading placeholders took %.2fs. Detected gcode by slicer: %s" % (time.time() - start, slicer))
                else:
                    tools_used = total_toolchanges = colors = temps = materials = purge_volumes = filament_names = slicer = None
                    has_placeholder = False

                if (insert_nextpos and tools_used is not None and len(tools_used) > 0) or has_placeholder:
                    start = time.time()
                    msg = []
                    if has_placeholder:
                        msg.append("Writing MMU placeholders")
                    if insert_nextpos:
                        msg.append("Inserting next position to tool changes")
                    process_file(file_path, tmp_file, insert_nextpos, tools_used, total_toolchanges, colors, temps, materials, purge_volumes, filament_names)
                    metadata.logger.info("mmu_server: %s took %.2fs" % (",".join(msg), time.time() - start))

                    # Move temporary file back in place
                    if not filecmp.cmp(tmp_file, real_path):
                        os.replace(tmp_file, real_path)
                    else:
                        metadata.logger.info(f"Files are the same, skipping replacement of: {real_path} by {tmp_file}")
                else:
                    metadata.logger.info(f"No MMU metadata placeholders found in file: {file_path}")
            finally:
                if os.path.exists(tmp_file):
                    os.remove(tmp_file)

    except Exception:
        metadata.logger.info(traceback.format_exc())
        sys.exit(-1)


# When run separately this module wraps metadata to extend pre-processing functionality
if __name__ == "__main__":
    # Make it look like we are running in the file_manager directory
    directory = os.path.dirname(os.path.abspath(__file__))
    target_dir = directory + "/file_manager"
    os.chdir(target_dir)
    sys.path.insert(0, target_dir)

    import metadata
    metadata.logger.info("mmu_server: Running MMU enhanced version of metadata")

    # We need to re-parse arguments anyway, so this way, whilst relaxing need to copy code, isn't useful
    #runpy.run_module('metadata', run_name="__main__", alter_sys=True)

    # Parse start arguments (copied from metadata.py)
    parser = argparse.ArgumentParser(description="GCode Metadata Extraction Utility")
    parser.add_argument("-c", "--config", metavar='<config_file>', default=None, help="Optional json configuration file for metadata.py")
    parser.add_argument("-f", "--filename", metavar='<filename>', help="name gcode file to parse")
    parser.add_argument("-p", "--path", default=os.path.abspath(os.path.dirname(__file__)), metavar='<path>', help="optional absolute path for file")
    parser.add_argument("-u", "--ufp", metavar="<ufp file>", default=None, help="optional path of ufp file to extract")
    parser.add_argument("-o", "--check-objects", dest='check_objects', action='store_true', help="process gcode file for exclude object functionality")
    parser.add_argument("-m", "--placeholders", dest='placeholders', action='store_true', help="process happy hare mmu placeholders")
    parser.add_argument("-n", "--nextpos", dest='nextpos', action='store_true', help="add next position to tool change")
    parser.add_argument('-a', '--average_toolchange_time', type=float, default=0.0, help='Average tool change time for estimator')
    args = parser.parse_args()
    config: Dict[str, Any] = {}
    if args.config is None:
        if args.filename is None:
            metadata.logger.info(
                "The '--filename' (-f) option must be specified when "
                " --config is not set"
            )
            sys.exit(-1)
        config["filename"] = args.filename
        config["gcode_dir"] = args.path
        config["ufp_path"] = args.ufp
        config["check_objects"] = args.check_objects
    else:
        # Config file takes priority over command line options
        try:
            with open(args.config, "r") as f:
                config = (json.load(f))
        except Exception:
            metadata.logger.info(traceback.format_exc())
            sys.exit(-1)
        if config.get("filename") is None:
            metadata.logger.info("The 'filename' field must be present in the configuration")
            sys.exit(-1)
    if config.get("gcode_dir") is None:
        config["gcode_dir"] = os.path.abspath(os.path.dirname(__file__))
    enabled_msg = "enabled" if config["check_objects"] else "disabled"
    metadata.logger.info(f"Object Processing is {enabled_msg}")

    # Moonraker cancels with SIGTERM on timeout, exit normally so the temp file is removed
    signal.signal(signal.SIGTERM, lambda signum, frame: sys.exit(-1))

    # A .ufp upload only contains the gcode, so it must be extracted before pre-processing
    if config.get("ufp_path") is not None:
        metadata.extract_ufp(config["ufp_path"], os.path.join(config["gcode_dir"], config["filename"]))
        config["ufp_path"] = None

    # Parsing for mmu placeholders and next pos insertion. We do this first so we can add additional metadata
    main(config["gcode_dir"], config["filename"], args.placeholders, args.nextpos)

    # Original metadata parser
    metadata.main(config)
