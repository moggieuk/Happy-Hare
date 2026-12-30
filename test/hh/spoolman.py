# Happy Hare test harness - an in-memory Spoolman.
#
# Deliberately a working store rather than per-test HTTP mocks: auto-create then
# really creates a vendor/filament/spool, and the NEXT lookup of the same tag really
# resolves it. That round trip IS the logic under test - a mock returning a canned
# 200 would prove nothing about whether the UID actually got registered.
#
# Wire-format details that matter (getting these wrong makes HH silently see no data):
#   - `extra` values are JSON-ENCODED STRINGS, not raw values. HH does
#     json.loads(extra.get('printer_name', '""')) at mmu_server.py:437 and tolerates a
#     bare string for the RFID field (_get_uid_list_from_extra). The RFID field may hold
#     more than one UID, comma-separated (a spool can have a tag on each side) -
#     _parse_uid_list splits/normalizes/dedupes it; a single UID is just a one-element
#     case of the same format. `mmu_gate` is read with int() so it is stored as a plain
#     numeric string.
#   - a spool embeds its filament, which embeds its vendor:
#     spool['filament']['vendor']['name'] (_get_filament_attr, :404-415).
#   - UIDs are normalized uppercase with ':', '-' and ' ' stripped (_normalise_uid,
#     :376-385), so the store normalizes on write too.
#   - a spool is served as Spoolman serves it, which is more than is stored: `registered`,
#     `archived`, `used_weight` and the two lengths are always there, and a value that is not
#     set is left out rather than sent as null. Web UIs read these - a page works a spool's
#     percentage out from `initial_weight` or the filament's `weight`, and its progress from
#     `used_weight` - so a thinner record leaves them blank where a real Spoolman would not.
#
# This file may be distributed under the terms of the GNU GPLv3 license.

import json
import math
import re
import urllib.parse

# Spoolman `extra` field keys. These MUST match mmu_server.py:83-85
# (MMU_NAME_FIELD / MMU_GATE_FIELD / MMU_RFID_FIELD) - note the gate key is
# 'mmu_gate_map', not 'mmu_gate'. test_mmu_moonraker asserts they stay in step so a
# rename cannot silently make the store invisible to HH.
FIELD_PRINTER = 'printer_name'
FIELD_GATE = 'mmu_gate_map'
FIELD_RFID = 'rfid_tag'

SPOOLMAN_VERSION = '0.18.1'      # >= MIN_SM_VER (0,18,1) at mmu_server.py:86
TAG_API_VERSION = '0.27.0'       # First Spoolman release with native tag links

REGISTERED = '2026-01-01T00:00:00Z'     # When everything in the store was added: a fixed time, so output repeats
FILAMENT_DIAMETER = 1.75                # mm
FILAMENT_WEIGHT = 1000                  # g of filament on a full spool


def filament_length(weight, filament):
    """mm of filament in `weight` grams, as Spoolman derives a spool's lengths. None when it cannot be known."""
    density, diameter = filament.get('density'), filament.get('diameter')
    if weight is None or not density or not diameter:
        return None
    return weight / density / (math.pi * (diameter / 2.) ** 2) * 1000.

# The two hardcoded donkie.github.io SpoolmanDB URLs (mmu_server.py:95-96) have no
# config flag to disable them, so they MUST be intercepted or tests hit the real
# internet and become non-deterministic.
SPOOLMANDB_MATERIALS = [
    {'material': 'PLA', 'density': 1.24},
    {'material': 'PETG', 'density': 1.27},
    {'material': 'ABS', 'density': 1.04},
]
SPOOLMANDB_BAMBU = {
    'manufacturer': 'Bambu Lab',
    'filaments': [
        {'name': 'PLA Basic', 'material': 'PLA', 'density': 1.24,
         'extruder_temp': 220, 'bed_temp': 55,
         'colors': [{'name': 'Red', 'hex': 'FF0000'}]},
    ],
}


def normalise_uid(uid):
    uid = (str(uid).strip('"\'').upper()
           .replace(':', '').replace('-', '').replace(' ', ''))
    return uid if len(uid) % 2 == 0 and re.fullmatch(r'[0-9A-F]+', uid) else ''


def parse_uid_list(raw):
    """Split a (possibly comma-separated) UID value into normalized UIDs. Mirrors
    MmuServer._parse_uid_list (mmu_server.py) so the store's notion of 'the UIDs
    on a spool' matches what HH itself would parse from the same extra value."""
    if not raw:
        return []
    seen = []
    for part in str(raw).split(','):
        part = part.strip()
        if not part:
            continue
        norm = normalise_uid(part)
        if norm and norm not in seen:
            seen.append(norm)
    return seen


class Response:
    """Mimics Moonraker's HttpClient response object."""

    def __init__(self, status_code=200, payload=None, error=None):
        self.status_code = status_code
        self._payload = payload
        self.error = error

    def has_error(self):
        return self.status_code >= 400

    def json(self):
        return self._payload

    def __repr__(self):
        return 'Response(%d, %r)' % (self.status_code, self._payload)


class InMemorySpoolman:
    """
    A minimal but genuine Spoolman. Every mutation is recorded so a test can assert
    on what HH actually did, not merely that it got a 200.
    """

    def __init__(self, version=SPOOLMAN_VERSION):
        self.version = version
        self.vendors = {}
        self.filaments = {}
        self.spools = {}
        self.fields = {'spool': {}, 'filament': {}, 'vendor': {}}
        self._next_id = {'vendor': 1, 'filament': 1, 'spool': 1}
        # -- assertion surfaces / fault injection --------------------------
        self.requests = []          # [(method, url, body)] every call, in order
        self.fail_next = None       # set to a status code to fail the next request
        self.offline = False        # every request returns 503
        self.created_spools = []
        self.patched_spools = []
        # Spoolman's copy of SpoolmanDB (GET /v1/external/filament); None = endpoint missing
        self.external_filaments = None
        # Native tag links (>= 0.27 only): uid -> ('spool'|'filament', id)
        self.tag_links = {}
        self.tag_formats = {}
        self.scans = []             # bodies of POST /v1/tag/scan, in order
        self.events = []            # websocket change events a real Spoolman would broadcast
        self.tag_api = None         # None: follow version; True/False: force (dev builds, forks)

    @property
    def has_tag_api(self):
        if self.tag_api is not None:
            return self.tag_api
        try:
            return tuple(int(n) for n in self.version.split('.')) >= (0, 27, 0)
        except ValueError:
            return False

    # -- construction helpers used by tests ---------------------------------
    def add_vendor(self, name):
        for vid, v in self.vendors.items():
            if v['name'].lower() == name.lower():
                return vid
        vid = self._take_id('vendor')
        self.vendors[vid] = {'id': vid, 'registered': REGISTERED, 'name': name, 'extra': {}}
        return vid

    def add_filament(self, name='PLA Basic', material='PLA', vendor='TestVendor',
                     color_hex='FF0000', extruder_temp=220, bed_temp=55,
                     density=1.24, external_id=None, multi_color_hexes=None,
                     diameter=FILAMENT_DIAMETER, weight=FILAMENT_WEIGHT, extra=None):
        """`weight` is what a full spool of it holds; None is a filament nobody gave a weight."""
        vid = self.add_vendor(vendor)
        fid = self._take_id('filament')
        self.filaments[fid] = {
            'id': fid, 'registered': REGISTERED, 'name': name, 'material': material,
            'color_hex': color_hex, 'density': density, 'diameter': diameter,
            'settings_extruder_temp': extruder_temp,
            'settings_bed_temp': bed_temp,
            'external_id': external_id,
            'vendor': dict(self.vendors[vid]),
            'extra': {k: json.dumps(v) for k, v in (extra or {}).items()},
        }
        if weight is not None:
            self.filaments[fid]['weight'] = weight
        if multi_color_hexes:
            # Spoolman leaves color_hex unset on a multi-colour filament
            self.filaments[fid].update(color_hex=None, multi_color_hexes=multi_color_hexes)
        return fid

    def add_spool(self, filament_id=None, uid=None, printer=None, gate=None,
                  remaining_weight=1000, initial_weight=None, archived=False, skip_ids=0, **filament_kwargs):
        if initial_weight is None:
            initial_weight = remaining_weight
        if filament_id is None:
            # Its filament comes in spools of this size, and has no weight where the spool has none
            filament_kwargs.setdefault('weight', initial_weight)
            filament_id = self.add_filament(**filament_kwargs)
        self._next_id['spool'] += skip_ids      # ids of spools since deleted
        sid = self._take_id('spool')
        extra = {}
        if uid is not None:
            # 'uid' may be a single UID, a comma-separated string of several, or
            # an actual list/tuple of UIDs (a spool can have more than one tag).
            uids = uid if isinstance(uid, (list, tuple)) else [uid]
            uids = parse_uid_list(','.join(str(u) for u in uids))
            extra[FIELD_RFID] = json.dumps(','.join(uids))
        if printer is not None:
            extra[FIELD_PRINTER] = json.dumps(printer)
        if gate is not None:
            extra[FIELD_GATE] = str(gate)
        self.spools[sid] = {
            'id': sid,
            'registered': REGISTERED,
            'filament': dict(self.filaments[filament_id]),
            'extra': extra,
            'remaining_weight': remaining_weight,
            'initial_weight': initial_weight,
        }
        if archived:
            self.spools[sid]['archived'] = True
        return sid

    def spool_uids(self, spool_id):
        """The list of normalized UIDs registered against a spool ([] if none)."""
        raw = self.spools[spool_id]['extra'].get(FIELD_RFID)
        if not raw:
            return []
        try:
            raw = json.loads(raw)
        except (ValueError, TypeError):
            pass
        return parse_uid_list(raw)

    def link_tag(self, uid, spool_id=None, filament_id=None, fmt=None):
        """Test helper: natively link a tag (as the Spoolman UI would)."""
        uid = normalise_uid(uid)
        self.tag_links[uid] = ('spool', spool_id) if spool_id is not None else ('filament', filament_id)
        self.tag_formats[uid] = fmt
        return uid

    def emit(self, kind, resource, payload):
        """Record the change event a real Spoolman broadcasts on its websocket."""
        import copy
        self.events.append({'type': kind, 'resource': resource, 'date': '2026-01-01T00:00:00Z',
                            'payload': copy.deepcopy(payload)})

    def take_events(self):
        events, self.events = self.events, []
        return events

    def spool_native_uids(self, spool_id):
        return [u for u, holder in self.tag_links.items() if holder == ('spool', spool_id)]

    def _tags_for(self, kind, ident):
        return [{'uid': u, 'format': self.tag_formats.get(u), 'added': '2026-01-01T00:00:00Z'}
                for u, holder in self.tag_links.items() if holder == (kind, ident)]

    def _render_spool(self, sid):
        """
        The spool as Spoolman serves it. The store keeps what was set; Spoolman also always sends
        when it was registered, whether it is archived and how much has been used, sends the
        lengths that follow from the weights, and leaves out whatever has no value.
        """
        spool = self.spools[sid]
        filament = spool.get('filament') or {}
        out = {key: value for key, value in spool.items() if value is not None}
        out.setdefault('registered', REGISTERED)
        out.setdefault('archived', False)
        remaining = out.get('remaining_weight')
        full = out.get('initial_weight', filament.get('weight'))
        if 'used_weight' not in out:
            out['used_weight'] = max(0, full - remaining) if None not in (full, remaining) else 0
        out['used_length'] = filament_length(out['used_weight'], filament) or 0
        remaining_length = filament_length(remaining, filament)
        if remaining_length is not None:
            out['remaining_length'] = remaining_length
        if self.has_tag_api:
            out['tags'] = self._tags_for('spool', sid)
        return out

    def spool_uid(self, spool_id):
        """Comma-joined display string of the UID(s) registered against a spool,
        or '' if none. Use spool_uids() to test against the individual UIDs."""
        return ','.join(self.spool_uids(spool_id))

    def spool_gate(self, spool_id):
        return int(self.spools[spool_id]['extra'].get(FIELD_GATE, -1))

    def spool_printer(self, spool_id):
        raw = self.spools[spool_id]['extra'].get(FIELD_PRINTER, '""')
        try:
            return json.loads(raw).strip('"')
        except (ValueError, TypeError):
            return str(raw)

    def find_spool_by_uid(self, uid):
        target = normalise_uid(uid)
        holder = self.tag_links.get(target)
        if holder and holder[0] == 'spool':
            return holder[1]
        for sid in self.spools:
            if target in self.spool_uids(sid):
                return sid
        return None

    def _take_id(self, kind):
        v = self._next_id[kind]
        self._next_id[kind] = v + 1
        return v

    # -- the HTTP surface ---------------------------------------------------
    def handle(self, method, url, body=None):
        self.requests.append((method, url, body))
        if self.offline:
            return Response(503, error='offline (test fault injection)')
        if self.fail_next is not None:
            code, self.fail_next = self.fail_next, None
            return Response(code, error='injected failure')

        parsed = urllib.parse.urlparse(url)
        path = parsed.path
        query = urllib.parse.parse_qs(parsed.query)
        # Strip everything up to and including the /api prefix Moonraker configures
        idx = path.find('/v1/')
        if idx < 0:
            return Response(404)
        parts = path[idx + 1:].strip('/').split('/')      # ['v1', 'spool', '3']

        if parts[:2] == ['v1', 'info']:
            return Response(200, {'version': self.version})
        if len(parts) >= 3 and parts[1] == 'field':
            return self._field(method, parts, body)
        if self.has_tag_api and parts[1:3] == ['tag', 'reader'] and method == 'GET':
            return Response(200, [])
        if self.has_tag_api and parts[1:3] == ['tag', 'scan'] and method == 'POST':
            return self._tag_scan(body or {})
        if self.has_tag_api and len(parts) >= 4 and parts[1] in ('spool', 'filament') and parts[3] == 'tag':
            return self._tag(method, parts, body)
        if parts[1] == 'spool':
            return self._spool(method, parts, query, body)
        if parts[1] == 'vendor':
            return self._vendor(method, parts, query, body)
        if parts[1] == 'filament':
            return self._filament(method, parts, query, body)
        if parts[1:3] == ['external', 'filament'] and method == 'GET':
            if self.external_filaments is None:
                return Response(404)
            return Response(200, [dict(f) for f in self.external_filaments])
        return Response(404)

    def _field(self, method, parts, body):
        entity = parts[2]
        if entity not in self.fields:
            return Response(404)
        if method == 'GET':
            return Response(200, [{'key': k, **v}
                                  for k, v in self.fields[entity].items()])
        if method == 'POST' and len(parts) >= 4:
            key = parts[3]
            self.fields[entity][key] = dict(body or {})
            return Response(200, [{'key': k} for k in self.fields[entity]])
        return Response(405)

    def _spool(self, method, parts, query, body):
        if len(parts) >= 3:
            sid = int(parts[2])
            if sid not in self.spools:
                return Response(404)
            if method == 'GET':
                return Response(200, self._render_spool(sid))
            if method in ('PATCH', 'PUT'):
                bad = self._undefined_extra(body)
                if bad:
                    return Response(400, {'message': 'Unknown extra field %s' % bad}, error='unknown extra field')
                self._merge_spool(sid, body or {})
                self.patched_spools.append((sid, body))
                self.emit('updated', 'spool', self._render_spool(sid))
                return Response(200, self._render_spool(sid))
            if method == 'DELETE':
                payload = self._render_spool(sid)
                del self.spools[sid]
                for uid in [u for u, h in self.tag_links.items() if h == ('spool', sid)]:
                    del self.tag_links[uid]
                self.emit('deleted', 'spool', payload)
                return Response(200)
            return Response(405)
        if method == 'GET':
            # Archived spools are listed only on request, and only an id sort is modelled
            archived = query.get('allow_archived', ['false'])[0].lower() == 'true'
            ids = [sid for sid in self.spools if archived or not self.spools[sid].get('archived')]
            order = query.get('sort', [''])[0]
            if order.startswith('id'):
                ids.sort(reverse=order.endswith(':desc'))
            return Response(200, [self._render_spool(sid) for sid in ids])
        if method == 'POST':
            return self._create_spool(body or {})
        return Response(405)

    def _merge_spool(self, sid, body):
        spool = self.spools[sid]
        for key, value in body.items():
            if key == 'extra' and isinstance(value, dict):
                # Spoolman merges extra field-by-field
                spool.setdefault('extra', {}).update(value)
            else:
                spool[key] = value

    def _undefined_extra(self, body):
        """Spoolman rejects writes to an extra field that hasn't been defined."""
        for key in ((body or {}).get('extra') or {}):
            if key not in self.fields['spool']:
                return key
        return None

    def _create_spool(self, body):
        bad = self._undefined_extra(body)
        if bad:
            return Response(400, {'message': 'Unknown extra field %s' % bad}, error='unknown extra field')
        filament_id = body.get('filament_id')
        if filament_id not in self.filaments:
            return Response(400, error='unknown filament_id %r' % (filament_id,))
        sid = self._take_id('spool')
        self.spools[sid] = {
            'id': sid,
            'registered': REGISTERED,
            'filament': dict(self.filaments[filament_id]),
            'extra': dict(body.get('extra') or {}),
            'remaining_weight': body.get('remaining_weight'),
            'initial_weight': body.get('initial_weight', body.get('remaining_weight')),
            'spool_weight': body.get('spool_weight'),
            'lot_nr': body.get('lot_nr'),
        }
        self.created_spools.append(sid)
        self.emit('added', 'spool', self._render_spool(sid))
        return Response(200, self._render_spool(sid))

    def _tag_scan(self, body):
        self.scans.append(dict(body))
        uid = normalise_uid(body.get('uid', ''))
        if not uid:
            return Response(400, {'message': 'invalid uid'})
        kind, ident = self.tag_links.get(uid, (None, None))
        return Response(200, {
            'uid': uid, 'reader_id': body.get('reader_id'), 'name': body.get('name'),
            'format': body.get('format'), 'payload_b64': None,
            'matched_spool_id': ident if kind == 'spool' else None,
            'spool': self._render_spool(ident) if kind == 'spool' else None,
            'matched_filament_id': ident if kind == 'filament' else None,
            'filament': dict(self.filaments[ident]) if kind == 'filament' else None,
            'decoded': None, 'created': False,
        })

    def _tag(self, method, parts, body):
        """POST /v1/{spool|filament}/{id}/tag and DELETE .../tag/{uid} (Spoolman >= 0.27)."""
        kind, ident = parts[1], int(parts[2])
        store = self.spools if kind == 'spool' else self.filaments
        if ident not in store:
            return Response(404, {'message': '%s %d not found' % (kind, ident)})
        if method == 'POST' and len(parts) == 4:
            uid = normalise_uid((body or {}).get('uid', ''))
            if not uid:
                return Response(400, {'message': 'invalid uid'})
            holder = self.tag_links.get(uid)
            if holder is not None and holder != (kind, ident):
                return Response(409, {'message': 'tag %s already linked' % uid,
                                      'spool_id': holder[1] if holder[0] == 'spool' else None,
                                      'filament_id': holder[1] if holder[0] == 'filament' else None},
                                error='conflict')
            self.tag_links[uid] = (kind, ident)
            if (body or {}).get('format') or uid not in self.tag_formats:
                self.tag_formats[uid] = (body or {}).get('format')
            if kind == 'spool':
                self.emit('updated', 'spool', self._render_spool(ident))
            return Response(201, {'uid': uid, 'format': self.tag_formats[uid], 'added': '2026-01-01T00:00:00Z'})
        if method == 'DELETE' and len(parts) == 5:
            uid = normalise_uid(parts[4])
            if self.tag_links.get(uid) != (kind, ident):
                return Response(404, {'message': 'tag not linked'})
            del self.tag_links[uid]
            self.tag_formats.pop(uid, None)
            if kind == 'spool':
                self.emit('updated', 'spool', self._render_spool(ident))
            return Response(204)
        return Response(405)

    def _vendor(self, method, parts, query, body):
        if method == 'GET':
            name = (query.get('name') or [None])[0]
            vendors = list(self.vendors.values())
            if name:
                vendors = [v for v in vendors if v['name'].lower() == name.lower()]
            return Response(200, vendors)
        if method == 'POST':
            name = (body or {}).get('name', '')
            vid = self.add_vendor(name)
            return Response(200, self.vendors[vid])
        return Response(405)

    def _filament(self, method, parts, query, body):
        if method == 'GET':
            results = list(self.filaments.values())
            ext = (query.get('external_id') or [None])[0]
            if ext:
                results = [f for f in results if f.get('external_id') == ext]
            material = (query.get('material') or [None])[0]
            if material:
                results = [f for f in results
                           if (f.get('material') or '').lower() == material.lower()]
            vendor_name = (query.get('vendor_name') or [None])[0]
            if vendor_name:
                results = [f for f in results
                           if f.get('vendor', {}).get('name', '').lower()
                           == vendor_name.lower()]
            if self.has_tag_api: # Like spools, real 0.27 filaments carry their tags
                results = [dict(f, tags=self._tags_for('filament', f['id'])) for f in results]
            return Response(200, results)
        if method == 'POST':
            data = dict(body or {})
            vendor_id = data.pop('vendor_id', None)
            fid = self._take_id('filament')
            vendor = self.vendors.get(vendor_id, {'id': vendor_id, 'name': ''})
            self.filaments[fid] = {
                'id': fid,
                'registered': REGISTERED,
                'name': data.get('name', ''),
                'material': data.get('material', ''),
                'color_hex': data.get('color_hex', ''),
                'density': data.get('density'),
                'diameter': data.get('diameter', FILAMENT_DIAMETER),
                'settings_extruder_temp': data.get('settings_extruder_temp'),
                'settings_bed_temp': data.get('settings_bed_temp'),
                'external_id': data.get('external_id'),
                'vendor': dict(vendor),
                'extra': dict(data.get('extra') or {}),
            }
            if data.get('weight') is not None:
                self.filaments[fid]['weight'] = data['weight']
            return Response(200, self.filaments[fid])
        return Response(405)


# A library to browse: what a Spoolman that has been in use for a while holds besides the spools in the MMU
LIBRARY_MATERIALS = [('PLA', 210, 60, 1.24), ('PLA+', 215, 60, 1.24), ('PETG', 240, 80, 1.27), ('ABS', 250, 100, 1.04),
                     ('ASA', 255, 100, 1.07), ('TPU', 225, 50, 1.21), ('PA', 265, 90, 1.14), ('PC', 275, 110, 1.20),
                     ('PLA-CF', 220, 60, 1.29), ('PETG-CF', 255, 80, 1.30)]
LIBRARY_VENDORS = ['Polymaker', 'Prusament', 'eSun', 'Bambu Lab', 'Sunlu', 'Overture', 'Fiberlogy', 'Elegoo']
LIBRARY_FINISHES = ['Basic', 'Matte', 'Silk', 'Galaxy', 'Pro', 'High Speed', 'Translucent']
LIBRARY_PRINTERS = ['voron-24', 'trident']
# Always there, as the first spools: the extremes of colour and translucency a page has to draw
LIBRARY_FIXED_COLOURS = [('White', 'FFFFFF'), ('Translucent White', 'FFFFFF20'),
                         ('Black', '000000'), ('Translucent Black', '00000080')]


def library_spools(rng, gate_spools=(), count=100):
    """
    add_spool() kwargs for a Spoolman of `count` spools: those given for the MMU's gates,
    scattered among a repeatable mix of full, part used, empty and unweighed spools, a few
    multi-colour filaments, a few archived, a few that another printer's MMU holds, about half
    with an RFID tag, and gaps where spools were deleted. The fixed colours come first.
    """
    def colour():
        return '%02X%02X%02X' % tuple(rng.randrange(256) for _ in range(3))

    def filament_colour():
        """About a fifth of filament is translucent: its colour carries an alpha"""
        return colour() + ('%02X' % rng.randrange(0x50, 0xB1) if rng.random() < 0.2 else '')

    fixed = [dict(name='PLA %s' % name, material='PLA', vendor=LIBRARY_VENDORS[0], color_hex=hex_colour,
                  extruder_temp=210, bed_temp=60, density=1.24) for name, hex_colour in LIBRARY_FIXED_COLOURS]
    spools = []
    for _ in range(max(0, count - len(gate_spools) - len(fixed))):
        material, extruder, bed, density = rng.choice(LIBRARY_MATERIALS)
        spool = dict(name='%s %s' % (material, rng.choice(LIBRARY_FINISHES)), material=material,
                     vendor=rng.choice(LIBRARY_VENDORS), color_hex=filament_colour(), extruder_temp=extruder,
                     bed_temp=bed, density=density)
        if rng.random() < 0.08:
            spool['skip_ids'] = rng.randint(1, 3)
        if rng.random() < 0.06:
            spool['multi_color_hexes'] = ','.join(colour() for _ in range(rng.randint(2, 3)))
        initial = rng.choice([250, 500, 750, 1000, 1000, 1000, 2000, 3000])
        weighed = rng.random()
        remaining = None if weighed < 0.05 else 0 if weighed < 0.1 else initial if weighed < 0.3 \
            else round(initial * rng.random(), 1)
        spool.update(remaining_weight=remaining, initial_weight=None if remaining is None else initial,
                     archived=rng.random() < 0.05)
        if rng.random() < 0.06:
            spool.update(printer=rng.choice(LIBRARY_PRINTERS), gate=rng.randrange(8))
        spools.append(spool)
    others = list(spools)
    for spool in gate_spools:
        spools.insert(rng.randrange(len(spools) + 1), spool)
    # About half of the rest carry a tag. Drawn last, so that nothing above is disturbed by it
    for spool in others:
        if rng.random() < 0.5:
            spool['uid'] = '04%012X' % rng.getrandbits(48)
    return fixed + spools
